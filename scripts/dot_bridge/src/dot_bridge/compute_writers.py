"""Local writers and retirement share the short lease state lock at admission."""

import os
import re
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

from filelock import Timeout

from .compute_draft import state
from .errors import BridgeError


# A CLI guard can hand the decision to the same request in a worker thread.
# Its copied context carries the marker. A different request or process cannot use it.
_inspections = ContextVar("lease_inspections", default=())


@contextmanager
def activity(manager, worker, action):
    """One kernel lock per writer, so independent copies and sessions run concurrently."""
    group = "inspection" if action == "inspection" else "writer"
    kind = f"{group}-{action}-{os.getpid()}-{uuid.uuid4().hex}"
    lock = manager._lease_lock(worker, kind)
    with state(manager, worker):
        row = manager.record(worker)
        if not row:
            raise BridgeError(
                f"No lease {worker} in this profile. Run dot_bridge compute list.", code="no_active_record"
            )
        if row.get("state") != "running":
            raise BridgeError(
                f"The lease is no longer running. Check dot_bridge compute status {worker}.", code="lease_closing"
            )
        if group == "inspection":
            require_idle(manager, worker)
        elif active(manager, worker, "inspection"):
            raise BridgeError(
                f"Retirement is inspecting this lease. Check dot_bridge compute status {worker}.", code="lease_closing"
            )
        lock.acquire()
    token = None
    try:
        if group == "inspection":
            identity = (os.getpid(), lock.lock_file)
            token = _inspections.set((*_inspections.get(), identity))
        yield
    finally:
        if token is not None:
            _inspections.reset(token)
        lock.release()
        # The next probe can remove this unique marker if another state decision is in progress.
        with suppress(Timeout), state(manager, worker, wait=0):
            Path(lock.lock_file).unlink(missing_ok=True)


def active(manager, worker, group, *, except_own=False):
    """Probe while holding the state lock. A killed process leaves at most an unlocked file."""
    prefix = f"{worker}.{group}-"
    for path in manager.path.parent.iterdir():
        if not path.name.startswith(prefix):
            continue
        marker = re.fullmatch(r"(.+)-([1-9][0-9]*)-[0-9a-f]{32}\.lock", path.name[len(prefix) :], flags=re.DOTALL)
        if marker is None:
            continue
        kind = path.stem.removeprefix(worker + ".")
        lock = manager._lease_lock(worker, kind)
        if except_own and (os.getpid(), lock.lock_file) in _inspections.get():
            continue
        try:
            with lock:
                pass
        except Timeout:
            action, pid = marker.groups()
            return f"{action} (process {pid})"
        path.unlink(missing_ok=True)
    return None


def require_idle(manager, worker):
    """Called under the state lock, before committing retirement or beginning its inspection."""
    if running := active(manager, worker, "writer"):
        raise BridgeError(
            f"A local {running} is still running. The lease stays open. Repeat the retirement command after it finishes.",
            code="lease_writer_active",
        )
    if active(manager, worker, "inspection", except_own=True):
        raise BridgeError(
            f"Another retirement is inspecting this lease. Check dot_bridge compute status {worker}.",
            code="lease_closing",
        )
