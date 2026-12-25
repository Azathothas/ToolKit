# SPDX-License-Identifier: 0BSD
"""Subagent delegation engine supporting Plane 2 (aeon_child) and Plane 1 (Dot rooms).

Guardrails:
- MAX_DEPTH = 1 (enforced server-side)
- Default MAX_ACTIVE_DELEGATIONS = 8 (configurable via DOT_BRIDGE_MAX_CONCURRENT)
- Bounded FIFO admission wait queue (queues bursts fairly instead of instant rejection)
- Canonical Dot/room cycle and self-delegation prevention
- Per-room serialization lock for mode="room" (prevents shared-thread deadlocks)
- Live thread_id registration + InterruptTurn + ArchiveThread cleanup on cancel/error
- Zero-PII turn analytics recording via AnalyticsLedger

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import collections
import datetime as dt
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filelock import FileLock, Timeout

from . import dot_limits, room_outcome
from .analytics import AnalyticsLedger, ModelCapabilityResolver, _ensure_private_dir, estimate_tokens
from .arguments import check_dot_tier, check_model
from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_ASB_EFFORT, DEFAULT_SANDBOX_MODE, AsbClient, archive_after_turn
from .backend import DotsBackendClient, RoomSendUncertainError, dot_display_label
from .credits import require_codex_credits
from .errors import (
    FORBIDDEN_MESSAGES,
    BridgeError,
    DelegationError,
    UpstreamClientError,
    ValidationError,
    classify_upstream,
    redact_text,
)
from .registry import process as bridge_env
from .room_protocol import RoomUploads, correction_candidate, verify_correction
from .upstream import request_deadline
from .ws import (
    DotsWsClient,
    RoomLiveWatcher,
    RoomTurnResult,
    TurnTiming,
    id_hash,
    settle_room,
    wait_for_room_turn,
)

if TYPE_CHECKING:
    from .responses import Turn

log = logging.getLogger("dot_bridge.room")

MAX_DEPTH = 1
MAX_ACTIVE_DELEGATIONS = 8
MAX_QUEUED_DELEGATIONS = 32
DEFAULT_QUEUE_TIMEOUT = 30.0
MAX_RECORD_HISTORY = 128
DEFAULT_DELEGATE_TIMEOUT = 240.0


ROOM_PRIORITIES = ("interactive", "background")
DEFAULT_BACKGROUND_LOCK_TIMEOUT = 2.0
ROOM_BUSY_RETRY_AFTER = 5.0
ROOM_LOCK_FILE = "room-turn.lock"
ROOM_ABANDONED_FILE = "room-abandoned.json"
ABANDONED_MAX_AGE = 900.0
RECONCILE_ATTEMPTS = 3
RECONCILE_DELAY = 2.0
_TOKEN_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "dot-bridge:room-idempotency")
_RPC_PATH_RE = re.compile(r"/?oaiproto\.[A-Za-z0-9_.]+(?:/[A-Za-z0-9_]+)?")

# Public text per error code. Raw exception text can name internal RPC paths, so it stays in the debug log.
PUBLIC_ERROR_TEXT: dict[str, str] = {
    **FORBIDDEN_MESSAGES,
    "asb_rpc_error": "The Codex cloud backend rejected the request. Retry later.",
    "thread_not_found": "The worker thread no longer exists. Start a new delegation.",
    "usage_limit_exceeded": "The usage limit for this profile is spent. Wait for the reset or use another profile.",
    "backend_error": "The ChatGPT backend request failed. Retry later.",
    "auth_error": "The ChatGPT login is missing or expired. Run `codex login`.",
    "room_busy": "The Dot room is busy with another turn. Retry after it finishes.",
    "room_send_uncertain": "The room message could not be confirmed. Retry with the same idempotency key.",
    "invalid_tool_call": "Invalid client tool request.",
    "internal_error": "The delegation failed unexpectedly. Retry, and check the bridge log if it repeats.",
}
_SAFE_MESSAGE_ERRORS = ("validation_error", "delegation_error", "unknown_id")
ROOM_RESULT_TEXT: dict[str, str] = {
    dot_limits.DAILY: dot_limits.DAILY_MESSAGE,
    "room_turn_failed": "The Dot turn failed. Check the Dot room.",
    "room_turn_interrupted": "The Dot turn was interrupted before it finished.",
    "room_turn_ended": "The Dot turn ended with an unrecognised status.",
    "room_empty_reply": "The Dot finished its turn without a reply message.",
    room_outcome.UNCERTAIN: room_outcome.UNCERTAIN_MESSAGE,
}


def default_background_lock_timeout() -> float:
    raw = (bridge_env.get("DOT_BRIDGE_ROOM_BACKGROUND_LOCK_TIMEOUT") or "").strip()
    try:
        return max(0.0, min(float(raw), 30.0)) if raw else DEFAULT_BACKGROUND_LOCK_TIMEOUT
    except ValueError:
        return DEFAULT_BACKGROUND_LOCK_TIMEOUT


def default_room_timing() -> TurnTiming:
    raw = (bridge_env.get("DOT_BRIDGE_ROOM_QUIET_SECONDS") or "").strip()
    try:
        quiet = max(0.0, min(float(raw), 120.0)) if raw else None
    except ValueError:
        quiet = None
    return TurnTiming() if quiet is None else TurnTiming(quiet_seconds=quiet)


def public_error(exc: BaseException) -> tuple[str, str]:
    """Return (code, text) that is safe to store and return. Detail goes to the debug log only."""
    if isinstance(exc, BridgeError):
        # The shared status classifier: a 4xx becomes a typed, bridge-written refusal (errors.classify_upstream).
        exc = classify_upstream(exc)
        if isinstance(exc, UpstreamClientError):
            return exc.code, str(exc)
    code = getattr(exc, "code", None)
    code = code if isinstance(code, str) and code else "internal_error"
    log.debug("dot_bridge: delegation error %s: %s", code, _RPC_PATH_RE.sub("<rpc>", redact_text(str(exc))))
    if code in _SAFE_MESSAGE_ERRORS or (code.startswith("room_") and isinstance(exc, BridgeError)):
        text = _RPC_PATH_RE.sub("<rpc>", str(exc))
        return code, text
    return code, PUBLIC_ERROR_TEXT.get(code, PUBLIC_ERROR_TEXT["internal_error"])


class RoomBusyError(BridgeError):
    """Another room turn holds the profile's room. Retryable."""

    code = "room_busy"

    def __init__(self, message: str | None = None, *, retry_after: float = ROOM_BUSY_RETRY_AFTER) -> None:
        super().__init__(message or PUBLIC_ERROR_TEXT["room_busy"], details={"retry_after": retry_after})
        self.retry_after = retry_after
        self.retryable = True


@dataclass
class _ProcessRoomLock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    interactive_waiting: int = 0
    holder_deadline: float | None = None


_PROCESS_LOCKS = weakref.WeakValueDictionary()
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock(key: str) -> _ProcessRoomLock:
    with _PROCESS_LOCKS_GUARD:
        return _PROCESS_LOCKS.setdefault(key, _ProcessRoomLock())


def _profile_dir(home: Path | None) -> Path | None:
    if not isinstance(home, Path):
        return None
    folder = home / ".dot_bridge"
    _ensure_private_dir(folder)
    return folder


def _shared_room_gate(path):
    # A shared byte/whole-file lease conflicts with legacy FileLock and with
    # unresolved destinations. Close releases exactly this reader's handle.
    gate = path.open("a+b")
    try:
        fd = gate.fileno()
        if os.name == "nt":
            import ctypes
            import msvcrt

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            offset = ctypes.create_string_buffer(32)
            if not kernel.LockFileEx(ctypes.c_void_p(msvcrt.get_osfhandle(fd)), 1, 0, 1, 0, offset):
                if ctypes.get_last_error() != 33:
                    raise ctypes.WinError(ctypes.get_last_error())
                gate.close()
                return None
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                gate.close()
                return None
        # A previous FileLock may unlink the pathname after unlocking.
        if not path.exists() or not os.path.samestat(os.fstat(fd), path.stat()):
            gate.close()
            return None
        return gate
    except BaseException:
        gate.close()
        raise


@contextmanager
def room_turn_lock(
    home: Path | None,
    priority: str = "interactive",
    timeout: float = DEFAULT_DELEGATE_TIMEOUT,
    *,
    cancel_event: threading.Event | None = None,
    room_id: str | None = None,
) -> Iterator[None]:
    """Serialize a pinned room, falling back to profile exclusion for unknown destinations.

    interactive waits up to `timeout`; background waits at most `timeout` (callers pass a short one) and never
    overtakes a waiting interactive turn in this process. Raises RoomBusyError when the wait ends, and
    CancelledError when `cancel_event` fires. The lock is always released on exit, including cancellation.
    """
    if priority not in ROOM_PRIORITIES:
        raise ValidationError(f"priority must be one of {ROOM_PRIORITIES}.")
    folder = _profile_dir(home)
    scoped = folder is not None and isinstance(room_id, str) and bool(room_id.strip())
    filename = "room-turn-" + _digest(room_id) + ".lock" if scoped else ROOM_LOCK_FILE
    key = str(folder / filename) if folder else "<memory>"
    state = _process_lock(key)
    deadline = time.monotonic() + max(0.0, timeout)
    interactive = priority == "interactive"

    def busy() -> RoomBusyError:
        held = state.holder_deadline
        wait = min(max(1.0, held - time.monotonic()), 60.0) if held else ROOM_BUSY_RETRY_AFTER
        return RoomBusyError(retry_after=round(wait, 1))

    def wait_slice() -> float:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("Room turn cancelled while waiting for the room.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise busy()
        return min(0.2, remaining)

    if interactive:
        with _PROCESS_LOCKS_GUARD:
            state.interactive_waiting += 1
    acquired = False
    try:
        while True:
            if not interactive and state.interactive_waiting:
                time.sleep(wait_slice())
                continue
            if state.lock.acquire(timeout=wait_slice()):
                acquired = True
                break
    finally:
        if interactive:
            with _PROCESS_LOCKS_GUARD:
                state.interactive_waiting -= 1
    gate = file_lock = None
    try:
        file_lock = FileLock(str(folder / filename), timeout=0) if folder else None
        while file_lock is not None:
            try:
                file_lock.acquire(timeout=wait_slice())
                break
            except Timeout:
                continue
        if scoped:
            while (gate := _shared_room_gate(folder / ROOM_LOCK_FILE)) is None:
                time.sleep(min(0.03, wait_slice()))
        state.holder_deadline = time.monotonic() + max(0.0, timeout) if interactive else None
        yield
    finally:
        state.holder_deadline = None
        if gate is not None:
            gate.close()
        if file_lock is not None and file_lock.is_locked:
            file_lock.release()
        if acquired:
            state.lock.release()


def room_idempotency_token(room_id: str, idempotency_key: str | None) -> str:
    """A caller key maps to one stable token per room; without a key every send is new."""
    if idempotency_key is None or not str(idempotency_key).strip():
        return str(uuid.uuid4())
    return str(uuid.uuid5(_TOKEN_NAMESPACE, id_hash(room_id) + ":" + str(idempotency_key).strip()))


@dataclass(frozen=True)
class AbandonedTurn:
    """A cancelled or timed-out room turn whose late reply must not reach the next turn. Hashes only."""

    pre_turn_hashes: frozenset[str]
    turn_hash: str | None
    message_hash: str
    at: float


class AbandonedRegistry:
    """Profile-wide record of abandoned room turns, persisted as hashes so ids never touch disk."""

    def __init__(self, home: Path | None) -> None:
        self.folder = _profile_dir(home)
        self._memory: dict[str, AbandonedTurn] = {}
        self._guard = threading.Lock()

    def _write_guard(self):
        return FileLock(self.folder / "room-abandoned.lock", timeout=2) if self.folder else nullcontext()

    def _load(self) -> dict[str, AbandonedTurn]:
        if self.folder is None:
            return dict(self._memory)
        try:
            raw = json.loads((self.folder / ROOM_ABANDONED_FILE).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.debug("dot_bridge: unreadable abandoned-turn record; ignoring it")
            return {}
        out: dict[str, AbandonedTurn] = {}
        for room_key, row in (raw.get("rooms") or {}).items() if isinstance(raw, dict) else ():
            try:
                out[str(room_key)] = AbandonedTurn(
                    frozenset(str(h) for h in row["pre"]), row.get("turn"), str(row["msg"]), float(row["at"])
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _save(self, rows: dict[str, AbandonedTurn]) -> None:
        if self.folder is None:
            self._memory = dict(rows)
            return
        from .sessions import _atomic_write_json

        payload = {
            "version": 1,
            "rooms": {
                k: {"pre": sorted(v.pre_turn_hashes), "turn": v.turn_hash, "msg": v.message_hash, "at": v.at}
                for k, v in rows.items()
            },
        }
        _atomic_write_json(self.folder / ROOM_ABANDONED_FILE, payload)

    def get(self, room_id: str) -> AbandonedTurn | None:
        with self._guard:
            row = self._load().get(id_hash(room_id))
        if row is not None and time.time() - row.at > ABANDONED_MAX_AGE:
            self.clear(room_id)
            return None
        return row

    def record(self, room_id: str, turn: AbandonedTurn) -> None:
        with self._guard, self._write_guard():
            rows = self._load()
            rows[id_hash(room_id)] = turn
            self._save(rows)

    def clear(self, room_id: str) -> None:
        with self._guard, self._write_guard():
            rows = self._load()
            if rows.pop(id_hash(room_id), None) is not None:
                self._save(rows)


def _wait_rest_quiet(
    backend: DotsBackendClient,
    room_id: str,
    *,
    quiet: float,
    deadline: float,
    cancel_event: threading.Event | None,
) -> None:
    """Without a live view, wait until the newest room message has not changed for `quiet` seconds."""
    newest: Any = object()
    since = time.monotonic()
    while time.monotonic() < deadline:
        page = backend.read_messages_raw(room_id, limit=1, deadline=deadline)
        items = page.get("items") if isinstance(page.get("items"), list) else []
        head = (items[-1].get("id"), items[-1].get("updated_at")) if items and isinstance(items[-1], dict) else None
        if head != newest:
            newest, since = head, time.monotonic()
        elif time.monotonic() - since >= quiet:
            return
        if cancel_event is not None and cancel_event.wait(min(1.0, max(0.05, deadline - time.monotonic()))):
            raise CancelledError("Room turn cancelled while the room settled.")
        if cancel_event is None:
            time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


class RoomAccounting:
    """The provider owns the success classification once a room reply is available."""

    def __init__(self):
        self.pending = None

    def defer(self, record, **fields):
        self.pending = record, fields

    def finish(self, status: str, error_code: str | None = None):
        if self.pending is not None:
            record, fields = self.pending
            self.pending = None
            record(**dict(fields, status=status, error_code=error_code))


@dataclass
class CorrectionCost:
    prompt_tokens: int = 0
    reply_tokens: int = 0

    def usage(self, prompt: str, reply: str) -> dict[str, int]:
        sent = estimate_tokens(prompt) + self.prompt_tokens
        received = estimate_tokens(reply) + self.reply_tokens
        return {"input_tokens": sent, "output_tokens": received, "total_tokens": sent + received}


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


_RECEIPT_ERRORS = (OSError, ValueError, TypeError, KeyError, RecursionError)


def _view_rows(data):
    if type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["rows"], dict):
        raise ValueError("Invalid room receipt index")
    return data["rows"]


def _backup_rows(path):
    mirror = json.loads(path.with_suffix(".good.json").read_text(encoding="utf8"))
    if _digest(mirror["data"]) != mirror["digest"]:
        raise ValueError("Invalid room receipt checksum")
    return _view_rows(mirror["data"])


def _legacy_rows(path):
    """Preserve terminal refusals even when a write reached only the checksummed copy."""
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        try:
            return _backup_rows(path)
        except FileNotFoundError:
            if isinstance(exc, FileNotFoundError):
                return {}
            raise ValueError from exc
    rows = _view_rows(data)
    try:
        backup = _backup_rows(path)
    except _RECEIPT_ERRORS:
        return rows
    for key, row in backup.items():
        if row != rows.get(key) and _valid_row(row) and row.get("refused"):
            rows[key] = row
    return rows


# `replies` of a refused receipt without a reply range. 0.1.16 rejects a zero-count receipt whose
# `replies` is not the empty digest, so after a rollback it reports room_send_uncertain, never the reply.
REFUSED_RANGE = _digest({"refused": True})


def correction_token(token: str) -> str:
    """The transport token of a keyed turn's protocol correction post."""
    return str(uuid.uuid5(uuid.UUID(token), "room-json-correction"))


def _valid_row(row: Any) -> bool:
    def digest(value: Any, length: int = 64) -> bool:
        return isinstance(value, str) and len(value) == length and all(c in "0123456789abcdef" for c in value)

    if not room_outcome.valid_receipt(row) or "parent" not in row:
        return False
    # A daily item and the refusal flag are written together. A torn row must not let a
    # cached answer escape before a fresh replay notices the contradictory evidence.
    for item, code in row.get("notices", []):
        if not digest(item, 16) or code != code.strip() or (code == room_outcome.DAILY and not row.get("refused")):
            return False
    if row["parent"] is not None and not digest(row["parent"]):
        return False
    count = row.get("count")
    if type(count) is not int or count < 0:
        return False
    if "dispatching" in row:
        return (
            row["dispatching"] is True
            and "post" not in row
            and count == 0
            and row.get("replies") == _digest(None)
            and not row.get("refused")
            and not row.get("notices")
        )
    if not digest(row.get("post")):
        return False
    replies = row.get("replies")
    if count:
        return digest(replies) and replies not in (_digest(None), REFUSED_RANGE)
    # Earlier writers used the empty digest even for a zero-count refusal.
    return replies == _digest(None) or (row.get("refused") is True and replies == REFUSED_RANGE)


def _read_shard(path: Path, key: str) -> dict[str, Any]:
    shard = json.loads(path.read_text(encoding="utf8"))
    if (
        type(shard["version"]) is not int
        or shard["version"] != 1
        or shard["key"] != key
        or not _valid_row(shard["row"])
    ):
        raise ValueError("Invalid room receipt")
    return shard["row"]


def _receipt_row(folder: Path, key: str) -> tuple[dict[str, Any] | None, bool]:
    """Return the receipt and whether it may only prove a correction parent, never an answer."""
    path = folder / "room-replies.json"
    damaged = False
    try:
        rows = _legacy_rows(path)
    except _RECEIPT_ERRORS:
        # A decoded but invalid index cannot establish absence or authorize a range.
        # A terminal refusal in either surviving copy is still decisive.
        damaged = True
        try:
            rows = _backup_rows(path)
        except _RECEIPT_ERRORS:
            rows = {}
    rolling = rows.get(key)
    try:
        shard = _read_shard(folder / "room-replies" / (key + ".json"), key)
    except FileNotFoundError:
        shard = None
    except _RECEIPT_ERRORS:
        damaged = True
        shard = None
    if damaged:
        for row in (shard, rolling):
            if _valid_row(row) and row.get("refused"):
                return row, False
        # A matching shard and verified backup can still prove the original range
        # needed to validate a correction's parent digest. Never publish that range.
        if shard and shard == rolling and shard["count"] and shard["parent"] is None:
            return shard, True
        raise ValueError("Cannot verify prior room receipts")
    if shard is None:
        if key in rows and not _valid_row(rolling):
            raise ValueError("Invalid room receipt")
        return rolling, False
    if _valid_row(rolling):
        if shard["parent"] != rolling["parent"] or (
            "post" in shard and "post" in rolling and shard["post"] != rolling["post"]
        ):
            raise ValueError("Conflicting room receipt lineage")
        if rolling.get("refused") or shard.get("dispatching") or (not shard["count"] and not shard.get("refused")):
            return rolling, False
    return shard, False


class _ReplyJournal:
    """Private proof of keyed reply ranges. Access only under the profile's room lock."""

    def __init__(self, folder: Path | None, room_id: str, token: str, parent: RoomTurnResult | None):
        self.path = folder / "room-replies.json" if folder else None
        self.key = _digest([room_id, token])
        self.parent = _digest([parent.request_id, parent.message_id, parent.messages]) if parent else None
        self.shard = folder / "room-replies" / (self.key + ".json") if folder else None
        try:
            row, self.parent_only = _receipt_row(folder, self.key) if folder else (None, False)
        except _RECEIPT_ERRORS:
            raise RoomSendUncertainError("Cannot verify this room receipt.") from None
        self.rows = {self.key: row} if row is not None else {}
        self.replaying = row is not None
        self.started = False
        if parent and self.replaying != parent.replayed:
            raise RoomSendUncertainError("Unconfirmed room correction lineage.")

    def begin(self):
        # Publish intent before dispatch. A missing history page can never
        # reopen this key, even if the process died before saving a post ID.
        self.started = True
        if self.shard:
            from .sessions import _atomic_write_json

            row = dict(dispatching=True, parent=self.parent, count=0, replies=_digest(None))
            _atomic_write_json(self.shard, dict(version=1, key=self.key, row=row))

    def check(self, message_id: str | None) -> None:
        # A missing post on the newest REST page is not proof that it was never sent.
        if message_id is None and not self.replaying:
            return
        row = self.rows.get(self.key)
        if message_id and isinstance(row, dict) and row.get("dispatching") is True and row.get("parent") == self.parent:
            # The original request ID lookup proved the post, allowing only a
            # history read. Persist its identifier before collecting the reply.
            self.save(message_id)
            return
        if (
            not message_id
            or not isinstance(row, dict)
            or row.get("post") != _digest(message_id)
            or row.get("parent") != self.parent
            or type(row.get("count")) is not int
            or row["count"] < 0
            or row["count"] == 0
            and row.get("replies") != _digest(None)
            and not (row.get("refused") is True and row.get("replies") == REFUSED_RANGE)
        ):
            raise RoomSendUncertainError("Cannot verify the original room post and its reply.")

    @property
    def replay_count(self) -> int | None:
        return (self.rows[self.key]["count"] or None) if self.replaying else None

    def range_unchanged(self, messages: list[dict[str, Any]]) -> bool:
        """The replayed range is the saved one: the identity proof for its unreferenced rows (room_outcome)."""
        row = self.rows.get(self.key) if self.replaying else None
        return isinstance(row, dict) and row.get("replies") == _digest(messages)

    @property
    def evidence(self) -> dict[str, Any]:
        """The saved verdict evidence (room_outcome.TurnEvidence.receipt) of a replayed post."""
        row = self.rows.get(self.key, {}) if self.replaying else {}
        prior = {k: row[k] for k in ("notices", "refused") if k in row}
        if not room_outcome.valid_receipt(prior):
            raise RoomSendUncertainError("Invalid room notice receipt.")
        return prior

    @property
    def refused(self) -> bool:
        return self.evidence.get("refused") is True

    def save(self, message_id: str, messages: list[dict] | None = None, *, evidence=None) -> None:
        from .sessions import _atomic_write_json

        if self.path is None:
            return
        row = {
            "post": _digest(message_id),
            "parent": self.parent,
            "count": len(messages or []),
            "replies": _digest(messages),
        }
        row.update(evidence or {})
        if self.replaying and self.replay_count is not None:
            stored = self.rows[self.key]
            if row["post"] != stored.get("post") or row["parent"] != stored.get("parent"):
                raise RoomSendUncertainError("The original room post changed.")
            if row.get("refused") and not stored.get("refused"):
                # A refusal verified on replay is saved against the verified post. The original range
                # proof stays as it was, and the changed reply is never published (room_outcome).
                row = {**stored, **(evidence or {}), "refused": True}
            elif any(row[k] != stored.get(k) for k in ("count", "replies")):
                raise RoomSendUncertainError("The original room reply is incomplete or changed.")
            else:
                # The receipt only ever moves toward a refusal.
                return
        if row.get("refused") is True and row["count"] == 0:
            row["replies"] = REFUSED_RANGE
        try:
            # The room lock protects the authoritative per-key fence. Keep
            # the rolling compatibility view under a short, separate lock.
            _atomic_write_json(self.shard, {"version": 1, "key": self.key, "row": row})
            self.rows[self.key] = row
            with FileLock(self.path.with_suffix(".lock"), timeout=2):
                rows = _legacy_rows(self.path)
                rows[self.key] = row
                while len(rows) > 1024:
                    rows.pop(next(iter(rows)))
                view = {"version": 1, "rows": rows}
                _atomic_write_json(self.path.with_suffix(".good.json"), dict(data=view, digest=_digest(view)))
                _atomic_write_json(self.path, view)
        except (OSError, Timeout, ValueError, TypeError, KeyError):
            raise RoomSendUncertainError("Could not save the room reply receipt.") from None


def send_room_message(
    backend: DotsBackendClient,
    *,
    dot_id: str,
    room_id: str,
    text: str,
    token: str,
    keyed: bool,
    room_uploads: RoomUploads | None = None,
    project_id: str | None = None,
    pin_room: bool = False,
    journal: _ReplyJournal | None = None,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str, str, bool]:
    """Post once. Returns (message_id, request_id, reconciled).

    A keyed send first looks for an earlier post with the same token. An uncertain post is reconciled by
    request_id. Only verified non-dispatch permits another post.
    """
    from .backend import request_id_for_token

    request_id = request_id_for_token(token)

    def check_time(delay: float = 0) -> None:
        if cancel_event is not None and cancel_event.is_set():
            if attempted:
                raise RoomSendUncertainError("Room send remains unconfirmed. Retry with the same idempotency key.")
            raise CancelledError("Room turn cancelled before the message was sent.")
        if deadline is not None and time.monotonic() + delay >= deadline:
            if attempted:
                raise RoomSendUncertainError("Room send remains unconfirmed. Retry with the same idempotency key.")
            raise RoomBusyError("The room turn expired before sending. Retry shortly.")

    attempted = False

    def lookup() -> str | None:
        check_time()
        try:
            found = backend.find_message_by_request_id(room_id, request_id)
        except Exception as exc:
            # A broken lookup cannot settle a post that may already have arrived.
            if not attempted:
                raise
            raise RoomSendUncertainError(
                "Could not reconcile the room send. Retry with the same idempotency key."
            ) from exc
        mid = found.get("id") if isinstance(found, dict) else None
        return mid if isinstance(mid, str) and mid.strip() else None

    if keyed:
        existing = lookup()
        if journal:
            journal.check(existing)
        if existing:
            return existing, request_id, True

    # Resolve the whole manifest after admission, before the first transfer.
    # A reconciled retry skips uploading. An uncertain post reuses the exact same IDs.
    options = {}
    if room_uploads is not None:
        attachments = []
        for artifact in room_uploads.resolve(room_id, project_id):
            check_time()
            attachments.append(backend.upload_room_attachment(dot_id, room_id, artifact))
        options["attachments"] = attachments
    if pin_room or room_uploads is not None:
        options["expected_room_id"] = room_id

    def post():
        check_time()
        return backend.send_message(text, dot_name=dot_id, idempotency_token=token, **options)

    check_time()
    if journal:
        journal.begin()
    try:
        sent = post()
    except RoomSendUncertainError as original:
        attempted = True
        try:
            for attempt in range(RECONCILE_ATTEMPTS):
                if existing := lookup():
                    return existing, request_id, True
                if attempt + 1 < RECONCILE_ATTEMPTS:
                    check_time(RECONCILE_DELAY)
                    if cancel_event is None:
                        sleep_fn(RECONCILE_DELAY)
                    else:
                        cancel_event.wait(RECONCILE_DELAY)
        except Exception as exc:
            raise original from exc
        # Empty history is not proof of non-admission.
        if not getattr(original, "before_dispatch", False):
            raise
        sent = post()
    attempted = True
    message_id = sent.get("message_id") if isinstance(sent, dict) else None
    if not isinstance(message_id, str) or not message_id.strip():
        message_id = None
    if not message_id:
        if existing := lookup():
            return existing, request_id, True
        raise RoomSendUncertainError("The room accepted the message without an id. Reconcile before retrying.")
    return message_id, request_id, False


REFUSED, CLEAR, UNKNOWN = "refused", "clear", "unknown"


def saved_refusal(backend: Any, room_id: str, idempotency_key: str, *, message_id: str | None = None) -> str:
    """REFUSED, CLEAR or UNKNOWN: what the keyed receipts for this room and key record (room_outcome).

    A read-only check for callers holding an earlier in-memory result for the same key. It reads the
    receipt of the original post and of its protocol correction. An unreadable receipt is UNKNOWN unless
    the verified rolling view records a refusal for it: a read failure never shows a refusal is absent.
    """
    home = getattr(getattr(backend, "auth", None), "codex_home", None)
    if not isinstance(home, Path):
        return CLEAR
    folder = home / ".dot_bridge"
    token = room_idempotency_token(room_id, idempotency_key)
    verdict = CLEAR
    last_post = None
    for post_token in (token, correction_token(token)):
        try:
            row, parent_only = _receipt_row(folder, _digest([room_id, post_token]))
        except _RECEIPT_ERRORS:
            verdict = UNKNOWN
            continue
        original = post_token == token
        if row is None:
            # Only a never-sent correction can legitimately lack a receipt.
            if original:
                verdict = UNKNOWN
            continue
        if row.get("refused"):
            return REFUSED
        if parent_only or not row["count"] or (row["parent"] is None) != original:
            verdict = UNKNOWN
        last_post = row.get("post")
    if message_id and last_post != _digest(message_id):
        return UNKNOWN
    return verdict


def run_room_turn(
    backend: DotsBackendClient,
    *,
    dot_obj: dict[str, Any],
    room_id: str,
    text: str,
    timeout: float,
    idempotency_key: str | None = None,
    priority: str = "interactive",
    lock_timeout: float | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str, dict[str, Any]], None] | None = None,
    ws_client: DotsWsClient | None = None,
    timing: TurnTiming | None = None,
    use_live: bool = True,
    on_sent: Callable[[str], None] | None = None,
    protocol: Turn | None = None,
    room_uploads: RoomUploads | None = None,
    project_id: str | None = None,
    correction_cost: CorrectionCost | None = None,
) -> RoomTurnResult:
    """Serialize a room turn and at most one protocol correction under one lock and deadline.

    Return only the last correlated reply. A corrected call must match the original.
    """
    if priority not in ROOM_PRIORITIES:
        raise ValidationError(f"priority must be one of {ROOM_PRIORITIES}.")
    t = timing or default_room_timing()
    background = priority == "background"
    started = time.monotonic()
    deadline = started + max(1.0, timeout)
    wait_lock = (
        (default_background_lock_timeout() if lock_timeout is None else lock_timeout)
        if background
        else (max(1.0, timeout) if lock_timeout is None else lock_timeout)
    )
    home = getattr(getattr(backend, "auth", None), "codex_home", None)
    abandoned = AbandonedRegistry(home if isinstance(home, Path) else None)
    if room_uploads is not None:
        room_uploads.resolve(room_id, project_id)
        idempotency_key = room_uploads.bind_key(idempotency_key)
    token = room_idempotency_token(room_id, idempotency_key)
    with (
        room_turn_lock(
            home if isinstance(home, Path) else None,
            priority,
            min(wait_lock, timeout),
            cancel_event=cancel_event,
            room_id=room_id,
        ),
        request_deadline(deadline, cancel=cancel_event),
    ):
        watcher = RoomLiveWatcher(backend, room_id, ws_client=ws_client).start() if use_live else None

        parent_only = False

        def exchange(prompt: str, post_token: str, *, correcting: RoomTurnResult | None = None) -> RoomTurnResult:
            nonlocal parent_only
            pending = abandoned.get(room_id)
            pre_turns, pre_known, busy = settle_room(
                watcher,
                deadline=deadline,
                background=background,
                pending_turn_hashes=pending.pre_turn_hashes if pending else frozenset(),
                abandoned_pending=pending is not None,
                cancel_event=cancel_event,
                timing=t,
            )
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError("Room turn cancelled before the message was sent.")
            if busy:
                raise RoomBusyError()
            if pending is not None and not pre_known:
                _wait_rest_quiet(
                    backend,
                    room_id,
                    quiet=t.quiet_seconds,
                    deadline=min(deadline, time.monotonic() + 90.0),
                    cancel_event=cancel_event,
                )
            if time.monotonic() >= deadline:
                raise RoomBusyError("The room turn expired before sending. Retry shortly.")

            def record_unresolved(message: str, turn_hash: str | None = None):
                abandoned.record(
                    room_id,
                    AbandonedTurn(
                        frozenset(id_hash(tid) for tid in pre_turns), turn_hash, id_hash(message), time.time()
                    ),
                )

            journal = _ReplyJournal(abandoned.folder, room_id, post_token, correcting) if idempotency_key else None
            if journal and journal.parent_only:
                if protocol is None or correcting is not None:
                    raise RoomSendUncertainError("Cannot publish an unverified room reply.")
                parent_only = True
            message_id = None
            request_id = None
            reconciled = False
            try:
                if watcher:
                    watcher.begin_post()
                message_id, request_id, reconciled = send_room_message(
                    backend,
                    dot_id=str(dot_obj.get("id") or ""),
                    room_id=room_id,
                    text=prompt,
                    token=post_token,
                    keyed=idempotency_key is not None,
                    project_id=project_id,
                    room_uploads=room_uploads if correcting is None else None,
                    pin_room=True,
                    journal=journal,
                    deadline=deadline,
                    cancel_event=cancel_event,
                )
                if journal and not journal.replaying:
                    journal.save(message_id)
                if pending is not None and not (journal and journal.replaying):
                    abandoned.clear(room_id)
                if on_sent is not None:
                    on_sent(message_id)
                ignore = frozenset(turn.turn_hash for turn in (pending, correcting) if turn and turn.turn_hash)
                if journal and journal.replaying and journal.refused:
                    # A saved refusal is final for its key: no later read, edit, deletion or cache downgrades it.
                    result = RoomTurnResult(status="failed", complete=False, message_id=message_id, replayed=True)
                    result.notice_receipt = journal.evidence
                    room_outcome.apply(result, room_outcome.TurnEvidence(message_id, journal.evidence).outcome())
                    result.request_id, result.reconciled = request_id, reconciled
                    return result
                result = wait_for_room_turn(
                    backend,
                    dot=dot_obj,
                    room_id=room_id,
                    message_id=message_id,
                    watcher=watcher,
                    pre_turns=pre_turns,
                    pre_known=pre_known,
                    ignore_turn_hashes=ignore,
                    replay_count=journal.replay_count if journal else None,
                    prior=journal.evidence if journal else None,
                    range_proof=journal.range_unchanged if journal else None,
                    deadline=deadline,
                    cancel_event=cancel_event,
                    timing=t,
                    on_progress=on_progress,
                )
                # The shared verdict decides; the receipt keeps what recovery needs to repeat it.
                # A completed result proves its range; a refusal keeps the range it verified.
                verified = result.complete or result.reply_range_verified
                # A verified refusal is saved even when the request was cancelled: it is final for the key.
                refused = result.notice_receipt.get("refused") is True
                uncertain = result.error_code == room_outcome.UNCERTAIN
                if journal and journal.replaying and journal.replay_count is None and not uncertain:
                    if not refused and (not verified or not result.messages):
                        raise RoomSendUncertainError("The prior post still lacks a complete reply.")
                    found = backend.find_message_by_request_id(room_id, request_id)
                    journal.check(found.get("id") if isinstance(found, dict) else None)
                if journal and (verified or refused):
                    journal.save(message_id, result.messages if verified else None, evidence=result.notice_receipt)
                if journal:
                    result.replayed = journal.replaying
            except RoomSendUncertainError:
                # A failed lookup of a historical receipt did not start a new turn.
                if not journal or journal.started:
                    record_unresolved(message_id or post_token)
                raise
            except Exception as exc:
                if message_id is None:
                    raise
                if not journal or not journal.replaying:
                    record_unresolved(message_id)
                if getattr(exc, "status_code", None) == 504 or isinstance(exc, TimeoutError):
                    return RoomTurnResult(
                        status="timeout",
                        complete=False,
                        message_id=message_id,
                        error_code="timeout",
                        request_id=request_id,
                        reconciled=reconciled,
                    )
                raise
            result.request_id = request_id
            result.reconciled = reconciled
            if result.status in ("cancelled", "timeout") and not (journal and journal.replaying):
                record_unresolved(message_id, result.turn_hash)
            return result

        try:
            first = exchange(text, token)
            if first.status != "completed" or not first.complete:
                return first
            calls = correction_candidate(first.text, protocol) if protocol and not first.server_notice else None
            if calls is None:
                if parent_only:
                    raise RoomSendUncertainError("Cannot publish an unverified room reply.")
                return first
            # A stable transport ID for keyed retries. Keep the protocol nonce unchanged.
            correction_id = correction_token(token)
            label = f"[Project: {project_id}]\n" if project_id else ""
            prompt = (
                label + "Resend the same client calls with valid JSON punctuation only. "
                "Do not change names, arguments, order or request ID. Return only the JSON object.\n"
                + json.dumps(
                    {
                        "correction_id": correction_id,
                        "reminder": "Return one corrected tool JSON object.",
                        "request": protocol.request,
                    },
                    separators=(",", ":"),
                )
            )
            if correction_cost is not None:
                correction_cost.prompt_tokens = estimate_tokens(prompt)
                correction_cost.reply_tokens = estimate_tokens(first.text)
            second = exchange(prompt, correction_id, correcting=first)
            if second.status == "completed" and second.complete:
                try:
                    verify_correction(second.text, calls, protocol)
                except BridgeError:
                    if correction_cost is not None:
                        correction_cost.reply_tokens += estimate_tokens(second.text)
                    raise
            return second
        finally:
            if watcher is not None:
                watcher.close()


def default_max_active() -> int:
    raw = bridge_env.get("DOT_BRIDGE_MAX_CONCURRENT")
    if raw and raw.strip().isdigit():
        return max(1, min(int(raw.strip()), 32))
    return MAX_ACTIVE_DELEGATIONS


@dataclass
class DelegationRecord:
    id: str
    mode: str
    task: str
    dot: str | None
    model: str | None
    effort: str = DEFAULT_ASB_EFFORT
    status: str = "queued"  # queued | running | completed | failed | cancelled | timeout
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    result_text: str | None = None
    thread_id: str | None = None
    room_id: str | None = None
    message_id: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    request_id: str | None = None
    ephemeral: bool = False
    name: str | None = None
    durable: bool = False
    generation: str = field(default_factory=lambda: uuid.uuid4().hex, repr=False, init=False)
    background: bool = False
    complete: bool | None = None
    completion: str | None = None
    reconciled: bool = False
    idempotency_key: str | None = None
    server_notices: list[str] = field(default_factory=list)
    response_id: str | None = None
    retry_after: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)

    archive_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    owner_pid: int = field(default=0, repr=False)
    remote_archive: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "mode": self.mode,
            "followup_supported": False,
            "status": self.status,
            "dot": self.dot,
            "model": self.model,
            "effort": self.effort,
            "created_at": dt.datetime.fromtimestamp(self.created_at, dt.UTC).isoformat(),
            "finished_at": dt.datetime.fromtimestamp(self.finished_at, dt.UTC).isoformat()
            if self.finished_at
            else None,
            "name": self.name,
        }
        if self.durable:
            out["preview"] = redact_text(self.task)[:96]
        if self.remote_archive:
            out["remote_archive"] = self.remote_archive
        if self.result_text is not None:
            out["text"] = self.result_text
        if self.thread_id:
            out["thread_id"] = self.thread_id
        if self.room_id:
            out["room_id"] = self.room_id
        if self.message_id:
            out["message_id"] = self.message_id
        if self.usage:
            out["usage"] = self.usage
        if self.server_notices:
            out["server_notices"] = self.server_notices.copy()
        if self.messages:
            out["messages"] = self.messages
        if self.error:
            out["error"] = self.error
        if self.error_code:
            out["error_code"] = self.error_code
        if self.retry_after is not None:
            out["retry_after"] = self.retry_after
        if self.mode == "room":
            out["complete"] = bool(self.complete)
            if self.completion:
                out["completion"] = self.completion
            if self.reconciled:
                out["reconciled"] = True
        return out

    def fail(self, exc: BaseException) -> None:
        self.error_code, self.error = public_error(exc)
        retry_after = getattr(exc, "retry_after", None)
        self.retry_after = float(retry_after) if isinstance(retry_after, (int, float)) else None


HEARTBEAT_SECONDS = 30
OWNER_GRACE_SECONDS = 60


class DelegationManager:
    """Manages serialized Plane 1 room delegations (Dot credits, the default) and isolated Plane 2 aeon_child
    subagents (Codex credits, only with `allow_codex_credits`, see credits.py)."""

    def __init__(
        self,
        backend: DotsBackendClient,
        asb: AsbClient,
        *,
        ws_client: DotsWsClient | None = None,
        ledger: AnalyticsLedger | None = None,
        model_resolver: ModelCapabilityResolver | None = None,
        profile_name: str = "default",
        max_depth: int = MAX_DEPTH,
        max_active: int | None = None,
        max_queue: int = MAX_QUEUED_DELEGATIONS,
        queue_timeout: float = DEFAULT_QUEUE_TIMEOUT,
        server_depth: int = 0,
        server_source_dot: str | None = None,
        room_timing: TurnTiming | None = None,
        allow_codex_credits: bool = False,
    ) -> None:
        self.backend = backend
        # mode="subagent" spends Codex credits: refused unless the operator opted in.
        self.allow_codex_credits = bool(allow_codex_credits)
        self.room_timing = room_timing
        self.asb = asb
        self.ws_client = ws_client
        self.ledger = ledger or AnalyticsLedger(backend.auth.codex_home)
        self.model_resolver = model_resolver or ModelCapabilityResolver(backend, asb)
        if getattr(self.asb, "model_resolver", None) is None:
            self.asb.model_resolver = self.model_resolver
        self.profile_name = profile_name
        self.max_depth = max_depth
        self.max_active = default_max_active() if max_active is None else max(1, int(max_active))
        self.max_queue = max(0, int(max_queue))
        self.queue_timeout = max(0.0, float(queue_timeout))
        self.server_depth = max(0, server_depth)
        self.server_source_dot = server_source_dot
        self._lock = threading.Lock()
        self._slot_cond = threading.Condition(self._lock)
        self._active_slots = 0
        self._wait_queue: collections.deque[str] = collections.deque()
        self._records: dict[str, DelegationRecord] = {}
        self._by_key: dict[tuple[str, str], str] = {}
        self.results_root: Path | None = None

    @staticmethod
    def _owns_checkpoint(path, rec):
        try:
            data = json.loads(path.read_text(encoding="utf8"))
            return (
                data["version"] == 1
                and data["generation"] == rec.generation
                and data["result"]["id"] == rec.id
                and not data["result"].get("finished_at")
            )
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _checkpoint(self, rec, *, unfinished=False):
        if not self.results_root or not rec.durable:
            return
        from .sessions import _atomic_write_json, _ensure_private_dir

        root = self.results_root
        _ensure_private_dir(root)
        with FileLock(str(root / "results.lock"), timeout=10):
            path = root / (rec.id + ".json")
            if path.exists() and not self._owns_checkpoint(path, rec):
                raise DelegationError(
                    "Delegation checkpoint changed. Preserve the current result.", code="invalid_registry"
                )
            result = rec.to_dict()
            if unfinished:
                result["finished_at"] = None
            _atomic_write_json(
                path, {"version": 1, "generation": rec.generation, "owner_pid": rec.owner_pid, "result": result}
            )
            if result["finished_at"]:
                (root / (rec.id + ".cancel")).unlink(missing_ok=True)
                files = sorted(root.glob("dlg_*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
                for path in files[MAX_RECORD_HISTORY:]:
                    if self._saved(path.stem).get("finished_at"):
                        path.unlink(missing_ok=True)

    def _saved(self, worker_id):
        if not self.results_root or not re.fullmatch("dlg_[a-f0-9]{16}", worker_id):
            return {}
        try:
            path = self.results_root / (worker_id + ".json")
            with path.open(encoding="utf8") as stream:
                item = json.load(stream)
                age = time.time() - os.fstat(stream.fileno()).st_mtime
            if item["version"] == 1 and item["result"]["id"] == worker_id:
                result = item["result"]
                if not result.get("finished_at") and not 0 <= age < OWNER_GRACE_SECONDS:
                    return dict(result, status="uncertain", error_code="owner_heartbeat_lost")
                return result
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise DelegationError("Unreadable delegation result. Keep the checkpoint.", code="invalid_registry")

    def _recover_archive(self, worker_id):
        """Recheck the stale snapshot and persist the archive claim before sending the RPC."""
        from .container_lock import _pid_alive
        from .sessions import _atomic_write_json

        path = self.results_root / (worker_id + ".json")
        lock = FileLock(self.results_root / "results.lock", timeout=5)
        with lock:
            result = self._saved(worker_id)
            if (
                result.get("error_code") != "owner_heartbeat_lost"
                or result.get("finished_at")
                or result.get("mode") != "subagent"
                or not result.get("thread_id")
            ):
                return result
            data = json.loads(path.read_text(encoding="utf8"))
            pid = data.get("owner_pid")
            # Earlier writers supplied no process identity. Silence cannot prove their death.
            if type(pid) is not int or pid < 0 or (pid and _pid_alive(pid)):
                return result
            generation = data["generation"]
            claimed = result.get("remote_archive")
            result.update(
                finished_at=dt.datetime.now(dt.UTC).isoformat(),
                remote_archive="confirmed" if claimed == "confirmed" else "unconfirmed",
            )
            data["result"] = result
            _atomic_write_json(path, data)
            path.with_suffix(".cancel").unlink(missing_ok=True)
        if not claimed and archive_after_turn(self.asb, result["thread_id"]):
            with lock:
                if path.exists():
                    current = json.loads(path.read_text(encoding="utf8"))
                    if current["generation"] == generation:
                        current["result"]["remote_archive"] = "confirmed"
                        _atomic_write_json(path, current)
                result["remote_archive"] = "confirmed"
        return result

    def _saved_status(self, worker_id):
        result = self._saved(worker_id)
        if result.get("error_code") == "owner_heartbeat_lost" and not result.get("finished_at"):
            return self._recover_archive(worker_id)
        return result

    def request_stop(self, worker_id):
        record = self._saved(worker_id)
        if not record or not self.results_root:
            raise DelegationError("Unknown delegation id. Check delegate list.", code="unknown_id")
        with FileLock(str(self.results_root / "results.lock"), timeout=5):
            record = self._saved(worker_id)
            if record.get("status") in ("running", "queued"):
                (self.results_root / (worker_id + ".cancel")).touch()
                record.update(remote_cancel="requested", retry_advice="Check delegate status.")
        if record.get("status") == "uncertain" and not record.get("finished_at"):
            return self._recover_archive(worker_id)
        return record

    def recent(self):
        with self._lock:
            records = {k: v.to_dict() for k, v in self._records.items() if v.background or v.durable}
        if self.results_root:
            for path in self.results_root.glob("dlg_*.json"):
                if path.stem not in records and (record := self._saved(path.stem)):
                    records[path.stem] = record
        fields = {"id", "name", "status", "preview", "created_at", "finished_at"}
        return [
            {k: v for k, v in row.items() if k in fields}
            for row in sorted(records.values(), key=lambda row: row["created_at"])
        ]

    def drain(self):
        with self._lock:
            unfinished = [r.done_event for r in self._records.values() if r.durable]
        for event in unfinished:
            event.wait()

    def _prune_finished_locked(self) -> None:
        if len(self._records) <= MAX_RECORD_HISTORY:
            return
        finished = [rec for rec in self._records.values() if rec.status not in ("running", "queued")]
        finished.sort(key=lambda r: r.finished_at or r.created_at)
        excess = len(self._records) - MAX_RECORD_HISTORY
        for rec in finished[:excess]:
            self._records.pop(rec.id, None)
        self._by_key = {k: v for k, v in self._by_key.items() if v in self._records}

    def _acquire_slot(
        self,
        delegation_id: str,
        *,
        queue_timeout: float,
        cancel_event: threading.Event | None,
        rec_cancel_event: threading.Event | None = None,
    ) -> None:
        """Bounded FIFO admission wait queue: fair ordering under bursts."""
        deadline = time.monotonic() + max(0.0, queue_timeout)
        with self._slot_cond:
            if (cancel_event is not None and cancel_event.is_set()) or (
                rec_cancel_event is not None and rec_cancel_event.is_set()
            ):
                raise DelegationError("Delegation cancelled before execution.")
            if self._active_slots < self.max_active and not self._wait_queue:
                self._active_slots += 1
                return
            if self.max_queue == 0 or queue_timeout <= 0 or len(self._wait_queue) >= self.max_queue:
                raise DelegationError(
                    f"Active delegation limit reached ({self._active_slots}/{self.max_active}, "
                    f"queued={len(self._wait_queue)}/{self.max_queue}). "
                    "Wait for or cancel an existing delegation."
                )
            self._wait_queue.append(delegation_id)
            try:
                while True:
                    if (cancel_event is not None and cancel_event.is_set()) or (
                        rec_cancel_event is not None and rec_cancel_event.is_set()
                    ):
                        raise DelegationError("Delegation cancelled while waiting in queue.")
                    if (
                        self._active_slots < self.max_active
                        and self._wait_queue
                        and self._wait_queue[0] == delegation_id
                    ):
                        self._wait_queue.popleft()
                        self._active_slots += 1
                        return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise DelegationError(
                            f"Timed out waiting in delegation queue ({self._active_slots}/{self.max_active} active)."
                        )
                    self._slot_cond.wait(timeout=min(0.15, remaining))
            except Exception:
                try:
                    self._wait_queue.remove(delegation_id)
                except ValueError:
                    pass
                self._slot_cond.notify_all()
                raise

    def _release_slot(self) -> None:
        with self._slot_cond:
            self._active_slots = max(0, self._active_slots - 1)
            self._slot_cond.notify_all()

    def _shareable(self, prior: DelegationRecord | None, key: tuple[str, str]) -> bool:
        """An earlier record for the same room key that a duplicate may share: queued or running work, or a
        completed result whose keyed receipts are readable and record no refusal (room_outcome)."""
        if prior is None or prior.status not in ("queued", "running", "completed"):
            return False
        return (
            prior.status != "completed"
            or saved_refusal(self.backend, key[0], key[1], message_id=prior.message_id) == CLEAR
        )

    def _check_room_cycle(self, target_dot: str | None, source_dot: str | None) -> tuple[dict[str, Any], str]:
        target_obj, target_room = self.backend.resolve_dot(target_dot)
        if source_dot:
            try:
                src_obj, src_room = self.backend.resolve_dot(source_dot)
                same_dot = str(src_obj.get("id")) == str(target_obj.get("id")) or src_room == target_room
            except Exception:
                same_dot = (
                    dot_display_label(target_obj).casefold() == source_dot.casefold()
                    or str(target_obj.get("id") or "").casefold() == source_dot.casefold()
                )
            if same_dot:
                raise DelegationError(
                    f"Self-delegation cycle rejected: Dot {dot_display_label(target_obj)!r} "
                    "cannot delegate back to its own room."
                )
        return target_obj, target_room

    def delegate(
        self,
        task: str,
        *,
        dot: str | None = None,
        mode: str = "room",
        wait: bool = True,
        model: str | None = None,
        effort: str | None = None,
        model_context_window: int | str | None = None,
        service_tier: str | None = None,
        ephemeral: bool = False,
        tools: list[dict[str, Any]] | None = None,
        tool_handler: Callable[[str, dict[str, Any]], Any] | None = None,
        timeout: float = DEFAULT_DELEGATE_TIMEOUT,
        queue_timeout: float | None = None,
        depth: int = 0,
        source_dot: str | None = None,
        name: str | None = None,
        request_id: str | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        idempotency_key: str | None = None,
        response_id: str | None = None,
        room_accounting: RoomAccounting | None = None,
        protocol: Turn | None = None,
        room_uploads: RoomUploads | None = None,
        priority: str = "interactive",
        lock_timeout: float | None = None,
    ) -> dict[str, Any]:
        """Run one delegation.

        Room mode only: `idempotency_key` makes retries reuse one room post (a duplicate in flight waits for
        the first and returns its result; a retry after a completed turn returns that result). `priority`
        "background" waits at most `lock_timeout` (default 2 s) for the room and then fails with the
        retryable code `room_busy`; "interactive" waits up to `timeout`.
        """
        if not task or not task.strip():
            raise ValidationError("task is required for delegation.")
        if mode not in ("subagent", "room"):
            raise ValidationError(f"Unsupported delegation mode {mode!r}; expected 'room' or 'subagent'.")
        if room_uploads is not None and mode != "room":
            raise ValidationError("Room attachments require explicit room mode.")
        if mode == "subagent":
            require_codex_credits(self.allow_codex_credits, "Delegation mode 'subagent'")
        else:
            check_dot_tier(service_tier)
        if priority not in ROOM_PRIORITIES:
            raise ValidationError(f"Unsupported priority {priority!r}; expected one of {ROOM_PRIORITIES}.")
        if idempotency_key is not None and (not str(idempotency_key).strip() or len(str(idempotency_key)) > 256):
            raise ValidationError("idempotency_key must be 1-256 characters.")

        effective_depth = max(self.server_depth, int(depth))
        if effective_depth >= self.max_depth:
            raise DelegationError(
                f"Delegation depth limit reached (depth={effective_depth}, max_depth={self.max_depth})."
            )

        effective_source = self.server_source_dot or source_dot
        resolved_room_target: tuple[dict[str, Any], str] | None = None
        if mode == "room":
            resolved_room_target = self._check_room_cycle(dot, effective_source)

        key = (resolved_room_target[1], str(idempotency_key)) if (resolved_room_target and idempotency_key) else None
        if room_uploads is not None:
            assert resolved_room_target is not None
            room_uploads.resolve(resolved_room_target[1], None)
            if key is not None:
                key = (key[0], room_uploads.bind_key(key[1]))
        if key is not None:
            with self._lock:
                prior = self._records.get(self._by_key.get(key, ""))
            if self._shareable(prior, key):
                # Same key: never a second room post. Wait for the first and share its outcome.
                out = self.status(prior.id, wait=wait, timeout=timeout, cancel_event=cancel_event)
                out["deduplicated"] = True
                return out

        delegation_id = f"dlg_{secrets.token_hex(8)}"
        effective_q_timeout = self.queue_timeout if queue_timeout is None else max(0.0, float(queue_timeout))
        # When wait=False (async fire-and-return), check immediate slot admission unless caller passed queue_timeout.
        if not wait and queue_timeout is None:
            effective_q_timeout = 0.0

        effective_model, effective_effort, effective_cw = (
            check_model(self.model_resolver, model, effort, model_context_window, service_tier)
            if mode == "subagent"
            else (model, effort or DEFAULT_ASB_EFFORT, None)
        )
        rec = DelegationRecord(
            id=delegation_id,
            mode=mode,
            task=task.strip(),
            dot=dot_display_label(resolved_room_target[0]) if resolved_room_target else dot,
            model=effective_model,
            effort=effective_effort,
            status="queued",
            room_id=resolved_room_target[1] if resolved_room_target else None,
            request_id=request_id,
            ephemeral=ephemeral,
            name=name,
            background=not wait,
            owner_pid=os.getpid(),
            durable=bool(self.results_root and not wait and mode == "subagent"),
            response_id=response_id,
            idempotency_key=str(idempotency_key) if idempotency_key is not None else None,
        )
        if cancel_event is not None and cancel_event.is_set():
            rec.cancel_event.set()

        # Register queued record BEFORE slot acquisition so cancel_by_request/cancel_all/list_active see it!
        with self._lock:
            if key is not None:
                prior = self._records.get(self._by_key.get(key, ""))
                if self._shareable(prior, key):
                    winner = prior.id
                else:
                    winner = None
                    self._by_key[key] = delegation_id
            else:
                winner = None
            if winner is None:
                self._records[delegation_id] = rec
                self._prune_finished_locked()
        if winner is not None:
            out = self.status(winner, wait=wait, timeout=timeout, cancel_event=cancel_event)
            out["deduplicated"] = True
            return out

        try:
            self._acquire_slot(
                delegation_id,
                queue_timeout=effective_q_timeout,
                cancel_event=cancel_event,
                rec_cancel_event=rec.cancel_event,
            )
        except Exception as exc:
            with self._lock:
                rec.status = "cancelled" if rec.cancel_event.is_set() else "failed"
                rec.fail(exc)
                rec.finished_at = time.time()
            rec.done_event.set()
            raise

        with self._lock:
            rec.status = "running"
        try:
            self._checkpoint(rec)
        except Exception:
            with self._lock:
                self._records.pop(rec.id, None)
            self._release_slot()
            raise

        def _bridge_cancel() -> None:
            if cancel_event is None:
                return
            while not rec.done_event.is_set():
                if cancel_event.wait(timeout=0.1):
                    self.cancel(delegation_id)
                    return

        def _worker() -> None:
            from .recovery import track

            with track(getattr(self.ledger, "codex_home", None), "delegation"):
                execute()

        def execute() -> None:
            outcome = "failed"
            try:
                if rec.cancel_event.is_set():
                    return
                if mode == "subagent":
                    asb_cw: int | str = "default" if effective_cw is None else effective_cw
                    outcome = self._run_subagent(
                        rec,
                        model_context_window=asb_cw,
                        service_tier=service_tier,
                        tools=tools,
                        tool_handler=tool_handler,
                        timeout=timeout,
                        sandbox_mode=sandbox_mode,
                        approval_policy=approval_policy,
                        allow_danger_sandbox=allow_danger_sandbox,
                        on_progress=on_progress,
                    )
                else:
                    assert resolved_room_target is not None
                    outcome = self._run_room(
                        rec,
                        dot_obj=resolved_room_target[0],
                        room_id=resolved_room_target[1],
                        timeout=timeout,
                        on_progress=on_progress,
                        priority=priority,
                        lock_timeout=lock_timeout,
                        room_accounting=room_accounting,
                        protocol=protocol,
                        room_uploads=room_uploads,
                    )
            except Exception as exc:
                with self._lock:
                    if not rec.cancel_event.is_set() or isinstance(exc, RoomSendUncertainError):
                        rec.fail(exc)
            finally:
                with self._lock:
                    if rec.finished_at is None:
                        rec.status = "cancelled" if rec.cancel_event.is_set() else outcome
                        rec.finished_at = time.time()
                try:
                    self._checkpoint(rec)
                except Exception:
                    rec.error = rec.error or "Result checkpoint failed. Collect this result before disconnect."
                finally:
                    rec.done_event.set()
                    self._release_slot()

        def observe_stop():
            root = self.results_root
            if root is not None:
                signal = root / (delegation_id + ".cancel")
                next_beat = time.monotonic() + HEARTBEAT_SECONDS
                while not rec.done_event.wait(0.25):
                    if signal.is_file():
                        rec.cancel_event.set()
                    if time.monotonic() >= next_beat:
                        next_beat = time.monotonic() + HEARTBEAT_SECONDS
                        try:
                            with FileLock(root / "results.lock", timeout=1):
                                if not rec.done_event.is_set() and not rec.finished_at:
                                    path = root / (delegation_id + ".json")
                                    if not self._owns_checkpoint(path, rec):
                                        return
                                    os.utime(path)
                        except (OSError, Timeout):
                            pass

        try:
            worker = threading.Thread(target=_worker, name=f"dot-bridge-{delegation_id}", daemon=True)
            worker.start()
        except Exception as exc:
            with self._lock:
                rec.status = "failed"
                rec.fail(exc)
                rec.finished_at = time.time()
            rec.done_event.set()
            self._release_slot()
            try:
                self._checkpoint(rec)
            except (BridgeError, OSError, Timeout):
                pass
            raise

        # The worker has already started. A failed observer must not make
        # dispatch appear to have failed or cause a second launch.
        for needed, target in ((rec.durable, observe_stop), (cancel_event is not None, _bridge_cancel)):
            if needed:
                try:
                    threading.Thread(target=target, name=f"dot-bridge-observe-{delegation_id}", daemon=True).start()
                except (RuntimeError, OSError):
                    log.warning("Delegation observer unavailable. Check the original delegation ID.")

        if wait:
            # For a room turn we own, _bridge_cancel signals the worker. Let it finish
            # saving any verified refusal and return its cancelled record. Independent
            # status callers and duplicate waiters can still cancel just their observation.
            observe_cancel = None if mode == "room" else cancel_event
            return self.status(delegation_id, wait=True, timeout=timeout, cancel_event=observe_cancel)
        with self._lock:
            return rec.to_dict()

    def _record_turn(self, **fields: Any) -> None:
        try:
            self.ledger.record_turn(**fields)
        except Exception:
            # Analytics must never change a task's outcome.
            pass

    def _archive_subagent(self, rec):
        # Let both cancellation and the finalizer observe the same archive receipt.
        with rec.archive_lock:
            with self._lock:
                tid = rec.thread_id
                if not tid or rec.remote_archive is not None:
                    return
                rec.remote_archive = "unconfirmed"
            # Persist the claim before dispatch so owner loss cannot replay the archive.
            self._checkpoint(rec, unfinished=True)
            if archive_after_turn(self.asb, tid):
                with self._lock:
                    rec.remote_archive = "confirmed"
                self._checkpoint(rec, unfinished=True)

    def _run_subagent(
        self,
        rec: DelegationRecord,
        *,
        model_context_window: int | str | None,
        service_tier: str | None,
        tools: list[dict[str, Any]] | None,
        tool_handler: Callable[[str, dict[str, Any]], Any] | None,
        timeout: float,
        sandbox_mode: str,
        approval_policy: str,
        allow_danger_sandbox: bool,
        on_progress: Callable[[str, dict[str, Any]], None] | None,
    ) -> str:
        def _record_thread(tid: str) -> None:
            with self._lock:
                rec.thread_id = tid
            self._checkpoint(rec, unfinished=True)

        started = time.monotonic()
        try:
            result = self.asb.run_turn(
                rec.task,
                model=rec.model,
                effort=rec.effort,
                model_context_window=model_context_window,
                ephemeral=rec.ephemeral,
                service_tier=service_tier,
                dynamic_tools=tools,
                tool_handler=tool_handler,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
                timeout=timeout,
                cancel_event=rec.cancel_event,
                on_thread_ready=_record_thread,
                on_progress=on_progress,
                archive_after=False,
            )
        except Exception as exc:
            self._record_turn(
                profile=self.profile_name,
                plane="subagent",
                thread_id=rec.thread_id,
                model=rec.model,
                effort=rec.effort,
                service_tier=service_tier,
                status="cancelled" if rec.cancel_event.is_set() else "failed",
                error_code=getattr(exc, "code", "error"),
                wall_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        finally:
            self._archive_subagent(rec)

        self._record_turn(
            profile=self.profile_name,
            plane="subagent",
            thread_id=result.thread_id,
            turn_id=result.turn_id,
            model=result.model,
            effort=result.effort,
            service_tier=result.service_tier,
            status=result.status,
            wall_ms=result.wall_ms,
            server_duration_ms=result.server_duration_ms,
            usage=result.usage,
            estimated_tokens=False,
        )
        with self._lock:
            if rec.done_event.is_set():
                return rec.status
            rec.thread_id = result.thread_id
            rec.result_text = result.text
            rec.usage = result.usage
        return result.status

    def _run_room(
        self,
        rec: DelegationRecord,
        *,
        dot_obj: dict[str, Any],
        room_id: str,
        timeout: float,
        on_progress: Callable[[str, dict[str, Any]], None] | None,
        priority: str = "interactive",
        lock_timeout: float | None = None,
        room_accounting: RoomAccounting | None = None,
        protocol: Turn | None = None,
        room_uploads: RoomUploads | None = None,
    ) -> str:
        dot_display = dot_display_label(dot_obj)
        started = time.monotonic()
        if rec.response_id:
            self._record_turn(profile=self.profile_name, plane="room", status="started", response_id=rec.response_id)

        def _sent(message_id: str) -> None:
            with self._lock:
                rec.message_id = message_id

        correction_cost = CorrectionCost()
        try:
            result = run_room_turn(
                self.backend,
                dot_obj=dot_obj,
                room_id=room_id,
                text=rec.task,
                timeout=timeout,
                idempotency_key=rec.idempotency_key,
                priority=priority,
                lock_timeout=lock_timeout,
                cancel_event=rec.cancel_event,
                on_progress=on_progress,
                ws_client=self.ws_client,
                timing=self.room_timing,
                on_sent=_sent,
                protocol=protocol,
                room_uploads=room_uploads,
                correction_cost=correction_cost,
            )
        except CancelledError:
            self._record_turn(
                profile=self.profile_name,
                plane="room",
                status="cancelled",
                response_id=rec.response_id,
                wall_ms=int((time.monotonic() - started) * 1000),
            )
            return "cancelled"
        except BridgeError as exc:
            self._record_turn(
                profile=self.profile_name,
                plane="room",
                response_id=rec.response_id,
                model=f"dot:{dot_display}",
                status="failed",
                error_code=exc.code,
                usage=correction_cost.usage(rec.task, "") if correction_cost.reply_tokens else None,
                estimated_tokens=True,
                wall_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        reply_text = result.text
        usage_est = correction_cost.usage(rec.task, reply_text)
        with self._lock:
            if rec.done_event.is_set():
                return rec.status
            rec.server_notices = result.server_notices
            rec.message_id = result.message_id
            rec.messages = [] if result.error_code in room_outcome.WITHHELD else result.messages
            rec.usage = {**usage_est, "estimated": True}
            rec.complete = result.complete
            rec.completion = result.completion
            rec.reconciled = result.reconciled
            final_status = "cancelled" if rec.cancel_event.is_set() else result.status
            if final_status == "completed" and result.complete:
                rec.result_text = reply_text
            elif final_status == "timeout":
                rec.error_code = "timeout"
                rec.error = f"No complete reply from Dot {dot_display!r} within the timeout."
            elif final_status == "failed":
                rec.error_code = result.error_code or "room_turn_failed"
                rec.error = ROOM_RESULT_TEXT.get(rec.error_code, "The Dot turn did not complete.")
        if result is not None and result.server_notice == dot_limits.DAILY:
            dot_limits.remember(getattr(self.ledger, "codex_home", None), result.server_notice, result.text)
        elif final_status == "completed" and result and result.complete and not result.server_notice:
            dot_limits.room_success(getattr(self.ledger, "codex_home", None))
        fields = dict(
            profile=self.profile_name,
            plane="room",
            response_id=rec.response_id,
            turn_ms=int((time.monotonic() - started) * 1000),
            turn_id=None,
            model=f"dot:{dot_display}",
            status=final_status,
            error_code=None if final_status == "completed" else (rec.error_code or final_status),
            server_notice=result.server_notice,
            is_throttled=result.is_throttled,
            wall_ms=int((time.monotonic() - started) * 1000),
            usage=usage_est,
            estimated_tokens=True,
        )
        if room_accounting is not None and final_status == "completed":
            room_accounting.defer(self._record_turn, **fields)
        else:
            self._record_turn(**fields)
        return final_status

    def status(
        self,
        delegation_id: str,
        *,
        wait: bool = False,
        timeout: float = DEFAULT_DELEGATE_TIMEOUT,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(delegation_id)
        if rec is None:
            saved = self._saved_status(delegation_id)
            if not saved:
                raise DelegationError("Unknown delegation id. Check dot_delegate_list.", code="unknown_id")
            deadline = time.monotonic() + timeout
            while (
                wait
                and saved.get("status") != "uncertain"
                and not saved.get("finished_at")
                and time.monotonic() < deadline
            ):
                if (cancel_event or threading.Event()).wait(min(0.15, max(0, deadline - time.monotonic()))):
                    raise CancelledError
                saved = self._saved_status(delegation_id)
                if not saved:
                    raise DelegationError("Result expired. Start a new worker.", code="expired")
            return saved
        if wait and not rec.done_event.is_set():
            deadline = time.monotonic() + max(0.0, timeout)
            while not rec.done_event.is_set() and time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError("Status observation cancelled")
                rec.done_event.wait(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
        with self._lock:
            result = rec.to_dict()
            if wait and not rec.done_event.is_set():
                result.update(reason="wait_deadline", retry_advice="Continue polling this ID.")
            return result

    def cancel(self, delegation_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(delegation_id)
            if rec is None:
                raise DelegationError(
                    f"Unknown delegation id: {delegation_id!r}. Check dot_delegate_list.", code="unknown_id"
                )
            rec.cancel_event.set()
            active_thread_id = rec.thread_id
            is_subagent_running = rec.mode == "subagent" and rec.status == "running"

        # Wake any queued waiter immediately so cancellation does not stall on the condition timeout.
        with self._slot_cond:
            self._slot_cond.notify_all()

        if is_subagent_running and active_thread_id:
            try:
                self.asb.interrupt_turn(active_thread_id)
            except Exception:
                pass

        if not rec.done_event.wait(timeout=1.0) and is_subagent_running:
            self._archive_subagent(rec)
        with self._lock:
            if rec.status in ("running", "queued"):
                rec.status = "cancelled"
                rec.finished_at = time.time()
                rec.done_event.set()
            return rec.to_dict()

    def cancel_by_request(self, request_id: str) -> list[str]:
        """Cascade-cancel all active delegations linked to a parent MCP/ACP request id."""
        with self._lock:
            targets = [
                rec.id
                for rec in self._records.values()
                if rec.request_id == request_id and rec.status in ("running", "queued")
            ]
        for dlg_id in targets:
            self.cancel(dlg_id)
        return targets

    def cancel_all(self) -> list[str]:
        with self._lock:
            targets = [rec.id for rec in self._records.values() if rec.status in ("running", "queued")]
        for dlg_id in targets:
            self.cancel(dlg_id)
        return targets

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [rec.to_dict() for rec in self._records.values() if rec.status in ("running", "queued")]
