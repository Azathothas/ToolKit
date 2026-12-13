# SPDX-License-Identifier: 0BSD
"""Opt-in local/tunnel HTTP gateway (`dot_bridge serve`).

Defaults strictly to 127.0.0.1:18426. Enforces:
- Bearer-token authentication with SHA-256 hashed tokens at rest & constant-time scan
- Strict per-token -> per-profile pinning (cannot be bypassed by --allow-cross-profile)
- DNS-rebinding Host allowlist + browser Origin rejection
- Transfer-Encoding rejection (prevents CL.TE smuggling) + 1 MiB request body cap
- Socket timeouts + bounded concurrency semaphore (prevents Slowloris/thread exhaustion)
- Pre-auth IP rate limiting + per-principal sliding-window rate limiting

Routes:
- GET  /healthz
- POST /mcp                  (Streamable-HTTP MCP via shared McpDispatcher)
- GET  /v1/models
- GET  /v1/analytics         (Zero-PII local analytics rollup + optional server history)
- GET  /v1/quota             (Unified Plane 2 + Plane 1 quota snapshot)
- GET  /v1/projects          (List isolated project sessions for this profile)
- POST /v1/projects/fanout   (Parallel isolated multi-project fanout)
- POST /v1/projects/{id}/turns (Run one persistent isolated project turn)
- POST /v1/chat/completions  (JSON + SSE streaming, Plane 2 aeon_child or Plane 1 dot:<name>)
- POST /v1/responses         (JSON + Responses API SSE event sequence)

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .analytics import discover_unified_models
from .backend import dot_display_label
from .errors import (
    AuthError,
    BridgeError,
    ProfileIsolationError,
    ThreadNotFoundError,
    UsageLimitExceededError,
    ValidationError,
    redact_text,
)
from .mcp_stdio import McpDispatcher
from .profiles import ProfileContext
from .sessions import clamp_timeout, parse_context_window_arg, parse_optional_int, validate_project_id

DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_BIND_PORT = 18426
MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_RATE_LIMIT_PER_MIN = 120
DEFAULT_MAX_CONCURRENT = 32
DEFAULT_SOCKET_TIMEOUT = 15.0
SSE_SOCKET_TIMEOUT = 300.0
DEFAULT_SSE_KEEPALIVE_SECONDS = 10.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_TERMINAL_HTTP_STATUSES = frozenset({400, 401, 403, 404, 405, 411, 413, 422})


class _GenerationCancelled(BridgeError):
    code = "cancelled"


class _GenerationTimeout(BridgeError):
    code = "timeout_error"


def _require_completed(status: Any, error: Any = None) -> None:
    if status == "completed":
        return
    if status == "timeout":
        raise _GenerationTimeout("Generation timed out")
    if status == "cancelled":
        raise _GenerationCancelled("Generation cancelled")
    raise BridgeError(str(error or f"Generation failed with status {status!r}"))


def hash_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a bearer token for safe at-rest storage & comparison."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenPrincipal:
    principal_id: str
    token_sha256: str
    profile: str | None = None


@dataclass
class HttpGatewayConfig:
    host: str = DEFAULT_BIND_HOST
    port: int = DEFAULT_BIND_PORT
    principals: tuple[TokenPrincipal, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    max_body_bytes: int = MAX_BODY_BYTES
    rate_limit_per_min: int = DEFAULT_RATE_LIMIT_PER_MIN
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    socket_timeout: float = DEFAULT_SOCKET_TIMEOUT
    sse_keepalive_seconds: float = DEFAULT_SSE_KEEPALIVE_SECONDS
    default_plane: str = "subagent"  # subagent | room
    default_dot: str | None = None
    allow_unauthenticated_loopback: bool = False


class SlidingWindowLimiter:
    """Thread-safe per-key sliding-window rate limiter."""

    def __init__(self, limit: int = DEFAULT_RATE_LIMIT_PER_MIN, window_seconds: float = 60.0) -> None:
        self.limit = max(1, limit)
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, collections.deque[float]] = {}

    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self.window_seconds
        with self._lock:
            bucket = self._hits.setdefault(key, collections.deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = max(1, int(self.window_seconds - (ts - bucket[0])) + 1)
                return False, retry_after
            bucket.append(ts)
            return True, 0


def parse_token_specs(specs: list[str], *, already_hashed: bool = False) -> tuple[TokenPrincipal, ...]:
    """Parse `TOKEN`, `PROFILE=TOKEN`, or `sha256:HASH` entries into SHA-256 TokenPrincipals."""
    out: list[TokenPrincipal] = []
    for raw in specs:
        entry = raw.strip()
        if not entry or entry.startswith("#"):
            continue
        profile: str | None = None
        token_val = entry
        is_hashed = already_hashed

        if "=" in entry:
            left, right = entry.split("=", 1)
            # Only treat `left=right` as `PROFILE=TOKEN` when left is a valid profile name and right is non-empty.
            if _PROFILE_NAME_RE.match(left.strip()) and right.strip():
                profile = left.strip()
                token_val = right.strip()

        if token_val.lower().startswith("sha256:"):
            token_val = token_val[7:].strip()
            is_hashed = True

        if is_hashed:
            if not _SHA256_HEX_RE.match(token_val):
                raise ValidationError("Invalid SHA-256 token digest (expected 64 hex characters).")
            digest = token_val.lower()
        else:
            digest = hash_token(token_val)

        out.append(
            TokenPrincipal(
                principal_id=f"tok:{digest[:12]}:{profile or 'default'}",
                token_sha256=digest,
                profile=profile,
            )
        )
    return tuple(out)


def load_token_file(path: str | Path) -> tuple[TokenPrincipal, ...]:
    """Read newline-delimited token specs (raw, PROFILE=TOKEN, or sha256:HEX) from a file."""
    file_path = Path(path).expanduser().resolve()
    if not file_path.is_file():
        raise ValidationError(f"Token file not found: {file_path}")
    lines = file_path.read_text(encoding="utf-8-sig").splitlines()
    return parse_token_specs(lines, already_hashed=False)


def _strip_host_port(host_header: str) -> str:
    h = host_header.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[: end + 1] if end != -1 else h
    if ":" in h:
        return h.split(":", 1)[0]
    return h


def _extract_prompt_from_messages(messages: Any) -> str:
    if isinstance(messages, str):
        return messages.strip()
    if not isinstance(messages, list):
        return ""
    lines: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
            text = "\n".join(parts)
        if text.strip():
            lines.append(f"{role}: {text.strip()}" if len(messages) > 1 else text.strip())
    return "\n\n".join(lines)


def _extract_prompt_from_responses_input(input_val: Any) -> str:
    if isinstance(input_val, str):
        return input_val.strip()
    if isinstance(input_val, list):
        parts: list[str] = []
        for item in input_val:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"].strip())
                elif "content" in item:
                    extracted = _extract_prompt_from_messages([item])
                    if extracted:
                        parts.append(extracted)
        return "\n\n".join(parts)
    return ""


@dataclass
class _ServerState:
    dispatcher: McpDispatcher
    config: HttpGatewayConfig
    limiter: SlidingWindowLimiter
    preauth_limiter: SlidingWindowLimiter
    concurrency_sem: threading.BoundedSemaphore
    allowed_host_set: frozenset[str] = field(default_factory=frozenset)


def create_http_server(
    dispatcher: McpDispatcher,
    config: HttpGatewayConfig,
) -> ThreadingHTTPServer:
    """Create a hardened ThreadingHTTPServer without starting its serve_forever loop."""
    if not config.principals and not config.allow_unauthenticated_loopback:
        raise ValidationError(
            "Refusing to start HTTP gateway without bearer tokens. "
            "Pass --token-file, --token-sha256, --token, or DOT_BRIDGE_HTTP_TOKEN."
        )
    if config.allow_unauthenticated_loopback and config.host not in LOOPBACK_HOSTS:
        raise ValidationError("Unauthenticated mode is strictly restricted to loopback hosts.")

    allowed_hosts = set(LOOPBACK_HOSTS)
    for host in config.allowed_hosts:
        clean = _strip_host_port(host)
        if clean:
            allowed_hosts.add(clean)
    if config.host and config.host not in ("0.0.0.0", "::"):
        allowed_hosts.add(_strip_host_port(config.host))

    state = _ServerState(
        dispatcher=dispatcher,
        config=config,
        limiter=SlidingWindowLimiter(limit=config.rate_limit_per_min),
        preauth_limiter=SlidingWindowLimiter(limit=max(config.rate_limit_per_min * 2, 60)),
        concurrency_sem=threading.BoundedSemaphore(max(1, config.max_concurrent)),
        allowed_host_set=frozenset(allowed_hosts),
    )

    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            self.request.settimeout(state.config.socket_timeout)
            self._sse_write_lock = threading.Lock()
            self._req_id_cached: str | None = None
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _request_id(self) -> str:
            if self._req_id_cached is not None:
                return self._req_id_cached
            inbound = (self.headers.get("X-Request-Id") or "").strip() if getattr(self, "headers", None) else ""
            if inbound and _REQUEST_ID_RE.match(inbound):
                self._req_id_cached = inbound
            else:
                self._req_id_cached = f"req_{secrets.token_hex(12)}"
            return self._req_id_cached

        def _send_json(
            self,
            status: int,
            payload: Any,
            extra_headers: dict[str, str] | None = None,
            *,
            close: bool = False,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Request-Id", self._request_id())
            if close or status >= 400:
                self.close_connection = True
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_error(
            self,
            status: int,
            message: str,
            *,
            err_type: str = "invalid_request_error",
            err_code: str | None = None,
            extra_headers: dict[str, str] | None = None,
            retryable: bool | None = None,
        ) -> None:
            hdrs = dict(extra_headers or {})
            is_terminal = (not retryable) if retryable is not None else (status in _TERMINAL_HTTP_STATUSES)
            if is_terminal and "X-Should-Retry" not in hdrs and "x-should-retry" not in hdrs:
                hdrs["X-Should-Retry"] = "false"
            err_obj: dict[str, Any] = {
                "message": redact_text(message),
                "type": err_type,
                "code": err_code or err_type,
            }
            self._send_json(status, {"error": err_obj}, hdrs or None)

        def _send_bridge_error(self, exc: BridgeError) -> None:
            extra: dict[str, str] = {}
            retry_after = getattr(exc, "retry_after", None)
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                extra["Retry-After"] = str(max(1, int(retry_after)))

            if isinstance(exc, _GenerationCancelled):
                self._send_error(499, str(exc), err_type="cancelled", err_code=exc.code, retryable=False)
                return
            if isinstance(exc, ValidationError):
                status = 404 if "Unknown project_id" in str(exc) else 400
                self._send_error(
                    status,
                    str(exc),
                    err_type="not_found_error" if status == 404 else "invalid_request_error",
                    err_code=exc.code,
                    retryable=False,
                )
                return
            if isinstance(exc, AuthError):
                self._send_error(
                    401,
                    str(exc),
                    err_type="authentication_error",
                    err_code=exc.code,
                    extra_headers={"WWW-Authenticate": "Bearer"},
                    retryable=False,
                )
                return
            if isinstance(exc, ProfileIsolationError):
                self._send_error(
                    403,
                    str(exc),
                    err_type="permission_error",
                    err_code=exc.code,
                    retryable=False,
                )
                return
            if isinstance(exc, ThreadNotFoundError):
                self._send_error(
                    404,
                    str(exc),
                    err_type="not_found_error",
                    err_code=exc.code,
                    retryable=False,
                )
                return
            if isinstance(exc, UsageLimitExceededError):
                self._send_error(
                    429,
                    str(exc),
                    err_type="rate_limit_error",
                    err_code=exc.code,
                    extra_headers=extra or None,
                    retryable=False,
                )
                return
            exc_status = getattr(exc, "status_code", None)
            if exc_status == 504 or "timed out" in str(exc).lower():
                self._send_error(
                    504,
                    str(exc),
                    err_type="timeout_error",
                    err_code=exc.code,
                    extra_headers=extra or None,
                    retryable=True,
                )
                return
            self._send_error(
                502,
                str(exc),
                err_type="api_error",
                err_code=exc.code,
                extra_headers=extra or None,
                retryable=True,
            )

        def _send_empty(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Request-Id", self._request_id())
            self.end_headers()

        def _start_sse(self) -> None:
            self.request.settimeout(SSE_SOCKET_TIMEOUT)
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Request-Id", self._request_id())
            self.end_headers()

        def _write_sse(self, data: str, *, event: str | None = None) -> None:
            chunks = []
            if event:
                chunks.append(f"event: {event}\n")
            for line in data.splitlines() or [""]:
                chunks.append(f"data: {line}\n")
            chunks.append("\n")
            raw = "".join(chunks).encode("utf-8")
            with self._sse_write_lock:
                self.wfile.write(raw)
                self.wfile.flush()

        def _write_sse_comment(self, comment: str = "keep-alive") -> None:
            raw = f": {comment}\n\n".encode()
            with self._sse_write_lock:
                self.wfile.write(raw)
                self.wfile.flush()

        def _start_sse_keepalive(
            self,
            *,
            first_delta_ev: threading.Event,
            done_ev: threading.Event,
            cancel_ev: threading.Event,
        ) -> threading.Thread | None:
            interval = float(state.config.sse_keepalive_seconds)
            if interval <= 0:
                return None

            def _ka_loop() -> None:
                while not done_ev.is_set() and not first_delta_ev.is_set() and not cancel_ev.is_set():
                    if done_ev.wait(timeout=interval):
                        return
                    if first_delta_ev.is_set() or cancel_ev.is_set():
                        return
                    try:
                        self._write_sse_comment("keep-alive")
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        cancel_ev.set()
                        return

            t = threading.Thread(target=_ka_loop, name="dot-bridge-sse-ka", daemon=True)
            t.start()
            return t

        def _check_security_headers(self) -> bool:
            self._req_id_cached = None  # Fresh request id for each request on keep-alive connections.
            client_ip = str(self.client_address[0]) if self.client_address else "unknown"
            ip_ok, ip_retry = state.preauth_limiter.allow(f"ip:{client_ip}")
            if not ip_ok:
                self._send_error(
                    429,
                    "Rate limit exceeded",
                    err_type="rate_limit_error",
                    err_code="rate_limit_exceeded",
                    extra_headers={"Retry-After": str(ip_retry)},
                    retryable=True,
                )
                return False

            host_hdr = self.headers.get("Host")
            if not host_hdr:
                self._send_error(400, "Missing Host header", err_code="missing_host")
                return False
            hostname = _strip_host_port(host_hdr)
            if hostname not in state.allowed_host_set:
                self._send_error(403, "Forbidden Host header", err_type="permission_error", err_code="forbidden_host")
                return False
            if self.headers.get("Origin"):
                self._send_error(
                    403,
                    "Browser Origin requests are rejected",
                    err_type="permission_error",
                    err_code="forbidden_origin",
                )
                return False
            return True

        def _authenticate(self) -> TokenPrincipal | None:
            if not state.config.principals and state.config.allow_unauthenticated_loopback:
                principal = TokenPrincipal(principal_id="loopback-anon", token_sha256="", profile=None)
                allowed, retry_after = state.limiter.allow(principal.principal_id)
                if not allowed:
                    self._send_error(
                        429,
                        "Rate limit exceeded",
                        err_type="rate_limit_error",
                        err_code="rate_limit_exceeded",
                        extra_headers={"Retry-After": str(retry_after)},
                        retryable=True,
                    )
                    return None
                return principal

            auth_hdr = self.headers.get("Authorization") or ""
            if not auth_hdr.startswith("Bearer "):
                self._send_error(
                    401,
                    "Missing or invalid Bearer token",
                    err_type="authentication_error",
                    err_code="missing_bearer_token",
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return None
            raw_token = auth_hdr[7:].strip()
            if not raw_token:
                self._send_error(
                    401,
                    "Empty Bearer token",
                    err_type="authentication_error",
                    err_code="empty_bearer_token",
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return None
            candidate_digest = hash_token(raw_token)
            # Constant-time scan over every configured principal (no early break).
            matched: TokenPrincipal | None = None
            for principal in state.config.principals:
                if hmac.compare_digest(candidate_digest, principal.token_sha256):
                    matched = principal
            if matched is None:
                self._send_error(
                    401,
                    "Unauthorized",
                    err_type="authentication_error",
                    err_code="invalid_bearer_token",
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return None
            allowed, retry_after = state.limiter.allow(matched.principal_id)
            if not allowed:
                self._send_error(
                    429,
                    "Rate limit exceeded",
                    err_type="rate_limit_error",
                    err_code="rate_limit_exceeded",
                    extra_headers={"Retry-After": str(retry_after)},
                    retryable=True,
                )
                return None
            return matched

        def _resolve_principal_profile(self, principal: TokenPrincipal) -> ProfileContext:
            base_ctx = state.dispatcher.profile_ctx
            if not principal.profile:
                return base_ctx
            # Per-token profile binding strictly pins this principal to its mapped profile,
            # forcing allow_cross_profile=False even if the server was started with --allow-cross-profile.
            enabling_ctx = ProfileContext(
                name=base_ctx.name,
                codex_home=base_ctx.codex_home,
                source=base_ctx.source,
                email=base_ctx.email,
                locked_codex_home=base_ctx.locked_codex_home,
                allow_cross_profile=True,
                config_path=base_ctx.config_path,
                discovered=base_ctx.discovered,
            )
            bound = enabling_ctx.resolve_target(principal.profile)
            return ProfileContext(
                name=bound.name,
                codex_home=bound.codex_home,
                source=f"token:{principal.principal_id}",
                email=bound.email,
                locked_codex_home=bound.codex_home,
                allow_cross_profile=False,
                config_path=bound.config_path,
                discovered=bound.discovered,
            )

        def _read_json_body(self) -> tuple[bool, Any]:
            if self.headers.get("Transfer-Encoding") is not None:
                self._send_error(
                    400,
                    "Transfer-Encoding is not supported; send Content-Length",
                    err_code="unsupported_transfer_encoding",
                )
                return False, None
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or not raw_len.strip().isdigit():
                self._send_error(411, "Valid Content-Length header is required", err_code="length_required")
                return False, None
            length = int(raw_len.strip())
            if length > state.config.max_body_bytes:
                self._send_error(
                    413,
                    f"Request body exceeds {state.config.max_body_bytes} bytes",
                    err_code="payload_too_large",
                )
                return False, None
            try:
                raw = self.rfile.read(length) if length > 0 else b""
            except TimeoutError:
                self._send_error(
                    408,
                    "Timed out reading request body",
                    err_type="timeout_error",
                    err_code="request_timeout",
                    retryable=True,
                )
                return False, None
            if len(raw) > state.config.max_body_bytes:
                self._send_error(
                    413,
                    f"Request body exceeds {state.config.max_body_bytes} bytes",
                    err_code="payload_too_large",
                )
                return False, None
            try:
                return True, json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_error(400, f"Invalid JSON body: {exc}", err_code="invalid_json")
                return False, None

        def _with_concurrency_guard(self, fn: Any) -> None:
            if not state.concurrency_sem.acquire(blocking=False):
                self._send_error(
                    503,
                    "Server busy: too many concurrent requests",
                    err_type="server_overloaded",
                    err_code="server_busy",
                    extra_headers={"Retry-After": "1"},
                    retryable=True,
                )
                return
            try:
                fn()
            finally:
                state.concurrency_sem.release()

        def do_GET(self) -> None:
            self._with_concurrency_guard(self._do_get_inner)

        def _parse_query(self) -> dict[str, str]:
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            return {k: v[-1] for k, v in qs.items() if v}

        @staticmethod
        def _query_bool(query: dict[str, str], key: str) -> bool:
            return query.get(key, "").strip().lower() in ("1", "true", "yes", "on")

        def _do_get_inner(self) -> None:
            if not self._check_security_headers():
                return
            path = urllib.parse.urlsplit(self.path).path
            if path == "/healthz":
                self._send_json(200, {"status": "ok"})
                return
            principal = self._authenticate()
            if principal is None:
                return
            query = self._parse_query()
            if path == "/v1/models":
                self._handle_v1_models(principal, query)
                return
            if path == "/v1/analytics":
                self._handle_v1_analytics(principal, query)
                return
            if path == "/v1/quota":
                self._handle_v1_quota(principal, query)
                return
            if path == "/v1/projects":
                self._handle_v1_projects_list(principal)
                return
            if path.startswith("/v1/projects/"):
                pid = urllib.parse.unquote(path[len("/v1/projects/") :]).strip("/")
                if pid and "/" not in pid:
                    self._handle_v1_project_status(principal, pid)
                    return
            self._send_error(404, f"Unknown route: {path}", err_type="not_found_error", err_code="route_not_found")

        def do_POST(self) -> None:
            self._with_concurrency_guard(self._do_post_inner)

        def _do_post_inner(self) -> None:
            if not self._check_security_headers():
                return
            principal = self._authenticate()
            if principal is None:
                return
            path = urllib.parse.urlsplit(self.path).path
            if path == "/mcp":
                self._handle_mcp(principal)
                return
            if path == "/v1/chat/completions":
                self._handle_chat_completions(principal)
                return
            if path == "/v1/responses":
                self._handle_responses(principal)
                return
            if path == "/v1/projects/fanout":
                self._handle_v1_projects_fanout(principal)
                return
            if path.startswith("/v1/projects/") and path.endswith("/turns"):
                inner = path[len("/v1/projects/") : -len("/turns")].strip("/")
                pid = urllib.parse.unquote(inner)
                if pid and "/" not in pid:
                    self._handle_v1_project_turn(principal, pid)
                    return
            self._send_error(404, f"Unknown route: {path}", err_type="not_found_error", err_code="route_not_found")

        def _handle_mcp(self, principal: TokenPrincipal) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            try:
                pctx = self._resolve_principal_profile(principal)
            except BridgeError as exc:
                self._send_json(
                    403,
                    {
                        "jsonrpc": "2.0",
                        "id": body.get("id") if isinstance(body, dict) else None,
                        "error": {"code": -32000, "message": str(exc)},
                    },
                )
                return
            reply = state.dispatcher.handle_message(body, profile_override=pctx)
            if reply is None:
                self._send_empty(202)
                return
            self._send_json(200, reply)

        def _handle_v1_models(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                now_ts = int(time.time())
                include_hidden = self._query_bool(query, "include_hidden")
                models_out: list[dict[str, Any]] = []
                unified = discover_unified_models(bundle.backend, bundle.asb, include_hidden=include_hidden)
                for item in unified.get("models") or []:
                    mid = item.get("id")
                    if mid:
                        entry: dict[str, Any] = {
                            "id": str(mid),
                            "object": "model",
                            "created": now_ts,
                            "owned_by": "codex-cloud",
                        }
                        for key in (
                            "display_name",
                            "visibility",
                            "context_window",
                            "effective_context_window",
                            "max_context_window",
                            "default_effort",
                            "supported_efforts",
                            "service_tiers",
                            "input_modalities",
                        ):
                            if item.get(key) is not None:
                                entry[key] = item[key]
                        models_out.append(entry)
                try:
                    for dot in bundle.backend.list_dots():
                        dname = dot_display_label(dot)
                        if dname:
                            models_out.append(
                                {"id": f"dot:{dname}", "object": "model", "created": now_ts, "owned_by": "chatgpt-dots"}
                            )
                except BridgeError:
                    pass
                self._send_json(200, {"object": "list", "data": models_out})
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_analytics(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                res = bundle.ledger.summarize(
                    since=query.get("since"),
                    project=query.get("project"),
                    group_by=query.get("group_by"),
                )
                # Strip local server filesystem path from remote HTTP responses.
                res.pop("ledger_path", None)
                if self._query_bool(query, "include_history"):
                    try:
                        res["server_plan_limit_history"] = bundle.backend.get_plan_limit_history()
                    except BridgeError as exc:
                        res["server_plan_limit_history_error"] = str(exc)
                if self._query_bool(query, "include_breakdown"):
                    try:
                        res["server_daily_token_breakdown"] = (
                            bundle.backend.get_daily_workspace_user_token_usage_breakdown()
                        )
                    except BridgeError as exc:
                        res["server_daily_token_breakdown_error"] = str(exc)
                self._send_json(200, res)
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_quota(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                snap = bundle.quota.snapshot(
                    include_history=self._query_bool(query, "include_history"),
                    include_breakdown=self._query_bool(query, "include_breakdown"),
                    include_flags=self._query_bool(query, "include_flags"),
                )
                self._send_json(200, snap)
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_projects_list(self, principal: TokenPrincipal) -> None:
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                projects = bundle.sessions.list_projects()
                self._send_json(200, {"projects": projects, "count": len(projects)})
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_project_status(self, principal: TokenPrincipal, project_id: str) -> None:
            try:
                pid = validate_project_id(project_id)
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                self._send_json(200, bundle.sessions.status(pid))
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_project_turn(self, principal: TokenPrincipal, project_id: str) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            if not isinstance(body, dict) or not str(body.get("prompt") or "").strip():
                self._send_error(400, "prompt is required", err_code="invalid_request_error")
                return
            try:
                pid = validate_project_id(project_id)
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                cw_raw = body.get("context_window") if "context_window" in body else body.get("model_context_window")
                cw_val = parse_context_window_arg(cw_raw, field_name="context_window")
                timeout_val = clamp_timeout(body.get("timeout"))
                res = bundle.sessions.run(
                    pid,
                    str(body["prompt"]),
                    plane=str(body.get("plane") or "subagent"),
                    dot=body.get("dot"),
                    model=body.get("model"),
                    effort=body.get("effort"),
                    service_tier=body.get("service_tier"),
                    context_window=cw_val,
                    ephemeral=bool(body.get("ephemeral", False)),
                    fallback_plane=str(body.get("fallback_plane") or "none"),
                    allow_cross_profile=bool(body.get("allow_cross_profile", False)) and pctx.allow_cross_profile,
                    timeout=timeout_val,
                    allow_danger_sandbox=state.dispatcher.allow_danger_sandbox,
                )
                self._send_json(200, res)
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_projects_fanout(self, principal: TokenPrincipal) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            if not isinstance(body, dict) or not isinstance(body.get("tasks"), list):
                self._send_error(400, "tasks list is required", err_code="invalid_request_error")
                return
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                mw_raw = body.get("max_workers")
                mw_val = parse_optional_int(mw_raw, field_name="max_workers") if mw_raw is not None else 6
                if mw_val is None or mw_val < 1:
                    raise ValidationError("max_workers must be a positive integer.")
                timeout_val = clamp_timeout(body.get("timeout"))
                res = bundle.sessions.fanout(
                    body["tasks"],
                    max_workers=mw_val,
                    default_plane=str(body.get("default_plane") or "subagent"),
                    default_model=body.get("default_model"),
                    default_effort=body.get("default_effort"),
                    default_fallback_plane=str(body.get("default_fallback_plane") or "none"),
                    allow_cross_profile=bool(body.get("allow_cross_profile", False)) and pctx.allow_cross_profile,
                    timeout=timeout_val,
                    allow_danger_sandbox=state.dispatcher.allow_danger_sandbox,
                )
                self._send_json(200, res)
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _execute_generation(
            self,
            principal: TokenPrincipal,
            prompt: str,
            model: str | None,
            *,
            effort: str | None = None,
            context_window: int | str | None = None,
            service_tier: str | None = None,
            project_id: str | None = None,
            on_delta: Any = None,
            cancel_event: threading.Event | None = None,
        ) -> tuple[str, str, dict[str, Any]]:
            pctx = self._resolve_principal_profile(principal)
            bundle = state.dispatcher._get_clients(pctx)
            use_room = False
            dot_target = state.config.default_dot
            effective_model = model

            if model and model.startswith("dot:"):
                use_room = True
                dot_target = model[4:].strip() or dot_target
                effective_model = None
            elif state.config.default_plane == "room" and not model:
                use_room = True

            if project_id:
                res = bundle.sessions.run(
                    project_id,
                    prompt,
                    plane="room" if use_room else "subagent",
                    dot=dot_target,
                    model=effective_model,
                    effort=effort,
                    service_tier=service_tier,
                    context_window=context_window,
                    cancel_event=cancel_event,
                    on_delta=on_delta,
                    allow_danger_sandbox=state.dispatcher.allow_danger_sandbox,
                )
                _require_completed(res.get("status"), res.get("error"))
                text = str(res.get("text") or "")
                used = str(res.get("model") or model or ("dot:primary" if use_room else "aeon-child"))
                return text, used, dict(res.get("usage") or {})

            if use_room:
                res = bundle.delegates.delegate(
                    prompt,
                    dot=dot_target,
                    mode="room",
                    wait=True,
                    cancel_event=cancel_event,
                )
                _require_completed(res.get("status"), res.get("error"))
                text = str(res.get("text") or "")
                if on_delta and text:
                    on_delta(text)
                return text, model or f"dot:{res.get('dot') or 'primary'}", dict(res.get("usage") or {})

            started = time.monotonic()
            try:
                turn = bundle.asb.run_turn(
                    prompt,
                    model=effective_model,
                    effort=effort,
                    model_context_window=context_window,
                    service_tier=service_tier,
                    ephemeral=True,
                    archive_after=True,
                    on_delta=on_delta,
                    cancel_event=cancel_event,
                )
            except BridgeError as exc:
                bundle.ledger.record_turn(
                    profile=pctx.name,
                    plane="subagent",
                    model=effective_model,
                    effort=effort,
                    service_tier=service_tier,
                    status="failed",
                    error_code=exc.code,
                    wall_ms=int((time.monotonic() - started) * 1000),
                )
                raise
            bundle.ledger.record_turn(
                profile=pctx.name,
                plane="subagent",
                thread_id=turn.thread_id,
                turn_id=turn.turn_id,
                model=turn.model,
                effort=turn.effort,
                service_tier=turn.service_tier,
                status=turn.status,
                wall_ms=turn.wall_ms,
                server_duration_ms=turn.server_duration_ms,
                usage=turn.usage,
                estimated_tokens=False,
            )
            _require_completed(turn.status, getattr(turn, "error", None))
            return turn.text, effective_model or turn.model or "aeon-child", turn.usage

        def _handle_chat_completions(self, principal: TokenPrincipal) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            if not isinstance(body, dict):
                self._send_json(
                    400, {"error": {"message": "Request body must be a JSON object", "type": "invalid_request_error"}}
                )
                return
            prompt = _extract_prompt_from_messages(body.get("messages"))
            if not prompt:
                self._send_json(
                    400,
                    {
                        "error": {
                            "message": "messages must contain at least one text message",
                            "type": "invalid_request_error",
                        }
                    },
                )
                return
            model = str(body.get("model") or "") or None
            effort = (
                str(body.get("reasoning_effort") or body.get("effort") or "")
                or (str(body["reasoning"].get("effort") or "") if isinstance(body.get("reasoning"), dict) else "")
                or None
            )
            cw_raw = body.get("model_context_window") if "model_context_window" in body else body.get("context_window")
            try:
                context_window = parse_context_window_arg(cw_raw, field_name="context_window")
            except ValidationError as exc:
                self._send_bridge_error(exc)
                return
            service_tier = str(body.get("service_tier") or "") or None
            project_id = str(body.get("project_id") or "") or None
            stream = bool(body.get("stream", False))
            comp_id = f"chatcmpl-{secrets.token_hex(12)}"
            created = int(time.time())

            if not stream:
                try:
                    text, used_model, usage = self._execute_generation(
                        principal,
                        prompt,
                        model,
                        effort=effort,
                        context_window=context_window,
                        service_tier=service_tier,
                        project_id=project_id,
                    )
                except BridgeError as exc:
                    self._send_bridge_error(exc)
                    return
                prompt_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                comp_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
                self._send_json(
                    200,
                    {
                        "id": comp_id,
                        "object": "chat.completion",
                        "created": created,
                        "model": used_model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": prompt_tok,
                            "completion_tokens": comp_tok,
                            "total_tokens": total_tok,
                        },
                    },
                )
                return

            self._start_sse()
            used_model_box = [model or "aeon-child"]
            cancel_ev = threading.Event()
            first_delta_ev = threading.Event()
            done_ev = threading.Event()
            ka_thread = self._start_sse_keepalive(
                first_delta_ev=first_delta_ev,
                done_ev=done_ev,
                cancel_ev=cancel_ev,
            )

            def _emit_delta(delta: str) -> None:
                if cancel_ev.is_set():
                    return
                first_delta_ev.set()
                chunk = {
                    "id": comp_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": used_model_box[0],
                    "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}],
                }
                try:
                    self._write_sse(json.dumps(chunk, ensure_ascii=False))
                except (BrokenPipeError, ConnectionResetError, OSError):
                    cancel_ev.set()

            try:
                _text, used_model, _usage = self._execute_generation(
                    principal,
                    prompt,
                    model,
                    effort=effort,
                    context_window=context_window,
                    service_tier=service_tier,
                    project_id=project_id,
                    on_delta=_emit_delta,
                    cancel_event=cancel_ev,
                )
                if cancel_ev.is_set():
                    return
                used_model_box[0] = used_model
                done_chunk = {
                    "id": comp_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": used_model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                self._write_sse(json.dumps(done_chunk, ensure_ascii=False))
                self._write_sse("[DONE]")
            except (BrokenPipeError, ConnectionResetError, OSError):
                cancel_ev.set()
            except BridgeError as exc:
                try:
                    self._write_sse(
                        json.dumps({"error": {"message": redact_text(str(exc)), "type": exc.code, "code": exc.code}})
                    )
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            finally:
                done_ev.set()
                if ka_thread is not None:
                    ka_thread.join(timeout=1.0)

        def _handle_responses(self, principal: TokenPrincipal) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            if not isinstance(body, dict):
                self._send_json(
                    400, {"error": {"message": "Request body must be a JSON object", "type": "invalid_request_error"}}
                )
                return
            prompt = _extract_prompt_from_responses_input(body.get("input"))
            if not prompt:
                self._send_json(
                    400,
                    {"error": {"message": "input must contain text", "type": "invalid_request_error"}},
                )
                return
            model = str(body.get("model") or "") or None
            effort = (
                str(body.get("effort") or body.get("reasoning_effort") or "")
                or (str(body["reasoning"].get("effort") or "") if isinstance(body.get("reasoning"), dict) else "")
                or None
            )
            cw_raw = body.get("model_context_window") if "model_context_window" in body else body.get("context_window")
            try:
                context_window = parse_context_window_arg(cw_raw, field_name="context_window")
            except ValidationError as exc:
                self._send_bridge_error(exc)
                return
            service_tier = str(body.get("service_tier") or "") or None
            project_id = str(body.get("project_id") or "") or None
            stream = bool(body.get("stream", False))
            resp_id = f"resp_{secrets.token_hex(12)}"
            item_id = f"msg_{secrets.token_hex(10)}"
            created = int(time.time())

            if not stream:
                try:
                    text, used_model, usage = self._execute_generation(
                        principal,
                        prompt,
                        model,
                        effort=effort,
                        context_window=context_window,
                        service_tier=service_tier,
                        project_id=project_id,
                    )
                except BridgeError as exc:
                    self._send_bridge_error(exc)
                    return
                self._send_json(
                    200,
                    {
                        "id": resp_id,
                        "object": "response",
                        "created_at": created,
                        "status": "completed",
                        "model": used_model,
                        "output": [
                            {
                                "id": item_id,
                                "type": "message",
                                "role": "assistant",
                                "status": "completed",
                                "content": [{"type": "output_text", "text": text, "annotations": []}],
                            }
                        ],
                        "output_text": text,
                        "usage": usage,
                    },
                )
                return

            self._start_sse()
            cancel_ev = threading.Event()
            base_resp = {
                "id": resp_id,
                "object": "response",
                "created_at": created,
                "model": model or "aeon-child",
                "status": "in_progress",
                "output": [],
            }
            try:
                self._write_sse(
                    json.dumps({"type": "response.created", "response": base_resp}), event="response.created"
                )
                self._write_sse(
                    json.dumps({"type": "response.in_progress", "response": base_resp}),
                    event="response.in_progress",
                )
                item_stub = {
                    "id": item_id,
                    "type": "message",
                    "role": "assistant",
                    "status": "in_progress",
                    "content": [],
                }
                self._write_sse(
                    json.dumps({"type": "response.output_item.added", "output_index": 0, "item": item_stub}),
                    event="response.output_item.added",
                )
                self._write_sse(
                    json.dumps(
                        {
                            "type": "response.content_part.added",
                            "item_id": item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": "", "annotations": []},
                        }
                    ),
                    event="response.content_part.added",
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

            accumulated: list[str] = []
            first_delta_ev = threading.Event()
            done_ev = threading.Event()
            ka_thread = self._start_sse_keepalive(
                first_delta_ev=first_delta_ev,
                done_ev=done_ev,
                cancel_ev=cancel_ev,
            )

            def _emit_delta(delta: str) -> None:
                if cancel_ev.is_set():
                    return
                first_delta_ev.set()
                accumulated.append(delta)
                try:
                    self._write_sse(
                        json.dumps(
                            {
                                "type": "response.output_text.delta",
                                "item_id": item_id,
                                "output_index": 0,
                                "content_index": 0,
                                "delta": delta,
                            },
                            ensure_ascii=False,
                        ),
                        event="response.output_text.delta",
                    )
                except (BrokenPipeError, ConnectionResetError, OSError):
                    cancel_ev.set()

            try:
                text, used_model, usage = self._execute_generation(
                    principal,
                    prompt,
                    model,
                    effort=effort,
                    context_window=context_window,
                    service_tier=service_tier,
                    project_id=project_id,
                    on_delta=_emit_delta,
                    cancel_event=cancel_ev,
                )
                if cancel_ev.is_set():
                    return
                final_text = "".join(accumulated) or text
                self._write_sse(
                    json.dumps(
                        {
                            "type": "response.output_text.done",
                            "item_id": item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "text": final_text,
                        },
                        ensure_ascii=False,
                    ),
                    event="response.output_text.done",
                )
                done_part = {"type": "output_text", "text": final_text, "annotations": []}
                self._write_sse(
                    json.dumps(
                        {
                            "type": "response.content_part.done",
                            "item_id": item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "part": done_part,
                        },
                        ensure_ascii=False,
                    ),
                    event="response.content_part.done",
                )
                done_item = {
                    "id": item_id,
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [done_part],
                }
                self._write_sse(
                    json.dumps(
                        {"type": "response.output_item.done", "output_index": 0, "item": done_item},
                        ensure_ascii=False,
                    ),
                    event="response.output_item.done",
                )
                final_resp = {
                    "id": resp_id,
                    "object": "response",
                    "created_at": created,
                    "model": used_model,
                    "status": "completed",
                    "output": [done_item],
                    "output_text": final_text,
                    "usage": usage,
                }
                self._write_sse(
                    json.dumps({"type": "response.completed", "response": final_resp}, ensure_ascii=False),
                    event="response.completed",
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                cancel_ev.set()
            except BridgeError as exc:
                try:
                    self._write_sse(
                        json.dumps(
                            {"type": "response.failed", "error": {"message": redact_text(str(exc)), "code": exc.code}}
                        ),
                        event="response.failed",
                    )
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            finally:
                done_ev.set()
                if ka_thread is not None:
                    ka_thread.join(timeout=1.0)

    server = ThreadingHTTPServer((config.host, config.port), GatewayHandler)
    server.daemon_threads = True
    return server
