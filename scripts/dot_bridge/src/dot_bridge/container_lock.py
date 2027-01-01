# SPDX-License-Identifier: 0BSD
"""Profile queue gate and durable, account-scoped compute reservations.

A fork and owned drafts have independent slots. A process exit or an elapsed
timer never releases a compute reservation. Backoff begins on capacity refusal.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import secrets
import socket
import sys
import time
from pathlib import Path
from typing import Any

from filelock import Timeout

from .profile_locks import FileLock
from .errors import BridgeError, CloudEnvBusyError
from .fileio import _ensure_private_dir, read_shared, retry_sharing_violation

LOCK_FILE = "managed-container.json"
COOLDOWN_FILE = "cloud-cooldown.json"
# How long a refused caller's request for the slot stays valid.
WANTED_S = 10.0
COOLDOWN_MIN_S = 5.0
COOLDOWN_MAX_S = 600.0
# A held (live) container has no known end; the caller should close it or check back.
HELD_RETRY_S = 120
SLOT_HELD_BY = "The managed container slot is held by"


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
        # An inaccessible process is not evidence of death. Use the same
        # Windows check as the durable reservation verifier.
        from .worker_plane import _process_start

        return _process_start(pid) != ""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def compute_root(home: Path, asb: Any) -> Path:
    """Real ASB clients always supply their account-pinning auth manager."""
    if not hasattr(asb, "auth"):
        # Injected offline clients have no external account or shared user state.
        return Path(home) / ".dot_bridge" / "compute" / "offline"
    credentials = asb.auth.read(refresh_if_expired=False)
    identity = credentials.account_id
    if not isinstance(identity, str) or not identity.strip():
        raise BridgeError("Cannot verify compute account.", code="environment_unverified")
    account = hashlib.sha256(identity.encode()).hexdigest()
    base = Path.home() / ".dot_bridge" / "compute"
    member = getattr(getattr(credentials, "claims", None), "chatgpt_user_id", None)
    if not isinstance(member, str) or not member.strip():
        # Unresolved identities share the historical workspace reservation.
        return base / account
    return base / "members" / hashlib.sha256(member.encode()).hexdigest() / account


def workspace_root(root):
    if root.parent.parent.name == "members":
        return root.parents[2] / root.name
    return root


def draft_mutex(root):
    root = workspace_root(root)
    _ensure_private_dir(root)
    return FileLock(str(root / "draft.lock"), timeout=15)


class ContainerLock:
    """The profile's managed-container lock and cool-down record."""

    @classmethod
    def compute(cls, root, config_id=None):
        name = "fork" if config_id is None else "draft-" + hashlib.sha256(config_id.encode()).hexdigest()
        workspace = workspace_root(root)
        if config_id is not None:
            root = workspace
        elif workspace != root and not (root / name / LOCK_FILE).exists():
            # Honor an outstanding pre-upgrade fork, including its remaining backoff.
            legacy = cls(workspace / name, durable=True)
            if legacy.path.exists() or legacy.cooldown_path.exists() and legacy.cooldown_left() > 0:
                return legacy
        return cls(root / name, durable=True)

    def __init__(self, home: Path, *, clock=_now, durable=False) -> None:
        self.durable = durable
        self.dir = Path(home) if durable else Path(home) / ".dot_bridge"
        self.path = self.dir / LOCK_FILE
        self.cooldown_path = self.dir / COOLDOWN_FILE
        self.clock = clock
        self.mutex = FileLock(str(self.dir / (LOCK_FILE + ".mutex")), timeout=10)
        self.host = socket.gethostname()

    # --- files ---

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(read_shared(path))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise BridgeError("Unreadable compute reservation.", code="invalid_registry") from exc
        if not isinstance(data, dict):
            raise BridgeError("Invalid compute reservation.", code="invalid_registry")
        return data

    def _write(self, path: Path, data: dict[str, Any]) -> None:
        from .sessions import _atomic_write_json

        _atomic_write_json(path, data)

    # --- lock ---

    def _stale(self, rec: dict[str, Any]) -> str | None:
        if self.durable or rec.get("state") == "stopping":
            return None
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

    def want(self) -> None:
        """Ask the holder for the slot. Callers in other profiles cannot see each other's queue."""
        try:
            with self.mutex.acquire(timeout=0):
                rec = self._cooldown()
                now = self.clock()
                if self.path.exists() and not 0 <= now - rec.get("wanted_at", 0) < WANTED_S / 4:
                    self._write(self.cooldown_path, {**rec, "wanted_at": now})
        except (OSError, BridgeError):
            # The refusal stands without the request.
            return

    def wanted(self) -> float | None:
        """When a caller last asked, if that was in the last seconds and after the current holder took the slot."""
        try:
            asked = self._cooldown().get("wanted_at")
            since = (self._read(self.path) or {}).get("since")
        except BridgeError:
            return None
        if type(asked) not in (int, float) or type(since) not in (int, float):
            return None
        return asked if asked > since and 0 <= self.clock() - asked < WANTED_S else None

    def owns(self, worker):
        rec = self.holder()
        return bool(
            rec
            and any(entry.get("session") == worker == entry.get("worker") for entry in (rec, *rec.get("retiring", [])))
        )

    def acquire(
        self,
        *,
        client: str,
        session: str,
        worker: str,
        timeout: float = 10,
        retiring=None,
        generation=None,
        profile_home=None,
    ) -> dict[str, Any]:
        """Take the slot for `worker` or refuse at once with cloud_env_busy (holder, retry_after_s). The
        same session and worker re-acquire idempotently."""
        try:
            if self.durable:
                _ensure_private_dir(self.dir)
            with self.mutex.acquire(timeout=timeout):
                rec = self._read(self.path)
                if retiring is not None and (not self.durable or rec != retiring):
                    raise CloudEnvBusyError("Draft reservation changed. Run dot_bridge env gc.", retry_after=5)
                if rec is not None and retiring is None:
                    stale = self._stale(rec)
                    same = rec.get("session") == session and rec.get("worker") == worker
                    if not stale and (not same or self.durable or rec.get("state") == "stopping"):
                        if self.durable:
                            self.want()
                        raise self._busy(rec, profile_home)
                wait = self.cooldown_left()
                if wait > 0:
                    raise CloudEnvBusyError("Cloud capacity temporarily unavailable.", retry_after=math.ceil(wait))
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
                if generation:
                    new.update(generation_id=generation, slot_id=secrets.token_hex(16))
                if self.durable:
                    new.pop("host_hash")
                    new.pop("pid")
                if retiring:
                    # A new server admission never erases a predecessor's outstanding deletion receipt.
                    previous = dict(retiring)
                    new["retiring"] = [*previous.pop("retiring", []), previous]
                self._write(self.path, new)
                return new
        except Timeout as exc:
            from .lock_holder import refusal

            raise CloudEnvBusyError(
                f"Another process is taking the cloud container slot right now. {refusal(exc.lock_file)}",
                retry_after=10,
            ) from exc

    def held_s(self, rec: dict[str, Any]) -> int:
        since = rec.get("since")
        return max(0, int(self.clock() - since)) if type(since) in (int, float) else 0

    def _busy(self, rec: dict[str, Any], profile_home=None) -> CloudEnvBusyError:
        """Name the holder, how long it has held the slot, and the step that frees it."""
        held = self.held_s(rec)
        stopping = rec.get("state") == "stopping"
        who = str(rec.get("holder"))
        if not self.durable:
            who += f" (worker {rec.get('worker')!r})"
        if stopping:
            what = f"{SLOT_HELD_BY} {who}. Its container stop is unverified for {held} s. Run dot_bridge env gc."
        elif self.durable:
            what = (
                f"{SLOT_HELD_BY} {who} for {held} s, possibly in another profile. "
                "If that worker is done, close it with worker_close in its own session. "
                "If its process is gone, run dot_bridge env gc."
            )
        else:
            what = (
                f"{SLOT_HELD_BY} {who} for {held} s. If that worker is done, close it with worker_close, "
                f"or retry in about {HELD_RETRY_S} s."
            )
        from .slot_holders import contention, reservation_text

        info = contention(self, rec, profile_home)
        err = CloudEnvBusyError(what + " " + reservation_text(info), retry_after=HELD_RETRY_S)
        err.details.update({k: v for k, v in info.items() if k != "holder"})
        err.details = {**err.details, "holder": who, "held_s": held, "state": rec.get("state", "held")}
        if not self.durable:
            err.details.update(holder=rec.get("holder"), worker=rec.get("worker"))
        return err

    def released(self, session, worker):
        """Reconcile a successful unlink followed by a failed registry commit."""
        if not self.durable:
            return False
        with self.mutex:
            rec = self._read(self.path)
            if rec and any(
                entry.get("session") == session and entry.get("worker") == worker
                for entry in (rec, *rec.get("retiring", []))
            ):
                return False
            receipt = self._cooldown()
            return receipt.get("last_release") == [session, worker] or (
                session == worker and worker in receipt.get("unsettled", [])
            )

    def settled(self, worker):
        """A successor can release before an interrupted lease removal is retried."""
        if not self.durable or not self.dir.name.startswith("draft-"):
            return
        with self.mutex:
            receipt = self._cooldown()
            pending = receipt.get("unsettled", [])
            if worker in pending:
                pending.remove(worker)
                self._write(self.cooldown_path, receipt)

    def release(
        self, *, session: str, worker: str, stopped: bool, provisioned: bool = True, slot_id=None, generation=None
    ) -> str:
        """Release this worker's lock: deleted when the container is confirmed stopped, else marked
        `stopping` until verified cleanup.
        Returns released, stopping or not_held."""
        try:
            with self.mutex:
                rec = self._read(self.path)
                if rec is None:
                    return "not_held"
                if rec.get("slot_id") != slot_id or rec.get("generation_id") != generation:
                    return "not_held"
                others = rec.pop("retiring", [])
                if rec.get("session") != session or rec.get("worker") != worker:
                    if not self.durable or not stopped:
                        return "not_held"
                    remaining = [
                        item for item in others if item.get("session") != session or item.get("worker") != worker
                    ]
                    if len(remaining) != len(others) - 1:
                        return "not_held"
                    others = [*remaining, rec]
                if self.durable and (stopped or not provisioned):
                    receipt = self._cooldown()
                    receipt["last_release"] = [session, worker]
                    if provisioned and self.dir.name.startswith("draft-") and session == worker:
                        pending = receipt.setdefault("unsettled", [])
                        if worker not in pending:
                            pending.append(worker)
                    self._write(self.cooldown_path, receipt)
                elif provisioned and rec.get("state") != "stopping":
                    self.note_close()
                if stopped or not provisioned:
                    if others:
                        current = others.pop()
                        if others:
                            current["retiring"] = others
                        self._write(self.path, current)
                    else:
                        # A concurrent holder() poll can briefly block deletion on Windows.
                        # Keep the mutex through retries so a successor cannot take this slot.
                        retry_sharing_violation(lambda: self.path.unlink())
                    return "released"
                if others:
                    rec["retiring"] = others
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
        return 0.0

    def cooldown_left(self, rec=None) -> float:
        if rec is None:
            rec = self._cooldown()
        until = rec.get("retry_at", 0)
        now = self.clock()
        start = rec.get("refused_at", until - COOLDOWN_MAX_S)
        # A wall clock rollback must not renew the delay at each poll. Across a
        # reboot (or a legacy record), a future observation is no longer usable.
        elapsed = now - start
        if "refused_mono" in rec:
            steady = time.monotonic() - rec["refused_mono"]
            if steady >= 0:
                # Ignore sub-second differences between the two samples.
                elapsed = steady if elapsed < 0 else max(math.floor(steady), elapsed)
        if elapsed < 0:
            return 0.0
        return max(0.0, min(COOLDOWN_MAX_S, until - start) - elapsed)

    def retire_cooldown(self, expected):
        """Remove only a spent veto. Keep the estimate and all release receipts."""
        with self.mutex.acquire(timeout=0):
            rec = self._cooldown()
            if rec != expected or self.cooldown_left(rec) > 0:
                return False
            if "retry_at" in rec:
                rec.pop("retry_at")
                self._write(self.cooldown_path, rec)
            return True

    def note_close(self) -> None:
        rec = self._cooldown()
        rec["last_close_at"] = self.clock()
        self._write(self.cooldown_path, rec)

    def note_refused(self, retry_after=None) -> int:
        """Back off on repeated capacity signals only. Never delay unrelated slots."""
        with self.mutex:
            rec = self._cooldown()
            now = self.clock()
            previous = self.cooldown_estimate() if 0 <= now - rec.get("refused_at", 0) < COOLDOWN_MAX_S else 0
            delay = min(COOLDOWN_MAX_S, max(COOLDOWN_MIN_S, 2 * previous, retry_after or 0))
            rec.update(estimate_s=delay, refused_at=now, retry_at=now + delay, refused_mono=time.monotonic())
            self._write(self.cooldown_path, rec)
            return math.ceil(delay)

    def note_provisioned(self, started_at: float) -> None:
        with self.mutex:
            rec = self._cooldown()
            if "refused_at" in rec and rec["refused_at"] <= started_at:
                for name in ("refused_at", "retry_at", "estimate_s", "refused_mono"):
                    rec.pop(name, None)
                self._write(self.cooldown_path, {**rec, "last_ok_at": started_at})

    def status(self) -> dict[str, Any]:
        rec = self.holder()
        out: dict[str, Any] = {"held": rec is not None, "cool_down_estimate_s": int(self.cooldown_estimate())}
        if rec is not None:
            out.update(holder=rec.get("holder"), worker=rec.get("worker"), state=rec.get("state"))
        left = self.cooldown_left()
        if left > 0:
            out["cool_down_left_s"] = math.ceil(left)
            out["cool_down_reason"] = "capacity_refused"
            out["cool_down_age_s"] = max(0, int(self.cooldown_estimate() - left))
        return out


def _hash(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
