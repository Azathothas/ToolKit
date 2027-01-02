# SPDX-License-Identifier: 0BSD
"""Opt-in local/tunnel HTTP gateway (`dot_bridge serve`).

Defaults strictly to 127.0.0.1:18426. Enforces:
- Bearer-token authentication with SHA-256 hashed tokens at rest & constant-time scan
- Strict per-token -> per-profile pinning (cannot be bypassed by --allow-cross-profile)
- DNS-rebinding Host allowlist + browser Origin rejection
- Transfer-Encoding rejection for regular JSON requests + a request body cap (serve: --max-body-mib)
- Socket timeouts + bounded concurrency semaphore (prevents Slowloris/thread exhaustion)
- Pre-auth IP rate limiting + per-principal sliding-window rate limiting

See routes.ROUTES for the dispatch table. Unsupported responses subpaths return 404.
Project turns share the selected room by default. Only a persistent subagent can reuse its own thread.

Planes: `worker` (forked Dot worker, Dot credits; the default), `room` (Dot room text protocol, Dot
credits) and `subagent` (Prewarm thread, Codex credits; only with --allow-codex-credits,
including explicit credit orders, see credits.py). Every generation reports its route and `billing: dot|codex`. See
provider_bridge for binding, delta and the tool loop.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import collections
import datetime as dt
import gzip
import hashlib
import hmac
import itertools
import json
from itertools import chain
import logging
import math
import re
import secrets
import select
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import zlib
from collections.abc import Callable
from contextlib import ExitStack, nullcontext, suppress
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .cache import remember
from .profile_paths import make_directory
from . import gateway_share
from .affinity import PENDING_TTL_S
from . import (
    __version__,
    analytics,
    anthropic,
    artifacts,
    codex_limits,
    desktop_proxy,
    dot_limits,
    hedge,
    limit_wait,
    pool,
    pool_credits,
    quota_cache,
    machine_rules,
    replay,
    room_protocol,
    wire,
)
from .agents import wait_delivery
from .analytics import discover_unified_models, estimate_tokens
from .arguments import TASK, check, check_dot_tier
from .asb import DEFAULT_TURN_TIMEOUT_S
from .backend import dot_display_label
from .catalog import (
    CLOUD_SUFFIX,
    MAX_SUFFIX,
    ModelCatalog,
    base_rows,
    cached_models,
    catalog_url_exposes_hidden,
    filter_dot_tiers,
    is_managed_catalog,
    local_catalog_path,
    merged_rows,
    read_home_config,
    read_local_catalog,
    resolve_alias,
    worker_window,
    write_local_catalog,
)
from .cloud_env import WORKER_ENVIRONMENT_MODES
from . import credit_order
from .credits import billing_of, refuse_codex_fallback, require_codex_credits
from .dot_limits import snapshot as dot_snapshot
from .stream_log import StreamLog, attempt_id
from .fileio import append_access
from .errors import (
    GATEWAY_SIGN_IN,
    GATEWAY_SIGN_IN_FAILED,
    GATEWAY_SIGN_IN_TEXT,
    GRPC_NAMES,
    AsbRpcError,
    PolicyRefusal,
    AuthError,
    BackendError,
    BridgeError,
    CodexCreditsDisabledError,
    ProfileIsolationError,
    ThreadNotFoundError,
    UpstreamClientError,
    UsageLimitExceededError,
    ValidationError,
    WorkspaceOfflineError,
    classify_upstream,
    permanent_client_status,
    redact_text,
    refusal_reason,
    upstream_status,
)
from .gateway import DEFAULT_CONFIRM_WAIT, DEFAULT_LIMIT_WAIT, WORKER_TIMEOUT_LIMITS_S, confirm_wait, limit_wait_seconds
from .listener import checked_bind
from .mcp_message import refusal
from .mcp_stdio import McpDispatcher, _rpc_error, client_identity, delivers
from .media import DEFAULT_HISTORY_BYTES, MediaError
from .model_aliases import (
    alias_eligible,
    choices,
    builtin_families,
    is_builtin_family,
    family_aliases,
    managed_families,
    profile_alias_config,
    profile_aliases,
    project_aliases,
    recommended_aliases,
    resolve_model,
)
from .model_health import refused_last
from .profiles import ProfileContext, load_dot_pool
from .provider_bridge import (
    DEFAULT_TRANSCRIPT_WINDOW_SHARE,
    FALLBACK_PLANES,
    PLANES,
    ROUTE_ROOM,
    Exchange,
    Out,
    ProviderRequest,
    RequestDefaults,
    WorkerBridge,
    _whole_history,
    chat_to_responses,
    parse_request,
    parse_turn_metadata,
    room_idempotency_key,
    worker_timeout_message,
)
from .provider_bridge import responses_usage as provider_usage
from .registry import process as bridge_env
from .responses import ChatEncoder, ResponseHistory, ResponsesEncoder, Turn, output_events, title_shortcut
from .routes import DISPATCH, TEMPLATES
from .runtime_env import detect_codex_cli_version
from .sessions import clamp_timeout, parse_context_window_arg, parse_optional_int, validate_project_id
from .slot_holders import scoped_quota
from .upstream import ask_once, circuits, current_deadline, request_deadline
from .usage_sources import DOT_LEDGER_PLANES as DOT_LEDGER_PLANES
from .usage_sources import gateway_token_counts, month_bounds
from .worker_plane import WorkerUnavailable, record_queue_wait, short_hash, worker_timings

log = logging.getLogger(__name__)

_LOG_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")

DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_BIND_PORT = 18426
MIB = 1024 * 1024
MAX_BODY_BYTES = DEFAULT_HISTORY_BYTES  # serve --max-body-mib default; ChatGPT Desktop replays whole histories
MAX_CONFIGURABLE_BODY_BYTES = 256 * MIB
DEFAULT_RATE_LIMIT_PER_MIN = 600
# Worker turns running on the server per profile. Spares and turns paused on client tools are not
# counted; live threads stay under twice this (worker_plane.HARD_CAP_FACTOR).
DEFAULT_WORKER_MAX = 16
# A paused worker turn waits this long for one client tool result (builds, test suites and sub-agent
# waits can be long). serve --tool-deadline.
WORKER_TOOL_DEADLINE_S = 7200.0
# Server-busy seconds per worker turn; time waiting on client tools is not counted.
# serve --worker-turn-timeout.
WORKER_TURN_TIMEOUT_S = DEFAULT_TURN_TIMEOUT_S
# Bounds for both operator settings: a minute to a week.
DEFAULT_MAX_CONCURRENT = 32
# Our own number, the service names none. One account answered eight Codex turns at once in a live trial on 2 January
# 2027, and more was not tried. So it holds nobody who names a higher number of places.
DEFAULT_POOL_SLOTS = 8
HEALTH_SLOT_WAIT_S = 0.25
CANCEL_SLOT_WAIT_S = 5
SHARE_WAIT_S = 10
# A place that opens at another gateway of this home. One that opens here wakes the first request at once.
PLACE_LOOK_S = 2.0
# A held request says in the access log why it waits: at the start, at a new reason, and again after this time.
WAIT_NOTE_S = 600
DEFAULT_SOCKET_TIMEOUT = 15.0
SSE_SOCKET_TIMEOUT = 300.0
# A server that stops waits this long for the last events of its open answers. They look every replay.POLL_S.
ANSWER_END_S = 2.0
DEFAULT_SSE_KEEPALIVE_SECONDS = 10.0
# A recent capacity refusal puts new worker starts through the FIFO. It never disables Send.
DOT_LIMIT_HOLD_S = 2.0
SPEND_CACHE_S = 60.0
# A refused client waits this long at most for the usage windows.
CODEX_WINDOWS_S = 5.0

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_CLIENT_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")
# Codex user agents carry the client core version: "codex_exec/0.177.4 (...)", "codex_cli_rs/0.177.4".
_UA_CLIENT_VERSION_RE = re.compile(r"\bcodex[\w-]*/(\d+\.\d+\.\d+)\b", re.IGNORECASE)


# Extra response header values can carry server-controlled strings (a confirmed effort, a billing
# basis). http.server does not reject CR/LF, so anything outside this set is replaced.
_MCP_SESSION_LIMIT = 1024
_MCP_SESSION_IDLE_S = 3600.0
_HEADER_VALUE_RE = re.compile(r"^[A-Za-z0-9._:@/+=-]{1,128}$")


def safe_header_value(value: Any, *, name: str = "") -> str:
    text = str(value)
    if name in ("x-dot-bridge-limit", "x-codex-promo-message") and re.fullmatch(
        r"[A-Za-z0-9._:+ ()',;%-]{1,512}", text
    ):
        return text
    return text if _HEADER_VALUE_RE.fullmatch(text) else "invalid"


def _client_version_from_user_agent(user_agent: str | None) -> str | None:
    m = _UA_CLIENT_VERSION_RE.search(user_agent or "")
    return m.group(1) if m else None


def _accepts_sse(headers: Any) -> bool:
    for header in headers.get_all("Accept", []):
        for item in header.split(","):
            media, *params = item.lower().split(";")
            if media.strip() != "text/event-stream":
                continue
            quality = next((p.partition("=")[2] for p in params if p.partition("=")[0].strip() == "q"), "1")
            try:
                if 0 < float(quality) <= 1:
                    return True
            except ValueError:
                continue
    return False


class _PartialQuota(Exception):
    """The client received output before the worker exhausted its quota."""


def _turn_proof(req):
    """What a receipt says of this turn, for a request that has none."""
    return SimpleNamespace(data=req.turn_proof, events=()) if req.turn_proof else None


class _NextCredit(limit_wait.Held):
    """Unwind the previous attempt and its receipt before changing payer."""


class _RetryPoolMember(Exception):
    """A portable request ended at quota before delivery."""


class _GenerationFailed(BridgeError):
    """The project accepted the turn and returned a terminal failure."""


class _PendingReceipt(BridgeError):
    """A duplicate reached a live writer before publication. All wires share its retry deadline."""


class _OwnerReplayed(Exception):
    pass


class _GenerationCancelled(_GenerationFailed):
    code = "cancelled"


def _gateway_stops():
    error = BridgeError(
        "The gateway stops. Send the same request again when it is back: it then reads the same turn.",
        code="stream_lost",
    )
    error.reason = "gateway_closing"
    return error


class _GenerationTimeout(_GenerationFailed):
    code = "timeout_error"


def _check_room_policy(res):
    if res.get("error_code") == PolicyRefusal.code:
        reason = redact_text(str(res.get("error") or ""))
        raise PolicyRefusal(reason.removeprefix(PolicyRefusal.message).removeprefix(" Service reason: "))


def _room_text_or_raise(res: dict[str, Any]) -> str:
    """A room result's text, or the typed failure. `complete: false` is a failure, never an answer."""
    _check_room_policy(res)
    if dot_limits.DAILY in (res.get("server_notice"), res.get("error_code")):
        raise BridgeError(dot_limits.DAILY_MESSAGE, code=dot_limits.DAILY)
    status = res.get("status")
    if status == "completed" and res.get("complete") is not False:
        return str(res.get("text") or "")
    code = str(res.get("error_code") or ("incomplete" if status == "completed" else status or "room_failed"))
    if status == "cancelled":
        raise _GenerationCancelled("Generation cancelled")
    if status == "timeout" or code == "timeout":
        raise _GenerationTimeout("Generation timed out")
    exc = BridgeError(str(res.get("error") or "The Dot turn did not complete."), code=code)
    if isinstance(res.get("retry_after"), (int, float)):
        exc.retry_after = float(res["retry_after"])  # type: ignore[attr-defined]
    raise exc


# One public code for a Dot worker limit. Coding clients show the text of its HTTP 400 and stop.
_WORKER_QUOTA_CODES = {dot_limits.WORKER, "pool_limited"}
# A Codex limit keeps HTTP 429 and its own code.
_CODEX_QUOTA_CODES = {"usage_limit_exceeded", "insufficient_quota", "out_of_workspace_credits"}
# These limits end the coding client at once, with the text. A Dot worker limit may repeat: a pool can have a free account.
_SHOWN_LIMITS = {*_CODEX_QUOTA_CODES, dot_limits.DAILY}
# The notice of the service has no typed reset, and its words are private.
DAILY_TEXT = (
    "Dot reached its daily limit. The service gave no reset time. Ask the gateway operator about account availability."
)


def _quota_message(fields):
    times = machine_rules.limit_times(fields, dot_limits.time.time())
    if reset := times.get("reset_at"):
        when = dt.datetime.fromisoformat(reset)
        remaining = machine_rules.duration(times["reset_in_s"])
        clock = f"Service reset at {when:%Y-%m-%d %H:%M} UTC ({remaining} remaining)."
        if (retry := times.get("retry_at")) and dt.datetime.fromisoformat(retry) > when:
            clock += f" That is now. Retry after {retry}."
    else:
        clock = "The service gave no reset time."
        if retry := times.get("retry_at"):
            remaining = machine_rules.duration(times["retry_in_s"])
            clock += f" Bridge recheck at {retry} ({remaining} remaining)."
    return (
        f"Worker quota exhausted. {clock} "
        "For a Dot worker, force one try with x-dot-bridge-force: 1 or ask the gateway operator about pooling."
    )


# Turn failures of a worker's environment, by HTTP status (non-streaming responses).
_ENVIRONMENT_FAILURE_STATUS = {
    PolicyRefusal.code: 400,
    dot_limits.DAILY: 429,
    "dot_worker_limit": 400,
    "model_unavailable": 400,
    "rate_limit_exceeded": 503,
    "upstream_unavailable": 503,
    "cloud_env_busy": 429,
    "cloud_env_expired": 410,
    "cloud_env_offline": 503,
    "edge_blocked": 503,
    # A lost turn stays lost. A repeat of the same request cannot bring it back.
    "thread_not_found": 404,
    "turn_finished": 409,
    "reader_timeout": 410,
    "conversation_conflict": 409,
    "reauth_required": 401,
    "forbidden": 403,
    "account_restricted": 403,
    "room_forbidden": 403,
    "room_delivery_rejected": 403,
}


def _unknown_model(model, slugs, aliases, home):
    return ValidationError(
        f"Unknown model {model!r}. {choices(slugs, aliases, home)} Check /v1/models for available targets.",
        code="model_not_found",
    )


def _client_error_code(code: str | None) -> str:
    return dot_limits.WORKER if code in _WORKER_QUOTA_CODES else code or "worker_failed"


def _room_limit(exc, plane):
    """Dot credits pay for the room, so its limit is a Dot limit under any code of the service."""
    if plane != "room" or exc.code not in _CODEX_QUOTA_CODES:
        return exc
    shown = BridgeError(str(exc), code=dot_limits.WORKER)
    shown.__cause__ = exc
    shown.retry_after = getattr(exc, "retry_after", None)
    return shown


def _limit_fields(cause, headers):
    fields = dot_limits.retry_fields(cause)
    if fields.get("retry_after"):
        dot_limits.refresh_age(fields)
        if (delay := fields.pop("retry_after_ms", None)) is not None:
            headers["Retry-After"] = str(max(1, math.ceil(delay / 1000)))
        elif fields.get("retry_in_s") is not None:
            headers["Retry-After"] = str(max(1, fields["retry_in_s"]))
    return fields | _rpc_fields(cause)


def _rpc_fields(error):
    """Only enum values and known method names may cross the upstream boundary."""
    import httpx

    from .asb import RPC_METHODS

    for _ in range(8):
        if not isinstance(error, BaseException):
            break
        if isinstance(error, AsbRpcError):
            method = str(error.method).rsplit("/", 1)[-1]
            if method not in {name.rsplit("/", 1)[-1] for name in RPC_METHODS.values()}:
                method = "unknown"
            status = str(error.rpc_code).upper()
            if status.isascii() and status.isdigit() and len(status) <= 2 and int(status) < len(GRPC_NAMES):
                status = GRPC_NAMES[int(status)]
            if status not in GRPC_NAMES:
                status = "UNKNOWN"
            cause = error.__cause__
            kind = (
                "timeout"
                if isinstance(cause, httpx.TimeoutException) or error.status_code == 504
                else (
                    "transport"
                    if isinstance(cause, (OSError, httpx.HTTPError))
                    else "protocol"
                    if isinstance(cause, ValueError)
                    else "rpc"
                )
            )
            fields = {"rpc_method": method, "grpc_status": status, "cause_class": kind}
            if error.codex_error_info in (dot_limits.SERVICE_CODE, "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"):
                fields["service_code"] = dot_limits.SERVICE_CODE
            if method == "unknown" and isinstance(cause, AsbRpcError):
                error = cause
                continue
            return fields
        error = error.__cause__ or error.__context__
    return {}


def _rpc_summary(fields):
    reason = fields.get("service_code") or fields["grpc_status"]
    return f"Upstream {fields['rpc_method']} failed ({reason}, {fields['cause_class']})."


def _rpc_message(fields):
    return _rpc_summary(fields) + " Check the original result before retrying."


def _worker_failure(ex, code, message, headers, *, pooled=False):
    if code == PolicyRefusal.code:
        cause = getattr(ex, "refusal", None) or getattr(ex.handle, "upstream_error", None)
        return str(cause if isinstance(cause, PolicyRefusal) else message or PolicyRefusal()), {
            "retryable": False,
            "reason": code,
        }
    if code == "turn_timeout":
        return message, {}
    if code == "model_unavailable":
        return message, {"retryable": False}
    if code in GATEWAY_SIGN_IN_TEXT:
        return GATEWAY_SIGN_IN_TEXT[code], {"retryable": False}
    cause = getattr(getattr(ex, "handle", None), "upstream_error", None)
    rpc = _rpc_fields(cause)
    suffix = " " + _rpc_summary(rpc) if rpc else ""
    if code == dot_limits.DAILY:
        return DAILY_TEXT + suffix, {"source": "server_notice"}
    if code == dot_limits.WORKER:
        fields = _limit_fields(cause, headers)
        return _quota_message(fields), fields
    if rpc:
        return _rpc_message(rpc), {}
    return redact_text(message or "The worker turn failed."), {}


def _for_client(exc: BridgeError) -> BridgeError:
    """The classified error, in words for a client that is perhaps not the person who runs this gateway."""
    exc = classify_upstream(exc)
    if not isinstance(exc, AuthError) or exc.code in ("refresh_busy", "refresh_timeout"):
        return exc
    shown = AuthError(GATEWAY_SIGN_IN if exc.code == "reauth_required" else GATEWAY_SIGN_IN_FAILED, code=exc.code)
    shown.reason = exc.reason
    return shown


def _failure_status(code: str) -> int:
    """HTTP status for a worker turn that failed after admission (non-streaming responses only)."""
    if code.endswith("_timeout") or code == "turn_stalled":
        return 504
    if code in ("cancelled", "interrupted", "client_disconnected"):
        return 499
    if code in _WORKER_QUOTA_CODES:
        return 400
    if code in _CODEX_QUOTA_CODES:
        return 429
    return _ENVIRONMENT_FAILURE_STATUS.get(code, 502)


def _seconds_until(stamp: str) -> float:
    return max(0.0, dt.datetime.fromisoformat(stamp).timestamp() - time.time())


def _status_for(exc: BaseException) -> int:
    """One HTTP status per typed error; `_send_bridge_error` and the access log both read it."""
    if getattr(exc, "code", None) in _WORKER_QUOTA_CODES:
        return 400
    if isinstance(exc, gateway_share.ShareLimit):
        return 429
    if isinstance(exc, (MediaError, pool.PoolError)):
        return exc.status_code
    if isinstance(exc, _GenerationCancelled):
        return 499
    if isinstance(exc, CodexCreditsDisabledError):
        return 403
    if isinstance(exc, ValidationError):
        return 404 if exc.code == "unknown_id" else 400
    if isinstance(exc, UpstreamClientError):
        # errors.classify_upstream: the backend's own client status (a local unknown Dot reads as 404).
        return exc.status_code or 404
    if isinstance(exc, WorkspaceOfflineError):
        return 409
    if isinstance(exc, AuthError):
        return 401
    if isinstance(exc, ProfileIsolationError):
        return 403
    if isinstance(exc, ThreadNotFoundError):
        return 404
    if getattr(exc, "code", None) == "rate_limit_exceeded":
        return 503
    code = getattr(exc, "code", "")
    if isinstance(exc, UsageLimitExceededError) or code in _CODEX_QUOTA_CODES:
        return 429
    if code in ("interrupted", "cancelled", "turn_stalled", "turn_timeout", "request_timeout"):
        return _failure_status(code)
    if code in ("busy", "room_busy"):
        return 429
    if code in ("catalog_busy", "server_busy") or code.startswith("admission_"):
        return 503
    if code in _ENVIRONMENT_FAILURE_STATUS:
        return _ENVIRONMENT_FAILURE_STATUS[code]
    if isinstance(exc, WorkerUnavailable):
        return 503
    exc_status = upstream_status(exc)
    if isinstance(exc, (BackendError, AsbRpcError)) and exc_status is not None and 400 <= exc_status < 500:
        return exc_status
    if exc_status == 504 or "timed out" in str(exc).lower():
        return 504
    return 502


def _require_completed(status: Any, error: Any = None) -> None:
    if status == "completed":
        return
    if status == "timeout":
        raise _GenerationTimeout("Generation timed out")
    if status == "cancelled":
        raise _GenerationCancelled("Generation cancelled")
    raise _GenerationFailed(str(error or f"Generation failed with status {status!r}"))


def messages_auth_headers(headers, *, messages: bool):
    """Claude Code sends the same apiKeyHelper result in both headers."""
    auth = headers.get_all("Authorization", [])
    keys = headers.get_all("x-api-key", [])
    if (
        messages
        and len(auth) == len(keys) == 1
        and hmac.compare_digest(auth[0].encode(), b"Bearer " + keys[0].encode())
    ):
        return auth, []
    return auth, keys


def hash_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a bearer token for safe at-rest storage & comparison."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenPrincipal:
    principal_id: str
    token_sha256: str
    profile: str | None = None
    client_name: str | None = field(default=None, compare=False)


@dataclass
class HttpGatewayConfig:
    host: str = DEFAULT_BIND_HOST
    port: int = DEFAULT_BIND_PORT
    principals: tuple[TokenPrincipal, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    max_body_bytes: int = MAX_BODY_BYTES
    rate_limit_per_min: int = DEFAULT_RATE_LIMIT_PER_MIN
    # None: enough for every slot of a pool, at least DEFAULT_MAX_CONCURRENT.
    max_concurrent: int | None = None
    socket_timeout: float = DEFAULT_SOCKET_TIMEOUT
    sse_keepalive_seconds: float = DEFAULT_SSE_KEEPALIVE_SECONDS
    default_plane: str = "worker"  # worker | room | subagent (subagent needs allow_codex_credits)
    force_plane: str | None = None  # None | worker | room | subagent (subagent needs allow_codex_credits)
    fallback_plane: str = "none"  # none | room (a fallback never spends Codex credits)
    # Operator opt-in for the subagent plane (Codex credits): default/force plane, header and /mcp tools.
    allow_codex_credits: bool = False
    codex_cap: str | None = None
    credits: str | None = None
    credits_for: tuple[str, ...] = ()
    dot_pool: str | None = None
    pool_slots: int | None = None  # None: the places that the user opened, else DEFAULT_POOL_SLOTS.
    dot_model_members: tuple[str, ...] = ()
    pool_profiles: tuple[str, ...] = ()
    codex_fallback_model: str | None = None
    codex_daily_limit: int | None = None
    codex_accounts: tuple[str, ...] | None = None  # None: every member, also a later one.
    codex_models: tuple[str, ...] = ()  # In a pool: these spend Codex credits, up to `gateway share --codex`.
    hedge_first_output: float = 0
    # Seconds that a streaming request waits here for the end of a Dot usage limit. 0 answers at once.
    limit_wait_seconds: float = DEFAULT_LIMIT_WAIT
    default_dot: str | None = None
    expose_hidden_models: bool = False
    # Keep each model's standard catalog window instead of advertising the max one.
    standard_context_window: bool = False
    default_model: str | None = None
    default_effort: str | None = None
    # Applied when a request names no window; also the advertised window when set.
    default_context_window: int | str | None = None
    worker_strategies: tuple[str, ...] = ()
    worker_max: int | None = None  # None: DEFAULT_WORKER_MAX, and more for more places on Codex credits.
    # Default environment of worker turns (none | managed | pc_readonly).
    worker_environment: str = "none"
    # pc_readonly only: the one folder a remote worker may read (validated; never home or a drive root).
    worker_pc_root: str | None = None
    # Honour x-dot-bridge-environment: managed per request. `none` needs no permission.
    allow_environment_header: bool = False
    # Managed containers: per-turn workspace-write and network access, both off unless set.
    environment_allow_writes: bool = False
    environment_network: bool = False
    # Advertise `<slug>-cloud` entries (managed container) in /v1/codex/models.
    expose_cloud_models: bool = False
    claude_aliases: str | None = None
    log_model_names: tuple[str, ...] = ()
    expose_max_models: bool = True
    usage_passthrough: bool = False
    desktop_upstream: str = "https://chatgpt.com/backend-api"
    reasoning_summaries: bool = True
    # Seconds the response headers wait for the server to confirm effort/window before streaming.
    confirm_wait_seconds: float = DEFAULT_CONFIRM_WAIT
    # One client tool call may take this long; the turn's server time is capped separately.
    worker_tool_deadline_s: float = WORKER_TOOL_DEADLINE_S
    worker_turn_timeout_s: float = WORKER_TURN_TIMEOUT_S
    # Share of the worker's token window a rebuilt (bootstrap) transcript may use.
    transcript_window_share: float = DEFAULT_TRANSCRIPT_WINDOW_SHARE
    # Tests inject a pool; production builds one WorkerPool per profile home on first use.
    worker_pool_factory: Callable[[Any, Any], Any] | None = None
    instance: str | None = None
    log_requests: bool = False
    log_file: Path | None = None
    allow_unauthenticated_loopback: bool = False

    @property
    def slots(self):
        """How many requests of one credit type an account of the pool serves at once."""
        return DEFAULT_POOL_SLOTS if self.pool_slots is None else self.pool_slots

    def slots_for(self, places):
        """The same with a number of places that the user opened. Only a number that they set is a limit.

        A message takes a slot before it asks for a place. So a number of slots of our own beside the places would refuse
        messages that have to stand in the queue of the home. The place is the only limit then."""
        if self.pool_slots is not None:
            return self.pool_slots
        return math.inf if places else DEFAULT_POOL_SLOTS

    def places(self, members=0):
        """How many requests run at once, for every server that takes this configuration."""
        if self.max_concurrent is not None:
            return max(1, self.max_concurrent)
        return max(DEFAULT_MAX_CONCURRENT, self.slots * members)


def drain_rejected_post(handler: BaseHTTPRequestHandler, length: int | None) -> None:
    """Deliver the error before closing. Unread upload bytes can reset TCP on Windows."""
    # The connection is already marked close. Never parse or decompress a rejected body,
    # and bound both time and bytes even with missing, ambiguous or excessive framing.
    deadline = time.monotonic() + 0.5
    # Drain beyond the admission limit too: a 413 with even one unread packet can
    # reset the socket. The fixed-size buffer and deadline bound discard work.
    remaining = MAX_CONFIGURABLE_BODY_BYTES
    if length is not None:
        remaining = min(remaining, length)
    try:
        handler.wfile.flush()
        handler.request.shutdown(socket.SHUT_WR)
        while remaining > 0:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                break
            handler.request.settimeout(timeout)
            chunk = handler.rfile.read1(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
    except OSError:
        pass  # Timed out or the peer has already disconnected.


class SlidingWindowLimiter:
    """Thread-safe per-key sliding-window rate limiter."""

    def __init__(self, limit: int = DEFAULT_RATE_LIMIT_PER_MIN, window_seconds: float = 60.0) -> None:
        self.limit = max(1, limit)
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: collections.OrderedDict[str, collections.deque[float]] = collections.OrderedDict()

    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        with self._lock:
            ts = time.monotonic() if now is None else now
            cutoff = ts - self.window_seconds
            # Keys are ordered by their last accepted hit. Expired clients need never return.
            while self._hits and next(iter(self._hits.values()))[-1] <= cutoff:
                self._hits.popitem(last=False)
            bucket = self._hits.setdefault(key, collections.deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = max(1, math.ceil(self.window_seconds - (ts - bucket[0])))
                return False, retry_after
            bucket.append(ts)
            self._hits.move_to_end(key)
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
    if file_path.is_dir():
        raise ValidationError(f"The token file is a folder: {file_path}. Name the file with the token in it.")
    if not file_path.is_file():
        raise ValidationError(f"Token file not found: {file_path}. See 'Your first gateway' in the README.")
    lines = file_path.read_text(encoding="utf-8-sig").splitlines()
    principals = parse_token_specs(lines, already_hashed=False)
    if len(principals) == 1 and gateway_share.valid_name(Path(path).stem):
        return (replace(principals[0], client_name=Path(path).stem),)
    return principals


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


_parse_codex_turn_metadata = parse_turn_metadata
_normalize_responses_usage = provider_usage


def _decompress_body_bounded(raw: bytes, encoding: str, max_bytes: int) -> bytes:
    enc = encoding.strip().lower()
    if not enc or enc == "identity":
        return raw
    if enc == "gzip":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif enc == "deflate":
        decompressor = zlib.decompressobj()
    else:
        raise ValidationError(f"Unsupported Content-Encoding: {encoding!r}")
    out = decompressor.decompress(raw, max_bytes + 1)
    if len(out) > max_bytes or decompressor.unconsumed_tail:
        raise ValidationError(f"Decompressed request body exceeds {max_bytes} bytes")
    if not decompressor.eof or decompressor.unused_data:
        raise zlib.error("Expected one complete compressed stream")
    tail = decompressor.flush(max_bytes + 1 - len(out))
    out += tail
    if len(out) > max_bytes:
        raise ValidationError(f"Decompressed request body exceeds {max_bytes} bytes")
    return out


@dataclass
class _ServerState:
    dispatcher: McpDispatcher
    config: HttpGatewayConfig
    limiter: SlidingWindowLimiter
    preauth_limiter: SlidingWindowLimiter
    health_slot: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(1), init=False)
    cancel_slot: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(1), init=False)
    concurrency_sem: threading.BoundedSemaphore
    reader_profiles: dict = field(default_factory=dict)
    # Workers of an account beyond the default, for the places that the user opened.
    more_workers: Callable[[str], int] = field(default_factory=lambda: lambda name: 0, init=False)
    allowed_host_set: frozenset[str] = field(default_factory=frozenset)
    log_lock: threading.Lock = field(default_factory=threading.Lock)
    # Client labels are advisory only. Scope by bearer principal as well as MCP session.
    mcp_clients: collections.OrderedDict[str, tuple[str, str]] = field(default_factory=collections.OrderedDict)
    mcp_lock: threading.Lock = field(default_factory=threading.Lock)
    mcp_inflight: collections.Counter[str] = field(default_factory=collections.Counter)
    mcp_idle: dict[str, float] = field(default_factory=dict)
    mcp_ending: set[str] = field(default_factory=set)
    cancel_limiter: SlidingWindowLimiter = field(default_factory=lambda: SlidingWindowLimiter(60))

    files: artifacts.ArtifactStore = field(default_factory=artifacts.ArtifactStore)
    dot_pool: pool.DotPool | None = None
    credit_pools: dict[str, pool.DotPool] = field(default_factory=dict)
    codex_pool: pool.DotPool | None = None
    worker_queues: dict = field(default_factory=dict)
    limit_waits: limit_wait.LimitWaits | None = None
    unsaved_hedge_refusals: dict[Path, float] = field(default_factory=dict)
    history: ResponseHistory = field(default_factory=ResponseHistory)
    bridge: WorkerBridge | None = None
    catalog: ModelCatalog = field(default_factory=ModelCatalog)
    # Last client_version each principal sent on a catalog request; the client decides which
    # models /wham/models offers, not the gateway's own CLI version.
    seen_client_versions: dict[str, str] = field(default_factory=dict)
    bound_port: int | None = None
    limited_homes: set[Path] = field(default_factory=set)
    # Monotonic time of the last Dot quota refusal not yet followed by a served Dot turn.
    dot_limit_at: dict[Path, float] = field(default_factory=dict)
    usage_lock: threading.Lock = field(default_factory=threading.Lock)
    # home -> (monotonic time, month start, USD) of the last Dot spend estimate.
    spend_cache: dict[str, tuple[float, int, dict]] = field(default_factory=dict)
    catalog_write_lock: threading.Lock = field(default_factory=threading.Lock)

    def _detach_idle_team(self, scope: str, *, ending: bool = False) -> list[Any] | None:
        """Caller holds mcp_lock. Capacity eviction preserves unexpired owners."""
        if self.mcp_inflight[scope]:
            return None
        dispatcher = self.dispatcher
        if not isinstance(dispatcher, McpDispatcher):
            return []
        with dispatcher._team_lock:
            teams = {k: t for k, t in dispatcher._http_teams.items() if k[2] == scope}
            for team in teams.values():
                if team.lease.is_locked:
                    try:
                        with team.lock.acquire(timeout=0):
                            if ending:
                                team.stop_queued()
                            if team.jobs or team.pending or team._persisting or team._retirements:
                                return None
                            if not ending and any(row["owner"] == team.session for row in team._rows()):
                                return None
                    except (TimeoutError, OSError):
                        return None
            extra = dispatcher.detach_environments(scope, ending=ending)
            if extra is None:
                return None
            for key in teams:
                del dispatcher._http_teams[key]
            return list(teams.values()) + extra

    def _forget_session(self, scope: str) -> None:
        self.mcp_clients.pop(scope, None)
        self.mcp_idle.pop(scope, None)
        self.mcp_ending.discard(scope)

    def _expired(self, scope: str) -> bool:
        since = self.mcp_idle.get(scope)
        return scope in self.mcp_ending or (since is not None and time.monotonic() - since >= _MCP_SESSION_IDLE_S)

    def end_session(self, scope: str) -> bool:
        with self.mcp_lock:
            if scope not in self.mcp_clients or self._expired(scope):
                return False
            self.mcp_ending.add(scope)
        return True

    def expire_readers(self):
        for home, (ctx, member) in self.reader_profiles.items():

            def connect(account):
                bundle = self.dispatcher._get_clients(ctx)
                if account and replay._digest(_account_id(bundle, member)) != account:
                    raise ProfileIsolationError("Account changed before reader cleanup.")
                return self.bridge.state(ctx, bundle).pool.asb

            replay.expire_readers(home, connect)

    def expire_sessions(self) -> None:
        self.expire_readers()
        with self.mcp_lock:
            cutoff = time.monotonic() - _MCP_SESSION_IDLE_S
            self.mcp_ending.update(scope for scope, since in self.mcp_idle.items() if since <= cutoff)
            ending = list(self.mcp_ending)
        for scope in ending:
            with self.mcp_lock:
                if scope not in self.mcp_ending:
                    continue
                teams = self._detach_idle_team(scope, ending=True)
                if teams is None:
                    continue
                self._forget_session(scope)
            for team in teams:
                team.close()

    def reserve_session(self, scope: str, identity: tuple[str, str] | None, headerless: bool) -> tuple[str, str] | None:
        dispose = []
        with self.mcp_lock:
            if self._expired(scope):
                return None
            if identity is not None:
                if len(self.mcp_clients) >= _MCP_SESSION_LIMIT:
                    for old in self.mcp_clients:
                        dispose = self._detach_idle_team(old, ending=self._expired(old))
                        if dispose is not None:
                            self._forget_session(old)
                            break
                    else:
                        return None
                self.mcp_clients[scope] = identity
            elif scope in self.mcp_clients:
                self.mcp_clients.move_to_end(scope)
            elif not headerless:
                return None
            self.mcp_inflight[scope] += 1
            self.mcp_idle.pop(scope, None)
            client = self.mcp_clients.get(scope, ("unknown", ""))
        for team in dispose:
            team.close()
        return client

    def release_session(self, scope: str) -> None:
        with self.mcp_lock:
            self.mcp_inflight[scope] -= 1
            if not self.mcp_inflight[scope]:
                del self.mcp_inflight[scope]
                self.mcp_idle[scope] = time.monotonic()

    def advertise(
        self, rows: list[dict[str, Any]], *, expose_hidden: bool, home: Path | None = None, alias_patterns=None
    ) -> list[dict[str, Any]]:
        """The catalog route's rows; the managed catalog file holds exactly these."""
        return ModelCatalog.advertise(
            rows,
            plane=self.config.force_plane or self.config.default_plane,
            expose_hidden=expose_hidden or self.config.expose_hidden_models,
            standard_window=self.config.standard_context_window,
            default_context_window=self.config.default_context_window,
            cloud_aliases=self.config.expose_cloud_models,
            max_aliases=self.config.expose_max_models,
            home=home,
            alias_patterns=alias_patterns,
        )

    def sync_local_catalog(self, home: Path) -> bool:
        """Rewrite the managed catalog file from every live catalog cached for this home.

        Only while config.toml points `model_catalog_json` at the managed file: a user-owned file, or
        none, is never touched. The client's catalog path decides hidden rows (`/codex/models/all`).
        """
        config = read_home_config(home)
        if not is_managed_catalog(home, config.get("model_catalog_json")):
            return False
        providers = config.get("model_providers") if isinstance(config.get("model_providers"), dict) else {}
        provider = providers.get(config.get("model_provider") or "")
        rows = merged_rows(self.catalog.live_rows(home))
        if not rows:
            return False
        models = self.advertise(rows, expose_hidden=catalog_url_exposes_hidden(provider), home=home)
        with self.catalog_write_lock:
            return write_local_catalog(home, models)

    def note_generation(self, entry: dict[str, Any], *, home: Path | None = None) -> None:
        """Short admission cooldown, independent of the persisted Dot evidence."""
        code = entry.get("error_code")
        if code != "dot_worker_limit" and entry.get("plane") != "worker":
            return
        key = (home or self.dispatcher.profile_ctx.codex_home).resolve()
        with self.usage_lock:
            if code == "dot_worker_limit":
                self.dot_limit_at[key] = time.monotonic()
            elif (
                entry.get("billing") == "dot"
                and not code
                and entry.get("route") != "local"
                and entry.get("outcome") == "completed"
                and entry.get("status") == 200
                and entry.get("path") in ("/v1/responses", "/v1/chat/completions", "/v1/messages")
            ):
                self.dot_limit_at.pop(key, None)

    def dot_limited(self, home: Path | None = None) -> bool:
        key = (home or self.dispatcher.profile_ctx.codex_home).resolve()
        with self.usage_lock:
            at = self.dot_limit_at.get(key)
        return at is not None and time.monotonic() - at < DOT_LIMIT_HOLD_S

    def dot_spend_usd(self, home: Path, month_start: int) -> float:
        """API-equivalent USD of this month's Dot-credit turns in the ledger (unpriced models count 0).

        An estimate for display, never a bill: Dot quota publishes no balance. Cached for a minute.
        """
        return self.dot_spend_estimate(home, month_start)["cost_usd"] or 0.0

    def dot_spend_estimate(self, home: Path, month_start: int) -> dict:
        key = str(home)
        now = time.monotonic()
        with self.usage_lock:
            hit = self.spend_cache.get(key)
        if hit is not None and hit[1] == month_start and now - hit[0] < SPEND_CACHE_S:
            return hit[2]
        try:
            from .usage_sources import monthly_dot_estimate

            estimate = monthly_dot_estimate(home, month_start)
        except Exception as exc:  # noqa: BLE001 - the estimate is display only; the route must still answer
            estimate = {"cost_usd": None, "status": "unavailable", "error": str(exc)}
        with self.usage_lock:
            remember(self.spend_cache, key, (now, month_start, estimate))
        return estimate

    def usage_payload(self, home: Path, *, now: float | None = None) -> dict[str, Any]:
        """The body Codex's usage_url reader decodes (codex-api endpoint/usage.rs, codex 0.177.4):
        `reached` plus exactly one UTC `month` period with USD amounts as decimal strings.

        A null limit is uncapped: the app shows Dot use as unlimited, and its rate-limit read is
        `ordinaryUsageAllowed: null`, never false, so Send stays enabled. Plane refusals are advisory.
        """
        start, end = month_bounds(time.time() if now is None else now)
        estimate = self.dot_spend_estimate(home, start)
        used = estimate["cost_usd"] or 0.0
        dot = scoped_quota(dot_snapshot(home))
        return {
            "dot": dot,
            "historical_estimate": estimate,
            "reached": dot["verified_block"],
            "usage_periods": [
                {
                    "period": "month",
                    "period_start": start,
                    "period_end": end,
                    "current_usage_amount": {"amount": f"{used:.2f}", "unit": "usd"},
                    "effective_usage_limit": None,
                }
            ],
        }

    @property
    def defaults(self) -> RequestDefaults:
        return RequestDefaults(
            model=self.config.default_model,
            effort=self.config.default_effort,
            context_window=self.config.default_context_window
            if isinstance(self.config.default_context_window, int)
            else None,
        )

    def keepalive_seconds(self) -> float:
        interval = float(self.config.sse_keepalive_seconds)
        return interval if interval > 0 else 10.0

    @staticmethod
    def client_version() -> str:
        return detect_codex_cli_version()

    def quota_logger(self, home, request_id=None):
        if not self.config.log_requests and self.config.log_file is None:
            return None
        context = {"req_id": request_id}
        if self.dot_pool:
            for index, member in enumerate(self.dot_pool.config.members):
                if member.profile.codex_home == home:
                    context["pool_index"] = index
                    break
        return lambda row: self.emit_access_log(row | context)

    def emit_access_log(self, entry: dict[str, Any]) -> None:
        self.note_generation(entry, home=entry.get("_home"))
        if entry.get("path") in ("/v1/responses", "/v1/chat/completions", "/v1/messages"):
            limited = (
                entry.get("error_code") in (dot_limits.WORKER, dot_limits.DAILY, "rate_limit_exceeded")
                or entry.get("status") == 429
            )
            admitted = (
                entry.get("outcome") == "completed" and not entry.get("error_code") and entry.get("route") != "local"
            )
            if limited or admitted:
                home = entry.get("_home") or self.dispatcher.profile_ctx.codex_home
                with self.usage_lock:
                    if limited != (home in self.limited_homes):
                        from .events import publish

                        if limited:
                            self.limited_homes.add(home)
                        else:
                            self.limited_homes.discard(home)
                        publish(
                            home, "gateway.limited" if limited else "gateway.open", self.bound_port or self.config.port
                        )
        if not self.config.log_requests and self.config.log_file is None:
            return
        safe_entry: dict[str, Any] = {}
        safe_entry["ts"] = dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")
        for key in (
            "req_id",
            "stream_attempt",
            "event",
            "method",
            "path",
            "status",
            "wall_ms",
            "plane",
            "route",
            "binding",
            "mode",
            "wire",
            "model",
            "requested_model",
            "model_digest",
            "model_alias",
            "effective_model",
            "model_evidence",
            "usage_pending",
            "client",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "effort",
            "confirmed_effort",
            "effort_evidence",
            "confirmed_context_window",
            "context_window_reduced",
            "history_entries_omitted",
            "generation",
            "strategy",
            "billing_basis",
            "billing",
            "worker",
            "conv",
            "turn",
            "stream",
            "body_bytes",
            "tools_count",
            "tool_calls",
            "agent_name",
            "request_kind",
            "title_generation",
            "title_fallback",
            "title_rename",
            "recovery",
            "policy_violation",
            "environment",
            *analytics.ACQUISITION_TIMINGS,
            "queue_position",
            "queue_scope",
            "first_event_ms",
            "first_output_ms",
            "attempt_timings",
            "rpc_method",
            "grpc_status",
            "service_code",
            "cause_class",
            "operator_action",
            "replay_outcome",
            "pool_revision",
            "pool_index",
            "placement_reason",
            "fallback_from",
            "fallback_reason",
            "models_count",
            "error_code",
            "outcome",
            "limit_wait_ms",
            "waits_for",
            "retry_at",
            "attempts",
            "estimated_threshold",
            "estimated_window_start",
        ):
            val = entry.get(key)
            if val is not None:
                safe_entry[key] = redact_text(val) if isinstance(val, str) else val
        code, outcome = entry.get("error_code"), entry.get("outcome")
        failed = entry.get("status", 200) >= 400 or code or outcome in ("failed", "interrupted")
        if failed or entry.get("limit_wait_ms") is not None:
            safe_entry["reason"] = entry.get("reason") or code or outcome or f"http_{entry['status']}"
        if failed or "wire" in entry:
            safe_entry["version"] = __version__
        line = json.dumps(safe_entry, ensure_ascii=False) + "\n"
        with self.log_lock:
            if self.config.log_requests:
                try:
                    sys.stderr.write(line)
                    sys.stderr.flush()
                except OSError:
                    pass
            if self.config.log_file is not None:
                try:
                    log_path = Path(self.config.log_file).expanduser()
                    make_directory(log_path.parent, parents=True, exist_ok=True)
                    # The process that retires after a restart, or another gateway, can write at the same moment.
                    append_access(log_path, line.encode("utf-8"))
                except OSError:
                    pass


def _send_direct(fn, *args, **kwargs):
    fn(*args, **kwargs)


class _SseWriter:
    """Responses SSE frames with a monotonically increasing sequence_number."""

    def __init__(self, handler: Any, receipt=None, headers=None) -> None:
        self.handler = handler
        self.receipt = receipt
        self.headers = headers
        self.seq = itertools.count()
        # The signs of life before any output. A held stream carries them into its next attempt.
        self.opening: list[tuple[str, str]] = []

    def reopen(self, receipt) -> None:
        """Continue an open stream with the receipt of its next attempt."""
        if receipt and self.receipt is not receipt:
            receipt.events[:] = self.opening
        self.receipt = receipt

    def _encode(self, kind, data):
        return json.dumps({"type": kind, "sequence_number": next(self.seq), **data})

    def emit(self, kind: str, data: dict[str, Any]) -> None:
        encoded = self._encode(kind, data)
        if kind in ("response.created", "response.in_progress"):
            self.opening.append((kind, encoded))
        if self.receipt:
            self.receipt.events.append((kind, encoded))
            if kind == "response.completed":
                self.receipt.publish(self.headers)
            self.receipt.send(self.handler._write_sse, encoded, event=kind)
        else:
            self.handler._write_sse(encoded, event=kind)

    def finish_room(self, items, ending):
        """Send the already complete reply. Replay readers retain individual events."""
        outputs = chain.from_iterable(output_events(item, i) for i, item in enumerate(items))
        events = chain(outputs, ending)
        if self.receipt or self.handler._live:
            for kind, data in events:
                self.emit(kind, data)
            return
        last = False
        pending = bytearray()
        for kind, data in events:
            # JSON escapes literal line endings, so each event has exactly one data line.
            frame = f"event: {kind}\ndata: {self._encode(kind, data)}\n\n".encode()
            last = replay.ends_answer(kind, "")
            if len(pending) + len(frame) > 8192:
                if pending:
                    self.handler._write_frame(pending)
                    pending.clear()
                self.handler._write_frame(frame, last=last)
            else:
                pending.extend(frame)
        if pending:
            self.handler._write_frame(pending, last=last)
        self.handler._last_frame = time.monotonic()


class _Route(Enum):
    OTHER = ""
    MESSAGES = "/v1/messages"
    COUNT = "/v1/messages/count_tokens"
    FILES = "/v1/files"

    @classmethod
    def classify(cls, path):
        if path.startswith(cls.FILES.value + "/"):
            return cls.FILES
        return next((r for r in cls if path == r.value), cls.OTHER)


class BridgeHTTPServer(ThreadingHTTPServer):
    # With 5, the default, many clients at once make a living gateway look dead for a moment.
    request_queue_size = 128
    if sys.platform == "win32":
        allow_reuse_address = False

    _bind_address = ThreadingHTTPServer.server_bind

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
        host = server_address[0]
        self._dual_stack = False
        if ":" in host and self.address_family == socket.AF_INET:
            self.address_family = socket.AF_INET6
            self._dual_stack = host == "::" and socket.has_dualstack_ipv6()
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def server_bind(self):
        if self._dual_stack:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        with checked_bind(self.socket, self.server_address):
            self._bind_address()
        # A client can leave, or another gateway on this listener can take it, between the look and the accept. A
        # blocking accept then held the whole loop until somebody else connected, and a stop waited for ever.
        self.socket.setblocking(False)

    def get_request(self):
        request, address = super().get_request()
        request.setblocking(True)  # On Windows it takes over the mode of the listener.
        return request, address


class GatewayServer(BridgeHTTPServer):
    """Closing the server also closes the worker bridge (spares archived, bindings detached)."""

    daemon_threads = True
    bridge: WorkerBridge | None = None
    prime_local_catalog: Callable[[], threading.Thread | None]
    state: Any = None
    drain_requested: Callable[[], bool] | None = None
    _reaper: threading.Thread | None = None
    _next_sweep = 0.0

    def __init__(self, *args, **kwargs):
        self.retiring = threading.Event()
        self.closing = threading.Event()
        self._drain = threading.Condition()
        self._connections = set()
        # Connections whose handler looks at `closing` and ends its answer with an error event.
        self.answering = set()
        # The handler of each answer whose stream is open. The stop ends those that their handler did not end.
        self.streams = {}
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        with self._drain:
            admitted = not self.closing.is_set()
            if admitted:
                self._connections.add(request)
        if not admitted:
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._drain:
                self._connections.discard(request)
            raise

    def answered(self, connection):
        with self._drain:
            self.answering.discard(connection)
            self._drain.notify_all()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._drain:
                self._connections.discard(request)
                self.answering.discard(request)
                self.streams.pop(request, None)
                self._drain.notify_all()

    def server_bind(self):
        from .gateway_restart import adopt_socket

        self._adopted = adopt_socket(self)
        if not self._adopted:
            super().server_bind()

    def server_activate(self):
        if not getattr(self, "_adopted", False):
            super().server_activate()

    def wait_for_connections(self, seconds):
        """Finish the accepted requests. A successor gets each conversation as soon as no request uses it."""
        end = time.monotonic() + seconds
        while True:
            if self.bridge is not None:
                try:
                    self.bridge.hand_over()
                except (BridgeError, OSError) as exc:
                    log.warning("conversations not handed over yet: %s", type(exc).__name__)
            with self._drain:
                if self._drain.wait_for(
                    lambda: not self._connections, timeout=min(0.5, max(0, end - time.monotonic()))
                ):
                    return
            if time.monotonic() >= end:
                return

    def _fence(self):
        with self._drain:
            first = not self.closing.is_set()
            self.closing.set()
            if first:
                # A connection that is cut here ends in silence. Each open answer gets its last event before.
                self._drain.wait_for(lambda: not self.answering, timeout=ANSWER_END_S)
            connections = tuple(self._connections)
            streams = tuple(self.streams.values()) if first else ()
        # Handlers in a long call, or without time on a full machine, have not seen the stop yet.
        end = time.monotonic() + ANSWER_END_S
        for handler in streams:
            handler.end_for_stop(end)
        if self.bridge is not None:
            self.bridge.begin_shutdown()
        if self.state and self.state.dot_pool:
            self.state.dot_pool.close()
        if self.state:
            for router in self.state.credit_pools.values():
                router.close()
        if self.state and self.state.codex_pool:
            self.state.codex_pool.close()
        if self.state and self.state.limit_waits:
            self.state.limit_waits.close()
        # Wake body reads, keep-alive clients and blocked writers without holding admission locks.
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def shutdown(self):
        self._fence()
        super().shutdown()

    def check_admission(self):
        if self.closing.is_set():
            raise BridgeError("Gateway closing.", code="cancelled")

    def service_actions(self) -> None:
        # Run on the accept loop, between requests. Use serve's normal cleanup path.
        if self.closing.is_set():
            return
        from .gateway_restart import check_control

        check_control(self)
        if self.drain_requested and self.drain_requested():
            raise KeyboardInterrupt
        now = time.monotonic()
        if self.state and now >= self._next_sweep and not (self._reaper and self._reaper.is_alive()):
            self._next_sweep = now + min(1.0, _MCP_SESSION_IDLE_S)
            with self.state.mcp_lock:
                due = self.state.mcp_ending or any(
                    now - since >= _MCP_SESSION_IDLE_S for since in self.state.mcp_idle.values()
                )
            if due or self.state.reader_profiles:
                # Even the first glob result can require reading the whole directory.
                # Keep that and any remote cleanup off the accept loop.
                self._reaper = threading.Thread(target=self.state.expire_sessions, daemon=True)
                self._reaper.start()

    def server_close(self) -> None:
        self._fence()
        deadline = time.monotonic() + 2
        try:
            super().server_close()
            with self._drain:
                self._drain.wait_for(lambda: not self._connections, timeout=max(0, deadline - time.monotonic()))
            if self._reaper:
                self._reaper.join(timeout=max(0, deadline - time.monotonic()))
        finally:
            bridge, self.bridge = self.bridge, None
            try:
                if bridge is not None:
                    bridge.close()
            finally:
                if self.state:
                    self.state.files.close()
                    self.state.shares.close()


def default_pool_factory(config: HttpGatewayConfig) -> Callable[[Any, Any], Any]:
    def build(pctx: ProfileContext, bundle: Any) -> Any:
        from .worker_plane import JANITOR_INTERVAL_S, ORBIT_ORIGINATORS, WorkerPool, pool_options_from_env

        # Drivers built on this client take their turn cap from it (AsbTurnDriver turn_timeout_s=None).
        bundle.asb.turn_timeout_s = float(config.worker_turn_timeout_s)
        originators = tuple(wire.value("worker.source_originators")) or ORBIT_ORIGINATORS
        return WorkerPool(
            pctx.codex_home,
            bundle.backend,
            bundle.asb,
            max_workers=DEFAULT_WORKER_MAX if config.worker_max is None else config.worker_max,
            source_originators=originators,
            tool_deadline_s=float(config.worker_tool_deadline_s),
            turn_timeout_s=float(config.worker_turn_timeout_s),
            janitor_interval_s=JANITOR_INTERVAL_S,
            allow_codex_credits=config.allow_codex_credits,
            **pool_options_from_env(strategies=list(config.worker_strategies) or None),
        )

    return build


def _account_id(bundle, member=None):
    auth = getattr(bundle.backend, "auth", None)
    if auth is None:
        raise ProfileIsolationError("No authenticated file account.")
    creds = auth.read(refresh_if_expired=False)
    if member and member.workspace:
        identity = dot_limits.identity(creds)
        if not identity:
            raise ProfileIsolationError("Missing verified workspace and user.")
        return identity
    identity = creds.account_id
    if not isinstance(identity, str) or not identity.strip():
        raise ProfileIsolationError("Missing account identity.")
    return identity


def create_http_server(
    dispatcher: McpDispatcher,
    config: HttpGatewayConfig,
    *,
    listener: GatewayServer | None = None,
) -> ThreadingHTTPServer:
    """Create a hardened ThreadingHTTPServer without starting its serve_forever loop."""
    orders = credit_order.parse(config.credits, config.credits_for, config.allow_codex_credits)
    if config.codex_cap is not None and not orders:
        raise ValidationError("Use --codex-cap with --credits or --credits-for.")
    run_policy = credit_order.Run(orders, config.codex_cap)
    if orders and (config.codex_models or config.dot_model_members):
        raise ValidationError("Choose --credits-for instead of combining credit orders with --codex-model.")
    if orders and config.codex_fallback_model:
        # Two rules for one message could both let a second payer have it.
        raise ValidationError(
            "Choose one way to pay. One gateway cannot use both. Leave out --credits and --credits-for, or "
            "--codex-fallback-model."
        )
    confirm_wait(config.confirm_wait_seconds)
    limit_wait_seconds(config.limit_wait_seconds)
    if config.hedge_first_output and not all(
        callable(getattr(Exchange, name, None)) for name in ("open_spare", "adopt_spare")
    ):
        raise ValidationError("First-output hedging requires exclusive spare and handoff support.")
    if not 0 <= config.hedge_first_output < math.inf:
        raise ValidationError("Invalid hedge delay.")
    if config.codex_daily_limit is not None and (
        type(config.codex_daily_limit) is not int or config.codex_daily_limit < 0 or not config.codex_fallback_model
    ):
        raise ValidationError("Use --codex-daily-limit N (0 or more) with --codex-fallback-model.")
    if config.codex_fallback_model is not None:
        from .gateway import _MODEL_RE

        if not config.dot_pool or not _MODEL_RE.fullmatch(config.codex_fallback_model):
            raise ValidationError("Use --codex-fallback-model MODEL with --dot-pool NAME.")
    if config.slots < 1:
        raise ValidationError("--pool-slots must be at least 1.")
    if config.dot_pool is not None or config.pool_profiles:
        if (
            config.allow_unauthenticated_loopback
            or (
                not orders
                and config.allow_codex_credits is not bool(config.codex_models or config.codex_fallback_model)
            )
            or config.usage_passthrough
            or any(p.profile or not p.token_sha256 for p in config.principals)
        ):
            raise ProfileIsolationError("Pools require unbound authenticated Dot worker credentials.")
        pool.check_pool_request({}, {}, plane=config.default_plane, fallback_plane=config.fallback_plane)
        pool.check_pool_request({}, {}, plane=config.force_plane or "worker")
    elif config.codex_models or config.dot_model_members:
        raise ValidationError("--codex-model belongs to a pool. Use --dot-pool or --pool-profiles.")
    principals: dict[str, TokenPrincipal] = {}
    for principal in config.principals:
        digest = principal.token_sha256.lower()
        previous = principals.setdefault(digest, replace(principal, token_sha256=digest))
        if not previous.client_name and principal.client_name:
            principals[digest] = replace(principal, token_sha256=digest)
        if previous.profile != principal.profile:
            raise ValidationError("One bearer cannot select multiple profiles.")
    config.principals = tuple(principals.values())
    instance = config.instance or bridge_env.get("DOT_BRIDGE_MANAGED_INSTANCE")
    if instance:
        from .gateway import GatewayActivity, activity_proof

        managed = instance == bridge_env.get("DOT_BRIDGE_MANAGED_INSTANCE")
        activity = GatewayActivity(instance, dispatcher.profile_ctx.codex_home / ".dot_bridge" if managed else None)
        if managed:
            from . import gateway_restart

            note = gateway_restart.after_crash or {}
            closed = f"{note['why']} Run {note['command']}" if note.get("pays") == "nobody" else None
            gateway_share.nobody_pays = closed
        if isinstance(dispatcher, McpDispatcher) and dispatcher.team is not None:
            dispatcher._team_options["gateway_activity"] = activity
    desktop_base = desktop_proxy.upstream_base(config.desktop_upstream) if config.usage_passthrough else None

    def desktop_enabled() -> bool:
        if not desktop_base or billing_of(config.force_plane or config.default_plane) == "codex":
            return False
        from .desktop import backend_state

        home = dispatcher.profile_ctx.codex_home
        # A switch back to Codex may leave the old child running.
        return backend_state(home, read_home_config(home))["auth_mode"] == "signed_in"

    if not config.principals and not config.allow_unauthenticated_loopback:
        raise ValidationError(
            "Refusing to start HTTP gateway without bearer tokens. "
            "See 'Your first gateway' in the README for --token-file. Other options are DOT_BRIDGE_HTTP_TOKEN, --token-sha256 and --token."
        )
    if config.allow_unauthenticated_loopback and config.host not in LOOPBACK_HOSTS:
        raise ValidationError("Unauthenticated mode is strictly restricted to loopback hosts.")
    if config.force_plane is not None and config.force_plane not in PLANES:
        raise ValidationError(f"Unsupported force_plane {config.force_plane!r}; expected one of {PLANES}.")
    if config.default_plane not in PLANES:
        raise ValidationError(f"Unsupported default_plane {config.default_plane!r}; expected one of {PLANES}.")
    refuse_codex_fallback(config.fallback_plane, "fallback_plane")
    if config.fallback_plane not in FALLBACK_PLANES:
        raise ValidationError(
            f"Unsupported fallback_plane {config.fallback_plane!r}; expected one of {FALLBACK_PLANES}."
        )
    for setting, plane in (("default_plane", config.default_plane), ("force_plane", config.force_plane)):
        if billing_of(plane) == "codex":
            require_codex_credits(config.allow_codex_credits, f"{setting} {plane!r}")
    if config.worker_environment not in WORKER_ENVIRONMENT_MODES:
        raise ValidationError(
            f"Unsupported worker environment {config.worker_environment!r}; expected one of "
            f"{', '.join(WORKER_ENVIRONMENT_MODES)} (dot_workspace cannot host workers)."
        )
    if config.max_body_bytes < 1024 or config.max_body_bytes > MAX_CONFIGURABLE_BODY_BYTES:
        raise ValidationError(f"max_body_bytes must be between 1024 and {MAX_CONFIGURABLE_BODY_BYTES}.")
    lo, hi = WORKER_TIMEOUT_LIMITS_S
    for name, val in (
        ("tool deadline", config.worker_tool_deadline_s),
        ("worker turn timeout", config.worker_turn_timeout_s),
    ):
        if not lo <= float(val) <= hi:
            raise ValidationError(f"The {name} must be between {int(lo)} and {int(hi)} seconds.")

    if config.host not in LOOPBACK_HOSTS:
        # Bearer tokens travel in cleartext HTTP; only a trusted network or a TLS proxy makes this safe.
        log.warning(
            "gateway bound to non-loopback host %s: bearer tokens travel unencrypted over plain HTTP", config.host
        )
    allowed_hosts = set(LOOPBACK_HOSTS)
    for host in config.allowed_hosts:
        clean = _strip_host_port(host)
        if clean:
            allowed_hosts.add(clean)
    if config.host and config.host not in ("0.0.0.0", "::"):
        allowed_hosts.add(_strip_host_port(config.host))

    shares = gateway_share.Shares(dispatcher.profile_ctx.codex_home, serving=True)
    build_pool = config.worker_pool_factory or default_pool_factory(config)

    def gateway_pool(ctx, bundle):
        from .worker_plane import WorkerPool

        workers = build_pool(ctx, bundle)
        if isinstance(workers, WorkerPool):
            workers.gateway_seed = lambda: shares.use(ctx.name, "seed")
            workers.more_workers = lambda: state.more_workers(ctx.name)
            workers.gateway_recover = lambda handle, receipt=None: shares.recover(ctx.name, handle, receipt)
        return workers

    state = _ServerState(
        dispatcher=dispatcher,
        config=config,
        limiter=SlidingWindowLimiter(limit=config.rate_limit_per_min),
        preauth_limiter=SlidingWindowLimiter(limit=max(config.rate_limit_per_min * 2, 60)),
        concurrency_sem=threading.BoundedSemaphore(1),  # Replaced below, when the pool is known.
        allowed_host_set=frozenset(allowed_hosts),
        bridge=WorkerBridge(
            gateway_pool,
            environment=config.worker_environment,
            allow_environment_header=config.allow_environment_header,
            allow_writes=config.environment_allow_writes,
            network=config.environment_network,
            transcript_window_share=config.transcript_window_share,
            pc_root=config.worker_pc_root,
            allow_codex_credits=config.allow_codex_credits,
            paused_retention_s=PENDING_TTL_S if config.dot_pool or config.pool_profiles else 0,
        ),
    )

    if isinstance(dispatcher, McpDispatcher):
        dispatcher.gateway_shares = shares

    if config.pool_profiles:
        from .profiles import foreground_pool

        if config.dot_pool is not None or len(config.principals) != 1:
            raise ValidationError(
                "--pool-profiles accepts one unbound bearer. For separate client bearers, grant each one in a named pool and use --dot-pool NAME."
            )
        pool_config = foreground_pool(
            dispatcher.profile_ctx, list(config.pool_profiles), config.principals[0].principal_id
        )
    else:
        pool_config = load_dot_pool(dispatcher.profile_ctx, config.dot_pool) if config.dot_pool is not None else None
    saved_grant = pool_config
    if pool_config and instance and managed:
        from .gateway import _reusable_token
        from .profiles import MANAGED_PRINCIPAL

        # Resolve the grant to the actual bearer principal. Keep receipt and affinity scopes
        # token-specific, even after rotation. An instance flag alone cannot grant access.
        token = _reusable_token(dispatcher.profile_ctx.codex_home / ".dot_bridge" / "managed-token.txt")
        if (
            MANAGED_PRINCIPAL not in pool_config.principals
            or not token
            or config.principals != parse_token_specs([token])
        ):
            raise ProfileIsolationError("This Dot pool does not authorize the managed gateway token.")
        pool_config = replace(pool_config, principals=pool_config.principals | {config.principals[0].principal_id})

    # --pool-slots allows this many requests at once for each member. The gateway needs places for all of them.
    places = config.places(len(pool_config.members) if pool_config else 0)
    # A pool can grow: by members, and by places for Codex credits.
    semaphore = threading.Semaphore if pool_config else threading.BoundedSemaphore
    stores, opening = {}, threading.Lock()

    def order_store(home):
        """Who may have worked for a message, for all gateways of a profile without a pool."""
        from .affinity import Affinity

        with opening:
            if home not in stores:
                stores[home] = Affinity(home / ".dot_bridge" / "pools" / "credit-order")
            return stores[home]

    state.concurrency_sem = semaphore(places)
    # Bound parsing and followers independently of the producer limit. Allow eight extra readers.
    generation_slots = semaphore(places + 8)

    def record_turn(pctx, bundle, *, request_id=None, **fields):
        try:
            bundle.ledger.record_turn(
                profile=pctx.name, quota_log=state.quota_logger(pctx.codex_home, request_id), **fields
            )
        except Exception as exc:  # noqa: BLE001 - analytics never changes a turn's outcome
            state.emit_access_log(
                dict(event="ledger_error", req_id=request_id, error_code="ledger_" + type(exc).__name__)
            )

    def catalog_rows(pctx, bundle, version, *, fresh=False, **fields):
        def refused():
            record_turn(
                pctx,
                bundle,
                plane="local",
                status="refused",
                error_code=PolicyRefusal.code,
                pool=state.dot_pool.config.id if state.dot_pool else None,
                **fields,
            )

        return state.catalog.rows(bundle.backend, pctx.codex_home, version, refused, fresh)

    def picker_rows(ctx, bundle, version):
        if shares.paused(ctx.name, "both"):
            if state.dot_pool:
                return [], "none"
            rows = state.catalog.fresh_rows(ctx.codex_home, version) or cached_models(ctx.codex_home)
            return rows, "local_cache" if rows else "none"
        return catalog_rows(ctx, bundle, version, surface="unknown")

    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        _access_path: str | None = None
        _picture_scope: str | None = None
        _sending_json = False
        _nobody_there = False  # The client had left before its finished answer was written.
        _write_failed = False
        _held_writer = None
        _live = None
        _rpc = None
        _local_wire: str | None = None
        _requested_model: str | None = None
        _producer = False
        _slot = None
        _limit: limit_wait.Wait | None = None
        _turn_exclusions = None
        _turn_did_nothing = None
        _unproven = False  # An accepted turn of this message may have done something.
        _second_payer = {}
        _may_change_payer = False
        _incompatible_homes = {}
        _pinned_home = None
        _codex_member: Path | None = None  # The account whose Codex window this request uses.
        _queue: tuple | None = (
            None  # The accounts at which this request waits for a place, its conversation, since when.
        )
        _queued_at = _queue_mark = 0.0
        _order = ()
        _marks = None  # Which credits may have worked for this message, with a credit order.
        _mark = ""  # The submission of this try, without a pool.
        _sent_turns = None  # The turns of this try that were about to leave.
        _payer_kept = ""  # The credits that may have worked for it already. No others take it.
        _pool_portable = False
        _router: pool.DotPool | None = None  # The one that chooses the account: for Dot credits or for Codex credits.
        _limit_request: tuple | None = None
        _refusals: hedge.RefusalHistory | None = None
        _holding = False
        _opened = None
        _answer_wire = None  # The protocol of a generated answer.
        _answer_over = False  # Its last event is written, or nothing may follow.
        _first_event = _last_event = None, ""
        _message_started = False
        _answered = False  # The status line of this request is written.
        _route = _Route.OTHER
        _messages: anthropic.MessagesRequest | None = None

        def _log_access(self, entry):
            if gateway_share.request_client.get() is None:
                state.emit_access_log(entry)
            else:
                # A streamed response can send its headers long before its outcome and usage are known.
                self._finished_access = entry

        def handle_one_request(self):
            self._finished_access = None
            self._response_status = None
            previous = gateway_share.request_client.set(None)
            try:
                super().handle_one_request()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                self.close_connection = True
                if self.server.closing.is_set() or not (self._sending_json or getattr(self, "_stream_started", False)):
                    return
                path = getattr(self, "_path", None)
                self._log_access(
                    {
                        **(self._finished_access or {}),
                        "req_id": self._request_id(),
                        "method": self.command if self.command in ("GET", "POST", "DELETE") else "other",
                        "path": self._access_path or (path if (self.command, path) in DISPATCH else "unknown"),
                        "status": 499,
                        "error_code": "client_disconnected",
                        "wall_ms": int((time.monotonic() - self._started) * 1000),
                    }
                )
            except ConnectionError:
                self.close_connection = True
                # The shutdown fence wakes keep-alive reads and writes on purpose.
                if not self.server.closing.is_set():
                    raise
            finally:
                name = gateway_share.request_client.get()
                gateway_share.request_client.reset(previous)
                if name is not None:
                    entry = self._finished_access
                    if entry is None and self._response_status is not None:
                        path = (
                            self._access_path
                            or self._route.value
                            or (self._path if (self.command, self._path) in DISPATCH else "unknown")
                        )
                        entry = dict(
                            req_id=self._request_id(), method=self.command, path=path, status=self._response_status
                        )
                    if entry is not None:
                        entry.update(client=name, wall_ms=int((time.monotonic() - self._started) * 1000))
                        state.emit_access_log(entry)

        def setup(self) -> None:
            self.request.settimeout(state.config.socket_timeout)
            self._sse_write_lock = threading.Lock()
            self._model_alias: str | None = None
            self._req_id_cached: str | None = None
            self._last_body_bytes: int = 0
            self._last_exec_plane: str | None = None
            self._mcp_connection: tuple[str, str] | None = None
            super().setup()

        error_content_type = "application/json; charset=utf-8"
        error_message_format = '{"error":{"type":"invalid_request_error","code":"invalid_http_request","message":"%(message)s. %(explain)s"}}'

        def send_error(self, code, message=None, explain=None):
            # The parser may reject the first line before request state exists. Keep its framing,
            # including HEAD, and use only fixed text in the reason phrase and the JSON body.
            if not self.command:
                # A rejected request line has no parsed version. HTTP/0.9 would omit the status and headers.
                self.request_version = self.protocol_version
                if self.raw_requestline.split(None, 1)[:1] == [b"HEAD"]:
                    self.command = "HEAD"
            action = {
                414: "Shorten the request target.",
                431: "Reduce the request headers.",
                501: "Use a supported HTTP method.",
                505: "Send the request using HTTP/1.1.",
            }.get(code, "Correct the HTTP request syntax.")
            super().send_error(code, explain=action)

        def send_response(self, code, message=None):
            self._answered = True
            self._response_status = code
            super().send_response(code, message)

        def end_headers(self):
            if self.server.retiring.is_set() and not self.close_connection:
                self.send_header("Connection", "close")
            super().end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def log_request(self, code: int, size: int | str = "-") -> None:
            # BaseHTTPRequestHandler calls this from send_response. Record only fixed route
            # labels, never the raw request target, MCP client, session, arguments or result.
            if self._access_path and not self._sending_json and self.command in ("GET", "POST"):
                self._log_access(
                    {
                        "req_id": self._request_id(),
                        "method": self.command,
                        "path": self._access_path,
                        "status": code,
                        "wall_ms": int((time.monotonic() - self._started) * 1000),
                        "body_bytes": self._last_body_bytes,
                    }
                )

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
            separators: tuple[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False, separators=separators).encode("utf-8")
            if status == 200:
                # Asked before the write: the first one to a closed connection succeeds, and a client may close after it.
                self._nobody_there = self._disconnected()
            # send_response invokes log_request before the first socket write.
            self._sending_json = True
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if self._model_alias:
                self.send_header("x-dot-bridge-model-alias", self._model_alias)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Request-Id", self._request_id())
            if close or status >= 400:
                self.close_connection = True
                self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    if k == "Allow":
                        self.send_header(k, ", ".join(safe_header_value(method.strip()) for method in v.split(",")))
                    else:
                        self.send_header(k, safe_header_value(v, name=k))
            self.end_headers()
            self.wfile.write(body)
            self._sending_json = False
            self.log_request(status)
            if status >= 400 and self.command == "POST" and not self._body_consumed:
                drain_rejected_post(self, self._content_length())

        def _content_length(self) -> int | None:
            lengths = self.headers.get_all("Content-Length", [])
            if "Transfer-Encoding" in self.headers or len(lengths) != 1:
                return None
            value = lengths[0].strip()
            return int(value) if re.fullmatch(r"[0-9]{1,18}", value) else None

        def _send_error(
            self,
            status: int,
            message: str,
            *,
            err_type: str = "invalid_request_error",
            err_code: str | None = None,
            extra_headers: dict[str, str] | None = None,
            retryable: bool | None = None,
            limit_fields: dict[str, Any] | None = None,
        ) -> None:
            if err_code in _WORKER_QUOTA_CODES:
                err_code, status = dot_limits.WORKER, 400
                message = _quota_message(limit_fields or {}) + getattr(self._pool_error, "second_payer_note", "")
            if self._local_wire:
                self._log_local(self._wire_status(status, self._pool_error), err_code or err_type)
            if (
                self._rpc
                and self._pool_error
                and err_code not in (dot_limits.WORKER, "model_unavailable", PolicyRefusal.code)
            ):
                if (
                    err_code in (dot_limits.WORKER, dot_limits.DAILY)
                    or self._pool_error.reason
                    or self._pool_error.details.get("operator_action")
                ):
                    # The bridge wrote this message for the client. Add the cause to it.
                    message += " " + _rpc_summary(self._rpc)
                else:
                    message = _rpc_message(self._rpc)
            if self._pool_error and self._pool_error.details.get("unkeyed_submission"):
                prefix = (
                    "The history search is incomplete and the" if self._pool_error.details.get("incomplete") else "The"
                )
                message = (
                    f"{prefix} work may have run, so clients that retry automatically should send "
                    "an idempotency-key or both a session ID and a turn ID."
                )
            hdrs = dict(extra_headers or {})
            is_terminal = (not retryable) if retryable is not None else permanent_client_status(status)
            if is_terminal and "X-Should-Retry" not in hdrs and "x-should-retry" not in hdrs:
                hdrs["X-Should-Retry"] = "false"
            err_obj: dict[str, Any] = {
                "message": redact_text(message),
                "type": err_type,
                "code": err_code or err_type,
                **(limit_fields or {}),
            }
            closed_credits = err_code == gateway_share.ShareLimit.code and is_terminal and "codex" in err_obj
            if self._responses_wire and (err_code in _SHOWN_LIMITS or closed_credits):
                # The coding client shows a 429 only with this type, and then it ends at the first request. With any
                # other type it hides the text, and it sleeps for the whole Retry-After. It shows the header too.
                err_obj["type"] = "usage_limit_reached"
                if reset := err_obj.get("reset_at") or err_obj.get("retry_after"):
                    err_obj["resets_at"] = math.ceil(dt.datetime.fromisoformat(reset).timestamp())
                hdrs["x-codex-promo-message"] = err_obj["message"].rstrip(".")
            if self._messages_path():
                status = self._wire_status(status, getattr(self, "_pool_error", None))
                body = anthropic.error_response(status, err_obj["message"])
                body["error"].update(limit_fields or {})
                if isinstance(self._pool_error, _PendingReceipt) or err_code in (
                    dot_limits.WORKER,
                    "model_unavailable",
                    PolicyRefusal.code,
                    *_SHOWN_LIMITS,
                ):
                    body["error"]["code"] = err_code
                self._send_json(status, body, hdrs)
                return
            self._send_json(status, {"error": err_obj}, hdrs or None)

        def _wire_status(self, status, exc):
            if self._messages_path() and not isinstance(exc, _PendingReceipt):
                if status in (411, 415, 409):
                    return 400
                if status in (502, 504):
                    return 500
                if status == 503 and not isinstance(exc, pool.PoolError):
                    return 529
            return status

        def _send_bridge_error(self, exc: BridgeError, headers: dict[str, str] | None = None) -> None:
            self._rpc = _rpc_fields(exc)
            self._send_classified_error(_for_client(exc), headers)

        def _generation_error(self, exc, log, started, headers=None, *, on_refusal=None, **fields):
            self._rpc = _rpc_fields(exc)
            log.update(self._rpc, reason=refusal_reason(exc))
            if action := exc.details.get("operator_action"):
                log["operator_action"] = action
            exc = _for_client(exc)
            if on_refusal is not None:
                on_refusal(exc)
            if (
                self._order
                and self._credit_index
                and exc.code in ("model_not_found", "model_unavailable", "pool_unavailable")
            ):
                self._note_credit(
                    self._order[0][0],
                    f"{log.get('model')} unavailable on {log.get('billing')}. Set --credits-for with an available model.",
                    paid=False,
                )
            if self._mark and (pool_credits.nothing_began(exc) or self._sent_turns == []):
                self._marks.refused(self._mark)
            if self._order and pool._refused(exc) and not getattr(exc, "unconfirmed_limit", False):
                self._advance_credit(exc)
                if self._payer_kept:
                    name = "Dot" if self._payer_kept == "dot" else "Codex credits"
                    exc.second_payer_note = (
                        f" {name} may have worked on this message already, so no other credits take it."
                    )
            self._hold_limit(exc)
            shown = _room_limit(exc, log.get("plane"))
            status = self._wire_status(_status_for(shown), shown)
            if status == 499 and self._held_writer:
                fields["outcome"] = "client_disconnected"
            self._log_generation(log, started, status=status, error_code=exc.code, **fields)
            if attempts := log.get("_attempts"):
                headers = {**(headers or {}), **hedge.queue_headers(attempts[-1][1])}
            self._send_classified_error(shown, headers)

        def _codex_refusal(self, code, cause=None, headers=None, *, empty_response=None):
            """A Codex limit in its one form, from the windows that the service shows now."""
            snapshot = None
            try:
                with ask_once(), request_deadline(time.monotonic() + CODEX_WINDOWS_S):
                    shares.require_usage_read(self._codex_profile)
                    snapshot = self._codex_quota.after_refusal()
            except (BridgeError, OSError, ValueError):
                pass  # The message says that the windows could not be read.
            pooled = self._codex_route()
            code, message, fields = quota_cache.codex_limit(
                snapshot, code, retry_after=getattr(cause, "retry_after", None), pool=pooled
            )
            due = fields["retry_after"]
            if self._turn_exclusions:
                self._incompatible_homes = self._turn_exclusions()
            if self._codex_member:
                recorded = codex_limits.remember(self._codex_member, fields["reset_at"], retry_at=due)
                if recorded:
                    if pooled and self._limit_request and not self._portable_worker(self._limit_request[0]):
                        self._pinned_home = self._codex_member
                    due = self._pool_retry(recorded) if pooled else recorded
                    due = due or codex_limits._stamp(time.time())
                    if due != fields["retry_after"]:
                        fields.update(machine_rules.limit_times(dict(retry_at=due)))
                        fields["retry_after"] = due
            if pooled:
                message += f" Retry at {due}." if due else " Check the windows with dot_bridge quota."
            if (
                empty_response
                and due
                and self._codex_route()
                and not getattr(cause, "details", {}).get("unkeyed_submission")
            ):
                # A confirmed quota rejection before any output. The existing receipt and
                # portability checks still decide whether this request can continue.
                self._hold_limit(codex_limits.refusal(dict(retry_after=due)), response_id=empty_response, admitted=True)
            if headers is not None and due:
                left = dt.datetime.fromisoformat(due).timestamp() - time.time()
                headers["Retry-After"] = str(max(1, math.ceil(left)))
            return code, message, fields

        def _turn_failure(self, ex, code, message, headers):
            if code in _CODEX_QUOTA_CODES and self._codex_quota is not None:
                return self._codex_refusal(
                    code,
                    getattr(ex.handle, "upstream_error", None),
                    headers,
                    empty_response=None if ex._output_seen else ex.response_id,
                )
            return code, *_worker_failure(ex, code, message, headers, pooled=bool(state.dot_pool))

        def _send_classified_error(
            self, exc: BridgeError, headers: dict[str, str] | None = None, *, empty_response=None
        ) -> None:
            if (
                exc.code in _CODEX_QUOTA_CODES
                and not isinstance(exc, codex_limits.RecordedLimit)
                and self._codex_quota is not None
                and (not self._held_writer or empty_response)
            ):
                headers = dict(headers or {})
                code, message, fields = self._codex_refusal(exc.code, exc, headers, empty_response=empty_response)
                if self._held_writer:
                    self._write_held_error(BridgeError(message, code=code), fields)
                    return
                self._send_error(
                    429,
                    message,
                    err_type="rate_limit_error",
                    err_code=code,
                    extra_headers=headers,
                    retryable=False,
                    limit_fields=fields,
                )
                return
            self._pool_error = exc
            if exc.code == PolicyRefusal.code:
                if self._refusals and not getattr(exc, "replayed", False):
                    self._refusals.remember()
                if self._live:
                    self._live.refuse(exc, headers)
            if self._stream_started and (
                self._limit or state.dot_pool or exc.code == PolicyRefusal.code and self._held_writer
            ):
                self._write_held_error(exc)
                return
            if self._held_writer is not None:
                if not isinstance(exc, _GenerationCancelled):
                    status = _status_for(exc)
                    error = {
                        "message": redact_text(str(exc)),
                        "code": exc.code,
                        "status": status,
                        "retryable": status == 503,
                    }
                    if delay := getattr(exc, "retry_after", None):
                        error["reconcile_after"] = delay
                    self._write_sse(json.dumps({"type": "error", "error": error}), event="error")
                return
            extra = dict(headers or {})
            if exc.details.get("instructions") in ("not_delivered", "unconfirmed"):
                extra["x-dot-bridge-instructions"] = exc.details["instructions"]
            retry_after = getattr(exc, "retry_after", None)
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                extra["Retry-After"] = str(max(1, math.ceil(retry_after)))
            status = _status_for(exc)
            if exc.code == PolicyRefusal.code:
                self._send_error(
                    400, str(exc), err_code=exc.code, limit_fields={"retryable": False}, extra_headers=extra
                )
            elif exc.code in _WORKER_QUOTA_CODES:
                fields = _limit_fields(exc, extra)
                self._send_error(
                    400,
                    _quota_message(fields),
                    err_code=dot_limits.WORKER,
                    limit_fields=fields,
                    extra_headers=extra,
                    retryable=False,
                )
            elif status == 499:
                self._send_error(
                    499, str(exc), err_type="cancelled", err_code=exc.code, extra_headers=extra, retryable=False
                )
            elif status == 401:
                self._send_error(
                    401,
                    str(exc),
                    err_type="authentication_error",
                    err_code=exc.code,
                    extra_headers={**extra, "WWW-Authenticate": "Bearer"},
                    retryable=False,
                )
            elif status == 403:
                self._send_error(
                    403, str(exc), err_type="permission_error", err_code=exc.code, extra_headers=extra, retryable=False
                )
            elif permanent_client_status(status):
                self._send_error(
                    status,
                    str(exc),
                    err_type="not_found_error" if status == 404 else "invalid_request_error",
                    err_code=exc.code,
                    extra_headers=extra,
                    retryable=False,
                )
            elif isinstance(exc, gateway_share.ShareLimit):
                self._send_error(
                    429,
                    str(exc),
                    err_type="rate_limit_error",
                    err_code=exc.code,
                    extra_headers=extra,
                    limit_fields=exc.fields,
                    retryable=exc.retry_after is not None,
                )
            elif status == 429 and exc.code == dot_limits.DAILY:
                self._send_error(
                    429,
                    DAILY_TEXT,
                    err_type="rate_limit_error",
                    err_code=exc.code,
                    extra_headers=extra,
                    retryable=False,
                    limit_fields={"source": "server_notice"},
                )
            elif status == 429 and (isinstance(exc, UsageLimitExceededError) or exc.code in _CODEX_QUOTA_CODES):
                self._send_error(
                    429,
                    str(exc),
                    err_type="rate_limit_error",
                    err_code=exc.code,
                    extra_headers=extra or None,
                    limit_fields=machine_rules.limit_times(dict(retry_at=exc.retry_at))
                    if isinstance(exc, codex_limits.RecordedLimit)
                    else None,
                    retryable=False,
                )
            elif status == 429:
                extra.setdefault("Retry-After", "2")
                self._send_error(
                    429, str(exc), err_type="rate_limit_error", err_code=exc.code, extra_headers=extra, retryable=True
                )
            elif status == 503:
                if exc.code in ("rate_limit_exceeded", "upstream_unavailable"):
                    extra.setdefault("Retry-After", "2")
                fields = {}
                if exc.reason == "same_request_running" and exc.details.get("turn_state") == "in_progress":
                    fields.update(turn_state="in_progress", running_since=exc.details["running_since"])
                if exc.details.get("reconcile_after"):
                    fields["reconcile_after"] = exc.details["reconcile_after"]
                if exc.reason == "recovery_wait_expired" and (action := exc.details.get("operator_action")):
                    fields["operator_action"] = action
                self._send_error(
                    503,
                    str(exc),
                    limit_fields=fields,
                    err_type="server_overloaded",
                    err_code=exc.code,
                    extra_headers=extra or None,
                    retryable=True,
                )
            else:
                self._send_error(
                    status,
                    str(exc),
                    err_type="timeout_error" if status in (408, 504) else "api_error",
                    err_code=exc.code,
                    extra_headers=extra or None,
                    retryable=True,
                )

        def _send_empty(self, status: int) -> None:
            self.send_response(status)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Request-Id", self._request_id())
            self.end_headers()

        def _start_sse(self, extra_headers: dict[str, str] | None = None) -> None:
            if self._stream_started and (self._limit or state.dot_pool):
                # The previous attempt opened this stream. New readers need its first events too.
                if self._live:
                    self._live.start(extra_headers)
                    for kind, data in self._held_writer.opening if self._held_writer else ():
                        self._live.append(kind, data)
                return
            self._stream_started = True
            self._last_frame = time.monotonic()
            if self._live:
                self._live.start(extra_headers)
            self.request.settimeout(replay.STREAM_WRITE_S if self._live else SSE_SOCKET_TIMEOUT)
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            if self._model_alias:
                self.send_header("x-dot-bridge-model-alias", self._model_alias)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Request-Id", self._request_id())
            for key, value in (extra_headers or {}).items():
                self.send_header(key, safe_header_value(value, name=key))
            self.end_headers()
            if self._answer_wire:
                self.server.streams[self.connection] = self

        def end_for_stop(self, end):
            """Write the last event in place of a handler that has not seen the stop. It can write nothing after it."""
            # A frame that does not go out holds the lock. Nothing can follow a part of it.
            if not self._sse_write_lock.acquire(timeout=max(0, min(0.2, end - time.monotonic()))):
                return
            try:
                if self._answer_over or self._write_failed or (self._live and self._live.owner_gone):
                    return
                self._answer_over = True
                error = _gateway_stops()
                if self._answer_wire == "messages":
                    body = anthropic.error_response(self._wire_status(_status_for(error), error), str(error))
                    body["error"]["code"] = error.code
                    event, data = "error", json.dumps(body)
                elif self._answer_wire == "responses":
                    event, data = replay.failed_response(
                        self._first_event[1], self._last_event[1], {"message": str(error), "code": error.code}
                    )
                else:
                    event, data = (
                        "error",
                        json.dumps({"type": "error", "error": {"message": str(error), "code": error.code}}),
                    )
                self.connection.settimeout(0.2)
                self.connection.sendall(f"event: {event}\ndata: {data}\n\n".encode())
            except OSError:
                self._write_failed = True
            finally:
                self._sse_write_lock.release()

        def _write_sse(self, data: str, *, event: str | None = None) -> None:
            self._last_frame = time.monotonic()
            if self._live:
                self._live.append(event, data)
                if self._live.owner_gone:
                    return
            chunks = []
            if event:
                chunks.append(f"event: {event}\n")
            for line in data.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                chunks.append(f"data: {line}\n")
            chunks.append("\n")
            self._write_frame("".join(chunks).encode("utf-8"), (event, data), last=replay.ends_answer(event, data))

        def _write_frame(self, raw: bytes, written=None, *, last=False) -> None:
            try:
                with self._sse_write_lock:
                    if self._answer_over and self._answer_wire and self.server.closing.is_set():
                        raise ConnectionAbortedError
                    # SocketWriter uses sendall, whose timeout covers the entire
                    # frame. Give a slow reader a fresh budget as it makes progress.
                    if getattr(self, "_stream_started", False) and (self._live or hasattr(self, "_joined_status")):
                        pending = memoryview(raw)
                        while pending:
                            # Windows takes a whole large frame at once and then says nothing until all of it
                            # has left. A small piece shows the progress of a slow reader there too.
                            sent = self.connection.send(pending[: 1 << 16])
                            if not sent:
                                raise ConnectionAbortedError
                            pending = pending[sent:]
                    else:
                        self.wfile.write(raw)
                    self.wfile.flush()
                    if written:
                        self._last_event = written
                        if written[0] == "response.created":
                            self._first_event = written
                    self._answer_over = self._answer_over or last
            except OSError:
                self._write_failed = True
                if self._live is None:
                    raise
                self._live.owner_gone = True
                # Part of a frame may be out, so no event can follow. A client that still reads must see the end
                # now and not when the turn is over: its repeat joins the turn.
                with suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)

        def _write_sse_comment(self, comment: str = "keep-alive") -> None:
            if not self._live or not self._live.owner_gone:
                self._write_frame(f": {comment}\n\n".encode())

        def _start_sse_keepalive(
            self,
            *,
            first_delta_ev: threading.Event,
            done_ev: threading.Event,
            cancel_ev: threading.Event,
            heartbeat,
        ) -> threading.Thread | None:
            interval = min(float(state.config.sse_keepalive_seconds), replay.HEARTBEAT_S)
            if interval <= 0:
                return None

            def _ka_loop() -> None:
                while not done_ev.is_set() and not first_delta_ev.is_set() and not cancel_ev.is_set():
                    if done_ev.wait(timeout=interval):
                        return
                    if first_delta_ev.is_set() or cancel_ev.is_set():
                        return
                    try:
                        heartbeat()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        cancel_ev.set()
                        return

            t = threading.Thread(target=_ka_loop, name="dot-bridge-sse-ka", daemon=True)
            t.start()
            return t

        def _check_security_headers(self, *, challenge: bool = False) -> bool:
            self._req_id_cached = None  # Fresh request id for each request on keep-alive connections.
            client_ip = str(self.client_address[0]) if self.client_address else "unknown"
            ip_ok, ip_retry = (True, 0) if challenge else state.preauth_limiter.allow(f"ip:{client_ip}")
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

        def _signed_in_principal(self, digest: str) -> TokenPrincipal | None:
            # Only the local provider may use the account credential. Never select a
            # mapped principal or reuse a cached credential after logout or rotation.
            if config.host not in LOOPBACK_HOSTS or len(config.principals) != 1 or config.principals[0].profile:
                return None
            from .auth import load_auth_file
            from .desktop import backend_state

            home = state.dispatcher.profile_ctx.codex_home
            profile = backend_state(home, read_home_config(home))
            if profile["auth_mode"] != "signed_in" or profile["own_token"]:
                return None
            port = self.server.server_port
            if profile["base_url"] not in (f"http://127.0.0.1:{port}/v1", f"http://localhost:{port}/v1"):
                return None
            try:
                current = load_auth_file(home)
                if current.claims.is_expired(skew_seconds=0):
                    return None
            except (BridgeError, OSError, ValueError):
                return None
            return config.principals[0] if hmac.compare_digest(digest, hash_token(current.access_token)) else None

        def _messages_path(self):
            return self._route in (_Route.MESSAGES, _Route.COUNT)

        def _authenticate(self, *, defer_rate: bool = False) -> TokenPrincipal | None:
            self._picture_scope = None
            protected = self._route != _Route.OTHER
            if not protected and not state.config.principals and state.config.allow_unauthenticated_loopback:
                principal = TokenPrincipal(principal_id="loopback-anon", token_sha256="", profile=None)
                return principal if defer_rate or self._rate_allowed(principal) else None

            auth, keys = messages_auth_headers(self.headers, messages=self._messages_path())
            if len(auth) + len(keys) > 1:
                self._send_error(
                    401,
                    "Provide exactly one authentication header.",
                    err_type="authentication_error",
                    err_code="invalid_bearer_token",
                )
                return None
            auth_hdr = auth[0] if auth else ("Bearer " + keys[0] if keys and protected else "")
            if not auth_hdr.startswith("Bearer "):
                self._send_error(
                    401,
                    "Missing or invalid Bearer header. Configure your client to send its gateway token.",
                    err_type="authentication_error",
                    err_code="missing_bearer_token",
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return None
            raw_token = auth_hdr[7:].strip()
            if not raw_token:
                self._send_error(
                    401,
                    "The Bearer header is empty. Configure your client to send its gateway token.",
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
                matched = self._signed_in_principal(candidate_digest)
            if matched is None:
                self._send_error(
                    401,
                    "The gateway rejected this token. Ask the gateway operator for your current client token.",
                    err_type="authentication_error",
                    err_code="invalid_bearer_token",
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return None
            # A filename equal to any configured bearer must never put that credential in the log.
            if gateway_share.valid_name(matched.client_name) and hash_token(matched.client_name) not in principals:
                gateway_share.request_client.set(matched.client_name)
            self._picture_scope = candidate_digest
            return matched if defer_rate or self._rate_allowed(matched) else None

        def _rate_allowed(self, principal: TokenPrincipal) -> bool:
            allowed, retry_after = state.limiter.allow(principal.principal_id)
            if not allowed:
                if principal.profile:
                    from .profiles import _index_profiles

                    target = _index_profiles(state.dispatcher.profile_ctx.discovered).get(principal.profile.casefold())
                    if target:
                        self._client_home = target.codex_home
                self._rate_error(retry_after)
            return allowed

        def _rate_error(self, retry_after: int) -> None:
            self._send_error(
                429,
                "Rate limit exceeded",
                err_type="rate_limit_error",
                err_code="rate_limit_exceeded",
                extra_headers={"Retry-After": str(retry_after)},
                retryable=True,
            )

        @staticmethod
        def _resolve_principal_profile(principal: TokenPrincipal) -> ProfileContext:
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

        def _read_body(self, cap: int) -> tuple[bool, Any]:
            if self.headers.get("Transfer-Encoding") is not None:
                self._send_error(
                    400,
                    "Transfer-Encoding is not supported; send Content-Length",
                    err_code="unsupported_transfer_encoding",
                )
                return False, None
            length = self._content_length()
            if length is None:
                self._send_error(411, "Valid Content-Length header is required", err_code="length_required")
                return False, None
            if length > cap:
                self._send_error(
                    413,
                    f"Request body exceeds {cap} bytes",
                    err_code="payload_too_large",
                )
                return False, None
            try:
                raw = self.rfile.read(length) if length > 0 else b""
                self._body_consumed = True
            except TimeoutError:
                self._send_error(
                    408,
                    "Timed out reading request body",
                    err_type="timeout_error",
                    err_code="request_timeout",
                    retryable=True,
                )
                return False, None
            if len(raw) != length:
                self._send_error(400, "Incomplete request body", err_code="incomplete_body")
                return False, None
            content_encoding = (self.headers.get("Content-Encoding") or "").strip()
            if content_encoding and content_encoding.lower() != "identity":
                try:
                    raw = _decompress_body_bounded(raw, content_encoding, cap)
                except ValidationError as exc:
                    status = 413 if "exceeds" in str(exc) else 415
                    self._send_error(
                        status,
                        str(exc),
                        err_code="payload_too_large" if status == 413 else "unsupported_content_encoding",
                    )
                    return False, None
                except (zlib.error, gzip.BadGzipFile, OSError) as exc:
                    self._send_error(400, f"Invalid compressed body: {exc}", err_code="invalid_compressed_body")
                    return False, None
            self._last_body_bytes = len(raw)
            return True, raw

        def _read_json_body(self):
            ok, raw = self._read_body(state.config.max_body_bytes)
            if not ok:
                return False, None
            try:
                body = json.loads(raw.decode("utf-8"))
                if self._local_wire and isinstance(body, dict):
                    model = body.get("model")
                    if isinstance(model, str):
                        self._requested_model = model
                return True, body
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_error(400, f"Invalid JSON body: {exc}", err_code="invalid_json")
                return False, None

        def _server_busy(self) -> None:
            self._send_error(
                503,
                "Server busy: too many concurrent requests",
                err_type="server_overloaded",
                err_code="server_busy",
                extra_headers={"Retry-After": "1"},
                retryable=True,
            )

        def _with_concurrency_guard(self, fn: Any, *, challenge: bool = False) -> None:
            if self.server.closing.is_set():
                self.close_connection = True
                return
            if not instance or self._path in ("/healthz", "/readyz"):
                self._dispatch_limited(fn, challenge)
                return
            # Include body reads, cancellation, streaming writes and dispatcher cleanup.
            with activity.request() as admitted:
                if admitted:
                    self._dispatch_limited(fn, challenge)
                else:
                    self._server_busy()

        def _dispatch_limited(self, fn: Any, challenge: bool) -> None:
            slot = state.health_slot if challenge else state.concurrency_sem
            if self._local_wire and self._route != _Route.COUNT:
                slot = generation_slots
            if not slot.acquire(timeout=HEALTH_SLOT_WAIT_S if challenge else 0):
                # HTTP already supplies a thread per connection. Reserve one bounded
                # control slot so active requests can still be cancelled at capacity. Its holder can be a
                # refused request that has its answer already. A cancellation is not sent again: wait for the slot.
                control = self.command == "POST" and self._path == "/mcp"
                if control and state.cancel_slot.acquire(timeout=CANCEL_SLOT_WAIT_S):
                    self._slot = state.cancel_slot
                    try:
                        self._do_post_inner(cancel_only=True)
                    finally:
                        self._release_slots()
                    return
                self._server_busy()
                return
            self._slot = slot
            try:
                product = self.headers.get("User-Agent", "").partition(" ")[0].partition("/")[0]
                with analytics.client_context(product):
                    fn()
            except (OSError, limit_wait.Held):
                raise
            except Exception as exc:  # noqa: BLE001 - without this the client would see a connection that just ends
                self._failed_here(exc)
            finally:
                self._release_slots()

        def _failed_here(self, exc):
            """A fault of the gateway itself. The client gets an answer in words, and the log the place."""
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            place = f"{Path(frame.filename).name}:{frame.lineno}"
            logging.getLogger(__name__).error("request failed in the gateway: %s at %s", type(exc).__name__, place)
            self.close_connection = True
            text = "The gateway could not finish this request. Send the same request again."
            if not self._answered:
                self._send_error(500, text, err_type="server_error", err_code="internal_error")
            elif self._limit and self._held_writer:
                self._write_held_error(BridgeError(text, code="internal_error"))

        def _release_slots(self) -> None:
            if self._producer:
                state.concurrency_sem.release()
                self._producer = False
            if self._slot:
                self._slot.release()
                self._slot = None

        def _admit_producer(self, wire):
            if self._producer or self._route == _Route.COUNT:
                return True
            self._producer = state.concurrency_sem.acquire(False)
            if not self._producer:
                self._local_wire = wire
                self._server_busy()
            return self._producer

        def parse_request(self) -> bool:
            self._order = ()
            self._messages = None
            self._pool_error = None
            self._rpc = None
            self._output_items = None
            self._codex_quota = self._codex_member = None
            self._responses_wire = False
            self._artifact_account = None
            self._stream_started = False
            self._held_writer = None
            self._held_encoder = None
            self._started = time.monotonic()
            self._access_path = None
            self._local_wire = None
            self._requested_model = None
            self._producer = False
            self._client_home = None
            self._refusals = None
            self._limit = self._limit_request = self._queue = None
            self._holding = self._message_started = self._answered = False
            self._opened = None
            self._answer_wire = None
            self._answer_over = False
            self._first_event = self._last_event = None, ""
            self._body_consumed = False
            self._req_id_cached = None
            self._model_alias = None
            self._last_body_bytes = 0
            self._route = _Route.OTHER
            if not super().parse_request():
                return False
            # BaseHTTPRequestHandler collapses leading slashes. Validate the original target.
            target = self.requestline.split()[1]
            if not target.startswith("/") or target.startswith("//") or "#" in target or target != self.path:
                self._send_error(400, "Expected an origin-form request target without a fragment.")
                return False
            path = self._path = target.partition("?")[0]
            self._route = _Route.classify(path)
            if self.command == "POST":
                self._local_wire = {
                    _Route.MESSAGES.value: "messages",
                    _Route.COUNT.value: "messages",
                    "/v1/responses": "responses",
                    "/v1/chat/completions": "chat",
                }.get(path)
            if not path.startswith(desktop_proxy.PREFIX):
                if path in (
                    "/mcp",
                    "/healthz",
                    "/readyz",
                    "/v1/analytics",
                    "/v1/quota",
                    "/v1/projects",
                    "/v1/projects/fanout",
                ):
                    self._access_path = path
                elif path.startswith("/v1/projects/"):
                    self._access_path = "/v1/projects/{id}"
                return True
            # Dispatch before BaseHTTPRequestHandler looks for do_METHOD, including PATCH,
            # DELETE and future Desktop verbs. Never enter the provider auth path here.
            self.close_connection = True
            if not self._check_security_headers():
                return False
            if not desktop_base or not desktop_enabled():
                self._send_error(404, "Desktop API passthrough disabled", err_code="route_not_found")
                return False
            self._with_concurrency_guard(
                lambda: desktop_proxy.forward(
                    self,
                    desktop_base,
                    lambda: state.usage_payload(dispatcher.profile_ctx.codex_home),
                    state.emit_access_log,
                )
            )
            return False

        def do_GET(self) -> None:
            challenge = bool(
                self.path == "/healthz"
                and self.client_address[0] in LOOPBACK_HOSTS
                and len(config.principals) == 1
                and re.fullmatch("[0-9a-f]{64}", self.headers.get("X-Bridge-Challenge", ""))
            )
            self._with_concurrency_guard(lambda: self._do_get_inner(challenge), challenge=challenge)

        def _parse_query(self) -> dict[str, str]:
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            return {k: v[-1] for k, v in qs.items() if v}

        @staticmethod
        def _query_bool(query: dict[str, str], key: str) -> bool:
            return query.get(key, "").strip().lower() in ("1", "true", "yes", "on")

        def _do_get_inner(self, challenge: bool) -> None:
            if not self._check_security_headers(challenge=challenge):
                return
            path = self._path
            if path == TEMPLATES["health"]:
                health: dict[str, Any] = {"status": "ok"}
                if self.client_address[0] in LOOPBACK_HOSTS:
                    from .gateway import STARTED_AT

                    health.update(version=__version__, started_at=STARTED_AT)
                    if orders and not instance:
                        health["credit_order"] = run_policy.snapshot()
                if instance:
                    health["instance"] = instance
                if instance:
                    health["crash_count"] = activity.snapshot()["crash_count"]
                elif self.client_address[0] in LOOPBACK_HOSTS and (waits := state.limit_waits.snapshot()):
                    # `serve` has no activity report. Requests that wait for hours must not be invisible there.
                    health["limit_wait"] = waits
                if pool_config and self.client_address[0] in LOOPBACK_HOSTS:
                    from .profiles import signed_out

                    members = enumerate(pool_config.members, 1)
                    if missing := [n for n, m in members if signed_out(m.profile.codex_home)]:
                        health["signed_out_members"] = missing
                if opened := circuits(dispatcher.profile_ctx.codex_home):
                    health["upstream_circuits"] = opened
                nonce = self.headers.get("X-Bridge-Challenge", "")
                if re.fullmatch("[0-9a-f]{64}", nonce) and len(config.principals) == 1:
                    key = bytes.fromhex(config.principals[0].token_sha256)
                    health["proof"] = hmac.digest(key, f"health:{instance or ''}:{nonce}".encode(), "sha256").hex()
                    if challenge and instance:
                        from .runtime_env import desktop_refused
                        from .worker_plane import fork_waiters

                        stats = activity.snapshot()
                        if orders:
                            stats["credit_order"] = run_policy.snapshot()
                        home = dispatcher.profile_ctx.codex_home
                        if waits := fork_waiters(home / ".dot_bridge" / "workers"):
                            stats["fork_queue"] = waits
                        if waits := state.limit_waits.snapshot():
                            stats["limit_wait"] = waits
                        if rejected := desktop_refused(home):
                            stats["refused_desktop_version"] = rejected
                        health["activity"] = stats
                        health["activity_proof"] = activity_proof(key, instance, nonce, stats)
                if not challenge and desktop_enabled():
                    health["usage_passthrough"] = True
                    health["dot_limited"] = False
                self._send_json(200, health)
                return
            if path == TEMPLATES["probe"]:
                principal = self._authenticate()
                if principal is None:
                    return
                # Progress streams belong to POST responses. A 404 here tells rmcp
                # to discard the session, even on its very first stream probe.
                session = self.headers.get("Mcp-Session-Id")
                if session:
                    scope = json.dumps([principal.principal_id, session])
                    with state.mcp_lock:
                        known = scope in state.mcp_clients and not state._expired(scope)
                    if not known:
                        self._send_error(
                            404,
                            "Unknown MCP session. Send initialize again without the Mcp-Session-Id header.",
                            err_code="session_not_found",
                        )
                        return
                self._send_error(
                    405,
                    "Use POST for MCP requests and progress",
                    err_code="method_not_allowed",
                    extra_headers={"Allow": "POST, DELETE"},
                )
                return
            if path.startswith("/v1/files/"):
                if principal := self._authenticate():
                    self._handle_files(principal)
                return
            if state.dot_pool and path.startswith("/v1/projects"):
                if self._authenticate():
                    self._send_error(403, "Project routing is disabled in pools.")
                return
            project = TEMPLATES["_handle_v1_project_status"]
            prefix = project.split("{")[0]
            pid = urllib.parse.unquote(path.removeprefix(prefix)).strip("/") if path.startswith(prefix) else ""
            handler = DISPATCH.get(("GET", project if pid and "/" not in pid else path))
            if not handler or (handler == "_handle_v1_project_status" and (not pid or "/" in pid)):
                self._access_path = "unknown"
                self._send_error(
                    404,
                    f"Unknown route: {path}. Use GET /healthz to check this gateway.",
                    err_type="not_found_error",
                    err_code="route_not_found",
                )
                return
            principal = self._authenticate()
            if principal is None:
                return
            if pid:
                getattr(self, handler)(principal, pid)
            elif handler in ("_handle_v1_projects_list", "_handle_v1_codex_usage"):
                getattr(self, handler)(principal)
            else:
                query = self._parse_query()
                if path.endswith("/all"):
                    query["include_hidden"] = "true"
                getattr(self, handler)(principal, query)

        def do_DELETE(self) -> None:
            self._with_concurrency_guard(self._delete_session)

        def _delete_session(self) -> None:
            self.close_connection = True
            if not self._check_security_headers():
                return
            principal = self._authenticate()
            if principal is None:
                return
            if self._route == _Route.FILES:
                self._handle_files(principal)
                return
            session = self.headers.get("Mcp-Session-Id")
            scope = json.dumps([principal.principal_id, session])
            if self._path != TEMPLATES["_delete_session"] or not session or not state.end_session(scope):
                self._send_error(
                    404,
                    "Unknown MCP session. Send initialize again without the Mcp-Session-Id header.",
                    err_code="session_not_found",
                )
                return
            self._send_empty(202)

        def do_POST(self) -> None:
            self._with_concurrency_guard(self._do_post_inner)

        def _do_post_inner(self, *, cancel_only: bool = False) -> None:
            if not self._check_security_headers():
                return
            path = self._path
            handler = DISPATCH.get(("POST", self._route.value if self._messages_path() else path))
            principal = self._authenticate(defer_rate=handler == "_handle_mcp")
            if principal is None:
                return
            if state.dot_pool and path.startswith("/v1/projects"):
                self._send_error(403, "Project routing is disabled in pools.")
                return
            if handler == "_handle_mcp":
                self._handle_mcp(principal, cancel_only=cancel_only)
                return
            if handler and handler != "_handle_v1_project_turn":
                getattr(self, handler)(principal)
                return
            prefix, suffix = TEMPLATES["_handle_v1_project_turn"].split("{id}")
            if path.startswith(prefix) and path.endswith(suffix):
                pid = urllib.parse.unquote(path[len(prefix) : -len(suffix)].strip("/"))
                if pid and "/" not in pid:
                    self._handle_v1_project_turn(principal, pid)
                    return
            self._access_path = "unknown"
            self._send_error(
                404,
                f"Unknown route: {path}. Use GET /healthz to check this gateway.",
                err_type="not_found_error",
                err_code="route_not_found",
            )

        def _check_pool(self, principal, body):
            if not state.dot_pool:
                return
            if principal.profile or principal.principal_id not in state.dot_pool.config.principals:
                raise ProfileIsolationError(
                    "Your gateway token has no access to this pool. Ask the gateway operator to check your pool grant."
                )
            pool.check_pool_request(self.headers, body)
            if "room_attachments" in body:
                raise ProfileIsolationError("Room transfers are unavailable in pools.")

        def _file_scope(self, principal, file_id=None):
            pctx = self._resolve_principal_profile(principal)
            if not principal.token_sha256:
                raise MediaError("Authentication required.", code="file_auth_required", status_code=401)
            if state.dot_pool:
                members = state.dot_pool.config.members
                account = (
                    state.files.account_for(principal.principal_id, file_id)
                    if file_id is not None
                    else members[0].account
                )
                member = next((m for m in members if m.account == account), None)
                if not member or self._artifact_account not in (None, account):
                    raise ProfileIsolationError("Files must share one pool member.")
                self._artifact_account = account
                pctx = member.profile
            bundle = state.dispatcher._get_clients(pctx)
            identity = _account_id(bundle, member if state.dot_pool else None)
            if state.dot_pool:
                member.verify_account(identity)
            digest = hash_token(identity.strip().casefold())
            if self._artifact_account not in (None, digest):
                raise ProfileIsolationError("File account changed during the request.")
            self._artifact_account = digest
            return state.files.scope(principal.principal_id, digest)

        def _handle_files(self, principal):
            path = self._path
            body = b""
            try:
                self._check_pool(principal, {})
                if self.command == "POST":
                    ok, body = self._read_body(min(artifacts.MAX_UPLOAD_BYTES, state.config.max_body_bytes))
                    if not ok:
                        return
                file_id = path.split("/")[3] if path.startswith("/v1/files/") else None
                scope = self._file_scope(principal, file_id)
                status, mime, data = artifacts.handle_files(
                    scope, self.command, path, content_type=self.headers.get("Content-Type", ""), body=body
                )
            except BridgeError as exc:
                self._send_bridge_error(exc)
                return
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if path.endswith("/content"):
                self.send_header("Content-Disposition", "attachment")
            self.end_headers()
            self.wfile.write(data)

        def _input_files(self, principal):
            handler = self

            class Inputs:
                def resolve(self, key):
                    return handler._file_scope(principal, key).resolve(key)

                def get(self, key, *, purpose):
                    return handler._file_scope(principal, key).get(key, purpose=purpose)

            return Inputs() if principal.token_sha256 else None

        def _log_local(self, status, error_code=None):
            self._log_generation(
                {
                    "method": "POST",
                    "path": self._path,
                    "wire": self._local_wire,
                    "body_bytes": self._last_body_bytes,
                    "_home": self._client_home,
                },
                self._started,
                route="local",
                status=status,
                error_code=error_code,
                model=self._requested_model,
                **(self._rpc or {}),
            )

        def _send_count(self, log, started):
            payload = self._messages.count_tokens()
            self._log_generation(log, started, status=200)
            headers = {"x-dot-bridge-effective-model": log["model"]} if log["plane"] != "room" else {}
            self._send_json(200, payload, headers)

        def _handle_messages(self, principal):
            ok, body = self._read_json_body()
            if not ok:
                return
            try:
                if not isinstance(body, dict):
                    raise ValidationError("Expected a Messages object.")
                self._check_pool(principal, body)
                count = self._route == _Route.COUNT
                files = self._input_files(principal)
                request = anthropic.parse_messages(
                    body,
                    self.headers,
                    principal_id=principal.principal_id,
                    count_only=count,
                    files=files,
                    cache_scope=self._picture_scope,
                    max_history_bytes=state.config.max_body_bytes,
                )
            except BridgeError as exc:
                self._send_bridge_error(exc)
                return
            self._messages = request
            self._serve_generation(principal, request.body, wire="messages")

        def _handle_mcp(self, principal: TokenPrincipal, *, cancel_only: bool = False) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            message = body if isinstance(body, dict) else {}
            cancellation = (
                isinstance(state.dispatcher, McpDispatcher)
                and "id" not in message
                and message.get("method") == "notifications/cancelled"
                and message.get("jsonrpc") in (None, "2.0")
                and isinstance(message.get("params"), dict)
                and type(message["params"].get("requestId")) in (int, str)
            )
            if cancel_only and not cancellation:
                self._server_busy()
                return
            if not cancellation and not self._rate_allowed(principal):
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
            params = message.get("params")
            params = params if isinstance(params, dict) else {}
            meta = params.get("_meta")
            refused = "id" in message and bool(refusal(message))  # handle_message says why. No session begins with it.
            initialize = (
                message.get("method") == "initialize"
                and "id" in message
                and message.get("jsonrpc") in (None, "2.0")
                and isinstance(message.get("params", {}), dict)
                and not refused
            )
            supplied = self.headers.get("Mcp-Session-Id")
            session = supplied or ""
            headers = {}
            identity = None
            if initialize and supplied is None:
                session = secrets.token_hex(24)
                identity = client_identity(params.get("clientInfo"))
            elif supplied is None and self._mcp_connection and self._mcp_connection[0] == principal.principal_id:
                # Compatibility with clients using only the initializing connection.
                session = self._mcp_connection[1]
            scope = json.dumps([principal.principal_id, session])
            if cancellation:
                if supplied is not None:
                    with state.mcp_lock:
                        known = scope in state.mcp_clients and not state._expired(scope)
                    if not known:
                        if self._rate_allowed(principal):
                            self._send_error(
                                404,
                                "Unknown MCP session. Send initialize again without the Mcp-Session-Id header.",
                                err_code="session_not_found",
                            )
                        return
                # Charge and signal under the dispatcher's ID lock. Never retry a
                # lookup after a call ends and the client reuses its numeric ID.
                retry = state.dispatcher.cancel_request(
                    params["requestId"], scope, allowance=lambda: state.cancel_limiter.allow(principal.principal_id)
                )
                # The control operation has finished. A client receiving its reply
                # can immediately cancel another wait, even during response cleanup.
                if cancel_only:
                    self._release_slots()
                if retry:
                    self._rate_error(retry)
                    return
                if retry == 0 or self._rate_allowed(principal):
                    self._send_empty(202)
                return
            client = state.reserve_session(scope, identity, supplied is None and not session)
            if client is None:
                if identity is None:
                    self._send_error(
                        404,
                        "Unknown MCP session. Send initialize again without the Mcp-Session-Id header.",
                        err_code="session_not_found",
                    )
                else:
                    self._send_error(503, "All MCP sessions are busy", err_code="session_limit")
                return
            if initialize:
                headers["Mcp-Session-Id"] = session
                self._mcp_connection = (principal.principal_id, session)
            stream = (
                "id" in message
                and isinstance(meta, dict)
                and type(meta.get("progressToken")) in (str, int, float)
                and _accepts_sse(self.headers)
            )

            separators = (",", ":") if message.get("method") == "tools/list" else None

            def emit(event: dict[str, Any]) -> None:
                # Escape Unicode line separators as well as newlines for SSE framing.
                self._write_sse(json.dumps(event, ensure_ascii=True, separators=separators))

            try:
                if self.server.closing.is_set():
                    return
                if principal.client_name and message.get("method") == "tools/call":
                    try:
                        shares.admit([("client", principal.client_name)], hash_token("mcp:" + scope))
                    except BridgeError as exc:
                        self._send_bridge_error(exc)
                        return
                admitted = None
                if stream:
                    # A client can cancel as soon as it sees the response headers.
                    if (
                        message.get("method") == "tools/call"
                        and message.get("jsonrpc") in (None, "2.0")
                        and not refused
                    ):
                        try:
                            admitted = state.dispatcher.admit_tool(message["id"], params, scope)
                        except ValidationError as exc:
                            self._start_sse(headers)
                            emit(_rpc_error(message["id"], -32602, str(exc)))
                            return
                    try:
                        self._start_sse(headers)
                    except OSError:
                        if admitted is not None:
                            state.dispatcher.finish_tool(admitted)
                        raise
                with analytics.client_context(client[0]), wait_delivery() as delivered:
                    reply = state.dispatcher.handle_message(
                        body,
                        profile_override=pctx,
                        scope=scope,
                        http_client=client,
                        emit_notification=emit if stream else None,
                        admitted=admitted,
                    )
                    if reply is None:
                        self._send_empty(202)
                        return
                    if stream:
                        emit(reply)
                    else:
                        self._send_json(200, reply, headers, separators=separators)
                    self.wfile.flush()
                    if "result" in reply and delivers(reply["result"]):
                        delivered()
            except (OSError, UnicodeEncodeError):
                self.close_connection = True
                return
            finally:
                state.release_session(scope)

        def _handle_ready(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            from .doctor import readiness

            try:
                home = self._resolve_principal_profile(principal).codex_home
                snapshot = readiness(
                    home,
                    catalog_age=state.catalog.cache_age(home),
                    dot_limited=False,
                    codex_credits=state.config.allow_codex_credits,
                )
                if snapshot["ready"]:
                    self._send_json(200, snapshot)
                else:
                    # `dot_bridge doctor` runs on the computer of the gateway, and only there it can be repaired.
                    step = {"code": snapshot["reasons"][0], "next": {"command": "dot_bridge doctor"}}
                    self._send_json(503, {**snapshot, **step})
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_models(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            try:
                pctx = self._resolve_principal_profile(principal)
                if refusal := shares.paused(pctx.name, "both"):
                    raise refusal
                bundle = state.dispatcher._get_clients(pctx)
                now_ts = int(time.time())
                include_hidden = self._query_bool(query, "include_hidden")
                models_out: list[dict[str, Any]] = []
                worker_rows = []
                unified = discover_unified_models(
                    bundle.backend, bundle.asb, include_hidden=include_hidden, worker_rows=worker_rows
                )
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
                except BridgeError as exc:
                    sources = unified.get("sources", {})
                    if sources and not any(item["ok"] for item in sources.values()):
                        dot_status = getattr(exc, "status_code", None) or _status_for(exc)
                        failures = [*sources.values(), {"code": exc.code, "status_code": dot_status}]
                        cause = next(
                            (
                                f
                                for f in failures
                                if f["code"] in _ENVIRONMENT_FAILURE_STATUS
                                or f["code"] == AuthError.code
                                or f.get("status_code") in (401, 403, 429, 503, 504)
                            ),
                            failures[0],
                        )
                        status = _ENVIRONMENT_FAILURE_STATUS.get(cause["code"], cause.get("status_code"))
                        if cause["code"] == AuthError.code:
                            status = 401
                        if status not in (401, 403, 429, 503, 504):
                            status = 502
                        kind = {401: "authentication_error", 403: "permission_error", 429: "rate_limit_error"}
                        self._send_error(
                            status,
                            GATEWAY_SIGN_IN
                            if cause["code"] == "reauth_required"
                            else "All model discovery sources failed.",
                            err_type=kind.get(status, "api_error"),
                            err_code=cause["code"],
                            retryable=status in (429, 502, 503, 504),
                        )
                        return
                models_out, patterns = project_aliases(
                    pctx.codex_home,
                    models_out,
                    key="id",
                    builtin_rows=worker_rows,
                    preset=state.config.claude_aliases,
                    default=state.config.default_model,
                )
                models_out = filter_dot_tiers(models_out, state.config.force_plane or state.config.default_plane)
                models_out = refused_last(pctx.codex_home, models_out, lambda row: row.get("alias_of") or row["id"])
                for item in models_out:
                    if item.get("dot_bridge_alias"):
                        item.update(object="model", created=now_ts, owned_by="dot-bridge")
                payload = {"object": "list", "data": models_out}
                if patterns:
                    payload["alias_patterns"] = patterns
                self._send_json(200, payload)
                self._log_access(
                    {
                        "req_id": self._request_id(),
                        "method": "GET",
                        "path": "/v1/models",
                        "status": 200,
                        "models_count": len(models_out),
                    }
                )
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_codex_models(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            started = time.monotonic()
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                raw_cv = (query.get("client_version") or "").strip()
                client_ver = raw_cv if (raw_cv and _CLIENT_VERSION_RE.fullmatch(raw_cv)) else state.client_version()
                if raw_cv and _CLIENT_VERSION_RE.fullmatch(raw_cv):
                    with state.usage_lock:
                        state.seen_client_versions[principal.principal_id] = raw_cv
                rows, source = picker_rows(pctx, bundle, client_ver)
                if state.dot_pool and not rows:
                    # A pool home can have no catalog, and different members can offer different models.
                    member_catalogs = []
                    for member in state.dot_pool.config.members:
                        with suppress(BridgeError):
                            own = dispatcher._get_clients(member.profile)
                            offered, origin = picker_rows(member.profile, own, client_ver)
                            if offered:
                                member_catalogs.append(offered)
                                if len(member_catalogs) == 1 or source == "live":
                                    source = origin
                    rows = merged_rows(member_catalogs)
                patterns = {}
                models_out = state.advertise(
                    rows,
                    expose_hidden=self._query_bool(query, "include_hidden"),
                    home=pctx.codex_home,
                    alias_patterns=patterns,
                )
                payload = {"models": models_out}
                if patterns:
                    payload["alias_patterns"] = patterns
                self._send_json(200, payload, {"x-dot-bridge-catalog-source": source})
                self._log_access(
                    {
                        "req_id": self._request_id(),
                        "method": "GET",
                        "path": "/v1/codex/models",
                        "status": 200,
                        "wall_ms": int((time.monotonic() - started) * 1000),
                        "models_count": len(models_out),
                    }
                )
            except BridgeError as exc:
                exc = _for_client(exc)
                self._log_access(
                    {
                        "req_id": self._request_id(),
                        "method": "GET",
                        "path": "/v1/codex/models",
                        "status": _status_for(exc),
                        "wall_ms": int((time.monotonic() - started) * 1000),
                        "error_code": exc.code,
                    }
                )
                self._send_classified_error(exc)

        def _handle_v1_codex_usage(self, principal: TokenPrincipal) -> None:
            """usage_url for own-token Codex clients: Dot quota in the shape Codex decodes."""
            started = time.monotonic()
            try:
                pctx = self._resolve_principal_profile(principal)
                payload = state.usage_payload(pctx.codex_home)
            except BridgeError as exc:
                self._send_bridge_error(exc)
                return
            self._send_json(200, payload)
            self._log_access(
                {
                    "req_id": self._request_id(),
                    "method": "GET",
                    "path": "/v1/codex/usage",
                    "status": 200,
                    "wall_ms": int((time.monotonic() - started) * 1000),
                }
            )

        def _handle_v1_analytics(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                if self._query_bool(query, "include_history") or self._query_bool(query, "include_breakdown"):
                    shares.require_usage_read(pctx.name)
                res = bundle.ledger.summarize(
                    since=query.get("since"),
                    project=query.get("project"),
                    group_by=query.get("group_by"),
                    client=query.get("client"),
                    surface=query.get("surface"),
                )
                if query.get("group_by") == "client" and not (query.get("project") or query.get("surface")):
                    from .usage_report import reported_gateway_client_hours

                    res["gateway_client_hours"] = reported_gateway_client_hours(
                        dispatcher.profile_ctx.codex_home, query.get("since"), http=True
                    )
                # Strip local server filesystem path from remote HTTP responses.
                res.pop("ledger_path", None)
                res["dot"] = scoped_quota(dot_snapshot(pctx.codex_home))
                analytics.attach_usage_sources(
                    res,
                    bundle.backend,
                    history=self._query_bool(query, "include_history"),
                    breakdown=self._query_bool(query, "include_breakdown"),
                    prefix="server_",
                )
                self._send_json(200, res)
            except BridgeError as exc:
                self._send_bridge_error(exc)

        def _handle_v1_quota(self, principal: TokenPrincipal, query: dict[str, str]) -> None:
            try:
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                shares.require_usage_read(pctx.name)
                snap = bundle.quota.snapshot(
                    include_history=self._query_bool(query, "include_history"),
                    include_breakdown=self._query_bool(query, "include_breakdown"),
                    include_flags=self._query_bool(query, "include_flags"),
                )
                if "dot" in snap:
                    snap = dict(snap, dot=scoped_quota(snap["dot"]))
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

        def _admit_projects(self, principal, projects):
            if principal.client_name:
                keys = {
                    hash_token(json.dumps([principal.principal_id, "project", validate_project_id(pid)]))
                    for pid in projects
                }
                shares.admit_many([("client", principal.client_name)], keys)

        def _handle_v1_project_turn(self, principal: TokenPrincipal, project_id: str) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            if not isinstance(body, dict) or not str(body.get("prompt") or "").strip():
                self._send_error(400, "prompt is required", err_code="invalid_request_error")
                return
            try:
                pid = validate_project_id(project_id)
                if body.get("plane", "room") == "room":
                    check_dot_tier(body.get("service_tier"))
                if "project_id" in body:
                    raise ValidationError("Supply project_id in the URL only.")
                check(
                    {"project_id": pid, **body},
                    {**TASK, "properties": {**TASK["properties"], "allow_cross_profile": {"type": "boolean"}}},
                )
                pctx = self._resolve_principal_profile(principal)
                bundle = state.dispatcher._get_clients(pctx)
                cw_raw = body.get("context_window") if "context_window" in body else body.get("model_context_window")
                cw_val = parse_context_window_arg(cw_raw, field_name="context_window")
                timeout_val = clamp_timeout(body.get("timeout"))
                meta = parse_turn_metadata(self.headers.get("x-codex-turn-metadata"))
                turn_id = meta.get("turn_id")
                # REST project turns have no provider transcript. Use the same identity precedence.
                request = SimpleNamespace(
                    submission_key=None,
                    conv_id=meta.get("thread_id"),
                    turn_id=turn_id.strip() if isinstance(turn_id, str) else None,
                )
                identity = replay.request_identity(request, self.headers)
                key = None
                if identity:
                    scope = [principal.principal_id, _account_id(bundle), pid, identity, body]
                    key = "gw:" + hash_token(json.dumps(scope, sort_keys=True, separators=(",", ":")))
                self.server.check_admission()
                self._admit_projects(principal, [pid])
                res = shares.call(
                    pctx.name,
                    "project",
                    bundle.sessions.run,
                    pid,
                    str(body["prompt"]),
                    idempotency_key=key,
                    plane=str(body.get("plane") or "room"),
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
                check(body.get("allow_cross_profile", False), {"type": "boolean"}, "allow_cross_profile")
                mw_raw = body.get("max_workers")
                mw_val = parse_optional_int(mw_raw, field_name="max_workers") if mw_raw is not None else 6
                if mw_val is None or mw_val < 1:
                    raise ValidationError("max_workers must be a positive integer.")
                timeout_val = clamp_timeout(body.get("timeout"))
                self.server.check_admission()
                self._admit_projects(principal, (t.get("project_id") for t in body["tasks"] if isinstance(t, dict)))
                res = shares.call(
                    pctx.name,
                    "project",
                    bundle.sessions.fanout,
                    body["tasks"],
                    max_workers=mw_val,
                    default_plane=str(body.get("default_plane") or "room"),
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

        # --- generation: plane choice, worker/subagent bridge, room text protocol ---

        def _plane_for(self, req: ProviderRequest) -> str:
            """Header opt-in, then the operator's forced plane, then a `dot:` slug, then the default."""
            if req.cloud_alias:
                # A `@cloud` model is a managed-container worker by definition.
                return "worker"
            if req.plane_override:
                return req.plane_override
            if state.config.force_plane:
                return state.config.force_plane
            if req.model.startswith("dot:"):
                return "room"
            return state.config.default_plane

        def _log_generation(self, base: dict[str, Any], started: float, **fields: Any) -> None:
            if self._holding:
                # One client request is one row, however often it waits.
                return
            entry = {
                **base,
                **fields,
                "req_id": self._request_id(),
                "wall_ms": int((time.monotonic() - started) * 1000),
            }
            if attempt := attempt_id.get():
                entry["stream_attempt"] = attempt
            if self._limit:
                entry["limit_wait_ms"] = int(self._limit.waited * 1000)
                entry["wall_ms"] = int((time.monotonic() - self._limit.started) * 1000)
                entry["reason"] = entry.get("reason") or "worker_limit_wait"
            attempts = entry.pop("_attempts", [])
            if attempts:
                for _, spans in attempts:
                    if "queue_position" in spans:
                        entry.update(queue_position=spans["queue_position"], queue_scope="gateway at entry")
                        break
                if entry.get("outcome") is None:
                    entry.update(attempts[-1][1])
                if len(attempts) > 1 or entry.get("fallback_from"):
                    entry["attempt_timings"] = [
                        {
                            "reason": reason,
                            **{k: v for k, v in spans.copy().items() if k in analytics.TIMINGS and type(v) is int},
                        }
                        for reason, spans in attempts
                    ]
            if self._requested_model:
                entry["requested_model"] = self._requested_model
            from .agent_spec import DEFAULT_MODEL

            for key in ("model", "requested_model", "effective_model"):
                value = entry.get(key)
                if not isinstance(value, str):
                    entry.pop(key, None)
                    continue
                known = value == DEFAULT_MODEL or value in getattr(self, "_known_models", ())
                if entry.get("status") == 200:
                    if key == "model" and entry.get("plane") == "room":
                        known |= value.startswith("dot:")
                    if key == "effective_model":
                        known |= entry.get("model_evidence") in ("modelRerouted", "configurationUpdate")
                if key == "requested_model" and value in state.config.log_model_names:
                    known = True
                if not known or not _LOG_MODEL.fullmatch(value):
                    if key == "requested_model":
                        entry["model_digest"] = hashlib.sha256(value.encode("utf8", "replace")).hexdigest()[:16]
                    entry[key] = "unknown"
            if entry.get("requested_model") == "unknown":
                entry.pop("model_alias", None)
            if entry.get("route") == "local":
                entry["billing"] = "none"
            if entry.get("plane") is None and entry.get("route") == ROUTE_ROOM:
                entry["plane"] = "room"
            if entry.get("route") in (ROUTE_ROOM, "project", "local") or entry.get("route") is None:
                entry["billing"] = entry.get("billing") or billing_of(entry.get("plane"))
            else:
                entry["billing"] = billing_of(entry["route"])
            if entry.get("error_code") == "unsupported_effort":
                entry.pop("effort", None)
            if "title_rename" in entry and entry.get("route") != "local":
                if (
                    entry.get("error_code") in ("timeout", "request_timeout", "turn_timeout")
                    or entry.get("status") == 504
                ):
                    entry["title_generation"] = "timeout"
                elif entry.get("outcome") == "completed":
                    entry["title_generation"] = "completed"
                elif entry.get("error_code") or entry.get("status", 200) >= 400:
                    entry["title_generation"] = "failed"
                else:
                    entry["title_generation"] = "unknown"
            self._log_access(entry)

        def _record_ledger(self, pctx: ProfileContext, bundle: Any, **fields: Any) -> None:
            fields.setdefault("client", analytics.current_client())
            fields.setdefault("client_home", self._client_home)
            record_turn(pctx, bundle, request_id=self._request_id(), **fields)

        def _catalog_rows(
            self,
            principal: TokenPrincipal,
            pctx: ProfileContext,
            bundle: Any,
            model: str,
            *,
            live_only=False,
            cached_only=False,
        ) -> list[list[dict[str, Any]]]:
            hdrs = getattr(self, "headers", None)
            candidates: list[str] = []
            with state.usage_lock:
                seen_version = state.seen_client_versions.get(principal.principal_id)
            for ver in (
                _client_version_from_user_agent(hdrs.get("User-Agent") if hdrs else None),
                seen_version,
                state.client_version(),
            ):
                if ver and ver not in candidates:
                    candidates.append(ver)
            if cached_only:
                return [state.catalog.fresh_rows(pctx.codex_home, version) for version in candidates]
            try:
                catalogs = [
                    catalog_rows(
                        pctx,
                        bundle,
                        ver,
                        fresh=live_only,
                        model=model,
                        surface=self._limit_request[0].wire,
                        client=analytics.current_client(),
                        client_home=self._client_home,
                        request_id=self._request_id(),
                    )
                    for ver in candidates
                ]
            except PolicyRefusal as exc:
                # Concurrent callers share the catalog decision. Each request retains its marker.
                if exc.replayed:
                    self._refusals.remember()
                raise
            if live_only:
                return [rows for rows, source in catalogs if source == "live"]
            row_sets = [rows for rows, _ in catalogs]
            if not any(row_sets) or not any(any(r.get("slug") == model for r in rows) for rows in row_sets):
                # Codex's own cache file, only when no live catalog offers the model (it is large).
                row_sets.append(cached_models(pctx.codex_home))
            return row_sets

        def _catalog_members(self, members, credits_for):
            return [
                (member, shares.paused(member.profile.name, credits_for(member)))
                for member in members
                if self._artifact_account in (None, member.account)
            ]

        def _pool_family_rows(self, principal, model):
            from .analytics import model_hidden
            from .auth import revoked_sign_in
            from .model_health import refused_models

            offers, cached = [], []
            members = self._catalog_members(state.dot_pool.config.members, lambda _: "both")
            for member, pause in members:
                ctx = member.profile
                if revoked_sign_in(ctx.codex_home):
                    continue
                try:
                    bundle = dispatcher._get_clients(ctx)
                    member.verify_account(_account_id(bundle, member))
                except (AuthError, ProfileIsolationError):
                    continue
                blocked = refused_models(ctx.codex_home)
                # A previous offer can identify a model for recovery. Only open members refresh it.
                destination = cached if pause else offers
                for rows in self._catalog_rows(principal, ctx, bundle, model, live_only=True, cached_only=bool(pause)):
                    destination.append(
                        [row for row in rows if row.get("slug") not in blocked and not model_hidden(row)]
                    )
            if not any(cached) and members and all(pause for _, pause in members):
                raise min((pause for _, pause in members), key=gateway_share.ShareLimit.next_opening)
            return offers if any(offers) else cached

        def _validate_generation(self, row_sets, req, aliases, home=None):
            from .analytics import model_hidden
            from .asb import _validate_context_window

            real = [base_rows(rows) for rows in row_sets]
            hidden = {r["slug"] for rows in real for r in rows if model_hidden(r)}
            slugs = {r["slug"] for r in merged_rows(real)} - hidden
            if (aliases or slugs or hidden) and req.model not in slugs:
                raise _unknown_model(req.model, slugs, aliases, home)
            if req.model in slugs:
                self._known_models.add(req.model)
                if self._model_alias:
                    self._known_models.add(self._model_alias.split("->", 1)[0])
            row = ModelCatalog.validate_any(real, req.model, req.effort)
            if req.context_window and aliases:
                _validate_context_window(req.context_window)
                maximum = (row or {}).get("max_context_window")
                if maximum and req.context_window > maximum:
                    raise ValidationError(f"context_window exceeds {req.model}'s maximum of {maximum}.")
            return row

        def _serve_generation(self, principal: TokenPrincipal, body: dict[str, Any], *, wire: str) -> None:
            active = stream_log.track(self._request_id(), wire) if stream_log and body.get("stream") else nullcontext()
            self._answer_wire = wire
            with active, ExitStack() as self._order_stack:
                self._ordered_owner = self._recover_credit = False
                self._generate_with_limit_wait(principal, body, wire)

        def _generate_with_limit_wait(self, principal, body, wire):
            self._order = ()
            self._visit = None
            self._order_exclusions = {}
            self._credit_reason = "preferred"
            self._credit_index = 0
            force = self.headers.get("x-dot-bridge-force") == "1"
            once = self.headers.get("x-dot-bridge-force-once")
            if once and re.fullmatch("[0-9a-f]{32}", once) and self._route != _Route.COUNT and not state.dot_pool:
                force = dot_limits.fleet_force(self._resolve_principal_profile(principal).codex_home, once)
            try:
                while True:
                    try:
                        with dot_limits.request(force=force):
                            return self._generate(principal, body, wire=wire)
                    except _NextCredit as switch:
                        self._credit_reason = switch.args[0].code
                        self._holding = False
                        self._credit_index += 1
                    except limit_wait.Held as held:
                        self._credit_reason = "preferred"
                        self._credit_index = 0
                        if not self._await_limit(held.args[0], wire):
                            return
            finally:
                # A retry can end before reaching admission, for example if the operator closed the model.
                if self._queue and not self.server.closing.is_set():
                    self._leave_queue()

        def _wait_seconds(self):
            """The time that the client gives for a wait, up to the one of the operator. 1 is the mark of a machine."""
            named = self.headers.get("X-Dot-Bridge-Limit-Wait") or ""
            seconds = int(named) if re.fullmatch("[0-9]{1,6}", named) else 1
            return config.limit_wait_seconds if seconds == 1 else min(seconds, config.limit_wait_seconds)

        def _wait_enabled(self, req, place=False):
            """Only for a place may a request without a stream wait. Its client leaves when its own time is over."""
            return bool(self._wait_seconds() and (req.stream or place))

        def _stay_in_queue(self):
            """Keep the turn of this request among all that wait for a place, over all gateways of this home."""
            if self._queue:
                self._queued_at = time.monotonic()
                with suppress(BridgeError):  # Without the file it still asks again, only without its rank.
                    subjects, conversation, since = self._queue
                    since, self._queue_mark = shares.wait(subjects, conversation, since)
                    self._queue = subjects, conversation, since
                    # The first of the list is also asked first here. It came here later after a restart.
                    self._limit.rank = since

        def _leave_queue(self):
            queue, self._queue = self._queue, None
            if queue:
                with suppress(BridgeError):
                    shares.stop_waiting(queue[1], self._queue_mark)

        def _codex_route(self):
            return self._router is not None and (
                self._router is state.codex_pool or self._router.member_credits and self._codex_member is not None
            )

        def _check_windows(self, contexts):
            profiles = {}
            for ctx in contexts:
                try:
                    shares.require_usage_read(ctx.name)
                except BridgeError:
                    continue
                profiles[ctx.codex_home] = ctx
            home = codex_limits.reserve(profiles)
            if home is None:
                return

            def check():
                try:
                    with ask_once(), request_deadline(time.monotonic() + CODEX_WINDOWS_S):
                        ctx = profiles[home]
                        bundle = dispatcher._get_clients(ctx)
                        if pool_config:
                            member = next(m for m in pool_config.members if m.profile == ctx)
                            member.verify_account(_account_id(bundle, member))
                        shares.require_usage_read(ctx.name)
                        bundle.backend.get_usage()
                except Exception:
                    pass  # No evidence. Keep the refusal and the shared cooldown.

            threading.Thread(target=check, name="dot-bridge-windows", daemon=True).start()

        def _credit_members(self, limits):
            from .diagnostic_state import auth_stamp

            return tuple(
                m.profile
                for m in self._router.config.members
                if self._artifact_account in (None, m.account)
                and self._pinned_home in (None, m.profile.codex_home)
                and (
                    m.profile.codex_home not in self._incompatible_homes
                    or auth_stamp(m.profile.codex_home) != self._incompatible_homes[m.profile.codex_home]
                )
                and self._router.limits_for(m.profile.codex_home) is limits
            )

        def _codex_homes(self):
            return tuple(ctx.codex_home for ctx in self._credit_members(codex_limits))

        def _pool_retry(self, fallback, policies=None):
            codex_closed = policies and policies.get(gateway_share.CODEX, (None, None))[0] == 0
            states = [] if codex_closed else [state.limit_waits._codex_state(home) for home in self._codex_homes()]
            if self._router.member_credits:
                states.extend(state.limit_waits._state(ctx.codex_home) for ctx in self._credit_members(dot_limits))
            return codex_limits.pool_retry(states, fallback)

        def _share_identity(self, conversation):
            if self._visit is None:
                self._visit = conversation
            return self._visit

        def _note_credit(self, credit, reason, *, paid=True):
            # Request bodies can carry private text in the model field. Only publish verified or configured names.
            model = (
                self._credit_model if self._credit_model in orders or self._credit_model in self._known_models else None
            )
            if change := run_policy.note(model, credit, reason, paid=paid):
                from .events import publish

                state.emit_access_log(
                    dict(
                        event="credit_change",
                        req_id=self._request_id(),
                        model_digest=short_hash(self._credit_model),
                        **change,
                    )
                )
                publish(
                    dispatcher.profile_ctx.codex_home, "gateway.credit_change", short_hash(self._credit_model), change
                )

        def _starts_anew(self, attempt):
            ctx = attempt.member.profile
            bundle = dispatcher._get_clients(ctx)
            attempt.request.account_scope = _account_id(bundle, attempt.member)
            attempt.member.verify_account(attempt.request.account_scope)
            return state.bridge.starts_anew(ctx, bundle, attempt.request, attempt.principal_id)

        def _tool_credit(self, principal, ctx, req, selected):
            calls = {item["call_id"] for item in req.items if item.get("type") in pool.OUTPUT_TYPES}
            if not calls or self._recover_credit:
                return selected
            if state.dot_pool:
                owners = [
                    credit
                    for credit, router in (("dot", state.dot_pool), ("codex", state.codex_pool))
                    if router is not None and router.owns_tool_result(req, principal.principal_id, calls)
                ]
                if len(owners) > 1:
                    raise pool.PoolError("pool_replay_required")
                payer = owners[0] if owners else None
            else:
                bundle = dispatcher._get_clients(ctx)
                payer = state.bridge.pending_credit(
                    ctx, bundle, req, principal.principal_id, _account_id(bundle), calls
                )
            for index, (credit, _) in enumerate(self._order):
                if credit == payer:
                    # Recheck under the binding lock. A stale lookup must never authorize a new turn.
                    req.continue_only = True
                    self._credit_reason = "tool_continuation"
                    return index
            if payer:
                raise BridgeError(
                    "The tool call belongs to a payer outside this order. Check the original turn.",
                    code="conversation_conflict",
                )
            return selected

        def _check_other_history(self, principal, req, body, order, selected):
            if not state.dot_pool or len(order) != 2 or self._recover_credit:
                return
            if self._credit_reason not in ("preferred", "codex_cap"):
                return  # This request already passed the other router's portability check.
            credit, alternate = order[selected]
            other = state.dot_pool if credit == "codex" else state.codex_pool
            if not other.requires_history(req, principal.principal_id, self._starts_anew):
                return
            # Replaying a prior submission does not move the conversation or need a new transcript.
            identity = replay.request_identity(req, self.headers)
            if identity:
                router = state.codex_pool if credit == "codex" else state.dot_pool
                candidate = replace(req, model=alternate or req.model)
                if router.has_request(
                    candidate,
                    principal.principal_id,
                    identity,
                    replay.payload_digest(candidate, body, messages=self._messages),
                    state.bridge.environment_for(req).mode,
                    self._artifact_account,
                ):
                    self._recover_credit = True
                    return
            raise pool.PoolError("pool_replay_required")

        def _keep_payer(self, principal, ctx, req):
            """Other credits may take a message only if nobody can have worked for it. Else it stays with its payer."""
            router = state.dot_pool or state.codex_pool
            owner = router.config.id.removesuffix(":codex") if router else ctx.name
            scope = pool.digest(principal.principal_id, owner, req.agent_name, req.lane)
            explicit = pool.digest(req.conv_id) if req.conv_id and req.conv_source != "cache_key" else ""
            previous = pool.digest(req.previous_response_id) if req.previous_response_id else ""
            results = itertools.takewhile(lambda item: item.get("type") in pool.OUTPUT_TYPES, reversed(req.items))
            self._marks = pool_credits.Ordered(
                state.dot_pool._store if state.dot_pool else order_store(ctx.codex_home),
                pool.message_key(scope, explicit, previous, req),
                # As long as the conversation is known, or as a turn can go on without its gateway.
                pool_credits.MARK_S if explicit else replay.TTL + config.worker_turn_timeout_s,
                [pool.digest("call", scope, item.get("call_id")) for item in results],
            )
            self._marks.call = lambda call: pool.digest("call", scope, call)
            self._payer_kept = ""
            if payer := self._marks.payer():
                self._stay_with(payer)

        def _stay_with(self, payer):
            kept = [entry for entry in self._order if entry[0] == payer]
            if not kept:
                raise pool_credits.PayerKept(payer)
            if len(self._order) > 1:
                self._order, self._credit_index, self._payer_kept = (kept[0],), 0, payer

        def _ordered_retry(self, req, principal, ctx, body, log, started, order, selected):
            """Own one keyed request across payers. A prior receipt takes precedence over fresh admission."""
            identity = replay.request_identity(req, self.headers)
            keyed = len(order) == 2 and not self._ordered_owner and identity
            if keyed:
                account = state.dot_pool.config.id if state.dot_pool else _account_id(dispatcher._get_clients(ctx))
                key = replay.fingerprint(
                    req, body, self.headers, principal.principal_id, "worker", account=account, messages=self._messages
                )
                key = pool.digest("ordered_request", key)
                environment = state.bridge.environment_for(req).mode
                if not self._order_stack.enter_context(
                    replay.live_stream(
                        ctx.codex_home,
                        key if req.stream else None,
                        self,
                        req=req if environment == "none" else None,
                        principal=principal.principal_id,
                        account=account,
                        plane="ordered",
                    )
                ):
                    self._log_join(log, started)
                    raise _OwnerReplayed
                waiting = partial(self._await_same_request, req, started, ctx, key, None, log)
                self._order_stack.enter_context(replay.claim_after_same_request(ctx.codex_home, key, waiting))
                self._ordered_owner = True
            if run_policy.closed and selected == 0 and order[0][0] == "codex" and len(order) == 2:
                selected = 1
                self._credit_reason = "codex_cap"
            if not keyed:
                return selected
            other = 1 - selected
            credit, alternate = order[other]
            candidate = replace(req, model=alternate or req.model)
            if state.dot_pool:
                router = state.codex_pool if credit == "codex" else state.dot_pool
                prior = router.has_request(
                    candidate,
                    principal.principal_id,
                    identity,
                    replay.payload_digest(candidate, body, messages=self._messages),
                    environment,
                    self._artifact_account,
                )
            else:
                key = replay.fingerprint(
                    candidate,
                    body,
                    self.headers,
                    principal.principal_id,
                    "subagent" if credit == "codex" else "worker",
                    account=account,
                    messages=self._messages,
                )
                saved = replay.Receipt(ctx.codex_home / ".dot_bridge" / "replay" / (key + ".json")).data
                prior = (
                    saved
                    and saved.get("state") != "frontier"
                    and ("terminal_limit" not in saved or saved.get("partial_quota"))
                )
            if prior:
                self._recover_credit = True
                return other
            return selected

        def _check_credit_submission(self, codex, saved, req):
            if codex and run_policy.closed and not req.continue_only:
                raise CodexCreditsDisabledError("The gateway reached --codex-cap. Use a model on Dot credits.")
            if self._recover_credit and not saved:
                raise BridgeError(
                    "The original turn could not be replayed. Check its result before starting new work.",
                    code="conversation_conflict",
                )

        def _record_failed_credit(self, ex, usage):
            if not self._order:
                return
            credit = billing_of(ex.route)
            tokens = gateway_token_counts(usage).get("total_tokens")
            produced = ex.handle.first_output_ms is not None
            if credit == "codex" and (tokens is not None or produced):
                run_policy.count(tokens)
            if tokens or produced:
                self._note_credit(credit, self._credit_reason, paid=self._credit_reason != "tool_continuation")

        def _check_ordered_refusal(self, handle, code):
            if (
                self._order
                and code in (dot_limits.WORKER, "out_of_credits", *_CODEX_QUOTA_CODES)
                and getattr(getattr(handle, "upstream_error", None), "submission", None) == "started"
            ):
                raise BridgeError(
                    "The service refused the reader of a submitted turn. Its outcome is unknown. Check the original result.",
                    code="stream_lost",
                )

        @staticmethod
        def _produced_output(handle):
            # The meter can report generated tokens before the first item or delta reaches the reader.
            return handle.first_output_ms is not None or bool(gateway_token_counts(handle.usage).get("output_tokens"))

        def _advance_credit(self, exc, *, ended=None):
            handle = ended and ended.handle
            if (
                self._recover_credit
                or handle is not None
                and self._produced_output(handle)
                or not self._order
                or not self._limit_request
                or (self._stream_started and not self._limit)
            ):
                return
            if exc.code not in {dot_limits.WORKER, dot_limits.DAILY, "out_of_credits", *_CODEX_QUOTA_CODES}:
                return
            if (
                exc.details.get("unkeyed_submission")
                or getattr(exc, "unconfirmed_limit", False)
                or getattr(exc, "turn_closed", None) in ("dropped", "refused")
                or getattr(exc, "submission", None) not in (None, "rejected")
                or getattr(exc, "output_seen", False)
            ):
                return
            req, contexts, log = self._limit_request
            if req.continue_only or self._router and not self._pool_portable:
                return
            if self._artifact_account or not self._portable_worker(req) or not pool._portable(req):
                return
            codex = log.get("billing") == "codex"
            if self._router:
                # The alternate model can have a different set of eligible members.
                self._order_exclusions[log["billing"]] = (
                    self._turn_exclusions() if self._turn_exclusions else getattr(exc, "incompatible_homes", {})
                )
            if not codex and handle is not None and exc.code == dot_limits.DAILY:
                dot_limits.remember_daily_worker(log.get("_home") or contexts[0].codex_home)
            if isinstance(exc, codex_limits.RecordedLimit):
                self._check_windows(contexts)
            elif codex and self._codex_member:
                if self._codex_quota is not None:
                    self._codex_refusal(exc.code, exc)
                else:
                    codex_limits.remember(self._codex_member)
            # Each submission takes its own line away, and only with a proof that it did nothing.
            if ended is not None:
                self._other_payer_may_follow(req, exc, ended)
            if handle is not None and self._router and self._pool_attempts_left:
                limits = codex_limits if codex else dot_limits
                readings = [limits.member_evidence(ctx.codex_home) for ctx in contexts]
                if any(limits.blocked(row) for row in readings) and any(
                    row and not limits.blocked(row) for row in readings
                ):
                    self._retrying_pool = True
                    raise _RetryPoolMember
            if self._marks and (payer := self._marks.payer()):
                try:
                    self._stay_with(payer)
                except pool_credits.PayerKept:
                    return
            if self._credit_index + 1 < len(self._order):
                self._holding = True
                self._retrying_pool = True
                raise _NextCredit(exc)
            if not self._wait_enabled(req) or dot_limits.forced() or self.server.closing.is_set():
                return
            kinds = {credit for credit, _ in self._order}

            def members(credit):
                from .diagnostic_state import auth_stamp

                if not state.dot_pool:
                    return contexts
                excluded = self._order_exclusions.get(credit, {})
                return tuple(
                    m.profile
                    for m in state.dot_pool.config.members
                    if m.profile.codex_home not in excluded
                    or auth_stamp(m.profile.codex_home) != excluded[m.profile.codex_home]
                )

            dots = members("dot") if "dot" in kinds else ()
            wait = self._limit or limit_wait.Wait(dots, config.limit_wait_seconds)
            wait.ordered = True
            if "dot" in kinds and state.dot_pool:
                wait.dot_members = partial(members, "dot")
            wait.codex_homes = None
            if "codex" in kinds:
                wait.codex_homes = lambda: tuple(ctx.codex_home for ctx in members("codex"))
                if handle is None:
                    self._check_windows(members("codex"))
            if not state.limit_waits.accepts(wait):
                return
            wait.all_accounts = True
            wait.reason = "limit"
            if not self._limit:
                wait.response_id = self._response_id(req)
                self._limit = wait
            self._holding = True
            self._retrying_pool = True
            raise limit_wait.Held(exc)

        def _other_payer_may_follow(self, req, exc, ex):
            """This accepted turn ended with the Dot limit and provably did nothing, so another payer may take the message.

            Each accepted turn needs its own proof, and the proof is on the disk before the other payer is asked."""
            if (
                not self._turn_did_nothing
                or exc.code != dot_limits.WORKER
                and not self._order
                or self._artifact_account is not None
                or state.bridge.environment_for(req).mode != "none"
                or not pool._portable(req)
                or config.hedge_first_output
                or self._disconnected()
            ):
                return False
            if missing := pool_credits.missing_proof(ex, ex.req.receipt or _turn_proof(ex.req)):
                log.info("A message that met the limit stays with its payer: %s", missing)
                return False
            try:
                self._turn_did_nothing()
            except BridgeError:
                return False
            return True

        def _hold_limit(self, exc, *, response_id=None, admitted=False, ended=None):
            """Raise Held if this refusal can wait here for the end of the limit. Otherwise the caller answers."""
            if self._order and exc.code in (dot_limits.WORKER, dot_limits.DAILY, *_CODEX_QUOTA_CODES):
                # Ordered requests already checked the dispatch verdict and output boundary.
                return
            # Dot refused, and every place on Codex credits works. Such a place opens long before the Dot limit ends.
            exc = getattr(exc, "full_place", None) or exc
            failed = getattr(exc, "second_payer_failed", "")
            if getattr(exc, "slots", 0) and self._codex_route():
                # Also a later message of a conversation, and a model that always runs on these credits.
                full = gateway_share.slots_full(exc)
                exc.args, full.instead = full.args, exc
                exc = full
            if not self._limit_request or dot_limits.forced() or isinstance(exc, gateway_share.AccountPaused):
                return
            req, contexts, _ = self._limit_request
            if admitted and self._turn_exclusions:
                self._incompatible_homes = self._turn_exclusions()
            else:
                self._incompatible_homes = getattr(exc, "incompatible_homes", self._incompatible_homes)
            self._pinned_home = getattr(exc, "pinned_home", self._pinned_home)
            policies = getattr(exc, "policies", {})
            mixed = self._router and self._router.member_credits
            codex = self._codex_route() or (mixed and isinstance(exc, codex_limits.RecordedLimit))
            recorded = isinstance(exc, codex_limits.RecordedLimit)
            busy = exc.code == "catalog_busy" or (
                codex and exc.code == "pool_unavailable" and exc.reason == "pool_capacity"
            )
            client_share = (
                isinstance(exc, gateway_share.ShareLimit)
                and exc.kind == "client"
                and exc.fields["max"] > 0
                and self.headers.get("X-Dot-Bridge-Limit-Wait") == "1"
            )
            retry_at = None
            all_limited = False
            if codex:
                if recorded and not admitted:
                    self._check_windows(self._credit_members(codex_limits))
                share = isinstance(exc, gateway_share.ShareLimit) and exc.kind == "codex"
                if self.headers.get("X-Dot-Bridge-Limit-Wait") != "1" and not share:
                    return
                if not recorded and not share and not client_share and not (self._limit and busy):
                    return
                if recorded:
                    # The refusal names the window of one account. Another one can have room now, or open earlier.
                    retry_at = self._pool_retry(exc.retry_at, policies)
                    all_limited = retry_at is not None
                    exc = codex_limits.refusal(dict(retry_after=retry_at or codex_limits._stamp(time.time())))
            if self._router:
                contexts = self._credit_members(dot_limits)
            # Asked for each account that took the message, also if another open Dot account goes on with it.
            if admitted and ended is not None and self._turn_did_nothing and exc.code == dot_limits.WORKER:
                self._may_change_payer = self._other_payer_may_follow(req, exc, ended) and not self._unproven
                self._unproven = not self._may_change_payer
            if (
                admitted
                and state.dot_pool
                and exc.code == dot_limits.WORKER
                and self._pool_attempts_left
                and self._artifact_account is None
                and state.bridge.environment_for(req).mode == "none"
                and pool._portable(req)
                and any(dot_limits.blocked(dot_limits.health(ctx.codex_home)) for ctx in contexts)
                and any(
                    limit_wait.usable(evidence)
                    for ctx in contexts
                    if (evidence := dot_limits.member_evidence(ctx.codex_home))
                )
            ):
                self._retrying_pool = True
                raise _RetryPoolMember
            if admitted and self._may_change_payer and self._pool_attempts_left and state.second_payer_open():
                self._retrying_pool = True
                raise _RetryPoolMember
            # A lost sign-in does not come back by waiting. Its answer says who has to act.
            crossed = exc.code in ("pool_unavailable", "pool_limited") and exc.reason != "owner_signed_out"
            if crossed:
                # A member can reach its limit, or start its test turn, between its choice and its reservation.
                exc = limit_wait.member_limit(contexts) or exc
            if self._limit and busy and not admitted:
                # A busy catalog or occupied slot at wakeup should not end an existing wait.
                if state.limit_waits.accepts(self._limit):
                    self._limit.codex_homes = None
                    self._limit.retry_at = None
                    self._limit.not_before = time.monotonic() + 2
                    self._limit.tried.clear()
                    self._holding = True
                    raise limit_wait.Held(exc)
                return
            full = client_share or (
                isinstance(exc, gateway_share.ShareLimit) and exc.kind in ("account", "codex") and state.dot_pool
            )
            if full and exc.retry_after is None:
                return  # Closed until the operator opens it. Nobody knows how long to wait.
            if exc.code != dot_limits.WORKER and not (crossed and self._limit) and not full and not recorded:
                return
            if not self._wait_enabled(req, full and not client_share) or self.server.closing.is_set():
                return
            if exc.details.get("unkeyed_submission"):
                return
            if (admitted or getattr(exc, "submission", None) == "started") and not self._continuable(req):
                return
            wait = self._limit or limit_wait.Wait(contexts, self._wait_seconds(), came=self._started)
            if (config.dot_pool or self._incompatible_homes) and self._router and self._router is not state.codex_pool:
                wait.dot_members = partial(self._credit_members, dot_limits)
            # No free slot is no fault. Nothing was sent, and the oldest stream must not ask less often than a new one.
            wait.faults = wait.faults + 1 if failed == "passing" else 0
            wait.second_payer = bool(
                config.codex_fallback_model
                and failed != "lasting"
                and self._router is state.dot_pool
                and not self._unproven
                and self._artifact_account is None
                and state.bridge.environment_for(req).mode == "none"
                and pool._portable(req)
            )
            watch_windows = recorded or (mixed and (exc.code == dot_limits.WORKER or full and not client_share))
            wait.share_policies = policies
            wait.check_codex_share = bool(mixed and gateway_share.CODEX in policies)
            wait.codex_homes = self._codex_homes if watch_windows else None
            if mixed and not recorded and watch_windows:
                retry_at = self._pool_retry(None, policies)
            wait.retry_at = retry_at
            if contexts and exc.code == dot_limits.WORKER and not watch_windows:
                wait.retry_at = dot_limits.retry_fields(exc).get("retry_after")
                if len(contexts) > 1 and (first := limit_wait.member_limit(contexts)):
                    wait.retry_at = first.limit_fields["retry_after"]
            if recorded:
                wait.not_before = 0
                opens = _seconds_until(retry_at) if retry_at else 0
                # An early release can still arrive before this stream expires.
                if time.monotonic() + min(opens, limit_wait.WINDOW_CHECK_S) >= wait.end:
                    return
            wait.for_codex = full and exc.kind == "codex"
            wait.for_slot = wait.for_codex and not exc.conversation
            if not state.limit_waits.accepts(wait):
                return
            if self._limit is None:
                wait.response_id = response_id or (
                    ("chatcmpl-" if req.wire == "chat" else "resp_") + secrets.token_hex(12)
                )
                self._limit = wait
            if self._router and len(self._router.config.members) > 1:
                if not codex and (exc.code == dot_limits.WORKER or full):
                    refused = exc.accounts if full else set()
                    seen = [state.limit_waits._state(ctx.codex_home) for ctx in contexts if ctx.name not in refused]
                    all_limited = (bool(refused) or any(seen)) and not any(
                        limit_wait.usable(row) for row in seen if row
                    )
                # A full share of one client says nothing about the accounts.
                wait.all_accounts |= all_limited or bool(codex and full and not client_share)
            wait.reason = f"{exc.kind}_{'full' if exc.fields['max'] else 'closed'}" if full else "limit"
            if full:
                # Every place is taken. Ask again soon, for places end at any time.
                wait.not_before = time.monotonic() + min(
                    exc.retry_after,
                    SHARE_WAIT_S if client_share else limit_wait.POLL_S if mixed else min(PLACE_LOOK_S, SHARE_WAIT_S),
                )
            if full and exc.conversation:
                since = self._queue[2] if self._queue else self._limit.started
                if client_share:
                    subjects = [("client", exc.fields["client"])]
                else:
                    subjects = [("account", name) for name in exc.accounts]
                    if exc.kind == "codex" or getattr(exc, "waits_for_codex", False):
                        subjects.append(gateway_share.CODEX)
                self._queue = subjects, exc.conversation, since
                self._stay_in_queue()
            else:
                self._leave_queue()
            if crossed or full:
                # No member refused this request. The next free one may take it at once.
                self._limit.tried.clear()
            self._holding = True
            raise limit_wait.Held(exc)

        def _continuable(self, req):
            """A turn that the limit ended may run again: no tools of its own, and its whole history is here.

            A client that does not stream keeps the final answer of its request key."""
            return self._wait_enabled(req) and self._portable_worker(req)

        def _portable_worker(self, req):
            return state.bridge.environment_for(req).mode == "none" and _whole_history(req)

        def _note_wait(self, exc):
            """Say in the access log why a request is held. It has no row of its own before its end, hours later."""
            wait = self._limit
            entry = {"event": "limit_wait", "conv": self._limit_request[2].get("conv"), "error_code": exc.code}
            if isinstance(exc, gateway_share.ShareLimit):
                entry["reason"] = wait.reason
                names = exc.accounts or {exc.fields.get("account")}
                if members := state.dot_pool and state.dot_pool.config.members:
                    entry["waits_for"] = [i for i, m in enumerate(members) if m.profile.name in names]
            else:
                entry["reason"] = "limit"
            now = time.monotonic()
            if wait.noted == (entry["error_code"], entry["reason"]) and now - wait.noted_at < WAIT_NOTE_S:
                return
            wait.noted, wait.noted_at = (entry["error_code"], entry["reason"]), now
            retry = (
                wait.retry_at
                or getattr(exc, "retry_at", None)
                or _limit_fields(exc, {}).get("retry_after")
                or getattr(exc, "fields", {}).get("retry_at")
            )
            entry.update(retry_at=retry, attempts=wait.attempts, limit_wait_ms=int((now - wait.started) * 1000))
            state.emit_access_log({k: v for k, v in entry.items() if v not in (None, [])})

        def _await_limit(self, exc, wire) -> bool:
            """Wait without a lock or a slot. True: send the request again. False: the request is answered."""
            wait, (req, contexts, log) = self._limit, self._limit_request
            check_at = time.monotonic() + limit_wait.WINDOW_CHECK_S
            credits = "codex" if self._codex_route() else "dot"
            next_pause_check = time.monotonic()
            self._holding = False
            began = time.monotonic()
            interval = min(state.keepalive_seconds(), replay.HEARTBEAT_S)
            self._release_slots()
            state.limit_waits.join(wait)
            outcome = None
            try:
                last_retry = wait.retry_at
                beat = self._open_held(wait, req, wire, exc) if req.stream else None
                while outcome is None:
                    if time.monotonic() >= next_pause_check:
                        next_pause_check = time.monotonic() + gateway_share.BEAT
                        profiles = (
                            [
                                (ctx, kind)
                                for kind, limits in (("dot", dot_limits), ("codex", codex_limits))
                                for ctx in self._credit_members(limits)
                            ]
                            if self._router
                            else [(ctx, credits) for ctx in contexts]
                        )
                        # A place on Codex credits can still open. Asking at once each time would only turn in circles.
                        # The same if the other credits closed since, or their last message went to somebody else.
                        hopeless = wait.second_payer and wait.reason == "limit"
                        hopeless = hopeless and not state.limit_waits.opens_in_time(wait)
                        if not wait.for_codex and (hopeless or shares.all_paused_indefinitely(profiles)):
                            # Ask the router for the account refusal instead of waiting for an unrelated quota reset.
                            wait.go.set()
                    self._note_wait(exc)
                    if self._order and wait.codex_homes and time.monotonic() >= check_at:
                        check_at = time.monotonic() + limit_wait.WINDOW_CHECK_S
                        self._check_windows(contexts)
                    elif isinstance(exc, codex_limits.RecordedLimit) and time.monotonic() >= check_at:
                        check_at = time.monotonic() + limit_wait.WINDOW_CHECK_S
                        self._check_windows(self._credit_members(codex_limits))
                    retry = wait.retry_at
                    if not retry and wait.reason == "limit" and not wait.go.is_set():
                        retry = wait.ready_since
                    if retry and retry != last_retry:
                        last_retry = retry
                        if isinstance(exc, codex_limits.RecordedLimit):
                            exc = codex_limits.refusal(dict(retry_after=retry))
                        if req.stream:
                            self._wait_notice(exc, retry)
                    if self.server.closing.is_set() or self._disconnected():
                        outcome = "client_disconnected"
                    elif wait.over():
                        outcome = "over"
                    elif wait.go.wait(0.2):
                        # The limit is over. Only the usual capacity is missing.
                        if not self._slot and generation_slots.acquire(timeout=0.2):
                            self._slot = generation_slots
                        if self._slot and state.concurrency_sem.acquire(timeout=0.2):
                            self._producer = True
                            outcome = "over" if wait.over() else "go"
                    if req.stream and time.monotonic() - self._last_frame >= interval:
                        beat()
                    if self._queue and time.monotonic() - self._queued_at >= gateway_share.BEAT:
                        self._stay_in_queue()
            except OSError:
                outcome = "client_disconnected"
            finally:
                state.limit_waits.leave(wait)
                if outcome == "go":
                    self._stay_in_queue()  # Until it asks for the place, which is the next thing it does.
                elif not self.server.closing.is_set():  # Else its client asks the next gateway, and keeps its rank.
                    self._leave_queue()
                wait.waited += time.monotonic() - began
            if outcome == "go":
                wait.attempts += 1
                return True
            exc = getattr(exc, "instead", exc)
            log = {k: v for k, v in log.items() if k != "_attempts"}
            log.update(route="local", error_code=exc.code)
            if outcome == "over":
                self._log_generation(log, wait.started, status=_status_for(exc), reason="worker_limit_wait_over")
                try:
                    (self._write_held_error if req.stream else self._send_classified_error)(exc)
                except OSError:
                    pass
            else:
                self.close_connection = True
                if self.server.closing.is_set():
                    with suppress(OSError):
                        (self._write_held_error if req.stream else self._send_classified_error)(_gateway_stops())
                self._log_generation(log, wait.started, status=499, outcome=outcome, reason="worker_limit_wait")
            return False

        def _wait_notice(self, exc, retry=None):
            code = _client_error_code(exc.code)
            if code in machine_rules.LIMITS:
                facts = dot_limits.retry_fields(exc) or getattr(exc, "fields", {})
                if retry := retry or self._limit.retry_at or getattr(exc, "retry_at", None):
                    facts = dict(facts, retry_at=retry)
                credits = (
                    "dot_or_codex"
                    if len(self._order) > 1 or self._router and self._router.member_credits
                    else "codex"
                    if self._codex_route() or self._order and self._order[0][0] == "codex"
                    else "dot"
                )
                now = time.time() if credits == "codex" else dot_limits.time.time()
                notice = dict(code=code, waiting_for_credits=credits, **machine_rules.limit_times(facts, now))
                self._write_frame(b": dot-bridge limit " + json.dumps(notice).encode("ascii") + b"\n\n")

        def _open_held(self, wait, req, wire, exc):
            """Open the stream, or go on with the open one. Return the sign of life of this protocol."""
            self.server.answering.add(self.connection)
            if not self._stream_started:
                check = wait.retry_at or getattr(exc, "retry_at", None)
                if isinstance(exc, gateway_share.ShareLimit):
                    check = exc.fields["retry_at"]
                elif not check:
                    check = _limit_fields(exc, {}).get("retry_after")
                self._start_sse({"x-dot-bridge-limit": "waiting; next check " + str(check)})
            if self.headers.get("X-Dot-Bridge-Limit-Wait") == "1":
                self._write_frame(b": dot-bridge waiting\n\n")
                self._wait_notice(exc)
            if wire == "responses":
                if self._held_writer is None:
                    if self._opened:
                        self._held_encoder, self._held_writer = self._opened
                    else:
                        self._held_encoder = ResponsesEncoder(
                            wait.response_id, req.model, reasoning=config.reasoning_summaries
                        )
                        self._held_writer = _SseWriter(self)
                        self._held_writer.emit("response.created", {"response": self._held_encoder.base()})
                writer, enc = self._held_writer, self._held_encoder
                # The receipt of the refused attempt is closed.
                writer.receipt = None
                return lambda: writer.emit("response.in_progress", {"response": enc.base()})
            if wire == "messages":
                return lambda: self._write_sse('{"type": "ping"}', event="ping")
            chunk = {"id": wait.response_id, "object": "chat.completion.chunk", "model": req.model, "choices": []}
            return lambda: self._write_sse(json.dumps(chunk))

        def _write_held_error(self, exc, fields=None):
            """The error of a request whose stream the wait already opened."""
            status, fields, message = _status_for(exc), fields or {}, redact_text(str(exc))
            code = _client_error_code(exc.code)
            if isinstance(exc, gateway_share.ShareLimit):
                fields = exc.fields
            elif isinstance(exc, codex_limits.RecordedLimit):
                fields = dict(retry_at=exc.retry_at)
            if code == dot_limits.WORKER:
                homes = list(self._limit.homes) if self._limit else []
                fields = fields or dot_limits.retry_fields(exc)
                latest = dot_limits.member_evidence(homes[0]) if len(homes) == 1 else {}
                fields = _limit_fields(
                    SimpleNamespace(limit_fields={**fields, **{k: v for k, v in latest.items() if v is not None}}), {}
                )
                message = _quota_message(fields) + getattr(exc, "second_payer_note", "")
            if code == dot_limits.DAILY:
                message, fields = DAILY_TEXT, {"source": "server_notice"}
            if code == PolicyRefusal.code:
                fields.update(reason=code, retryable=False)
            wire_code = "invalid_prompt" if code == PolicyRefusal.code else code
            if self._route == _Route.MESSAGES:
                body = anthropic.error_response(self._wire_status(status, exc), message)
                body["error"].update(fields, code=wire_code)
                self._write_sse(json.dumps(body), event="error")
            elif self._held_writer:
                # Preserve the quota code for a reconnect. Other permanent failures stop the client.
                final = (
                    permanent_client_status(status)
                    or code in _SHOWN_LIMITS
                    or (
                        isinstance(exc, gateway_share.ShareLimit) and self.headers.get("X-Dot-Bridge-Limit-Wait") == "1"
                    )
                )
                events, result = self._held_encoder.failed(
                    "invalid_prompt" if final and code != dot_limits.WORKER else code, message
                )
                result["error"].update(fields, reason=code)
                for kind, data in events:
                    self._held_writer.emit(kind, data)
            else:
                self._write_sse(json.dumps({"error": {"message": message, "type": code, "code": wire_code, **fields}}))

        def _generate(self, principal, body, *, wire):
            # A resumed stream may be refused locally before it selects its next account.
            self._codex_quota = self._codex_member = self._codex_ticket = None
            self._turn_exclusions, self._incompatible_homes, self._pinned_home = None, {}, None
            self._turn_did_nothing, self._second_payer = None, {}
            self._marks, self._mark, self._sent_turns = None, "", None
            # A message that waits for a place on the other credits keeps the proof that its turn on Dot did nothing.
            self._may_change_payer = bool(self._limit and self._limit.for_codex and self._may_change_payer)
            self._unproven = False
            started = time.monotonic()
            # Generation owns the log from here, including errors sent before its finalizer.
            self._local_wire = None
            self._known_models = set()
            self._responses_wire = wire == "responses"
            count = self._route == _Route.COUNT
            log: dict[str, Any] = {
                "method": "POST",
                "path": _Route.COUNT.value
                if count
                else {"responses": "/v1/responses", "messages": "/v1/messages", "chat": "/v1/chat/completions"}[wire],
                "route": "local",
                "wire": wire,
                "stream": bool(body.get("stream", False)),
                "body_bytes": self._last_body_bytes,
            }
            try:
                if not count:
                    gateway_share.require_payer()
                if wire == "responses":
                    self._check_pool(principal, body)
                headers = self._messages.headers if self._messages else self.headers
                files = self._input_files(principal)
                req = parse_request(
                    body,
                    headers,
                    wire=wire,
                    defaults=state.defaults,
                    files=files,
                    # The headers of a converted Messages request have no credential any more.
                    cache_scope=self._picture_scope,
                    max_history_bytes=state.config.max_body_bytes,
                )
                # Resolve developer-supplied additional tools before considering local generation.
                title = None
                if wire == "responses" and not req.tools and not req.has_media:
                    trigger = body.get("turn_trigger", req.meta.get("turn_trigger"))
                    title = req.title = title_shortcut({**body, "turn_trigger": trigger})
                    if title is not None or trigger == "thread_title":
                        log.update(
                            title_generation="not_attempted", title_fallback="not_attempted", title_rename="unknown"
                        )
                if principal.client_name and not count and not state.dot_pool:
                    req.admit_binding = partial(shares.admit, [("client", principal.client_name)])
                if self._messages:
                    req.has_attachments = self._messages.has_attachments
                if state.dot_pool:
                    req.files = None
                if "room_attachments" in body and (
                    title is not None or (not body.get("project_id") and self._plane_for(req) != "room")
                ):
                    raise ValidationError("Attachments require direct room routing.")
                # parse_request consumes the conventional trailing @cloud. A client may
                # also append an effort to an already advertised cloud slug.
                pctx = self._resolve_principal_profile(principal)
                self._client_home = pctx.codex_home
                log["_home"] = pctx.codex_home
                self._refusals = hedge.RefusalHistory(
                    pctx.codex_home,
                    principal.principal_id,
                    req,
                    state.unsaved_hedge_refusals,
                    project=body.get("project_id"),
                    attachments=body.get("room_attachments"),
                    count_only=count,
                )
                if title is None:
                    self._refusals.check_request()
                # A request that waited here is built anew. It keeps the time at which it came.
                req.received = time.time() - (time.monotonic() - self._started)
                self._limit_request = (
                    req,
                    [m.profile for m in state.dot_pool.config.members] if state.dot_pool else [pctx],
                    log,
                )
                # Reject before any catalog fetch, preserving keyed recovery and local-only routes.
                if (
                    not (
                        state.dot_pool
                        or orders
                        or count
                        or title is not None
                        or body.get("project_id")
                        or replay.request_identity(req, self.headers)
                    )
                    and self._plane_for(req) == "worker"
                ):
                    dot_limits.admit(pctx.codex_home)
                aliases, builtin = (
                    profile_alias_config(pctx.codex_home)
                    if req.model and not req.model.startswith("dot:")
                    else ({}, False)
                )
                row_sets = None
                families = {}
                builtin_catalog = None
                family_home = pctx.codex_home
                if req.model.startswith("claude-"):
                    families = managed_families(pctx.codex_home)
                    preset = state.config.claude_aliases == "recommended"
                    base = req.model.partition("@")[0]
                    automatic = (
                        not families and not preset and wire == "messages" and builtin and is_builtin_family(base)
                    )
                    if not families and (preset or (automatic and not resolve_model(aliases, base, None, None)[3])):
                        read_rows = partial(self._catalog_rows, live_only=True) if automatic else self._catalog_rows
                        if shares.paused(pctx.name, "both"):
                            read_rows = partial(read_rows, cached_only=True)
                        row_sets = read_rows(principal, pctx, state.dispatcher._get_clients(pctx), req.model)
                        if automatic and state.dot_pool and not any(row_sets):
                            row_sets = self._pool_family_rows(principal, req.model)
                            family_home = None  # Each offer was checked against its own profile's refusals.
                        catalog = merged_rows(row_sets)
                        if preset:
                            families = recommended_aliases(catalog, default=state.config.default_model)
                        elif not catalog:
                            raise _unknown_model(req.model, (), aliases, pctx.codex_home)
                        else:
                            builtin_catalog = catalog
                if (
                    row_sets is None
                    and title is None
                    and req.model.split("@", 1)[0].endswith((CLOUD_SUFFIX, MAX_SUFFIX))
                ):
                    row_sets = self._catalog_rows(principal, pctx, state.dispatcher._get_clients(pctx), req.model)
                req.model, req.effort, cloud = resolve_alias(
                    req.model, req.effort, merged_rows(row_sets or []), configured=aliases
                )
                if (
                    builtin_catalog
                    and not any(row["slug"] == req.model for row in builtin_catalog)
                    and not resolve_model(aliases, req.model, req.effort, req.context_window)[3]
                ):
                    families = builtin_families(builtin_catalog, default=state.config.default_model, home=family_home)
                if families:
                    aliases = family_aliases(aliases, families, builtin=builtin_catalog is not None)
                req.model, req.effort, req.context_window, self._model_alias = resolve_model(
                    aliases, req.model, req.effort, req.context_window
                )
                if self._model_alias:
                    req.builtin_family = bool(families and builtin_catalog)
                    log["model_alias"] = self._model_alias
                    row_sets = row_sets or self._catalog_rows(
                        principal, pctx, state.dispatcher._get_clients(pctx), req.model
                    )
                    target = self._validate_generation(row_sets, req, aliases, pctx.codex_home)
                    if not alias_eligible(target, req.effort, req.context_window):
                        raise ValidationError(
                            "The alias target or its settings are unavailable.", code="model_not_found"
                        )
                if req.cloud_alias and cloud:
                    raise ValidationError("Duplicate cloud suffix.", code="model_not_found")
                req.cloud_alias = req.cloud_alias or cloud
            except BridgeError as exc:
                self._generation_error(exc, log, started)
                return
            plane = self._plane_for(req)
            self._router = state.dot_pool
            if orders and not (
                count or title is not None or body.get("project_id") or plane == "room" or req.cloud_alias
            ):
                self._order = orders.get(req.model, orders.get("", (("dot", ""),)))
                self._credit_model = req.model
                if not state.dot_pool and len(self._order) == 2:
                    req.ordered_output = lambda: self._output_items
                if req.conv_id and req.conv_source != "cache_key":
                    scope = pool.digest(
                        principal.principal_id,
                        state.dot_pool.config.id if state.dot_pool else pctx.name,
                        req.agent_name,
                        req.lane,
                    )
                    self._visit = pool.digest(scope, pool.digest(req.conv_id))
                if req.admit_binding:
                    admit = req.admit_binding
                    req.admit_binding = lambda key: admit(self._share_identity(key))
                credit, alternate = self._order[self._credit_index]
                if credit == "codex" and run_policy.percent is not None and not run_policy.closed:
                    for ctx in self._limit_request[1]:
                        if run_policy.closed:
                            break
                        try:
                            shares.require_usage_read(ctx.name)
                            run_policy.check_window(dispatcher._get_clients(ctx).quota.preflight(use_cache=False))
                        except (BridgeError, OSError):
                            run_policy.check_window(None)
                try:
                    self._credit_index = self._ordered_retry(
                        req, principal, pctx, body, log, started, self._order, self._credit_index
                    )
                    self._credit_index = self._tool_credit(principal, pctx, req, self._credit_index)
                    self._check_other_history(principal, req, body, self._order, self._credit_index)
                except _OwnerReplayed:
                    return
                except BridgeError as exc:
                    self._generation_error(exc, log, started)
                    return
                try:
                    self._keep_payer(principal, pctx, req)
                except BridgeError as exc:
                    self._generation_error(exc, log, started)
                    return
                credit, alternate = self._order[self._credit_index]
                self._marks.side = credit
                if run_policy.closed and credit == "dot":
                    self._order = (("dot", alternate),)
                    self._credit_index = 0
                req.untrimmed = True
                if alternate:
                    req.model = alternate
                    row_sets = None
                plane = "subagent" if credit == "codex" else "worker"
                self._router = state.codex_pool if credit == "codex" else state.dot_pool
            if state.codex_pool and req.model in config.codex_models:
                plane, self._router = "subagent", state.credit_pools.get(req.model, state.codex_pool)
            log.update(
                plane=plane,
                billing=billing_of(plane),
                model=req.model,
                effort=req.effort,
                tools_count=len(req.tools),
                agent_name=req.agent_name,
                request_kind=req.request_kind,
                conv=short_hash(req.conv_id) if req.conv_id else None,
                turn=short_hash(req.turn_id) if req.turn_id else None,
            )
            analytics.set_conversation(log["conv"])
            project_id = str(body.get("project_id") or "") or None
            if (title is not None or project_id or plane == "room") and not self._admit_producer(wire):
                return
            if billing_of(plane) == "codex" and title is None:
                try:
                    # A header asking for Codex credits is honoured only on an opted-in gateway.
                    if (
                        run_policy.closed
                        and not req.continue_only
                        and not (self._order and replay.request_identity(req, self.headers))
                    ):
                        raise CodexCreditsDisabledError("The gateway reached --codex-cap. Use a model on Dot credits.")
                    require_codex_credits(state.config.allow_codex_credits, f"The {plane} plane")
                except CodexCreditsDisabledError as exc:
                    # Retain the requested billing policy for refused plane overrides.
                    self._generation_error(exc, log, started, route=None)
                    return
            if title is not None:
                log["title_fallback"] = "completed"
                self._serve_local_title(req, title, log, started)
                return
            try:
                if billing_of(plane) == "dot":
                    check_dot_tier(body.get("service_tier"))
                if req.cloud_alias and not state.config.expose_cloud_models:
                    raise ValidationError(
                        "Cloud model aliases are not enabled on this gateway (serve --expose-cloud-models).",
                        code="model_not_found",
                    )
                environment = state.bridge.environment_for(req)
                if (environment.own_tools or req.cloud_alias) and (project_id or plane == "room"):
                    raise ValidationError("Worker environments require a worker turn without project_id.")
            except BridgeError as exc:
                self._generation_error(exc, log, started)
                return
            if count and not state.dot_pool:
                try:
                    if plane != "room" and not self._model_alias:
                        if row_sets is None:
                            row_sets = self._catalog_rows(
                                principal, pctx, state.dispatcher._get_clients(pctx), req.model
                            )
                        self._validate_generation(row_sets, req, aliases, pctx.codex_home)
                except BridgeError as exc:
                    self._generation_error(exc, log, started)
                    return
                self._send_count(log, started)
                return
            log.pop("route")
            if state.dot_pool:
                try:
                    key = replay.fingerprint(
                        req,
                        body,
                        self.headers,
                        principal.principal_id,
                        plane,
                        account=self._router.config.id,
                        messages=self._messages,
                    )
                    with (
                        nullcontext(True)
                        if self._ordered_owner
                        else replay.live_stream(
                            pctx.codex_home,
                            key if req.stream else None,
                            self,
                            req=req if environment.mode == "none" else None,
                            principal=principal.principal_id,
                            account=self._router.config.id,
                            plane=plane,
                        )
                    ) as owner:
                        if not owner:
                            self._log_join(log, started)
                        else:
                            replay.after_same_request(
                                lambda: self._serve_pool(principal, req, log, started, environment.mode, body),
                                partial(self._await_same_request, req, started, pctx, key, None, log),
                            )
                except _OwnerReplayed:
                    return
                except BridgeError as exc:
                    if exc.details.get("frontier"):
                        # A new attempt can rotate members. Scope this pre-dispatch budget to the client.
                        try:
                            with replay.claim(pctx.codex_home, key) as budget:
                                exc = budget.frontier_failure() if budget else replay._frontier_error(0)
                        except BridgeError as locked:
                            exc = locked
                    # The pool wraps reattachment failures. Retain this receipt's retry schedule.
                    cause = exc.__context__
                    if (
                        exc.code == "pool_uncertain"
                        and isinstance(cause, BridgeError)
                        and (
                            isinstance(cause, _GenerationCancelled)
                            or cause.details.get("reconcile_after")
                            or cause.details.get("operator_action")
                            # A final refusal of this request names its check. Another writer is not one.
                            or (cause.code == "conversation_conflict" and cause.reason)
                        )
                    ):
                        exc = cause
                    headers = None
                    if (
                        self._router is not state.dot_pool
                        and isinstance(exc, (gateway_share.ShareLimit, codex_limits.RecordedLimit))
                        and not log.get("_attempts")
                    ):
                        log["route"] = "local"
                        headers = {"x-dot-bridge-billing": "none"}
                    self._generation_error(exc, log, started, headers)
                return
            try:
                self.server.check_admission()
                bundle = state.dispatcher._get_clients(pctx)
                req.account_scope = _account_id(bundle)
                account = hash_token(req.account_scope.strip().casefold())
                if self._artifact_account not in (None, account):
                    raise ProfileIsolationError("File account changed before dispatch.")
                if project_id or plane == "room":
                    self._serve_room(principal, body, req, log, started, project_id=project_id)
                    return
                req.files = state.files.scope(principal.principal_id, account) if principal.token_sha256 else None
                key = replay.fingerprint(
                    req,
                    body,
                    self.headers,
                    principal.principal_id,
                    plane,
                    account=req.account_scope,
                    messages=self._messages,
                )
                live_key = key
                if (
                    not key
                    and req.stream
                    and config.hedge_first_output
                    and environment.mode == "none"
                    and not req.tools
                ):
                    live_key = replay.fingerprint(
                        req,
                        body,
                        self.headers,
                        principal.principal_id,
                        plane,
                        account=req.account_scope,
                        messages=self._messages,
                        live=True,
                    )
                with (
                    nullcontext(True)
                    if self._ordered_owner
                    else replay.live_stream(
                        pctx.codex_home,
                        live_key if req.stream else None,
                        self,
                        req=req if environment.mode == "none" else None,
                        principal=principal.principal_id,
                        account=req.account_scope,
                        plane=plane,
                    )
                ) as owner:
                    if not owner:
                        self._log_join(log, started)
                        return
                    waiting = partial(self._await_same_request, req, started, pctx, key, bundle, log)
                    with (
                        replay.claim_after_same_request(
                            pctx.codex_home,
                            key,
                            waiting,
                            retry_unread=lambda: environment.mode == "none" and _whole_history(req),
                        ) as receipt,
                        ExitStack() as exchanges,
                    ):
                        # The claim may have waited for another request to publish.
                        if receipt:
                            self._refusals.check_request()
                        if receipt and _account_id(bundle) != req.account_scope:
                            raise ProfileIsolationError("Account changed during retry.")
                        req.receipt = receipt
                        self._forget_limited(receipt, req)
                        if receipt and "settled_text" in receipt.data:
                            receipt.render_settled(req, self._messages)
                        if receipt and (receipt.data.get("state") == "complete" or "terminal_limit" in receipt.data):
                            self._replay(receipt, log, started)
                            if self._marks and receipt.data.get("state") == "complete":
                                self._marks.answered(key)  # Its answer is there, so nobody does this work again.
                            return
                        self._check_credit_submission(plane == "subagent", receipt and receipt.data, req)
                        if not self._admit_producer(wire):
                            return
                        if self._order and plane == "subagent":
                            self._codex_member = pctx.codex_home
                            if not (receipt and receipt.data):
                                self._codex_ticket = codex_limits.admit(pctx.codex_home)
                        if plane == "worker" and not (receipt and receipt.data):
                            if self._order:
                                dot_limits.admit(
                                    pctx.codex_home,
                                    test_due=partial(state.limit_waits.test, pctx, limit_wait.PROBE_TIMEOUT_S),
                                )
                            else:
                                dot_limits.admit(pctx.codex_home)
                        if self._order:
                            # Before the submission, as in a pool. A lost answer or a dead gateway leaves the line.
                            self._mark = self._marks.attempt(key)
                            self._marks.submit(self._mark, self._marks.side)
                            self._turn_did_nothing = partial(self._marks.forget, self._mark)
                            if receipt is None:
                                req.turn_proof = {}
                            if not self._marks.calls:  # The result of a call goes to a turn that runs already.
                                req.sent_turns = self._sent_turns = []
                        self._serve_worker(
                            principal,
                            body,
                            req,
                            plane,
                            log,
                            started,
                            row_sets,
                            aliases,
                            pctx,
                            bundle,
                            account,
                            exchanges=exchanges,
                        )
            except _OwnerReplayed:
                return
            except BridgeError as exc:
                self._generation_error(exc, log, started)

        def _forget_limited(self, receipt, req):
            """Only a quota-limited turn may be replaced after waiting."""
            if receipt and receipt.data.get("state") == "refused":
                raise PolicyRefusal(replayed=True)
            if (
                receipt
                and not self._recover_credit
                and not (self._order and receipt.data.get("partial_quota"))
                and "terminal_limit" in receipt.data
                and (
                    self._continuable(req)
                    or self._may_change_payer
                    or receipt.data.get("partial_quota")
                    and self._portable_worker(req)
                )
            ):
                receipt.rejected()

        def _await_same_request(self, req, started, pctx, key, bundle, log, busy):
            """The same request runs now. Return to wait on for its stored answer, or raise."""
            self.server.check_admission()
            if self._disconnected():
                raise _GenerationCancelled("Client disconnected.")
            # A repeat that streams waits this long for the first sign of life. Without a stream there is none.
            limit = replay.JOIN_IDLE_S if req.stream else config.worker_turn_timeout_s
            root = pctx.codex_home / ".dot_bridge" / "replay"
            budget_key = getattr(busy, "wait_key", (root, key))
            budget = replay.owner_wait(*budget_key)
            if budget is None:
                return
            since, elapsed = budget
            candidates = getattr(busy, "owner_receipts", [(None, key)])
            result = replay.Lookup()
            for member, receipt_key in candidates:
                home = member.profile.codex_home if member else pctx.codex_home
                receipt = replay.Receipt(home / ".dot_bridge" / "replay" / (receipt_key + ".json"))
                if not receipt.data:
                    continue
                if member:
                    bundle = state.dispatcher._get_clients(member.profile)
                    member.verify_account(_account_id(bundle, member))
                elif bundle and _account_id(bundle) != req.account_scope:
                    raise ProfileIsolationError("Account changed during retry.")
                if receipt.data.get("state") == "complete":
                    self._replay(receipt, log, started)
                    raise _OwnerReplayed
                if bundle and (receipt.data.get("turn_id") or receipt.data.get("client_message_id")):
                    ctx = member.profile if member else pctx
                    thread = replay.saved_thread(home, receipt.data)
                    if thread:
                        result = replay.lookup(
                            state.bridge.state(ctx, bundle).pool.asb, thread, receipt.data, owner=True
                        )
                break
            if result.outcome in ("missing", "unlisted"):
                raise BridgeError(
                    "The service could not find the original turn. Check the original writer's result.",
                    code="conversation_conflict",
                )
            details = {}
            if result.status in replay.TERMINAL_STATUSES or result.outcome == "not_admitted":
                if elapsed >= replay.MAX_OUTAGE_S:
                    raise _PendingReceipt(
                        "The service ended this turn. Retrieve the original writer's answer with the same request.",
                        code="conversation_conflict",
                    )
                error_type = _PendingReceipt
                message = "The original writer still owns this request. Its receipt is pending. Retry the same request."
                delay = 2
            else:
                if elapsed >= replay.MAX_OUTAGE_S and result.status != "in_progress":
                    raise BridgeError(
                        "The writer still owns this request and its turn could not be verified. Check the original result.",
                        code="conversation_conflict",
                    )
                if time.monotonic() - started < limit and elapsed < replay.MAX_OUTAGE_S:
                    return
                error_type = BridgeError
                message = "The same request still runs."
                if result.status == "in_progress":
                    stamp = dt.datetime.fromtimestamp(receipt.data.get("created_at", since), dt.UTC).isoformat()
                    details = dict(turn_state="in_progress", running_since=stamp)
                    message = f"The service reports the turn is still running since {stamp}."
                message += " Retry the same request for its answer."
                delay = min(60, 2 ** (1 + min(5, int(elapsed // 60))))
            error = error_type(message, code="server_busy", details=details)
            error.reason, error.retry_after = "same_request_running", delay
            raise error

        def _log_join(self, log, started):
            self._log_generation(
                log,
                started,
                status=self._joined_status,
                route="local",
                replay_outcome="joined",
                outcome=self._joined_outcome,
            )

        def _replay(self, receipt, log, started):
            if "terminal_limit" in receipt.data:
                # The original turn ran. Even a forced retry must use a fresh request identity.
                fields = receipt.data["terminal_limit"]
                headers = {"X-Should-Retry": "false"}
                if (code := fields.get("code")) in _CODEX_QUOTA_CODES:
                    self._log_generation(log, started, status=429, route="local", error_code=code)
                    self._send_error(
                        429,
                        "The original turn reached a Codex usage limit. Use a new request key for new work.",
                        err_type="rate_limit_error",
                        err_code=code,
                        extra_headers=headers,
                        retryable=False,
                    )
                    return
                remaining = dot_limits.refresh_age(fields).pop("retry_after_ms", 0)
                if remaining:
                    headers["Retry-After"] = str(max(1, math.ceil(remaining / 1000)))
                message = "The admitted turn failed with a Dot usage limit. Use a new request key for new work."
                self._log_generation(log, started, status=400, route="local", error_code=dot_limits.WORKER)
                self._send_error(400, message, err_code=dot_limits.WORKER, limit_fields=fields, extra_headers=headers)
                return
            log.update(route="local", replay_outcome="invalid")
            try:
                receipt.replay(self)
            except OSError:
                self.close_connection = True
                status, outcome = 499, "client_disconnected"
            else:
                status, outcome = (
                    (499, "client_disconnected") if self._live and self._live.owner_gone else (200, "completed")
                )
            self._log_generation(log, started, status=status, route="local", replay_outcome="replayed", outcome=outcome)

        def _hold_reconciliation(self, req, reopen):
            """Keep one receipt owner. Only this request thread may reopen the pinned turn."""
            receipt = req.receipt
            self.server.answering.add(self.connection)
            if self._held_writer:
                enc, writer = self._held_encoder, self._held_writer
                receipt.send(self._start_sse)
                writer.reopen(receipt)
            else:
                enc = self._held_encoder = ResponsesEncoder(
                    receipt.response_id, req.model, reasoning=state.config.reasoning_summaries, files=req.files
                )
                writer = self._held_writer = _SseWriter(self, receipt)
                receipt.send(self._start_sse)
                writer.emit("response.created", {"response": enc.base()})
            done = threading.Event()
            cancelled = threading.Event()

            def heartbeat():
                while not done.wait(replay.OUTAGE_HEARTBEAT_S):
                    writer.emit("response.in_progress", {"response": enc.base()})
                    if receipt.disconnected and not (self._live and self._live.readers):
                        cancelled.set()
                        return

            thread = threading.Thread(target=heartbeat, name="dot-bridge-outage", daemon=True)
            thread.start()
            end = None
            try:
                while True:
                    now = time.monotonic()
                    if end is None or now >= end:
                        # A slow receipt read can consume part of the budget we are measuring.
                        # Use this deadline to wake the handler. Only the receipt can confirm expiry.
                        remaining = replay.MAX_OUTAGE_S - receipt.outage_seconds()
                        if remaining <= 0:
                            raise receipt.blocked()
                        end = now + remaining
                    retry = min(now + replay.OUTAGE_RETRY_S, end)
                    while True:
                        if self.server.closing.is_set():
                            raise _gateway_stops()
                        if cancelled.is_set() or (self._disconnected() and not (self._live and self._live.readers)):
                            raise _GenerationCancelled("Client disconnected.")
                        remaining = retry - time.monotonic()
                        if remaining <= 0:
                            break
                        cancelled.wait(min(remaining, 0.2))
                    if time.monotonic() >= end:
                        continue
                    try:
                        self.server.check_admission()
                        with request_deadline(end, cancel=cancelled):
                            return reopen()
                    except BridgeError as exc:
                        if not exc.details.get("outage"):
                            raise
            finally:
                done.set()
                thread.join()

        def _open_attempt(self, log, reason, pctx, bundle, req, *, exchanges, queue_ms=None, **kwargs):
            def open_worker():
                credits = billing_of(kwargs["plane"])
                req.account_use = lambda kind: shares.use(
                    pctx.name,
                    kind if credits == "dot" and kind in ("hedge", "compact", "title", "summary") else credits,
                )
                ex = state.bridge.open(pctx, bundle, req, **kwargs)
                try:
                    exchanges.callback(ex.close)
                except BaseException:
                    ex.close()
                    raise
                return ex

            with worker_timings() as timings:
                log.setdefault("_attempts", []).append((reason, timings))
                try:
                    self.server.check_admission()
                    deadline = min(time.monotonic() + replay.CIRCUIT_WAIT_S, current_deadline() or float("inf"))
                    # A pool may do an immediate lookup on the original POST.
                    # Keep that first 503, hold subsequent streaming requests only.
                    hold = (
                        req.stream
                        and req.wire == "responses"
                        and req.receipt
                        and bool(req.receipt.data)
                        and len(log["_attempts"]) == 1
                    )
                    for attempt in range(3):
                        try:
                            ex = open_worker()
                            break
                        except BridgeError as exc:
                            if hold and exc.details.get("outage"):
                                ex = self._hold_reconciliation(req, open_worker)
                                break
                            wait = getattr(exc, "retry_after", None)
                            if (
                                attempt == 2
                                or exc.code != "upstream_unavailable"
                                or exc.details.get("local") is not True
                                or exc.details.get("circuit") != "attach"
                                or not getattr(exc, "before_dispatch", False)
                                or not isinstance(wait, (float, int))
                                or not 0 < wait <= deadline - time.monotonic()
                            ):
                                raise
                            log["replay_outcome"] = "attach_circuit_wait"
                            time.sleep(wait)
                    ex.timings = timings
                    return ex
                finally:
                    if queue_ms is not None:
                        record_queue_wait(timings, admission_ms=queue_ms)

        def _serve_pool(self, principal, req, log, started, environment, body):
            response_id = self._response_id(req)
            cfg = self._router.config
            attempts = len(cfg.members) * (2 if req.model in cfg.model_routes else 1)
            first = self._router
            second_payer = bool(config.codex_fallback_model and first is state.dot_pool)
            attempts += second_payer
            for remaining in reversed(range(attempts)):
                # Each round begins with Dot. Only the round itself may choose the other credits, and counts them.
                self._router = first
                self._pool_attempts_left = remaining
                self._retrying_pool = False
                try:
                    return self._serve_pool_attempt(
                        principal,
                        req,
                        log,
                        started,
                        environment,
                        body,
                        response_id,
                    )
                except _RetryPoolMember:
                    if self._opened:
                        self._held_encoder, self._held_writer = self._opened

        def _serve_pool_attempt(self, principal, req, log, started, environment, body, response_id):
            router = self._router
            self._pool_portable = False

            def note_portability(can_move):
                self._pool_portable = can_move

            def use_router(codex):
                nonlocal router
                router = self._router = state.codex_pool if codex else state.dot_pool
                plane = "subagent" if codex else "worker"
                log.update(plane=plane, billing=billing_of(plane))
                self._rpc = None  # What one payer answered says nothing about the other one.
                windows.clear()
                largest.clear()
                return router

            deadline = started + config.worker_turn_timeout_s
            refused = []
            receipts = []
            submissions = dict(sent=0, refused=0)
            windows = {}
            largest = {}
            fallback = None
            if config.codex_fallback_model and router is state.dot_pool:
                from .pool_credits import Fallback

                fallback = Fallback(
                    config.codex_fallback_model,
                    use_router,
                    shares,
                    config.codex_daily_limit,
                    is_open=state.second_payer_open,
                    turn_s=config.worker_turn_timeout_s,
                )

            def uses_codex(member):
                return router.limits_for(member.profile.codex_home) is codex_limits

            from .auth import revoked_sign_in

            read_rows = partial(self._catalog_rows, live_only=True) if req.builtin_family else self._catalog_rows

            def compatible(member, candidate, *, cached_only=False):
                from .model_health import refused_models

                ctx = member.profile
                if revoked_sign_in(ctx.codex_home):
                    return False
                bundle = dispatcher._get_clients(ctx)
                try:
                    member.verify_account(_account_id(bundle, member))
                    if not uses_codex(member) and candidate.model in refused_models(ctx.codex_home):
                        return False
                    rows = read_rows(principal, ctx, bundle, candidate.model, cached_only=cached_only)
                    aliases = profile_aliases(ctx.codex_home)
                    model, effort, size, _ = resolve_model(
                        aliases, candidate.model, candidate.effort, candidate.context_window
                    )
                    if (model, effort, size) != (candidate.model, candidate.effort, candidate.context_window):
                        return False
                    if self._model_alias:
                        requested = self._model_alias.split("->")[0]
                        resolved = resolve_model(aliases, requested, candidate.effort, candidate.context_window)
                        if resolved[3] and resolved[:3] != (model, effort, size):
                            return False
                    row = self._validate_generation(rows, candidate, aliases)
                    window = candidate.context_window
                    if not row or (window and window > worker_window(row)):
                        return False
                    largest[(member.account, model)] = worker_window(row)
                    if window is None:
                        window = worker_window(row, standard=config.default_context_window == "default")
                    windows[(member.account, model)] = window
                    return True
                except (AuthError, ProfileIsolationError, ValidationError):
                    return False

            def member_window(ctx, bundle, model, effort, first=None):
                rows = [base_rows(r) for r in read_rows(principal, ctx, bundle, model)]
                row = ModelCatalog.validate_any(rows, model, effort)
                window = row and worker_window(row, standard=not first and config.default_context_window == "default")
                if window and first:
                    window = min(window, first)
                if not window:
                    raise BridgeError(
                        "The catalog has no window for the replacement worker. Retry the same request when the catalog is available.",
                        code="catalog_busy",
                    )
                return window

            if self._route == _Route.COUNT:
                log["route"] = "local"
                models = [req]
                if rule := router.config.model_routes.get(req.model):
                    models.append(replace(req, model=rule.model, effort=rule.effort))
                members = self._catalog_members(
                    router.config.members, lambda member: "codex" if uses_codex(member) else "dot"
                )
                if members and all(pause for _, pause in members):
                    raise min((pause for _, pause in members), key=gateway_share.ShareLimit.next_opening)
                for candidate in models:
                    if any(compatible(member, candidate) for member, pause in members if not pause):
                        log.update(model=candidate.model, effort=candidate.effort)
                        self._send_count(log, started)
                        return
                raise ValidationError("No pool member offers this model. Check /v1/models.", code="model_not_found")

            def log_refusal(winner):
                if refused:
                    ctx, bundle, fields, exc = refused.pop()
                    self._record_ledger(
                        ctx,
                        bundle,
                        **fields,
                        status="refused",
                        error_code=exc.code,
                        winner=winner,
                        wall_ms=int((time.monotonic() - started) * 1000),
                    )

            def settle(attempt, waited):
                ctx = attempt.member.profile
                bundle = dispatcher._get_clients(ctx)
                request = attempt.request
                request.account_scope = _account_id(bundle, attempt.member)
                attempt.member.verify_account(request.account_scope)
                with replay.claim(ctx.codex_home, attempt.receipt_key, expire=False, recover_missing=True) as prior:
                    prior.pooled = ctx.name
                    if not prior.data or prior.data.get("state") == "frontier":
                        return "unsent"
                    # A settled answer also carries the old input boundary. Keep checking that
                    # fence when the new key could repeat a managed command.
                    if prior.data.get("state") == "complete" and prior.data.get("phase") != "terminal":
                        return "ended"
                    return state.bridge.settle_prior(
                        ctx, bundle, request, attempt.principal_id, prior, deadline, waited
                    )

            def attempt_once(attempt, resume=False):
                """One attempt on one member. An error says what its receipt proves about the turn."""
                held = []
                try:
                    return submit(attempt, resume, held)
                except (BridgeError, OSError) as exc:
                    if not held and getattr(exc, "code", None) == "conversation_conflict":
                        # A live writer owns the receipt, or it is closed. Only what it records can prove anything.
                        raise
                    # Without the receipt, a first attempt has sent nothing, and a repeat knows nothing.
                    saved = held[0].data if held else {"unread": True} if resume else {}
                    if (saved and not replay.undispatched(saved)) or getattr(exc, "turn_closed", None):
                        raise
                    if not isinstance(exc, BridgeError):
                        error = BridgeError(
                            "Cannot open the receipt store. This attempt sent nothing. Retry the same request.",
                            code="server_busy",
                        )
                        error.reason, error.retry_after, error.__cause__ = "receipt_store", 1, exc
                        exc = error
                    # A rebuild drops the original turn before it prepares the next one.
                    exc.turn_closed = "dropped" if saved.get("rebuilt") else "unsent"
                    raise exc from exc.__cause__

            def submit(attempt, resume, held):
                nonlocal response_id
                member = attempt.member
                ctx = member.profile
                bundle = dispatcher._get_clients(ctx)
                request = attempt.request
                request.account_scope = _account_id(bundle, member)
                member.verify_account(request.account_scope)
                codex = uses_codex(member)
                plane = "subagent" if codex else "worker"
                log.update(plane=plane, billing=billing_of(plane))
                if codex:
                    self._codex_ticket = (
                        codex_limits.ticket(ctx.codex_home) if resume else codex_limits.admit(ctx.codex_home)
                    )
                    self._codex_quota, self._codex_member = getattr(bundle, "quota", None), ctx.codex_home
                    self._codex_profile = ctx.name
                else:
                    self._codex_profile = self._codex_quota = self._codex_member = self._codex_ticket = None
                window = windows.get((member.account, request.model), request.context_window)
                first, room = request.first_window, largest.get((member.account, request.model))
                if first and room:
                    window = min(first, room)
                # A selected catalog default must not override a paused or saved worker.
                # Only a window supplied by the request belongs in request.context_window.
                request.new_window = (
                    (lambda: window)
                    if window
                    else partial(member_window, ctx, bundle, request.model, request.effort, first)
                )
                request.full_history = bool(self._order) or attempt.failover or request.untrimmed
                # A repeat can read a saved answer without consulting a changed catalog.
                if request.full_history and not resume:
                    from .provider_bridge import move_budget_chars, render_transcript

                    # A migration may never rely on a trimmed bootstrap transcript.
                    render_transcript(
                        request.items,
                        reason="history",
                        max_chars=move_budget_chars(window or request.new_window()),
                        require_full=True,
                    )
                request.files = state.files.scope(principal.principal_id, member.account)
                if resume:
                    refused.clear()
                else:
                    log_refusal(False)
                # Reserve cleanup before entering the member receipt or admitting any work.
                claim = claims.enter_context(ExitStack())
                try:
                    receipt = claim.enter_context(
                        replay.claim(
                            ctx.codex_home,
                            attempt.receipt_key,
                            recover_missing=resume,
                            retry_terminal=attempt.retry_terminal,
                        )
                    )
                    held.append(receipt)
                    receipts.append(receipt)
                    request.receipt = receipt
                    receipt.pooled = member.profile.name
                    member.verify_account(_account_id(bundle, member))
                    self._forget_limited(receipt, request)
                    if receipt.data.get("state") == "frontier":
                        # It counts lookups before a submission. Nothing was sent.
                        receipt.rejected()
                    if "settled_text" in receipt.data:
                        receipt.render_settled(request, self._messages)
                    saved = receipt.data
                    response_id = (not self._limit and saved.get("response_id")) or response_id
                    receipt.response_id = response_id
                    receipt.output_format = replay.text_format(request, self._messages)
                    if saved.get("state") == "complete" or "terminal_limit" in saved:
                        return receipt
                    if attempt.completed and saved.get("state") in ("active", "submitting"):
                        # The historical pointer blocks resubmission even if the old service state is unknown.
                        # A late verified completion may still supply the original answer.
                        asb = state.bridge.state(ctx, bundle).pool.asb
                        result = replay._operator_lookup(ctx.codex_home, asb, saved.copy())
                        if result.status == "completed" and receipt.retire(
                            result, asb=asb, thread=replay.saved_thread(ctx.codex_home, saved), require_proof=True
                        ):
                            if "settled_text" in receipt.data:
                                receipt.render_settled(request, self._messages)
                            if receipt.data.get("state") == "complete":
                                return receipt
                        action = receipt.command()
                        error = BridgeError(
                            f"A later request replaced this turn. Run {action} to check the original result.",
                            code="conversation_conflict",
                            details={"operator_action": action},
                        )
                        error.reason = "receipt_superseded"
                        raise error
                    if attempt.completed or (
                        (resume or saved)
                        and not (
                            (saved.get("state") == "active" and saved.get("turn_id"))
                            or (saved.get("state") == "submitting" and saved.get("key"))
                        )
                    ):
                        raise pool.PoolError("pool_uncertain")
                    self._check_credit_submission(codex, saved, request)
                    if not self._producer:
                        self._producer = state.concurrency_sem.acquire(False)
                        if not self._producer:
                            busy = BridgeError("Server busy. Retry after one second.", code="server_busy")
                            busy.before_dispatch = True
                            busy.retry_after = 1
                            raise busy
                    fields = dict(
                        plane=plane,
                        model=request.model,
                        response_id=response_id,
                        account=member.account,
                        pool=router.config.id,
                        surface=req.wire,
                        attempt_id=self._attempt_id(member.account),
                        reason="failover" if attempt.failover else "primary",
                    )
                    if not saved:
                        self._record_ledger(ctx, bundle, **fields, status="started", winner=True)
                    submissions["sent"] += 1
                    try:
                        ex = self._open_attempt(
                            log,
                            fields["reason"],
                            ctx,
                            bundle,
                            request,
                            principal_id=attempt.principal_id,
                            plane=plane,
                            exchanges=claim,
                            pool_admission=not saved,
                            resume_only=bool(saved),
                        )
                    except replay.AnswerRecovered:
                        submissions["refused"] += 1  # The turn is over, and its answer is here.
                        if "settled_text" in receipt.data:
                            receipt.render_settled(request, self._messages)
                        return receipt
                    except BridgeError as exc:
                        submissions["refused"] += replay.undispatched(receipt.data) or pool_credits.nothing_began(exc)
                        if isinstance(exc, PolicyRefusal):
                            if not exc.replayed:
                                refused.append((ctx, bundle, fields, exc))
                            raise
                        if resume and attempt.retry_terminal and receipt.detached():
                            # The member may refuse to attach a worker while its turn history remains readable.
                            asb = state.bridge.state(ctx, bundle).pool.asb
                            if receipt.settle(ctx.codex_home, asb, deadline, wait=False) is None:
                                if "settled_text" in receipt.data:
                                    receipt.render_settled(request, self._messages)
                                if receipt.data.get("state") == "complete":
                                    return receipt
                                exc.turn_closed = "dropped"
                                raise
                        if replay.undispatched(receipt.data):
                            # Nothing of this attempt went out. Free the member for another choice.
                            held[0] = SimpleNamespace(data=receipt.data)
                            receipt.rejected()
                        elif not saved and (
                            getattr(exc, "before_dispatch", False)
                            or (
                                getattr(exc, "submission", None) == "rejected"
                                and not getattr(exc, "output_seen", False)
                            )
                        ):
                            receipt.rejected()
                        if not saved and receipt.data.get("state") not in ("submitting", "active"):
                            fields["diagnostics"] = dict(log["_attempts"][-1][1])
                            refused.append((ctx, bundle, fields, exc))
                        raise
                    return ex
                except BaseException:
                    # A refused member must release its receipt before the next attempt.
                    claim.close()
                    raise

            with ExitStack() as claims:
                claims.callback(log_refusal, True)

                run = None
                ex = None

                def free(rest, idle):
                    shares.end_place(run, rest, idle)
                    if idle:
                        state.limit_waits.place_freed()

                def end_run():
                    if ex is None or isinstance(ex, replay.Receipt):
                        # Nothing of this request runs at the service only if no receipt is open and each submission
                        # was provably refused. A receipt alone is closed by a weaker word.
                        still = any(r.data.get("state") in ("submitting", "active") for r in receipts)
                        free(False, not still and submissions["sent"] == submissions["refused"])
                        return
                    handle = ex.handle

                    def over():
                        # A reader that lost its stream proves nothing about the turn.
                        done = handle.status == "completed"
                        words = (getattr(handle, name, False) for name in ("closed_by_service", "stop_confirmed"))
                        free(done, done or any(word is True for word in words))

                    # A turn holds its place while it runs or waits for a tool, also after its client has left.
                    handle.when_over(over)

                def admit_member(member, conversation, *, require_open_account=False):
                    subjects = [("client", principal.client_name)] if principal.client_name else []
                    nonlocal run
                    codex = uses_codex(member)
                    if run is None:
                        run = secrets.token_hex(16)
                        claims.callback(end_run)
                    subjects.append(gateway_share.CODEX if codex else ("account", member.profile.name))
                    if self._limit and self._disconnected():
                        # It waited, and its client left while it asked again. Nobody would read the answer.
                        raise _GenerationCancelled("The client left while its request waited.")
                    if codex and router is state.codex_pool:
                        if state.limit_waits.ahead(self._limit, self._started) > router.free_slots():
                            # It took the slot first, but others have waited longer. Else the oldest waits longest.
                            busy = pool.PoolError()
                            busy.reason, busy.before_dispatch = "pool_capacity", True
                            busy.slots = sum(codex_slots(m) for m in router.config.members)
                            state.limit_waits.place_freed()
                            raise busy
                        state.limit_waits.admitted(self._limit)
                    shares.admit(
                        subjects,
                        conversation,
                        run=run,
                        require_open_account=require_open_account,
                        account=member.profile.name,
                    )

                def admit_continuation(member, conversation):
                    try:
                        admit_member(member, conversation)
                    except gateway_share.AccountPaused:
                        codex = uses_codex(member)
                        # Only a pending result or reconciliation can enter here. A fresh submission
                        # still needs a separate claim at start_turn, including a rebuilt worker.
                        subjects = [("client", principal.client_name)] if principal.client_name else []
                        if codex:
                            subjects.append(gateway_share.CODEX)
                        shares.admit(subjects, conversation, run=run if codex else None)

                def leave(attempt, conversation):
                    if req.continue_only:
                        raise pool.PoolError("pool_replay_required")
                    ctx = attempt.member.profile
                    bundle = dispatcher._get_clients(ctx)
                    attempt.request.account_scope = _account_id(bundle, attempt.member)
                    attempt.member.verify_account(attempt.request.account_scope)
                    state.bridge.leave_paused(ctx, bundle, attempt.request, attempt.principal_id)
                    # Another client can have made this call. Its next request goes on with its whole history.
                    index = next(i for i, m in enumerate(router.config.members) if m is attempt.member)
                    state.emit_access_log({"event": "open_call_left", "conv": log.get("conv"), "pool_index": index})
                    if not uses_codex(
                        attempt.member
                    ):  # The other number counts over all accounts, and the conversation keeps its place.
                        shares.leave(("account", ctx.name), conversation)

                def first_window(attempt):
                    ctx = attempt.member.profile
                    bundle = dispatcher._get_clients(ctx)
                    attempt.request.account_scope = _account_id(bundle, attempt.member)
                    return state.bridge.worker_window(ctx, bundle, attempt.request, attempt.principal_id)

                def signed_out(member):
                    if revoked_sign_in(member.profile.codex_home):
                        return True
                    try:
                        _account_id(dispatcher._get_clients(member.profile), member)
                    except AuthError:
                        return True
                    return False

                def largest_window(member, candidate):
                    key = member.account, candidate.model
                    if key not in largest:
                        compatible(member, replace(candidate))
                    return largest.get(key)

                def fits(request, tokens):
                    from .provider_bridge import move_budget_chars, render_transcript

                    try:
                        render_transcript(
                            request.items, reason="history", max_chars=move_budget_chars(tokens), require_full=True
                        )
                    except ValidationError:
                        return False
                    return True

                with router.dispatch(
                    req,
                    share_identity=self._share_identity if self._order else None,
                    on_portability=note_portability if self._order else None,
                    fallback=fallback,
                    marks=self._marks if self._order else None,
                    admit_member=admit_member,
                    admit_continuation=admit_continuation,
                    admit_incoming=partial(admit_member, require_open_account=True),
                    move_compatible=partial(compatible, cached_only=True),
                    waited=bool(self._limit and self._limit.all_accounts),
                    client_home=self._client_home,
                    leave=leave,
                    windows=pool.Windows(first_window, largest_window, fits),
                    starts_anew=self._starts_anew,
                    signed_out=signed_out,
                    refusal_history=self._refusals,
                    principal_id=principal.principal_id,
                    submit=attempt_once,
                    compatible=compatible,
                    reattach=lambda attempt: attempt_once(attempt, True),
                    settle=settle,
                    full_history=not req.previous_response_id,
                    artifact_account=self._artifact_account,
                    environment=environment,
                    pinned_profile=principal.profile,
                    identity=replay.request_identity(req, self.headers),
                    payload_digest=replay.payload_digest(req, body, messages=self._messages),
                    deadline=deadline,
                ) as turn:
                    ex = turn.exchange
                    self._turn_exclusions = turn.wait_exclusions
                    self._turn_did_nothing = None if self._codex_route() and not self._order else turn.forget
                    if fallback and fallback.reason:
                        reason = fallback.why()
                        log.update(fallback_from="worker", fallback_reason=reason)
                        self._second_payer = {
                            "x-dot-bridge-fallback-from": "worker",
                            "x-dot-bridge-fallback-reason": reason,
                        }
                    if turn.placement_reason:
                        log["placement_reason"] = turn.placement_reason
                        if instance:
                            activity.last_placement = f"{log.get('conv') or 'Conversation'} to {turn.member.profile.name}: {turn.placement_reason}"
                    if turn.restarted:
                        ex.recovery = "isolated_rebuild"
                    current = router.config
                    log.update(pool_revision=current.revision[:16], pool_index=current.members.index(turn.member))
                    if isinstance(ex, replay.Receipt):
                        log.update(route="local", replay_outcome="invalid")
                        if "terminal_limit" in ex.data:
                            turn.finish(
                                error_code=ex.data["terminal_limit"].get("code", dot_limits.WORKER), output_items=()
                            )
                            self._replay(ex, log, started)
                            return
                        items = ex.response_items()
                        turn.finish(
                            response_id=ex.data.get("response_id"),
                            pending=tuple(i["call_id"] for i in items or () if i.get("call_id")),
                            output_items=items,
                        )
                        self._replay(ex, log, started)
                        return
                    turn.note_window(ex.session.requested.get("context_window"), named=bool(req.context_window))
                    if turn.reduced:
                        log["context_window_reduced"] = "{}-to-{}".format(*turn.reduced)
                    ctx = turn.member.profile
                    log["_home"] = ctx.codex_home
                    self._deliver(
                        ex,
                        turn.attempt.request,
                        log,
                        started,
                        ctx,
                        dispatcher._get_clients(ctx),
                        response_id,
                        {"fallback_from": req.model, "fallback_reason": "pool_model_route"}
                        if turn.attempt.request.model != req.model
                        else {},
                        account=turn.member.account,
                        retry=bool(turn.attempt.failover or ex.mode == "resume"),
                        attempt_id=self._attempt_id(turn.member.account),
                        turn=turn,
                    )
                    if not turn.attempt.keyed:
                        turn.attempt.request.receipt.rejected()

        def _serve_local_title(self, req: ProviderRequest, title: str, log: dict[str, Any], started: float) -> None:
            enc = ResponsesEncoder(f"resp_{secrets.token_hex(12)}", req.model, reasoning=False)
            item = {
                "type": "message",
                "role": "assistant",
                "id": f"msg_{secrets.token_hex(10)}",
                "status": "completed",
                "content": [{"type": "output_text", "text": title, "annotations": []}],
            }
            enc.output.append(item)
            events, result = enc.completed(provider_usage({}))
            hdrs = {"x-dot-bridge-route": "local", "x-dot-bridge-billing": "none"}
            if req.stream:
                self._start_sse(hdrs)
                writer = _SseWriter(self)
                writer.emit("response.created", {"response": enc.base()})
                for kind, data in output_events(item):
                    writer.emit(kind, data)
                for kind, data in events:
                    writer.emit(kind, data)
            else:
                self._send_json(200, result, hdrs)
            self._log_generation(log, started, status=200, route="local", billing="none")

        def _serve_worker(
            self,
            principal: TokenPrincipal,
            body: dict[str, Any],
            req: ProviderRequest,
            plane: str,
            log: dict[str, Any],
            started: float,
            row_sets: list[list[dict[str, Any]]] | None,
            aliases: dict,
            pctx: ProfileContext,
            bundle: Any,
            account: str,
            *,
            exchanges: ExitStack,
            model_retry: bool = False,
        ) -> None:
            requested_window = req.context_window
            preferred = self.headers.get("x-dot-bridge-preferred-model")
            omitted = not body.get("model")
            if not self._order and plane == "worker" and (preferred == req.model or omitted):
                from .model_health import refused_models, selected_default

                preferred = req.model
                saved = req.receipt.data if req.receipt else {}
                if not saved:
                    req.model = selected_default(pctx.codex_home, preferred) if preferred else preferred
                    if omitted and req.model in refused_models(pctx.codex_home):
                        self._generation_error(
                            BridgeError(
                                "This account refused its default model. Name an available model.",
                                code="model_unavailable",
                            ),
                            log,
                            started,
                        )
                        return
                elif saved.get("preferred_model") == preferred:
                    req.model = saved["selected_model"]
                if req.receipt and req.model != preferred:
                    req.receipt.model_selection = (preferred, req.model)
            try:
                if not req.model:
                    raise ValidationError("model is required (or start the gateway with --default-model).")
                if row_sets is None:
                    row_sets = self._catalog_rows(principal, pctx, bundle, req.model)
                row = self._validate_generation(row_sets, req, aliases, pctx.codex_home)
                if req.context_window is None:
                    req.context_window = worker_window(
                        row, standard=config.default_context_window == "default", dot=plane == "worker"
                    )
            except BridgeError as exc:
                self._generation_error(exc, log, started, route="local")
                return
            fallback: dict[str, str] = {}
            response_id = self._response_id(req)
            reattaching = bool(req.receipt and req.receipt.data and req.receipt.data.get("state") != "frontier")
            if req.receipt:
                response_id = (not self._limit and req.receipt.data.get("response_id")) or response_id
                req.receipt.response_id = response_id
                req.receipt.output_format = replay.text_format(req, self._messages)
            self._codex_quota = getattr(bundle, "quota", None) if plane == "subagent" else None
            self._codex_profile = pctx.name
            attempt_id = (req.receipt.data.get("attempt_id") if req.receipt else None) or self._attempt_id("primary")
            meta = dict(account=account, surface=req.wire, attempt_id=attempt_id, winner=True)
            if not reattaching:
                self._record_ledger(
                    pctx, bundle, plane=plane, status="started", model=req.model, response_id=response_id, **meta
                )

            def refused(error, winner=True):
                # An uncertain dispatch is still open. Its eventual terminal owns the attempt.
                if isinstance(error, PolicyRefusal):
                    if error.replayed:
                        return
                elif reattaching or (req.receipt and req.receipt.data.get("state") in ("submitting", "active")):
                    return
                self._record_ledger(
                    pctx,
                    bundle,
                    plane=plane,
                    model=req.model,
                    response_id=response_id,
                    status="refused",
                    **(meta | dict(winner=winner)),
                    diagnostics=dict(log["_attempts"][-1][1]),
                    error_code=error.code,
                    wall_ms=int((time.monotonic() - started) * 1000),
                )

            queue = state.worker_queues.setdefault(pctx.codex_home, replay.WorkerQueue())

            def admit(queue_ms=None):
                if req.receipt:
                    req.receipt.attempt_id = attempt_id
                return self._open_attempt(
                    log,
                    attempt_id,
                    pctx,
                    bundle,
                    req,
                    principal_id=principal.principal_id,
                    plane=plane,
                    queue_ms=queue_ms,
                    exchanges=exchanges,
                )

            wait_until = min(started + min(2.0, state.config.worker_turn_timeout_s), current_deadline() or float("inf"))
            queued = (
                plane == "worker"
                and not reattaching
                and not dot_limits.forced()
                and not dot_limits.health(pctx.codex_home)
                and state.dot_limited(pctx.codex_home)
                and not any(
                    item.get("type") in ("function_call_output", "custom_tool_call_output") for item in req.items[-1:]
                )
            )
            try:
                try:
                    if queued:
                        before = time.monotonic()
                        with queue.slot(wait_until, None) as available:
                            elapsed = int((time.monotonic() - before) * 1000)
                            if not available:
                                spans = {}
                                record_queue_wait(spans, admission_ms=elapsed)
                                log["_attempts"] = [(attempt_id, spans)]
                                from .worker_plane import DotWorkerLimitError

                                raise DotWorkerLimitError("Dot worker limit reached. Retry shortly.", retry_after=2)
                            ex = admit(elapsed)
                    else:
                        ex = admit()
                except UsageLimitExceededError as limit:
                    if (
                        queued
                        or reattaching
                        or dot_limits.forced()
                        or dot_limits.retry_fields(limit)
                        or getattr(limit, "submission", None) == "started"
                        or limit.code != "dot_worker_limit"
                        or state.config.fallback_plane != "none"
                    ):
                        raise
                    if limit.retry_after and limit.retry_after > wait_until - time.monotonic():
                        raise
                    before = time.monotonic()
                    with queue.slot(wait_until, limit.retry_after) as available:
                        elapsed = int((time.monotonic() - before) * 1000)
                        if not available:
                            spans = log["_attempts"][-1][1]
                            record_queue_wait(spans, admission_ms=elapsed)
                            raise
                        refused(limit, False)
                        attempt_id = "retry"
                        meta.update(attempt_id=attempt_id, reason="retry")
                        ex = admit(elapsed)
            except (WorkerUnavailable, UsageLimitExceededError) as exc:
                target = state.config.fallback_plane
                if (
                    reattaching
                    or self._order
                    or target in ("none", plane)
                    or exc.code == dot_limits.WORKER
                    and (target == "subagent" or dot_limits.retry_fields(exc))
                    or req.cloud_alias
                    or req.has_media
                    or req.has_attachments
                    or state.bridge.environment_for(req).own_tools
                ):
                    self._generation_error(exc, log, started, route=None, on_refusal=refused)
                    return
                try:
                    if billing_of(target) == "dot":
                        check_dot_tier(body.get("service_tier"))
                except ValidationError as tier_error:
                    self._generation_error(tier_error, log, started, on_refusal=refused)
                    return
                refused(exc, False)
                attempt_id = "failover"
                meta.update(attempt_id=attempt_id, reason="failover")
                if req.receipt:
                    req.receipt.attempt_id = attempt_id
                fallback = {"fallback_from": plane, "fallback_reason": exc.code}
                log.update(fallback)
                if target == "room":
                    self._serve_room(
                        principal, body, req, log, started, project_id=None, fallback=fallback, response_id=response_id
                    )
                    return
                try:
                    ex = self._open_attempt(
                        log,
                        "failover",
                        pctx,
                        bundle,
                        req,
                        principal_id=principal.principal_id,
                        plane=target,
                        exchanges=exchanges,
                    )
                except BridgeError as exc2:
                    self._generation_error(exc2, log, started, on_refusal=refused)
                    return
            except BridgeError as exc:
                self._generation_error(exc, log, started, on_refusal=refused)
                return
            try:
                alternative = self._deliver(
                    ex,
                    req,
                    log,
                    started,
                    pctx,
                    bundle,
                    response_id,
                    fallback,
                    account=account,
                    retry=model_retry or reattaching or bool(fallback) or attempt_id != "primary",
                    attempt_id="rebuild" if req.receipt and req.receipt.data.get("rebuilt") else attempt_id,
                )
            finally:
                queue.released()
            if alternative:
                if req.receipt:
                    req.receipt.rejected()
                    req.receipt.model_selection = (preferred, alternative)
                self._rpc = None
                log.pop("reason", None)  # It belongs to the refused attempt, whose row is written.
                req.model = alternative
                req.context_window = requested_window
                self._serve_worker(
                    principal,
                    body,
                    req,
                    plane,
                    log,
                    started,
                    row_sets,
                    aliases,
                    pctx,
                    bundle,
                    account,
                    exchanges=exchanges,
                    model_retry=True,
                )

        def _response_id(self, req):
            if self._limit:
                return self._limit.response_id
            return ("chatcmpl-" if req.wire == "chat" else "resp_") + secrets.token_hex(12)

        def _attempt_id(self, name):
            """Attempts of one response need their own names, or the ledger keeps only the last one."""
            if not self._limit:
                return name
            payer = f"-{self._order[self._credit_index][0]}" if self._order else ""
            return f"{name}-wait{self._limit.attempts}{payer}"

        def _disconnected(self):
            try:
                return bool(select.select([self.connection], [], [], 0)[0]) and not self.connection.recv(
                    1, socket.MSG_PEEK
                )
            except (OSError, ValueError):
                return True

        def _client_left(self, exc):
            """Whether this error comes from the connection to the client, and not from a file of ours."""
            return self._write_failed or self._sending_json or isinstance(exc, ConnectionError) or self._disconnected()

        def _abandoned(self):
            gone = self._disconnected()
            return self._live.abandoned(gone) if self._live else gone

        def _deliver(
            self, ex, req, log, started, pctx, bundle, response_id, fallback, *, account, retry, attempt_id, turn=None
        ):
            status, client_gone, usage = 200, False, {}
            failure = None
            published = partial_quota = False
            extra = {**turn.headers, **self._second_payer} if turn else {}
            if turn and turn.refusal:
                label = turn.member.profile.name
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", label):
                    label = turn.member.account[:12]
                extra["x-dot-bridge-limit"] = dot_limits.refusal_text(turn.refusal, routed=label)
            reason = "failover" if turn and turn.attempt.failover else "primary"
            keyed = turn.attempt.keyed if turn else req.receipt is not None

            def unrun_alternative(error):
                if (
                    self._order
                    or error.code != "model_unavailable"
                    or self._stream_started
                    or (
                        not turn
                        and (retry or fallback or self.headers.get("x-dot-bridge-preferred-model") != req.model)
                    )
                    or (
                        turn
                        and (
                            not self._pool_attempts_left
                            or self._artifact_account
                            or ex.environment.mode != "none"
                            or not pool._portable(self._limit_request[0])
                        )
                    )
                ):
                    return None
                from .dots_workers import settled
                from .model_health import refused_empty_turn, selected_default

                handle = ex.handle
                if keyed:
                    saved = req.receipt.data
                    if (
                        saved.get("state") != "active"
                        or saved.get("turn_id") != handle.turn_id
                        or saved.get("submitted")
                        or req.receipt.events
                        or req.previous_response_id
                    ):
                        return None
                if (
                    not getattr(handle, "session", None)
                    or ex._output_seen
                    or not refused_empty_turn(handle.session.pool.asb, handle.session, handle)
                    # The next model uses the same thread, so the service must have ended this turn first.
                    or not settled(handle.session, handle, threading.Event())
                ):
                    return None
                if turn:
                    from .model_health import refused_models

                    if req.model in refused_models(pctx.codex_home):
                        req.receipt.rejected()
                        self._retrying_pool = True
                        raise _RetryPoolMember
                    return None
                candidate = selected_default(pctx.codex_home, req.model)
                return candidate if candidate != req.model else None

            try:
                # Everything after admission runs under this try: the binding lock is released in close().
                if ex.mode not in ("continue", "resume"):
                    ex.handle.submitted_at = started
                ex.response_id = response_id
                if req.receipt and self._live and not turn:
                    live = self._live
                    ex.no_readers = lambda: not live.readers and (live.owner_gone or self._disconnected())
                ex = hedge.prepare(
                    ex,
                    ledger=getattr(bundle, "ledger", None),
                    profile=pctx.name,
                    client=analytics.current_client(),
                    client_home=self._client_home,
                    account=account,
                    pool=state.dot_pool.config.id if turn else None,
                    # A key suppresses racing even on the first, primary attempt.
                    seconds=0
                    if keyed or dot_limits.forced() or dot_limits.health(pctx.codex_home).get("state") == "refused"
                    else config.hedge_first_output,
                    started=started,
                    deadline=started + config.worker_turn_timeout_s,
                    disconnected=self._abandoned,
                    retry=retry or self.headers.get("x-stainless-retry-count", "0").strip() not in ("", "0"),
                    history=self._refusals,
                    attempt_id=attempt_id,
                    reason=reason,
                )
                if turn and req.receipt:

                    def publish_route():
                        # A client can use previous_response_id as soon as it sees the terminal.
                        # Commit affinity after the durable member receipt and before delivery.
                        nonlocal published
                        ex.close()
                        published = True
                        turn.finish(
                            response_id=response_id if req.store else None,
                            pending=tuple(ex.binding.calls),
                            output_items=self._output_items,
                        )

                    req.receipt.after_publish = publish_route
                if self._limit and self.headers.get("X-Dot-Bridge-Limit-Wait") == "1":
                    self._write_frame(b": dot-bridge admitted\n\n")
                ex.prime(state.config.confirm_wait_seconds if req.stream else DEFAULT_CONFIRM_WAIT)
                extra.update(hedge.race_headers(ex))
                hdrs = {**ex.headers(), **extra}
                # A terminal can arrive while collecting the confirmation fields, even with zero wait.
                early = ex.early_failure()
                if early is not None:
                    if self._order and ex.mode not in ("continue", "resume"):
                        # No earlier response accounted for calls on this new handle.
                        usage = ex.handle.usage
                        self._record_failed_credit(ex, usage)
                    self._check_ordered_refusal(ex.handle, early.code)
                    if early.code == "turn_timeout":
                        early = BridgeError(worker_timeout_message(config.worker_turn_timeout_s), code=early.code)
                    self._rpc = _rpc_fields(early)
                    failure = _for_client(early)
                    status = self._wire_status(_status_for(failure), failure)
                    if candidate := unrun_alternative(early):
                        return candidate
                    if failure.code == dot_limits.WORKER:
                        limit_wait.recorded(ex.handle)
                    if self._order and not ex._output_seen:
                        self._advance_credit(failure, ended=ex)
                    self._hold_limit(failure, response_id=response_id, admitted=True, ended=ex if turn else None)
                    self._send_classified_error(
                        failure,
                        {**extra, **hedge.queue_headers(ex.timings)},
                        empty_response=None if ex._output_seen else response_id,
                    )
                    return
                hdrs["x-dot-bridge-usage"] = "pending"
                if fallback:
                    hdrs["x-dot-bridge-fallback-from"] = fallback["fallback_from"]
                    hdrs["x-dot-bridge-fallback-reason"] = fallback["fallback_reason"]
                if req.wire == "messages":
                    usage = self._respond_messages(ex, req, hdrs)
                elif req.wire == "chat":
                    usage = self._respond_chat(ex, req, hdrs)
                else:
                    usage = self._respond_responses(ex, req, hdrs)
            except _PartialQuota:
                partial_quota = True
            except (_RetryPoolMember, limit_wait.Held):
                raise
            except Exception as exc:
                if isinstance(exc, OSError) and self._client_left(exc):
                    client_gone, status = True, 499
                    return
                ours = not isinstance(exc, BridgeError)
                if ours:
                    logging.getLogger(__name__).error("answer failed in the gateway: %s", type(exc).__name__)
                    exc = BridgeError(
                        "The gateway could not finish this answer. Send the same request again.", code="internal_error"
                    )
                self._rpc = _rpc_fields(exc)
                log["reason"] = refusal_reason(exc)
                failure = _for_client(exc)
                status = self._wire_status(_status_for(failure), failure)
                client_gone = failure.code not in ("model_unavailable", PolicyRefusal.code)
                if req.receipt and (ours or exc.reason == "gateway_closing"):
                    # The turn is well. Leave it to the repeat of this request.
                    client_gone = False
                if candidate := unrun_alternative(exc):
                    return candidate
                if self._stream_started and failure.code == PolicyRefusal.code:
                    self._refusals.remember()
                    if self._opened:
                        self._held_encoder, self._held_writer = self._opened
                    self._write_held_error(failure)
                elif not self._stream_started or self._limit:
                    self._send_classified_error(failure, extra)
                elif self._opened:
                    enc, writer = self._opened
                    writer.receipt = None
                    message = _rpc_message(self._rpc) if self._rpc else redact_text(str(failure))
                    for kind, data in enc.failed(failure.code, message)[0]:
                        writer.emit(kind, data)
                elif req.wire == "messages":
                    message = _rpc_message(self._rpc) if self._rpc else "Message interrupted. Check the prior result."
                    self._write_sse(json.dumps(anthropic.error_response(status, message)), event="error")
                else:
                    self._write_sse(
                        json.dumps(
                            {
                                "type": "error",
                                "error": {
                                    "message": _rpc_message(self._rpc)
                                    if self._rpc
                                    else "Output interrupted. Check the prior result.",
                                    "code": failure.code,
                                },
                            }
                        ),
                        event="error",
                    )
            finally:
                ex.close(client_gone=client_gone and (not req.receipt or status != 499))
                if ex.final_status is None and ex.handle.status == "failed":
                    ex.final_status, ex.error_code = "failed", ex.handle.error_code
                if failure is not None:
                    ex.error_code = failure.code
                    ex.final_status = ex.final_status or "failed"
                # A stream that waits for a window begins a new turn afterwards. It must not join the refused one.
                # A keyed retry must not turn an ordered partial answer into a fresh admission.
                ordered_output = bool(
                    self._order and ex.error_code and (ex._output_seen or self._produced_output(ex.handle))
                )
                codex_limit = ex.error_code in _CODEX_QUOTA_CODES and (
                    self._holding
                    and self._codex_route()
                    or self._order
                    and billing_of(ex.route) == "codex"
                    and (self._holding or ordered_output)
                )
                limited = codex_limit or ex.error_code == dot_limits.WORKER
                if limited and req.receipt and req.receipt.data.get("state") == "active":
                    fields = (
                        {"code": ex.error_code}
                        if codex_limit
                        else _limit_fields(getattr(ex.handle, "upstream_error", None), {})
                    )
                    req.receipt.save(
                        **(
                            req.receipt.data
                            | {"terminal_limit": fields, "partial_quota": partial_quota or ordered_output}
                        )
                    )
                self._finish_worker_log(ex, req, log, started, status, pctx, bundle, fallback, usage)
                self.server.answered(self.connection)
                if turn and not published:
                    if partial_quota and self._portable_worker(req):
                        # An unfinished answer adds no items to the request history on retry.
                        self._output_items = ()
                    # A refusal of the other credits ends a turn in the same way, and the next account can go on.
                    spent = self._codex_route() and ex.error_code in _CODEX_QUOTA_CODES
                    turn.finish(
                        response_id=response_id if req.store else None,
                        pending=tuple(ex.binding.calls),
                        output_items=()
                        if (ex.error_code == dot_limits.WORKER or spent or self._retrying_pool) and not ex._output_seen
                        else self._output_items
                        if status == 200
                        else None,
                        error_code=ex.error_code or ("client_disconnected" if client_gone else None),
                        repeatable=not ordered_output
                        and (
                            self._retrying_pool
                            or spent
                            and self._portable_worker(req)
                            or ex.error_code == dot_limits.WORKER
                            and (self._continuable(req) or partial_quota and self._portable_worker(req))
                        ),
                    )
                forget = turn.forget if turn else self._turn_did_nothing if self._mark else None
                if forget and ex.binding.calls and self._marks:
                    # Whoever brings the results of these calls goes on with this turn.
                    with suppress(BridgeError):
                        self._marks.paused(
                            turn.attempt_mark if turn else self._mark, [self._marks.call(c) for c in ex.binding.calls]
                        )
                if forget:
                    # A write to a client that left fails silently for a request with a receipt.
                    gone = client_gone or self._nobody_there or getattr(ex.req.receipt, "disconnected", False)
                    gone = gone or bool(self._live and self._live.owner_gone)
                    answered = ex.handle.status == "completed" and status == 200 and not gone
                    refused = self._codex_route() and ex.error_code in _CODEX_QUOTA_CODES
                    if answered or refused and not pool_credits.missing_proof(ex, ex.req.receipt):
                        # The client has its answer, or there is none. The same words again are a new message.
                        with suppress(BridgeError):
                            forget()

        def _finish_worker_log(
            self,
            ex: Any,
            req: ProviderRequest,
            log: dict[str, Any],
            started: float,
            status: int,
            pctx: ProfileContext,
            bundle: Any,
            fallback: dict[str, str],
            usage: dict[str, Any],
        ) -> None:
            fields = ex.log_fields()
            if ex.error_code:
                cause = getattr(ex.handle, "upstream_error", None)
                fields.update(self._rpc or _rpc_fields(cause))
                if isinstance(cause, BridgeError) and cause.code == ex.error_code:
                    log.setdefault("reason", refusal_reason(cause))
            if outcome := getattr(ex, "recovery", None) or getattr(req.receipt, "recovery", None):
                fields["replay_outcome"] = outcome
            if getattr(ex, "spare_timings", None) is not None:
                log.setdefault("_attempts", []).append(("hedge", ex.spare_timings))
            usage = usage or ex.response_usage
            fields.update(gateway_token_counts(usage))
            estimated = ex.final_status == "tool_pause" and not usage
            if estimated:
                fields["usage_pending"] = True
                usage = ex.pause_estimate
            if status == 200 and not req.stream and ex.error_code:
                status = _failure_status(_client_error_code(ex.error_code))
            code = ex.error_code
            if status == 499 or self._live and self._live.owner_gone:
                # The outcome says how the turn ended. The client did not get all of it.
                status, code = 499, code or "client_disconnected"
            self._log_generation(
                log, started, status=status, outcome=ex.final_status or "unknown", error_code=code, **fields
            )
            attempt = hedge.attempt_fields(ex)
            if self._order and (self._holding or self._router and self._retrying_pool):
                attempt["winner"] = False
            self._record_ledger(
                pctx,
                bundle,
                plane=fields["route"],
                **attempt,
                response_id=ex.response_id,
                model_calls=ex.model_calls or None,
                model_ms=ex.model_ms,
                turn_ms=(
                    int((time.monotonic() - ex.handle.submitted_at) * 1000)
                    if ex.final_status != "tool_pause" and hasattr(ex.handle, "submitted_at")
                    else None
                ),
                environment=fields["environment"],
                model=fields.get("effective_model") or req.model,
                effort=fields["confirmed_effort"] if fields["confirmed_effort"] != "unconfirmed" else req.effort,
                status=ex.final_status or "unknown",
                error_code=ex.error_code,
                failover_from=fallback.get("fallback_from"),
                wall_ms=int((time.monotonic() - started) * 1000),
                usage=usage,
                estimated_tokens=estimated,
            )

        def _outputs(self, ex, *, await_headers=False, show_reasoning=True):
            opened = time.monotonic()
            interval = min(state.keepalive_seconds(), replay.HEARTBEAT_S)
            delivered = False
            self.server.answering.add(self.connection)
            for out in ex.stream(min(interval, replay.POLL_S)):
                if ex.binding.fenced:
                    raise ConnectionAbortedError
                if self._live:
                    abandoned = self._abandoned()
                    # Do not publish an unread pause and leave a tool call running without a deadline.
                    while out.kind == "tool_call" and self._live.gone_at is not None and not abandoned:
                        if self.server.closing.wait(replay.POLL_S):
                            break
                        abandoned = self._abandoned()
                    if abandoned or (self.server.closing.is_set() and self._live.gone_at is not None):
                        ex.recovery = "reader_timeout"
                        now = time.monotonic()
                        ex.abandon(now - (self._live.gone_at or now))
                        raise ConnectionAbortedError
                if self.server.closing.is_set() and out.kind != "end":
                    raise _gateway_stops()
                if out.kind == "end" and out.status == "failed":
                    self._record_failed_credit(ex, out.usage)
                    self._check_ordered_refusal(ex.handle, out.code)
                if delivered and self._stream_started and out.kind == "end" and out.code in _WORKER_QUOTA_CODES:
                    # The one stream that ends without its last event, on purpose. A client asks again after such an
                    # end, and behind a pool the next account answers. A named limit would end its work for good.
                    # The row of this request names the code.
                    self.close_connection = self._answer_over = True
                    raise _PartialQuota
                if out.kind == "end" and out.code == PolicyRefusal.code and self._refusals:
                    self._refusals.remember()
                if (
                    state.dot_pool
                    and out.kind == "end"
                    and out.code == "model_unavailable"
                    and not self._stream_started
                    and not ex._output_seen
                ):
                    raise getattr(ex.handle, "upstream_error", None) or BridgeError(out.message, code=out.code)
                if out.kind == "end" and out.code == PolicyRefusal.code and not self._stream_started:
                    cause = getattr(ex.handle, "upstream_error", None)
                    raise cause if isinstance(cause, PolicyRefusal) else BridgeError(out.message, code=out.code)
                if out.kind == "end" and out.code == "turn_timeout":
                    out = replace(out, message=worker_timeout_message(config.worker_turn_timeout_s))
                if out.kind == "reasoning" and not show_reasoning:
                    # Hidden output leaves headers pending and the original heartbeat clock running.
                    out = Out("keepalive")
                if (
                    self._stream_started
                    and time.monotonic() - self._last_frame >= interval
                    or (
                        await_headers
                        and not self._stream_started
                        and out.kind == "keepalive"
                        and time.monotonic() - opened >= interval
                    )
                ):
                    yield Out("keepalive")
                if out.kind == "keepalive":
                    continue
                if (
                    self._order
                    and out.kind == "end"
                    and out.status == "failed"
                    and not delivered
                    and not ex._output_seen
                ):
                    if out.code == dot_limits.WORKER:
                        limit_wait.recorded(ex.handle)
                    cause = getattr(ex.handle, "upstream_error", None)
                    self._advance_credit(
                        cause
                        if isinstance(cause, BridgeError) and cause.code == out.code
                        else BridgeError(out.message or "Usage refused", code=out.code),
                        ended=ex,
                    )
                if (
                    out.kind == "end"
                    and out.status == "failed"
                    and ex.route != "subagent"
                    and _client_error_code(out.code) == dot_limits.WORKER
                    and not ex._output_seen
                ):
                    refusal = BridgeError(out.message or "Dot usage limit reached.", code=dot_limits.WORKER)
                    refusal.__cause__ = getattr(ex.handle, "upstream_error", None)
                    self._hold_limit(refusal, response_id=ex.response_id, admitted=True, ended=ex)
                if self._order and out.kind == "end" and out.status == "completed":
                    credit = billing_of(ex.route)
                    if credit == "codex":
                        run_policy.count(gateway_token_counts(out.usage).get("total_tokens"))
                    self._note_credit(credit, self._credit_reason, paid=self._credit_reason != "tool_continuation")
                if out.kind == "end":
                    self._nobody_there = self._disconnected()
                if out.kind == "end" and out.status == "completed" and self._codex_ticket:
                    codex_limits.served(self._codex_ticket)
                yield out
                delivered |= out.kind in ("text", "reasoning", "progress", "image_generation", "tool_call")
                if out.kind == "end":
                    return
            raise BridgeError("Worker stream ended early. Retry the same request.", code="stream_lost")

        def _respond_responses(self, ex: Any, req: ProviderRequest, hdrs: dict[str, str]) -> dict[str, Any]:
            enc = self._held_encoder or ResponsesEncoder(
                ex.response_id, req.model, reasoning=state.config.reasoning_summaries, files=req.files
            )
            receipt = getattr(req, "receipt", None)
            writer = self._held_writer or (_SseWriter(self, receipt, hdrs) if req.stream else None)
            if self._held_writer:
                if self._limit:
                    self._start_sse(hdrs)
                writer.reopen(receipt)
                enc.model, enc.files = req.model, req.files
                writer.headers = hdrs
                writer.emit("response.in_progress", {"response": enc.base()})
            usage: dict[str, Any] = {}
            result: dict[str, Any] = {}
            failed: tuple[str, str] | None = None
            pending_headers = writer is not None and not self._held_writer
            for out in self._outputs(ex, await_headers=pending_headers, show_reasoning=config.reasoning_summaries):
                if pending_headers:
                    # A run-start refusal can arrive after prime() returned a configuration signal.
                    # Keep HTTP 400 available until the first output or the scheduled heartbeat.
                    if out.kind == "end" and out.code == "model_unavailable":
                        cause = getattr(ex.handle, "upstream_error", None)
                        if isinstance(cause, BridgeError) and cause.code == out.code:
                            raise cause
                        raise BridgeError(out.message, code=out.code)
                    if receipt:
                        receipt.send(self._start_sse, hdrs)
                    else:
                        self._start_sse(hdrs)
                    writer.emit("response.created", {"response": enc.base()})
                    writer.emit("response.in_progress", {"response": enc.base()})
                    pending_headers = False
                    self._opened = enc, writer
                events: list[tuple[str, dict[str, Any]]] = []
                if out.kind in ("keepalive", "usage"):
                    if writer is not None:
                        progress = enc.base()
                        if out.kind == "usage":
                            progress["usage"] = provider_usage(out.usage)
                        writer.emit("response.in_progress", {"response": progress})
                    continue
                if out.kind == "text":
                    events = enc.text(out.key, out.text)
                elif out.kind in ("reasoning", "progress"):
                    # Environment progress travels as reasoning summary text: shown, never part of the reply.
                    events = enc.reasoning(out.key, out.text)
                elif out.kind == "tool_call" and out.item is not None:
                    events = enc.tool_call(out.item)
                elif out.kind == "image_generation":
                    # Keep only the active turn receipt. Recovery must verify the original image.
                    if writer:
                        writer.receipt = None
                    receipt = None
                    events = enc.image_generation(out.item)
                elif out.kind == "end":
                    usage = dict(out.usage)
                    if out.status == "completed":
                        events, result = enc.completed(provider_usage(usage))
                        if not any(i.get("type") == "image_generation_call" for i in enc.output):
                            self._output_items = enc.output
                        if not usage:
                            # The completion event and the buffered response share this object.
                            result["usage"] = None
                    else:
                        code = _client_error_code(out.code)
                        if code in ("dot_worker_limit", "upstream_unavailable"):
                            hdrs.setdefault("Retry-After", "2")
                        code, message, fields = self._turn_failure(ex, code, out.message, hdrs)
                        failed = (code, message)
                        # The coding client repeats most codes of a failed response. This one ends it with the text.
                        final = code == PolicyRefusal.code or code in _SHOWN_LIMITS
                        terminal_code = "invalid_prompt" if final else code
                        if code in _SHOWN_LIMITS:
                            fields = {**fields, "reason": code}
                        events, result = enc.failed(terminal_code, message, provider_usage(usage))
                        result["error"].update(fields)
                if writer is not None:
                    for kind, data in events:
                        writer.emit(kind, data)
            if writer is None:
                if usage:
                    hdrs["x-dot-bridge-usage"] = "reported"
                if failed is not None:
                    self._send_error(
                        _failure_status(failed[0]),
                        failed[1],
                        err_type="rate_limit_error" if failed[0] in _SHOWN_LIMITS else "api_error",
                        retryable=False if failed[0] in _SHOWN_LIMITS else None,
                        err_code=failed[0],
                        extra_headers=hdrs,
                        limit_fields=fields,
                    )
                else:
                    if receipt:
                        receipt.publish(hdrs, result)
                    self._send_json(200, result, hdrs)
            return usage

        def _start_outputs(self, ex, req, hdrs, send, *, show_reasoning):
            outputs = self._outputs(ex, await_headers=req.stream, show_reasoning=show_reasoning)
            if req.stream:
                first = next(outputs)
                send(self._start_sse, hdrs)
                return chain((first,), outputs)
            return outputs

        def _respond_messages(self, ex, req, hdrs):
            enc = anthropic.MessagesEncoder(self._messages, ex.response_id, reasoning=config.reasoning_summaries)
            receipt = req.receipt
            send = receipt.send if receipt else _send_direct
            outputs = self._start_outputs(ex, req, hdrs, send, show_reasoning=enc.thinking)
            enc.message["model"] = ex.model_evidence()[0] or req.model
            try:
                for event in enc.events(outputs):
                    if event["type"] == "error":
                        ex.error_code = enc.error_code
                        enc.error_code = _client_error_code(enc.error_code)
                        ex.final_status = "failed"
                        if enc.error_code == "turn_timeout":
                            event["error"]["message"] = worker_timeout_message(config.worker_turn_timeout_s)
                        elif enc.error_code == PolicyRefusal.code:
                            message, fields = _worker_failure(ex, enc.error_code, None, hdrs)
                            event["error"].update(
                                type="invalid_request_error",
                                code="invalid_prompt" if req.stream else enc.error_code,
                                message=message,
                                **fields,
                            )
                        elif enc.error_code == "model_unavailable":
                            event["error"].update(type="invalid_request_error", code=enc.error_code, retryable=False)
                        elif enc.error_code in GATEWAY_SIGN_IN_TEXT:
                            event["error"]["message"] = GATEWAY_SIGN_IN_TEXT[enc.error_code]
                        elif enc.error_code in _CODEX_QUOTA_CODES:
                            enc.error_code, message, fields = self._turn_failure(ex, enc.error_code, None, hdrs)
                            event["error"].update(message=message, **fields)
                        elif rpc := _rpc_fields(getattr(ex.handle, "upstream_error", None)):
                            event["error"]["message"] = _rpc_message(rpc)
                    if event["type"] == "error" and enc.error_code in (dot_limits.WORKER, dot_limits.DAILY):
                        message, fields = _worker_failure(ex, enc.error_code, None, hdrs, pooled=bool(state.dot_pool))
                        event["error"].update(message=message, **fields)
                        if enc.error_code == dot_limits.WORKER:
                            event["error"].update(type="invalid_request_error", code=dot_limits.WORKER)
                        else:
                            event["error"].update(type="rate_limit_error", code=dot_limits.DAILY)
                    elif event["type"] == "error" and enc.error_code in _CODEX_QUOTA_CODES:
                        event["error"].update(type="rate_limit_error", code=enc.error_code)
                    if req.stream:
                        encoded = json.dumps(event)
                        if receipt:
                            receipt.events.append((event["type"], encoded))
                    if event["type"] == "message_stop":
                        if not req.stream:
                            enc.message["model"] = ex.model_evidence()[0] or req.model
                            hdrs["x-dot-bridge-usage"] = "reported" if enc.usage else "estimated"
                        self._output_items = enc.output_items
                        if receipt and self._output_items is not None:
                            if enc.cancel:
                                ex.binding.hash_version = 0
                            receipt.publish(hdrs, None if req.stream else enc.message, output_items=self._output_items)
                    if req.stream and not (event["type"] == "message_start" and self._message_started):
                        self._message_started = True
                        send(self._write_sse, encoded, event=event["type"])
            finally:
                if enc.cancel:
                    ex.binding.hash_version = 0
                    ex.handle.interrupt()
            if not req.stream:
                if enc.error:
                    status = {"rate_limit_error": 429, "overloaded_error": 529}.get(enc.error["error"]["type"], 500)
                    if enc.error_code == PolicyRefusal.code:
                        status = 400
                        hdrs["X-Should-Retry"] = "false"
                    if enc.error_code == dot_limits.WORKER:
                        status = 400
                        hdrs["X-Should-Retry"] = "false"
                        enc.error["error"].update(type="invalid_request_error", code=dot_limits.WORKER)
                    if enc.error_code in _SHOWN_LIMITS:
                        hdrs["X-Should-Retry"] = "false"
                    elif status in (429, 529):
                        hdrs.setdefault("Retry-After", "2")
                    send(self._send_json, status, enc.error, hdrs)
                else:
                    send(self._send_json, 200, enc.message, hdrs)
            return enc.usage

        def _respond_chat(self, ex: Any, req: ProviderRequest, hdrs: dict[str, str]) -> dict[str, Any]:
            enc = ChatEncoder(ex.response_id, req.model, artifacts=req.artifacts)
            include_usage = req.include_usage
            send = req.receipt.send if req.receipt else _send_direct
            outputs = self._start_outputs(ex, req, hdrs, send, show_reasoning=False)
            usage: dict[str, Any] = {}
            failed: tuple[str, str] | None = None
            for out in outputs:
                chunks: list[dict[str, Any]] = []
                if out.kind == "keepalive":
                    if req.stream:
                        send(self._write_sse_comment, "keep-alive")
                        send(
                            self._write_sse,
                            json.dumps(
                                {
                                    "id": ex.response_id,
                                    "object": "chat.completion.chunk",
                                    "model": req.model,
                                    "choices": [],
                                }
                            ),
                        )
                    continue
                if out.kind in ("text", "progress"):
                    chunks = enc.text(out.text)
                elif out.kind == "tool_call" and out.item is not None:
                    chunks = enc.tool_call(out.item)
                elif out.kind == "image_generation":
                    chunks = enc.image_generation(out.item)
                elif out.kind == "end":
                    usage = dict(out.usage)
                    if out.status == "completed":
                        if not enc.artifacts and (req.receipt or req.ordered_output):
                            message = enc.result(usage)["choices"][0]["message"]
                            self._output_items = chat_to_responses({"messages": [message], "model": req.model})["input"]
                        chunks = enc.finish(usage, include_usage=include_usage)
                        if include_usage and not usage:
                            chunks[-1]["usage"] = None
                    else:
                        code = _client_error_code(out.code)
                        if code in ("dot_worker_limit", "upstream_unavailable", "rate_limit_exceeded"):
                            hdrs.setdefault("Retry-After", "2")
                        code, message, fields = self._turn_failure(ex, code, out.message, hdrs)
                        failed = (code, message)
                if req.stream:
                    for chunk in chunks:
                        encoded = json.dumps(chunk)
                        if req.receipt:
                            req.receipt.events.append((None, encoded))
                        send(self._write_sse, encoded)
            if req.stream:
                if failed is not None:
                    self._write_sse(
                        json.dumps(
                            {
                                "error": {
                                    "message": failed[1],
                                    "type": failed[0],
                                    "code": "invalid_prompt" if failed[0] == PolicyRefusal.code else failed[0],
                                    **fields,
                                }
                            }
                        )
                    )
                else:
                    if req.receipt and self._output_items is not None:
                        req.receipt.events.append((None, "[DONE]"))
                        req.receipt.publish(hdrs, output_items=self._output_items)
                    send(self._write_sse, "[DONE]")
            elif failed is not None:
                self._send_error(
                    _failure_status(failed[0]),
                    failed[1],
                    err_type="rate_limit_error" if failed[0] in _SHOWN_LIMITS else "api_error",
                    retryable=False if failed[0] in _SHOWN_LIMITS else None,
                    err_code=failed[0],
                    extra_headers=hdrs,
                    limit_fields=fields,
                )
            else:
                if usage:
                    hdrs["x-dot-bridge-usage"] = "reported"
                result = enc.result(usage)
                if not usage:
                    result["usage"] = None
                if req.receipt and self._output_items is not None:
                    req.receipt.publish(hdrs, result, output_items=self._output_items)
                send(self._send_json, 200, result, hdrs)
            return usage

        def _execute_room(
            self,
            principal: TokenPrincipal,
            prompt: str,
            req: ProviderRequest,
            *,
            project_id: str | None,
            cancel_event: threading.Event,
            log: dict[str, Any],
            response_id: str,
            room_accounting,
            protocol,
            room_uploads,
            idempotency_key,
        ) -> tuple[str, str, dict[str, Any]]:
            """One room (or project-session) turn. Returns (text, reported model, usage)."""
            pctx = self._resolve_principal_profile(principal)
            bundle = state.dispatcher._get_clients(pctx)
            self.server.check_admission()
            if project_id and log.get("plane") == "subagent":
                self._codex_quota = getattr(bundle, "quota", None)
                self._codex_profile = pctx.name
            dot_target = state.config.default_dot
            if req.model.startswith("dot:"):
                dot_target = req.model[4:].strip() or dot_target
            if project_id:
                res = shares.call(
                    pctx.name,
                    "project",
                    bundle.sessions.run,
                    project_id,
                    prompt,
                    response_id=response_id,
                    room_accounting=room_accounting,
                    protocol=protocol,
                    room_uploads=room_uploads,
                    idempotency_key=idempotency_key,
                    # Project sessions run in the Dot room (Dot credits); subagent only on an opted-in gateway.
                    plane="subagent" if self._plane_for(req) == "subagent" else "room",
                    dot=dot_target,
                    model=None if req.model.startswith("dot:") else req.model,
                    resolved_settings=True,
                    model_alias=self._model_alias,
                    service_tier=req.service_tier,
                    effort=req.effort,
                    context_window=req.context_window,
                    fallback_plane="room" if state.config.fallback_plane == "room" else "none",
                    cancel_event=cancel_event,
                    allow_danger_sandbox=state.dispatcher.allow_danger_sandbox,
                )
                plane = res.get("plane", log["plane"])
                model = f"dot:{res.get('dot') or 'primary'}" if plane == "room" else str(res.get("model") or req.model)
                log.update(plane=plane, billing=billing_of(plane), model=model)
                if plane != "room":
                    log.update(gateway_token_counts(res.get("usage")))
                if failover := res.get("failover_used"):
                    source, _, reason = failover["from"].partition(":")
                    log.update(fallback_from=source, fallback_reason=reason)
                if dot_limits.DAILY in (res.get("server_notice"), res.get("error_code")):
                    raise BridgeError(dot_limits.DAILY_MESSAGE, code=dot_limits.DAILY)
                _check_room_policy(res)
                _require_completed(res.get("status"), res.get("error"))
                return str(res.get("text") or ""), model, dict(res.get("usage") or {})
            res = shares.call(
                pctx.name,
                "room",
                bundle.delegates.delegate,
                prompt,
                dot=dot_target,
                mode="room",
                wait=True,
                cancel_event=cancel_event,
                response_id=response_id,
                room_accounting=room_accounting,
                protocol=protocol,
                room_uploads=room_uploads,
                idempotency_key=idempotency_key,
                priority="background" if req.helper else "interactive",
            )
            text = _room_text_or_raise(res)
            return text, f"dot:{res.get('dot') or 'primary'}", dict(res.get("usage") or {})

        def _room_label(self, principal: TokenPrincipal, req: ProviderRequest) -> str:
            if req.model.startswith("dot:") and req.model[4:].strip():
                return req.model
            if state.config.default_dot:
                return f"dot:{state.config.default_dot}"
            try:
                bundle = state.dispatcher._get_clients(self._resolve_principal_profile(principal))
                dots = [d for d in bundle.backend.list_dots() if isinstance(d, dict)]
            except BridgeError:
                dots = []
            primary = next((d for d in dots if d.get("is_primary")), dots[0] if dots else None)
            return f"dot:{dot_display_label(primary)}" if primary else "dot:primary"

        def _serve_room(
            self,
            principal: TokenPrincipal,
            body: dict[str, Any],
            req: ProviderRequest,
            log: dict[str, Any],
            started: float,
            *,
            project_id: str | None,
            fallback: dict[str, str] | None = None,
            response_id: str | None = None,
        ) -> None:
            """The room plane: no native tools, so client tools ride the text protocol in `Turn`."""
            route = "project" if project_id else ROUTE_ROOM
            log.update(route=route, plane="subagent" if project_id and log.get("plane") == "subagent" else "room")
            billing = "codex" if project_id and log.get("plane") == "subagent" else "dot"
            log.update(billing=billing)
            self._codex_quota = None
            hdrs = {"x-dot-bridge-route": route, "x-dot-bridge-billing": billing, "x-dot-bridge-usage": "pending"}
            if fallback:
                hdrs["x-dot-bridge-fallback-from"] = fallback["fallback_from"]
                hdrs["x-dot-bridge-fallback-reason"] = fallback["fallback_reason"]
            profile = self._resolve_principal_profile(principal)
            scope = (
                principal.principal_id,
                str(profile.codex_home),
                hash_token(req.account_scope.strip().casefold()),
                profile.name,
                project_id or "",
                req.model if req.model.startswith("dot:") else state.config.default_dot,
                req.conv_id if req.conv_source != "cache_key" else "",
                req.lane,
                req.agent_name,
            )
            try:
                # A keyed retry needs the same nonce. Never substitute inside client content.
                if req.has_media or req.has_attachments:
                    raise ValidationError("Use explicit room attachments for persistent storage.")
                uploads = room_protocol.prepare_uploads(
                    body, files=req.files, project_id=project_id, plane=log["plane"], fallback=bool(fallback)
                )
                nonce = key = None
                if identity := replay.request_identity(req, self.headers):
                    # The room adapter sorts the tool map but preserves each schema's property order.
                    # Bind the other wire options separately without hashing the unsorted tools twice.
                    options = {k: v for k, v in body.items() if k not in ("tools", "input")}
                    payload = replay.payload_digest(replace(req, tools=[]), options, messages=self._messages)
                    submission = hash_token(json.dumps([scope, identity, payload], separators=(",", ":")))
                    if uploads:
                        submission = uploads.bind_key(submission)
                    key = room_idempotency_key(
                        replace(req, submission_key=submission, turn_id=None), principal.principal_id
                    )
                    nonce = hmac.digest(principal.token_sha256.encode(), key.encode(), "sha256").hex()[:16]
                if project_id:
                    self._admit_projects(principal, [project_id])
                elif req.admit_binding:
                    req.admit_binding(hash_token(json.dumps(scope)))
                turn = Turn.prepare(body, state.history, scope, req.meta, nonce=nonce)
            except (ValidationError, gateway_share.ShareLimit) as exc:
                self._generation_error(exc, log, started, hdrs)
                return
            cancel_ev = threading.Event()
            done_ev = threading.Event()
            first_ev = threading.Event()
            ka_thread = None
            resp_id = response_id or (("chatcmpl-" if req.wire == "chat" else "resp_") + secrets.token_hex(12))
            from .delegate import RoomAccounting

            room_accounting = RoomAccounting()
            project_error = None
            # Project sessions can switch planes even after quota preflight.
            # Resolve that result before committing billing and the first SSE model.
            if project_id:
                try:
                    text, label, usage = self._execute_room(
                        principal,
                        turn.prompt,
                        req,
                        response_id=resp_id,
                        room_accounting=room_accounting,
                        protocol=turn,
                        room_uploads=uploads,
                        idempotency_key=key,
                        project_id=project_id,
                        cancel_event=cancel_ev,
                        log=log,
                    )
                except BridgeError as exc:
                    project_error = exc
                    label = log["model"]
                hdrs["x-dot-bridge-billing"] = log["billing"]
                if log.get("fallback_from"):
                    hdrs["x-dot-bridge-fallback-from"] = log["fallback_from"]
                    hdrs["x-dot-bridge-fallback-reason"] = log["fallback_reason"]
            else:
                label = None
            # Admission errors are HTTP failures. An accepted streamed turn
            # reports its terminal outcome in the stream on both wires.
            if project_error and not (req.stream and isinstance(project_error, _GenerationFailed)):
                self._generation_error(project_error, log, started, hdrs, outcome="failed")
                return
            if log.get("plane") == "room":
                hdrs["x-dot-bridge-usage"] = "estimated"
            enc = ResponsesEncoder(resp_id, label or req.model, reasoning=False)
            chat = ChatEncoder(resp_id, label or req.model)
            writer = _SseWriter(self) if req.stream else None
            status = 200
            error_code: str | None = None

            label_context = copy_context()

            def open_room_stream():
                if writer is None or self._stream_started:
                    return
                # Only an early heartbeat or an error needs a provisional room name.
                enc.model = chat.model = label or label_context.run(self._room_label, principal, req)
                self._start_sse(hdrs)
                if req.wire == "responses":
                    writer.emit("response.created", {"response": enc.base()})
                    writer.emit("response.in_progress", {"response": enc.base()})

            try:
                if writer is not None:

                    def heartbeat():
                        open_room_stream()
                        if req.wire == "responses":
                            writer.emit("response.in_progress", {"response": enc.base()})
                        elif req.wire == "messages":
                            self._write_sse(json.dumps({"type": "ping"}), event="ping")
                        else:
                            self._write_sse(
                                json.dumps(
                                    {
                                        "id": resp_id,
                                        "object": "chat.completion.chunk",
                                        "model": chat.model,
                                        "choices": [],
                                    }
                                )
                            )

                    ka_thread = self._start_sse_keepalive(
                        first_delta_ev=first_ev, done_ev=done_ev, cancel_ev=cancel_ev, heartbeat=heartbeat
                    )
                if project_error:
                    raise project_error
                if not project_id:
                    text, label, usage = self._execute_room(
                        principal,
                        turn.prompt,
                        req,
                        response_id=resp_id,
                        room_accounting=room_accounting,
                        protocol=turn,
                        room_uploads=uploads,
                        idempotency_key=key,
                        project_id=None,
                        cancel_event=cancel_ev,
                        log=log,
                    )
                if cancel_ev.is_set():
                    status, error_code = 499, "cancelled"
                    return
                first_ev.set()
                done_ev.set()
                if ka_thread is not None:
                    ka_thread.join()
                open_room_stream()
                enc.model = chat.model = label
                items = turn.outputs(text, f"msg_{secrets.token_hex(10)}")
                item = items[0]
                room_accounting.finish("completed" if item["type"] == "message" else "tool_pause")
                estimated = log.get("plane") == "room" or bool(usage.get("estimated")) or not usage
                if not usage:
                    usage = {"input_tokens": estimate_tokens(turn.prompt), "output_tokens": estimate_tokens(text)}
                hdrs["x-dot-bridge-usage"] = "estimated" if estimated else "reported"
                if req.wire == "responses":
                    if body.get("store", True):
                        state.history.save(scope, resp_id, [*turn.items, *items])
                    enc.output.extend(items)
                    events, result = enc.completed(provider_usage(usage))
                    if estimated:
                        result["usage"]["estimated"] = True
                    if writer is not None:
                        writer.finish_room(items, events)
                    else:
                        self._send_json(200, result, hdrs)
                elif req.wire == "messages":
                    messages = anthropic.MessagesEncoder(self._messages, resp_id, reasoning=False)
                    messages.message["model"] = label
                    outputs = (
                        [Out("text", text=text)]
                        if item["type"] == "message"
                        else [Out("tool_call", item=i) for i in items]
                    )
                    for event in messages.events([*outputs, Out("end", status="completed", usage=usage)]):
                        if writer:
                            self._write_sse(json.dumps(event), event=event["type"])
                    if not writer:
                        self._send_json(500 if messages.error else 200, messages.error or messages.message, hdrs)
                else:
                    chunks = (
                        [chunk for i in items for chunk in chat.tool_call(i)]
                        if item["type"] != "message"
                        else chat.text(text)
                    )
                    if writer is not None:
                        ending = chat.finish(usage, include_usage=req.include_usage)
                        if req.include_usage and estimated:
                            ending[-1]["usage"]["estimated"] = True
                        for chunk in [*chunks, *ending]:
                            self._write_sse(json.dumps(chunk))
                        self._write_sse("[DONE]")
                    else:
                        result = chat.result(usage)
                        if estimated:
                            result["usage"]["estimated"] = True
                        self._send_json(200, result, hdrs)
            except OSError:
                cancel_ev.set()
                status, error_code = 499, "client_disconnected"
            except BridgeError as exc:
                done_ev.set()
                if ka_thread is not None:
                    ka_thread.join()
                self._rpc = _rpc_fields(exc)
                log.update(self._rpc)
                exc = _for_client(exc)
                error_code = exc.code
                exc = _room_limit(exc, log.get("plane"))
                if writer is None or (exc.code == PolicyRefusal.code and not self._stream_started):
                    status = self._wire_status(_status_for(exc), exc)
                    self._send_classified_error(exc, hdrs)
                    return
                open_room_stream()
                message = (
                    _rpc_message(self._rpc) if self._rpc and exc.code != PolicyRefusal.code else redact_text(str(exc))
                )
                code = _client_error_code(exc.code)
                fields = {}
                if code in _CODEX_QUOTA_CODES and self._codex_quota is not None:
                    code, message, fields = self._codex_refusal(code, exc)
                if code == dot_limits.DAILY:
                    message, fields = DAILY_TEXT, {"source": "server_notice"}
                if code == dot_limits.WORKER:
                    fields = _limit_fields(exc, hdrs)
                    message = _quota_message(fields)
                if exc.code == PolicyRefusal.code:
                    self._refusals.remember()
                    code, fields = "invalid_prompt", {"reason": exc.code, "retryable": False}
                try:
                    if req.wire == "responses":
                        if code in _SHOWN_LIMITS:
                            code, fields = "invalid_prompt", {**fields, "reason": code}
                        events, result = enc.failed(code, message)
                        result["error"].update(fields)
                        for kind, data in events:
                            writer.emit(kind, data)
                    elif req.wire == "messages":
                        event = anthropic.error_response(_status_for(exc), message)
                        if fields or code == dot_limits.WORKER:
                            event["error"].update(code=code, **fields)
                        self._write_sse(json.dumps(event), event="error")
                    else:
                        self._write_sse(
                            json.dumps({"error": {"message": message, "type": exc.code, "code": code, **fields}})
                        )
                except OSError:
                    pass
            finally:
                room_accounting.finish("cancelled" if cancel_ev.is_set() else "failed", error_code)
                done_ev.set()
                if ka_thread is not None:
                    ka_thread.join(timeout=1.0)
                self._log_generation(
                    log, started, status=status, error_code=error_code, outcome="failed" if error_code else "completed"
                )

        def _handle_chat_completions(self, principal: TokenPrincipal) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            if not isinstance(body, dict):
                self._send_error(400, "Request body must be a JSON object", err_code="invalid_request_error")
                return
            try:
                self._check_pool(principal, body)
                converted = chat_to_responses(body)
            except BridgeError as exc:
                self._send_bridge_error(exc)
                return
            for key in ("project_id", "stream_options", "service_tier"):
                if key in body:
                    converted[key] = body[key]
            self._serve_generation(principal, converted, wire="chat")

        def _handle_responses(self, principal: TokenPrincipal) -> None:
            ok, body = self._read_json_body()
            if not ok:
                return
            if not isinstance(body, dict):
                self._send_error(400, "Request body must be a JSON object", err_code="invalid_request_error")
                return
            self._serve_generation(principal, body, wire="responses")

    def verify_login(member, settings):
        with request_deadline(settings["deadline"], cancel=settings["cancel"]):
            check_probe(settings)
            bundle = dispatcher._get_clients(member.profile)
            member.verify_account(_account_id(bundle, member))
            try:
                bundle.backend.list_dots(use_cache=False)
            except PolicyRefusal as exc:
                if not exc.replayed:
                    record_turn(
                        member.profile,
                        bundle,
                        plane="local",
                        pool=pool_config.id,
                        account=member.account,
                        probe=True,
                        status="refused",
                        error_code=exc.code,
                    )
                raise
            check_probe(settings)
            identity = _account_id(bundle, member)
            member.verify_account(identity)
            return identity

    def check_probe(settings):
        server.check_admission()
        if settings["cancel"].is_set() or (
            settings["deadline"] is not None and time.monotonic() >= settings["deadline"]
        ):
            raise BridgeError("Probe cancelled.", code="cancelled")

    def probe(member, settings):
        with request_deadline(settings["deadline"], cancel=settings["cancel"]):
            check_probe(settings)
            with shares.use(member.profile.name, "canary"):
                return run_probe(member, settings)

    def run_probe(member, settings):
        ctx = member.profile
        bundle = dispatcher._get_clients(ctx)
        account = _account_id(bundle, member)
        member.verify_account(account)
        request = parse_request(
            {"model": settings["model"], "input": settings["input"], "reasoning": {"effort": settings["effort"]}},
            {"thread-id": settings["conv_id"]},
            wire="responses",
            defaults=RequestDefaults(),
        )
        if state.bridge.environment_for(request).mode != "none":
            raise ValidationError("Canaries require environment-free Dot workers.")
        started = time.monotonic()
        turn_started = time.time()
        status = "failed"
        replayed = False
        code = None
        usage = {}
        timings = {}
        try:
            request.account_scope = account
            check_probe(settings)
            with worker_timings() as timings:
                ex = state.bridge.open(ctx, bundle, request, principal_id="pool-probe", plane="worker")
            try:
                for event in ex.stream(min(0.2, state.keepalive_seconds())):
                    check_probe(settings)
                    if event.kind == "end":
                        status, code, usage = event.status, event.code, event.usage
                        if code == PolicyRefusal.code:
                            raise ex.handle.upstream_error or PolicyRefusal(event.message)
            finally:
                ex.close(client_gone=status != "completed")
                # The handle updates the attempt-relative value on observation.
                _ = getattr(ex.handle, "first_output_ms", None)
            return pool.ProbeResult(status, code)
        except BridgeError as exc:
            code = exc.code
            replayed = isinstance(exc, PolicyRefusal) and exc.replayed
            raise
        finally:
            if not replayed:
                record_turn(
                    ctx,
                    bundle,
                    account=member.account,
                    pool=pool_config.id,
                    plane="dot_worker",
                    turn_started=turn_started,
                    surface="probe",
                    probe=True,
                    reason="probe",
                    diagnostics=timings,
                    model=request.model,
                    effort=request.effort,
                    status=status,
                    error_code=code,
                    response_id=secrets.token_hex(12),
                    usage=usage,
                    wall_ms=int((time.monotonic() - started) * 1000),
                )

    if pool_config:
        if pool_config.probe and config.worker_environment != "none":
            raise ValidationError("Canaries require environment-free Dot workers.")
        seen, growing = dict(at=-math.inf, places={}), threading.Lock()
        served = 0  # Room of the gateway beyond the one for its members.

        def slots_of(kind, name):
            """The slots for these places. Somebody can change their number while the gateway runs."""
            nonlocal served
            with growing:
                if time.monotonic() - seen["at"] >= 1:
                    with suppress(BridgeError):
                        seen["places"] = shares.places()
                    seen["at"] = time.monotonic()
                    accounts = (state.dot_pool.config if state.dot_pool else pool_config).members
                    more = [more_places("account", m.profile.name) for m in accounts] + [more_places("codex", "all")]
                    needed = sum(more) if config.max_concurrent is None and config.pool_slots is None else 0
                    if needed > served:
                        # The gateway itself needs room for all of them, too.
                        state.concurrency_sem.release(needed - served)
                        generation_slots.release(needed - served)
                        served = needed
                return config.slots_for(seen["places"].get((kind, name), 0))

        def more_places(kind, name):
            """How many more than the usual ones run at once there, by the word of the user."""
            most = config.pool_slots or seen["places"].get((kind, name), 0)
            return max(0, most - DEFAULT_POOL_SLOTS)

        def dot_slots(member):
            return slots_of("account", member.profile.name)

        def codex_slots(member):
            return slots_of("codex", "all")

        if config.worker_max is None:
            # Each turn needs a worker of its account as well.
            state.more_workers = lambda name: more_places("account", name) + more_places("codex", "all")

        state.dot_pool = pool.DotPool(
            pool_config,
            capacity=dot_slots,
            ordered_credits=bool(orders),
            prefer_expiring_windows=bool(config.pool_profiles),
            probe=probe,
            verify_login=verify_login,
            test_limit=lambda member, wait: state.limit_waits.test(member.profile, wait),
            closed=lambda member: shares.closed("account", member.profile.name),
        )
        allowed = config.codex_accounts

        def codex_closed(member):
            if allowed is not None and pool_credits.codex_account(member) not in allowed:
                return gateway_share.NoCodexConsent(member.profile.name, time.time())
            return shares.paused(member.profile.name, "codex")

        if (
            config.codex_models
            or config.codex_fallback_model
            or any(c == "codex" for order in orders.values() for c, _ in order)
        ):
            state.codex_pool = pool.DotPool(
                replace(
                    pool_config,
                    id=pool_config.id + ":codex",
                    revision=hash_token("codex:" + pool_config.revision),
                    root=pool_config.root / "codex",
                    probe=False,
                    model_routes={},
                ),
                capacity=codex_slots,
                verify_login=verify_login,
                limits=codex_limits,
                closed=codex_closed,
            )

            if orders and config.pool_slots is not None:
                # The user set one number for an account. Without it the places decide for each payer by itself.
                # Both payers reserve the same member slots, including slots added by a grant refresh.
                state.codex_pool._condition = state.dot_pool._condition
                state.codex_pool._load = state.dot_pool._load
        slots_of("codex", "all")  # Room for the first messages.

        if config.dot_model_members:
            from .pool_credits import MemberCredits, assignments

            groups = assignments(config.dot_model_members, config.codex_models, pool_config.members)
            state.codex_pool._condition = state.dot_pool._condition
            for model, homes in groups.items():
                policy = MemberCredits(homes)
                # Keep intents and receipts scoped to the agreed payer of every member.
                names = sorted(m.profile.name for m in pool_config.members if m.profile.codex_home in homes)
                key = hash_token(json.dumps([model, names]))
                router = state.credit_pools[model] = pool.DotPool(
                    replace(
                        pool_config,
                        id=pool_config.id + ":credits:" + key,
                        revision=hash_token(key + pool_config.revision),
                        root=pool_config.root / "credits" / key,
                        probe=False,
                        model_routes={},
                    ),
                    limits=policy,
                    capacity=lambda member, policy=policy: (
                        dot_slots if member.profile.codex_home in policy.dot_homes else codex_slots
                    )(member),
                    verify_login=verify_login,
                    test_limit=lambda member, wait: state.limit_waits.test(member.profile, wait),
                    closed=lambda member, policy=policy: (
                        shares.closed("account", member.profile.name)
                        if member.profile.codex_home in policy.dot_homes
                        else codex_closed(member)
                    ),
                )
                router.share_capacity(state.dot_pool, state.codex_pool)

    def test_limit(ctx):
        started = time.monotonic()
        bundle = dispatcher._get_clients(ctx)
        if pool_config:
            member = next(m for m in pool_config.members if m.profile == ctx)
            member.verify_account(_account_id(bundle, member))
        try:
            with shares.use(ctx.name, "limit_test"):
                code = limit_wait.probe(state.bridge.state(ctx, bundle).pool, "gpt-6.2-sol")
        except gateway_share.AccountPaused:
            # The scheduler reserved this due time before dispatch. No test used it.
            waits = state.limit_waits
            with waits._changed:
                waits._tested.pop(ctx.codex_home, None)
            return
        if code == "skipped":
            return
        row = {"event": "limit_test", "outcome": "completed" if code == "completed" else "failed"}
        if code != "completed":
            row["error_code"] = code
        state.emit_access_log(row | {"wall_ms": int((time.monotonic() - started) * 1000)})

    members = {m.profile.codex_home: m.profile.name for m in pool_config.members} if pool_config else {}

    def second_payer_opens():
        """When Codex credits can take a message of the pool: a place may be open, a message is left, an account serves."""
        if not config.codex_fallback_model:
            return None
        try:
            if shares.policies().get(gateway_share.CODEX, (0, None))[0] <= 0:
                return None
            limit = config.codex_daily_limit
            if limit is not None and shares.fallback_usage(limit)["left"] <= 0:
                return None
        except pool_credits.UNREADABLE:
            return None
        now, times = codex_limits.time.time(), []
        for member in state.codex_pool.config.members:
            if not codex_closed(member):
                evidence = codex_limits.health(member.profile.codex_home)
                blocked = codex_limits.blocked(evidence)
                times.append(dt.datetime.fromisoformat(evidence["retry_after"]).timestamp() if blocked else now)
        return min(times, default=None)

    def second_payer_open():
        at = second_payer_opens()
        return at is not None and at <= codex_limits.time.time()

    state.second_payer_open = second_payer_open
    state.limit_waits = limit_wait.LimitWaits(
        config.limit_wait_seconds,
        test_limit,
        closed=lambda home: shares.closed("account", members[home]) if home in members else None,
        policies=shares.policies,
        codex_paused=lambda home: shares.paused(members[home], "codex") if home in members else None,
    )
    state.limit_waits.second_payer_open = second_payer_open
    state.limit_waits.second_payer_opens = second_payer_opens
    if config.dot_pool:
        grant_path = dispatcher.profile_ctx.codex_home / ".dot_bridge" / "dot-pools.json"
        observed = None

        def refresh_members():
            nonlocal observed, pool_config, saved_grant
            try:
                stat = grant_path.stat()
                stamp = stat.st_mtime_ns, stat.st_size, stat.st_ino
                if stamp == observed:
                    return
                from .profiles import discover_profiles

                base = dispatcher.profile_ctx
                if base.config_path:
                    base = replace(base, discovered=discover_profiles(base.config_path))
                grant = load_dot_pool(base, config.dot_pool)
            except (BridgeError, OSError):
                return  # A partially written grant or an unavailable sign-in can be read on a later tick.
            old, new = saved_grant.members, grant.members
            by_name = {m.profile.name: m for m in new}
            if (
                len(new) <= len(old)
                or any(by_name.get(m.profile.name) != m for m in old)
                or replace(grant, members=old, labels=saved_grant.labels, revision=saved_grant.revision) != saved_grant
            ):
                observed = stamp
                return
            # Each router keeps its original grant, including the resolved managed bearer.
            state.dot_pool.add_members(new, grant.revision, grant.labels)
            if state.codex_pool:
                state.codex_pool.add_members(new, hash_token("codex:" + grant.revision), grant.labels)
            for router in state.credit_pools.values():
                key = router.config.root.name
                router.add_members(
                    new,
                    hash_token(key + grant.revision),
                    grant.labels,
                    owners={dot_limits: state.dot_pool, codex_limits: state.codex_pool},
                )
            members.update((m.profile.codex_home, m.profile.name) for m in new)
            state.reader_profiles = {m.profile.codex_home: (m.profile, m) for m in new}
            pool_config = state.dot_pool.config
            if extra := config.places(len(new)) - config.places(len(old)):
                state.concurrency_sem.release(extra)
                generation_slots.release(extra)
            saved_grant, observed = grant, stamp

        state.limit_waits.refresh_members = refresh_members
    state.shares = shares
    server = listener or GatewayServer((config.host, config.port), GatewayHandler)
    server.RequestHandlerClass = GatewayHandler
    stream_log = StreamLog(config.log_file) if config.log_file is not None else None
    state.bound_port = server.server_port
    if pool_config:
        state.limit_waits.report = limit_wait.local_report(
            state.limit_waits, dispatcher.profile_ctx.codex_home / ".dot_bridge", state.bound_port
        )
    server.gateway_activity = activity if instance else None
    if instance:
        server.drain_requested = activity.begin_drain
    server.bridge = state.bridge
    server.state = state
    state.catalog.on_live = state.sync_local_catalog
    try:
        targets = (
            [(m.profile, m.account) for m in pool_config.members] if pool_config else [(dispatcher.profile_ctx, None)]
        )
        if pool_config:
            state.reader_profiles = {m.profile.codex_home: (m.profile, m) for m in pool_config.members}
        else:
            for principal in config.principals:
                try:
                    ctx = GatewayHandler._resolve_principal_profile(principal)
                except BridgeError:
                    # A missing profile remains a request-scoped error.
                    continue
                if isinstance(ctx.codex_home, Path):
                    state.reader_profiles[ctx.codex_home] = ctx, None
            if not config.principals and isinstance(dispatcher.profile_ctx.codex_home, Path):
                state.reader_profiles[dispatcher.profile_ctx.codex_home] = dispatcher.profile_ctx, None
        for home in {ctx.codex_home for ctx, _ in [*targets, (dispatcher.profile_ctx, None)]}:
            if isinstance(home, Path):
                hedge.RefusalMarkers(home / ".dot_bridge" / "hedge-refusals", state.unsaved_hedge_refusals).prune()
        for ctx, account in targets:
            if isinstance(ctx.codex_home, Path) and (ctx.codex_home / ".dot_bridge" / "hedge-cleanup").is_dir():
                bundle = dispatcher._get_clients(ctx)
                member = next((m for m in pool_config.members if m.account == account), None) if pool_config else None
                try:
                    verified = hash_token(_account_id(bundle, member).strip().casefold())
                except AuthError:
                    if not member:
                        raise
                    continue  # The other members serve. The first start after its sign-in cleans up.
                if account and account != verified:
                    raise ProfileIsolationError("Pool account changed before cleanup.")
                hedge.retry_cleanup(bundle.ledger, state.bridge.state(ctx, bundle).pool, account=verified)
    except BaseException:
        server.server_close()
        raise

    def prime_local_catalog() -> threading.Thread | None:
        """At start: fetch the catalog once in the background, so the managed catalog file is
        rewritten (on_live) before the first client asks. Nothing runs unless config.toml points
        at the managed file."""
        pctx = dispatcher.profile_ctx
        if not is_managed_catalog(pctx.codex_home, read_home_config(pctx.codex_home).get("model_catalog_json")):
            return None

        # A profile switch can seed the file from a previous gateway. Apply picker switches
        # before reporting ready, even if the background refresh is slow or offline.
        try:
            with state.catalog_write_lock:
                existing = read_local_catalog(local_catalog_path(pctx.codex_home))
                if existing:
                    models = state.advertise(existing, expose_hidden=False, home=pctx.codex_home)
                    write_local_catalog(pctx.codex_home, models)
        except OSError:
            log.warning("Could not refresh the managed picker file at startup. Retrying with the live catalog.")

        def run() -> None:
            try:
                bundle = dispatcher._get_clients(pctx)
                picker_rows(pctx, bundle, state.client_version())
            except Exception:  # noqa: BLE001 - a failed priming leaves the previous file in place
                log.debug("catalog priming failed", exc_info=True)

        thread = threading.Thread(target=run, name="catalog-prime", daemon=True)
        thread.start()
        return thread

    if isinstance(shares.home, Path) and shares.home.is_dir():
        shares.start()
    server.prime_local_catalog = prime_local_catalog
    return server
