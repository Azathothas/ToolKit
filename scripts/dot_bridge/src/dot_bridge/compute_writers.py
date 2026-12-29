"""Local writers and retirement share the short lease state lock at admission."""

import os
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

from filelock import Timeout

from .compute_draft import state
from .errors import BridgeError


@contextmanager
def activity(manager, worker, action):
    """One kernel lock per writer, so independent copies and sessions run concurrently."""
    group = "inspection" if action == "inspection" else "writer"
    kind = f"{group}-{action}-{os.getpid()}-{uuid.uuid4().hex}"
    lock = manager._lease_lock(worker, kind)
    with state(manager, worker):
        row = manager.record(worker)
        if not row or row.get("state") != "running":
            raise BridgeError(
                f"The lease is no longer running. Check dot_bridge compute status {worker}.",
                code="lease_closing" if row else "no_active_record",
            )
        if group == "inspection":
            require_idle(manager, worker, saving=False)
        elif active(manager, worker, "inspection"):
            raise BridgeError(
                f"Retirement is inspecting this lease. Check dot_bridge compute status {worker}.", code="lease_closing"
            )
        lock.acquire()
    try:
        yield
    finally:
        lock.release()
        # The next probe can remove this unique marker if another state decision is in progress.
        with suppress(Timeout), state(manager, worker, wait=0):
            Path(lock.lock_file).unlink(missing_ok=True)


def active(manager, worker, group):
    """Probe while holding the state lock. A killed process leaves at most an unlocked file."""
    prefix = f"{worker}.{group}-"
    for path in manager.path.parent.iterdir():
        if not path.name.startswith(prefix) or not path.name.endswith(".lock"):
            continue
        kind = path.stem.removeprefix(worker + ".")
        lock = manager._lease_lock(worker, kind)
        try:
            with lock:
                pass
        except Timeout:
            _, action, pid, _ = kind.split("-")
            return f"{action} (process {pid})"
        path.unlink(missing_ok=True)
    return None


def require_idle(manager, worker, *, saving):
    """Called under the state lock, before committing retirement or beginning its inspection."""
    if running := active(manager, worker, "writer"):
        again = f"dot_bridge compute down {worker}" + (" --save" if saving else "")
        raise BridgeError(
            f"A local {running} is still running. The lease stays open. After it finishes, run {again}.",
            code="lease_writer_active",
        )
