# SPDX-License-Identifier: 0BSD
"""Plane 2 Codex Cloud ASB gRPC/NDJSON client (https://codex-cloud-backend.chatgpt.com/grpc).

Speaks the verified `/oaiproto.codex_app_server_backend.*` protobuf-JSON wire protocol:
`Prewarm -> Attach (application/x-ndjson) -> AddUserMessage` with:
- Strict `(threadId, turnId)` filtering on Attach notifications (prevents cross-thread
  broadcast bleed and prior-turn replay truncation)
- `ephemeral` + `Resume` lifecycle (`ephemeral=False` for persistent multi-turn threads;
  `ephemeral=True` skips `Resume`; typed `ThreadNotFoundError` & `UsageLimitExceededError`)
- Full telemetry capture (`inputTokens`, `cachedInputTokens`, `cacheWriteInputTokens`,
  `outputTokens`, `reasoningOutputTokens`, `totalTokens`, `modelContextWindow`, `durationMs`)
- Bounded Attach reconnect / `ListTurns` recovery on premature mid-turn EOF
- `local__` aliasing around CLOUD_BUILTIN_TOOL_NAMES and safe sandbox allowlists
- `AsbTurnDriver`: a resumable turn whose dynamic tool calls are answered later, from any thread

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import logging
import queue
import re
import socket
import sys
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager, nullcontext
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from websockets.exceptions import WebSocketException

from . import dot_limits, faults, network, replay, rpc_log, upstream, wire
from .agent_spec import CONTEXT_WINDOW_FALLBACK
from .analytics import estimate_tokens
from .artifacts import FileScope
from .auth import AccountPin, AuthManager, error_code, recover_unauthorized
from .compute_errors import Outcome, classify_failure
from .compute_errors import definitive_rpc_refusal as _definitive_rpc_refusal
from .errors import (
    CLOUD_ENV_BUSY_RETRY_S,
    GRPC_NAMES,
    AsbRpcError,
    AuthError,
    BackendError,
    BridgeError,
    CloudEnvBusyError,
    ModelUnavailableError,
    PolicyRefusal,
    ObservationConflict,
    RpcUnavailableError,
    ThreadNotFoundError,
    ToolNotAdvertisedError,
    UpstreamForbidden,
    UsageLimitExceededError,
    ValidationError,
    WorkspaceCreditsExhaustedError,
    cloud_env_error_class,
    redact_text,
)
from .media import MediaError, MediaPart, normalize_parts, validate_parts
from .registry import process as bridge_env
from .result_recovery import (
    GeneratedImages,
    GenerationError,
    MessageLog,
    _check_scope,
    _extract_text_from_turn_items,
    _message_id,
    _message_text,
    generation_names,
    partial_view,
)
from .runtime_env import codex_desktop_user_agent, make_httpx_client, observe_desktop
from .upstream import (
    RECOVERY_WAITS_S,
    RetryBudget,
    backoff,
    check_status,
    current_deadline,
    guarded,
    record_failure,
    recovery_wait,
    request_deadline,
)
from .upstream import retry_owner as _retry_owner
from .wire import RPC_METHODS, _full_method

# Measured wire defaults live in wire.py; an operator override (wire.json) is read at call time.
DEFAULT_ASB_URL: str = wire.default_value("asb.base_url")
DEFAULT_ASB_USER_AGENT = "Codex Desktop/26.1209.2770.0 (Windows; x86_64)"
DEFAULT_ASB_ORIGINATOR: str = wire.default_value("asb.originator")
DEFAULT_ASB_MODEL = "gpt-6.2-sol"
DEFAULT_ASB_EFFORT = "medium"
# Compatibility name used by provider callers when no catalog window is available.
MAX_MODEL_CONTEXT_WINDOW = CONTEXT_WINDOW_FALLBACK
MIN_MODEL_CONTEXT_WINDOW = 32_000
RETRYABLE_ASB_STATUS: frozenset[int] = frozenset({408, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530})
DEFAULT_SANDBOX_MODE = "SANDBOX_MODE_READ_ONLY"
DEFAULT_APPROVAL_POLICY = "ASK_FOR_APPROVAL_STRING_ON_REQUEST"
DANGER_SANDBOX_MODE = "SANDBOX_MODE_DANGER_FULL_ACCESS"
NEVER_APPROVAL_POLICY = "ASK_FOR_APPROVAL_STRING_NEVER"

SAFE_SANDBOX_MODES: frozenset[str] = frozenset({DEFAULT_SANDBOX_MODE})
SAFE_APPROVAL_POLICIES: frozenset[str] = frozenset({DEFAULT_APPROVAL_POLICY})
# Efforts accepted when no catalog row decides. The catalog registers the efforts it offers
# (register_catalog_limits) and wire.json `limits.extra_efforts` can add more; see known_efforts().
VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh", "max", "ultra", "persistent"})

ASB_METHOD_PREFIX = wire.ASB_METHOD_PREFIX


# Method names (the last path segment) that only read: safe to send again after a 5xx.
IDEMPOTENT_PREFIXES = ("Read", "List", "Get", "Search", "Discover", "Describe", "Stream")


@dataclass
class WorkerStartup:
    """One assignment's RPC budget, shared by acquisition and turn admission."""

    deadline: float
    stop: threading.Event
    progress: Callable[[str, int], None]
    stage: str = "acquire"
    attempts: int = 1
    thread_created: bool | None = False
    turn_created: bool | None = False
    archive: str = "not_needed"
    timings: dict[str, int] = field(default_factory=dict)
    cause: BaseException | None = None
    registry_key: str | None = None
    cleanup_binding: dict[str, Any] | None = None
    uncertain_forks: list[str] = field(default_factory=list)
    queued_at: float | None = None
    peak_attempts: int = 1
    admitted_at: float | None = None
    turn_timeout_s: float | None = None
    checkpoint: Callable[[str, str, str | None], str | None] | None = None
    queue_timeout_s: float | None = None
    staging_s: float = 0
    inputs_ready: Callable[[float], None] | None = None
    turn_deadline: str | None = None
    # Submissions that the service refused for their model before this one.
    refused_submissions: int = 0

    @property
    def submission(self) -> str:
        if self.turn_created is True:
            return "admitted"
        if self.turn_created is None or self.thread_created is None:
            return "unknown"
        return "rejected"

    def finish_queue(self):
        if self.queued_at is not None:
            self.timings["fork_queue_ms"] = self.timings.get("fork_queue_ms", 0) + int(
                (time.monotonic() - self.queued_at) * 1000
            )
            self.queued_at = None

    def phase(self, stage: str, attempt: int = 1) -> None:
        self.finish_queue()
        if stage == "queue":
            self.queued_at = time.monotonic()
        self.peak_attempts = max(self.peak_attempts, attempt)
        self.stage, self.attempts = stage, attempt
        self.progress(stage, attempt)

    def remaining(self, cap: float) -> float:
        # Dispatched calls still publish ownership and perform cleanup outside this budget.
        if self.stop.is_set():
            raise CancelledError
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise BridgeError(
                "Worker startup timed out before admission. Check worker_result with verbose=true.",
                code="turn_timeout",
            )
        return min(cap, left)

    @contextmanager
    def activate(self):
        token = worker_startup.set(self)
        try:
            yield
        finally:
            worker_startup.reset(token)


worker_startup: ContextVar[WorkerStartup | None] = ContextVar("worker_startup", default=None)


def startup_timeout(cap: float) -> float:
    startup = worker_startup.get()
    return startup.remaining(cap) if startup else cap


def transient_rpc(exc: BaseException) -> bool:
    if isinstance(exc, (WebSocketException, httpx.TransportError, ConnectionError, TimeoutError)):
        return True
    if not isinstance(exc, (AsbRpcError, BackendError)) or exc.code not in ("asb_rpc_error", "backend_error"):
        return False
    rpc = str(getattr(exc, "rpc_code", "") or "").upper()
    return (
        exc.status_code in RETRYABLE_ASB_STATUS
        or exc.status_code in (409, 429)
        or rpc in {"4", "10", "13", "14", "DEADLINE_EXCEEDED", "ABORTED", "INTERNAL", "UNAVAILABLE"}
        or (not rpc and exc.status_code in (None, 200))
    )


def _ambiguous_response(status, rpc) -> bool:
    return (
        status == 408
        or (status or 0) >= 500
        or str(rpc).upper()
        in {
            "1",
            "CANCELLED",
            "2",
            "UNKNOWN",
            "4",
            "DEADLINE_EXCEEDED",
            "13",
            "INTERNAL",
            "14",
            "UNAVAILABLE",
            "15",
            "DATA_LOSS",
        }
    )


def submission_evidence(exc: BaseException) -> str:
    """A transport failure after dispatch overrides even a typed capacity error."""
    # WorkerSession adds the route-specific quota code around a typed ASB rejection.
    # Inspect the original RPC, including any ambiguous transport cause.
    if (
        isinstance(exc, UsageLimitExceededError)
        and exc.code == "dot_worker_limit"
        and isinstance(exc.__cause__, UsageLimitExceededError)
    ):
        exc = exc.__cause__
    if isinstance(exc, BridgeError) and exc.code == "upstream_unavailable" and exc.details.get("local") is True:
        return "rejected"
    connect_errors = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
    if isinstance(exc, connect_errors) or isinstance(exc.__cause__, connect_errors):
        return "rejected"
    if isinstance(exc, (ValidationError, AuthError, UpstreamForbidden)):
        return "rejected"
    if not isinstance(exc, AsbRpcError) or exc.__cause__ or _ambiguous_response(exc.status_code, exc.rpc_code):
        return "unknown"
    if exc.status_code in (400, 401, 403, 404, 429) or (exc.status_code == 409 and exc.rpc_code is None):
        return "rejected"
    if str(exc.rpc_code).upper() in {
        "3",
        "INVALID_ARGUMENT",
        "5",
        "NOT_FOUND",
        "7",
        "PERMISSION_DENIED",
        "8",
        "RESOURCE_EXHAUSTED",
        "10",
        "ABORTED",
        "12",
        "UNIMPLEMENTED",
        "16",
        "UNAUTHENTICATED",
    }:
        return "rejected"
    return "unknown"


def rejected_before_commit(exc: BaseException) -> bool:
    return submission_evidence(exc) == "rejected"


def definitive_rpc_refusal(exc):
    return _definitive_rpc_refusal(exc)


def authority_unavailable(exc):
    """Explicit transport or service outage evidence that can justify using an existing proof."""
    return classify_failure(exc) == Outcome.TRANSIENT


def retry_rpc(call, *, mutation=False, admission=False, confirm_ambiguous_read=False):
    """Retry a read, idempotent submission, or definitively uncommitted mutation."""
    startup = worker_startup.get()
    if _retry_owner.get():
        return call()
    ambiguous = None
    confirmation_deadline = time.monotonic() + 60 if confirm_ambiguous_read else None
    with upstream.retry_operation():
        for attempt in range(1, 5 if confirm_ambiguous_read and not mutation else 4):
            if startup:
                startup.remaining(90)
            try:
                with upstream.request_deadline(confirmation_deadline) if attempt == 4 else nullcontext():
                    return call()
            except Exception as exc:
                if admission and startup:
                    if startup.turn_created is True:
                        raise
                    if startup.turn_created is None and not rejected_before_commit(exc):
                        raise
                ambiguous_response = (
                    confirm_ambiguous_read
                    and not mutation
                    and isinstance(exc, (AsbRpcError, BackendError))
                    and exc.code in ("asb_rpc_error", "backend_error")
                    and not getattr(exc, "rpc_code", None)
                    and exc.status_code == 200
                )
                if ambiguous_response:
                    ambiguous = exc
                if classify_failure(exc) == Outcome.REFUSED:
                    raise
                if not transient_rpc(exc) or (mutation and not rejected_before_commit(exc)):
                    if ambiguous is not None and (authority_unavailable(exc) or isinstance(exc, ObservationConflict)):
                        raise ambiguous from exc
                    raise
                if attempt < 3 or (attempt == 3 and ambiguous_response):
                    delay = backoff(attempt - 1, getattr(exc, "retry_after", None))
                    deadline = min(current_deadline() or float("inf"), startup.deadline if startup else float("inf"))
                    if attempt == 3 and ambiguous_response:
                        deadline = min(deadline, confirmation_deadline)
                    if delay <= 10 and time.monotonic() + delay + 0.05 < deadline:
                        if startup:
                            startup.phase(startup.stage, attempt + 1)
                            if startup.stop.wait(delay):
                                raise CancelledError from exc
                        else:
                            time.sleep(delay)
                        if not confirm_ambiguous_read or time.monotonic() < deadline:
                            continue
                # A later timeout cannot resolve an ambiguous authority reply or enable cached access.
                if ambiguous is not None and ambiguous is not exc:
                    raise ambiguous from exc
                raise


def is_idempotent_method(method: str) -> bool:
    return method.rsplit("/", 1)[-1].startswith(IDEMPOTENT_PREFIXES)


def _is_read(method: str) -> bool:
    return is_idempotent_method(method) or method == RPC_METHODS["ATTACH"]


_catalog_lock = threading.Lock()
_catalog_efforts: set[str] = set()
_catalog_max_window = 0


def register_catalog_limits(efforts: Any, max_window: int | None) -> None:
    """Record efforts and the largest window a live or cached catalog offered (a process-wide cache)."""
    global _catalog_max_window
    clean = {e for e in efforts if isinstance(e, str) and wire._EFFORT_RE.match(e)}
    with _catalog_lock:
        _catalog_efforts.update(clean)
        if type(max_window) is int and max_window > _catalog_max_window:
            _catalog_max_window = max_window


def known_efforts() -> frozenset[str]:
    """VALID_EFFORTS plus every effort a catalog offered plus wire.json `limits.extra_efforts`."""
    with _catalog_lock:
        seen = set(_catalog_efforts)
    return frozenset(VALID_EFFORTS | seen | set(wire.value("limits.extra_efforts")))


def max_context_window() -> int:
    """Largest window advertised by a catalog or wire.json, with a cold-start fallback."""
    override = wire.value("limits.max_context_window")
    with _catalog_lock:
        seen = _catalog_max_window
    return max(seen, override if type(override) is int else 0) or CONTEXT_WINDOW_FALLBACK


# Built-in Codex Cloud tool names (aeon_child and Dot worker) shadowed unless aliased with `local__`.
CLOUD_BUILTIN_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "exec_command",
        "write_stdin",
        "apply_patch",
        "view_image",
        "list_mcp_resources",
        "list_mcp_resource_templates",
        "read_mcp_resource",
        "wait_for_environment",
        "clock__curr_time",
        "image_gen__imagegen",
        "message_user__request_user_input",
        "exec",
        "wait",
        "request_user_input_async",
        "send_message_to_user_async",
        "spawn_agent",
        "send_message",
        "wait_agent",
        "list_agents",
        "interrupt_agent",
        "followup_task",
        "shell",
        "shell_command",
        "local_shell",
        "update_plan",
        "request_user_input",
        "send_input",
        "close_agent",
        "resume_agent",
        # Built-ins a forked Dot worker exposes in addition (2026-12-14 tool listing on a fork).
        "list_agent_models",
        "request_plugin_install",
        "skills__list",
        "skills__read",
        "web__run",
    }
)

# Namespaces the cloud runtime already owns; a client namespace with one of these names is aliased.
CLOUD_BUILTIN_NAMESPACES: frozenset[str] = frozenset(
    {"functions", "collaboration", "clock", "image_gen", "skills", "web", "message_user"}
)

LOCAL_TOOL_PREFIX = "local__"


def normalize_rpc_method(method: str) -> str:
    """Ensure ASB RPC methods carry the active package prefix (default `/oaiproto.codex_app_server_backend.`)."""
    if method.startswith("/"):
        return method
    return _full_method(method)


def _wire_enum(name: str) -> str:
    """The wire spelling of an outbound enum string (wire.json `asb.enums`)."""
    return str(wire.table("asb.enums").get(name, name))


def alias_tool_name(name: str) -> str:
    """Prefix cloud built-in tool names with `local__` so Prewarm does not shadow them."""
    if name in CLOUD_BUILTIN_TOOL_NAMES:
        return f"{LOCAL_TOOL_PREFIX}{name}"
    return name


def unalias_tool_name(name: str) -> str:
    """Strip `local__` prefix when dispatching back to a local dynamic tool handler."""
    if name.startswith(LOCAL_TOOL_PREFIX):
        stripped = name[len(LOCAL_TOOL_PREFIX) :]
        if stripped in CLOUD_BUILTIN_TOOL_NAMES:
            return stripped
    return name


def alias_dynamic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of dynamic tool specifications with built-in names safely aliased."""
    aliased: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        check_generation_tool(tool)
        copy = dict(tool)
        raw_name = copy.get("name")
        if isinstance(raw_name, str) and raw_name:
            copy["name"] = alias_tool_name(raw_name)
        aliased.append(copy)
    return aliased


def _validate_policy(sandbox_mode: str, approval_policy: str, *, allow_danger_sandbox: bool) -> None:
    if not allow_danger_sandbox:
        if sandbox_mode not in SAFE_SANDBOX_MODES:
            raise ValidationError(
                f"Refusing non-readonly sandbox mode {sandbox_mode!r} without explicit allow_danger_sandbox=True."
            )
        if approval_policy not in SAFE_APPROVAL_POLICIES:
            raise ValidationError(
                f"Refusing non-default approval policy {approval_policy!r} without explicit allow_danger_sandbox=True."
            )


def _validate_effort(effort: str | None) -> str:
    if not effort:
        return DEFAULT_ASB_EFFORT
    norm = effort.strip().lower()
    known = known_efforts()
    if norm not in known:
        raise ValidationError(
            f"Unsupported reasoning effort {effort!r}; expected one of {sorted(known)}.", code="unsupported_effort"
        )
    return norm


def auto_compact_limit(window: int) -> int:
    """Leave one quarter of the configured window for tool output and the answer."""
    return window * 3 // 4


def _validate_context_window(window: int | None) -> int | None:
    if window is None:
        return None
    val = int(window)
    top = max_context_window()
    if val < MIN_MODEL_CONTEXT_WINDOW or val > top:
        raise ValidationError(f"model_context_window must be between {MIN_MODEL_CONTEXT_WINDOW} and {top}.")
    return val


# Wire names for optional AddUserMessage fields (proto native_add_user_message_request), read through
# wire.json `asb.add_user_message_fields` so a renamed field needs no code change.
ADD_USER_MESSAGE_FIELDS: wire.WireMap = wire.WireMap("asb.add_user_message_fields")
# Prewarm labels that make a thread a Dot worker. Nested keys stay snake_case on purpose: the server
# rejects `aeonId` and requires the `{"values": {...}}` map for responsesapi_client_metadata.
PREWARM_LABEL_FIELDS: wire.WireMap = wire.WireMap("asb.prewarm_label_fields")
REASONING_SUMMARY_VALUES: dict[str, dict[str, str]] = {
    "auto": {"string": "REASONING_SUMMARY_STRING_AUTO"},
    "concise": {"string": "REASONING_SUMMARY_STRING_CONCISE"},
    "detailed": {"string": "REASONING_SUMMARY_STRING_DETAILED"},
    "none": {"string2": "REASONING_SUMMARY_STRING2_NONE"},
}
ADD_USER_MESSAGE_MODES: dict[str, str] = {
    "steer": "ADD_USER_MESSAGE_REQUEST_MODE_STEER",
    "queue": "ADD_USER_MESSAGE_REQUEST_MODE_QUEUE",
    "start_if_idle": "ADD_USER_MESSAGE_REQUEST_MODE_START_IF_IDLE",
}


def _optional_turn_fields(**values: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in values.items():
        if value is None:
            continue
        wire = ADD_USER_MESSAGE_FIELDS[name]
        if name == "environments":
            value = {"values": list(value)}
        elif name == "approval_policy":
            value = {"string": _wire_enum(value)}
        elif name == "summary":
            if value not in REASONING_SUMMARY_VALUES:
                raise ValidationError(f"Unsupported reasoning summary {value!r}.")
            value = {k: _wire_enum(v) for k, v in REASONING_SUMMARY_VALUES[value].items()}
        elif name == "mode":
            if value not in ADD_USER_MESSAGE_MODES:
                raise ValidationError(f"Unsupported turn mode {value!r}.")
            value = _wire_enum(ADD_USER_MESSAGE_MODES[value])
        elif name in ("output_schema", "turn_context", "sandbox_policy") and not isinstance(value, dict):
            raise ValidationError(f"{name} must be a JSON object.")
        out[wire] = value
    return out


def _extract_server_request_id(id_obj: Any) -> str:
    if isinstance(id_obj, str):
        return id_obj
    if isinstance(id_obj, dict):
        if isinstance(id_obj.get("string"), str) and id_obj["string"]:
            return id_obj["string"]
        if id_obj.get("integer") is not None:
            return str(id_obj["integer"])
    return ""


def _extract_codex_error_info(err_obj: Any) -> str | None:
    if not isinstance(err_obj, dict):
        return None
    info = err_obj.get("codexErrorInfo") or err_obj.get("codex_error_info") or err_obj.get("errorInfo")
    if isinstance(info, str) and info.strip():
        return info.strip()
    if isinstance(info, dict):
        if isinstance(info.get("string"), str) and info["string"].strip():
            return info["string"].strip()
        for k in info:
            return str(k)
    return None


# Server wording, lowercased. A thread that is gone, as opposed to a method that is gone.
THREAD_GONE_NEEDLES: tuple[str, ...] = ("thread not found", "unknown thread", "is archived", "thread access denied")
# A method the server does not serve (renamed, removed, or never routed by the app-server).
METHOD_GONE_NEEDLES: tuple[str, ...] = (
    # Measured 2026-12-14: an unknown method answers HTTP 400, gRPC 3, with this text.
    "unknown or unsupported http grpc method",
    "unsupported app-server method",
    "unknown method",
    "method not found",
    "unimplemented",
    "not implemented",
)
_RPC_NOT_FOUND_CODES = (5, "5", "NOT_FOUND", "not_found")
_RPC_UNIMPLEMENTED_CODES = (12, "12", "UNIMPLEMENTED", "unimplemented")


def _is_thread_not_found(status_code: int | None, rpc_code: Any, message: str) -> bool:
    if rpc_code in _RPC_NOT_FOUND_CODES:
        return True
    low = message.lower()
    return any(needle in low for needle in THREAD_GONE_NEEDLES)


def _is_method_unavailable(status_code: int | None, rpc_code: Any, message: str) -> bool:
    """A method-level refusal. A bare HTTP 404 with no gRPC NOT_FOUND and no thread wording is a missing
    method, never a purged thread: treating it as a thread would silently drop every source."""
    if rpc_code in _RPC_UNIMPLEMENTED_CODES or status_code == 501:
        return True
    low = message.lower()
    if any(needle in low for needle in METHOD_GONE_NEEDLES):
        return True
    return status_code == 404 and not _is_thread_not_found(status_code, rpc_code, message)


class Throttled(UsageLimitExceededError):
    """A generic HTTP throttle gives no evidence of a Dot or Codex balance."""

    code = "rate_limit_exceeded"


class TurnFailedError(BridgeError):
    """The service answered, and its answer says that the turn itself failed. No RPC failed here."""

    code = "asb_rpc_error"


class AnswerUnreadableError(BridgeError):
    """The turn is known to be finished. No source could supply its final answer.

    `draft` is the last message that the service holds without the mark of a final answer."""

    code = "stream_lost"

    def __init__(self, cause: BaseException | None = None, *, draft: str = "") -> None:
        super().__init__(
            "The turn finished. Its answer could not be read. Retry the same request to read it again. "
            "This does not start the turn again.",
            details={"outcome": "answer_unreadable"},
        )
        self.draft = draft or getattr(cause, "draft", "")
        # The cause is no RPC failure of the turn, so it stays out of the exception chain.
        if cause is not None and not isinstance(cause, AnswerUnreadableError):
            self.details["cause"] = getattr(cause, "code", type(cause).__name__)


class IncompleteHistoryError(AsbRpcError):
    """The service supplied the items of a turn, but they are cut off or contradict each other."""


class AsbInvalidArgumentError(AsbRpcError):
    """The server rejected the request shape or a field value (gRPC INVALID_ARGUMENT / HTTP 400)."""

    code = "invalid_argument"


def _is_invalid_argument(status_code: int | None, rpc_code: Any) -> bool:
    if status_code == 400:
        return True
    return rpc_code in (3, "3", "INVALID_ARGUMENT", "invalid_argument")


def _parse_asb_retry_after(header_val: str | None, server_date: str | None = None) -> float | None:
    from .backend import _parse_retry_after

    return _parse_retry_after(header_val, server_date)


def _diagnostic_text(response: httpx.Response) -> str:
    data = upstream.diagnostic_bytes(response)
    # A valid JSON prefix followed by unread bytes is not an RPC diagnosis.
    if len(data) > upstream.MAX_DIAGNOSIS_BYTES:
        return ""
    return data.decode("utf-8", errors="replace")


def _rpc_code(*values):
    # HTTP envelope codes can coexist with a gRPC enum in a nested status.
    for value in values:
        if isinstance(value, str) and value.upper() in GRPC_NAMES:
            return value.upper()
        if type(value) in (int, str):
            number = str(value)
            if len(number) <= 2 and number.isascii() and number.isdigit() and int(number) < len(GRPC_NAMES):
                return value
    return next((v for v in values if type(v) in (str, int) and v), None)


_UNKNOWN_RPC = ("2", "UNKNOWN")
_LIMIT_CODES = frozenset(
    {
        "USAGE_LIMIT_EXCEEDED",
        "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED",
        "INSUFFICIENT_QUOTA",
        "CREDITS_DEPLETED",
        "DOT_WORKER_LIMIT",
    }
)


def _service_details(info: Any, text: str) -> dict[str, Any]:
    """What the service said, for the log and typed details. `text` is already redacted."""
    code = str(info or "").upper().removeprefix("CODEX_ERROR_INFO_STRING_")
    return {
        "service_code": code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) else None,
        "service_error": text[:240],
    }


def _policy_refusal(error, *, method=None):
    """Read only explicit service error fields. A model's output is never evidence."""
    if not isinstance(error, dict):
        return None
    for value in (
        _extract_codex_error_info(error),
        error.get("code"),
        error.get("type"),
        str(error.get("additionalDetails", "")).removeprefix("Original Codex error code: "),
    ):
        if not isinstance(value, str):
            continue
        name = value.casefold().replace("_", "").replace("-", "").removeprefix("codexerrorinfostring")
        if name in {
            "cyberpolicy",
            "policyrefusal",
            "policyviolation",
            "contentpolicyviolation",
            "safetypolicyviolation",
            "policydenied",
            "contentfilter",
        }:
            message = error.get("message")
            reason = redact_text(rpc_log.probe_error(message))[:500] if isinstance(message, str) else ""
            return PolicyRefusal(reason, method=method, codex_error_info=value)
    return None


def _turn_failure(method: str, error: dict[str, Any]) -> BridgeError:
    """The cause of a turn that the service reports as failed. Specific refusals keep their own type."""
    cause = _unwrap_asb_error(method, None, error)
    if type(cause) is not AsbRpcError or cause.code != "asb_rpc_error":
        return cause
    if cause.rpc_code is not None and str(cause.rpc_code).upper() not in _UNKNOWN_RPC:
        return cause
    text = str(cause).removeprefix(f"ASB {method} error: ")
    details = {"turn_failed": True, **_service_details(cause.codex_error_info, text)}
    rpc_log.service_error("turn_failed", method, None, details)
    # The service text can quote the conversation. The client gets the code only.
    action = "Check the original result before retrying."
    if details["service_code"] in {"CONTEXTWINDOWEXCEEDED", "CONTEXT_WINDOW_EXCEEDED"}:
        action = "Shorten the conversation history before sending it again."
    return TurnFailedError(
        f"The service ended the turn with an error ({details['service_code'] or 'no service code'}, reported by "
        f"{method.rsplit('/', 1)[-1]}). {action}",
        details=details,
    )


def _names_a_turn(raw_body) -> bool:
    """An error beside a turn or its admission does not prove that a submission was refused."""
    if isinstance(raw_body, str):
        try:
            raw_body = json.loads(raw_body)
        except ValueError:
            return False
    parts, found = [raw_body], False
    for _ in range(4):  # The body, its error or response, and what these hold.
        parts = [part for part in parts if isinstance(part, dict)]
        found = found or any(part.get(key) for part in parts for key in ("turnId", "turn_id", "turn"))
        found = found or any(
            part.get(key) and ADMISSION_OUTCOMES.get(str(part[key])) != "refused"
            for part in parts
            for key in ("admissionOutcome", "admission_outcome")
        )
        parts = [value for part in parts for value in part.values()]
    return found


def _unwrap_asb_error(
    method: str,
    status_code: int | None,
    raw_body: str | dict[str, Any],
    *,
    retry_after: float | None = None,
) -> AsbRpcError:
    error = _typed_asb_error(method, status_code, raw_body, retry_after=retry_after)
    if method == RPC_METHODS["ADD_USER_MESSAGE"] and _names_a_turn(raw_body):
        error.names_a_turn = True
    return error


def _typed_asb_error(
    method: str,
    status_code: int | None,
    raw_body: str | dict[str, Any],
    *,
    retry_after: float | None = None,
) -> AsbRpcError:
    """Extract readable RPC error message & code, returning typed subclasses when applicable."""
    parsed: dict[str, Any] | None = raw_body if isinstance(raw_body, dict) else None
    if isinstance(raw_body, str):
        try:
            candidate = json.loads(raw_body)
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None

    rpc_code: str | int | None = None
    codex_error_info: str | None = None
    message: str = ""
    limit_message = None
    if parsed is not None:
        err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
        if refusal := _policy_refusal(err_obj, method=method) or _policy_refusal(parsed, method=method):
            return refusal
        rpc_code = _rpc_code(err_obj.get("code"), parsed.get("code"), err_obj.get("status"), parsed.get("status"))
        if dot_limits.daily_notice(parsed, err_obj):
            daily = AsbRpcError(dot_limits.DAILY_MESSAGE, method=method, status_code=status_code, rpc_code=rpc_code)
            daily.code = dot_limits.DAILY
            return daily
        codex_error_info = _extract_codex_error_info(err_obj) or _extract_codex_error_info(parsed)
        if (
            err_obj.get("code") == "model_unavailable"
            and status_code in (None, 400, 404, 422)
            and method in (RPC_METHODS["ADD_USER_MESSAGE"], RPC_METHODS["ATTACH"], RPC_METHODS["LIST_TURNS"])
        ) or (
            status_code is None
            and method in (RPC_METHODS["ATTACH"], RPC_METHODS["LIST_TURNS"])
            and codex_error_info == "CODEX_ERROR_INFO_STRING_OTHER"
            and err_obj.get("additionalDetails") == "Original Codex error code: modelNotFound"
        ):
            refusal = ModelUnavailableError(
                "Dot refused the requested model. Choose a different model.",
                method=method,
                rpc_code=rpc_code,
                codex_error_info=codex_error_info,
            )
            named = re.search(r"'([a-z0-9][a-z0-9._-]{0,63})' model\b", str(err_obj.get("message") or ""))
            refusal.named = named[1] if named else None
            return refusal
        msg = err_obj.get("message") or parsed.get("message") or err_obj.get("detail")
        if isinstance(msg, str) and msg.strip():
            stripped = msg.strip()
            if (
                method not in (RPC_METHODS["ATTACH"], RPC_METHODS["LIST_TURNS"])
                and stripped.startswith("{")
                and stripped.endswith("}")
            ):
                try:
                    inner = json.loads(stripped)
                    if isinstance(inner, dict):
                        inner_err = inner.get("error") if isinstance(inner.get("error"), dict) else inner
                        if refusal := _policy_refusal(inner_err, method=method):
                            return refusal
                        msg = str(inner_err.get("message") or inner.get("detail") or msg)
                        rpc_code = _rpc_code(
                            rpc_code,
                            inner_err.get("code"),
                            inner_err.get("status"),
                            inner.get("code"),
                            inner.get("status"),
                        )
                        codex_error_info = codex_error_info or _extract_codex_error_info(inner_err)
                except ValueError:
                    pass
            message = msg
            limit_message = err_obj.get("message")
        else:
            message = json.dumps(parsed)[:240]
    else:
        message = str(raw_body)[:240]

    if re.search(r"data:(?:image|audio|video|application)/|saved_?path|image_?generation|;base64,", message, re.I):
        message = "ASB rejected media."
    clean_msg = redact_text(rpc_log.probe_error(message or f"ASB RPC {method} failed (HTTP {status_code})"))
    full_msg = f"ASB {method} error: {clean_msg}"

    limit = str(codex_error_info or rpc_code).upper()
    verified = limit in _LIMIT_CODES
    unknown = str(rpc_code).upper() in _UNKNOWN_RPC
    details = None
    if unknown or (rpc_code is None and (status_code or 0) >= 500):
        details = _service_details(codex_error_info, clean_msg)
        rpc_log.service_error("rpc_unknown", method, status_code, details)
    # Only a read may take the type of the limit. A submission with this answer can still have run,
    # and callers send the work again after a limit.
    if _ambiguous_response(status_code, rpc_code) and not (unknown and verified and _is_read(method)):
        return AsbRpcError(
            full_msg,
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
            details=details,
        )

    # Checked first: a managed container refusal arrives as HTTP 429 and is not a quota refusal.
    env_cls = cloud_env_error_class(clean_msg)
    if env_cls is not None:
        if env_cls is CloudEnvBusyError and retry_after is None:
            retry_after = CLOUD_ENV_BUSY_RETRY_S
        return env_cls(
            full_msg,
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
        )
    from .credits import workspace_exhausted

    if workspace_exhausted(message) or workspace_exhausted(parsed) or workspace_exhausted(codex_error_info):
        return WorkspaceCreditsExhaustedError(
            WorkspaceCreditsExhaustedError.message,
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
        )
    if status_code == 429 or verified:
        error_type = UsageLimitExceededError if verified else Throttled
        error = error_type(
            full_msg,
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
        )
        error.retry_after_from_header = retry_after is not None
        if method == RPC_METHODS["LIST_TURNS"] or (
            method == RPC_METHODS["ATTACH"]
            and isinstance(parsed, dict)
            and isinstance(err_obj.get("codexErrorInfo"), dict)
            and err_obj["codexErrorInfo"].get("string") == "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"
        ):
            dot_limits.attach_retry(error, limit, limit_message, source=method.rsplit("/", 1)[-1])
        return error
    if _is_method_unavailable(status_code, rpc_code, clean_msg):
        return RpcUnavailableError(
            f"ASB method {method} is not available on the server ({clean_msg}). The backend renamed or "
            "removed it; check `dot_bridge contract` and wire.json `asb.methods`.",
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
        )
    if _is_thread_not_found(status_code, rpc_code, clean_msg):
        return ThreadNotFoundError(
            full_msg,
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
        )
    error_type = AsbInvalidArgumentError if _is_invalid_argument(status_code, rpc_code) else AsbRpcError
    return error_type(
        full_msg,
        method=method,
        rpc_code=rpc_code,
        status_code=status_code,
        codex_error_info=codex_error_info,
        retry_after=retry_after,
    )


def model_hidden(row: dict[str, Any]) -> bool:
    return bool(row.get("hidden")) or row.get("visibility") == "hide"


def extract_models_from_response(res: dict[str, Any], *, include_hidden: bool = False) -> list[dict[str, Any]]:
    """Extract model entries from live `data.values[]` or fallback `models[]`/`data[]` shapes."""
    data_obj = res.get("data")
    if isinstance(data_obj, dict) and isinstance(data_obj.get("values"), list):
        raw = data_obj["values"]
    elif isinstance(data_obj, list):
        raw = data_obj
    elif isinstance(res.get("models"), list):
        raw = res["models"]
    else:
        raw = []
    return [m for m in raw if isinstance(m, dict) and (include_hidden or not model_hidden(m))]


TurnInput = str | list[MediaPart] | tuple[MediaPart, ...]
_IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")
_IMAGE_PREFIXES = tuple(f"data:{mime};base64," for mime in _IMAGE_MIMES)


def checked_input(value: TurnInput, *, tool=False) -> TurnInput:
    """Freeze normalized parts before any admission, including attach or prewarm."""
    if isinstance(value, str):
        if not tool and not value.strip():
            raise ValidationError("prompt is required.")
        return value
    if not isinstance(value, (tuple, list)):
        raise MediaError()
    parts = tuple(value)
    for part in parts:
        if not isinstance(part, MediaPart):
            raise MediaError()
        if part.kind == "text":
            continue
        # Neither route has demonstrated audio or upstream file-ID support.
        # Only send expanded, decoded images. Never pass URLs or local paths through.
        if part.kind != "image":
            raise MediaError(
                "Use an explicit client tool or a managed worker for this media.", code="unsupported_media"
            )
        if part.mime not in _IMAGE_MIMES or not part.pixels or part.detail not in ("auto", "original", "high", "low"):
            raise MediaError()
    validate_parts(parts, converted=True)
    if not tool and not any(p.kind != "text" or p.text.strip() for p in parts):
        raise ValidationError("prompt is required.")
    return parts


def input_values(value: TurnInput, *, tool=False) -> list[dict]:
    value = checked_input(value, tool=tool)
    text_key = "inputText" if tool else "text"
    if isinstance(value, str) or not value:
        return [{text_key: {"text": value or ""}}]
    fields = wire.table("asb.media_fields")
    items = []
    for part in value:
        if part.kind == "text":
            items.append({text_key: {"text": part.text}})
        elif tool:
            items.append({fields["tool_image"]: {fields["tool_url"]: part.data_url()}})
        else:
            image = {
                fields["url"]: part.data_url(),
                fields["detail"]: _wire_enum("IMAGE_DETAIL_" + part.detail.upper()),
            }
            items.append({fields["image"]: {fields["image"]: image}})
    return items


_TOOL_BLOCK_TYPES = (
    "text",
    "input_text",
    "output_text",
    "image",
    "image_url",
    "input_image",
    "inputImage",
    "audio",
    "input_audio",
    "video",
    "input_video",
    "video_url",
    "file",
    "input_file",
    "resource",
    "document",
    "localImage",
    "localAudio",
)


def _tool_output(value: Any) -> list[dict]:
    """Legacy handlers may return ordinary JSON, A parts, or typed client content."""
    blocks = value if isinstance(value, (list, tuple)) else [value]
    if any(isinstance(block, MediaPart) for block in blocks):
        return input_values(blocks, tool=True)
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") in _TOOL_BLOCK_TYPES:
            return input_values(normalize_parts(blocks, role="tool"), tool=True)
        if block.keys() & {"inputImage", "inputAudio", "imageUrl", "image_url", "file_id", "file_data"}:
            raise MediaError("Use normalized media or typed tool content.")
    return input_values(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), tool=True)


def _tool_items(items: list[dict]) -> list[dict]:
    """Accept only the two supported ASB variants, even for preformed replies."""
    names = wire.table("asb.media_fields")
    image, url = names["tool_image"], names["tool_url"]
    result = []
    for item in items:
        if isinstance(item, dict) and len(item) == 1:
            if isinstance(item.get("text"), str):
                result.append({"inputText": {"text": item["text"]}})
                continue
            text = item.get("inputText")
            if isinstance(text, dict) and len(text) == 1 and isinstance(text.get("text"), str):
                result.append(item)
                continue
            body = item.get(image)
            # Drivers supply data URLs from validated A parts. Never forward
            # a raw upstream ID, remote URL, local path or sibling variant.
            if (
                isinstance(body, dict)
                and len(body) == 1
                and isinstance(body.get(url), str)
                and body[url].startswith(_IMAGE_PREFIXES)
            ):
                result.append(item)
                continue
        raise MediaError("Unsupported ASB tool content.", code="unsupported_media")
    return result or [{"inputText": {"text": ""}}]


HISTORY_PAGES = 50


def _item_id(entry: dict):
    """The id of one history entry, typed (`agentMessage: {id}`) or flat."""
    item = entry.get("item", entry)
    return _message_id(item, entry) or next(
        (ident for body in item.values() if isinstance(body, dict) and (ident := _message_id(body, {}))), None
    )


def scoped_items(client, thread_id: str, turn_id: str) -> list[dict]:
    """Only accept a complete, turn-scoped history, page by page. Never fetch an item's savedPath."""
    collected: list[dict] = []
    cursors: list[str] = []
    ids: set[str] = set()
    image_names = generation_names()
    for _ in range(HISTORY_PAGES):
        page = client.list_items(thread_id, turn_id=turn_id, limit=200, **({"cursor": cursors[-1]} if cursors else {}))
        if not isinstance(page, dict):
            break
        data = page.get("data")
        items = data.get("values") if isinstance(data, dict) else page.get("items")
        envelopes = [envelope for envelope in (page, data) if isinstance(envelope, dict)]
        if (
            not isinstance(items, list)
            or not all(isinstance(item, dict) and isinstance(item.get("item", item), dict) for item in items)
            or any(
                _scope_id("thread", envelope) not in (None, thread_id)
                or _scope_id("turn", envelope) not in (None, turn_id)
                for envelope in envelopes
            )
        ):
            break
        # Exact replays on a page are harmless. GeneratedImages validates progress,
        # metadata and final bytes for the same image before publishing anything.
        found = {}
        for entry in items:
            item = entry.get("item", entry)
            image = item.get("type") in image_names or any(name in item for name in image_names)
            for body in (entry, item, *item.values()):
                if isinstance(body, dict):
                    _check_scope(body, turn_id, thread_id, generation=image)
            ident = _item_id(entry)
            if ident:
                value = None if image else entry
                if ident in ids or found.setdefault(ident, value) != value:
                    raise IncompleteHistoryError("Incomplete item history.", method=RPC_METHODS["LIST_ITEMS"])
        ids.update(found)
        collected.extend(items)
        more = [e[k] for e in envelopes for k in ("nextCursor", "next_cursor") if k in e]
        if any(not isinstance(v, str) or v != more[0] for v in more):
            break
        if not more or not more[0]:
            return collected
        if not items or more[0] in cursors:
            break
        cursors.append(more[0])
    raise IncompleteHistoryError("Incomplete item history.", method=RPC_METHODS["LIST_ITEMS"])


_STREAM_MISMATCH = "The confirmed result differs from the stream. Check the original turn before retrying."


def _message_snapshot(item, envelope, *, direct=False):
    """Unlike the answer projection, stream validation also needs commentary and empty messages."""
    if not isinstance(item, dict):
        return None
    message = item.get("agentMessage", item.get("assistantMessage", item))
    if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
        return None
    if (
        message is item
        and not direct
        and item.get("type") not in ("agentMessage", "assistantMessage")
        and item.get("role") != "assistant"
    ):
        return None
    if "text" not in message and "content" not in message:
        return None
    phase = message.get("phase")
    if isinstance(phase, dict):
        phase = phase.get("string")
    commentary = phase in ("commentary", "MESSAGE_PHASE_STRING_COMMENTARY")
    text = _message_text({**message, "phase": None}, direct=True)
    return _message_id(item, envelope), text, commentary


class _TurnText:
    """Match Attach deltas to their own completed items. Keep the answer projection separate."""

    def __init__(self, emit):
        self.emit = emit
        self.answer = MessageLog()
        self.fragments = ""
        self.pending = ""
        self.ident = None
        self.closed: dict[str, str] = {}
        self.anonymous: list[tuple[str, bool]] = []
        self.after_tool = False
        self.replaying = False
        self.replay_gap = False
        # The current stream delivered a complete visible message, and nothing followed it.
        self.last_confirmed = False
        self.interrupted_text = False
        self.replay = deque()
        self.offset = 0
        self.invalid = False
        self.result_text = None
        self.visible: list[tuple[str | None, str]] = []
        self.emitted: list[str] = []

    @property
    def text(self):
        if self.result_text is not None:
            return self.result_text
        tail = self.fragments + self.pending
        return self.answer.prefix + tail if tail.strip() else self.answer.text

    def begin_replay(self):
        # Attach can replay completed messages first, then the open message in new chunks.
        self.interrupted_text |= bool(self.pending or self.fragments or self.visible)
        self.replaying = True
        self.last_confirmed = False
        self.replay = deque(text for text, _ in self.anonymous)
        self.offset = 0

    def _send(self, delta, ident):
        if delta and self.emit:
            self.emitted.append(delta)
            self.emit(delta, ident)

    def delta(self, delta, ident):
        if not delta or ident in self.closed:
            return
        self.last_confirmed = False
        if self.replay_gap:
            return
        if self.replaying:
            prior = self.replay[0] if self.replay and not ident else self.fragments + self.pending
            part = prior[self.offset : self.offset + len(delta)]
            if not delta.startswith(part):
                # A new subscription may start in the middle. Hold the suffix
                # until the whole item can be checked against the emitted draft.
                self.replay_gap = True
                return
            self.offset += len(part)
            delta = delta[len(part) :]
            if not delta:
                return
            self.replaying = False
        if self.ident and ident and self.ident != ident:
            self.boundary()
        self.ident = ident or self.ident
        self.pending += delta
        self._send(delta, ident)

    def boundary(self):
        # A tool pause separates validation scopes, but is not a server
        # confirmation. Without any snapshots, callers get every delta.
        self.last_confirmed = False
        self.after_tool = True
        self.fragments += self.pending
        self.pending = ""
        self.ident = None

    def confirm(self, ident, text, commentary=False):
        self.last_confirmed = bool(text.strip()) and not commentary
        if ident in self.closed:
            self.invalid |= self.closed[ident] != text
            return
        if self.replaying and self.replay and not ident:
            self.invalid |= self.replay.popleft() != text
            self.offset = 0
            return
        # A delta ID correlates delivery, but only an item ID commits a durable
        # message to MessageLog. Legacy unkeyed snapshots replace one another.
        item_id = ident
        ident = ident or self.ident
        if self.ident and ident != self.ident:
            self.invalid = True
        draft = self.pending
        if not self.after_tool and not draft and not ident and not commentary and text and self.answer.draft == text:
            # Only an adjacent anonymous snapshot with no intervening event is a duplicate.
            return
        self.after_tool = False
        self.fragments = ""
        if not self.invalid and (draft.strip() or text.strip()):
            if not text.startswith(draft):
                self.invalid = True
            elif not commentary or draft:
                self._send(text[len(draft) :], ident)
        if ident:
            self.closed[ident] = text
        else:
            self.anonymous.append((text, commentary))
        if text.strip() and not commentary:
            self.answer.accept(item_id, text)
            self.visible.append((ident, text))
        self.pending = ""
        self.ident = None
        self.offset = 0
        self.replaying = False

    def history_writer(self, history):
        # Attach and ListItems do not always supply the same IDs. Match the earlier
        # visible positions first, reserving the last item for any open draft.
        count = sum(bool(row.text) for row in history) - bool(self.pending.strip())
        prior = deque(self.visible[-count:] if count > 0 else ())

        def write(text, ident):
            self.replaying = False
            if prior:
                previous, expected = prior.popleft()
                if not ident or not previous or previous == ident:
                    self.invalid |= expected != text
                    return
            if ident not in self.closed:
                self.answer.boundary()
            self.confirm(ident, text)

        return write

    def verify(self, history):
        last = next((row for row in reversed(history.history) if row.text), None)
        if self.pending.strip() or self.fragments.strip():
            self.invalid = True
        if self.visible:
            ident, text = self.visible[-1]
            if last is None or text != last.text or (ident and last.ident and ident != last.ident):
                self.invalid = True
        self.result_text = history.text

    def verify_replay(self, client, thread_id, turn_id, images):
        try:
            _verified_history(client, thread_id, turn_id, images)
        except BridgeError as exc:
            # Older endpoints can reject ListItems. A fresh, nonempty answer
            # after a pre-text disconnect can still finish on its own terminal.
            if (
                self.last_confirmed
                and not isinstance(exc, (GenerationError, PolicyRefusal))
                and not self.pending.strip()
                and not self.fragments.strip()
                and not (images.pending or images.incomplete or images.history)
            ):
                # The new stream carried the last message in full, then the end of the turn.
                images.finish()
                return
            if (
                not isinstance(exc.__cause__, RpcUnavailableError)
                or self.interrupted_text
                or not self.pending.strip()
                or images.pending
                or images.incomplete
                or images.history
            ):
                raise
            images.finish()
            return
        self.verify(images)

    def mismatch(self):
        if self.replaying:
            tail = self.fragments + self.pending
            return self.invalid or (self.offset < len(tail) and bool(tail.strip()))
        return self.invalid


class _TurnItems(GeneratedImages):
    """Validate repeated confirmations before the answer projection drops commentary or empty items."""

    def __init__(self, messages, files, emit=None):
        super().__init__(files, emit)
        self.messages = messages

    def snapshot(self, turn, turn_id, thread_id):
        super().snapshot(turn, turn_id, thread_id)
        if self.incomplete:
            return
        items = turn.get("items")
        if isinstance(items, dict):
            items = items.get("values")
        if not isinstance(items, list):
            return
        commentary_texts = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            snapshot = _message_snapshot(entry.get("item", entry), entry)
            if snapshot:
                ident, text, commentary = snapshot
                if not ident and commentary:
                    commentary_texts.append(text)
                elif ident in self.messages.closed:
                    self.messages.invalid |= self.messages.closed[ident] != text
                elif (
                    not text.strip()
                    and not commentary
                    and not self.text
                    and (self.messages.pending.strip() or self.messages.visible)
                ):
                    self.messages.invalid = True
        if commentary_texts and not self.incomplete:
            prior = [text for text, commentary in self.messages.anonymous if commentary]
            if len(prior) == len(commentary_texts):
                self.messages.invalid |= prior != commentary_texts

    def finish(self, emit_text=None):
        super().finish(emit_text or self.messages.history_writer(self.history))


def execution_state(client, thread_id: str, turn_id: str) -> str | None:
    """`running`, `ended` or None (this source does not know). Idle after another turn proves nothing."""
    try:
        reply = client.get_thread_execution_state(thread_id)
    except PolicyRefusal:
        raise
    except Exception:
        return None
    state = reply.get("state") if isinstance(reply, dict) else None
    if not isinstance(state, dict):
        return None
    # A state without this field has a shape that this code does not know.
    idle = state.get("isIdle", state.get("is_idle"))
    if idle is False:
        return "running"
    after = state.get("idleAfterTurnId", state.get("idle_after_turn_id"))
    return "ended" if idle is True and after == turn_id else None


def _last_message(items: list[dict]) -> tuple[str, bool]:
    """The text of the last item if it is a visible message, and whether the service marks it as final."""
    if not items:
        return "", False
    item = items[-1].get("item", items[-1])
    found = _message_snapshot(item, items[-1])
    if not found or found[2] or not found[1].strip():
        return "", False
    phase = item.get("agentMessage", item.get("assistantMessage", item)).get("phase")
    values = phase.values() if isinstance(phase, dict) else (phase,)
    return found[1], any(str(value).upper().endswith("FINAL_ANSWER") for value in values)


def recover_without_turns(client, thread_id: str, turn_id: str, images: GeneratedImages | None = None):
    """Read the turn from its execution state and items, for the case that ListTurns cannot describe it.

    Same result as `_try_recover_completed_turn`. None means that no source knows the turn.
    An idle thread proves that the turn ended, not that it succeeded. Only the mark of a final answer
    does that, so any other end raises `AnswerUnreadableError` and the replay decides."""
    state = execution_state(client, thread_id, turn_id)
    failure = None
    items = []
    try:
        items = scoped_items(client, thread_id, turn_id)
    except PolicyRefusal:
        raise
    except Exception as exc:
        failure = exc
    text, final = _last_message(items)
    if final:
        images = GeneratedImages(None) if images is None else images
        images.snapshot({"items": items}, turn_id, thread_id)
        return "completed", images.text, None, None
    if state == "ended":
        raise AnswerUnreadableError(draft=text) from failure
    return ("running", "", None, None) if state == "running" else None


def _uncertain_limit(exc: BaseException | None) -> BaseException | None:
    """A limit inside an UNKNOWN answer does not prove that a submitted turn was refused.

    Callers send the work again after a limit, so a reader of a submitted turn drops that type."""
    if not isinstance(exc, UsageLimitExceededError) or not _ambiguous_response(exc.status_code, exc.rpc_code):
        return exc
    return AsbRpcError(
        str(exc),
        method=exc.method,
        rpc_code=exc.rpc_code,
        status_code=exc.status_code,
        codex_error_info=exc.codex_error_info,
        retry_after=exc.retry_after,
        details=_service_details(exc.codex_error_info, str(exc)),
    )


def _half_budget():
    """Leave time for the other sources when one read hangs."""
    now, end = time.monotonic(), current_deadline()
    return nullcontext() if end is None else request_deadline(now + max(0, end - now) / 2)


def _recover_items(client, thread_id: str, turn_id: str, images: GeneratedImages) -> str:
    snapshot = {"items": scoped_items(client, thread_id, turn_id)}
    images.snapshot(snapshot, turn_id, thread_id)
    return images.text


def _finish_images(client, thread_id: str, turn_id: str | None, images: GeneratedImages, emit_text=None) -> None:
    if images.incomplete and turn_id:
        _verified_history(client, thread_id, turn_id, images, emit_text)
        return
    if images.pending and turn_id and images.files is not None:
        try:
            _recover_items(client, thread_id, turn_id, images)
        except PolicyRefusal:
            raise
        except (BridgeError, OSError):
            raise GenerationError() from None
    images.finish(emit_text)


def _finish_attached_turn(client, thread_id, turn_id, images):
    _finish_images(client, thread_id, turn_id, images)
    messages = images.messages
    if images.text:
        messages.verify(images)
        return
    if (messages.visible and not messages.pending) or (images.images and not messages.pending.strip()):
        return
    outcome = "no scoped history"
    if turn_id and callable(getattr(client, "list_items", None)):
        try:
            with request_deadline(time.monotonic() + 3):
                items = scoped_items(client, thread_id, turn_id)
            text = _extract_text_from_turn_items({"items": items})
        except PolicyRefusal:
            raise
        except (BridgeError, OSError, httpx.TransportError):
            outcome = "history unavailable"
        else:
            outcome = "no matching message"
            tail = messages.fragments + messages.pending
            draft = messages.answer.prefix + tail if tail else messages.text
            if text and text.startswith(draft):
                messages._send(text[len(draft) :], messages.ident)
                messages.result_text = text
                outcome = "message recovered"
            elif text and all(
                _scope_id("turn", entry) == turn_id or _scope_id("turn", entry.get("item", {})) == turn_id
                for entry in items
            ):
                # Legacy history can omit IDs. Only explicitly pinned rows can contradict a live draft.
                messages.invalid = True
                messages.result_text = text
                outcome = "conflicting message"
    _log.warning("Turn ended without a completed message item (%s).", outcome, extra={"bridge_safe": True})


def _verified_history(client, thread_id: str, turn_id: str, images: GeneratedImages, emit_text=None) -> str:
    """ListTurns may be a stub. Only a complete ListItems page proves an empty answer."""
    if images.history_verified:
        return images.text
    if images.incomplete or images.pending or not images.history:
        try:
            _recover_items(client, thread_id, turn_id, images)
        except (GenerationError, PolicyRefusal):
            raise
        except Exception as exc:
            # Dot workers share this path and refuse ephemeral=false. The caller adds advice for its own route.
            raise BridgeError("Completed turn answer unverified.", code="stream_lost") from exc
    images.finish(emit_text)
    images.history_verified = True
    return images.text


_REOPEN_S = 5.0
_MAX_REOPEN_S = 60.0


def _recent_running(observed, now):
    return observed is not None and now - observed < _REOPEN_S


def _recovery_delay(remaining, interval=_REOPEN_S):
    return min(interval, max(0.1, remaining / 2))


def _retry_history(exc, failures):
    # A transient transport failure supplies no evidence against the draft.
    cause = _uncertain_limit(exc.__cause__ or exc)
    return failures < replay.MAX_CHECKS or isinstance(cause, OSError) or transient_rpc(cause)


def check_generation_tool(tool: dict) -> None:
    # Wire support for receiving a result is no evidence of billing or entitlement.
    if tool.get("type") == "image_generation":
        raise ValidationError(
            "Native image generation is unverified. Advertise an explicit client generation function "
            "or render in a managed environment.",
        )


@dataclass
class AsbTurnResult:
    thread_id: str
    turn_id: str | None
    text: str
    status: str
    model: str = DEFAULT_ASB_MODEL
    effort: str = DEFAULT_ASB_EFFORT
    service_tier: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    events_count: int = 0
    dropped_cross_thread_events: int = 0
    wall_ms: int = 0
    server_duration_ms: int | None = None
    reattached: bool = False
    images: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "text": self.text,
            "status": self.status,
            "model": self.model,
            "effort": self.effort,
            "usage": self.usage,
            "tool_calls": self.tool_calls,
            "events_count": self.events_count,
            "wall_ms": self.wall_ms,
        }
        if self.service_tier:
            out["service_tier"] = self.service_tier
        if self.server_duration_ms is not None:
            out["server_duration_ms"] = self.server_duration_ms
        if self.dropped_cross_thread_events:
            out["dropped_cross_thread_events"] = self.dropped_cross_thread_events
        if self.images:
            out["images"] = self.images
        if self.reattached:
            out["reattached"] = True
        return out


class _StreamCloser:
    """Wake a dedicated reader. Only its thread closes HTTP and TLS handles."""

    def __init__(self, resp: Any, client: httpx.Client | None, cancel=None) -> None:
        self._stop = stop = cancel if cancel is not None else threading.Event()
        self._wake = resp.extensions.get("cancel_read")
        self.is_closed = False
        stream = resp.extensions.get("network_stream")
        if client is None or stream is None or self._wake is not None:
            return
        if sys.platform == "win32" and hasattr(stream, "read"):
            # Winsock shutdown can leave CPython parked in select. Poll below
            # HTTP framing, on this dedicated connection only. The controller
            # retains only the event, never a socket, SSL object or response.
            from httpcore import ReadTimeout

            read = stream.read

            def cancellable_read(max_bytes, timeout=None):
                end = time.monotonic() + timeout if timeout is not None else float("inf")
                while not stop.is_set():
                    left = end - time.monotonic()
                    if left <= 0:
                        raise ReadTimeout("Attach read timed out. Retry worker_wait.")
                    try:
                        return read(max_bytes, timeout=min(0.2, left))
                    except ReadTimeout:
                        if time.monotonic() >= end:
                            raise
                raise upstream.LocalCancel()

            stream.read = cancellable_read
            return

        sock = stream.get_extra_info("socket")
        if sock is not None:

            def wake():
                try:
                    if isinstance(sock, socket.socket):
                        # Bypass SSLSocket.shutdown, which drops TLS state.
                        socket.socket.shutdown(sock, socket.SHUT_RDWR)
                    else:
                        sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            self._wake = wake

    def close(self) -> None:
        if self.is_closed:
            return
        self.is_closed = True
        self._stop.set()
        if self._wake is not None:
            self._wake()


@contextmanager
def watch_turns(client, identities):
    """Attach read-only observers. A matching terminal event prompts an authoritative history read."""
    changed = threading.Event()
    cancel = threading.Event()
    streams = []
    lock = threading.Lock()

    def track(response):
        with lock:
            if not cancel.is_set():
                streams.append(response)
                return
        response.close()

    def read(thread_id, turn_id):
        try:
            for event in client.attach(thread_id, cancel_event=cancel, on_response=track):
                kind, body = _extract_event(event)
                if kind == "turnCompleted":
                    thread, turn = _extract_event_scope(event, body)
                    if thread in (None, thread_id) and turn == turn_id:
                        changed.set()
                        return
        except Exception:
            # A reconnect failure must never interrupt the worker. History polling still works.
            changed.set()

    readers = [threading.Thread(target=read, args=pair, daemon=True) for pair in identities]
    for reader in readers:
        reader.start()
    try:
        yield changed
    finally:
        with lock:
            cancel.set()
        for stream in streams:
            stream.close()
        for reader in readers:
            reader.join(timeout=0.3)


def archive_after_turn(client, thread_id):
    """Cleanup has its own deadline, independent of cancelled startup and turn contexts."""

    def cleanup():
        with request_deadline(time.monotonic() + 10):
            client.archive_thread(thread_id)

    try:
        Context().run(cleanup)
        return True
    except ThreadNotFoundError:
        return True  # Nothing is left to archive, for example after a lost acknowledgement.
    except Exception as exc:
        _log.warning("Turn archive failed (%s). Check worker_list.", type(exc).__name__)
        return False


def _attach_start_error(errors, observation, timeout_message):
    if errors:
        exc = errors[0]
        if not isinstance(exc, (httpx.TransportError, TimeoutError, ConnectionError)):
            return exc
    else:
        exc = AsbRpcError(timeout_message, method=RPC_METHODS["ATTACH"])
    measured = observation.copy()
    if measured["phase"] == "connect" and measured.get("tcp_started") is not None:
        measured["connect_ms"] = network.elapsed(measured["tcp_started"])
    exc.details = dict(
        getattr(exc, "details", {}),
        fault_code="upstream_unreachable",
        upstream="network",
        remote_turn_created=False,
        **{k: measured[k] for k in ("phase", "address_family", "connect_ms")},
    )
    return exc


def _wait_reader(ready, end, cancel=None):
    while not ready.is_set():
        if cancel is not None and cancel.is_set():
            break
        left = end - time.monotonic()
        if left <= 0:
            break
        ready.wait(min(0.05, left))


class AsbClient:
    """Plane 2 Codex Cloud ASB gRPC-over-HTTP JSON/NDJSON client."""

    def __init__(
        self,
        auth: AuthManager,
        *,
        asb_url: str | None = None,
        user_agent: str | None = None,
        originator: str | None = None,
        timeout: float = 60.0,
        http_client: httpx.Client | None = None,
        model_resolver: Any = None,
        turn_timeout_s: float | None = None,
    ) -> None:
        self.auth = auth
        self._pin = AccountPin()
        env_url = bridge_env.get("DOT_BRIDGE_ASB_URL")
        self.asb_url = (asb_url or env_url or str(wire.value("asb.base_url"))).rstrip("/")
        self.user_agent = user_agent or codex_desktop_user_agent()
        self.originator = originator or str(wire.value("asb.originator"))
        self.timeout = timeout
        # Server-busy seconds a driven turn may use (AsbTurnDriver default); serve --worker-turn-timeout.
        self.turn_timeout_s = float(turn_timeout_s) if turn_timeout_s is not None else DEFAULT_TURN_TIMEOUT_S
        self.model_resolver = model_resolver
        self._owns_client = http_client is None
        self._client = faults.wrap_asb(
            http_client or make_httpx_client(timeout=timeout, follow_redirects=False), RPC_METHODS, self._owns_client
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> AsbClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _headers(self, *, accept: str = "application/json", refresh: bool = True) -> tuple[dict[str, str], str]:
        creds = self._pin.check(self.auth.read(refresh_if_expired=False))
        if refresh:
            creds = self._pin.check(self.auth.read(refresh_if_expired=True))
        settings = wire.active()
        names = settings.value("asb.headers")
        headers = asb_headers(settings, self.user_agent, self.originator, accept)
        headers["Authorization"] = f"Bearer {creds.access_token}"
        headers[names["account_id"]] = creds.account_id
        if creds.claims.chatgpt_account_is_fedramp:
            headers[names["fedramp"]] = "true"
        return headers, creds.access_token

    @faults.guard_asb(guarded)
    def unary(
        self,
        method: str,
        request: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        deadline: float | None = None,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        """One ASB call. A retryable status is retried (at most twice) only for idempotent methods (reads,
        by name; `idempotent` overrides). A non-idempotent call (ExecuteCommand, WriteFile, Fork,
        AddUserMessage, ...) is retried only on 429, which the server sends before doing any work: a 5xx
        may come after the work ran, and running it again would repeat it."""
        full_method = normalize_rpc_method(method)
        safe = is_idempotent_method(full_method) if idempotent is None else bool(idempotent)
        if not safe and (closing := upstream.closing_server()):
            unanswered = AsbRpcError(f"ASB {full_method} timed out.", method=full_method, status_code=504)
            unanswered.still_running = True
            send = partial(self.unary, method, request, timeout=timeout, deadline=deadline, idempotent=idempotent)
            return upstream.give_up_on_close(send, closing, unanswered)
        payload = {"method": full_method, "request": request or {}}
        refreshed = False
        attempt = 0
        correlation = uuid.uuid4().hex[:16]
        retry_reason = None
        logged_method = full_method if full_method in RPC_METHODS.values() else "asb"
        outer_retry = _retry_owner.get() or full_method in (RPC_METHODS["FORK"], RPC_METHODS["UPDATE_CONFIG"])
        max_retries = 0 if outer_retry else 2
        startup = worker_startup.get()
        if startup:
            deadline = min(deadline or startup.deadline, startup.deadline)
            startup.remaining(self.timeout)
        budget = RetryBudget(timeout or self.timeout, deadline)
        while True:
            budget.remaining()
            with request_deadline(budget.deadline):
                headers, used_token = self._headers(accept="application/json")
            try:
                if startup:
                    startup.remaining(self.timeout)
                with (
                    rpc_log.rpc(logged_method, attempt + 1 + int(refreshed), retry_reason, correlation),
                    self._client.stream(
                        "POST",
                        self.asb_url,
                        json=payload,
                        headers=headers,
                        follow_redirects=False,
                        timeout=budget.remaining(change=not safe),
                    ) as resp,
                ):
                    upstream.require_identity(resp)
                    if resp.status_code in (301, 302, 303, 307, 308):
                        from .service_drift import redirect

                        change = redirect(self.asb_url, resp.headers.get("Location"))
                        raise AsbRpcError(
                            f"HTTP {resp.status_code} for {full_method} at {change['old']}. Redirect destination: {change['seen']}. Run dot_bridge contract.",
                            method=full_method,
                            status_code=resp.status_code,
                            details={"contract_redirect": change},
                        )
                    check_status(self.auth, resp)
                    if resp.status_code >= 400:
                        diagnostic = _diagnostic_text(resp)
                        observe_desktop(
                            getattr(self.auth, "codex_home", None),
                            headers.get("User-Agent"),
                            full_method,
                            resp.status_code,
                            diagnostic,
                        )
                    else:
                        resp.read()
            except httpx.TimeoutException as exc:
                retry_reason = "timeout"
                record_failure(self.auth, "timeout")
                if safe and budget.first:
                    raise budget.first from exc
                if safe and attempt < max_retries:
                    budget.retry(
                        AsbRpcError("ASB read timed out.", method=full_method, status_code=504),
                        backoff(attempt),
                        time.sleep,
                    )
                    attempt += 1
                    continue
                raise AsbRpcError(
                    f"ASB {full_method} timed out: {exc}",
                    method=full_method,
                    status_code=504,
                ) from exc
            except httpx.HTTPError as exc:
                retry_reason = "transport_error"
                record_failure(self.auth, "transport_error")
                if classify_failure(exc) == Outcome.REFUSED:
                    raise
                if safe and attempt < max_retries:
                    error = AsbRpcError("ASB read disconnected.", method=full_method)
                    error.__cause__ = exc
                    budget.retry(error, backoff(attempt), time.sleep)
                    attempt += 1
                    continue
                raise AsbRpcError(f"ASB {full_method} transport error: {exc}", method=full_method) from exc

            retry_reason = f"HTTP {resp.status_code}"
            if resp.status_code == 401:
                refusal = _unwrap_asb_error(full_method, 401, diagnostic)
                if isinstance(refusal, PolicyRefusal):
                    raise refusal
                with request_deadline(budget.deadline):
                    recover_unauthorized(self.auth, error_code(diagnostic), used_token, refreshed=refreshed)
                refreshed = True
                continue
            retry_after = _parse_asb_retry_after(resp.headers.get("Retry-After"), resp.headers.get("Date"))
            if resp.status_code >= 400:
                error = _unwrap_asb_error(full_method, resp.status_code, diagnostic, retry_after=retry_after)
                if classify_failure(error) == Outcome.REFUSED:
                    raise error
                if (
                    resp.status_code in RETRYABLE_ASB_STATUS
                    and (safe or resp.status_code == 429)
                    and attempt < max_retries
                    and (retry_after is None or retry_after <= 10.0)
                ):
                    if isinstance(error, UsageLimitExceededError) and not isinstance(error, Throttled):
                        raise error
                    if not safe and not rejected_before_commit(error):
                        raise error
                    delay = backoff(attempt, retry_after, base=0.5)
                    if startup:
                        startup.phase(startup.stage, attempt + 2)
                    budget.retry(error, delay, time.sleep)
                    attempt += 1
                    continue
                if safe and resp.status_code in (408, 504) and budget.first:
                    raise budget.first
                raise error

            try:
                data = resp.json()
            except ValueError as exc:
                raise AsbRpcError(
                    f"ASB {full_method} returned non-JSON payload (HTTP {resp.status_code}).",
                    method=full_method,
                    status_code=resp.status_code,
                ) from exc

            if isinstance(data, dict):
                if data.get("error"):
                    raise _unwrap_asb_error(full_method, resp.status_code, data, retry_after=retry_after)
                code_val = data.get("code")
                if (
                    code_val not in (None, 0, "0", "OK")
                    and ("message" in data or "response" not in data)
                    and "thread" not in data
                    and "data" not in data
                ):
                    raise _unwrap_asb_error(full_method, resp.status_code, data, retry_after=retry_after)
                observe_desktop(
                    getattr(self.auth, "codex_home", None), headers.get("User-Agent"), full_method, resp.status_code
                )
                if isinstance(data.get("response"), dict):
                    return data["response"]
                return data
            return {"result": data}

    # --- DiscoveryService ---

    def list_models(self, *, limit: int = 100) -> dict[str, Any]:
        res = self.unary(RPC_METHODS["LIST_MODELS"], {"limit": max(1, min(int(limit), 200))})
        models = extract_models_from_response(res)
        return {"models": models, "data": res.get("data"), "raw": res}

    def read_account_rate_limits(self) -> dict[str, Any]:
        return self.unary(RPC_METHODS["READ_RATE_LIMITS"], {})

    # --- ThreadService ---

    def prewarm(
        self,
        *,
        model: str | None = None,
        dynamic_tools: list[dict[str, Any]] | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        service_tier: str | None = None,
        model_context_window: int | None = None,
        instructions: str | None = None,
        ephemeral: bool = True,
        thread_source: str = "aeon_child",
        developer_instructions: str | None = None,
        service_name: str | None = None,
        product_metadata: dict[str, Any] | None = None,
        client_metadata: dict[str, str] | None = None,
        extra_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a thread. `dynamic_tools` may be flat specs or DynamicToolSpec wrappers (passed through).

        `service_name`, `product_metadata` and `client_metadata` are the Dot-worker labels (prewarm_orbit);
        their nested spellings are fixed in PREWARM_LABEL_FIELDS.
        """
        _validate_policy(sandbox_mode, approval_policy, allow_danger_sandbox=allow_danger_sandbox)
        ctx_win = _validate_context_window(model_context_window)
        req: dict[str, Any] = {
            "ephemeral": bool(ephemeral),
            "threadSource": thread_source,
            "model": model or DEFAULT_ASB_MODEL,
            "deferredEnvironment": True,
            "enableTokenUsageProjection": True,
            "sandbox": _wire_enum(sandbox_mode),
            "approvalPolicy": {"string": _wire_enum(approval_policy)},
            "config": {
                "features": {"flags": {"apps": False}},
            },
        }
        if extra_config:
            req["config"].update(extra_config)
        if ctx_win is not None:
            req["config"]["model_context_window"] = ctx_win
            req["config"].setdefault("model_auto_compact_token_limit", auto_compact_limit(ctx_win))
        if service_tier:
            req["serviceTier"] = {"string": service_tier}
        if instructions:
            req["baseInstructions"] = instructions
        if developer_instructions:
            req["developerInstructions"] = developer_instructions
        if service_name:
            req[PREWARM_LABEL_FIELDS["service_name"]] = service_name
        if product_metadata:
            req[PREWARM_LABEL_FIELDS["product_metadata"]] = product_metadata
        if client_metadata:
            req["config"][PREWARM_LABEL_FIELDS["client_metadata"]] = {"values": dict(client_metadata)}
        if dynamic_tools:
            req["dynamicTools"] = {"values": alias_dynamic_tools(dynamic_tools)}
        return self.unary(RPC_METHODS["PREWARM"], req)

    def resume(self, thread_id: str, *, wait: bool = True, shared_access: bool = False) -> dict[str, Any]:
        return self.unary(
            RPC_METHODS["RESUME"],
            {"threadId": thread_id, "wait": wait, "sharedAccess": shared_access},
        )

    def add_user_message(
        self,
        thread_id: str,
        text: TurnInput,
        *,
        model: str | None = None,
        effort: str | None = DEFAULT_ASB_EFFORT,
        service_tier: str | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str | None = None,
        allow_danger_sandbox: bool = False,
        developer_instructions: str | None = None,
        output_schema: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        environments: list[dict[str, Any]] | None = None,
        summary: str | None = None,
        mode: str | None = None,
        turn_trigger: str | None = None,
        turn_context: dict[str, Any] | None = None,
        sandbox_policy: dict[str, Any] | None = None,
        deadline: float | None = None,
        client_user_message_id: str | None = None,
    ) -> dict[str, Any]:
        """Start a turn. `effort=None` omits the field; every other None field is never sent."""
        _validate_policy(
            sandbox_mode,
            DEFAULT_APPROVAL_POLICY if approval_policy is None else approval_policy,
            allow_danger_sandbox=allow_danger_sandbox,
        )
        req: dict[str, Any] = {
            "threadId": thread_id,
            "clientUserMessageId": client_user_message_id or str(uuid.uuid4()),
            "model": model or DEFAULT_ASB_MODEL,
            "input": {"values": input_values(text)},
        }
        if effort is not None:
            req["effort"] = _validate_effort(effort)
        if service_tier:
            req["serviceTier"] = {"string": service_tier}
        req.update(
            _optional_turn_fields(
                developer_instructions=developer_instructions,
                output_schema=output_schema,
                config=config,
                environments=environments,
                summary=summary,
                mode=mode,
                turn_trigger=turn_trigger,
                turn_context=turn_context,
                approval_policy=approval_policy,
                sandbox_policy=sandbox_policy,
            )
        )
        if developer_instructions is not None and req.get("developerInstructions") != developer_instructions:
            error = ValidationError("Cannot encode developer instructions.", code="instructions_not_delivered")
            error.before_dispatch = True
            raise error
        response = self.unary(RPC_METHODS["ADD_USER_MESSAGE"], req, deadline=deadline)
        _check_receipt(response, req["clientUserMessageId"], thread_id)
        faults.record_admission(req, response)
        return response

    def fork_thread(
        self,
        thread_id: str,
        *,
        last_turn_id: str | None = None,
        ephemeral: bool = False,
        environments: list[dict[str, Any]] | None = None,
        config: dict[str, Any] | None = None,
        timeout: float = 90.0,
    ) -> dict[str, Any]:
        """Fork `thread_id` through `last_turn_id`. `environments=[]` must be explicit for Dot workers."""
        req: dict[str, Any] = {"threadId": thread_id, "ephemeral": bool(ephemeral)}
        if last_turn_id:
            req["lastTurnId"] = last_turn_id
        if environments is not None:
            req["environments"] = {"values": list(environments)}
        if config:
            req["config"] = dict(config)
        return self.unary(RPC_METHODS["FORK"], req, timeout=timeout)

    def update_config(
        self,
        thread_id: str,
        *,
        dynamic_tools: list[dict[str, Any]] | None = None,
        developer_instructions: str | None = None,
        base_instructions: str | None = None,
        environments: list[dict[str, Any]] | None = None,
        config: dict[str, Any] | None = None,
        model: str | None = None,
        sandbox: str | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Replace a thread's dynamic tools and instructions. `dynamic_tools` are DynamicToolSpec wrappers.
        `sandbox` is a thread-level SandboxMode name (danger-full-access is never sent)."""
        req: dict[str, Any] = {"threadId": thread_id}
        if dynamic_tools is not None:
            for tool in dynamic_tools:
                check_generation_tool(tool)
            req["dynamicTools"] = {"values": list(dynamic_tools)}
        if developer_instructions is not None:
            req["developerInstructions"] = developer_instructions
        if base_instructions is not None:
            req["baseInstructions"] = base_instructions
        if environments is not None:
            req["environments"] = {"values": list(environments)}
        if config:
            req["config"] = dict(config)
        if model:
            req["model"] = model
        if sandbox is not None:
            if sandbox == DANGER_SANDBOX_MODE:
                raise ValidationError("A danger-full-access thread sandbox is never set.")
            req["sandbox"] = _wire_enum(sandbox)
        return self.unary(RPC_METHODS["UPDATE_CONFIG"], req, timeout=timeout)

    def update_thread_settings(
        self,
        thread_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {"threadId": thread_id}
        if model:
            req["model"] = model
        if effort is not None:
            req["effort"] = _validate_effort(effort)
        if service_tier:
            req["serviceTier"] = {"string": service_tier}
        return self.unary(RPC_METHODS["UPDATE_THREAD_SETTINGS"], req)

    def get_thread_execution_state(self, thread_id: str) -> dict[str, Any]:
        return self.unary(RPC_METHODS["GET_THREAD_EXECUTION_STATE"], {"threadId": thread_id})

    def read_admission_policy(self, thread_id: str) -> dict[str, Any]:
        return self.unary(RPC_METHODS["READ_ADMISSION_POLICY"], {"threadId": thread_id})

    def respond_server_request(
        self,
        thread_id: str,
        request_id: str,
        *,
        content_items: list[dict[str, Any]] | None = None,
        success: bool = True,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "threadId": thread_id,
            "requestId": str(request_id),
        }
        if payload is not None:
            req.update(payload)
        else:
            req["result"] = {
                "dynamicToolCallResponse": {
                    "contentItems": {"values": _tool_items(content_items or [])},
                    "success": bool(success),
                }
            }
        response = self.unary(RPC_METHODS["RESPOND_SERVER_REQUEST"], req)
        faults.record("tool", thread_id, request_id)
        return response

    def interrupt_turn(self, thread_id: str, turn_id: str | None = None) -> dict[str, Any]:
        req: dict[str, Any] = {"threadId": thread_id}
        if turn_id:
            req["turnId"] = turn_id
        return self.unary(RPC_METHODS["INTERRUPT_TURN"], req)

    def read_thread(self, thread_id: str) -> dict[str, Any]:
        return self.unary(RPC_METHODS["READ_THREAD"], {"threadId": thread_id})

    def list_threads(
        self, *, limit: int = 50, cursor: str | None = None, originators: list[str] | tuple[str, ...] | None = None
    ) -> dict[str, Any]:
        """ThreadService/ListThreads; `originators` filters server-side (ListThreadsRequest.originators)."""
        req: dict[str, Any] = {"limit": max(1, min(limit, 100))}
        if cursor:
            req["cursor"] = cursor
        if originators:
            req["originators"] = {"values": list(originators)}
        return self.unary(RPC_METHODS["LIST_THREADS"], req)

    def list_turns(
        self, thread_id: str, *, limit: int = 50, cursor: str | None = None, sort_direction: str | None = None
    ) -> dict[str, Any]:
        """One ListTurns page. `sort_direction` is `asc` or `desc` (SortDirection); the server default is
        newest first. The next page's cursor is the response's `nextCursor`."""
        req: dict[str, Any] = {"threadId": thread_id, "limit": max(1, min(limit, 100))}
        if cursor:
            req["cursor"] = cursor
        if sort_direction:
            req["sortDirection"] = "SORT_DIRECTION_" + sort_direction.upper()
        return self.unary(RPC_METHODS["LIST_TURNS"], req)

    def list_items(
        self, thread_id: str, *, turn_id: str | None = None, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any]:
        """One ListItems page in the order of the turn. `scoped_items` reads a complete history."""
        req: dict[str, Any] = {"threadId": thread_id, "limit": max(1, min(limit, 200))}
        if turn_id:
            req["turnId"] = turn_id
        if cursor:
            req["cursor"] = cursor
        return self.unary(RPC_METHODS["LIST_ITEMS"], req)

    def archive_thread(self, thread_id: str) -> dict[str, Any]:
        return self.unary(RPC_METHODS["ARCHIVE_THREAD"], {"threadId": thread_id})

    def attach(
        self,
        thread_id: str,
        *,
        timeout: float = 300.0,
        cancel_event: threading.Event | None = None,
        on_connected: Callable[[], None] | None = None,
        on_response: Callable[[Any], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream NDJSON events from ThreadService/Attach with 401 refresh retry.

        `on_response` receives a closer (`.close()`) so another thread can end the stream at once: the
        line loop sees `cancel_event` only between lines, and an idle stream sends none for minutes.
        With `on_response` the stream gets its own connection (when this client owns its HTTP client),
        and the reader closes it after cancellation. Sharing a connection across Attach and unary calls leaves
        its unread frames unacknowledged, which starves every unary call on that connection of flow
        control until the stream's read timeout (a live probe spent ~300 s, the read timeout, in the
        ArchiveThread after its turn when the stream shared the connection)."""
        if on_response and cancel_event is None:
            cancel_event = threading.Event()
        budget = RetryBudget(timeout, upstream.current_admission())
        full_method = RPC_METHODS["ATTACH"]
        payload = {"method": full_method, "request": {"threadId": thread_id}}
        refreshed = False
        own = make_httpx_client(timeout=timeout, follow_redirects=False) if on_response and self._owns_client else None
        client = faults.wrap(own) if own is not None else self._client
        try:
            yield from self._attach_lines(
                client, own, payload, full_method, budget, cancel_event, on_connected, on_response, refreshed
            )
        finally:
            if own is not None:
                own.close()

    @guarded("attach")
    def _attach_lines(
        self,
        client: httpx.Client,
        own: httpx.Client | None,
        payload: dict[str, Any],
        full_method: str,
        budget: RetryBudget,
        cancel_event: threading.Event | None,
        on_connected: Callable[[], None] | None,
        on_response: Callable[[Any], None] | None,
        refreshed: bool,
    ) -> Iterator[dict[str, Any]]:
        # Every end we cause raises LocalCancel: the circuit counts it neither as a fault nor as a success,
        # and the guarded wrapper turns it into a quiet end of stream.
        try:
            yield from self._attach_loop(
                client, own, payload, full_method, budget, cancel_event, on_connected, on_response, refreshed
            )
        except upstream.LocalCancel:
            raise
        except Exception:
            # A turn that finishes (completed, interrupted, cancelled, detached) sets cancel_event and then
            # wakes its reader with shutdown. The blocked read may fail with a transport error
            # (httpx.ReadError on Windows). That is our close, never an upstream fault.
            if cancel_event is not None and cancel_event.is_set():
                raise upstream.LocalCancel() from None
            raise

    def _attach_loop(
        self,
        client: httpx.Client,
        own: httpx.Client | None,
        payload: dict[str, Any],
        full_method: str,
        budget: RetryBudget,
        cancel_event: threading.Event | None,
        on_connected: Callable[[], None] | None,
        on_response: Callable[[Any], None] | None,
        refreshed: bool,
    ) -> Iterator[dict[str, Any]]:
        correlation = uuid.uuid4().hex[:16]
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise upstream.LocalCancel()
            budget.remaining()
            with request_deadline(budget.deadline):
                headers, used_token = self._headers(accept="application/x-ndjson")
            if cancel_event is not None and cancel_event.is_set():
                raise upstream.LocalCancel()
            with (
                rpc_log.rpc(full_method, 2 if refreshed else 1, "HTTP 401" if refreshed else None, correlation),
                client.stream(
                    "POST",
                    self.asb_url,
                    json=payload,
                    headers=headers,
                    timeout=budget.remaining(),
                    follow_redirects=False,
                ) as resp,
            ):
                upstream.require_identity(resp)
                check_status(self.auth, resp)
                if resp.status_code == 401:
                    diagnostic = _diagnostic_text(resp)
                    refusal = _unwrap_asb_error(full_method, 401, diagnostic)
                    if isinstance(refusal, PolicyRefusal):
                        raise refusal
                    code = error_code(diagnostic)
                    budget.remaining()
                    with request_deadline(budget.deadline):
                        recover_unauthorized(self.auth, code, used_token, refreshed=refreshed)
                    refreshed = True
                    continue
                if resp.status_code >= 400:
                    body_text = _diagnostic_text(resp)
                    observe_desktop(
                        getattr(self.auth, "codex_home", None),
                        (headers or {}).get("User-Agent"),
                        full_method,
                        resp.status_code,
                        body_text,
                    )
                    retry_after = _parse_asb_retry_after(resp.headers.get("Retry-After"), resp.headers.get("Date"))
                    raise _unwrap_asb_error(full_method, resp.status_code, body_text, retry_after=retry_after)
                ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                # Accept missing/empty Content-Type or streaming types; reject explicit HTML error pages.
                if ctype in ("text/html", "application/xhtml+xml"):
                    raise AsbRpcError(
                        f"ASB ThreadService/Attach returned unexpected Content-Type: {ctype!r}",
                        method=full_method,
                        status_code=resp.status_code,
                    )
                # Headers in: the stream reached upstream. This settles a half-open probe at once; a stream
                # may then run for minutes, far past the probe window.
                # httpcore consults these timeouts again on each subsequent body read.
                # Only connection setup and response headers use the admission cutoff.
                if upstream.current_admission() is not None:
                    resp.request.extensions.setdefault("timeout", {})["read"] = budget.timeout
                observe_desktop(
                    getattr(self.auth, "codex_home", None),
                    (headers or {}).get("User-Agent"),
                    full_method,
                    resp.status_code,
                )
                upstream.stream_established()
                if on_response is not None:
                    on_response(_StreamCloser(resp, own, cancel_event))
                if on_connected is not None:
                    on_connected()
                healthy = False
                for line in upstream.ndjson_lines(resp):
                    if cancel_event is not None and cancel_event.is_set():
                        raise upstream.LocalCancel()
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        event = json.loads(stripped)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        if event.get("error"):
                            raise _unwrap_asb_error(full_method, resp.status_code, event)
                        if not healthy:
                            rpc_log.first_event()
                            upstream.stream_established(healthy=True)
                            healthy = True
                        yield event
                return

    def _try_recover_completed_turn(
        self,
        thread_id: str,
        expected_turn_id: str | None,
        *,
        propagate_error: bool = False,
        images: GeneratedImages | None = None,
        verify_history: bool = False,
    ) -> tuple[str, str, int | None, dict[str, Any] | None] | None:
        """Read the turn after a lost Attach: ListTurns first, then the execution state and ListItems.

        A source that fails says nothing about the turn. `propagate_error` raises the ListTurns error
        only when no other source knows the turn."""
        if not expected_turn_id:
            return None
        # Pinned recovery can follow older pages. Ordinary stream repair stays on the newest page.
        pages = 20 if verify_history or propagate_error else 1
        seen = set()
        options = {}
        for _ in range(pages):
            try:
                with _half_budget():
                    turns_res = self.list_turns(thread_id, limit=20, **options)
            except PolicyRefusal:
                raise
            except Exception as exc:
                found = None
                if not isinstance(exc, (AuthError, UpstreamForbidden, ThreadNotFoundError)):
                    found = recover_without_turns(self, thread_id, expected_turn_id, images)
                if found is None and propagate_error:
                    raise
                return found
            data = turns_res.get("data")
            turns = data.get("values") if isinstance(data, dict) else turns_res.get("turns")
            if not isinstance(turns, list):
                return None
            turn = next(
                (
                    item
                    for item in turns
                    if isinstance(item, dict)
                    and item.get("id") == expected_turn_id
                    and _scope_id("thread", item) in (None, thread_id)
                ),
                None,
            )
            if turn is None:
                cursor = turns_res.get("nextCursor") or turns_res.get("next_cursor")
                if not isinstance(cursor, str) or not cursor or cursor in seen:
                    # A running thread does not explain why a readable history lacks this turn.
                    found = recover_without_turns(self, thread_id, expected_turn_id, images)
                    return None if found and found[0] == "running" else found
                seen.add(cursor)
                options["cursor"] = cursor
                continue
            for envelope in (turns_res, data, turn):
                if isinstance(envelope, dict):
                    _check_scope(envelope, expected_turn_id, thread_id)
            status_class = turn_status_class(turn.get("status"))
            if (verify_history or propagate_error or images is not None) and status_class == "in_progress":
                return "running", "", None, None
            dur = turn.get("durationMs")
            dur_int = int(dur) if isinstance(dur, (int, float)) else None
            if status_class == "failed" and _policy_refusal(turn.get("error")):
                return "failed", "", dur_int, turn["error"]
            if dot_limits.daily_notice(turn):
                return "failed", "", dur_int, {"server_notice": dot_limits.DAILY}
            if images is None and (verify_history or partial_view(turn)):
                images = GeneratedImages(None)
            if images is not None and status_class in ("completed", "failed"):
                images.snapshot(turn, expected_turn_id, thread_id)
                text = images.text
            else:
                text = _extract_text_from_turn_items(turn)
            if status_class == "completed":
                if verify_history or (images is not None and images.incomplete):
                    text = _verified_history(self, thread_id, expected_turn_id, images)
                return ("completed", text, dur_int, None)
            if status_class == "interrupted":
                return ("cancelled", text, dur_int, None)
            if status_class == "failed":
                err_obj = turn.get("error") if isinstance(turn.get("error"), dict) else {"message": "Turn failed"}
                return ("failed", text, dur_int, err_obj)
            return None
        return None

    def run_turn(
        self,
        prompt: TurnInput,
        *,
        files: FileScope | None = None,
        thread_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        model_context_window: int | str | None = None,
        ephemeral: bool = True,
        dynamic_tools: list[dict[str, Any]] | None = None,
        tool_handler: Callable[[str, dict[str, Any]], Any] | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        service_tier: str | None = None,
        instructions: str | None = None,
        timeout: float = 300.0,
        max_attach_reconnects: int = 1,
        cancel_event: threading.Event | None = None,
        on_thread_ready: Callable[[str], None] | None = None,
        on_turn_ready: Callable[[str], None] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        archive_after: bool = False,
    ) -> AsbTurnResult:
        """Execute a complete isolated aeon_child turn with strict (threadId, turnId) filtering."""
        prompt = checked_input(prompt)
        for tool in dynamic_tools or ():
            if isinstance(tool, dict):
                check_generation_tool(tool)
        messages = _TurnText((lambda delta, _: on_delta(delta)) if on_delta else None)
        images = _TurnItems(messages, files)
        _validate_policy(sandbox_mode, approval_policy, allow_danger_sandbox=allow_danger_sandbox)
        resolver = getattr(self, "model_resolver", None)
        if resolver is not None:
            effective_model, resolved_effort, resolved_cw = resolver.resolve(
                model=model,
                effort=effort,
                context_window=model_context_window,
            )
        else:
            effective_model = (
                (model or "").strip() or (bridge_env.get("DOT_BRIDGE_MODEL") or "").strip() or DEFAULT_ASB_MODEL
            )
            resolved_effort = effort or DEFAULT_ASB_EFFORT
            if isinstance(model_context_window, str) and model_context_window.strip().lower() == "default":
                resolved_cw = None
            elif isinstance(model_context_window, int) and not isinstance(model_context_window, bool):
                resolved_cw = model_context_window
            else:
                env_cw = (bridge_env.get("DOT_BRIDGE_CONTEXT_WINDOW") or "").strip().lower()
                resolved_cw = int(env_cw) if env_cw.isdigit() else None
        effective_effort = _validate_effort(resolved_effort)
        ctx_win = _validate_context_window(resolved_cw)
        started_mono = time.monotonic()

        def cancelled(tid: str) -> AsbTurnResult:
            return AsbTurnResult(
                thread_id=tid,
                turn_id=None,
                text="",
                status="cancelled",
                model=effective_model,
                effort=effective_effort,
                service_tier=service_tier,
                wall_ms=int((time.monotonic() - started_mono) * 1000),
            )

        if cancel_event is not None and cancel_event.is_set():
            return cancelled(thread_id or "")
        event_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        attach_ready = threading.Event()
        attach_connected = threading.Event()
        attach_errors: list[BaseException] = []
        stream_cancel = threading.Event()
        reader_threads: list[threading.Thread] = []
        responses = []
        response_lock = threading.Lock()

        def track(response):
            with response_lock:
                if not stream_cancel.is_set():
                    responses.append(response)
                    return
            AsbTurnDriver._close_one(response)

        attach_observation = {"phase": "connect", "address_family": None, "connect_ms": None}

        def _spawn_reader(
            ready_ev: threading.Event,
            connected_ev: threading.Event,
            cancel_ev: threading.Event,
            err_box: list[BaseException] | None = None,
        ) -> float:
            def _on_conn() -> None:
                connected_ev.set()
                ready_ev.set()

            # As long as the caller waits for the connection (attach_ready below), the reader may queue
            # behind an open Attach circuit; its thread does not carry the caller's deadline.
            admit_by = min(deadline, current_deadline() or deadline, time.monotonic() + startup_timeout(15.0))

            def _reader() -> None:
                if err_box is not None:
                    network.attach_phase.set(attach_observation)
                try:
                    with upstream.stream_admission(admit_by, cancel=cancel_ev):
                        for ev in self.attach(
                            active_thread_id,
                            timeout=timeout,
                            cancel_event=cancel_ev,
                            on_connected=_on_conn,
                            on_response=track,
                        ):
                            event_queue.put(("event", ev))
                    event_queue.put(("eof", None))
                except Exception as exc:
                    if err_box is not None:
                        err_box.append(exc)
                    ready_ev.set()
                    event_queue.put(("error", exc))

            t = threading.Thread(target=_reader, name=f"asb-attach-{active_thread_id[:12]}", daemon=True)
            t.start()
            reader_threads.append(t)
            return admit_by

        expected_turn_id: str | None = None
        pre_existing_turn_ids: set[str] = set()

        next_probe = None
        history_failures = 0
        poll_delay = _REOPEN_S
        blind_checks = 0
        checked_at = 0.0
        # Set when the turn is known to have ended: the failed read, then the replay that followed it.
        unreadable = None
        last_replay = None
        running_at = None

        def recover(*, terminal_received=False, reader_ended=False):
            nonlocal running_at, checked_at
            now = time.monotonic()
            if reader_ended and _recent_running(running_at, now):
                return "running", "", None, None
            if reader_ended and blind_checks and now - checked_at < 1:
                return None
            checked_at = now
            found = self._try_recover_completed_turn(active_thread_id, expected_turn_id, images=images)
            running_at = time.monotonic() if found and found[0] == "running" else None
            if found and found[0] == "completed" and expected_turn_id:
                status, text, duration, err = found
                # A full Attach carrying a terminal without a status only needs
                # outcome confirmation. An EOF still requires verified history.
                if terminal_received and not files and not images.pending and not images.incomplete:
                    images.finish()
                    if images.text:
                        messages.verify(images)
                else:
                    text = _verified_history(self, active_thread_id, expected_turn_id, images)
                    messages.verify(images)
                return status, text, duration, err
            return found

        meter = TurnUsage(baseline=None if thread_id else {})
        tool_calls_log: list[dict[str, Any]] = []
        handled_requests = set()
        status = "incomplete"
        events_count = 0
        dropped_cross = 0
        server_duration_ms: int | None = None
        reattached = False
        reconnects_used = 0
        deadline = time.monotonic() + max(1.0, timeout)
        startup = worker_startup.get()
        if startup:
            deadline = min(deadline, startup.deadline)

        if thread_id:
            # Persistent (ephemeral=False) threads support Resume; ephemeral=True follow-ups skip Resume.
            if not ephemeral:
                self.resume(thread_id)
            active_thread_id = thread_id
        else:
            pre = self.prewarm(
                model=effective_model,
                dynamic_tools=dynamic_tools,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
                service_tier=service_tier,
                model_context_window=ctx_win,
                instructions=instructions,
                ephemeral=ephemeral,
            )
            active_thread_id = str(
                (pre.get("thread", {}).get("id") if isinstance(pre.get("thread"), dict) else "")
                or pre.get("threadId")
                or pre.get("thread_id")
                or ""
            )
            if not active_thread_id:
                raise AsbRpcError("ThreadService/Prewarm did not return thread.id.", method=RPC_METHODS["PREWARM"])

        try:
            if on_thread_ready is not None:
                on_thread_ready(active_thread_id)
            end = _spawn_reader(attach_ready, attach_connected, stream_cancel, attach_errors)
            _wait_reader(attach_ready, end, cancel_event)

            if cancel_event is not None and cancel_event.is_set():
                stream_cancel.set()
                return cancelled(active_thread_id)

            if attach_errors or not attach_connected.is_set():
                stream_cancel.set()
                raise _attach_start_error(
                    attach_errors,
                    attach_observation,
                    "Timed out waiting for ThreadService/Attach connection before sending message.",
                )

            # Drain any pre-turn replay events already received on a resumed thread so a missing
            # AddUserMessage turn.id cannot accidentally latch onto a stale historical turnId.
            if thread_id:
                pre_items: list[tuple[str, Any]] = []
                while True:
                    try:
                        pre_items.append(event_queue.get_nowait())
                    except queue.Empty:
                        break
                for p_kind, p_val in pre_items:
                    if p_kind == "event":
                        _, p_body = _extract_event(p_val)
                        _, p_turn_id = _extract_event_scope(p_val, p_body)
                        if p_turn_id:
                            pre_existing_turn_ids.add(p_turn_id)
                        dropped_cross += 1
                    else:
                        event_queue.put((p_kind, p_val))

            if cancel_event is not None and cancel_event.is_set():
                return cancelled(active_thread_id)
            if startup:
                startup.remaining(90)
                startup.turn_created = None
            added, expected_turn_id, correlated = _submit_turn(
                self,
                active_thread_id,
                prompt,
                model=effective_model,
                effort=effective_effort,
                service_tier=service_tier,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
                deadline=deadline,
            )
            if not expected_turn_id or (
                added.get("admissionOutcome") is not None
                and ADMISSION_OUTCOMES.get(str(added["admissionOutcome"])) not in ADMISSION_PROCEEDS
            ):
                raise BridgeError("Unconfirmed turn admission.", code="admission_unknown")
            if startup:
                startup.turn_created = True
            if on_turn_ready and expected_turn_id:
                on_turn_ready(expected_turn_id)

            # Any early events already buffered in event_queue are now processed with expected_turn_id known!
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    stream_cancel.set()
                    status = "cancelled"
                    self._safe_interrupt(active_thread_id, expected_turn_id)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stream_cancel.set()
                    if unreadable is not None:
                        raise AnswerUnreadableError(unreadable) from unreadable
                    status = "timeout"
                    self._safe_interrupt(active_thread_id, expected_turn_id)
                    break

                try:
                    kind, payload = event_queue.get(timeout=min(0.15, remaining))
                except queue.Empty:
                    if next_probe is None or time.monotonic() < next_probe:
                        continue
                    kind, payload = "probe", None

                # Cancellation or expiry can win while get() blocks. Reuse the loop's
                # cancellation-first interrupt path before accepting a late event.
                if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() >= deadline:
                    continue

                if kind == "error":
                    if isinstance(payload, PolicyRefusal):
                        raise payload
                    payload = _uncertain_limit(payload)
                refused = (
                    kind == "error"
                    and not transient_rpc(payload)
                    and not (
                        type(payload) is AsbRpcError and _ambiguous_response(payload.status_code, payload.rpc_code)
                    )
                )
                if refused and not (expected_turn_id and (not ephemeral or thread_id)):
                    raise payload
                if kind in ("error", "eof", "probe"):
                    blind = False
                    if expected_turn_id and (not ephemeral or thread_id):
                        try:
                            with request_deadline(deadline, cancel=cancel_event):
                                # A refusal can end the turn here, so it always reads first.
                                recovered = recover(reader_ended=kind != "probe" and not refused)
                        except BridgeError as exc:
                            history_failures += 1
                            if exc.code != "stream_lost":
                                raise
                            # The replay can still hold the answer. Give up only after it had its turn.
                            replayed = last_replay is not None and last_replay.is_set()
                            if replayed and not _retry_history(exc, history_failures):
                                raise AnswerUnreadableError(exc) from exc
                            unreadable = exc
                            recovered = None
                        if refused and (recovered is None or recovered[0] == "running"):
                            # A refused Attach ends the wait, except for a turn that is known to have ended.
                            if unreadable is None or recovered:
                                # The turn can still run, so no other plane may take its prompt.
                                payload.submission = "started"
                                raise payload
                            last_replay = threading.Event()
                            last_replay.set()
                        if recovered and recovered[0] == "running":
                            unreadable = last_replay = None
                        if recovered and recovered[0] != "running":
                            rec_status, rec_text, rec_dur, rec_err = recovered
                            if rec_status == "failed":
                                raise _turn_failure(RPC_METHODS["LIST_TURNS"], rec_err or {})
                            status = rec_status
                            if status == "cancelled" and rec_text.strip():
                                # An interrupted turn can still supply a longer partial answer.
                                messages.confirm(None, rec_text)
                                messages.result_text = rec_text
                            if rec_dur is not None:
                                server_duration_ms = rec_dur
                            break
                        alive = kind == "probe" and reader_threads[-1].is_alive()
                        interval = replay.SILENCE_S if alive and unreadable is None else poll_delay
                        next_probe = time.monotonic() + _recovery_delay(remaining, interval)
                        poll_delay = _REOPEN_S if alive else min(_MAX_REOPEN_S, poll_delay * 2)
                        if recovered is None and (not alive or (unreadable is not None and last_replay is None)):
                            # No source knows the turn. Its replay stays available for the whole deadline.
                            blind = kind == "probe"
                            wait = recovery_wait(blind_checks, RECOVERY_WAITS_S)
                            next_probe = time.monotonic() + _recovery_delay(remaining, wait)
                            blind_checks += not blind
                        if (kind == "probe" and not blind) or remaining <= 1:
                            continue
                        if not blind and reconnects_used >= max_attach_reconnects:
                            continue
                    if (
                        (blind or reconnects_used < max_attach_reconnects)
                        and remaining > 1.0
                        and not (cancel_event is not None and cancel_event.is_set())
                    ):
                        delay = 0 if blind else backoff(reconnects_used, getattr(payload, "retry_after", None))
                        if delay >= deadline - time.monotonic() or delay > 10:
                            if next_probe is not None:
                                continue
                            if kind == "error":
                                raise payload
                            break
                        if cancel_event is not None:
                            if cancel_event.wait(delay):
                                continue
                        else:
                            time.sleep(delay)
                        remaining = max(0, deadline - time.monotonic())
                        reconnects_used += 1
                        reattached = True
                        meter.begin_replay()
                        messages.begin_replay()
                        next_ready = threading.Event()
                        next_conn = threading.Event()
                        stream_cancel.set()
                        stream_cancel = threading.Event()
                        end = _spawn_reader(next_ready, next_conn, stream_cancel)
                        _wait_reader(next_ready, min(end, time.monotonic() + 10), cancel_event)
                        if unreadable is not None:
                            last_replay = next_conn
                        if next_probe is not None and next_conn.is_set():
                            now = time.monotonic()
                            interval = replay.SILENCE_S if unreadable is None else _REOPEN_S
                            next_probe = now + _recovery_delay(deadline - now, interval)
                        continue
                    if kind == "error":
                        raise payload
                    break

                event = payload
                ev_type, ev_body = _extract_event(event)

                # Strict (threadId, turnId) isolation filter (fixes cross-thread Attach broadcast & prior-turn replay!).
                ev_thread_id, ev_turn_id = _extract_event_scope(event, ev_body)
                if ev_thread_id and ev_thread_id != active_thread_id:
                    dropped_cross += 1
                    continue
                if (correlated or ev_turn_id) and ev_turn_id != expected_turn_id:
                    dropped_cross += 1
                    continue
                if not expected_turn_id and ev_turn_id:
                    if ev_turn_id in pre_existing_turn_ids:
                        dropped_cross += 1
                        continue
                    expected_turn_id = ev_turn_id
                    if on_turn_ready:
                        on_turn_ready(expected_turn_id)

                events_count += 1
                running_at = None
                poll_delay = _REOPEN_S
                if ev_type in ("itemCompleted", "item/completed", "rawResponseItemCompleted") and images.item(
                    ev_body.get("item", ev_body), ev_turn_id, active_thread_id, envelope=ev_body
                ):
                    messages.answer.boundary()

                if ev_type in (
                    "itemAgentMessageDelta",
                    "agentMessageDelta",
                    "item/agentMessage/delta",
                    "textDelta",
                    "output_text_delta",
                ):
                    delta = str(ev_body.get("delta") or ev_body.get("text") or "")
                    messages.delta(delta, _message_id(ev_body, ev_body))
                elif ev_type in ("itemCompleted", "agentMessage", "item/completed", "assistantMessage"):
                    item = ev_body.get("item", ev_body)
                    snapshot = _message_snapshot(item, ev_body, direct=ev_type in ("agentMessage", "assistantMessage"))
                    if snapshot:
                        messages.confirm(*snapshot)
                        if on_delta and messages.invalid:
                            raise BridgeError(_STREAM_MISMATCH, code="stream_lost")
                elif ev_type in ("threadTokenUsageUpdated", "tokenUsage", "thread/tokenUsage/updated"):
                    meter.update(ev_body)
                elif ev_type in ("itemToolCall", "serverRequest", "dynamicToolCall") or "dynamicToolCall" in ev_body:
                    req_id, raw_tool, parsed_args = _extract_tool_call(ev_type, ev_body)
                    if not req_id:
                        raise BridgeError("Tool call has no request ID. Check the turn.", code="unknown_tool_call")
                    if req_id in handled_requests:
                        continue
                    handled_requests.add(req_id)
                    messages.boundary()
                    unaliased = unalias_tool_name(raw_tool)
                    tool_calls_log.append({"request_id": req_id, "tool": unaliased, "raw_tool": raw_tool})
                    if on_progress:
                        on_progress(f"Executing dynamic tool {unaliased}", {"tool": unaliased})
                    if tool_handler is not None:
                        try:
                            tool_out = tool_handler(unaliased, parsed_args)
                            content = _tool_output(tool_out)
                            success = True
                        except CancelledError:
                            # The turn ended during the call. A reply would resume the model.
                            stream_cancel.set()
                            status = "cancelled"
                            self._safe_interrupt(active_thread_id, expected_turn_id)
                            break
                        except PolicyRefusal:
                            raise
                        except Exception as exc:
                            success = False
                            content = input_values(f"Tool error: {redact_text(str(exc))}", tool=True)
                        # Failure to deliver a result is not a tool failure. A second reply can
                        # contradict an accepted one when its acknowledgement was lost.
                        try:
                            self.respond_server_request(
                                active_thread_id,
                                req_id,
                                success=success,
                                content_items=content,
                            )
                        except PolicyRefusal:
                            raise
                        except (BridgeError, httpx.TransportError, OSError) as exc:
                            raise BridgeError(
                                "Tool ran but result delivery is unconfirmed. Inspect the original turn.",
                                code="conversation_conflict",
                            ) from exc
                    else:
                        self.respond_server_request(
                            active_thread_id,
                            req_id,
                            success=False,
                            content_items=[
                                {"inputText": {"text": f"No local handler registered for tool {unaliased}"}}
                            ],
                        )
                elif ev_type == "notificationError":
                    if not ev_body.get("willRetry") or _policy_refusal(ev_body.get("error", ev_body)):
                        raise _turn_failure(RPC_METHODS["ATTACH"], ev_body)
                elif ev_type in ("turnCompleted", "turn/completed", "completed"):
                    turn_meta = ev_body.get("turn") if isinstance(ev_body.get("turn"), dict) else ev_body
                    dur = turn_meta.get("durationMs")
                    if isinstance(dur, (int, float)):
                        server_duration_ms = int(dur)
                    raw_status = str(turn_meta.get("status") or "")
                    status_class = turn_status_class(raw_status)
                    if status_class not in ("completed", "interrupted", "failed"):
                        # A completion without a known status is not a success: ask ListTurns.
                        home = getattr(getattr(self, "auth", None), "codex_home", None)
                        note_drift("turnStatus", [], home=home)
                        recovered = recover(terminal_received=not reattached and next_probe is None)
                        if (
                            recovered is None
                            and expected_turn_id
                            and (next_probe is not None or status_class == "in_progress")
                        ):
                            next_probe = time.monotonic() + _recovery_delay(remaining)
                            continue
                        if recovered is None:
                            raise AsbRpcError(
                                "ASB turnCompleted carried an unknown status and ListTurns "
                                "could not confirm the outcome.",
                                method=RPC_METHODS["ATTACH"],
                                details={"code": "unknown_turn_status"},
                            )
                        rec_status, _, _rec_dur, rec_err = recovered
                        if rec_status == "running":
                            next_probe = time.monotonic() + _recovery_delay(remaining)
                            continue
                        if rec_status == "failed":
                            raise _turn_failure(RPC_METHODS["LIST_TURNS"], rec_err or {})
                        status_class = "completed" if rec_status == "completed" else "interrupted"
                    if status_class == "failed":
                        images.snapshot(turn_meta, expected_turn_id, active_thread_id)
                        err_obj = turn_meta.get("error") or {"message": "Turn failed."}
                        raise _turn_failure(RPC_METHODS["ATTACH"], err_obj)
                    status = "cancelled" if status_class == "interrupted" else "completed"
                    if status == "completed":
                        if not images.history_verified:
                            images.snapshot(turn_meta, expected_turn_id, active_thread_id)
                        if reattached:
                            if not expected_turn_id and not images.history:
                                raise BridgeError("Missing turn scope after Attach loss.", code="stream_lost")
                            messages.verify_replay(self, active_thread_id, expected_turn_id, images)
                        else:
                            _finish_attached_turn(self, active_thread_id, expected_turn_id, images)
                    if not meter.calls and isinstance(ev_body.get("usage"), dict):
                        meter.update(ev_body["usage"])
                    break
                elif ev_type in ("turnFailed", "turn/failed", "failed"):
                    status = "failed"
                    raise _turn_failure(RPC_METHODS["ATTACH"], ev_body)
                elif ev_type in ("turnInterrupted", "turn/interrupted", "cancelled"):
                    status = "cancelled"
                    break
                elif ev_type in (
                    "turnStarted",
                    "itemStarted",
                    "rawResponseItemCompleted",
                    "threadStatusChanged",
                    "turnModerationMetadata",
                    "itemReasoningSummaryTextDelta",
                    "itemReasoningTextDelta",
                ):
                    if on_progress:
                        data = {"event_type": ev_type}
                        if ev_type == "itemReasoningSummaryTextDelta" and isinstance(ev_body.get("delta"), str):
                            data["summary_delta"] = ev_body["delta"]
                        on_progress(f"ASB event: {ev_type}", data)
                elif on_progress and ev_type:
                    on_progress(f"ASB event: {ev_type}", {"event_type": ev_type})
        except GenerationError:
            self._safe_interrupt(active_thread_id, expected_turn_id)
            raise
        except BaseException as exc:
            if startup and startup.turn_created is None and rejected_before_commit(exc):
                startup.turn_created = False
            raise
        finally:
            stream_cancel.set()
            with response_lock:
                for response in responses:
                    AsbTurnDriver._close_one(response)
            for rt in reader_threads:
                rt.join(timeout=2.0)
            if archive_after:
                archive_after_turn(self, active_thread_id)

        if status == "incomplete":
            raise AsbRpcError(
                "ASB ThreadService/Attach stream ended prematurely before turnCompleted.",
                method=RPC_METHODS["ATTACH"],
            )

        if (on_delta or reattached or next_probe is not None) and status == "completed" and messages.mismatch():
            raise BridgeError(_STREAM_MISMATCH, code="stream_lost")
        return AsbTurnResult(
            thread_id=active_thread_id,
            turn_id=expected_turn_id,
            text=messages.text,
            status=status,
            model=effective_model,
            effort=effective_effort,
            service_tier=service_tier,
            usage=meter.report(),
            tool_calls=tool_calls_log,
            events_count=events_count,
            dropped_cross_thread_events=dropped_cross,
            wall_ms=int((time.monotonic() - started_mono) * 1000),
            server_duration_ms=server_duration_ms,
            reattached=reattached,
            images=images.images,
        )

    def _safe_interrupt(self, thread_id: str, turn_id: str | None) -> None:
        try:
            self.interrupt_turn(thread_id, turn_id=turn_id)
        except Exception:
            pass


def _extract_event(event: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    result = event.get("result")
    if isinstance(result, dict):
        sr = result.get("serverRequest")
        if isinstance(sr, dict):
            if isinstance(sr.get("itemToolCall"), dict):
                return "itemToolCall", sr["itemToolCall"]
            return "serverRequest", sr
        notif = result.get("notification")
        if isinstance(notif, dict):
            if isinstance(notif.get("error"), dict):
                ep = notif["error"].get("params")
                return "notificationError", ep if isinstance(ep, dict) else notif["error"]
            for key in (
                "itemAgentMessageDelta",
                "itemCompleted",
                "itemStarted",
                "rawResponseItemCompleted",
                "threadStatusChanged",
                "turnModerationMetadata",
                "threadTokenUsageUpdated",
                "turnCompleted",
                "turnStarted",
                "itemReasoningSummaryTextDelta",
                "itemReasoningTextDelta",
            ):
                if isinstance(notif.get(key), dict):
                    params = notif[key].get("params")
                    return key, params if isinstance(params, dict) else notif[key]

    if "event" in event and isinstance(event["event"], dict):
        inner = event["event"]
        ev_type = str(inner.get("type") or event.get("type") or "")
        return ev_type, inner
    if "serverRequest" in event and isinstance(event["serverRequest"], dict):
        return "serverRequest", event["serverRequest"]
    ev_type = str(event.get("type") or event.get("method") or "")
    body = event.get("params") if isinstance(event.get("params"), dict) else event
    return ev_type, body


def _scope_id(kind: str, *sources: dict[str, Any]) -> str | None:
    identity = None
    for source in sources:
        nested = source.get(kind)
        for value in (
            source.get(kind + "Id"),
            source.get(kind + "_id"),
            nested.get("id") if isinstance(nested, dict) else None,
        ):
            if value is None or value == "":
                continue
            if not isinstance(value, str) or (identity is not None and identity != value):
                raise BridgeError(f"Conflicting or invalid {kind} identity.", code="invalid_response")
            identity = value
    return identity


def _check_receipt(reply, message_id, thread_id):
    if not isinstance(reply, dict):
        return
    for source in (reply, reply.get("turn"), reply.get("queuedSubmission"), reply.get("queued_submission")):
        if isinstance(source, dict) and (
            _scope_id("thread", source) not in (None, thread_id)
            or any(source[k] != message_id for k in ("clientUserMessageId", "client_user_message_id") if k in source)
        ):
            raise BridgeError("Mismatched admission receipt.", code="instructions_unconfirmed")


def _submit_turn(client, thread_id, text, *, client_user_message_id=None, known_turns=(), **fields):
    """Pin an ambiguous admission before consuming any buffered Attach events.

    `known_turns` are earlier turns of the thread. A reply that names one of them does not name this turn."""
    message_id = client_user_message_id or str(uuid.uuid4())
    try:
        reply = client.add_user_message(thread_id, text, client_user_message_id=message_id, **fields) or {}
        if not isinstance(reply, dict):
            reply = {}
        _check_receipt(reply, message_id, thread_id)
        if refusal := _policy_refusal(reply.get("error"), method=RPC_METHODS["ADD_USER_MESSAGE"]):
            raise refusal
        if "admission_outcome" in reply and "admissionOutcome" not in reply:
            reply = dict(reply, admissionOutcome=reply["admission_outcome"])
        turn = _scope_id("turn", reply)
        admission = reply.get("admissionOutcome")
        outcome = ADMISSION_OUTCOMES.get(str(admission))
        if admission is not None and outcome not in ADMISSION_PROCEEDS:
            return reply, turn, False
        if (
            turn
            and turn not in known_turns
            and outcome != "queued"
            and not any(reply.get(k) is not None for k in ("queuedSubmission", "queued_submission"))
        ):
            return reply, turn, False
    except (BridgeError, OSError, httpx.TransportError) as exc:
        startup = worker_startup.get()
        if (
            startup
            and startup.checkpoint
            and client_user_message_id
            and getattr(exc, "code", "asb_rpc_error") in ("asb_rpc_error", "upstream_unavailable", "backend_error")
            and not rejected_before_commit(exc)
        ):
            # Keep Attach open. Only a scoped identity match can authorize consuming
            # its buffered events or releasing a request key.
            from .worker_plane import short_hash

            match = replay.lookup(
                client,
                thread_id,
                dict(phase="dispatching", client_message_id=message_id, thread_hash=short_hash(thread_id, 32)),
            )
            if match.outcome == "admitted" and match.turn_id:
                return {}, match.turn_id, True
            if match.outcome == "not_admitted":
                raise BridgeError("History confirmed the submission was refused.", code="not_submitted") from exc
            if not isinstance(exc, BridgeError):
                raise AsbRpcError("Transport failed during submission.") from exc
        if not isinstance(exc, BridgeError) or exc.code not in ("instructions_unconfirmed", "invalid_response"):
            raise
        reply = {}
    # Never use a candidate id from a contradictory receipt, even to interrupt it.
    result = replay.lookup_message(client, thread_id, message_id)
    if result.outcome == "admitted" and result.turn_id and result.turn_id not in known_turns:
        return reply, result.turn_id, True
    incomplete = result.outcome == "incomplete"
    raise BridgeError(
        ("History search incomplete. " if incomplete else "")
        + "The request may have run. Check the original turn before retrying.",
        code="instructions_unconfirmed",
        details={"incomplete": incomplete},
    )


def _extract_event_scope(event: dict[str, Any], body: dict[str, Any]) -> tuple[str | None, str | None]:
    """Check all wire spellings before accepting a notification."""
    result = event.get("result")
    sources = [event, body]
    if isinstance(body.get("params"), dict):
        sources.append(body["params"])
    if isinstance(result, dict):
        sources.append(result)
        for family in ("notification", "serverRequest"):
            envelope = result.get(family)
            if isinstance(envelope, dict):
                sources.extend(v for v in envelope.values() if isinstance(v, dict) and v.get("params") is body)
    return _scope_id("thread", *sources), _scope_id("turn", *sources)


def _extract_tool_call(ev_type: str, ev_body: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    if ev_type == "itemToolCall":
        req_id = _extract_server_request_id(ev_body.get("id"))
        params = ev_body.get("params") if isinstance(ev_body.get("params"), dict) else {}
        raw_tool = str(params.get("tool") or params.get("name") or "")
        raw_args = params.get("arguments") or {}
    else:
        req_obj = ev_body.get("dynamicToolCall") if isinstance(ev_body.get("dynamicToolCall"), dict) else ev_body
        req_id = str(
            ev_body.get("requestId")
            or _extract_server_request_id(ev_body.get("id"))
            or req_obj.get("requestId")
            or req_obj.get("callId")
            or ""
        )
        raw_tool = str(req_obj.get("name") or req_obj.get("tool") or "")
        raw_args = req_obj.get("arguments") or {}

    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            parsed_args = parsed if isinstance(parsed, dict) else {"raw": raw_args}
        except ValueError:
            parsed_args = {"raw": raw_args}
    else:
        parsed_args = raw_args if isinstance(raw_args, dict) else {}
    return req_id, raw_tool, parsed_args


def _extract_usage(body: dict[str, Any]) -> dict[str, Any]:
    tu = body.get("tokenUsage") if isinstance(body.get("tokenUsage"), dict) else body
    last = (
        tu.get("last")
        if isinstance(tu.get("last"), dict)
        else tu.get("total")
        if isinstance(tu.get("total"), dict)
        else tu.get("usage")
        if isinstance(tu.get("usage"), dict)
        else tu
    )
    if not isinstance(last, dict):
        return {}
    inp = int(last.get("inputTokens") or last.get("input_tokens") or last.get("prompt_tokens") or 0)
    out = int(last.get("outputTokens") or last.get("output_tokens") or last.get("completion_tokens") or 0)
    total = int(last.get("totalTokens") or last.get("total_tokens") or (inp + out))
    cached = int(last.get("cachedInputTokens") or last.get("cached_input_tokens") or 0)
    cache_write = int(
        last.get("cacheWriteInputTokens")
        or last.get("cacheWriteTokens")
        or last.get("cacheCreationInputTokens")
        or last.get("cache_write_tokens")
        or 0
    )
    reasoning = next(
        (
            last[k]
            for k in ("reasoningOutputTokens", "reasoning_tokens", "reasoning_output_tokens")
            if last.get(k) is not None
        ),
        None,
    )
    mcw_raw = tu.get("modelContextWindow") or body.get("modelContextWindow") or last.get("modelContextWindow")
    mcw = int(mcw_raw) if isinstance(mcw_raw, (int, float, str)) and str(mcw_raw).isdigit() else None

    result: dict[str, Any] = {
        "input_tokens": inp,
        "cached_input_tokens": cached
        if last.get("cachedInputTokens", last.get("cached_input_tokens")) is not None
        else None,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_tokens": int(reasoning) if reasoning is not None else None,
        "total_tokens": total,
    }
    if mcw is not None and mcw > 0:
        result["model_context_window"] = mcw
        result["context_utilization_pct"] = round((inp / mcw) * 100.0, 2)
    return result


def add_usage(target: dict, usage: dict) -> None:
    """Accumulate disjoint calls and preserve absent cache evidence."""
    has_previous_call = bool(target.get("total_tokens"))
    if "tier_tokens" not in usage:
        target.pop("tier_tokens", None)
    for key, value in usage.items():
        if key == "tier_tokens":
            from .pricing import merge_buckets

            if not has_previous_call or key in target:
                merge_buckets(target, [target, usage] if has_previous_call else [usage])
        elif key.endswith("_tokens"):
            if value is None or (key in target and target[key] is None):
                target[key] = None
            else:
                target[key] = target.get(key, 0) + value
        elif key in ("model_context_window", "context_utilization_pct", "usage_partial"):
            target[key] = value


class TurnUsage:
    """Normalize projections before any consumer sees them. A resumed thread can
    already contain usage. Its first total alone supplies a baseline, never a bill."""

    def __init__(self, baseline: dict | None = None):
        self.baseline = None if baseline is None else dict(baseline)
        self.calls = 0
        self.peak_input = 0
        self.cumulative = {}
        self.seen = set()
        self.incomplete = False
        self.baseline_gap = False
        self.history = []
        self.replay = []

    def begin_replay(self):
        # Attach can replay earlier projections before delivering new calls.
        self.replay = list(reversed(self.history))

    def update(self, body: dict, *, replay: bool = False) -> dict:
        signal = body.get("tokenUsage")
        tu = signal if isinstance(signal, dict) else body
        identity = body.get("eventId") or tu.get("eventId") or tu.get("responseId") or body.get("responseId")
        if identity and str(identity) in self.seen:
            return {}
        if identity:
            self.seen.add(str(identity))
        usage = _extract_usage(body)
        if not identity:
            # The emitted delta is mutated below. Keep the original projection for replay comparison.
            projection = (dict(usage), _extract_usage(tu["total"]) if isinstance(tu.get("total"), dict) else None)
            if self.replay and self.replay[-1] == projection:
                self.replay.pop()
                return {}
            self.replay.clear()
            self.history.append(projection)
        if isinstance(tu.get("total"), dict):
            total = _extract_usage(tu["total"])
            previous = self.baseline
            if previous is not None and all(
                previous.get(k) == total[k] for k in ("input_tokens", "output_tokens", "total_tokens")
            ):
                return {}
            reset = previous is not None and any(
                total[k] < previous.get(k, 0) for k in ("input_tokens", "output_tokens", "total_tokens")
            )
            if replay and reset:
                return {}
            self.baseline = total
            gap, self.baseline_gap = self.baseline_gap, False
            if not isinstance(tu.get("last"), dict):
                if previous is None or reset or gap:
                    self.incomplete = True
                    return {}
                for key, value in total.items():
                    if key.endswith("_tokens"):
                        prior = previous.get(key, None if key == "reasoning_tokens" else 0)
                        usage[key] = (
                            value - prior if value is not None and prior is not None and value >= prior else None
                        )
                if usage.get("model_context_window"):
                    usage["context_utilization_pct"] = round(
                        100 * usage["input_tokens"] / usage["model_context_window"], 2
                    )
            usage["total"] = {k: v for k, v in total.items() if k.endswith("_tokens")}
        elif self.baseline is not None and not self.baseline_gap:
            add_usage(self.baseline, usage)
        if not usage.get("total_tokens"):
            return {}
        self.calls += 1
        self.peak_input = max(self.peak_input, int(usage.get("input_tokens") or 0))
        from .pricing import call_bucket

        usage["tier_tokens"] = call_bucket(usage)
        add_usage(self.cumulative, usage)
        return usage

    def report(self):
        if not self.calls:
            return {}
        return {
            **self.cumulative,
            "model_calls": self.calls,
            "usage_partial": self.incomplete,
            "peak_input_tokens": self.peak_input,
        }


# --- Resumable turn driver ---------------------------------------------------------------------

_log = logging.getLogger(__name__)

TURN_RUNNING = "running"
TURN_AWAITING_TOOLS = "awaiting_tools"
TURN_COMPLETED = "completed"
TURN_FAILED = "failed"
TURN_INTERRUPTED = "interrupted"
TERMINAL_TURN_STATES: frozenset[str] = frozenset({TURN_COMPLETED, TURN_FAILED, TURN_INTERRUPTED})

DEFAULT_TOOL_DEADLINE_S = 900.0
# Server-busy seconds a turn may use. Time with client tool calls pending is not counted: one Codex
# message is one worker turn, and local builds, tests and sub-agent waits run inside it.
DEFAULT_TURN_TIMEOUT_S = 4 * 3600.0
# Parallel tool calls arrive as separate server requests; a pause is reported only after this quiet period.
TOOL_SETTLE_S = 0.25
# An Attach stream that lived this long before ending is treated as healthy-but-idle, not as a failure.
HEALTHY_STREAM_S = 30.0
ADMISSION_STARTED = "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STARTED"
# AddUserMessage admission outcome -> class (wire.json `asb.admission_outcomes`): started, queued and
# steered proceed (the latter two reported); refused, or an outcome in no table, fails the turn at once
# instead of waiting idle_timeout_s for events that never come.
ADMISSION_OUTCOMES: wire.WireMap = wire.WireMap("asb.admission_outcomes")
ADMISSION_PROCEEDS = frozenset({"started", "queued", "steered"})
# Turn status string -> completed | interrupted | failed | in_progress (wire.json `asb.turn_statuses`).
TURN_STATUSES: wire.WireMap = wire.WireMap("asb.turn_statuses")


def turn_status_class(raw: Any) -> str | None:
    """completed | interrupted | failed | in_progress, or None for a missing or unknown status."""
    if not isinstance(raw, str) or not raw:
        return None
    table = wire.table("asb.turn_statuses")
    found = table.get(raw) or table.get(raw.upper())
    return str(found) if found else None


# Attach notification key -> normalized handler (wire.json `asb.notifications` may add aliases).
# Everything the driver acts on is in this table; a key in neither table is drift, logged once by name.
NOTIFICATION_HANDLERS: wire.WireMap = wire.WireMap("asb.notifications")
IGNORED_NOTIFICATIONS: wire.WireSet = wire.WireSet("asb.ignored_notifications")
SERVER_REQUEST_HANDLERS: wire.WireMap = wire.WireMap("asb.server_requests")
MODEL_OUTPUT_DELTAS: frozenset[str] = frozenset({"itemAgentMessageDelta", "itemReasoningSummaryTextDelta"})
# The server compacted the thread's context (NotificationThreadCompacted). Counted per turn.
COMPACTION_NOTIFICATIONS: frozenset[str] = frozenset({"threadCompacted", "contextCompacted", "thread/compacted"})
# A request whose input falls below this share of the previous one followed a compaction.
COMPACTION_DROP_RATIO = 0.6


def _reports_failure(key: str, body: dict[str, Any]) -> bool:
    """Whether a notification ends a turn as failed."""
    handler = NOTIFICATION_HANDLERS.get(key)
    turn = body.get("turn") if isinstance(body.get("turn"), dict) else body
    return (
        handler == "error" and (body.get("willRetry") is not True or bool(_policy_refusal(body.get("error", body))))
    ) or (handler == "turn_completed" and turn_status_class(turn.get("status")) == "failed")


def _is_model_output(family: str, key: str, body: dict[str, Any]) -> bool:
    """The first thing the model produced in a turn: a delta, a tool request, or an item other than the
    echoed user message (which arrives with turnStarted)."""
    if family == "serverRequest" or key in MODEL_OUTPUT_DELTAS:
        return True
    if key in ("itemStarted", "itemCompleted"):
        item = body.get("item") if isinstance(body.get("item"), dict) else {}
        return bool(item) and "userMessage" not in item
    return False


# Server requests this client never answers. A turn blocked on one is failed rather than left to hang.
UNSUPPORTED_SERVER_REQUESTS: wire.WireSet = wire.WireSet("asb.unsupported_server_requests")


class DriftBatch(Counter):
    def __init__(self):
        super().__init__()
        self.times = {}


_drift_lock = threading.Lock()
_drift_counts: dict[Path | None, Counter[str]] = {}
_drift_pending: dict[Path, DriftBatch] = {}


def note_drift(kind: str, names: list[str] | tuple[str, ...], *, home: Path | None = None) -> None:
    """Count an unknown wire shape. Logs key names only, never values, on first sight."""
    # Unknown status values and arbitrary map keys can contain credentials.
    category = "unknown"
    if kind in ("notification", "serverRequest") and len(names) == 1:
        name = redact_text(str(names[0]))
        if (
            re.fullmatch(r"[A-Za-z][A-Za-z0-9_./-]{0,63}", name)
            and name == names[0]
            and not re.match(r"(?i)(sk-|sess-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ|AKIA|ASIA)", name)
        ):
            category = name
    label = f"{kind}:{category}"
    with _drift_lock:
        counts = _drift_counts.setdefault(home, Counter())
        from .drift import bounded_label

        label = bounded_label(label, counts)
        first = label not in counts
        counts[label] += 1
        if home is not None:
            batch = _drift_pending.setdefault(home, DriftBatch())
            batch[label] += 1
            now = time.time()
            batch.times[label] = (batch.times.get(label, (now, now))[0], now)
    if first:
        _log.warning("ASB wire drift: unrecognised %s", label, extra={"bridge_safe": True})


def drift_counters(home: Path | None = None) -> dict[str, int]:
    """Profile totals, or a process summary for callers without a profile."""
    with _drift_lock:
        if home is not None:
            return dict(_drift_counts.get(home, {}))
        total = Counter()
        for counts in _drift_counts.values():
            total.update(counts)
        return dict(total)


def take_drift(home: Path) -> dict[str, int]:
    """Each profile shares one pending batch across all its worker pools."""
    with _drift_lock:
        return _drift_pending.pop(home, {})


def restore_drift(home: Path, delta: dict[str, int]) -> None:
    with _drift_lock:
        batch = _drift_pending.setdefault(home, DriftBatch())
        batch.update(delta)
        for key, (first, last) in getattr(delta, "times", {}).items():
            other = batch.times.get(key, (first, last))
            batch.times[key] = (min(first, other[0]), max(last, other[1]))


@dataclass(frozen=True)
class ToolCall:
    request_id: str
    name: str
    namespace: str | None
    arguments: dict[str, Any] | str
    kind: str = "function"
    call_id: str | None = None
    raw_name: str = ""
    turn_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "name": self.name,
            "namespace": self.namespace,
            "arguments": self.arguments,
            "kind": self.kind,
            "call_id": self.call_id,
        }


@dataclass(frozen=True)
class TurnEvent:
    """One normalized turn event.

    type is text_delta, reasoning_delta, tool_call, image_generation, signal, completed, failed or interrupted.
    """

    type: str
    text: str = ""
    tool_call: ToolCall | None = None
    kind: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    code: str | None = None
    message: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    signals: dict[str, Any] = field(default_factory=dict)

    @property
    def terminal(self) -> bool:
        return self.type in TERMINAL_TURN_STATES


# (raw server tool name, namespace) -> (client name, client namespace, "function" | "custom")
ToolResolver = Callable[[str, str | None], tuple[str, str | None, str]]


def _default_tool_resolver(raw_name: str, namespace: str | None) -> tuple[str, str | None, str]:
    return unalias_tool_name(raw_name), namespace, "function"


def classify_turn_error(exc: BaseException) -> tuple[str, str]:
    """Stable (code, message) for a failed turn. BridgeError messages are already redacted."""
    if isinstance(exc, BridgeError):
        return exc.code, str(exc)
    return "turn_failed", redact_text(f"{type(exc).__name__}: {exc}")[:300]


def _classify_envelope(event: dict[str, Any], *, home: Path | None = None) -> tuple[str, str, dict[str, Any]]:
    """Return (family, key, body) for one Attach envelope; family is notification, serverRequest or unknown."""
    result = event.get("result")
    if isinstance(result, dict):
        for family in ("notification", "serverRequest"):
            inner = result.get(family)
            if isinstance(inner, dict):
                for key, value in inner.items():
                    if isinstance(value, dict):
                        if family == "serverRequest":
                            return family, key, value
                        params = value.get("params")
                        return family, key, params if isinstance(params, dict) else value
                note_drift(family + "-shape", list(inner.keys()), home=home)
                return "unknown", "", {}
        note_drift("result", list(result.keys()), home=home)
        return "unknown", "", {}
    note_drift("envelope", list(event.keys()), home=home)
    return "unknown", "", {}


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


ACTIVITY_COMMAND_CHARS = 160


def environment_activity(item: dict[str, Any], *, started: bool) -> dict[str, Any] | None:
    """A short description of a worker's own command or file change (its built-in tools in an
    environment), or None for any other item. Never logged; it travels only to the requesting client."""
    command = item.get("commandExecution")
    if isinstance(command, dict):
        # Arguments can contain positional credentials or shell fragments. Only
        # display a small set of known-safe invocations verbatim.
        words = redact_text(str(command.get("command") or "")).split()
        if words[:3] == ["python", "-m", "pytest"] and all(w in ("-q", "-v", "-x") for w in words[3:]):
            text = " ".join(words)
        elif words and words[0] in {
            "ls",
            "cat",
            "pwd",
            "find",
            "rg",
            "git",
            "python",
            "python3",
            "pytest",
            "uv",
            "ruff",
            "node",
            "npm",
            "cargo",
            "go",
            "make",
            "cmake",
            "sh",
            "bash",
            "pwsh",
            "curl",
        }:
            text = words[0] + (" ..." if len(words) > 1 else "")
        else:
            text = "command"
        if len(text) > ACTIVITY_COMMAND_CHARS:
            text = text[: ACTIVITY_COMMAND_CHARS - 3] + "..."
        data: dict[str, Any] = {"kind": "command", "started": started, "command": text}
        if not started:
            data["exit_code"] = _int_or_none(command.get("exitCode"))
            output = command.get("aggregatedOutput")
            if isinstance(output, str) and output:
                data["output_preview"] = redact_text(output)[:ACTIVITY_COMMAND_CHARS]
            data["duration_ms"] = _int_or_none(command.get("durationMs"))
            status = str(command.get("status") or "")
            data["status"] = status.rsplit("_", 1)[-1].lower() if status else None
        return data
    change = item.get("fileChange")
    if isinstance(change, dict):
        if started:
            return None
        values = change.get("changes")
        values = values.get("values") if isinstance(values, dict) else values
        paths = [str(v.get("path")) for v in values or [] if isinstance(v, dict) and v.get("path")]
        status = str(change.get("status") or "")
        return {
            "kind": "file_change",
            "started": False,
            "paths": paths[:8],
            "more": max(0, len(paths) - 8),
            "status": status.rsplit("_", 1)[-1].lower() if status else None,
        }
    return None


class AsbTurnDriver:
    """One turn on an existing thread, consumed as normalized events across calls and threads.

    Invariants: events of other threads or turns are dropped; a tool call request id is reported
    once even across re-attach replays; a pending tool call is answered exactly once (by the caller
    or by the deadline); after a terminal event no further events are produced.
    """

    # The last message of an ended turn that no source marked as its final answer.
    _draft = ""

    def __init__(
        self,
        asb: AsbClient,
        thread_id: str,
        *,
        files: FileScope | None = None,
        deadline: float | None = None,
        drift_home: Path | None = None,
        tool_resolver: ToolResolver | None = None,
        tool_deadline_s: float = DEFAULT_TOOL_DEADLINE_S,
        still_ours: Callable[[str | None], bool | None] | None = None,
        turn_timeout_s: float | None = None,
        idle_timeout_s: float | None = None,
        attach_timeout_s: float = 300.0,
        connect_timeout_s: float = 15.0,
        max_reconnects: int = 3,
        interrupt_grace_s: float = 10.0,
        on_finish: Callable[[AsbTurnDriver], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.asb = asb
        self.deadline = deadline
        self._messages = _TurnText(
            lambda text, ident: self._emit(TurnEvent(type="text_delta", text=text, data={"item_id": ident}))
        )
        self.generated = _TurnItems(
            self._messages, files, lambda data: self._emit(TurnEvent(type="image_generation", data=data))
        )
        self.drift_home = drift_home or getattr(getattr(asb, "auth", None), "codex_home", None)
        self.thread_id = thread_id
        self.turn_id: str | None = None
        self.tool_deadline_s = float(tool_deadline_s)
        # Another process can take the conversation of this turn away. Asked only when a tool call runs out of time.
        self.still_ours = still_ours
        if turn_timeout_s is None:
            # The client's setting (serve --worker-turn-timeout), else the default.
            client_cap = getattr(asb, "turn_timeout_s", None)
            turn_timeout_s = client_cap if isinstance(client_cap, (int, float)) else DEFAULT_TURN_TIMEOUT_S
        # Compared with busy_s (server time), never with wall time.
        self.turn_timeout_s = float(turn_timeout_s)
        # Silence schedules a pinned state read. Only the turn budget caps confirmed running work.
        self.idle_timeout_s = float(replay.SILENCE_S if idle_timeout_s is None else idle_timeout_s)
        self._last_probe_at = 0.0
        self._missing_checks = 0
        # An error without a turn ID, and the quick checks that are left to learn whose it is.
        self._unscoped: tuple[str, dict[str, Any]] | None = None
        self._quick_checks = 0
        # The service reported the end of this turn. An error alone can come before the end.
        self.closed_by_service = False
        self.stop_confirmed = False  # The service named this turn and said that it is interrupted.
        self._running_seen = False
        self._pinned_running = False
        self._reader_lost = False
        self._reopen_delay = _REOPEN_S
        self._running_at = None
        self._history_failures = 0
        # When the turn was first known to have ended, and the replay that was opened after that.
        self._finished_at = None
        self._last_replay: threading.Event | None = None
        # The first stream delivered the end of the turn, so it has nothing left to replay.
        self._ended_here = False
        # Consecutive readings in which no source knew the turn.
        self._blind = 0
        self._lookup_failed = False
        self.attach_timeout_s = float(attach_timeout_s)
        self.connect_timeout_s = float(connect_timeout_s)
        self.max_reconnects = int(max_reconnects)
        self.interrupt_grace_s = float(interrupt_grace_s)
        self._resolver = tool_resolver or _default_tool_resolver
        self._on_finish = on_finish
        self._when_over: list[Callable[[], None]] = []
        self._clock = clock
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._out: deque[TurnEvent] = deque()
        self._status = TURN_RUNNING
        self._started = False
        self._terminal_consumed = False
        self._pending: dict[str, tuple[ToolCall, float]] = {}
        self._submitting: set[str] = set()
        self._expired_calls: set[str] = set()
        self._seen_requests: set[str] = set()
        self._last_tool_at = 0.0
        self._raw: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._reader_cancel = threading.Event()
        self._attach_stops: set[threading.Event] = set()
        self._readers: list[threading.Thread] = []
        self._pre_existing_turns: set[str] = set()
        self._cancel_event: threading.Event | None = None
        self._interrupt_reason: str | None = None
        self._interrupt_at: float | None = None
        self._reconnects = 0
        self._reader_started_at = 0.0
        self.first_event_ms: int | None = None
        self.upstream_error: BaseException | None = None
        # Open Attach responses, closed when the turn ends so no reader idles on a finished turn.
        self._responses: list[Any] = []
        # A stream that ended while a client tool call was pending is re-attached only once no call is
        # pending: Attach takes no cursor (AttachRequest has thread_id only), so every re-attach
        # replays the thread's history, and a long tool pause would otherwise re-download it per timeout.
        self._reattach_deferred = False
        self.usage: dict[str, Any] = {}
        self.signals: dict[str, Any] = {}
        # Context accounting across every model request of the turn (a tool loop sends one per call):
        # see context_report().
        self._requests = 0
        self._first_input: int | None = None
        self._last_input: int | None = None
        self._peak_input = 0
        self._input_drops = 0
        self._compactions = 0
        self._compaction_items = 0
        self._continuity_losses = 0
        self._require_turn_scope = False
        self.retained_instructions: str | None = None
        self.replayed_compactions: set[str] = set()
        self._compacted_before_usage = False
        self.meter = TurnUsage()
        self.text = ""
        self.error_code: str | None = None
        self.error_message: str | None = None
        self.server_duration_ms: int | None = None
        self.dropped_events = 0
        self.events_count = 0
        self.started_at = 0.0
        self.finished_at: float | None = None
        # Seconds the turn spent with no client tool call pending (the server's time).
        self.busy_s = 0.0
        self._busy_tick = 0.0
        # Milliseconds from admission to the model's first output (diagnoses slow first turns).
        self.first_output_ms: int | None = None
        self._admitted_at = 0.0
        self._checkpoint = None
        self._last_event_at = 0.0
        self._pump: threading.Thread | None = None

    # --- public surface ---

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    def start(
        self,
        text: TurnInput,
        *,
        model: str,
        effort: str | None,
        developer_instructions: str | None = None,
        output_schema: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        environments: list[dict[str, Any]] | None = None,
        summary: str | None = None,
        mode: str | None = None,
        turn_trigger: str | None = None,
        turn_context: dict[str, Any] | None = None,
        service_tier: str | None = None,
        sandbox_policy: dict[str, Any] | None = None,
        approval_policy: str | None = None,
        allow_danger_sandbox: bool = False,
        resume: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Attach, send the message and start the background pump. Admission errors raise here."""
        text = checked_input(text)
        with self._lock:
            if self._started:
                raise BridgeError("Turn already started.", code="busy")
            self._started = True
        self._cancel_event = cancel_event
        self.requested_model = model
        self.started_at = self._clock()
        before_dispatch = True
        # Resume and Attach share one connect window. Submission also respects any outer
        # startup or hedge deadline. The server-busy clock starts only on admission.
        startup = worker_startup.get()
        budget_ends = (self.deadline, startup.deadline if startup else None, current_deadline())
        budget_end = min((end for end in budget_ends if end is not None), default=float("inf"))
        admission_end = min(budget_end, time.monotonic() + self.connect_timeout_s)
        cancel = cancel_event or (startup.stop if startup else None)
        with request_deadline(budget_end), upstream.stream_admission(admission_end, cancel=cancel):
            try:
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise BridgeError("Worker turn deadline expired.", code="turn_timeout")
                if resume:
                    with request_deadline(admission_end):
                        self.asb.resume(self.thread_id)
                left = admission_end - time.monotonic()
                if left <= 0:
                    raise BridgeError(
                        "Resume exhausted the connection deadline. Retry worker_send.", code="turn_timeout"
                    )
                self._attach_observation = {"phase": "connect", "address_family": None, "connect_ms": None}
                ready, connected, errors = self._spawn_reader(startup_timeout(left))
                _wait_reader(ready, admission_end, cancel)
                if cancel is not None and cancel.is_set():
                    raise CancelledError
                if errors or not connected.is_set():
                    raise _attach_start_error(
                        errors,
                        self._attach_observation,
                        "Timed out waiting for ThreadService/Attach before sending the message.",
                    )
                if self._drain_replay() and self.retained_instructions is not None:
                    developer_instructions = self.retained_instructions
                    self.signals["instructions"] = "message"
                    self.signals["instruction_tokens_estimate"] = estimate_tokens(developer_instructions)
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise BridgeError("Worker turn deadline expired.", code="turn_timeout")
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError
                startup = worker_startup.get()
                message_id = None
                if startup:
                    startup.remaining(self.connect_timeout_s)
                    self._checkpoint = startup.checkpoint
                    if self._checkpoint:
                        message_id = self._checkpoint("dispatching", self.thread_id, None)
                    startup.turn_created = None  # The response can be lost after commit.
                receipt = replay.current_receipt.get()
                if receipt:
                    message_id = receipt.dispatch()
                before_dispatch = False
                added, self.turn_id, correlated = _submit_turn(
                    self.asb,
                    self.thread_id,
                    text,
                    client_user_message_id=message_id,
                    known_turns=self._pre_existing_turns,
                    model=model,
                    effort=effort,
                    service_tier=service_tier,
                    developer_instructions=developer_instructions,
                    output_schema=output_schema,
                    config=config,
                    environments=environments,
                    summary=summary,
                    mode=mode,
                    turn_trigger=turn_trigger,
                    turn_context=turn_context,
                    approval_policy=approval_policy,
                    allow_danger_sandbox=allow_danger_sandbox,
                    deadline=budget_end,
                    **({"sandbox_policy": sandbox_policy} if sandbox_policy is not None else {}),
                )
                self._require_turn_scope = correlated
                if correlated and "instructions" in self.signals:
                    # History proves identity, not delivery of the developer field.
                    self.signals["instructions"] = "unverified"
                if receipt and self.turn_id:
                    receipt.admitted(self.turn_id)
                if startup:
                    startup.turn_created = True
            except BaseException as exc:
                if developer_instructions is not None and isinstance(exc, BridgeError):
                    rejected = before_dispatch or getattr(exc, "before_dispatch", False) or rejected_before_commit(exc)
                    exc.details["instructions"] = "not_delivered" if rejected else "unconfirmed"
                if before_dispatch:
                    exc.before_dispatch = True
                startup = worker_startup.get()
                if (
                    startup
                    and startup.turn_created is None
                    and (rejected_before_commit(exc) or getattr(exc, "code", None) == "not_submitted")
                ):
                    startup.turn_created = False
                    if developer_instructions is not None and isinstance(exc, BridgeError):
                        exc.details["instructions"] = "not_delivered"
                    if self._checkpoint:
                        self._checkpoint("rejected", self.thread_id, None)
                self._reader_cancel.set()
                self._close_streams()
                with self._lock:
                    self._status = TURN_INTERRUPTED if isinstance(exc, CancelledError) else TURN_FAILED
                    self._terminal_consumed = True
                raise
        admission = added.get("admissionOutcome")
        # It names the turn of the first submission. That turn is not ours to stop.
        duplicate = str(admission).endswith("_DUPLICATE")
        if admission is not None:
            outcome = ADMISSION_OUTCOMES.get(str(admission))
            if outcome is None:
                admission = "unknown"
            self.signals["admission"] = admission
            if outcome != "started":
                self.signals["admission_class"] = outcome or "unknown"
            if outcome not in ADMISSION_PROCEEDS:
                if startup:
                    startup.turn_created = bool(self.turn_id) if outcome else (True if self.turn_id else None)
                    if self._checkpoint:
                        self._checkpoint(startup.submission, self.thread_id, self.turn_id)
                if outcome is None:
                    note_drift("admission", [], home=self.drift_home)
                self._reader_cancel.set()
                self._close_streams()
                label = str(admission).rsplit("_", 1)[-1].lower() if outcome == "refused" else "unknown"
                if outcome is None and self.turn_id and not duplicate:
                    # An outcome in no table may still have started a turn; never leave it running unseen.
                    self._safe_interrupt_remote()
                with self._lock:
                    self._status = TURN_FAILED
                    self._terminal_consumed = True
                raise BridgeError(
                    f"The server did not start the turn (admission outcome {str(admission)[:80]!r}).",
                    code=f"admission_{label}",
                    details={
                        "admission": str(admission)[:80],
                        **(
                            {"instructions": "not_delivered" if outcome == "refused" else "unconfirmed"}
                            if developer_instructions is not None
                            else {}
                        ),
                    },
                )
        self._busy_tick = self._last_event_at = self._admitted_at = self._clock()
        if startup:
            # Publishing the handle can take time after AddUserMessage succeeds.
            startup.admitted_at = time.monotonic()
            if startup.turn_timeout_s is not None:
                turn_end = startup.admitted_at + startup.staging_s + startup.turn_timeout_s
                self.deadline = min(self.deadline, turn_end) if self.deadline is not None else turn_end
                if startup.staging_s:
                    # The uploader shortens both provisional limits at marker publication.
                    # The upload can end while a second submission resets the shared startup record.
                    busy_limit, admitted_at = self.turn_timeout_s, startup.admitted_at
                    self.turn_timeout_s += startup.staging_s

                    def inputs_ready(ready_at):
                        self.deadline = min(self.deadline, ready_at + startup.turn_timeout_s)
                        self.turn_timeout_s = busy_limit + (ready_at - admitted_at)

                    startup.inputs_ready = inputs_ready
        if self._checkpoint:
            self._checkpoint("admitted", self.thread_id, self.turn_id)
        self._pump = threading.Thread(target=self._run_pump, name=f"asb-turn-{self.thread_id[:8]}", daemon=True)
        self._pump.start()
        return {"turn_id": self.turn_id, "admission": admission}

    @property
    def run_ms(self) -> int:
        """Measure execution and first event against the same driver clock."""
        end = self.finished_at if self.finished_at is not None else self._clock()
        return max(0, int((end - self._admitted_at) * 1000))

    def events(self, *, timeout: float | None = None) -> Iterator[TurnEvent]:
        """Yield events until a terminal event, a settled tool-call pause, or `timeout` seconds pass.

        A later call resumes after the last event an earlier call yielded.
        """
        end = None if timeout is None else self._clock() + max(0.0, timeout)
        while True:
            with self._cond:
                while not self._out:
                    if self._terminal_consumed:
                        return
                    if self._status == TURN_AWAITING_TOOLS and self._clock() - self._last_tool_at >= TOOL_SETTLE_S:
                        return
                    if end is not None and self._clock() >= end:
                        return
                    wait_for = 0.05 if end is None else max(0.0, min(0.05, end - self._clock()))
                    self._cond.wait(wait_for)
                event = self._out.popleft()
                if event.terminal:
                    self._terminal_consumed = True
            yield event
            if event.terminal:
                return

    def pending_tool_calls(self) -> list[ToolCall]:
        with self._lock:
            return [call for call, _ in self._pending.values()]

    def submit_tool_output(self, request_id: str, output: TurnInput, *, success: bool = True) -> None:
        """Answer one pending tool call. Safe from any thread; raises if the call is unknown or answered."""
        with self._lock:
            if request_id in self._expired_calls:
                error = BridgeError(
                    "The tool call timed out before this result was sent. Include the result in the next turn.",
                    code="turn_finished",
                )
                error.reason = "tool_timeout"
                raise error
            if self._status in TERMINAL_TURN_STATES:
                raise BridgeError("The turn has already finished.", code="turn_finished")
            if request_id not in self._pending:
                raise BridgeError("Unknown or already answered tool call.", code="unknown_tool_call")
            if request_id in self._submitting:
                raise BridgeError("Tool output for this call is already being submitted.", code="busy")
            self._submitting.add(request_id)
        try:
            self.asb.respond_server_request(
                self.thread_id,
                request_id,
                success=bool(success),
                content_items=input_values(output, tool=True),
            )
        except PolicyRefusal as exc:
            self._finish_refused(exc)
            raise
        except BaseException:
            with self._lock:
                self._submitting.discard(request_id)
            raise
        self.close_call(request_id)

    def close_call(self, request_id: str) -> None:
        """Nobody waits for this tool result any more: the service has it, or it has closed the call."""
        with self._cond:
            self._submitting.discard(request_id)
            if len(self._pending) == 1 and request_id in self._pending:
                self._tick_busy(self._clock())
            self._pending.pop(request_id, None)
            if not self._pending and self._status == TURN_AWAITING_TOOLS:
                self._status = TURN_RUNNING
            self._last_event_at = self._clock()
            self._cond.notify_all()

    def when_over(self, then: Callable[[], None]) -> None:
        """Call this once, when the turn has ended or this reader leaves it. At once if that is so already."""
        with self._lock:
            if self._status not in TERMINAL_TURN_STATES:
                self._when_over.append(then)
                return
        then()

    def wait_for_turn(self, timeout: float) -> bool:
        """Wait for history or Attach replay to confirm the pinned turn without consuming its events."""
        with self._cond:
            return self._cond.wait_for(
                lambda: self._running_seen or self.first_output_ms is not None or self._status in TERMINAL_TURN_STATES,
                timeout,
            )

    def detach(self) -> None:
        """Retire a stale local reader without cancelling the saved remote turn."""
        self._finish(TURN_FAILED, code="stream_lost", message="Detached from the remote turn.")

    def interrupt(self, reason: str = "interrupted") -> None:
        with self._lock:
            if self._status in TERMINAL_TURN_STATES or self._interrupt_reason:
                return
            self._interrupt_reason = reason
            self._interrupt_at = self._clock()
        self._safe_interrupt_remote()

    def wait(self, timeout: float | None = None) -> str:
        """Block until terminal or `timeout` without consuming events. Returns the status."""
        end = None if timeout is None else self._clock() + timeout
        with self._cond:
            while self._status not in TERMINAL_TURN_STATES:
                if end is not None and self._clock() >= end:
                    break
                self._cond.wait(0.1)
            return self._status

    # --- internals ---

    def _spawn_reader(
        self, admit_s: float | None = None
    ) -> tuple[threading.Event, threading.Event, list[BaseException]]:
        """Start one Attach reader. It may queue up to `admit_s` behind an open Attach circuit: the
        reader thread does not inherit the caller's deadline, so without this it would fail at once."""
        ready, connected = threading.Event(), threading.Event()
        errors: list[BaseException] = []
        # Closing one response sets its cancel event. The pump must still consume
        # EOF and reconcile the admitted turn, including on a subsequent Attach.
        cancel = threading.Event()
        with self._lock:
            if self._reader_cancel.is_set():
                cancel.set()
            self._attach_stops.add(cancel)
        self._reader_started_at = self._clock()
        attach_timeout = self.attach_timeout_s
        admit_s = self.connect_timeout_s if admit_s is None else admit_s
        ends = [time.monotonic() + admit_s, self.deadline, current_deadline(), upstream.current_admission()]
        admit_by = min(end for end in ends if end is not None)

        def on_connected() -> None:
            connected.set()
            ready.set()

        observation = getattr(self, "_attach_observation", None)

        def reader() -> None:
            network.attach_phase.set(observation)
            try:
                with upstream.stream_admission(admit_by, cancel=cancel):
                    for ev in self.asb.attach(
                        self.thread_id,
                        timeout=attach_timeout,
                        cancel_event=cancel,
                        on_connected=on_connected,
                        on_response=self._track_response,
                    ):
                        self._raw.put(("event", ev))
                self._raw.put(("eof", None))
            except Exception as exc:
                errors.append(exc)
                ready.set()
                self._raw.put(("error", exc))
            finally:
                with self._lock:
                    self._attach_stops.discard(cancel)

        t = threading.Thread(target=reader, name=f"asb-attach-{self.thread_id[:8]}", daemon=True)
        self._readers.append(t)
        t.start()
        return ready, connected, errors

    def _track_response(self, resp: Any) -> None:
        with self._lock:
            closed = self._reader_cancel.is_set()
            if not closed:
                self._responses = [r for r in self._responses if not getattr(r, "is_closed", False)] + [resp]
        if closed:
            self._close_one(resp)

    @staticmethod
    def _close_one(resp: Any) -> None:
        try:
            resp.close()
        except Exception as exc:  # noqa: BLE001 - closing a finished stream must never fail the turn
            _log.debug("attach stream close failed: %s", type(exc).__name__)

    def _close_streams(self) -> None:
        """Close every open Attach response (the reader thread then ends at once)."""
        with self._lock:
            for stop in self._attach_stops:
                stop.set()
            responses, self._responses = self._responses, []
        for resp in responses:
            self._close_one(resp)

    @staticmethod
    def _terminal_compaction(turn):
        items = turn.get("items")
        if isinstance(items, dict):
            items = items.get("values")
        return isinstance(items, list) and any(
            isinstance(item, dict) and isinstance(item.get("contextCompaction"), dict)
            for entry in items
            if isinstance(entry, dict)
            for item in (entry.get("item", entry),)
        )

    def _drain_replay(self) -> bool:
        changed = False
        # History replayed on attach precedes the new turn; its turn ids must never be latched.
        kept: list[tuple[str, Any]] = []
        while True:
            try:
                item = self._raw.get_nowait()
            except queue.Empty:
                break
            if item[0] == "event" and isinstance(item[1], dict):
                _, kind, body = _classify_envelope(item[1], home=self.drift_home)
                thread, turn_id = _extract_event_scope(item[1], body)
                payload = body.get("item", {})
                turn = body.get("turn", body)
                if (
                    thread in (None, self.thread_id)
                    and (
                        kind in COMPACTION_NOTIFICATIONS
                        or (isinstance(payload, dict) and isinstance(payload.get("contextCompaction"), dict))
                        or (isinstance(turn, dict) and self._terminal_compaction(turn))
                    )
                    and (not turn_id or turn_id not in self.replayed_compactions)
                ):
                    changed = True
                    if turn_id:
                        self.replayed_compactions.add(turn_id)
                if turn_id:
                    self._pre_existing_turns.add(turn_id)
                self.dropped_events += 1
            else:
                kept.append(item)
        for item in kept:
            self._raw.put(item)
        return changed

    def _emit(self, event: TurnEvent) -> None:
        with self._cond:
            self._out.append(event)
            self._cond.notify_all()

    @property
    def terminal_pending(self) -> bool:
        # _finish sets status before running its hook and queuing the terminal event.
        with self._lock:
            return self._status in TERMINAL_TURN_STATES and not self._terminal_consumed

    @property
    def text_complete(self) -> bool:
        return self.status == TURN_COMPLETED

    @property
    def _emitted_text(self):
        return "".join(self._messages.emitted)

    @property
    def partial_text(self) -> str:
        """What the model wrote so far (also on an interrupted or failed turn)."""
        return self.text or self._messages.text or self._emitted_text

    def _finish(self, status: str, *, code: str | None = None, message: str | None = None) -> None:
        with self._cond:
            if self._status in TERMINAL_TURN_STATES:
                return
            if self._interrupt_reason == "turn_timeout" and code != PolicyRefusal.code:
                status, code = TURN_INTERRUPTED, "turn_timeout"
                self.upstream_error = None
                message = "The configured turn time limit ended this turn."
            if status == TURN_COMPLETED:
                if self._messages.mismatch():
                    status, code, message = TURN_FAILED, "stream_lost", _STREAM_MISMATCH
                else:
                    self.text = self._messages.text
            if code == "model_unavailable" and isinstance(self.upstream_error, ModelUnavailableError):
                from . import model_health

                key = getattr(self, "limit_scope", None)
                model = getattr(self, "requested_model", None)
                self.upstream_error.proven = self._unscoped is None
                self.upstream_error = model_health.refusal(self.drift_home, key, model, self.upstream_error)
                message = str(self.upstream_error)
            self._status = status
            over, self._when_over = self._when_over, []
            self._pending.clear()
            self.error_code = code
            self.error_message = message
            self.finished_at = self._clock()
        self._reader_cancel.set()
        self._close_streams()
        # The hook runs before the terminal event is visible, so a consumer that saw the event also
        # sees state the hook derived from this turn.
        if self._on_finish is not None:
            try:
                self._on_finish(self)
            except Exception as exc:
                _log.warning("turn finish hook failed: %s", type(exc).__name__)
        for then in over:
            then()
        self._emit(
            TurnEvent(
                type=status,
                text=self.text if status == TURN_COMPLETED else "",
                code=code,
                message=message,
                usage=dict(self.usage),
                signals=dict(self.signals),
            )
        )

    def _run_pump(self) -> None:
        try:
            self._pump_loop()
        except PolicyRefusal as exc:
            self._finish_refused(exc)
        except Exception as exc:
            self.upstream_error = exc
            code, message = classify_turn_error(exc)
            self._safe_interrupt_remote()
            self._finish(TURN_FAILED, code=code, message=message)

    def _safe_interrupt_remote(self) -> None:
        if self.status in TERMINAL_TURN_STATES:
            return
        try:
            self.asb.interrupt_turn(self.thread_id, turn_id=self.turn_id)
        except PolicyRefusal as exc:
            self._finish_refused(exc)
        except Exception as exc:
            self.signals["interrupt_error"] = classify_turn_error(exc)[0]

    def _tick_busy(self, now: float) -> None:
        """Accumulate server time: the interval since the last tick counts only with no tool pending."""
        elapsed = max(0.0, now - self._busy_tick)
        self._busy_tick = now
        if not self._pending:
            self.busy_s += elapsed

    def _pump_loop(self) -> None:
        # The correlated turn may already have finished without an Attach notification.
        if self._require_turn_scope and self._raw.empty() and self._recover(probe=True):
            return
        while self.status not in TERMINAL_TURN_STATES:
            now = self._clock()
            self._tick_busy(now)
            if self._reattach_deferred and not self._interrupt_reason:
                with self._lock:
                    resume = not self._pending
                if resume:
                    self._reattach_deferred = False
                    self._reattach()
            if self._cancel_event is not None and self._cancel_event.is_set():
                self.interrupt("cancelled")
            self._check_tool_deadlines(now)
            if self._reader_cancel.is_set():
                return
            if self._interrupt_reason and self._interrupt_at is not None:
                if now - self._interrupt_at >= self.interrupt_grace_s:
                    self._finish(TURN_INTERRUPTED, code=self._interrupt_reason, message="Turn interrupted.")
                    return
            elif self.busy_s >= self.turn_timeout_s or (
                self.deadline is not None and time.monotonic() >= self.deadline
            ):
                self.signals["turn_timeout_busy_s"] = int(self.busy_s)
                if self._finished_at is not None:
                    self._finish_unreadable()
                    return
                self.interrupt("turn_timeout")
            elif (
                not self._pending
                and now - max(self._last_event_at, self._last_probe_at) >= self._probe_interval()
                and self._raw.empty()
            ):
                self._check_silence(now)
                continue
            try:
                kind, payload = self._raw.get(timeout=0.1)
            except queue.Empty:
                continue
            if self._reader_cancel.is_set():
                return
            if kind == "event":
                if isinstance(payload, dict):
                    self._handle(payload)
                continue
            self._on_stream_end(payload if kind == "error" else None)

    def _probe_interval(self):
        if self._quick_checks:
            return min(self.idle_timeout_s, _REOPEN_S)
        if "recovery" not in self.signals and not self._history_failures:
            return self.idle_timeout_s
        remaining = self.turn_timeout_s - self.busy_s
        if self.deadline is not None:
            remaining = min(remaining, self.deadline - time.monotonic())
        if self._reader_lost or self._history_failures or self._blind:
            return _recovery_delay(remaining, self._reopen_delay)
        # A quiet replacement gets the ordinary cadence. Reserve one read
        # inside the final backoff window while history can still be fetched.
        if remaining < _MAX_REOPEN_S <= remaining + self._clock() - self._last_probe_at:
            return min(self.idle_timeout_s, _REOPEN_S)
        return self.idle_timeout_s

    def _check_silence(self, now: float) -> None:
        """The pump alone reconciles Attach and ListTurns, preserving the original busy clock."""
        self._last_probe_at = now
        with request_deadline(time.monotonic() + 5):
            if self._recover(probe=True):
                return
        if self._interrupt_reason or not self._raw.empty():
            return
        if self._quick_checks:
            # These checks are extra. An empty one says nothing about a stalled turn.
            self._quick_checks -= 1
            if not self._reader_lost:
                return
        if self._pinned_running:
            if self._readers and (self._reader_lost or not self._readers[-1].is_alive()):
                self._reopen_delay = min(_MAX_REOPEN_S, self._reopen_delay * 2)
                self._reattach()
            else:
                self._reopen_delay = _REOPEN_S
            return
        if self.turn_id and (self._continuity_losses or self._finished_at is not None):
            # A missing page or a transient read error does not end an admitted turn.
            # Its replay is an independent source, so a dead reader is replaced here too.
            self._wait_blind()
            if self._readers and (self._reader_lost or not self._readers[-1].is_alive()):
                self._reattach()
            elif self._history_failures > 1 and self._last_replay is None:
                # The turn has ended and this stream stays quiet. A new one replays the end of the turn.
                self._close_streams()
            return
        self._missing_checks += 1
        if self._lookup_failed and self.turn_id:
            # Failed lookups never prove a stalled turn. After three, replace the silent stream:
            # closing it takes the ordinary path for a lost reader.
            if self._missing_checks >= replay.MAX_CHECKS:
                self._missing_checks = 0
                self._close_streams()
            return
        if self._missing_checks >= replay.MAX_CHECKS:
            if self.turn_id:
                with request_deadline(time.monotonic() + 2):
                    self._safe_interrupt_remote()
            if self._unscoped:
                # No list ever named this turn. The error on its thread says more than a stalled turn.
                handler, body = self._unscoped
                getattr(self, "_on_" + handler)(body)
                return
            self._finish(
                TURN_FAILED,
                code="turn_stalled",
                message="Three checks could not confirm the turn. Retry the same request to recover it.",
            )

    def _check_tool_deadlines(self, now: float) -> None:
        expired: list[str] = []
        with self._lock:
            for request_id, (_, deadline) in self._pending.items():
                if now >= deadline and request_id not in self._submitting:
                    self._submitting.add(request_id)
                    self._expired_calls.add(request_id)
                    expired.append(request_id)
        ours = self.still_ours(self.turn_id) if expired and self.still_ours else True
        if ours is None:
            # Keep reading and ask again soon. Until then the client can still answer the call.
            with self._lock:
                for request_id in expired:
                    self._submitting.discard(request_id)
                    self._expired_calls.discard(request_id)
                    if request_id in self._pending:
                        self._pending[request_id] = self._pending[request_id][0], max(now, self._clock()) + _REOPEN_S
            return
        if not ours:
            # The result went on elsewhere. A failure from here would be a second answer to the same call.
            self.detach()
            return
        for request_id in expired:
            try:
                self.asb.respond_server_request(
                    self.thread_id,
                    request_id,
                    success=False,
                    content_items=[{"inputText": {"text": f"Tool call timed out after {int(self.tool_deadline_s)}s."}}],
                )
            except PolicyRefusal as exc:
                self._finish_refused(exc)
                return
            except Exception as exc:
                self.signals["tool_timeout_response_error"] = classify_turn_error(exc)[0]
            with self._cond:
                self._pending.pop(request_id, None)
                self._submitting.discard(request_id)
                if not self._pending and self._status == TURN_AWAITING_TOOLS:
                    self._status = TURN_RUNNING
                self._cond.notify_all()
        if expired:
            self.interrupt("tool_timeout")

    def _finish_refused(self, exc: PolicyRefusal) -> None:
        self.upstream_error = exc
        self._finish(TURN_FAILED, code=exc.code, message=str(exc))

    def _on_stream_end(self, exc: BaseException | None) -> None:
        if isinstance(exc, PolicyRefusal):
            self._finish_refused(exc)
            return
        self._continuity_losses += 1
        self.signals.setdefault("recovery", {"checks": 0, "last": "Attach ended"})
        # A replacement that fails at once adds nothing to the reading that preceded it.
        checked = self._blind > 0 and self._clock() - self._last_probe_at < 1
        # A limit inside an UNKNOWN answer is no refusal. It takes the path of any other UNKNOWN answer.
        exc = _uncertain_limit(exc)
        refused = isinstance(
            exc, (UsageLimitExceededError, ThreadNotFoundError, AuthError, UpstreamForbidden, AsbInvalidArgumentError)
        )
        if refused and self.turn_id:
            # The refused read says nothing about a turn that already ended.
            if self._recover():
                return
            checked = True
            if self._finished_at is not None:
                self._replay_spent()
                refused = False
        if refused:
            if self.turn_id:
                # The read failed. No lookup confirmed a terminal refusal of the submitted turn.
                exc.submission = "started"
            self.upstream_error = exc
            code, message = classify_turn_error(exc)
            self._finish(TURN_FAILED, code=code, message=message)
            return
        # A replacement can fail immediately after the pinned running read.
        # Reuse it only until the first scoped event or a short lapse.
        fresh = _recent_running(self._running_at, self._clock())
        if not fresh:
            self._reopen_delay = _REOPEN_S
        if getattr(exc, "code", None) == "upstream_unavailable":
            # An open Attach circuit (often tripped by sibling streams) is a read-side pause, not a turn
            # failure: re-attaching only re-subscribes to the same turn, so it never repeats paid work.
            wait = getattr(exc, "retry_after", None)
            if (
                wait is not None
                and self._reconnects < self.max_reconnects
                and wait <= min(10, self.turn_timeout_s - self.busy_s)
                and not self._interrupt_reason
            ):
                self._reconnects += 1
                time.sleep(wait)
                self._reattach()
                return
            if (
                not self._interrupt_reason
                and self.turn_id
                and ((not fresh and not checked and self._recover()) or self._defer_lost_reader())
            ):
                return
            self.upstream_error = exc
            self._finish(TURN_FAILED, code=exc.code, message=str(exc))
            return
        if self._interrupt_reason:
            self._finish(TURN_INTERRUPTED, code=self._interrupt_reason, message="Turn interrupted.")
            return
        with self._lock:
            tools_pending = bool(self._pending)
        if tools_pending:
            # The server waits on our tool output and sends nothing meanwhile; re-attach after it is sent.
            self._reattach_deferred = True
            self.signals["reattach_deferred"] = self.signals.get("reattach_deferred", 0) + 1
            return
        if not fresh and not checked and self._recover():
            return
        if self._reconnects >= self.max_reconnects:
            # Preserve an explicit, repeated Attach failure when all pinned
            # reads are empty and there has never been any sign of execution.
            unavailable = (
                exc is not None
                and not self.events_count
                and not self.partial_text
                and not self._running_seen
                and self.signals["recovery"]["checks"] >= replay.MAX_CHECKS
                and self.signals["recovery"]["last"] == "turn unconfirmed"
            )
            if not unavailable and self._defer_lost_reader():
                return
            code, message = "stream_lost", "Attach stream ended before the turn finished."
            if exc is not None:
                self.upstream_error = exc
                code, message = classify_turn_error(exc)
            self._finish(TURN_FAILED, code=code, message=message)
            return
        if self._clock() - self._reader_started_at >= HEALTHY_STREAM_S:
            # A stream that lived this long ended by idling (for example while tools run), not by failing.
            self._reconnects = self._blind = 0
        self._reconnects += 1
        delay = backoff(self._reconnects - 1, getattr(exc, "retry_after", None), cap=2)
        if delay > min(10, self.turn_timeout_s - self.busy_s):
            if self._defer_lost_reader():
                return
            self._finish(TURN_FAILED, code="upstream_unavailable", message="Attach unavailable. Check turn status.")
            return
        time.sleep(delay)
        self._reattach()

    def _replay_spent(self):
        """The turn has ended, and its replay was refused. ListItems keeps its bounded time."""
        self._last_replay = threading.Event()
        self._last_replay.set()

    def _defer_lost_reader(self) -> bool:
        # Avoid a hot reconnect loop. The next pinned check can reopen a dead attachment.
        if not self.turn_id:
            return False
        self._reader_lost = True
        self._last_probe_at = self._clock()
        if not _recent_running(self._running_at, self._last_probe_at):
            self._wait_blind()
        return True

    def _wait_blind(self):
        """Grow the wait while no source knows the turn. The turn budget ends this, never a count."""
        self._reopen_delay = recovery_wait(self._blind, RECOVERY_WAITS_S)
        self._blind += 1

    def recover_existing(self, turn_id: str, answered=()):
        """Rebuild the stream from ListTurns or full Attach replay. Never AddUserMessage."""
        with self._lock:
            if self._started or not turn_id:
                raise BridgeError("Missing or busy turn.", code="busy")
            self._started = True
            self.turn_id = turn_id
            self._seen_requests.update(answered)
        self.started_at = self._busy_tick = self._last_event_at = self._admitted_at = self._clock()
        if self._recover():
            return
        self._reattach()
        self._pump = threading.Thread(target=self._run_pump, daemon=True)
        self._pump.start()

    def _reattach(self) -> None:
        if self._reader_cancel.is_set():
            return
        self._reader_lost = False
        # A retried lookup is no longer the terminal cause.
        self.upstream_error = None
        self.signals["reattached"] = self.signals.get("reattached", 0) + 1
        if "recovery" in self.signals:
            self.signals["recovery"]["reattach"] = self.signals["reattached"]
        self._messages.begin_replay()
        self.meter.begin_replay()
        ready, connected, _ = self._spawn_reader()
        if self._finished_at is not None:
            self._last_replay = connected
        _wait_reader(ready, min(self._probe_deadline(), time.monotonic() + self.connect_timeout_s), self._reader_cancel)

    def _recover(self, *, probe=False) -> bool:
        """Finish from ListTurns (text from ListItems) when the turn already ended. True when finished."""
        self._pinned_running = False
        if not self.turn_id:
            return False
        report = self.signals.get("recovery")
        self._lookup_failed = False
        if self.signals.get("remote_status") == "completed":
            return self._complete_history()
        if report:
            report["checks"] += 1
        try:
            with request_deadline(self._probe_deadline()):
                recovered = self.asb._try_recover_completed_turn(
                    self.thread_id, self.turn_id, propagate_error=True, images=self.generated
                )
        except GenerationError as exc:
            self._finish(TURN_FAILED, code=exc.code, message=str(exc))
            return True
        except PolicyRefusal as exc:
            self._finish_refused(exc)
            return True
        except Exception as exc:
            self._lookup_failed = True
            if isinstance(exc, AnswerUnreadableError):
                return self._history_failure(exc)
            if report:
                report["last"] = "ListTurns unavailable"
                if isinstance(exc, BridgeError) and exc.code == "stream_lost":
                    return self._history_failure(exc)
            if not probe and isinstance(exc, BridgeError) and exc.code == "stream_lost":
                self._finish(TURN_FAILED, code=exc.code, message=str(exc))
                return True
            # A status-less completion can fail on the first confirmation request.
            self.upstream_error = _uncertain_limit(exc)
            return False
        if recovered is None:
            if report:
                report["last"] = "turn unconfirmed"
            return False
        status, text, duration, error = recovered
        if report:
            report["last"] = status
        self._missing_checks = 0
        if status != "running":
            self._unscoped = None  # This answer names the turn.
        self.upstream_error = None
        if status == "running":
            self._pinned_running = self._running_seen = True
            self._blind = 0
            self._history_failures = 0
            self._finished_at = self._last_replay = None
            self._running_at = self._clock()
            return False
        if duration is not None:
            self.server_duration_ms = duration
        self.signals["recovered"] = True
        if status == "completed":
            return self._complete_history()
        elif status == "failed":
            self.upstream_error = _turn_failure(RPC_METHODS["LIST_TURNS"], error or {})
            code, message = classify_turn_error(self.upstream_error)
            self._finish(TURN_FAILED, code=code, message=message)
        else:
            self._finish(TURN_INTERRUPTED, code=self._interrupt_reason or "interrupted", message="Turn interrupted.")
        return True

    def _complete_history(self, *, terminal=False):
        self.signals["remote_status"] = "completed"
        self._finished_at = self._finished_at or self._clock()
        report = self.signals.get("recovery")
        try:
            with request_deadline(self._probe_deadline()):
                if report and (self.generated.incomplete or self.generated.pending or not self.generated.history):
                    report["items"] = report.get("items", 0) + 1
                if terminal:
                    self._messages.verify_replay(self.asb, self.thread_id, self.turn_id, self.generated)
                else:
                    _verified_history(self.asb, self.thread_id, self.turn_id, self.generated)
                    self._messages.verify(self.generated)
        except GenerationError as exc:
            self._finish(TURN_FAILED, code=exc.code, message=str(exc))
            return True
        except PolicyRefusal as exc:
            self._finish_refused(exc)
            return True
        except Exception as exc:
            return self._history_failure(exc)
        self.upstream_error = None
        if report:
            report["last"] = "completed"
        self._finish(TURN_COMPLETED)
        return True

    def _probe_deadline(self):
        return min(self.deadline or float("inf"), time.monotonic() + min(10, self.turn_timeout_s - self.busy_s))

    def _history_failure(self, exc):
        """The turn has ended, and this read did not supply its answer. A stream still can."""
        self.upstream_error = exc.__cause__ or exc
        self._history_failures += 1
        if "recovery" not in self.signals and (self._contradicted(exc) or self._ended_here):
            self._finish_unreadable()
            return True
        self._draft = getattr(exc, "draft", "") or self._draft
        now = self._clock()
        self._finished_at = self._finished_at or now
        report = self.signals.setdefault("recovery", {"checks": 1, "last": ""})
        report["last"] = "history unverified"
        replayed = self._last_replay is not None and self._last_replay.is_set()
        if now - self._finished_at < replay.MAX_OUTAGE_S and (
            not replayed or _retry_history(exc, self._history_failures)
        ):
            return False
        self._finish_unreadable()
        return True

    @staticmethod
    def _contradicted(exc):
        """The items were read, and they do not fit the turn. This is no failed read."""
        cause = exc.__cause__
        return isinstance(cause, IncompleteHistoryError) or (
            cause is None and not isinstance(exc, AnswerUnreadableError)
        )

    def _finish_unreadable(self):
        self.upstream_error = error = AnswerUnreadableError(self.upstream_error, draft=self._draft)
        if self._draft and self._draft.startswith(self._messages.text):
            self._messages.result_text = self._draft
        self.signals["outcome"] = error.details["outcome"]
        self._finish(TURN_FAILED, code=error.code, message=str(error))

    def _set_snapshot(self, text: str, ident: str | None = None, *, commentary=False) -> None:
        self._messages.confirm(ident, text, commentary)
        if self._messages.invalid:
            self._finish(TURN_FAILED, code="stream_lost", message=_STREAM_MISMATCH)

    def _handle(self, event: dict[str, Any]) -> None:
        family, key, body = _classify_envelope(event, home=self.drift_home)
        if family == "unknown":
            return
        scope_body = body.get("params") if family == "serverRequest" and isinstance(body.get("params"), dict) else body
        thread_id, turn_id = _extract_event_scope(event, scope_body)
        if thread_id and thread_id != self.thread_id:
            self.dropped_events += 1
            return
        if (turn_id or self._require_turn_scope) and self.turn_id and turn_id != self.turn_id:
            self.dropped_events += 1
            return
        if turn_id and not self.turn_id:
            if turn_id in self._pre_existing_turns:
                self.dropped_events += 1
                return
            self.turn_id = turn_id
            if self._checkpoint:
                self._checkpoint("admitted", self.thread_id, turn_id)
        if self.turn_id and not turn_id and _reports_failure(key, body):
            # A stream replays earlier turns of its thread. An error counts only for the turn that it names,
            # so ListTurns decides, which knows this turn by its ID.
            self.signals["unscoped_errors"] = self.signals.get("unscoped_errors", 0) + 1
            self._unscoped, self._quick_checks = (NOTIFICATION_HANDLERS.get(key), body), 5
            if (now := self._clock()) - self._last_probe_at >= 1:
                self._last_probe_at = now
                self._recover(probe=True)
            return
        self.events_count += 1
        self._running_at = self._unscoped = None
        self._missing_checks = self._quick_checks = 0
        self._last_event_at = self._clock()
        if self.first_event_ms is None:
            self.first_event_ms = max(0, int((self._last_event_at - self._admitted_at) * 1000))
        if self.first_output_ms is None and _is_model_output(family, key, body):
            self.first_output_ms = max(0, int((self._last_event_at - self._admitted_at) * 1000))
        if family == "serverRequest":
            if SERVER_REQUEST_HANDLERS.get(key) == "tool_call":
                self._on_tool_call(body)
                return
            if key not in UNSUPPORTED_SERVER_REQUESTS:
                note_drift("serverRequest", [key], home=self.drift_home)
            self._safe_interrupt_remote()
            self._finish(
                TURN_FAILED,
                code="unsupported_server_request",
                message=f"The worker asked for {key}, which this client does not answer.",
            )
            return
        if key in COMPACTION_NOTIFICATIONS:
            self._on_compacted()
            return
        handler = NOTIFICATION_HANDLERS.get(key)
        if handler is None:
            if key not in IGNORED_NOTIFICATIONS:
                note_drift("notification", [key], home=self.drift_home)
            return
        if handler in ("item_completed", "raw_item") and self.generated.item(
            body.get("item", body), turn_id, self.thread_id, envelope=body
        ):
            self._messages.answer.boundary()
        getattr(self, "_on_" + handler)(body)

    def _on_text_delta(self, body: dict[str, Any]) -> None:
        delta = body.get("delta")
        if isinstance(delta, str) and delta:
            replaying = self._messages.replaying
            self._messages.delta(delta, _message_id(body, body))
            if replaying and not self._messages.replaying:
                self._reconnects = self._blind = 0

    def _on_reasoning_delta(self, body: dict[str, Any]) -> None:
        delta = body.get("delta")
        if isinstance(delta, str) and delta:
            self._emit(TurnEvent(type="reasoning_delta", text=delta, data={"summary_index": body.get("summaryIndex")}))

    def _on_item_started(self, body: dict[str, Any]) -> None:
        item = body.get("item") if isinstance(body.get("item"), dict) else {}
        data = environment_activity(item, started=True)
        if data is not None:
            self._emit(TurnEvent(type="signal", kind="environmentActivity", data=data))

    def _on_item_completed(self, body: dict[str, Any]) -> None:
        item = body.get("item") if isinstance(body.get("item"), dict) else {}
        data = environment_activity(item, started=False)
        if data is not None:
            self.signals["environmentActivity"] = int(self.signals.get("environmentActivity") or 0) + 1
            self._emit(TurnEvent(type="signal", kind="environmentActivity", data=data))
            return
        if isinstance(item.get("contextCompaction"), dict):
            self._compaction_items += 1
            if self._requests == 0:
                self._compacted_before_usage = True
            return
        activity = item.get("subAgentActivity")
        if isinstance(activity, dict):
            # Cloud sub-agent settings as the server reports them; ids are never kept.
            data = {
                "kind": activity.get("kind"),
                "model": activity.get("model"),
                "reasoning_effort": activity.get("reasoningEffort"),
            }
            self.signals.setdefault("subAgentActivity", []).append(data)
            self._emit(TurnEvent(type="signal", kind="subAgentActivity", data=data))
            return
        snapshot = _message_snapshot(body.get("item", body), body)
        if snapshot:
            ident, text, commentary = snapshot
            self._set_snapshot(text, ident, commentary=commentary)

    def _on_compacted(self) -> None:
        self._compactions += 1
        if self._requests == 0:
            self._compacted_before_usage = True
        self.signals["compactions"] = self._compactions
        self._emit(TurnEvent(type="signal", kind="compacted", data={"compactions": self._compactions}))

    def _account(self, usage: dict[str, Any]) -> None:
        """One model request's usage: the turn's cumulative usage, peak and the input drops that mark a
        compaction (the next request's input falls well below the last one)."""
        self._requests += 1
        inp = int(usage.get("input_tokens") or 0)
        if self._first_input is None:
            self._first_input = inp
        if self._last_input and inp < self._last_input * COMPACTION_DROP_RATIO:
            self._input_drops += 1
        self._last_input = inp
        self._peak_input = max(self._peak_input, inp)

    @property
    def instruction_epoch(self):
        return (
            self._continuity_losses,
            self._reader_lost,
            self._compactions,
            self._compaction_items,
            self._input_drops,
            self.signals.get("reattached"),
            self.signals.get("recovered"),
        )

    @property
    def compacted(self) -> bool:
        # A compaction event can arrive even without a subsequent token usage sample.
        return bool(
            self._compactions or self._compaction_items or self._input_drops or self.signals.get("raw_compaction")
        )

    def context_report(self) -> dict[str, Any]:
        """Per-turn context facts: requests made, the context at the end (`context_tokens`), the first
        and peak request input, compactions (server events, compaction items or a sharp input drop) and
        the cumulative usage of every request (`usage` shows the last request only)."""
        if not self._requests:
            return {}
        last_out = int(self.usage.get("output_tokens") or 0)
        return {
            "requests": self._requests,
            "context_tokens": int(self._last_input or 0) + last_out,
            "first_input_tokens": int(self._first_input or 0),
            "peak_input_tokens": self._peak_input,
            "compactions": max(self._compactions, self._compaction_items, self._input_drops),
            "compacted_before_first_request": self._compacted_before_usage,
            "cumulative": dict(self.meter.cumulative),
            "usage_partial": self.meter.incomplete,
        }

    def _on_usage(self, body: dict[str, Any]) -> None:
        tu = body.get("tokenUsage") if isinstance(body.get("tokenUsage"), dict) else body
        usage = self.meter.update(body, replay=self._messages.replaying)
        # Window evidence can arrive without a billable usage sample.
        window = _int_or_none(tu.get("modelContextWindow"))
        if window:
            self.signals["modelContextWindow"] = window
            self._emit(TurnEvent(type="signal", kind="modelContextWindow", data={"model_context_window": window}))
        if not usage:
            return
        self._account(usage)
        self.usage = usage
        data = dict(usage)
        if self._checkpoint:
            data["turn_usage"] = self.meter.report()
        if self.meter.incomplete:
            data["usage_partial"] = True
        duration = _int_or_none(tu.get("durationMs"))
        if duration is not None:
            data["model_ms"] = duration
        self._emit(TurnEvent(type="signal", kind="usage", data=data))

    def _on_raw_item(self, body: dict[str, Any]) -> None:
        item = body.get("item")
        if isinstance(item, dict) and isinstance(item.get("contextCompaction"), dict):
            self._continuity_losses += 1
            self.signals["raw_compaction"] = True
        if not isinstance(item, dict) or not isinstance(item.get("configurationUpdate"), dict):
            return
        update = item["configurationUpdate"]
        reasoning = update.get("reasoning") if isinstance(update.get("reasoning"), dict) else {}
        data = dict(self.signals.get("configurationUpdate") or {})
        data["fields"] = sorted(set(data.get("fields", ())) | update.keys())
        if isinstance(reasoning.get("effort"), str):
            data["effort"] = reasoning["effort"]
        if isinstance(update.get("model"), str):
            data["model"] = update["model"]
        self.signals["configurationUpdate"] = data
        self._emit(TurnEvent(type="signal", kind="configurationUpdate", data=data))

    def _on_rerouted(self, body: dict[str, Any]) -> None:
        reason = body.get("reason")
        data = {
            "from_model": body.get("fromModel"),
            "to_model": body.get("toModel"),
            "reason": reason if isinstance(reason, str) else None,
        }
        self.signals["modelRerouted"] = data
        self._emit(TurnEvent(type="signal", kind="modelRerouted", data=data))

    def _on_turn_started(self, body: dict[str, Any]) -> None:
        # The turn id latch happens in _handle; nothing else is carried.
        return

    def _on_turn_completed(self, body: dict[str, Any]) -> None:
        turn = body.get("turn") if isinstance(body.get("turn"), dict) else body
        if refusal := _policy_refusal(turn.get("error"), method=RPC_METHODS["ATTACH"]):
            self.upstream_error = refusal
            self._finish(TURN_FAILED, code=refusal.code, message=str(refusal))
            return
        if dot_limits.daily_notice(body, turn):
            self._finish(TURN_FAILED, code=dot_limits.DAILY, message=dot_limits.DAILY_MESSAGE)
            return
        if self._terminal_compaction(turn) and not self._compaction_items:
            self._compaction_items += 1
        terminal_usage = body.get("usage") or turn.get("usage")
        if isinstance(terminal_usage, dict) and not self.meter.calls:
            self._on_usage(terminal_usage)
        duration = _int_or_none(turn.get("durationMs"))
        if duration is not None:
            self.server_duration_ms = duration
        raw_status = str(turn.get("status") or "")
        status_class = turn_status_class(raw_status)
        if report := self.signals.get("recovery"):
            report["last"] = status_class or "unknown"
        if status_class in ("completed", "failed"):
            self.generated.snapshot(turn, self.turn_id, self.thread_id)
        if status_class == "completed":
            # An itemless terminal after a gap proves the outcome only. Even a
            # byte-for-byte replay of the draft might still lack the final suffix.
            # Rebuilding a gateway reader starts its first local stream. A
            # disconnect entirely inside a tool pause also precedes the answer.
            # Neither case replays a partial answer from this reader.
            fresh = (
                not self._messages.interrupted_text
                and self._messages.pending.strip()
                and self._continuity_losses == self.signals.get("reattach_deferred", 0)
            )
            if (report or self.signals.get("reattached")) and not fresh:
                if not self.turn_id and not self.generated.history:
                    self._finish(TURN_FAILED, code="stream_lost", message="Missing turn scope after Attach loss.")
                    return
                self._complete_history(terminal=True)
                return
            _finish_attached_turn(self.asb, self.thread_id, self.turn_id, self.generated)
            self._finish(TURN_COMPLETED)
        elif status_class == "interrupted":
            # An end without an ID can be one of an earlier turn that the stream shows again.
            self.stop_confirmed = bool(self.turn_id) and _scope_id("turn", body) == self.turn_id
            self._finish(TURN_INTERRUPTED, code=self._interrupt_reason or "interrupted", message="Turn interrupted.")
        elif status_class == "in_progress" and self.turn_id:
            self._running_seen = True
            self._recover(probe=True)
        elif status_class != "failed":
            # Missing or unknown: never count it as completed. ListTurns decides.
            note_drift("turnStatus", [], home=self.drift_home)
            self.signals["turn_status_unknown"] = "unknown" if raw_status else "<missing>"
            self._ended_here = "recovery" not in self.signals
            if (
                not self._recover()
                and not self._pinned_running
                and not self._continuity_losses
                and self._finished_at is None
            ):
                self._finish(
                    TURN_FAILED,
                    code="unknown_turn_status",
                    message="turnCompleted carried an unknown status. ListTurns could not confirm the outcome.",
                )
        else:
            # This event names the turn, or the list of turns had to decide.
            self.closed_by_service = self._unscoped is None
            err = turn.get("error") if isinstance(turn.get("error"), dict) else {"message": "Turn failed."}
            self.upstream_error = _turn_failure(RPC_METHODS["ATTACH"], err)
            code, message = classify_turn_error(self.upstream_error)
            self._finish(TURN_FAILED, code=code, message=message)

    def _on_error(self, body: dict[str, Any]) -> None:
        if body.get("willRetry") is True and not _policy_refusal(body.get("error", body)):
            self.signals["retries"] = self.signals.get("retries", 0) + 1
            return
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        self.upstream_error = _turn_failure(RPC_METHODS["ATTACH"], err)
        if body.get("willRetry") is not False and isinstance(self.upstream_error, UsageLimitExceededError):
            self._finish(TURN_FAILED, code="turn_failed", message="Attach did not confirm a terminal refusal.")
            return
        code, message = classify_turn_error(self.upstream_error)
        self._finish(TURN_FAILED, code=code, message=message)

    def _on_thread_gone(self, body: dict[str, Any]) -> None:
        if self._finished_at is not None:
            self._replay_spent()
            return
        self._finish(TURN_FAILED, code="thread_not_found", message="The worker thread was archived or closed.")

    def _refuse_tool_call(self, request_id: str, raw_name: str, exc: ToolNotAdvertisedError) -> None:
        """Answer an unadvertised call to the worker as a failed tool output; the client never sees it."""
        refused = self.signals.setdefault("tool_not_advertised", [])
        if len(refused) < 16:
            refused.append(raw_name[:80])
        payload = json.dumps({"error": {"code": exc.code, "message": str(exc)}}, ensure_ascii=False)
        try:
            self.asb.respond_server_request(
                self.thread_id, request_id, success=False, content_items=[{"inputText": {"text": payload}}]
            )
        except PolicyRefusal as err:
            self._finish_refused(err)
        except Exception as err:  # noqa: BLE001 - an unanswered refusal would stall the turn: stop it instead
            self.signals["tool_refusal_error"] = classify_turn_error(err)[0]
            self.interrupt("tool_refusal_failed")

    def _on_tool_call(self, body: dict[str, Any]) -> None:
        request_id = _extract_server_request_id(body.get("id"))
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        if not request_id:
            note_drift("toolCall", list(body.keys()), home=self.drift_home)
            return
        if request_id in self._seen_requests:
            return
        self._seen_requests.add(request_id)
        self._messages.boundary()
        raw_name = str(params.get("tool") or params.get("name") or "")
        raw_ns = params.get("namespace")
        try:
            name, namespace, kind = self._resolver(raw_name, raw_ns if isinstance(raw_ns, str) and raw_ns else None)
        except ToolNotAdvertisedError as exc:
            self._refuse_tool_call(request_id, raw_name, exc)
            return
        raw_args = params.get("arguments")
        arguments: dict[str, Any] | str
        if isinstance(raw_args, dict):
            arguments = raw_args
        elif isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else {}
                arguments = parsed if isinstance(parsed, dict) else raw_args
            except ValueError:
                arguments = raw_args
        else:
            arguments = {}
        if kind == "custom":
            value = arguments.get("input", "") if isinstance(arguments, dict) else arguments
            arguments = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        call = ToolCall(
            request_id=request_id,
            name=name,
            namespace=namespace,
            arguments=arguments,
            kind=kind,
            call_id=params.get("callId") if isinstance(params.get("callId"), str) else None,
            raw_name=raw_name,
            turn_id=self.turn_id,
        )
        with self._cond:
            if self._status in TERMINAL_TURN_STATES:
                return
            if not self._pending:
                self._tick_busy(self._clock())
            self._pending[request_id] = (call, self._clock() + self.tool_deadline_s)
            self._status = TURN_AWAITING_TOOLS
            self._last_tool_at = self._clock()
        self._emit(TurnEvent(type="tool_call", tool_call=call))


def asb_headers(settings, user_agent, originator, accept):
    names = settings.value("asb.headers")
    return {
        names["product_sku"]: settings.value("asb.product_sku"),
        names["originator"]: originator,
        "User-Agent": user_agent,
        "Content-Type": "application/json",
        "Accept": accept,
        "Accept-Encoding": "identity",
    }


def keeper_tables(user_agent: str) -> list[dict]:
    """Project the measured and optional replacement ASB contracts, without credentials."""
    current = wire.active()
    if current.error:
        raise wire.WireError(current.error)
    tables = []
    for settings in (current, wire.DEFAULT_WIRE):
        get = settings.value
        methods = get("asb.methods")
        generation = dict(
            base_url=get("asb.base_url"),
            prefix=get("asb.method_prefix"),
            read=methods["READ_ENVIRONMENT_SPEC"],
            resume=methods["RESUME_MANAGED_ENVIRONMENT"],
            headers=asb_headers(settings, user_agent, get("asb.originator"), "application/json"),
            account_header=get("asb.headers")["account_id"],
            fedramp_header=get("asb.headers")["fedramp"],
            end_path=["spec", *get("asb.lease_end_path").split(".")],
            running_phase=get("asb.lease_running_phase"),
            state_path=["spec", *get("asb.lease_state_path").split(".")],
        )
        if generation not in tables:
            tables.append(generation)
    return tables
