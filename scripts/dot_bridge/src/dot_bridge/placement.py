# SPDX-License-Identifier: 0BSD
"""Local estimates for a new conversation released from an all-account wait."""

import json
import logging
import math
import os
import statistics
import sqlite3
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

from filelock import Timeout

from . import analytics, dot_limits, quota_cache, replay
from .affinity import digest
from .placement_history import local_history

log = logging.getLogger(__name__)

# Idle conversations eventually stop competing with new ones.
ACTIVE_SECONDS = 900


@dataclass(frozen=True)
class Window:
    end: float
    used: float  # Fraction of this window already charged.
    capacity: float | None  # Estimated token equivalent of a full window.
    measured: bool = True


def _timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def input_tokens(req):
    return analytics.estimate_tokens(
        json.dumps([req.instructions, req.tool_note, req.tools, req.items], ensure_ascii=False)
    )


@dataclass(frozen=True)
class Calibration:
    at: float
    end: float
    used: float
    model: str
    # Start, end and observed increase of the pair of quota readings.
    interval: tuple[float, float, float] | None


class Observations:
    """Read only local evidence. Keep a calibration only within the same capped window."""

    def __init__(self):
        self.histories = {}
        self.lock = threading.Lock()
        self.pid = os.getpid()
        self.unread = set()

    def close(self):
        with self.lock:
            # An in-flight reader retains its own reference until it releases the index.
            self.histories.clear()

    def _failed(self, home, exc):
        # Not an empty list: that is an account without use, which would attract the new conversations.
        if home not in self.unread:
            self.unread.add(home)
            log.warning("Cannot read the usage history of %s. Its use counts as unknown: %s", home, exc)
        return None, []

    def read(self, member, limits, model, client_home):
        """The windows and the latest turn sizes. The windows are None if the history cannot be read."""
        home = member.profile.codex_home
        capped = limits is not dot_limits
        if os.getpid() != self.pid:
            # A prefork server must never write through its parent's SQLite handle or wait on its locks.
            self.__init__()
        try:
            with self.lock:
                history = self.histories.get((home, capped))
                if history is None:
                    history = self.histories[home, capped] = local_history(home, capped)
        except (sqlite3.Error, OSError) as exc:
            return self._failed(home, exc)
        with history.index.lock:
            for final in (False, True):
                try:
                    found = self._read(history, capped, model, client_home)
                    self.unread.discard(home)
                    return found
                except (OSError, sqlite3.Error) as exc:
                    # A failed advisory read cannot authorize a transfer. A rotation is over at the second look.
                    history.usage_key = history.sample_key = None
                    history.calibration.clear()
                    if final:
                        return self._failed(home, exc)

    def _read(self, history, capped, model, client_home):
        now = time.time()
        if now < history.last_time:
            history.calibration.clear()
        history.index.refresh(capped)
        if history.built is not None and history.built < history.index.rewritten:
            history.calibration.clear()
        due = not history.last_time <= now < history.border
        changed = history.built != history.index.revision
        delta = history.resolve(capped, now)
        if due:
            history.sample_key = None
        if capped:
            cached = quota_cache.load_preflight(history.index.ledger.codex_home)
            key = model, cached
        else:
            key = self._quota_revision(history)
        if due or changed or key != history.usage_key:
            if capped:
                windows, border = self._capped_windows(history, cached, model, now)
            else:
                incremental = not due and history.usage_key == key and delta is not None
                # Without a scoped login, a new success can supersede a legacy reset hint.
                if not key[0] and key[1]:
                    incremental = False
                windows, border = self._dot_windows(history, now, delta if incremental else None)
            history.windows = windows
            history.border = min(border, *(w.end for w in windows if w.end > now), math.inf)
            history.usage_key = key
        history.last_time = now
        planes = ("subagent", "codex_subagent") if capped else dot_limits.WORKER_PLANES
        scope = analytics.client_scope(client_home) if client_home else None
        return history.windows.copy(), history.sample(now, planes, model, analytics.current_client(), scope)

    @staticmethod
    def _quota_revision(history):
        # Scoped recovery evidence may change in a sibling without a local ledger append.
        home = history.index.ledger.codex_home
        evidence = dot_limits.member_evidence(home)
        if not evidence:
            # A legacy file can contain a future or expired observation. Its effective
            # markers depend on wall time even when its mtime stays the same.
            evidence = dot_limits._plane(home, (), "worker", dot_limits.WORKER, time.time(), verify_login=False)
        fields = ("member", "first_hit_at", "last_recovery_first_hit_at", "last_named_reset_at", "reset_at")
        return tuple(evidence.get(k) for k in fields)

    @staticmethod
    def _dot_windows(history, now, delta):
        border = history.time_border(now, (3600, 7 * 86400))
        if delta is not None and history.can_extend(delta, now):
            for at, row, finished in history.timeline(now, since=-math.inf, worker_turns=True, after=delta):
                history.counter.add(at, row, finished, now)
            usage = history.counter.summary(now)
        else:
            history.counter = dot_limits.WorkerUsage()
            usage = dot_limits.worker_estimate(
                history.index.ledger.codex_home,
                timed_rows=history.timeline(now, since=now - 7 * 86400),
                ordered_turns=history.timeline(now, since=-math.inf, worker_turns=True),
                counter=history.counter,
            )
        capacity = usage["estimated_limit_tokens"]
        window = Window(
            _timestamp(usage["estimated_end_at"]) or math.inf,
            usage["tokens"] / capacity,
            capacity,
            bool(usage.get("tokens_at_refusals")) and not (usage.get("unmeasured") or history.incomplete),
        )
        return [window], min(border, history.counter.next_marker)

    def _capped_windows(self, history, cached, model, now):
        turns = [
            r
            for _, r in history.timeline(now, since=now - 3600)
            if r["plane"] in ("subagent", "codex_subagent") and r["status"] != "started"
        ]
        covered_from = 0
        if history.index.total > 256 * 1024:
            first = history.db.execute(f"SELECT min(at) FROM {history.table}").fetchone()[0]
            covered_from = first if first is not None else math.inf
        if history.incomplete:
            covered_from = math.inf
        windows = self._capped(history.calibration, cached, turns, model, covered_from)
        borders = [history.time_border(now, (3600,), capped=True)]
        if cached:
            fetched = _timestamp(cached["fetched_at"])
            borders.extend(t for t in (fetched, fetched + ACTIVE_SECONDS) if t > now)
        for reading in history.calibration.values():
            if reading.interval and reading.interval[1] + ACTIVE_SECONDS > now:
                borders.append(reading.interval[1] + ACTIVE_SECONDS)
        return windows, min(borders)

    def _capped(self, calibration, cached, turns, model, covered_from):
        now = time.time()
        if not cached or not 0 <= now - (at := _timestamp(cached["fetched_at"])) < ACTIVE_SECONDS:
            return []
        try:
            readings, _ = quota_cache.full_windows(cached["preflight"])
        except (AttributeError, TypeError, ValueError, OverflowError):
            return []  # A malformed advisory is not an admission failure.
        windows = []
        for slot, reading in readings.items():
            end = _timestamp(reading["reset_at"])
            if end <= now:
                continue
            used = reading["used_percent"] / 100
            prior = calibration.get(slot)
            if prior and at < prior.at:
                continue
            interval = None
            if (
                prior
                and end == prior.end
                and at - prior.at < ACTIVE_SECONDS
                and used >= prior.used
                and model == prior.model
            ):
                interval = prior.interval
                if at > prior.at and used > prior.used:
                    interval = prior.at, at, used - prior.used
            capacity = None
            if interval:
                start, stop, increase = interval
                if now - stop < ACTIVE_SECONDS and covered_from <= start:
                    tokens = self._tokens([r for r in turns if start < r["at"] <= stop], model)
                    capacity = tokens / increase if tokens else None
            calibration[slot] = Calibration(at, end, used, model, interval)
            since = self._tokens([r for r in turns if r["at"] > at], model) if covered_from <= at else None
            if since is None:
                capacity = None
            windows.append(Window(end, used + (since / capacity if capacity else 0), capacity))
        return windows

    @staticmethod
    def _tokens(rows, model):
        if any(
            r.get("model") != model
            or not r.get("usage_known")
            or r.get("estimated_tokens")
            or type(r.get("total_tokens")) is not int
            or r["total_tokens"] < 0
            for r in rows
        ):
            return None
        return sum(r["total_tokens"] for r in rows)


_worker_histories = Observations()  # For the whole process: the next turn reads only what is new.


def _worker_history(home):
    if os.getpid() != _worker_histories.pid:
        _worker_histories.__init__()
    with _worker_histories.lock:
        history = _worker_histories.histories.get(home)
        if history is None:
            history = _worker_histories.histories[home] = local_history(home, False)
        return history


def unread_usage(home):
    """The bytes of the ledger that worker_usage has not read yet."""
    return _worker_history(home).index.unread()


def worker_usage(home):
    """dot_limits.worker_estimate from the index that the pools use. Raises what a failed read raises."""
    history = _worker_history(home)
    with history.index.lock:
        try:
            _worker_histories._read(history, False, None, None)
            return history.counter.summary(time.time())
        except (OSError, sqlite3.Error):
            history.usage_key = history.sample_key = None
            raise


def expire_work(db, now):
    # A deadline more than one lifetime away was written before a wall-clock correction.
    db.execute("DELETE FROM active_work WHERE expires<=? OR expires>?", (now, now + ACTIVE_SECONDS))


def prepare(store):
    with store.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS active_work(
            scope TEXT, conversation TEXT, account TEXT, work REAL, expires REAL, cohort TEXT, replay REAL, tentative INTEGER,
            PRIMARY KEY(scope,conversation))""")


def discard_abandoned(store):
    # A durable intent may already be running. Only reap a reservation before submission,
    # and only while holding the same conversation lock as the dispatch that reserved it.
    before_intent = """tentative=1 AND NOT EXISTS (
        SELECT 1 FROM routes WHERE routes.scope=active_work.scope AND routes.conversation=active_work.conversation
        AND json_extract(routes.data,'$.intent') IS NOT NULL)"""
    with store.transaction() as db:
        pending = db.execute(f"SELECT scope,conversation FROM active_work WHERE {before_intent}").fetchall()
    for scope, key in pending:
        with suppress(Timeout), replay.owned(store.root, digest(scope, key)), store.transaction() as db:
            db.execute(f"DELETE FROM active_work WHERE scope=? AND conversation=? AND {before_intent}", (scope, key))


class Placement:
    def __init__(self, conv, readings, replay, model, *, owner="", verify=None):
        self.conv = conv
        self.key = conv.scope, conv.key
        self.group = digest(conv.scope, model)
        self.owner, self.verify, self.replay = owner, verify, replay
        self.prior = None
        self.windows = {account: windows for account, (windows, _) in readings.items()}
        samples = [n for _, work in readings.values() for n in work]
        self.expected = statistics.median(samples) if samples else 0
        self.work = self.expected if owner else max(replay, self.expected)
        self.accepted = False
        self.reason = ""

    def _worth_moving(self, dest, active):
        if not self.expected or not self.prior or self.prior[0] != self.owner or self.prior[5]:
            return False
        source, target = self.windows[self.owner], self.windows[dest]
        if (
            not source
            or not target
            or any(
                not w.capacity or not w.measured or w.end <= time.time() or not math.isfinite(w.end)
                for w in (*source, *target)
            )
        ):
            return False

        def peak(windows, work):
            return max(w.used + work / w.capacity for w in windows)

        own = (self.work if self.prior[3] == self.group else self.prior[1]) + self.prior[4]
        left = active.get(self.owner, 0) - own
        right = active.get(dest, 0)
        before = peak(source, left + self.work)
        after = max(peak(source, left), peak(target, right + self.work + self.replay))
        cost = max(self.replay / w.capacity for w in target)
        gain = before - after
        return before > 1 and gain > cost and not math.isclose(gain, cost, rel_tol=1e-12)

    def reserve(self, available, fallback):
        with self.conv.store.transaction() as db:
            now = time.time()
            expire_work(db, now)
            # One new sample applies to the other active conversations of that scope and model.
            active = dict(
                db.execute(
                    """SELECT account, SUM(replay + CASE WHEN cohort=? AND ?>0
                                        THEN CASE WHEN tentative THEN MAX(work,?) ELSE ? END ELSE work END)
                                        FROM active_work GROUP BY account""",
                    (self.group, self.expected, self.expected, self.expected),
                )
            )

            self.prior = db.execute(
                "SELECT account,work,expires,cohort,replay,tentative FROM active_work WHERE scope=? AND conversation=?",
                self.key,
            ).fetchone()
            if self.owner:
                gains = [m for m in available if m.account != self.owner and self._worth_moving(m.account, active)]
                available = gains or [m for m in available if m.account == self.owner]
                if not available:
                    return None

            def score(member):
                account = member.account
                reserved = (
                    active.get(account, 0) + self.work + (self.replay if self.owner and account != self.owner else 0)
                )
                windows = self.windows[account]
                if windows is None:  # As good as full: behind each account whose use is known and below its budget.
                    return (1, math.inf, 1.0, reserved)
                projected = max((w.used + (reserved / w.capacity if w.capacity else 0) for w in windows), default=0)
                # An earlier reset breaks ties only among measured fits. A fallback budget
                # still contributes to projected use when none of the fits can be established.
                fit = 0 if windows and all(w.measured and w.capacity for w in windows) else 1
                if projected > 1 or any(w.used >= 1 and not w.capacity for w in windows):
                    fit = 2
                end = min(w.end for w in windows) if fit == 0 else math.inf
                return (fit, end, projected, reserved)

            def rank(m):
                preference, *load = fallback(m)
                return (preference, *score(m), *load)

            member, *others = sorted(available, key=rank)
            self.reason = "only eligible account"
            if others:
                chosen = self.windows[member.account]
                reasons = (
                    "model preference",
                    "expected turn fits the window"
                    if chosen and all(w.capacity for w in chosen)
                    else "alternative is projected over budget",
                    "earlier window end",
                    "lower projected use",
                    "less reserved work",
                )
                self.reason = next(
                    (why for why, a, b in zip(reasons, rank(member), rank(others[0])) if a != b), "pool load tie-break"
                )
            moving = self.owner and member.account != self.owner
            if self.owner:
                self.reason = "peak reduction exceeds full replay cost" if moving else ""
            db.execute(
                "INSERT OR REPLACE INTO active_work VALUES (?,?,?,?,?,?,?,?)",
                (
                    *self.key,
                    member.account,
                    self.work or (self.prior[1] if self.prior else 0),
                    now + ACTIVE_SECONDS,
                    self.group,
                    self.replay if moving else 0,
                    1,
                ),
            )
        return member

    def release(self):
        # An unresolved submission keeps its reservation with its durable intent until recovery or expiry.
        if self.accepted or self.conv.route.intent:
            return
        with self.conv.store.transaction() as db:
            if self.prior:
                db.execute("INSERT OR REPLACE INTO active_work VALUES (?,?,?,?,?,?,?,?)", (*self.key, *self.prior))
            else:
                db.execute("DELETE FROM active_work WHERE scope=? AND conversation=?", self.key)
