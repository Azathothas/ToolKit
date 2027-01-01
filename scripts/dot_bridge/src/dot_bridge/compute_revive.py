# SPDX-License-Identifier: 0BSD
"""A machine that this PC ended stays ended.

The service takes a renewal for a deleted machine, too. Its end still lies in the future, and the same machine then runs
again with a new grant (measured on 31 December 2026). A renewal can be on its way while a command or the timer ends the
machine. So the one who ends it waits for a renewal that was sent."""

import time
from contextlib import contextmanager, suppress

from filelock import Timeout

from .compute_draft import FAILURES, side_lock
from .compute_record import step
from .errors import BridgeError

# A request waits at most 20 s for its answer.
SENT_S = 30


# --- a renewal that is on its way ---------------------------------------------------------------------------


@contextmanager
def sending(manager, worker):
    """Held while a renewal is asked for and read back. It never waits: the journal names a second sender."""
    lock = side_lock(manager, worker, "renewal", wait=0)
    try:
        lock.acquire()
    except (Timeout, OSError):
        lock = None  # Another renewal runs, or the volume is full. Neither may hold a renewal back.
    try:
        yield
    finally:
        if lock is not None:
            lock.release()


def on_its_way(member):
    """The journal names a request that has no answer yet and can still arrive."""
    sent = member.get("renewal") or {}
    return bool(
        sent.get("dispatched")
        and "verified_grant" not in sent
        and ("failure_type" not in sent or sent.get("unanswered"))
        and 0 <= time.time() - sent.get("attempt_at", 0) < SENT_S
    )


def wait_for_renewal(manager, worker, row):
    """Right before the discard. The stored state already keeps every new renewal from being sent."""
    from .compute_lifecycle import grant_deadline
    from .upstream import current_deadline

    until, read_at = time.monotonic() + SENT_S, 0
    while True:
        member = (manager.record(worker) or {}).get("compute") or {}
        try:
            with side_lock(manager, worker, "renewal", wait=0):
                free = True
        except Timeout:
            free = False
        except OSError:
            free = True
        if free and not on_its_way(member):
            return
        now = time.monotonic()
        if now >= until:
            return  # Its time is over. The looks of the timer find a machine that it brings back.
        step("waiting for a renewal that was already sent")
        if free and now >= read_at:
            # The answer was lost, or its program ended. A later end shows that the request has arrived.
            read_at = now + 3
            with suppress(*FAILURES):
                if grant_deadline(manager, row) > member["renewal"]["observed_grant"]:
                    return
        limit = current_deadline()
        if limit is not None and time.monotonic() + 1 >= limit:
            raise BridgeError(
                "A renewal of this lease is still on its way. The lease timer ends the machine after it.",
                code="cleanup_pending",
                details={"cleanup_wait": True},
            )
        time.sleep(0.25)
