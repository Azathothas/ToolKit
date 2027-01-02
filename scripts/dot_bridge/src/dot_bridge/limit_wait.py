# SPDX-License-Identifier: 0BSD
"""Hold gateway requests while a Dot usage limit lasts, and let them go on in order when it ends.

One thread per gateway watches the evidence of the accounts that somebody waits for. It sends one small test
turn when the next check is due. The waiting requests send nothing.
"""

import itertools
import json
import os
import logging
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from . import codex_limits, dot_limits
from .errors import BridgeError

POLL_S = 2.0
WINDOW_CHECK_S = 30.0
# Two waiting requests never go on in the same second.
SPACING_S = 1.0
# An account that serves, but refused this request, gets it again after this time.
AGAIN_S = 60.0
# A reset further away than this is longer than a user waits. Then a second payer may take the request.
FAR_S = 60.0
LOOK_S = 10.0
ASKING_S = 5.0  # Longer than a request takes from its wait to its place.
# Without an end of the doubling, a fault of 45 minutes would also cost the 30 minutes after it.
LONGEST_LOOK_S = 300.0
MAX_WAITING = 256
PROBE_TIMEOUT_S = 90.0

_log = logging.getLogger(__name__)


class Held(Exception):
    """Unwinds a refused request, so that it waits without any lock. Not a BridgeError: nobody answers it."""


class Wait:
    """One client request. It keeps its place, its time and its open stream over several refusals."""

    def __init__(self, contexts, seconds, came=None):
        self.homes = {ctx.codex_home: ctx for ctx in contexts}
        self.since = dot_limits.time.time()
        self.started = self.rank = time.monotonic()  # Who waits since the earliest `rank` goes first.
        self.end = self.started + seconds
        if came is not None:
            self.rank = came  # Its first try can take a second, and who came later must not count as earlier.
        self.waited = 0.0
        self.order = None
        self.go = threading.Event()
        self.response_id = None
        self.tried = set()
        self.tests = {}  # The last test turn of each account when this request went on. A newer one makes it untried.
        self.released = 0.0
        self.attempts = 0
        self.not_before = 0.0
        self.dot_members = None
        self.ordered = False  # A request of a gateway with a credit order.
        self.codex_homes = None
        self.check_codex_share = False
        self.share_policies = {}
        self.retry_at = None
        self.ready_since = None
        self.reason = "limit"
        self.for_slot = False  # It waits for a slot of this gateway, not for a place in the queue of the home.
        self.for_codex = False  # It waits for a place on Codex credits, whatever the Dot accounts do.
        self.second_payer = False  # Other credits may take it: no turn of it began, or the turn provably did nothing.
        self.looked = self.started
        self.faults = 0  # Passing faults of the other credits in a row.
        self.all_accounts = False
        self.noted, self.noted_at = None, 0.0  # The reason in the access log, and when it was written.

    def over(self):
        return time.monotonic() >= self.end

    def may_look(self, now):
        """Time to ask the other credits again. After each passing fault the gap doubles, so a long one costs little."""
        return now - self.looked >= min(LONGEST_LOOK_S, LOOK_S * 2 ** min(20, max(0, self.faults - 1)))


def _seconds(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def usable(evidence):
    """This account takes requests. A due check is not enough: the test turn decides."""
    return not dot_limits.blocked(evidence) and not evidence.get("probe_due")


def recorded(handle, seconds=2.0):
    """The state of a turn is visible before its finish hook records the refusal. Wait for the hook."""
    end = time.monotonic() + seconds
    while getattr(getattr(handle, "_driver", None), "terminal_pending", False) is True and time.monotonic() < end:
        # Nobody streams a refused turn. Its last event comes after the hook.
        for _ in handle.events(timeout=0.05):
            pass


def member_limit(contexts):
    """The refusal of the limited pool member with the earliest check. None if no member is limited."""
    states = [dot_limits.member_evidence(ctx.codex_home) for ctx in contexts]
    states = [s for s in states if s.get("retry_after") and not usable(s)]
    return dot_limits.refusal(min(states, key=lambda s: s["retry_after"])) if states else None


class LimitWaits:
    """All requests of one gateway that wait for a Dot usage limit."""

    def __init__(self, seconds, probe, closed=lambda home: None, policies=None, codex_paused=lambda home: None):
        self.seconds = seconds
        self._probe = probe
        # The refusal of an account that the operator closed. It serves nobody, and it gets no test turn.
        self._closed_home = closed
        self._codex_paused = codex_paused
        self._policies = policies
        self.refresh_members = None
        self.second_payer_open = None
        self.second_payer_opens = None  # When the other credits can take a message, by the clock. None: nobody knows.
        self.report = None
        self._changed = threading.Lock()
        self._waiting = []
        self._asking = {}  # Went on a moment ago and asks now. By the clock, so that none stays here.
        self._order = itertools.count()
        self._thread = None
        self._closed = False
        self._next = None
        self._poll_at = 0.0
        self._wake = threading.Event()
        # The due time that a test turn already used, and the test turn that runs, for each account.
        self._tested = {}
        self._testing = {}

    def _state(self, home):
        """The evidence of an account, as limited until its time if the operator closed it. Empty: it serves nobody."""
        return self._account_state(home, dot_limits, self._closed_home)

    def _codex_state(self, home):
        return self._account_state(home, codex_limits, self._codex_paused)

    @staticmethod
    def _account_state(home, limits, closed):
        state = limits.member_evidence(home)
        if state and (refusal := closed(home)):
            if not refusal.fields["until"]:
                return {}
            until = refusal.fields["until"]
            if limits.blocked(state) and state.get("retry_after") and _seconds(state["retry_after"]) > _seconds(until):
                until = state["retry_after"]
            return state | dict(state="refused", probe_due=False, retry_after=until, reset_at=until)
        return state

    def accepts(self, wait):
        """False if waiting cannot help: no verified login, too many, or a named reset after the wait."""
        # A member of the pool without a login serves nobody, and it must not end the wait for the others.
        states = [state for home in wait.homes if (state := self._state(home))]
        if self._closed or wait.over():
            return False
        if len(self._waiting) >= MAX_WAITING:
            return False
        if wait.for_codex or not wait.homes or wait.codex_homes:
            # A capped model waits on the share clock or a recorded window, never a Dot probe.
            return True
        return self.opens_in_time(wait, states)

    def opens_in_time(self, wait, states=None):
        """Some credits can take this message before the end of its wait. Ask it again while it waits."""
        if wait.second_payer and self.second_payer_opens:
            # Whichever credits open first take the message. The other ones have a clock of their own.
            at = self.second_payer_opens()
            if at is not None and at - codex_limits.time.time() < wait.end - time.monotonic():
                return True
        if states is None:
            states = [state for home in wait.homes if (state := self._state(home))]
        latest_reset = dot_limits.time.time() + (wait.end - time.monotonic())
        return any(usable(s) or not s.get("reset_at") or _seconds(s["reset_at"]) <= latest_reset for s in states)

    def join(self, wait):
        # An account that is limited again counts as untried when it returns.
        wait.tried = {home for home in wait.tried if usable(dot_limits.member_evidence(home))}
        with self._changed:
            if wait.order is None:
                wait.order = next(self._order)
            wait.ready_since = None
            wait.go.clear()
            self._asking.pop(wait, None)
            self._waiting.append(wait)
            # The database reserves places by arrival time. Rotate unsuccessful share checks so
            # one full client cannot spend every scheduler tick while another has a free place.
            self._waiting.sort(key=self._turn)
            if self._thread is None and not self._closed:
                self._thread = threading.Thread(target=self._run, name="dot-bridge-limit-wait", daemon=True)
                self._thread.start()

    def leave(self, wait):
        with self._changed:
            if wait in self._waiting:
                self._waiting.remove(wait)

    def ahead(self, wait, came):
        """How many messages of this gateway came before this one and wait for a Codex slot. `wait`: None if it is new."""
        now = time.monotonic()
        with self._changed:
            self._asking = {w: at for w, at in self._asking.items() if now - at < ASKING_S}
            rank = wait.rank if wait else came
            return sum(w.for_slot and w.rank < rank for w in {*self._waiting, *self._asking} - {wait})

    def admitted(self, wait):
        with self._changed:
            self._asking.pop(wait, None)

    def place_freed(self):
        """A turn ended here. Ask at once for the one that has waited longest for a place of each kind."""
        with self._changed:
            first = {}
            for wait in sorted(self._waiting, key=lambda w: (w.rank, w.order)):
                if wait.reason in ("client_full", "account_full", "codex_full"):
                    first.setdefault(wait.reason, wait)
            for wait in first.values():
                wait.released = wait.not_before = 0.0
            self._waiting.sort(key=self._turn)
            if first:
                self._wake.set()

    @staticmethod
    def _turn(wait):
        full = wait.reason in ("client_full", "account_full", "codex_full")
        return max(wait.rank, wait.released) if full else wait.rank, wait.order

    def close(self):
        with self._changed:
            self._closed = True

    def snapshot(self):
        """For `gateway status`: how many wait, since when, and the next check. None if nobody waits."""
        with self._changed:
            if self._closed or not self._waiting:
                return None
            since = min(w.since for w in self._waiting)
            # Quota probes run on the account clock. Share rechecks use a monotonic deadline.
            now = time.monotonic()
            wall = dot_limits.time.time()
            poll = max(now, self._poll_at)
            checks = []
            for wait in self._waiting:
                scheduled = wall + (max(wait.not_before, poll) - now)
                if wait.ready_since is not None:
                    checks.append(scheduled)
                elif wait.retry_at:
                    deadline = _seconds(wait.retry_at)
                    checks.append(max(deadline, scheduled) if wait.not_before else deadline)
                elif wait.not_before:
                    checks.append(scheduled)
            if not checks and self._next:
                checks.append(_seconds(self._next))
            return dict(
                waiting=len(self._waiting),
                since=dot_limits._stamp(since),
                next_try=dot_limits._stamp(min(checks)) if checks else None,
                reasons=dict(Counter(w.reason for w in self._waiting)),
            )

    def test(self, ctx, wait, *, scheduled=False):
        """One test turn for each due time of an account. Wait for its end. True: it is over, or none is due."""
        home = ctx.codex_home
        state = self._state(home)
        with self._changed:
            running = self._testing.get(home)
            if running is None:
                if self._closed or not state.get("probe_due") or self._tested.get(home) == state["retry_after"]:
                    return True
                if scheduled and self._testing:
                    return False  # A different due member already has a test turn.
                running = self._testing[home] = threading.Event()
                self._tested[home] = state["retry_after"]

                def work():
                    try:
                        self._probe(ctx)
                    except Exception as exc:  # noqa: BLE001 - the account stays due, and a request then decides
                        _log.warning("limit test failed: %s", type(exc).__name__)
                    finally:
                        with self._changed:
                            del self._testing[home]
                        running.set()

                threading.Thread(target=work, name="dot-bridge-limit-test", daemon=True).start()
        return running.wait(wait)

    def _pause(self):
        """A known opening inside the poll interval deserves its own scheduler tick."""
        pause = POLL_S
        now = time.monotonic()
        with self._changed:
            for wait in self._waiting:
                left = wait.not_before - now
                if wait.retry_at and wait.ready_since is None:
                    clock = codex_limits.time if wait.codex_homes else dot_limits.time
                    left = max(left, _seconds(wait.retry_at) - clock.time())
                if left > 0:
                    pause = min(pause, left)
        return pause

    def _run(self):
        while True:
            with self._changed:
                finished = self._closed or not self._waiting
                if finished:
                    self._thread = self._next = None
            if finished:
                if self.report:
                    self.report()
                return
            stepped = False
            self._wake.clear()
            try:
                if self.refresh_members:
                    self.refresh_members()
                with self._changed:
                    for wait in self._waiting:
                        if wait.dot_members:
                            refreshed = {ctx.codex_home: ctx for ctx in wait.dot_members()}
                            if refreshed.keys() - wait.homes.keys() and wait.reason != "client_full":
                                wait.not_before = 0
                            wait.homes = refreshed
                    homes = {home: ctx for w in self._waiting for home, ctx in w.homes.items()}
                stepped = self._step(homes)
                pause = SPACING_S if stepped else self._pause()
            except Exception as exc:  # noqa: BLE001 - one unreadable account file must not strand the others
                _log.warning("limit wait check failed: %s", type(exc).__name__)
                pause = POLL_S
            with self._changed:
                self._poll_at = time.monotonic() + pause
            if self.report:
                self.report()
            left = max(0, self._poll_at - time.monotonic())
            time.sleep(left) if stepped else self._wake.wait(left)

    def _step(self, homes: dict[Path, Any]) -> bool:
        """Test one due account, then let the first request go that an account can take."""
        with self._changed:
            codex_waits = [(w, w.codex_homes()) for w in self._waiting if w.codex_homes]
            watching_shares = any(w.share_policies for w in self._waiting)
            ordered = any(w.ordered for w in self._waiting)
            look = time.monotonic()
            asking = any(w.second_payer and w.may_look(look) for w in self._waiting)
        other_open = bool(asking and self.second_payer_open and self.second_payer_open())
        policies = self._policies() if watching_shares and self._policies else None
        codex_open = policies is None or policies.get(("codex", "all"), (0, None))[0] > 0
        # Read each member once per scheduler tick, however many requests are held.
        evidence = {h: self._codex_state(h) for h in {h for _, hs in codex_waits for h in hs}}
        # A pool member without a login has no evidence. It serves nobody, so it ends no wait.
        states = {home: state for home in homes if (state := self._state(home))}
        ready = set()
        for home, state in states.items():
            if ordered and state.get("probe_owner") and home in self._testing and home in self._tested:
                # The probe reservation expires if its owner dies. It is not a new service reset.
                states[home] = dict(state, retry_after=self._tested[home])
                continue
            if state.get("probe_due"):
                # Pool selection can already be probing this account. A reserved check
                # time is not evidence that the probe has finished.
                alone = len(states) == 1 and not codex_waits
                timeout = POLL_S if alone and self._tested.get(home) != state["retry_after"] else 0
                if not self.test(homes[home], timeout, scheduled=True):
                    continue
                state = states[home] = self._state(home)
            # After a finished probe with unchanged evidence, the first request decides.
            if state and (usable(state) or state.get("probe_due") and self._tested.get(home) == state["retry_after"]):
                ready.add(home)
        due = [s["retry_after"] for home, s in states.items() if home not in ready and s.get("retry_after")]
        now = time.monotonic()
        with self._changed:
            self._next = min(due, default=None)
            codex_ready = set()
            for wait, members in codex_waits:
                readings = [evidence[h] for h in members if evidence[h] and (codex_open or not wait.check_codex_share)]
                retry = codex_limits.pool_retry(readings, None)
                if readings and not retry:
                    codex_ready.add(wait)
                deadlines = [
                    states[h]["retry_after"]
                    for h in wait.homes.keys() & states.keys()
                    if h not in ready and states[h].get("retry_after")
                ]
                if retry:
                    deadlines.append(retry)
                wait.retry_at = (
                    min(deadlines, key=_seconds, default=None)
                    if wait not in codex_ready and not ready.intersection(wait.homes)
                    else None
                )
            release = None
            for wait in self._waiting:
                if policies is not None and wait.share_policies:
                    current = {
                        subject: policies.get(subject, (0, None) if subject[0] == "codex" else None)
                        for subject in wait.share_policies
                    }
                    if current != wait.share_policies:
                        wait.not_before = 0
                        wait.tried.clear()
                        wait.share_policies = current
                able = ready.intersection(wait.homes)
                if wait.homes and not wait.codex_homes and wait.reason == "limit":
                    wait.retry_at = (
                        None
                        if able
                        else min(
                            (
                                states[h]["retry_after"]
                                for h in wait.homes.keys() & states.keys()
                                if states[h].get("retry_after")
                            ),
                            key=_seconds,
                            default=wait.retry_at,
                        )
                    )
                # The account can open between two looks, so that nobody sees it limited. Its test turn is the proof.
                wait.tried = {h for h in wait.tried & able if wait.tests.get(h) == self._tested.get(h)}
                available = (
                    wait in codex_ready
                    or wait.for_codex
                    or not (wait.homes or wait.codex_homes)
                    or able - wait.tried
                    or able
                    and now - wait.released >= AGAIN_S
                )
                # No Dot account can take it soon, and the other credits have room.
                other = (
                    not available
                    and other_open
                    and wait.second_payer
                    and wait.may_look(now)
                    and (not wait.retry_at or _seconds(wait.retry_at) - dot_limits.time.time() > FAR_S)
                )
                if other and release is None and now >= wait.not_before:
                    wait.looked, release = now, (wait, able)
                    continue
                if not available:
                    wait.ready_since = None
                    continue
                if wait.ready_since is None:
                    wait.ready_since = dot_limits._stamp(dot_limits.time.time())
                if release is None and now >= wait.not_before:
                    release = wait, able
            if release:
                wait, able = release
                wait.tried, wait.released = able, now
                wait.tests = {home: self._tested.get(home) for home in able}
                self._waiting.remove(wait)
                self._asking[wait] = now
                self._poll_at = now + SPACING_S
                wait.go.set()
                return True
        return False


def local_report(waits, root, port):
    """Publish only changed wait counts and deadlines for the offline status command."""
    from .fileio import atomic_write_text
    from .runtime_env import windows_start

    pid = os.getpid()
    path = root / "pool-waits" / f"{pid}-{port}.json"
    saved = started = None
    guard = threading.Lock()

    def publish():
        nonlocal saved, started
        with guard:
            report = waits.snapshot()
            summary = (report["waiting"], report["next_try"]) if report else None
            if summary == saved:
                return
            try:
                if summary:
                    if started is None:
                        started = windows_start(pid)
                        if started is None:
                            return
                    record = dict(pid=pid, started=started, waiting=summary[0], next_try=summary[1])
                    atomic_write_text(path, json.dumps(record), private=True)
                else:
                    path.unlink(missing_ok=True)
                saved = summary
            except OSError:
                pass  # Reporting cannot interrupt admission.

    return publish


def probe(pool, model):
    """One small turn on its own worker. The outcome of the account is recorded by the worker."""
    from .worker_plane import probe_worker

    try:
        if not dot_limits.member_evidence(pool.home).get("probe_due"):
            return "skipped"
        dot_limits.admit(pool.home)
        with dot_limits.request():
            report = probe_worker(pool, model=model, effort="low", context_window=None, timeout=PROBE_TIMEOUT_S)
    except BridgeError as exc:
        return exc.code
    return report.error_code or ("completed" if report.checks.get("completed") else "failed")


def over_text(wait, message):
    minutes = max(1, round((time.monotonic() - wait.started) / 60))
    return f"The gateway held this request for {minutes} min. The limit did not end. {message}"
