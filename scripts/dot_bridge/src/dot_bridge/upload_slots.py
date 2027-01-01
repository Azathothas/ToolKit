# SPDX-License-Identifier: 0BSD
"""One limit for the uploads of all programs of this user on this PC.

With 24 to 28 machines started at once, uploads broke half way (WinError 10035, 10053, 10054): the line was full and
nothing limited how many ran at the same time. `upload_slot` is that limit. It is held for one upload and not for a
whole start. It orders the uploads and never refuses one: whoever waited WAIT_S goes on without a place."""

import random
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import make_directory
from .registry import process as bridge_env

AT_ONCE = 8
MOST = 64
WAIT_S = 120
SETTING = "DOT_BRIDGE_UPLOADS_AT_ONCE"
PAUSES = (2, 5, 10, 20)  # Before the next try of a broken step, each a little longer or shorter by chance.
_held = ContextVar("upload_slot", default=None)  # True: a place. False: it waited and goes on without one.


def at_once():
    """How many uploads may run together. A setting that is no number from 1 to 64 counts as none."""
    text = (bridge_env.get(SETTING) or "").strip()
    digits = text.lstrip("0")
    if not 1 <= len(digits) <= len(str(MOST)) or not (digits.isascii() and digits.isdigit()):
        return AT_ONCE
    places = int(digits)
    return places if places <= MOST else AT_ONCE


def folder():
    return Path.home() / ".dot_bridge" / "uploads"


def _take(places):
    for n in random.sample(range(places), places):
        lock = FileLock(str(folder() / f"{n}.lock"), timeout=0)
        try:
            lock.acquire()
            return lock
        except Timeout:
            continue
    return None


@contextmanager
def upload_slot(wait_s=WAIT_S):
    """A place among the uploads of this user on this PC. Gives True, or False if none became free in `wait_s`.

    A place inside another one of the same thread is the same place. The system frees the place of a program that was
    killed. Never wait for another upload while you hold one."""
    if (outer := _held.get()) is not None:
        yield outer  # Also without a place: nobody waits twice for one upload.
        return
    until, lock = time.monotonic() + wait_s, None
    try:
        make_directory(folder(), mode=0o700, parents=True, exist_ok=True)
        while (lock := _take(at_once())) is None and time.monotonic() < until:
            time.sleep(random.uniform(0.05, 0.25))
    except OSError:
        pass  # Without its folder there is no limit. That is no reason to lose the upload.
    mark = _held.set(lock is not None)
    try:
        yield lock is not None
    finally:
        _held.reset(mark)
        if lock is not None:
            lock.release()


def broken(exc):
    """The connection of an upload broke, or the service answered with a fault of the moment. Not a refusal, and not a
    machine that is away: waiting some seconds does not bring that one back."""
    from .compute_errors import Outcome, classify_failure

    if getattr(exc, "still_running", False):
        return False
    if getattr(exc, "code", None) in ("cloud_env_offline", "cloud_env_busy", "cloud_env_expired"):
        return False
    if (getattr(exc, "details", None) or {}).get("write_access_lost"):
        return False
    return classify_failure(exc) == Outcome.TRANSIENT


def upload(send, *, repeat=True):
    """`send()` in a place of its own, and again after a pause if the connection broke. The place is free meanwhile.

    Only for a step that may run twice, such as writing one whole file. The last failure is raised as it is."""
    from .upstream import current_deadline

    for pause in (*(PAUSES if repeat else ()), None):
        end = current_deadline()
        wait = WAIT_S if end is None else max(0, min(WAIT_S, (end - time.monotonic()) / 2))
        try:
            with upload_slot(wait):
                return send()
        except Exception as exc:
            if pause is None or not broken(exc):
                raise
            pause *= random.uniform(0.7, 1.3)
            if end is not None and time.monotonic() + pause >= end:
                raise
        time.sleep(pause)
