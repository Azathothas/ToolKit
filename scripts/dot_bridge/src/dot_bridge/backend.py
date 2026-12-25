# SPDX-License-Identifier: 0BSD
"""Plane 1 ChatGPT Dots backend client (https://chatgpt.com/backend-api).

Handles retries with exponential backoff + jitter (429 Retry-After, 408, 5xx),
401 single-flight auth refresh (not consuming transient retries), per-profile TTL
caching for Dots/rooms/members, symlink-safe file upload/download, elicitations,
and Dot orchestration endpoints.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import json
import mimetypes
import os
import re
import stat
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from . import faults, upstream, wire
from .auth import AccountPin, AuthManager
from .credits import workspace_exhausted
from .errors import (
    AuthError,
    BackendError,
    BridgeError,
    UpstreamClientError,
    UsageLimitExceededError,
    ValidationError,
    WorkspaceCreditsExhaustedError,
)
from .fileio import atomic_replace
from .messages import NOTICE_COPIES, TIED_COPIES, is_message_error, normalize_message, notice_code, visible_messages
from .registry import process as bridge_env
from .runtime_env import (
    DEFAULT_CODEX_DESKTOP_VERSION,
    codex_cli_user_agent,
    detect_codex_cli_version,
    detect_codex_desktop_version,
    make_httpx_client,
    resolve_iana_timezone,
)
from .upstream import RetryBudget, backoff, check_status, guarded, record_failure, request_deadline, retry_owner

if TYPE_CHECKING:
    from .artifacts import Artifact

DEFAULT_BASE_URL: str = wire.default_value("backend.base_url")
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 4
MAX_BACKOFF_SECONDS = 30.0
MAX_RETRY_AFTER_SECONDS = 86400.0  # 24h cap on server-supplied Retry-After
RETRYABLE_STATUS: frozenset[int] = frozenset(
    {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530}
)
CHATGPT_ORIGIN = "https://chatgpt.com"
CHATGPT_REFERER = "https://chatgpt.com/"
DEFAULT_CACHE_TTL = 60.0
DEFAULT_MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024  # 25 MiB
# The messages endpoint answers 422 above 32 (observed 2026-12-14).
MAX_PAGE_LIMIT = 32
_THREAD_INDETERMINATE = "Thread creation outcome is indeterminate. Check existing threads before retrying."

# Undocumented wire names (recon-official-client.md section 1), one table per surface, read through
# wire.json (`backend.*`) so a rename is an override rather than a code change.
ROOM_PATHS: wire.WireMap = wire.WireMap("backend.room_paths")
BACKEND_PATHS: wire.WireMap = wire.WireMap("backend.paths")
ROOM_SEND_FIELDS: wire.WireMap = wire.WireMap("backend.room_send_fields")
ROOM_MESSAGE_FIELDS: wire.WireMap = wire.WireMap("backend.room_message_fields")
ROOM_HEADERS: wire.WireMap = wire.WireMap("backend.room_headers")
# Server detail.code -> (stable bridge code, actionable message, retryable).
ROOM_ERROR_CODES: dict[str, tuple[str, str, bool]] = {
    "aeon_delivery_rejected": (
        "room_delivery_rejected",
        "The Dot refused the message: its approval policy must allow on-request approvals with auto review. "
        "Change the Dot's approval settings in ChatGPT, then retry.",
        False,
    ),
    "room_unavailable": ("room_unavailable", "The Dot room is unavailable. Check the Dot in ChatGPT.", False),
    "temporarily_unavailable": (
        "room_temporarily_unavailable",
        "The Dot room is temporarily unavailable. Retry shortly.",
        True,
    ),
}
ROOM_STATUS_CODES: dict[int, tuple[str, str, bool]] = {
    403: ("room_forbidden", "This profile may not post to the Dot room. Check the account and Dot sharing.", False),
    404: ("room_not_found", "The Dot room was not found. Refresh the Dot list and retry.", False),
    409: ("room_conflict", "The Dot room rejected the request as a conflict. Retry after the current turn.", True),
}
# Statuses where a room send may or may not have been stored.
_SEND_UNCERTAIN_STATUS: frozenset[int] = frozenset({408, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530})
ROOM_PREPARE_TTL_SECONDS = 25.0
_ROOM_MESSAGES_RE = re.compile(r"^/messaging/rooms/[^/]+/messages$")
_ID_SEGMENT_RE = re.compile(r"^(?=.*\d)[A-Za-z0-9_\-.:=]{8,}$")
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


# GET /tbo/primary moved from a flat Dot to {"profile": Dot, "selection": {...}} (observed 2026-12-14).
PRIMARY_DOT_ID_PATHS: tuple[tuple[str, ...], ...] = (("tbo_id",), ("id",), ("profile", "id"), ("selection", "aeon_id"))
PRIMARY_DOT_ROOM_PATHS: tuple[tuple[str, ...], ...] = (
    ("selection", "messaging_room_id"),
    ("profile", "messaging_room_id"),
    ("messaging_room_id",),
)
# Dot object fields the bridge reads; list items also carry the attached root thread.
DOT_FIELDS: wire.WireMap = wire.WireMap("backend.dot_fields")


def _thread_start_prefix() -> str:
    return str(BACKEND_PATHS["start_dot_thread"]).split("{", 1)[0]


def _q(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def _dig(obj: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def primary_dot_ref(primary: Any) -> tuple[str | None, str | None]:
    """Return (dot_id, room_id) from either /tbo/primary shape; first non-empty alias wins."""
    found: list[str | None] = []
    for paths in (PRIMARY_DOT_ID_PATHS, PRIMARY_DOT_ROOM_PATHS):
        value = next((v for p in paths if isinstance(v := _dig(primary, p), str) and v.strip()), None)
        found.append(value.strip() if value else None)
    return found[0], found[1]


_MAX_INVENTORY_PAGES = 1000


def _inventory_rows(page: Any, field: str, key: str, tool: str) -> list[dict[str, Any]]:
    rows = page.get(field) if isinstance(page, dict) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get(key), str) or not row[key].strip() for row in rows
    ):
        raise BridgeError(f"The service returned an invalid {field} list. Call {tool} again.", code="invalid_response")
    return rows


def _inventory_cursor(pagination: Any, field: str, seen: set[str], tool: str) -> str | None:
    """Accept an empty intermediate page. Never report a truncated inventory as complete."""
    if not isinstance(pagination, dict):
        raise BridgeError(f"The service returned invalid pagination. Call {tool} again.", code="invalid_response")
    cursor = pagination.get(field)
    if cursor in (None, "") and not pagination.get("has_more"):
        return None
    if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
        raise BridgeError(
            f"The service returned an invalid or repeated cursor. Call {tool} again.", code="invalid_response"
        )
    seen.add(cursor)
    if len(seen) >= _MAX_INVENTORY_PAGES:
        raise BridgeError(
            f"{tool} cannot list more than {_MAX_INVENTORY_PAGES:,} pages. Run `dot_bridge doctor`.",
            code="invalid_response",
        )
    return cursor


def _plugin_row(plugin: dict[str, Any]) -> dict[str, Any]:
    """One installed plugin in a compact, stable shape (the raw record carries the full app manifest)."""
    release = plugin.get("release") if isinstance(plugin.get("release"), dict) else {}
    skills = release.get("skills") if isinstance(release.get("skills"), list) else []
    return {
        "name": plugin.get("name"),
        "display_name": release.get("display_name"),
        "description": release.get("description"),
        "version": release.get("version"),
        "enabled": plugin.get("enabled"),
        "status": plugin.get("status"),
        "scope": plugin.get("scope"),
        "installed_at": plugin.get("installed_at"),
        "disabled_reason": plugin.get("disabled_reason"),
        "skills": [s.get("name") if isinstance(s, dict) else s for s in skills][:50],
    }


def safe_path(path: str) -> str:
    """Replace id-like path segments so errors never carry room, Dot or thread ids."""
    return "/".join("{id}" if _ID_SEGMENT_RE.match(seg) else seg for seg in path.split("/"))


class RoomError(BackendError):
    """Typed room failure with a stable code and an actionable message."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int | None = None,
        retry_after: float | None = None,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, retry_after=retry_after, details=details)
        self.code = code
        self.retryable = retryable


class RoomSendUncertainError(RoomError):
    """The send may have been stored. Reconcile by request_id before posting again."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message, code="room_send_uncertain", status_code=status_code, retryable=True)


def _server_detail_code(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    candidates = [
        detail.get("code") if isinstance(detail, dict) else None,
        body.get("code"),
        body.get("error", {}).get("code") if isinstance(body.get("error"), dict) else None,
    ]
    for cand in candidates:
        if isinstance(cand, str) and _CODE_RE.match(cand):
            return cand
    return None


def server_detail(body: Any) -> str | None:
    """The field-level reason of a 400, 409 or 422 in a few words ("payload.automation_id: field required"),
    from a FastAPI-style `detail` list, a string `detail` or `error.message`. Bounded; redacted by BackendError."""
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    if isinstance(detail, list):
        parts = []
        for item in detail[:3]:
            if isinstance(item, dict) and isinstance(item.get("msg"), str):
                loc = item.get("loc") if isinstance(item.get("loc"), list) else []
                where = ".".join(str(x) for x in loc if str(x) != "body")
                parts.append(f"{where}: {item['msg']}" if where else item["msg"])
        text = "; ".join(parts)
    elif isinstance(detail, str):
        text = detail
    elif isinstance(detail, dict) and isinstance(detail.get("message"), str):
        text = detail["message"]
    elif isinstance(body.get("error"), dict) and isinstance(body["error"].get("message"), str):
        text = body["error"]["message"]
    else:
        text = ""
    text = " ".join(text.split())[:240]
    return text or None


def room_error_from_response(status: int, body: Any, *, retry_after: float | None = None) -> RoomError:
    """Map a failed room response to a typed error. Unknown server codes keep a sanitized code in details."""
    server_code = _server_detail_code(body)
    if server_code and server_code in ROOM_ERROR_CODES:
        code, message, retryable = ROOM_ERROR_CODES[server_code]
    elif status in ROOM_STATUS_CODES:
        code, message, retryable = ROOM_STATUS_CODES[status]
    else:
        code, message, retryable = "room_error", f"The Dot room request failed (HTTP {status}).", status >= 500
    details = {"http_status": status}
    if server_code:
        details["server_code"] = server_code
    return RoomError(
        message, code=code, status_code=status, retry_after=retry_after, retryable=retryable, details=details
    )


def _json_or_none(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


def request_id_for_token(token: str) -> str:
    """The client sends request_id == idempotency_token; reads echo request_id, so keep it a UUID."""
    try:
        return str(uuid.UUID(token))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "dot-bridge:room-token:" + token))


_SENSITIVE_DIR_NAMES = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".azure"})
_SENSITIVE_FILE_NAMES = frozenset(
    {
        "auth.json",
        ".env",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials",
        "netrc",
        ".netrc",
        "_netrc",
    }
)
_SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})


def _notice_copies(row: dict[str, Any]) -> set[str | None]:
    marked = row.get(NOTICE_COPIES)
    return set(marked) if isinstance(marked, list) else {notice_code(row)}


def _tie(old: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """Two copies of one message with the same edit stamp. Keep the first for its text; when the copies
    differ (including author, references or typed notice), record both notices and keep the other copy so
    that the room outcome judges each copy's linkage (room_outcome)."""
    first = {k: v for k, v in old.items() if k not in (NOTICE_COPIES, TIED_COPIES)}
    copies = [first, *(c for c in old.get(TIED_COPIES) or () if isinstance(c, dict))]
    clean = {k: v for k, v in row.items() if k not in (NOTICE_COPIES, TIED_COPIES)}
    if clean in copies:
        return old
    return {
        **old,
        NOTICE_COPIES: sorted(_notice_copies(old) | {notice_code(clean)}, key=str),
        TIED_COPIES: [*copies[1:], clean],
    }


def room_message_time(value: Any) -> float:
    """Order room timestamps across UTC offsets and optional fractional seconds."""
    raw = str(value or "")
    if raw.isdecimal():
        return float(raw)
    try:
        parsed = dt.datetime.fromisoformat(raw)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def dot_display_label(dot: dict[str, Any]) -> str:
    """Return a non-empty human label for a Dot (handles real primary Dots with display_name=='')."""
    raw = str(dot.get("display_name") or "").strip()
    if raw:
        return raw
    if dot.get("is_primary"):
        return "Dot"
    return str(dot.get("id") or "Dot")


def _local_timezone_offset_min() -> int:
    now_local = dt.datetime.now().astimezone()
    offset = now_local.utcoffset()
    if offset is None:
        return 0
    # JavaScript Date.getTimezoneOffset() convention: minutes west of UTC.
    return -int(offset.total_seconds() // 60)


def _local_timezone_name() -> str | None:
    return resolve_iana_timezone()


def _parse_retry_after(header_val: str | None, server_date: str | None = None) -> float | None:
    if not header_val:
        return None
    raw = header_val.strip()
    try:
        secs = float(raw)
        if secs != secs:  # NaN
            return None
        return min(max(0.0, secs), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        pass
    try:
        parsed_dt = email.utils.parsedate_to_datetime(raw)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=dt.UTC)
        now = dt.datetime.now(dt.UTC)
        if server_date:
            try:
                date = email.utils.parsedate_to_datetime(server_date)
                now = date if date.tzinfo else date.replace(tzinfo=dt.UTC)
            except (TypeError, ValueError, OverflowError):
                pass
        delta = (parsed_dt - now).total_seconds()
        return min(max(0.0, delta), MAX_RETRY_AFTER_SECONDS)
    except (TypeError, ValueError, OverflowError):
        return None


def _is_usage_limit_body(text: str) -> bool:
    low = text.lower()
    return any(
        needle in low
        for needle in (
            "usage_limit_exceeded",
            "usage_limit",
            "credits_depleted",
            "out of credits",
            "rate_limit_exceeded",
        )
    )


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def _reject_symlinks_under(raw_path: Path, *, stop_at: Path | None = None) -> None:
    """Check raw_path and its ancestors up to stop_at BEFORE .resolve() to catch symlinks/junctions."""
    expanded = raw_path.expanduser()
    abs_raw = Path(os.path.abspath(str(expanded)))
    stop_norm = os.path.normcase(str(stop_at.expanduser().resolve())) if stop_at is not None else None

    cur = abs_raw
    while True:
        if _is_reparse_or_symlink(cur):
            raise ValidationError(f"Refusing symlink or reparse point in path: {cur}")
        if stop_norm is not None and os.path.normcase(str(cur)) == stop_norm:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def _is_sensitive_path(resolved: Path) -> bool:
    parts_lower = [p.lower() for p in resolved.parts]
    if any(part in _SENSITIVE_DIR_NAMES for part in parts_lower):
        return True
    name_lower = resolved.name.lower()
    if name_lower in _SENSITIVE_FILE_NAMES or name_lower.startswith(".env."):
        return True
    if resolved.suffix.lower() in _SENSITIVE_SUFFIXES:
        return True
    # Protect any Codex home auth/token files even outside ~/.codex.
    return ".codex" in parts_lower and ("auth" in name_lower or name_lower.endswith(".lock"))


def _validate_safe_input_path(
    src: Path,
    *,
    allowed_root: Path | None = None,
    deny_sensitive: bool = False,
) -> Path:
    raw_str = str(src)
    if "\x00" in raw_str:
        raise ValidationError("Source path contains a NUL byte.")
    _reject_symlinks_under(src, stop_at=allowed_root)
    resolved = src.expanduser().resolve()
    if allowed_root is not None:
        root_resolved = allowed_root.expanduser().resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValidationError(f"Refusing to read outside allowed directory {root_resolved}: {resolved}") from exc
    if deny_sensitive and _is_sensitive_path(resolved):
        raise ValidationError(f"Refusing to upload sensitive credential/key file: {resolved.name}")
    if not resolved.is_file():
        raise ValidationError(f"File not found: {resolved}")
    return resolved


def _validate_safe_output_path(
    dest: Path,
    *,
    allowed_root: Path | None = None,
    deny_sensitive: bool = False,
) -> Path:
    raw_str = str(dest)
    if "\x00" in raw_str:
        raise ValidationError("Destination path contains a NUL byte.")
    _reject_symlinks_under(dest, stop_at=allowed_root)
    resolved = dest.expanduser().resolve()
    if allowed_root is not None:
        root_resolved = allowed_root.expanduser().resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValidationError(f"Refusing to write outside allowed directory {root_resolved}: {resolved}") from exc
    if deny_sensitive and _is_sensitive_path(resolved):
        raise ValidationError(f"Refusing to overwrite sensitive path: {resolved.name}")
    if resolved.exists() and resolved.is_dir():
        raise ValidationError(f"Destination path is a directory, not a file: {resolved}")
    return resolved


class _TtlCache:
    """Thread-safe TTL cache scoped per client instance."""

    def __init__(self, ttl_seconds: float = DEFAULT_CACHE_TTL) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> tuple[bool, Any]:
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return False, None
            expires_at, value = item
            if now >= expires_at:
                self._entries.pop(key, None)
                return False, None
            return True, value

    def set(self, key: str, value: Any, *, ttl: float | None = None) -> None:
        duration = self._ttl if ttl is None else ttl
        with self._lock:
            self._entries[key] = (time.monotonic() + duration, value)

    def invalidate(self, prefix: str | None = None) -> None:
        with self._lock:
            if prefix is None:
                self._entries.clear()
                return
            for key in [k for k in self._entries if k.startswith(prefix)]:
                self._entries.pop(key, None)


class DotsBackendClient:
    """Authenticated HTTP client for ChatGPT Dots Plane 1 endpoints."""

    def __init__(
        self,
        auth: AuthManager,
        *,
        base_url: str | None = None,
        user_agent: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        http_client: httpx.Client | None = None,
        sleep_fn: Any = None,
        client_version: str | None = None,
        room_prepare: bool | None = None,
    ) -> None:
        self.auth = auth
        self._pin = AccountPin()
        # Sent on room sends only, as the official client does, and only when explicitly configured.
        raw_cv = (client_version or bridge_env.get("DOT_BRIDGE_OAI_CLIENT_VERSION") or "").strip()
        if raw_cv == "detect":
            detected = detect_codex_desktop_version()
            raw_cv = detected if detected != DEFAULT_CODEX_DESKTOP_VERSION else ""
        self.client_version: str | None = raw_cv or None
        env_prepare = (bridge_env.get("DOT_BRIDGE_ROOM_PREPARE") or "").strip().lower() in ("1", "true", "yes", "on")
        self.room_prepare = env_prepare if room_prepare is None else bool(room_prepare)
        self._routes: dict[str, tuple[str, float]] = {}
        self._routes_lock = threading.Lock()
        env_base = bridge_env.get("DOT_BRIDGE_BASE_URL")
        self.base_url = (base_url or env_base or str(wire.value("backend.base_url"))).rstrip("/")
        self.user_agent = user_agent or codex_cli_user_agent()
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self._sleep = sleep_fn or time.sleep
        self._cache = _TtlCache(ttl_seconds=cache_ttl)
        self._owns_client = http_client is None
        self._client = faults.wrap(http_client or make_httpx_client(timeout=timeout, follow_redirects=False))
        self._rl_lock = threading.Lock()
        self._last_codex_headers: dict[str, str] = {}
        self._last_codex_headers_at: float = 0.0

    def get_last_codex_rate_limit_headers(self) -> tuple[dict[str, str], float]:
        """Return passively captured x-codex-* rate-limit headers and monotonic timestamp."""
        with self._rl_lock:
            return dict(self._last_codex_headers), self._last_codex_headers_at

    def _capture_codex_headers(self, headers: httpx.Headers) -> None:
        found: dict[str, str] = {}
        for k, v in headers.items():
            kl = k.lower()
            if kl.startswith("x-codex-"):
                found[kl] = v
        if found:
            active_limit = found.get("x-codex-active-limit", "").strip().lower()
            if active_limit.startswith("imagegen"):
                return
            with self._rl_lock:
                self._last_codex_headers = found
                self._last_codex_headers_at = time.monotonic()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> DotsBackendClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def clear_cache(self, prefix: str | None = None) -> None:
        self._cache.invalidate(prefix)

    def _credentials(self, *, refresh: bool):
        """Use the same verified credential snapshot for both identity headers and authorization."""
        if refresh:
            self._pin.check(self.auth.read(refresh_if_expired=False))
        return self._pin.check(self.auth.read(refresh_if_expired=refresh))

    def _headers(
        self,
        *,
        content_type: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], str]:
        creds = self._credentials(refresh=True)
        headers: dict[str, str] = {
            "Authorization": f"Bearer {creds.access_token}",
            wire.table("backend.headers")["account_id"]: creds.account_id,
            # Identity guard: the server refuses a token whose account differs from the profile's.
            ROOM_HEADERS["expected_account"]: creds.account_id,
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Origin": CHATGPT_ORIGIN,
            "Referer": CHATGPT_REFERER,
        }
        if content_type:
            headers["Content-Type"] = content_type
        tz_name = _local_timezone_name()
        if tz_name:
            headers["x-openai-client-time-zone"] = tz_name
        if extra:
            protected = {
                "authorization",
                wire.table("backend.headers")["account_id"].lower(),
                ROOM_HEADERS["expected_account"].lower(),
            }
            if any(key.lower() in protected for key in extra):
                raise ValidationError("Cannot override account headers.")
            headers.update(extra)
        return headers, creds.access_token

    @guarded("rest")
    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        files: Any = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
        response_headers: dict[str, str] | None = None,
    ) -> Any:
        url = self.base_url + path
        budget = RetryBudget(timeout or self.timeout, deadline)
        import uuid

        from . import rpc_log

        correlation = uuid.uuid4().hex[:16]
        retry_reason = None
        shown = safe_path(path)
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        refreshed_after_401 = False
        # Thread creation has no verified idempotency guarantee.
        starting_thread = method.upper() == "POST" and path.startswith(_thread_start_prefix())
        # A room send is reconciled by request_id, never replayed blindly.
        room_send = method.upper() == "POST" and bool(_ROOM_MESSAGES_RE.match(path))
        room_call = path.startswith("/messaging/rooms/")
        max_retries = 0 if retry_owner.get() else self.max_retries
        attempt = 0

        while True:
            budget.remaining()
            content_type = "application/json" if (files is None and json_body is not None) else None
            with request_deadline(budget.deadline):
                headers, used_token = self._headers(content_type=content_type, extra=extra_headers)
            try:
                with rpc_log.rpc(None, attempt + 1 + int(refreshed_after_401), retry_reason, correlation):
                    resp = self._client.request(
                        method,
                        url,
                        params=clean_params or None,
                        json=json_body if files is None else None,
                        files=files,
                        headers=headers,
                        timeout=budget.remaining(),
                        **({"follow_redirects": False} if (starting_thread or room_send or files is not None) else {}),
                    )
            except httpx.HTTPError as exc:
                retry_reason = type(exc).__name__
                if starting_thread:
                    raise BackendError(_THREAD_INDETERMINATE) from exc
                if room_send:
                    raise RoomSendUncertainError(
                        f"The room send outcome is unknown ({type(exc).__name__}). Reconcile before retrying."
                    ) from exc
                record_failure(self.auth, "transport_error")
                if isinstance(exc, httpx.TimeoutException):
                    error = BackendError(f"{method} {shown} timed out ({type(exc).__name__}).", status_code=504)
                else:
                    error = BackendError(f"Could not reach ChatGPT ({method} {shown}): {type(exc).__name__}")
                if attempt >= max_retries:
                    if error.status_code == 504 and budget.first:
                        raise budget.first from exc
                    raise error from exc
                budget.retry(error, self._backoff_delay(attempt), self._sleep)
                attempt += 1
                continue
            retry_reason = f"HTTP {resp.status_code}"

            self._capture_codex_headers(resp.headers)

            if room_call and resp.status_code == 403 and _server_detail_code(_json_or_none(resp)) in ROOM_ERROR_CODES:
                record_failure(self.auth, "room_forbidden")
                raise room_error_from_response(403, _json_or_none(resp))
            check_status(self.auth, resp)
            # Single 401 refresh does not consume transient retry budget.
            if resp.status_code == 401 and not refreshed_after_401:
                refreshed_after_401 = True
                with request_deadline(budget.deadline):
                    self.auth.refresh(previous_access_token=used_token)
                continue

            if resp.status_code == 401:
                raise AuthError("ChatGPT login expired or rejected (HTTP 401). Run `codex login`.")

            if starting_thread and (
                300 <= resp.status_code < 400 or resp.status_code == 408 or resp.status_code >= 500
            ):
                raise BackendError(
                    f"{_THREAD_INDETERMINATE} (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                    retry_after=_parse_retry_after(resp.headers.get("Retry-After")),
                )
            if room_send and (300 <= resp.status_code < 400 or resp.status_code in _SEND_UNCERTAIN_STATUS):
                raise RoomSendUncertainError(
                    f"The room send outcome is unknown (HTTP {resp.status_code}). Reconcile before retrying.",
                    status_code=resp.status_code,
                )

            if 400 <= resp.status_code < 500 and workspace_exhausted(_json_or_none(resp) or resp.text[:1024]):
                raise WorkspaceCreditsExhaustedError(
                    WorkspaceCreditsExhaustedError.message,
                    status_code=resp.status_code,
                    retry_after=_parse_retry_after(resp.headers.get("Retry-After")),
                )
            if resp.status_code in RETRYABLE_STATUS:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                if resp.status_code == 429:
                    snippet_raw = resp.text[:240]
                    # Fail fast on account-level spent windows or waits exceeding retry budget.
                    if (retry_after is not None and retry_after > MAX_BACKOFF_SECONDS) or _is_usage_limit_body(
                        snippet_raw
                    ):
                        raise UsageLimitExceededError(
                            f"{method} {shown} hit usage limit (HTTP 429).",
                            status_code=429,
                            retry_after=retry_after,
                        )
                if room_call:
                    error = room_error_from_response(resp.status_code, _json_or_none(resp), retry_after=retry_after)
                else:
                    error = BackendError(
                        f"{method} {shown} returned HTTP {resp.status_code}.",
                        status_code=resp.status_code,
                        retry_after=retry_after,
                    )
                if starting_thread or attempt >= max_retries:
                    if resp.status_code in (408, 504) and budget.first:
                        raise budget.first
                    raise error
                budget.retry(error, self._backoff_delay(attempt, retry_after=retry_after), self._sleep)
                attempt += 1
                continue

            if resp.status_code >= 400:
                if room_call:
                    error = room_error_from_response(resp.status_code, _json_or_none(resp))
                    if (
                        error.code == "room_not_found"
                        and error.details.get("server_code") in (None, "not_found", "message_not_found", "unknown_id")
                        and re.match(r"^/messaging/rooms/[^/]+/messages/[^/]+(?:/|$)", path)
                    ):
                        raise UpstreamClientError(
                            "The room or message is unavailable. Call dot_read to check message_id and room access.",
                            code="unknown_id",
                            status_code=404,
                            details={"arguments": ["message_id"]},
                        )
                    raise error
                detail = server_detail(_json_or_none(resp)) if resp.status_code in (400, 409, 422) else None
                raise BackendError(
                    f"{method} {shown} returned HTTP {resp.status_code}.",
                    status_code=resp.status_code,
                    details={"server_detail": detail} if detail else None,
                )

            if response_headers is not None:
                response_headers.update({k.lower(): v for k, v in resp.headers.items()})
            if resp.status_code == 204 or not resp.content:
                return {}
            try:
                result = resp.json()
                if room_send and not isinstance(result, dict):
                    raise RoomSendUncertainError("The room send returned an invalid reply. Reconcile before retrying.")
                return result
            except (ValueError, RecursionError) as exc:
                if room_send:
                    raise RoomSendUncertainError(
                        "The room send returned an unreadable reply. Reconcile before retrying."
                    ) from exc
                raise BackendError(
                    f"{method} {shown} returned non-JSON response (HTTP {resp.status_code}).",
                    status_code=resp.status_code,
                ) from exc

    @staticmethod
    def _backoff_delay(attempt: int, *, retry_after: float | None = None) -> float:
        return backoff(attempt, retry_after, base=1, cap=MAX_BACKOFF_SECONDS)

    # --- Dots (/tbo) ---

    def list_dots(self, *, use_cache: bool = True) -> list[dict[str, Any]]:
        if use_cache:
            hit, cached = self._cache.get("dots:list")
            if hit:
                self._credentials(refresh=False)
                return list(cached)
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = self.request_json(
                "GET",
                BACKEND_PATHS["dots"],
                params={"limit": 25, "include_room_preview": "false", "cursor": cursor},
            )
            items.extend(_inventory_rows(page, "items", "id", "dot_list"))
            cursor = _inventory_cursor(page, "cursor", seen_cursors, "dot_list")
            if cursor is None:
                break
        active = [d for d in items if d.get("status") != "deleting"]
        self._cache.set("dots:list", active)
        return list(active)

    def get_primary_dot(self) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["primary_dot"])

    def get_dot(self, dot_id: str) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["dot"].format(dot=_q(dot_id)))

    def get_dot_messaging_room(self, dot_id: str) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["dot_room"].format(dot=_q(dot_id)))

    def resolve_dot(self, name_or_id: str | None = None, *, use_cache: bool = True) -> tuple[dict[str, Any], str]:
        """Resolve a Dot by display name, id, or primary default, returning (dot, room_id)."""
        dots = self.list_dots(use_cache=use_cache)
        matches: list[dict[str, Any]]
        if name_or_id:
            needle = name_or_id.strip()
            matches = [
                d
                for d in dots
                if str(d.get("id", "")).casefold() == needle.casefold()
                or str(d.get("display_name", "")).casefold() == needle.casefold()
                or dot_display_label(d).casefold() == needle.casefold()
            ]
        else:
            matches = [d for d in dots if d.get("is_primary")]
            if not matches:
                try:
                    prim = self.get_primary_dot()
                except BackendError:
                    prim = {}
                prim_id, prim_room = primary_dot_ref(prim)
                if prim_id:
                    matches = [d for d in dots if str(d.get("id", "")) == prim_id]
                    profile = prim.get("profile") if isinstance(prim, dict) else None
                    if not matches and isinstance(profile, dict) and str(profile.get("id") or "") == prim_id:
                        matches = [profile]
                    if matches and prim_room and matches[0].get("scope") != "shared":
                        self._cache.set(f"dot_room:{prim_id}", prim_room)
                        return matches[0], prim_room
            if not matches:
                matches = dots[:1]

        if not matches:
            known = (
                ", ".join(repr(dot_display_label(d)) + (" (primary)" if d.get("is_primary") else "") for d in dots)
                or "none"
            )
            # Refused locally from the Dot list (unknown_id, not retryable), never a generic backend error.
            raise UpstreamClientError(
                f"No Dot matching dot={name_or_id!r}. Known Dots: {known}. Check dot_list.",
                code="unknown_id",
                status_code=None,
                details={"arguments": ["dot"]},
            )

        dot = matches[0]
        dot_id = str(dot["id"])
        cache_key = f"dot_room:{dot_id}"
        if use_cache:
            hit, cached_room = self._cache.get(cache_key)
            if hit and isinstance(cached_room, str):
                return dot, cached_room

        if dot.get("scope") == "shared":
            dm = self.request_json(
                "POST",
                f"/messaging/dots/{urllib.parse.quote(dot_id, safe='')}/dm",
                json_body={},
            )
            room_id = dm.get("id")
        else:
            room_id = dot.get("messaging_room_id")
            if not room_id:
                room_info = self.get_dot_messaging_room(dot_id)
                room_id = room_info.get("id") or room_info.get("messaging_room_id")

        if not room_id or not isinstance(room_id, str):
            raise BackendError(f"Dot {dot_display_label(dot)!r} has no messaging room.")
        self._cache.set(cache_key, room_id)
        return dot, room_id

    # --- Messaging (/messaging/rooms/{room}) ---

    def get_room(self, room_id: str, *, use_cache: bool = True) -> dict[str, Any]:
        cache_key = f"room:{room_id}"
        if use_cache:
            hit, cached = self._cache.get(cache_key)
            if hit:
                self._credentials(refresh=False)
                return dict(cached)
        room = self.request_json("GET", f"/messaging/rooms/{urllib.parse.quote(room_id, safe='')}")
        self._cache.set(cache_key, room)
        return dict(room)

    def get_room_authors(self, room_id: str, dot: dict[str, Any], *, use_cache: bool = True) -> dict[str, str]:
        room = self.get_room(room_id, use_cache=use_cache)
        members = room.get("members") or []
        dot_display = dot_display_label(dot)
        names: dict[str, str] = {}
        for member in members:
            if not isinstance(member, dict):
                continue
            uid = member.get("account_user_id")
            if not isinstance(uid, str):
                continue
            if member.get("aeon_id"):
                names[uid] = dot_display
            else:
                names[uid] = str(member.get("name") or "me")
        return names

    def read_messages_raw(
        self,
        room_id: str,
        *,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        around: str | None = None,
        reply_root_message_id: str | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        bounded_limit = max(1, min(int(limit), MAX_PAGE_LIMIT))
        return self.request_json(
            "GET",
            f"/messaging/rooms/{urllib.parse.quote(room_id, safe='')}/messages",
            params={
                "limit": bounded_limit,
                "after": after,
                "before": before,
                "around": around,
                "reply_root_message_id": reply_root_message_id,
            },
            deadline=deadline,
        )

    def read_messages_page(
        self,
        dot_name: str | None = None,
        *,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        around: str | None = None,
        reply_root_message_id: str | None = None,
    ) -> dict[str, Any]:
        dot, room_id = self.resolve_dot(dot_name)
        names = self.get_room_authors(room_id, dot)
        page = self.read_messages_raw(
            room_id,
            limit=limit,
            after=after,
            before=before,
            around=around,
            reply_root_message_id=reply_root_message_id,
        )
        dot_label = dot_display_label(dot)
        msgs = [normalize_message(m, names, dot_name=dot_label) for m in visible_messages(page)]
        out: dict[str, Any] = {
            "dot": dot_label,
            "room_id": room_id,
            "messages": msgs,
        }
        if page.get("prev_cursor"):
            out["prev_cursor"] = page["prev_cursor"]
        if page.get("next_cursor"):
            out["next_cursor"] = page["next_cursor"]
        return out

    def read_messages(
        self,
        dot_name: str | None = None,
        *,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        around: str | None = None,
        reply_root_message_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return list(
            self.read_messages_page(
                dot_name,
                limit=limit,
                after=after,
                before=before,
                around=around,
                reply_root_message_id=reply_root_message_id,
            )["messages"]
        )

    def read_all_after(
        self,
        room_id: str,
        after: str,
        *,
        page_limit: int = 20,
        max_pages: int = 10,
        deadline: float | None = None,
        reply_root_message_id: str | None = None,
    ) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        try:
            cursor: str | None = after
            seen_cursors: set[str] = {after}
            positions: dict[str, int] = {}

            for _ in range(max_pages):
                page = self.read_messages_raw(
                    room_id,
                    limit=page_limit,
                    after=cursor,
                    reply_root_message_id=reply_root_message_id,
                    deadline=deadline,
                )
                raw_items = page.get("items") if isinstance(page.get("items"), list) else []
                # Resolve overlapping pages before filtering. A deletion supersedes any visible copy. A filtered
                # message_error copy is not an observation of the message's notice: only its deletion counts.
                for row in raw_items:
                    if not isinstance(row, dict) or (is_message_error(row) and not row.get("deleted_at")):
                        continue
                    mid = row.get("id")
                    # A blank ID is absent: such rows are distinct messages, never copies of one another.
                    if isinstance(mid, str) and mid.strip():
                        if mid in positions:
                            index = positions[mid]
                            old = found[index]
                            updated = ROOM_MESSAGE_FIELDS["updated_at"]
                            newer = room_message_time(row.get(updated)) > room_message_time(old.get(updated))
                            if row.get("deleted_at") or (newer and not old.get("deleted_at")):
                                found[index] = row
                            elif not old.get("deleted_at") and room_message_time(row.get(updated)) == room_message_time(
                                old.get(updated)
                            ):
                                found[index] = _tie(old, row)
                            continue
                        positions[mid] = len(found)
                    found.append(row)

                next_cursor = page.get("next_cursor")
                if isinstance(next_cursor, str) and next_cursor:
                    if next_cursor in seen_cursors:
                        break
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                    continue

                # No explicit next_cursor: fall back to raw unfiltered page length.
                if len(raw_items) < page_limit:
                    break
                last_raw = raw_items[-1]
                last_id = last_raw.get("id") if isinstance(last_raw, dict) else None
                if not isinstance(last_id, str) or last_id in seen_cursors:
                    break
                seen_cursors.add(last_id)
                cursor = last_id
        except Exception as exc:
            # The pages already delivered are still evidence of this read (room_outcome): a refusal seen
            # on page one survives a failure on page two. Their text is never used as a reply.
            if found:
                try:
                    exc.room_partial_rows = visible_messages({"items": found})  # type: ignore[attr-defined]
                except AttributeError:
                    pass
            raise
        return visible_messages({"items": found})

    def prepare_room(self, room_id: str) -> str | None:
        """Warm the Dot's thread (aeon/prepare) and return the route header to echo; None when unavailable."""
        now = time.monotonic()
        self._credentials(refresh=False)
        with self._routes_lock:
            cached = self._routes.get(room_id)
            if cached and cached[1] > now:
                return cached[0]
        extra = {ROOM_HEADERS["thread_route"]: cached[0]} if cached else None
        headers: dict[str, str] = {}
        try:
            self.request_json(
                "POST",
                ROOM_PATHS["prepare"].format(room=urllib.parse.quote(room_id, safe="")),
                json_body={},
                extra_headers=extra,
                response_headers=headers,
            )
        except RoomError as exc:
            # The official client tolerates 409 and 503 here; a warm-up never blocks the send.
            if exc.status_code in (409, 503):
                return None
            raise
        route = headers.get(ROOM_HEADERS["thread_route"].lower())
        if route:
            with self._routes_lock:
                self._routes[room_id] = (route, now + ROOM_PREPARE_TTL_SECONDS)
                while len(self._routes) > 128:
                    self._routes.pop(next(iter(self._routes)))
        return route or None

    def find_message_by_request_id(self, room_id: str, request_id: str) -> dict[str, Any] | None:
        """Return our stored message from the newest page, matched by the echoed request_id."""
        page = self.read_messages_raw(room_id, limit=MAX_PAGE_LIMIT)
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise RoomSendUncertainError("Cannot verify room message history.")
        field = ROOM_MESSAGE_FIELDS["request_id"]
        matches = [item for item in items if item.get(field) == request_id]
        if not matches:
            return None
        post = matches[0]
        mid = post.get(ROOM_MESSAGE_FIELDS["id"])
        if len(matches) != 1 or not isinstance(mid, str) or not mid.strip() or post.get("deleted_at"):
            raise RoomSendUncertainError("Missing or ambiguous room message receipt.")
        return post

    def send_message(
        self,
        text: str,
        *,
        dot_name: str | None = None,
        reply_to: str | None = None,
        reply_target: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        expected_room_id: str | None = None,
        idempotency_token: str | None = None,
    ) -> dict[str, Any]:
        clean_text = text.strip()
        if attachments is not None:
            if not isinstance(attachments, list) or not all(isinstance(a, dict) for a in attachments):
                raise ValidationError("attachments must be a list of JSON objects.")
            att_list = list(attachments)
        else:
            att_list = []
        if not clean_text and not att_list:
            raise ValidationError("Either text or attachments must be provided.")
        dot, room_id = self.resolve_dot(dot_name)
        if expected_room_id is not None and room_id != expected_room_id:
            raise ValidationError("Room destination changed before sending.")
        token = idempotency_token.strip() if isinstance(idempotency_token, str) and idempotency_token.strip() else None
        req_id = request_id_for_token(token) if token else str(uuid.uuid4())
        idem = token or req_id
        f = ROOM_SEND_FIELDS
        body: dict[str, Any] = {
            f["content"]: {f["text"]: clean_text, f["attachments"]: att_list},
            f["request_id"]: req_id,
            f["idempotency_token"]: idem,
            f["timezone_offset_min"]: _local_timezone_offset_min(),
        }
        if reply_to:
            reply_obj: dict[str, Any] = {f["reply_message_id"]: reply_to}
            if reply_target:
                reply_obj[f["reply_target"]] = reply_target
            body[f["reply_to"]] = reply_obj
        extra: dict[str, str] = {}
        if self.client_version:
            extra[ROOM_HEADERS["client_version"]] = self.client_version
        if self.room_prepare:
            route = self.prepare_room(room_id)
            if route:
                extra[ROOM_HEADERS["thread_route"]] = route
        sent = self.request_json(
            "POST",
            ROOM_PATHS["messages"].format(room=urllib.parse.quote(room_id, safe="")),
            json_body=body,
            extra_headers=extra or None,
        )
        receipt = sent.get(ROOM_MESSAGE_FIELDS["id"]) if isinstance(sent, dict) else None
        if not isinstance(receipt, str) or not receipt.strip():
            raise RoomSendUncertainError("The room send lacked a valid receipt. Reconcile before retrying.")
        return {
            "dot": dot_display_label(dot),
            "dot_id": dot.get("id"),
            "room_id": room_id,
            "message_id": receipt,
            "at": sent.get(ROOM_MESSAGE_FIELDS["created_at"]),
            "idempotency_token": idem,
            "request_id": req_id,
        }

    def mark_read(self, *, dot_name: str | None = None, last_read_at: str | None = None) -> dict[str, Any]:
        dot, room_id = self.resolve_dot(dot_name)
        ts = last_read_at or dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")
        res = self.request_json(
            "POST",
            f"/messaging/rooms/{urllib.parse.quote(room_id, safe='')}/read",
            json_body={"last_read_at": ts},
        )
        return {"dot": dot_display_label(dot), "room_id": room_id, "last_read_at": ts, "result": res}

    def add_reaction(
        self,
        message_id: str,
        reaction: str,
        *,
        dot_name: str | None = None,
        attachment_id: str | None = None,
        attachment_part_id: str | None = None,
    ) -> dict[str, Any]:
        if not message_id.strip() or not reaction.strip():
            raise ValidationError("message_id and reaction are required.")
        dot, room_id = self.resolve_dot(dot_name)
        body: dict[str, Any] = {"reaction": reaction}
        if attachment_id:
            body["attachment_id"] = attachment_id
        if attachment_part_id:
            body["attachment_part_id"] = attachment_part_id
        room_q = urllib.parse.quote(room_id, safe="")
        msg_q = urllib.parse.quote(message_id, safe="")
        res = self.request_json(
            "POST",
            f"/messaging/rooms/{room_q}/messages/{msg_q}/reactions",
            json_body=body,
        )
        return {
            "dot": dot_display_label(dot),
            "room_id": room_id,
            "message_id": message_id,
            "reaction": reaction,
            "result": res,
        }

    def remove_reaction(
        self,
        message_id: str,
        reaction: str,
        *,
        dot_name: str | None = None,
        attachment_id: str | None = None,
        attachment_part_id: str | None = None,
    ) -> dict[str, Any]:
        if not message_id.strip() or not reaction.strip():
            raise ValidationError("message_id and reaction are required.")
        dot, room_id = self.resolve_dot(dot_name)
        body: dict[str, Any] = {"reaction": reaction}
        if attachment_id:
            body["attachment_id"] = attachment_id
        if attachment_part_id:
            body["attachment_part_id"] = attachment_part_id
        room_q = urllib.parse.quote(room_id, safe="")
        msg_q = urllib.parse.quote(message_id, safe="")
        res = self.request_json(
            "DELETE",
            f"/messaging/rooms/{room_q}/messages/{msg_q}/reactions",
            json_body=body,
        )
        return {
            "dot": dot_display_label(dot),
            "room_id": room_id,
            "message_id": message_id,
            "reaction": reaction,
            "removed": True,
            "result": res,
        }

    # --- Files ---

    def upload_file(
        self,
        file_path: str | Path,
        *,
        dot_name: str | None = None,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        allowed_root: Path | None = None,
        deny_sensitive: bool = False,
    ) -> dict[str, Any]:
        src = _validate_safe_input_path(
            Path(file_path),
            allowed_root=allowed_root,
            deny_sensitive=deny_sensitive,
        )
        bounded_max = max(1, min(int(max_bytes), DEFAULT_MAX_DOWNLOAD_BYTES))
        size = src.stat().st_size
        if size > bounded_max:
            raise ValidationError(f"File exceeds max upload size ({size} > {bounded_max} bytes): {src.name}")
        # Read bytes once (bounded by 25 MiB) so HTTP retries never resend an exhausted stream at EOF.
        raw_bytes = src.read_bytes()
        if len(raw_bytes) > bounded_max:
            raise ValidationError(f"File exceeds max upload size ({len(raw_bytes)} > {bounded_max} bytes): {src.name}")
        mime_type = mimetypes.guess_type(src.name)[0] or "application/octet-stream"
        dot, room_id = self.resolve_dot(dot_name)
        return self._upload_bytes(dot, room_id, src.name, raw_bytes, mime_type)

    def upload_room_attachment(self, dot_id: str, room_id: str, artifact: Artifact) -> dict[str, str]:
        """Upload an already validated snapshot to the pinned room without staging a host file."""
        dot, current = self.resolve_dot(dot_id)
        if current != room_id or dot.get("id") != dot_id:
            raise ValidationError("Room attachment destination changed before upload.")
        receipt = self._upload_bytes(dot, room_id, artifact.metadata()["filename"], artifact.data, artifact.mime)
        return receipt["attachment"]

    def _upload_bytes(self, dot: dict, room_id: str, filename: str, raw_bytes: bytes, mime_type: str) -> dict:
        room_q = urllib.parse.quote(room_id, safe="")
        reserve = self.request_json(
            "POST",
            f"/messaging/rooms/{room_q}/files/uploads",
            json_body={
                "upload_id": str(uuid.uuid4()),
                "name": filename,
                "mime_type": mime_type,
                "size": len(raw_bytes),
                "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            },
        )
        if not isinstance(reserve, dict) or reserve.get("room_id", room_id) != room_id:
            raise BackendError("Invalid room upload reservation.")
        upload_id = reserve.get("upload_id") or reserve.get("id")
        if not isinstance(upload_id, str) or not upload_id.strip() or upload_id in (".", ".."):
            raise BackendError("File upload reservation did not return upload_id.")
        completed = self.request_json(
            "POST",
            f"/messaging/rooms/{room_q}/files/uploads/{urllib.parse.quote(str(upload_id), safe='')}/complete",
            files={"file": (filename, raw_bytes, mime_type)},
        )
        if not isinstance(completed, dict) or completed.get("room_id", room_id) != room_id:
            raise BackendError("Invalid room upload completion.")
        file_id = completed.get("file_id") or completed.get("id") or reserve.get("file_id")
        if not isinstance(file_id, str) or not file_id.strip():
            raise BackendError("Room upload did not return a file ID.")
        return {
            "dot": dot_display_label(dot),
            "room_id": room_id,
            "upload_id": upload_id,
            "file_id": file_id,
            "filename": filename,
            "mime_type": mime_type,
            "size": len(raw_bytes),
            "attachment": {"type": "file", "file_id": file_id},
        }

    @staticmethod
    def _download_asset(metadata: bytes, file_id: str, dest: Path, limit: int, budget: RetryBudget) -> tuple[int, str]:
        """Fetch a room file receipt without forwarding backend auth, cookies or redirects."""
        from .media import _PinnedHTTPS

        try:
            item = json.loads(metadata)
            if not isinstance(item, dict) or item.get("file_id") != file_id:
                raise ValueError
            url = item["download_url"]
            if not isinstance(url, str) or len(url) > 8192 or "\\" in url or any(ord(c) <= 32 for c in url):
                raise ValueError
            target = urllib.parse.urlsplit(url)
            if (
                target.scheme != "https"
                or target.port not in (443, None)
                or target.username is not None
                or not target.hostname
                or not target.hostname.endswith(".oaiusercontent.com")
                or target.fragment
                or "%" in target.netloc
            ):
                raise ValueError
            conn = _PinnedHTTPS(target.hostname, budget.deadline)
            try:
                path = target.path or "/"
                if target.query:
                    path += "?" + target.query
                conn.request("GET", path, headers={"Accept-Encoding": "identity"})
                with conn.getresponse() as response:
                    if response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity":
                        raise BackendError("Room file unavailable.", status_code=response.status)
                    if response.length is not None and response.length > limit:
                        raise ValidationError("Remote file exceeds max download size.")
                    written = 0
                    with dest.open("wb") as stream:
                        while True:
                            budget.remaining()
                            chunk = response.read1(min(65536, limit - written + 1))
                            if not chunk:
                                if response.length:
                                    raise BackendError("Room file download incomplete.")
                                return written, response.getheader("Content-Type", "application/octet-stream")
                            written += len(chunk)
                            if written > limit:
                                raise ValidationError("Remote file exceeds max download size.")
                            stream.write(chunk)
            finally:
                conn.finish()
        except (ValidationError, BackendError):
            raise
        except Exception:
            # Transport exceptions may contain signed query parameters.
            raise BackendError("Invalid or unavailable room download.") from None

    @guarded("download")
    def download_file(
        self,
        file_id: str,
        dest_path: str | Path,
        *,
        dot_name: str | None = None,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        allowed_root: Path | None = None,
        deny_sensitive: bool = False,
    ) -> dict[str, Any]:
        if not file_id.strip():
            raise ValidationError("file_id is required.")
        if int(max_bytes) <= 0:
            raise ValidationError("max_bytes must be a positive integer.")
        bounded_max = min(int(max_bytes), DEFAULT_MAX_DOWNLOAD_BYTES)
        dest = _validate_safe_output_path(
            Path(dest_path),
            allowed_root=allowed_root,
            deny_sensitive=deny_sensitive,
        )
        dot, room_id = self.resolve_dot(dot_name)
        room_q = urllib.parse.quote(room_id, safe="")
        file_q = urllib.parse.quote(file_id, safe="")
        url = f"{self.base_url}/messaging/rooms/{room_q}/files/{file_q}"

        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)
        budget = RetryBudget(self.timeout, None)
        refreshed = False
        max_retries = 0 if retry_owner.get() else self.max_retries
        attempt = 0

        try:
            while True:
                with request_deadline(budget.deadline):
                    headers, used_token = self._headers(
                        content_type=None, extra={"Accept": "*/*", "Accept-Encoding": "identity"}
                    )
                try:
                    with self._client.stream(
                        "GET", url, headers=headers, timeout=budget.remaining(), follow_redirects=False
                    ) as resp:
                        upstream.require_identity(resp)
                        check_status(self.auth, resp)
                        if resp.status_code == 401 and not refreshed:
                            refreshed = True
                            with request_deadline(budget.deadline):
                                self.auth.refresh(previous_access_token=used_token)
                            continue
                        if resp.status_code in (408, 429, 500, 502, 503, 504) and attempt < max_retries:
                            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                            error = BackendError(
                                f"File download failed with HTTP {resp.status_code}",
                                status_code=resp.status_code,
                                retry_after=retry_after,
                            )
                            budget.retry(error, self._backoff_delay(attempt, retry_after=retry_after), self._sleep)
                            attempt += 1
                            continue
                        if resp.status_code != 200:
                            raise BackendError(
                                f"File download failed with HTTP {resp.status_code}",
                                status_code=resp.status_code,
                            )
                        content_type = resp.headers.get("Content-Type", "")
                        if content_type.partition(";")[0].strip().lower() == "application/json":
                            metadata = bytearray()
                            for chunk in resp.iter_bytes(chunk_size=65536):
                                budget.remaining()
                                if len(metadata) + len(chunk) > 65536:
                                    raise BackendError("Oversized room file metadata.")
                                metadata.extend(chunk)
                            written, content_type = self._download_asset(
                                bytes(metadata), file_id, tmp_path, bounded_max, budget
                            )
                        else:
                            content_len = resp.headers.get("Content-Length")
                            if content_len and content_len.isdigit() and int(content_len) > bounded_max:
                                raise ValidationError(
                                    f"Remote file exceeds max download size ({content_len} > {bounded_max} bytes)."
                                )
                            written = 0
                            with tmp_path.open("wb") as out_f:
                                for chunk in resp.iter_bytes(chunk_size=65536):
                                    budget.remaining()
                                    written += len(chunk)
                                    if written > bounded_max:
                                        raise ValidationError(
                                            f"Download aborted: exceeded max download size ({bounded_max} bytes)."
                                        )
                                    out_f.write(chunk)
                        atomic_replace(tmp_path, dest)
                        return {
                            "dot": dot_display_label(dot),
                            "room_id": room_id,
                            "file_id": file_id,
                            "path": str(dest),
                            "bytes": written,
                            "content_type": content_type,
                        }
                except httpx.TransportError as exc:
                    error = BackendError("Download stream interrupted.", status_code=504)
                    if attempt >= max_retries:
                        raise error from exc
                    budget.retry(error, backoff(attempt), self._sleep)
                    attempt += 1
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # --- Elicitations ---

    def get_elicitation(self, message_id: str, *, dot_name: str | None = None, inspect: bool = True) -> dict[str, Any]:
        if not message_id.strip():
            raise ValidationError("message_id is required.")
        dot, room_id = self.resolve_dot(dot_name)
        room_q = urllib.parse.quote(room_id, safe="")
        msg_q = urllib.parse.quote(message_id, safe="")
        res = self.request_json(
            "GET",
            f"/messaging/rooms/{room_q}/messages/{msg_q}/elicitation",
            params={"inspect": "true" if inspect else "false"},
        )
        return {"dot": dot_display_label(dot), "room_id": room_id, "message_id": message_id, "elicitation": res}

    def respond_elicitation(
        self,
        message_id: str,
        response: dict[str, Any],
        *,
        dot_name: str | None = None,
    ) -> dict[str, Any]:
        if not message_id.strip():
            raise ValidationError("message_id is required.")
        if not isinstance(response, dict):
            raise ValidationError("response must be a JSON object.")
        dot, room_id = self.resolve_dot(dot_name)
        room_q = urllib.parse.quote(room_id, safe="")
        msg_q = urllib.parse.quote(message_id, safe="")
        res = self.request_json(
            "POST",
            f"/messaging/rooms/{room_q}/messages/{msg_q}/elicitation/response",
            json_body=response,
        )
        return {"dot": dot_display_label(dot), "room_id": room_id, "message_id": message_id, "result": res}

    # --- Orchestration, Threads, Computers, Runtime, Automations, Activity, Plugins, Usage ---

    def list_threads(
        self,
        *,
        dot_name: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        seen = set()
        items = []
        capacity = max(1, min(limit, 100))
        skipped = 0
        hidden = 0
        # Upstream may return empty pages with a continuation, even with no local filtering.
        for page in range(8):
            seen.add(cursor)
            try:
                res = self.request_json(
                    "GET",
                    BACKEND_PATHS["dot_threads"].format(dot=dot_id),
                    params={
                        "limit": capacity - len(items),
                        "cursor": cursor,
                        "include_hidden": "true" if include_hidden else "false",
                    },
                )
            except BridgeError as exc:
                transient = exc.code == "upstream_unavailable" or (
                    isinstance(exc, BackendError)
                    and (
                        exc.status_code in RETRYABLE_STATUS
                        or (exc.status_code is None and isinstance(exc.__cause__, httpx.TransportError))
                    )
                )
                if not page or not transient:
                    raise
                # Keep the last validated page and its cursor for the continuation below.
                break
            if not isinstance(res, dict) or not isinstance(res.get("items"), list):
                raise BridgeError("Missing thread list. Call dot_threads again.", code="invalid_response")
            cursor = res.get("cursor")
            more = res.get("has_more")
            if ("has_more" in res and (not isinstance(more, bool) or more != bool(cursor))) or (
                cursor is not None and (not isinstance(cursor, str) or not cursor.strip() or cursor in seen)
            ):
                raise BridgeError("Invalid thread cursor. Call dot_threads without a cursor.", code="invalid_response")
            items.extend(res["items"])
            count = res.get("hidden_count")
            hidden = hidden + count if hidden is not None and type(count) is int and count >= 0 else None
            if len(items) >= capacity or not cursor:
                break
            skipped += not res["items"]
        if cursor and len(items) < capacity:
            res.update(
                status="partial",
                suggested_action="More pages may contain visible threads. Call dot_threads with this cursor.",
                next_call={
                    "tool": "dot_threads",
                    "arguments": {
                        "cursor": cursor,
                        "limit": limit,
                        "include_hidden": include_hidden,
                        **({"dot": dot_name} if dot_name else {}),
                    },
                },
            )
        res["items"] = items
        if skipped:
            res["empty_pages_skipped"] = skipped
        if hidden is None:
            res.pop("hidden_count", None)
        elif hidden:
            res["hidden_count"] = hidden
        return {**res, "dot": dot_display_label(dot), "dot_id": dot.get("id")}

    def get_dot_by_thread(self, thread_id: str) -> dict[str, Any]:
        if not thread_id.strip():
            raise ValidationError("thread_id is required.")
        return self.request_json("GET", BACKEND_PATHS["dot_by_thread"].format(thread=_q(thread_id)))

    def get_root_thread(self, *, dot_name: str | None = None) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        return self.request_json("GET", BACKEND_PATHS["dot_root_thread"].format(dot=dot_id))

    def start_dot_thread(
        self,
        *,
        dot_name: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        return self.request_json("POST", BACKEND_PATHS["start_dot_thread"].format(dot=dot_id), json_body=body or {})

    def list_computers(
        self,
        *,
        dot_name: str | None = None,
        include_cloud: bool = False,
        include_shareable_computers: bool = True,
    ) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self._computer_inventory(dot_id, include_cloud, include_shareable_computers)
        return {**res, "dot": dot_display_label(dot), "dot_id": dot.get("id")}

    def _computer_inventory(
        self, dot_id: str, include_cloud: bool, include_shareable_computers: bool
    ) -> dict[str, Any]:
        return self.request_json(
            "GET",
            BACKEND_PATHS["dot_computers"].format(dot=dot_id),
            params={
                "include_cloud": "true" if include_cloud else "false",
                "include_shareable_computers": "true" if include_shareable_computers else "false",
            },
        )

    def register_computer(self, installation_id: str, display_name: str) -> str:
        """Upsert one Local Work computer. The executor is also its environment."""
        if not installation_id.strip() or not display_name.strip():
            raise ValidationError("Registration needs a name and installation. Run dot_bridge computer register.")
        reply = self.request_json(
            "POST",
            BACKEND_PATHS["flora_executor"],
            json_body={
                "installation_id": installation_id,
                "displayName": display_name,
                "selected_capability_roots": [],
            },
        )
        executor = reply.get("executor_id") if isinstance(reply, dict) else None
        if not isinstance(executor, str) or not executor.strip():
            raise BackendError("ChatGPT returned no executor. Retry dot_bridge computer register.")
        return executor

    def computer_action(
        self,
        environment_id: str,
        action: str,
        *,
        dot_name: str | None = None,
        body: dict[str, Any] | None = None,
        expected_thread_id: str | None = None,
    ) -> dict[str, Any]:
        allowed = ("connect", "connect-and-replace", "disconnect")
        if action not in allowed:
            raise ValidationError(f"Unsupported computer action {action!r}; expected one of {allowed}.")
        if not environment_id.strip():
            raise ValidationError("environment_id is required.")
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        env_q = urllib.parse.quote(environment_id, safe="")
        params = None
        if action in ("connect", "connect-and-replace"):
            thread_id = expected_thread_id
            if thread_id is None:
                inventory = self._computer_inventory(dot_id, include_cloud=True, include_shareable_computers=True)
                thread_id = inventory.get("thread_id") if isinstance(inventory, dict) else None
            if not isinstance(thread_id, str) or not thread_id.strip():
                raise BackendError("Computer list lacks a thread_id. Run dot_bridge computers before connecting.")
            params = {"expected_thread_id": thread_id}
        res = self.request_json(
            "POST",
            BACKEND_PATHS["dot_computer_action"].format(dot=dot_id, environment=env_q, action=action),
            params=params,
            json_body=body or {},
        )
        return {"dot": dot_display_label(dot), "environment_id": environment_id, "action": action, "result": res}

    def environment_status(self, *, dot_name: str | None = None) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json("GET", BACKEND_PATHS["dot_environment_status"].format(dot=dot_id))
        return {**res, "dot": dot_display_label(dot), "dot_id": dot.get("id")}

    def environment_action(
        self,
        action: str,
        *,
        dot_name: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        allowed = ("wake", "recreate")
        if action not in allowed:
            raise ValidationError(f"Unsupported environment action {action!r}; expected one of {allowed}.")
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json(
            "POST", BACKEND_PATHS["dot_environment_action"].format(dot=dot_id, action=action), json_body=body or {}
        )
        return {"dot": dot_display_label(dot), "action": action, "result": res}

    def runtime_action(
        self,
        action: str,
        *,
        dot_name: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        allowed = ("pause", "resume")
        if action not in allowed:
            raise ValidationError(f"Unsupported runtime action {action!r}; expected one of {allowed}.")
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json(
            "POST", BACKEND_PATHS["dot_runtime_action"].format(dot=dot_id, action=action), json_body=body or {}
        )
        return {"dot": dot_display_label(dot), "action": action, "result": res}

    def list_automations(
        self,
        *,
        dot_name: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json(
            "GET",
            BACKEND_PATHS["dot_automations"].format(dot=dot_id),
            params={"limit": max(1, min(limit, 100)), "cursor": cursor},
        )
        return {**res, "dot": dot_display_label(dot), "dot_id": dot.get("id")}

    def automation_action(
        self,
        action: str,
        payload: dict[str, Any],
        *,
        dot_name: str | None = None,
    ) -> dict[str, Any]:
        allowed = ("set_status", "remove")
        if action not in allowed:
            raise ValidationError(f"Unsupported automation action {action!r}; expected one of {allowed}.")
        if not isinstance(payload, dict):
            raise ValidationError("payload must be a JSON object.")
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json(
            "POST", BACKEND_PATHS["dot_automation_action"].format(dot=dot_id, action=action), json_body=payload
        )
        return {"dot": dot_display_label(dot), "action": action, "result": res}

    def list_activity_topics(self, *, dot_name: str | None = None) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json("GET", BACKEND_PATHS["dot_activity_topics"].format(dot=dot_id))
        return {**res, "dot": dot_display_label(dot), "dot_id": dot.get("id")}

    def list_activity_items(self, topic_id: str, *, dot_name: str | None = None) -> dict[str, Any]:
        if not topic_id.strip():
            raise ValidationError("topic_id is required.")
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        topic_q = urllib.parse.quote(topic_id, safe="")
        res = self.request_json("GET", BACKEND_PATHS["dot_activity_items"].format(dot=dot_id, topic=topic_q))
        return {**res, "dot": dot_display_label(dot), "topic_id": topic_id}

    def list_plugins(self, *, dot_name: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Plugins installed for the account, which every Dot of the account uses. The plugin service is
        account-wide: there is no per-Dot route (GitHub issue 55). `dot`, when given, must name a Dot."""
        if dot_name:
            self.resolve_dot(dot_name)
        plugins: list[dict[str, Any]] = []
        token: str | None = None
        seen: set[str] = set()
        while True:
            res = self.request_json(
                "GET", BACKEND_PATHS["installed_plugins"], params={"limit": max(1, min(limit, 100)), "pageToken": token}
            )
            page = _inventory_rows(res, "plugins", "name", "dot_plugins")
            plugins.extend(_plugin_row(p) for p in page)
            token = _inventory_cursor(res.get("pagination", {}), "next_page_token", seen, "dot_plugins")
            if token is None:
                break
        return {"scope": "account", "count": len(plugins), "plugins": plugins}

    def get_usage(self) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["usage"])

    def get_wham_models(self, *, client_version: str | None = None) -> dict[str, Any]:
        ver = (client_version or "").strip() or detect_codex_cli_version()
        return self.request_json("GET", BACKEND_PATHS["models"], params={"client_version": ver})

    def get_plan_limit_history(self) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["plan_limit_history"])

    def get_daily_token_usage_breakdown(self) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["daily_token_usage"])

    def get_daily_workspace_user_token_usage_breakdown(self) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["daily_workspace_usage"])

    def get_rate_limit_reset_credits(self) -> dict[str, Any]:
        return self.request_json("GET", BACKEND_PATHS["reset_credits"])

    def query_thread_usage(self, thread_ids: list[str]) -> dict[str, Any]:
        clean = [tid.strip() for tid in thread_ids if isinstance(tid, str) and tid.strip()]
        if not clean:
            raise ValidationError("thread_ids must contain at least one thread_id.")
        return self.request_json(
            "POST",
            BACKEND_PATHS["thread_usage"],
            json_body={"threads": [{"thread_id": tid} for tid in clean]},
        )

    def get_account_plan_flags(self) -> dict[str, Any]:
        """Fetch /accounts/check/v5 and return ONLY non-PII plan and feature-flag metadata."""
        raw = self.request_json("GET", BACKEND_PATHS["accounts_check"])
        accounts = raw.get("accounts") if isinstance(raw.get("accounts"), dict) else {}
        out_accounts: list[dict[str, Any]] = []
        for entry in accounts.values():
            if not isinstance(entry, dict):
                continue
            acct = entry.get("account") if isinstance(entry.get("account"), dict) else {}
            entitlement = entry.get("entitlement") if isinstance(entry.get("entitlement"), dict) else {}
            features = entry.get("features") if isinstance(entry.get("features"), list) else []
            safe_flags = sorted(
                str(f)
                for f in features
                if isinstance(f, str)
                and any(k in f.lower() for k in ("dot", "orbit", "aeon", "codex", "credit", "billing", "business"))
            )
            out_accounts.append(
                {
                    "plan_type": acct.get("plan_type") or entitlement.get("subscription_plan"),
                    "structure": acct.get("structure"),
                    "has_active_subscription": bool(entitlement.get("has_active_subscription", False)),
                    "flags": safe_flags,
                }
            )
        return {"accounts": out_accounts}

    # --- Real-time endpoints ---

    def get_ws_url(self) -> str:
        data = self.request_json("GET", ROOM_PATHS["ws_url"])
        ws_url = data.get("websocket_url")
        if not isinstance(ws_url, str) or not ws_url.strip():
            raise BackendError("GET /celsius/ws/user did not return websocket_url.")
        return ws_url.strip()

    def iter_room_live_sse(
        self, room_id: str, *, timeout: float = 60.0, stop_event: threading.Event | None = None
    ) -> Iterator[dict[str, Any]]:
        """Open POST /messaging/rooms/{room}/live SSE stream and yield parsed JSON events."""
        import json

        url = self.base_url + ROOM_PATHS["live"].format(room=urllib.parse.quote(room_id, safe=""))
        headers, _ = self._headers(content_type="application/json", extra={"Accept": "text/event-stream"})
        with self._client.stream("POST", url, json={}, headers=headers, timeout=timeout) as resp:
            self._capture_codex_headers(resp.headers)
            check_status(self.auth, resp)
            if resp.status_code >= 400:
                raise BackendError(
                    f"POST {ROOM_PATHS['live']} returned HTTP {resp.status_code}.",
                    status_code=resp.status_code,
                )
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            # Accept missing/empty Content-Type (chatgpt.com SSE may omit it), reject explicit non-SSE types.
            if ctype and ctype not in ("text/event-stream", "application/octet-stream"):
                raise BackendError(
                    f"POST {ROOM_PATHS['live']} returned unexpected Content-Type: {ctype!r}",
                    status_code=resp.status_code,
                )
            event_name: str | None = None
            data_lines: list[str] = []
            for line in resp.iter_lines():
                if stop_event is not None and stop_event.is_set():
                    return
                if line == "":
                    if data_lines:
                        raw = "\n".join(data_lines)
                        try:
                            parsed = json.loads(raw)
                        except ValueError:
                            parsed = {"raw": raw}
                        if isinstance(parsed, dict):
                            if event_name and "event" not in parsed:
                                parsed["event"] = event_name
                            yield parsed
                    event_name = None
                    data_lines = []
                elif line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
