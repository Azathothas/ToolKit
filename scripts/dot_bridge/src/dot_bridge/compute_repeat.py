# SPDX-License-Identifier: 0BSD
"""Repeat a step of `compute up` after a fault of the moment, for a bounded time and always on the same machine.

Repeated are reads, checks and requests that provably did not reach the service. A request to create a machine whose
reply was lost is never sent again: the first one can have made the machine."""

import time
from contextlib import contextmanager
from contextvars import ContextVar

from .compute_errors import InventoryReadError, Outcome, classify_failure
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
