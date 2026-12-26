# SPDX-License-Identifier: 0BSD
"""Repeat a step of `compute up` after a fault of the moment, for a bounded time and always on the same machine.

Repeated are reads, checks and requests that provably did not reach the service. A request to create a machine whose
reply was lost is never sent again: the first one can have made the machine."""

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

from .compute_errors import InventoryReadError, Outcome, classify_failure
from .compute_record import waiting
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
    now, end = {}, threading.Event()

    def tick():
        while not end.wait(EVERY_S):
            what, since, usual = now.get("phase") or (None, 0, None)
            if what is None:
                continue
            step = f": {now['step']}" if now.get("step") not in (None, "starting") else ""
            spent = max(1, round((time.monotonic() - since) / 60))
            try:
                say(f"Still {what}{step}, {spent} min so far (usually {usual})")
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


def phase(what, usual):
    """The long part that begins now. Its steps (compute_record.step) are named with it."""
    if (now := waiting.get()) is not None:
        now.update(phase=(what, time.monotonic(), usual), step=None)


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

    return (stderr_detail(str(exc)) or type(exc).__name__)[:160].rstrip(".")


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
