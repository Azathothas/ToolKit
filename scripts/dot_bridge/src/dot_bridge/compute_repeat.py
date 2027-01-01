# SPDX-License-Identifier: 0BSD
"""Repeat a step of `compute up` after a fault of the moment, for a bounded time and always on the same machine.

Repeated are reads, checks and requests that provably did not reach the service. A request to create a machine whose
reply was lost is never sent again: the first one can have made the machine."""

import math
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import make_directory
from .compute_errors import InventoryReadError, Outcome, classify_failure
from .compute_record import holder, waiting
from .errors import CloudEnvBusyError
from .upstream import current_deadline

# Pauses between the tries of one step, in seconds.
WAITS = (1, 3, 7, 15)
_say = ContextVar("compute_repeat_say", default=None)


@contextmanager
def telling(say):
    """Where the repetitions are told while this start runs."""
    token = _say.set(say)
    try:
        yield
    finally:
        _say.reset(token)


def tell(text):
    if (say := _say.get()) is not None:
        say(text)


EVERY_S = 60


@contextmanager
def minutes(say):
    """One line a minute for a user who waits: what this command does, for how long, and how long it usually takes. A
    thread of its own says it, because one single call of the service can take all that time."""
    if say is None:
        yield
        return
    now, end = {"say": say}, threading.Event()

    def tick():
        while not end.wait(EVERY_S):
            what, since, usual = now.get("phase") or (None, 0, None)
            if what is None:
                continue
            step = f": {now['step']}" if now.get("step") not in (None, "starting") else ""
            spent = max(1, round((time.monotonic() - since) / 60))
            usually = f" (usually {usual})" if usual else ""
            what = what() if callable(what) else what
            try:
                say(f"Still {what}{step}, {spent} min so far{usually}")
            except Exception:  # noqa: BLE001 - a closed terminal never ends the start
                return

    token = waiting.set(now)
    thread = threading.Thread(target=tick, daemon=True, name="compute-up-minutes")
    thread.start()
    try:
        yield
    finally:
        end.set()
        thread.join(5)  # So that no line comes after the result.
        waiting.reset(token)


def phase(what, usual=None):
    """The long part that begins now, or None after it. Its steps (compute_record.step) are named with it.

    `what` is a text, or a function that gives the text of the present minute."""
    if (now := waiting.get()) is not None:
        now.update(phase=(what, time.monotonic(), usual), step=None)


@contextmanager
def meanwhile(what):
    """A wait inside a long part, or before it. After it the line speaks of that part again."""
    now = waiting.get()
    before = (now or {}).get("phase")
    phase(what)
    try:
        yield
    finally:
        if now is not None:
            now.update(phase=before, step=None)


def at_once(text):
    """One line for a user who begins to wait now."""
    if (now := waiting.get()) is not None:
        with suppress(OSError, ValueError):  # A closed terminal never ends the command.
            now["say"](text)


def held_by(path):
    """(what holds the lock at `path`, who that is, its note). Only a build leaves a note (compute_record.noted).
    Without one it can also be a short look of the lease timer."""
    held = holder(path)
    if not held:
        return "command", "", None
    return "build", f" (process {held['pid']}, since {datetime.fromtimestamp(held['since'], UTC):%H:%M} UTC)", held


def is_held(path):
    """Another holder has the lock at `path` now."""
    if not path.exists():
        return False
    try:
        with FileLock(str(path), timeout=0):
            return False
    except Timeout:
        return True


def _ahead(line, mine):
    """The tickets before `mine` whose owners still live. The caller holds the register lock of this line."""
    ahead = []
    for ticket in sorted(line.glob("*.ticket")):
        if mine is not None and ticket.name >= mine.name:
            break
        try:
            with FileLock(str(ticket), timeout=0):
                pass
        except Timeout:
            ahead.append(ticket)
            continue
        ticket.unlink(missing_ok=True)  # Its owner ended without taking it along.
    return ahead


class _Place:
    """One caller in the line for the lock at `path`.

    A ticket is a file that its owner keeps locked, so the end of a process gives its place up. Numbers are given, dead
    tickets removed and the lock taken only under the register lock. So nobody passes the first one."""

    def __init__(self, path):
        self.lock = FileLock(str(path))
        self.line = path.with_suffix(".queue")
        self.ticket = self.held = self.guard = None

    def look(self):
        """The place in the line, or 0 if the lock is taken now."""
        with self.register():
            ahead = _ahead(self.line, self.ticket)
            if not ahead:
                with suppress(Timeout):
                    self.held = self.lock.acquire(timeout=0)
                    return 0
            if self.ticket is None:
                self.ticket = self.line / f"{int(ahead[-1].stem) + 1 if ahead else 1:08d}.ticket"
                self.guard = FileLock(str(self.ticket))
                self.guard.acquire(timeout=0)
            return len(ahead) + 1

    def register(self):
        make_directory(self.line, parents=True, exist_ok=True)
        return FileLock(str(self.line / "register.lock")).acquire(poll_interval=0.01)

    def leave(self):
        if self.ticket is not None:
            with self.register():
                self.guard.release()
                self.ticket.unlink(missing_ok=True)


def take(path, timeout_s, *, typical_s=None, pause=time.sleep, quiet_s=0):
    """The lock at `path`, in the order of arrival. If another process has it, a user who waits reads that at once
    (or after `quiet_s`), with the place in the line, and then each minute. `typical_s`: how long one build usually
    holds it, for the likely time of the wait."""
    path = Path(path)
    end, began, wait = time.monotonic() + timeout_s, time.monotonic(), 0.05
    turn = _Place(path)
    if not turn.line.exists():  # Nobody ever waited here.
        with suppress(Timeout):
            return turn.lock.acquire(timeout=0)
    try:
        place = turn.look()
        if not place:
            return turn.held
        what, who, note = held_by(path)

        def standing():
            text = f"place {max(1, place)} in the line"
            if typical_s is None or (note is None and place == 1):
                return text
            spent = time.time() - note["since"] if note else 0
            left = (place - 1) * typical_s + max(60, typical_s - spent)
            return f"{text}, about {math.ceil(left / 60)} min to wait"

        told = None
        with meanwhile(lambda: f"waiting for another {what} of this profile, {standing()}"):
            while place:
                if time.monotonic() >= end:
                    raise Timeout(str(path))
                if note is None:  # The note comes a moment after the lock.
                    what, who, note = held_by(path)
                if place != told and time.monotonic() - began >= quiet_s:
                    if told is None:
                        at_once(
                            f"Another {what} of this profile is running{who}; this one starts after it: {standing()}"
                        )
                    else:
                        what, who, note = held_by(path)
                        at_once(f"Now {standing()}")
                    told = place
                pause(min(wait, max(0.01, end - time.monotonic())))
                wait = min(1.0, wait * 1.3)
                place = turn.look()
        return turn.held
    finally:
        turn.leave()


def momentary(exc):
    """The same step can work in a moment: no connection, a server error, or a list of computers that came in part.
    Capacity is no fault of the moment: the local pause decides about it."""
    if isinstance(exc, CloudEnvBusyError) or getattr(exc, "status_code", None) == 409:
        return False
    if isinstance(exc, InventoryReadError) and exc.__cause__ is None:
        return True
    return classify_failure(exc) == Outcome.TRANSIENT


def cause_text(exc):
    from .compute_errors import stderr_detail

    return (stderr_detail(str(getattr(exc, "compute_public_detail", exc))) or type(exc).__name__)[:160].rstrip(".")


def steady(step, call, *, safe=momentary):
    """The result of `call`. Its last failure is raised as it is, with the number of tries."""
    for attempt, pause in enumerate((*WAITS, None), 1):
        try:
            return call()
        except Exception as exc:
            late = pause is None or time.monotonic() + pause >= (current_deadline() or float("inf"))
            if late or not safe(exc):
                if attempt > 1:
                    exc.compute_tries = attempt
                raise
            tell(f"{step} failed ({cause_text(exc)}). Trying again in {pause} s ({attempt + 1} of {len(WAITS) + 1})")
        time.sleep(pause)
