# SPDX-License-Identifier: 0BSD
"""The account's one managed container: a lock every MCP server process of a profile honours, and the
measured cool-down after a close.

The platform admits one container session per account. Every process of a profile (each host's MCP server,
the gateway, scripts) shares `$CODEX_HOME/.dot_bridge`, so the lock lives there:

* `managed-container.json` names the holder (client name, session prefix, pid, worker name) and when it took
  the slot. `acquire` creates it under a file mutex; a held lock refuses at once with `cloud_env_busy`,
  `holder` and `retry_after_s`. `release` deletes it once the container is confirmed stopped (or marks it
  `stopping` when the stop could not be verified).
* A lock is stale, and taken over, when its holder's session lease is free (the process exited), when its
  pid is gone on this machine, or when it has been `stopping` longer than STALE_STOPPING_S.
* `cloud-cooldown.json` keeps the last close time and an estimate of how long the platform keeps the slot
  after a close. A platform refusal raises the estimate to past the refusal; a container that provisions
  lowers it toward what worked. `retry_after_s` comes from it (QA round 3: refused at 116-124 s, fine at
  276 s, while 90 s was documented).

Nothing here holds an id: holder names are the MCP client's own name and an 8-character session prefix.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from . import agent_spec as spec
from .errors import CloudEnvBusyError

LOCK_FILE = "managed-container.json"
COOLDOWN_FILE = "cloud-cooldown.json"
STALE_STOPPING_S = 900.0
# Bounds of the learned cool-down estimate, and the margin added past a refusal.
COOLDOWN_MIN_S = 60.0
COOLDOWN_MAX_S = 600.0
REFUSAL_MARGIN_S = 60.0
# A held (live) container has no known end; the caller should close it or check back.
HELD_RETRY_S = 120


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).isoformat().replace("+00:00", "Z")


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class ContainerLock:
    """The profile's managed-container lock and cool-down record."""

    def __init__(self, home: Path, *, clock=_now) -> None:
        self.dir = Path(home) / ".dot_bridge"
        self.path = self.dir / LOCK_FILE
        self.cooldown_path = self.dir / COOLDOWN_FILE
        self.clock = clock
        self.mutex = FileLock(str(self.dir / (LOCK_FILE + ".mutex")), timeout=10)
        self.host = socket.gethostname()

    # --- files ---

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write(self, path: Path, data: dict[str, Any]) -> None:
        from .sessions import _atomic_write_json

        _atomic_write_json(path, data)

    # --- lock ---

    def _stale(self, rec: dict[str, Any]) -> str | None:
        if rec.get("state") == "stopping" and self.clock() - float(rec.get("since") or 0) > STALE_STOPPING_S:
            return "stopping_too_long"
        session = rec.get("session")
        if isinstance(session, str) and len(session) == 32 and all(c in "0123456789abcdef" for c in session):
            lease = self.dir / "agents" / (session + ".owner")
            if not lease.exists():
                return "owner_gone"
            try:
                with FileLock(str(lease), timeout=0):
                    return "owner_gone"
            except Timeout:
                return None
        if rec.get("host_hash") == _hash(self.host) and not _pid_alive(rec.get("pid")):
            return "pid_gone"
        return None

    def holder(self) -> dict[str, Any] | None:
        """The live lock record (stale ones are reported as None), without taking the mutex."""
        rec = self._read(self.path)
        if rec is None or self._stale(rec):
            return None
        return rec

    def acquire(self, *, client: str, session: str, worker: str, timeout: float = 10) -> dict[str, Any]:
        """Take the slot for `worker` or refuse at once with cloud_env_busy (holder, retry_after_s). The
        same session and worker re-acquire idempotently."""
        try:
            with self.mutex.acquire(timeout=timeout):
                rec = self._read(self.path)
                if rec is not None:
                    stale = self._stale(rec)
                    same = rec.get("session") == session and rec.get("worker") == worker
                    if not stale and not same:
                        raise self._busy(rec)
                wait = self.cooldown_left()
                if wait > 0:
                    raise CloudEnvBusyError(
                        f"A cloud container was closed {int(self._since_close() or 0)} s ago; the platform keeps "
                        f"the account's one slot for about {int(self.cooldown_estimate())} s after a close. Retry "
                        f"in {int(wait)} s.",
                        retry_after=int(wait) + 1,
                    )
                new = {
                    "v": 1,
                    "holder": f"{client or 'unknown'} session {session[:8]}",
                    "session": session,
                    "worker": worker,
                    "pid": os.getpid(),
                    "host_hash": _hash(self.host),
                    "acquired_at": _iso(self.clock()),
                    "state": "held",
                    "since": self.clock(),
                }
                self._write(self.path, new)
                return new
        except Timeout as exc:
            raise CloudEnvBusyError(
                "Another process is taking the cloud container slot right now.", retry_after=10
            ) from exc

    def _busy(self, rec: dict[str, Any]) -> CloudEnvBusyError:
        held = max(0, int(self.clock() - float(rec.get("since") or self.clock())))
        stopping = rec.get("state") == "stopping"
        retry = int(self.cooldown_estimate()) if stopping else HELD_RETRY_S
        what = "is stopping (stop not yet verified)" if stopping else f"has held it for {held} s"
        err = CloudEnvBusyError(
            f"The account's one cloud container is held by {rec.get('holder')} (worker {rec.get('worker')!r}), "
            f"which {what}. Close that worker with agent_close, or retry in about {retry} s.",
            retry_after=retry,
        )
        err.details = {**err.details, "holder": rec.get("holder"), "worker": rec.get("worker")}
        return err

    def release(self, *, session: str, worker: str, stopped: bool, provisioned: bool = True) -> str:
        """Release this worker's lock: deleted when the container is confirmed stopped, else marked
        `stopping` (stale after STALE_STOPPING_S). Records the close for the cool-down either way.
        Returns released, stopping or not_held."""
        try:
            with self.mutex:
                rec = self._read(self.path)
                if rec is None or rec.get("session") != session or rec.get("worker") != worker:
                    return "not_held"
                if provisioned and rec.get("state") != "stopping":
                    self.note_close()
                if stopped or not provisioned:
                    self.path.unlink(missing_ok=True)
                    return "released"
                if rec.get("state") == "stopping":
                    return "stopping"
                rec.update(state="stopping", since=self.clock())
                self._write(self.path, rec)
                return "stopping"
        except Timeout:
            return "not_held"

    # --- cool-down ---

    def _cooldown(self) -> dict[str, Any]:
        return self._read(self.cooldown_path) or {}

    def cooldown_estimate(self) -> float:
        est = self._cooldown().get("estimate_s")
        if isinstance(est, (int, float)) and est > 0:
            return float(min(COOLDOWN_MAX_S, max(COOLDOWN_MIN_S, est)))
        return float(spec.MANAGED_COOL_DOWN_DEFAULT_S)

    def _since_close(self) -> float | None:
        closed = self._cooldown().get("last_close_at")
        return self.clock() - float(closed) if isinstance(closed, (int, float)) else None

    def cooldown_left(self) -> float:
        since = self._since_close()
        if since is None or since < 0:
            return 0.0
        return max(0.0, self.cooldown_estimate() - since)

    def note_close(self) -> None:
        rec = self._cooldown()
        rec["last_close_at"] = self.clock()
        self._write(self.cooldown_path, rec)

    def note_refused(self) -> int:
        """The platform refused a container (session limit). Raises the estimate past this point; returns
        the seconds to wait."""
        rec = self._cooldown()
        since = self._since_close()
        est = self.cooldown_estimate()
        if since is not None and since >= 0:
            est = min(COOLDOWN_MAX_S, max(est, since + REFUSAL_MARGIN_S))
            rec["last_refused_after_s"] = round(since, 1)
        rec["estimate_s"] = est
        self._write(self.cooldown_path, rec)
        return int(max(30.0, est - (since or 0.0)))

    def note_provisioned(self, started_at: float) -> None:
        """A container came up for a spawn made at `started_at`: the cool-down was at most that long."""
        rec = self._cooldown()
        closed = rec.get("last_close_at")
        if not isinstance(closed, (int, float)):
            return
        worked = started_at - float(closed)
        if worked <= 0:
            return
        rec["last_ok_after_s"] = round(worked, 1)
        est = self.cooldown_estimate()
        if worked < est:
            # Lower slowly: one success right after a long wait says little about the platform's minimum.
            rec["estimate_s"] = max(COOLDOWN_MIN_S, worked, est - (est - worked) / 2)
        self._write(self.cooldown_path, rec)

    def status(self) -> dict[str, Any]:
        rec = self.holder()
        out: dict[str, Any] = {"held": rec is not None, "cool_down_estimate_s": int(self.cooldown_estimate())}
        if rec is not None:
            out.update(holder=rec.get("holder"), worker=rec.get("worker"), state=rec.get("state"))
        left = self.cooldown_left()
        if left > 0:
            out["cool_down_left_s"] = int(left) + 1
        return out


def _hash(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
