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
import mimetypes
import os
import random
import stat
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

from .auth import AuthManager
from .errors import AuthError, BackendError, UsageLimitExceededError, ValidationError, redact_text
from .messages import normalize_message, visible_messages
from .runtime_env import codex_cli_user_agent, detect_codex_cli_version, make_httpx_client, resolve_iana_timezone

DEFAULT_BASE_URL = "https://chatgpt.com/backend-api"
DEFAULT_USER_AGENT = "codex_cli_rs/0.177.3"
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
MAX_PAGE_LIMIT = 50
_THREAD_START_PREFIX = "/tbo/start_dot_thread/"
_THREAD_INDETERMINATE = "Thread creation outcome is indeterminate. Check existing threads before retrying."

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


def _parse_retry_after(header_val: str | None) -> float | None:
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
        delta = (parsed_dt - dt.datetime.now(dt.UTC)).total_seconds()
        return min(max(0.0, delta), MAX_RETRY_AFTER_SECONDS)
    except (TypeError, ValueError):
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


def _replace_with_retry(src: Path, dst: Path) -> None:
    last_err: OSError | None = None
    for attempt in range(1, 12):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last_err = exc
            time.sleep(0.05 * attempt)
    if last_err is not None:
        raise last_err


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
    ) -> None:
        self.auth = auth
        env_base = os.environ.get("DOT_BRIDGE_BASE_URL")
        self.base_url = (base_url or env_base or DEFAULT_BASE_URL).rstrip("/")
        self.user_agent = user_agent or codex_cli_user_agent()
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self._sleep = sleep_fn or time.sleep
        self._cache = _TtlCache(ttl_seconds=cache_ttl)
        self._owns_client = http_client is None
        self._client = http_client or make_httpx_client(timeout=timeout, follow_redirects=False)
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

    def _headers(
        self,
        *,
        content_type: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], str]:
        creds = self.auth.read(refresh_if_expired=True)
        headers: dict[str, str] = {
            "Authorization": f"Bearer {creds.access_token}",
            "ChatGPT-Account-Id": creds.account_id,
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
            headers.update(extra)
        return headers, creds.access_token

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
    ) -> Any:
        url = self.base_url + path
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        refreshed_after_401 = False
        # Thread creation has no verified idempotency guarantee.
        starting_thread = method.upper() == "POST" and path.startswith(_THREAD_START_PREFIX)
        attempt = 0

        while True:
            content_type = "application/json" if (files is None and json_body is not None) else None
            headers, used_token = self._headers(content_type=content_type, extra=extra_headers)
            try:
                resp = self._client.request(
                    method,
                    url,
                    params=clean_params or None,
                    json=json_body if files is None else None,
                    files=files,
                    headers=headers,
                    timeout=timeout or self.timeout,
                    **({"follow_redirects": False} if starting_thread else {}),
                )
            except httpx.HTTPError as exc:
                if starting_thread:
                    raise BackendError(_THREAD_INDETERMINATE) from exc
                if attempt < self.max_retries:
                    self._backoff(attempt)
                    attempt += 1
                    continue
                if isinstance(exc, httpx.TimeoutException):
                    raise BackendError(f"{method} {path} timed out: {exc}") from exc
                raise BackendError(f"Could not reach ChatGPT ({method} {path}): {exc}") from exc

            self._capture_codex_headers(resp.headers)

            # Single 401 refresh does not consume transient retry budget.
            if resp.status_code == 401 and not refreshed_after_401:
                refreshed_after_401 = True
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

            if resp.status_code in RETRYABLE_STATUS:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                if resp.status_code == 429:
                    snippet_raw = resp.text[:240]
                    # Fail fast on account-level spent windows or waits exceeding retry budget.
                    if (retry_after is not None and retry_after > MAX_BACKOFF_SECONDS) or _is_usage_limit_body(
                        snippet_raw
                    ):
                        raise UsageLimitExceededError(
                            f"{method} {path} hit usage limit (HTTP 429): {redact_text(snippet_raw)}",
                            status_code=429,
                            retry_after=retry_after,
                        )
                if not starting_thread and attempt < self.max_retries:
                    self._backoff(attempt, retry_after=retry_after)
                    attempt += 1
                    continue
                snippet = redact_text(resp.text[:240])
                raise BackendError(
                    f"{method} {path} returned HTTP {resp.status_code}: {snippet}",
                    status_code=resp.status_code,
                    retry_after=retry_after,
                )

            if resp.status_code >= 400:
                snippet = redact_text(resp.text[:240])
                raise BackendError(
                    f"{method} {path} returned HTTP {resp.status_code}: {snippet}",
                    status_code=resp.status_code,
                )

            if resp.status_code == 204 or not resp.content:
                return {}
            try:
                return resp.json()
            except ValueError as exc:
                raise BackendError(
                    f"{method} {path} returned non-JSON response (HTTP {resp.status_code}).",
                    status_code=resp.status_code,
                ) from exc

    def _backoff(self, attempt: int, *, retry_after: float | None = None) -> None:
        if retry_after is not None:
            delay = min(retry_after, MAX_BACKOFF_SECONDS)
        else:
            base = min(float(2**attempt), MAX_BACKOFF_SECONDS)
            delay = base * (0.7 + random.random() * 0.6)
        self._sleep(min(delay, MAX_BACKOFF_SECONDS))

    # --- Dots (/tbo) ---

    def list_dots(self, *, use_cache: bool = True) -> list[dict[str, Any]]:
        if use_cache:
            hit, cached = self._cache.get("dots:list")
            if hit:
                return list(cached)
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = self.request_json(
                "GET",
                "/tbo",
                params={"limit": 25, "include_room_preview": "false", "cursor": cursor},
            )
            page_items = page.get("items") or []
            if isinstance(page_items, list):
                items.extend(d for d in page_items if isinstance(d, dict))
            cursor = page.get("cursor")
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        active = [d for d in items if d.get("status") != "deleting"]
        self._cache.set("dots:list", active)
        return list(active)

    def get_primary_dot(self) -> dict[str, Any]:
        return self.request_json("GET", "/tbo/primary")

    def get_dot(self, dot_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/tbo/{urllib.parse.quote(dot_id, safe='')}")

    def get_dot_messaging_room(self, dot_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/tbo/{urllib.parse.quote(dot_id, safe='')}/messaging-room")

    def resolve_dot(self, name_or_id: str | None = None, *, use_cache: bool = True) -> tuple[dict[str, Any], str]:
        """Resolve a Dot by display name, id, or primary default, returning (dot, room_id)."""
        dots = self.list_dots(use_cache=use_cache)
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
                    prim_id = prim.get("tbo_id") or prim.get("id")
                    if prim_id:
                        matches = [d for d in dots if str(d.get("id", "")) == str(prim_id)]
                except BackendError:
                    matches = []
            if not matches:
                matches = dots[:1]

        if not matches:
            known = [d.get("display_name") for d in dots]
            raise BackendError(f"No Dot matching {name_or_id!r}. Known Dots: {known}")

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
            raise BackendError(f"Dot {dot.get('display_name')!r} has no messaging room.")
        self._cache.set(cache_key, room_id)
        return dot, room_id

    # --- Messaging (/messaging/rooms/{room}) ---

    def get_room(self, room_id: str, *, use_cache: bool = True) -> dict[str, Any]:
        cache_key = f"room:{room_id}"
        if use_cache:
            hit, cached = self._cache.get(cache_key)
            if hit:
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
        reply_root_message_id: str | None = None,
    ) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        cursor: str | None = after
        seen_cursors: set[str] = {after}
        seen_ids: set[str] = set()

        for _ in range(max_pages):
            if reply_root_message_id is None:
                page = self.read_messages_raw(room_id, limit=page_limit, after=cursor)
            else:
                page = self.read_messages_raw(
                    room_id,
                    limit=page_limit,
                    after=cursor,
                    reply_root_message_id=reply_root_message_id,
                )
            raw_items = page.get("items") if isinstance(page.get("items"), list) else []
            for vis in visible_messages(page):
                mid = vis.get("id")
                if isinstance(mid, str) and mid in seen_ids:
                    continue
                if isinstance(mid, str):
                    seen_ids.add(mid)
                found.append(vis)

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

        return found

    def send_message(
        self,
        text: str,
        *,
        dot_name: str | None = None,
        reply_to: str | None = None,
        reply_target: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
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
        req_id = str(uuid.uuid4())
        idem = idempotency_token.strip() if isinstance(idempotency_token, str) and idempotency_token.strip() else req_id
        body: dict[str, Any] = {
            "content": {"text": clean_text, "attachments": att_list},
            "request_id": req_id,
            "idempotency_token": idem,
            "timezone_offset_min": _local_timezone_offset_min(),
        }
        if reply_to:
            reply_obj: dict[str, Any] = {"message_id": reply_to}
            if reply_target:
                reply_obj["target"] = reply_target
            body["reply_to"] = reply_obj
        sent = self.request_json(
            "POST",
            f"/messaging/rooms/{urllib.parse.quote(room_id, safe='')}/messages",
            json_body=body,
        )
        return {
            "dot": dot_display_label(dot),
            "dot_id": dot.get("id"),
            "room_id": room_id,
            "message_id": sent.get("id"),
            "at": sent.get("created_at"),
            "idempotency_token": idem,
        }

    def mark_read(self, *, dot_name: str | None = None, last_read_at: str | None = None) -> dict[str, Any]:
        dot, room_id = self.resolve_dot(dot_name)
        ts = last_read_at or dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")
        res = self.request_json(
            "POST",
            f"/messaging/rooms/{urllib.parse.quote(room_id, safe='')}/read",
            json_body={"last_read_at": ts},
        )
        return {"dot": dot.get("display_name"), "room_id": room_id, "last_read_at": ts, "result": res}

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
            "dot": dot.get("display_name"),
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
            "dot": dot.get("display_name"),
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
        room_q = urllib.parse.quote(room_id, safe="")
        reserve = self.request_json(
            "POST",
            f"/messaging/rooms/{room_q}/files/uploads",
            json_body={"filename": src.name, "mime_type": mime_type, "size": len(raw_bytes)},
        )
        upload_id = reserve.get("upload_id") or reserve.get("id")
        if not upload_id:
            raise BackendError("File upload reservation did not return upload_id.")
        completed = self.request_json(
            "POST",
            f"/messaging/rooms/{room_q}/files/uploads/{urllib.parse.quote(str(upload_id), safe='')}/complete",
            files={"file": (src.name, raw_bytes, mime_type)},
        )
        file_id = completed.get("file_id") or completed.get("id") or reserve.get("file_id")
        return {
            "dot": dot.get("display_name"),
            "room_id": room_id,
            "upload_id": upload_id,
            "file_id": file_id,
            "filename": src.name,
            "mime_type": mime_type,
            "size": len(raw_bytes),
            "attachment": {"type": "file", "file_id": file_id},
        }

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
        refreshed = False
        attempt = 0

        try:
            while True:
                headers, used_token = self._headers(content_type=None, extra={"Accept": "*/*"})
                with self._client.stream("GET", url, headers=headers, timeout=self.timeout) as resp:
                    if resp.status_code == 401 and not refreshed:
                        refreshed = True
                        self.auth.refresh(previous_access_token=used_token)
                        continue
                    if resp.status_code in (408, 429, 500, 502, 503, 504) and attempt < self.max_retries:
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                        self._backoff(attempt, retry_after=retry_after)
                        attempt += 1
                        continue
                    if resp.status_code != 200:
                        detail = ""
                        if resp.status_code >= 400:
                            body_err = redact_text(resp.read().decode("utf-8", errors="replace")[:240])
                            detail = f": {body_err}"
                        raise BackendError(
                            f"File download failed with HTTP {resp.status_code}{detail}",
                            status_code=resp.status_code,
                        )
                    content_len = resp.headers.get("Content-Length")
                    if content_len and content_len.isdigit() and int(content_len) > bounded_max:
                        raise ValidationError(
                            f"Remote file exceeds max download size ({content_len} > {bounded_max} bytes)."
                        )
                    written = 0
                    with tmp_path.open("wb") as out_f:
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            written += len(chunk)
                            if written > bounded_max:
                                raise ValidationError(
                                    f"Download aborted: exceeded max download size ({bounded_max} bytes)."
                                )
                            out_f.write(chunk)
                    _replace_with_retry(tmp_path, dest)
                    return {
                        "dot": dot.get("display_name"),
                        "room_id": room_id,
                        "file_id": file_id,
                        "path": str(dest),
                        "bytes": written,
                        "content_type": resp.headers.get("Content-Type"),
                    }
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
        return {"dot": dot.get("display_name"), "room_id": room_id, "message_id": message_id, "elicitation": res}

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
        return {"dot": dot.get("display_name"), "room_id": room_id, "message_id": message_id, "result": res}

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
        res = self.request_json(
            "GET",
            f"/tbo/{dot_id}/threads",
            params={
                "limit": max(1, min(limit, 100)),
                "cursor": cursor,
                "include_hidden": "true" if include_hidden else "false",
            },
        )
        return {"dot": dot.get("display_name"), "dot_id": dot.get("id"), **res}

    def get_dot_by_thread(self, thread_id: str) -> dict[str, Any]:
        if not thread_id.strip():
            raise ValidationError("thread_id is required.")
        return self.request_json("GET", f"/tbo/by-thread/{urllib.parse.quote(thread_id, safe='')}")

    def get_root_thread(self, *, dot_name: str | None = None) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        return self.request_json("GET", f"/tbo/{dot_id}/root-thread")

    def start_dot_thread(
        self,
        *,
        dot_name: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        return self.request_json("POST", _THREAD_START_PREFIX + dot_id, json_body=body or {})

    def list_computers(
        self,
        *,
        dot_name: str | None = None,
        include_cloud: bool = False,
        include_shareable_computers: bool = True,
    ) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json(
            "GET",
            f"/tbo/{dot_id}/computers",
            params={
                "include_cloud": "true" if include_cloud else "false",
                "include_shareable_computers": "true" if include_shareable_computers else "false",
            },
        )
        return {"dot": dot.get("display_name"), "dot_id": dot.get("id"), **res}

    def computer_action(
        self,
        environment_id: str,
        action: str,
        *,
        dot_name: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        allowed = ("connect", "connect-and-replace", "disconnect")
        if action not in allowed:
            raise ValidationError(f"Unsupported computer action {action!r}; expected one of {allowed}.")
        if not environment_id.strip():
            raise ValidationError("environment_id is required.")
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        env_q = urllib.parse.quote(environment_id, safe="")
        res = self.request_json("POST", f"/tbo/{dot_id}/computers/{env_q}/{action}", json_body=body or {})
        return {"dot": dot.get("display_name"), "environment_id": environment_id, "action": action, "result": res}

    def environment_status(self, *, dot_name: str | None = None) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json("GET", f"/tbo/{dot_id}/environment/status")
        return {"dot": dot.get("display_name"), "dot_id": dot.get("id"), **res}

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
        res = self.request_json("POST", f"/tbo/{dot_id}/environment/{action}", json_body=body or {})
        return {"dot": dot.get("display_name"), "action": action, "result": res}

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
        res = self.request_json("POST", f"/tbo/{dot_id}/runtime/{action}", json_body=body or {})
        return {"dot": dot.get("display_name"), "action": action, "result": res}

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
            f"/tbo/{dot_id}/automations",
            params={"limit": max(1, min(limit, 100)), "cursor": cursor},
        )
        return {"dot": dot.get("display_name"), "dot_id": dot.get("id"), **res}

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
        res = self.request_json("POST", f"/tbo/{dot_id}/automations/{action}", json_body=payload)
        return {"dot": dot.get("display_name"), "action": action, "result": res}

    def list_activity_topics(self, *, dot_name: str | None = None) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json("GET", f"/tbo/{dot_id}/activity/topics")
        return {"dot": dot.get("display_name"), "dot_id": dot.get("id"), **res}

    def list_activity_items(self, topic_id: str, *, dot_name: str | None = None) -> dict[str, Any]:
        if not topic_id.strip():
            raise ValidationError("topic_id is required.")
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        topic_q = urllib.parse.quote(topic_id, safe="")
        res = self.request_json("GET", f"/tbo/{dot_id}/activity/topics/{topic_q}/items")
        return {"dot": dot.get("display_name"), "topic_id": topic_id, **res}

    def list_plugins(self, *, dot_name: str | None = None) -> dict[str, Any]:
        dot, _ = self.resolve_dot(dot_name)
        dot_id = urllib.parse.quote(str(dot["id"]), safe="")
        res = self.request_json("GET", f"/tbo/{dot_id}/plugins/installed")
        return {"dot": dot.get("display_name"), "dot_id": dot.get("id"), **res}

    def get_usage(self) -> dict[str, Any]:
        return self.request_json("GET", "/wham/usage")

    def get_wham_models(self, *, client_version: str | None = None) -> dict[str, Any]:
        ver = (client_version or "").strip() or detect_codex_cli_version()
        return self.request_json("GET", "/wham/models", params={"client_version": ver})

    def get_plan_limit_history(self) -> dict[str, Any]:
        return self.request_json("GET", "/wham/usage/plan_limit_history")

    def get_daily_token_usage_breakdown(self) -> dict[str, Any]:
        return self.request_json("GET", "/wham/usage/daily-token-usage-breakdown")

    def get_daily_workspace_user_token_usage_breakdown(self) -> dict[str, Any]:
        return self.request_json("GET", "/wham/usage/daily-workspace-user-token-usage-breakdown")

    def get_rate_limit_reset_credits(self) -> dict[str, Any]:
        return self.request_json("GET", "/wham/rate-limit-reset-credits")

    def query_thread_usage(self, thread_ids: list[str]) -> dict[str, Any]:
        clean = [tid.strip() for tid in thread_ids if isinstance(tid, str) and tid.strip()]
        if not clean:
            raise ValidationError("thread_ids must contain at least one thread_id.")
        return self.request_json(
            "POST",
            "/wham/usage/thread_usage/query_v2",
            json_body={"threads": [{"thread_id": tid} for tid in clean]},
        )

    def get_account_plan_flags(self) -> dict[str, Any]:
        """Fetch /accounts/check/v5 and return ONLY non-PII plan and feature-flag metadata."""
        raw = self.request_json("GET", "/accounts/check/v5")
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
        data = self.request_json("GET", "/celsius/ws/user")
        ws_url = data.get("websocket_url")
        if not isinstance(ws_url, str) or not ws_url.strip():
            raise BackendError("GET /celsius/ws/user did not return websocket_url.")
        return ws_url.strip()

    def iter_room_live_sse(self, room_id: str, *, timeout: float = 60.0) -> Iterator[dict[str, Any]]:
        """Open POST /messaging/rooms/{room}/live SSE stream and yield parsed JSON events."""
        import json

        url = f"{self.base_url}/messaging/rooms/{urllib.parse.quote(room_id, safe='')}/live"
        headers, _ = self._headers(content_type="application/json", extra={"Accept": "text/event-stream"})
        with self._client.stream("POST", url, json={}, headers=headers, timeout=timeout) as resp:
            self._capture_codex_headers(resp.headers)
            if resp.status_code >= 400:
                snippet = redact_text(resp.read().decode("utf-8", errors="replace")[:200])
                raise BackendError(
                    f"POST /messaging/rooms/{room_id}/live returned HTTP {resp.status_code}: {snippet}",
                    status_code=resp.status_code,
                )
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            # Accept missing/empty Content-Type (chatgpt.com SSE may omit it), reject explicit non-SSE types.
            if ctype and ctype not in ("text/event-stream", "application/octet-stream"):
                raise BackendError(
                    f"POST /messaging/rooms/{room_id}/live returned unexpected Content-Type: {ctype!r}",
                    status_code=resp.status_code,
                )
            event_name: str | None = None
            data_lines: list[str] = []
            for line in resp.iter_lines():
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
