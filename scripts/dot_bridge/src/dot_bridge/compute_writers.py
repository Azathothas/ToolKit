"""Local writers and retirement share the short lease state lock at admission."""

import json
import os
import re
import uuid
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

from filelock import Timeout

from .compute_exchange import host_command
from .compute_draft import state
from .errors import BridgeError


# A CLI guard can hand the decision to the same request in a worker thread.
# Its copied context carries the marker. A different request or process cannot use it.
_inspections = ContextVar("lease_inspections", default={})


_end_sessions = ContextVar("end_ssh_sessions", default=False)
SSH = {"SSH", "SSH-container"}
END_SESSIONS = "Repeat retirement with --yes to end it."


@contextmanager
def end_sessions():
    token = _end_sessions.set(True)
    try:
        yield
    finally:
        _end_sessions.reset(token)


def check_sessions(manager, worker, row, sessions, advice=END_SESSIONS):
    from .compute_draft import proof
    from . import compute_ssh_work
    from .compute_guest import direct
    from .compute_errors import printable

    try:
        proof(manager, worker, row, running=True)
    except BridgeError as exc:
        if exc.details.get("reason") == "machine_deleted":
            return
        raise
    source = Path(compute_ssh_work.__file__).read_text(encoding="utf-8")
    for action in sessions:
        member = row["compute"]
        host = action == "SSH-container" and "guest_options" in member
        endpoint = member.get("host_ssh" if host else "ssh") or {}
        argv = ["python3", "-IB", "-c", source, str(endpoint.get("pid") or 0), str(endpoint.get("birth", ""))]
        try:
            if "guest_options" in member and not host:
                reply = direct(manager, row, argv, timeout_ms=10000)
            else:
                reply = host_command(manager, row, argv, timeout_ms=10000)
            labels = json.loads(reply["stdout"])
            if (
                reply.get("exit_code") != 0
                or not isinstance(labels, list)
                or not all(isinstance(s, str) for s in labels)
            ):
                raise ValueError
        except Exception as exc:
            raise BridgeError(
                f"Could not inspect the open SSH session. The lease stays open. Check dot_bridge compute status {worker}.",
                code="unsaved_unknown",
            ) from exc
        if labels:
            raise BridgeError(
                f"SSH is running {', '.join(printable(s) for s in labels)}. {advice}",
                code="ssh_command_active",
            )


def may_end_sessions(row):
    source = row["compute"].get("saved_source")
    return _end_sessions.get() or (isinstance(source, dict) and source.get("allow_ssh_loss") is True)


def begin_cleanup(row):
    allowed = may_end_sessions(row)
    if row["state"] == "running":
        member = row["compute"]
        member.pop("allow_ssh_loss", None)
        # A login can disconnect during the copy and leave a terminal
        # multiplexer behind. The next process must inspect the same planes.
        planes = {
            plane
            for (pid, _), (worker, sessions) in _inspections.get().items()
            if pid == os.getpid() and worker == member.get("generation")
            for plane in sessions
        }
        if planes:
            member["closing_ssh_planes"] = sorted(planes)
    row["state"] = "cleanup_pending"
    if allowed:
        row["compute"]["allow_ssh_loss"] = True


def check_final_copy(manager, worker, row):
    if row["compute"].get("allow_ssh_loss") or may_end_sessions(row):
        return
    with state(manager, worker):
        planes = row["compute"].get("closing_ssh_planes", ())
        sessions = [action for action in SSH if action in planes or active(manager, worker, "writer", only=action)]
    if sessions:
        try:
            check_sessions(manager, worker, row, sessions)
        except Exception:
            if row["compute"].get("final_copy"):
                row["compute"]["final_copy"] = False
                manager._store(worker, row)
            raise


@contextmanager
def activity(manager, worker, action, *, allow_ssh_loss=False, exclusive=False, clone_seconds=None):
    """One kernel lock per writer, so independent copies and sessions run concurrently.

    An inspection may open another one for the same request, as `compute down` does. `exclusive` refuses that too.
    `verified-copy` keeps every writer and every retirement away from the disk that holds the only other copy."""
    groups = {"inspection": ("inspection",), "verified-copy": ("inspection", "writer")}.get(action, ("writer",))
    marker = f"{action}-{os.getpid()}-{uuid.uuid4().hex}"
    if clone_seconds is not None:
        marker = f"clone-{clone_seconds}-{marker}"
    locks = [manager._lease_lock(worker, f"{group}-{marker}") for group in groups]
    sessions, inspecting = [], action == "inspection"
    with ExitStack() as held:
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
            if "inspection" in groups:
                if (exclusive or not inspecting) and active(manager, worker, "inspection"):
                    raise BridgeError(
                        f"Another retirement inspection is open for {worker}. Wait for it to finish before retrying.",
                        code="lease_inspection_active",
                    )
                require_idle(manager, worker)
                if inspecting and (clone_seconds is not None or not (allow_ssh_loss or _end_sessions.get())):
                    sessions = [plane for plane in SSH if active(manager, worker, "writer", only=plane)]
                    if sessions and clone_seconds is not None:
                        raise BridgeError(
                            f"An open SSH session on {worker} can still write. Close it and resume the clone.",
                            code="lease_writer_active",
                        )
            elif inspection := active(manager, worker, "inspection"):
                if match := re.match(r"clone-([0-9]+)-inspection", inspection):
                    raise BridgeError(
                        f"Clone in its last pass, about {match[1]} s. Retry the login after it finishes.",
                        code="lease_closing",
                    )
                raise BridgeError(
                    f"Retirement is inspecting this lease. Check dot_bridge compute status {worker}.",
                    code="lease_closing",
                )
            for lock in locks:
                held.enter_context(lock)
        token = None
        try:
            if inspecting:
                identity = (os.getpid(), locks[0].lock_file)
                token = _inspections.set({**_inspections.get(), identity: (worker, tuple(sessions))})
                if row["compute"].get("pending_job_starts"):
                    from .compute_job import reconcile_starts

                    reconcile_starts(manager, worker, row, cancel=bool(allow_ssh_loss or _end_sessions.get()))
            if sessions:
                advice = "Finish it and repeat the command." if exclusive else END_SESSIONS
                check_sessions(manager, worker, row, sessions, advice)
            yield
        finally:
            if token is not None:
                _inspections.reset(token)
            held.close()
            # The next probe can remove this unique marker if another state decision is in progress.
            with suppress(Timeout), state(manager, worker, wait=0):
                for lock in locks:
                    Path(lock.lock_file).unlink(missing_ok=True)


def active(manager, worker, group, *, except_own=False, only=None):
    """Probe while holding the state lock. A killed process leaves at most an unlocked file."""
    prefix = f"{worker}.{group}-"
    for path in manager.path.parent.iterdir():
        if not path.name.startswith(prefix):
            continue
        marker = re.fullmatch(r"(.+)-([1-9][0-9]*)-[0-9a-f]{32}\.lock", path.name[len(prefix) :], flags=re.DOTALL)
        if marker is None:
            continue
        if only is not None and marker[1] != only:
            continue
        if group == "writer" and only is None and marker[1] in SSH:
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
