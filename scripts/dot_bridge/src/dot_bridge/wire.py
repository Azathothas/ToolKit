# SPDX-License-Identifier: 0BSD
"""Backend wire names behind one validated, versioned override file.

The defaults are the values measured against the live backends. An operator can override any of them
in `$CODEX_HOME/.dot_bridge/wire.json` (or the file named by DOT_BRIDGE_WIRE_FILE) when a backend
renames something, without a code change:

    {"version": 1, "asb": {"methods": {"FORK": "ThreadService/ForkThread"}}}

Rules:
- `version` is required and must equal WIRE_VERSION.
- Every key must be one this module knows (unknown keys refuse the whole file).
- Every value is validated by kind (URL host, RPC name, path placeholders, header token, ...).
- A file that fails any rule is ignored as a whole: the defaults stay active and the refusal is logged
  as a warning and shown by `doctor`. A partial file is never applied.
- Base URLs must stay on chatgpt.com / openai.com: the bearer token travels to them.

The asb, backend and ws modules read their tables through `table()`/`value()` (or the live views
`WireMap`/`WireSet`), so an override reaches every call site. The file is read once per path and
re-read when its size or mtime changes.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cache import remember
from .fileio import read_shared
from .errors import ValidationError
from .registry import process as bridge_env

log = logging.getLogger(__name__)

WIRE_VERSION = 1
WIRE_FILE = "wire.json"
ENV_WIRE_FILE = "DOT_BRIDGE_WIRE_FILE"
MAX_WIRE_BYTES = 256 * 1024

# --- value kinds ---------------------------------------------------------------------------------

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_./:-]{0,127}$")
_RPC_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,63}/[A-Za-z][A-Za-z0-9_]{0,63}$")
_PREFIX_RE = re.compile(r"^/[A-Za-z][A-Za-z0-9_.]{0,127}\.$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9_\-./{}:]{0,200}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_TEXT_RE = re.compile(r"^[\x20-\x7e]{1,64}$")
_EFFORT_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}$")
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
# The bearer token is sent to these hosts; an override may not leave them.
TRUSTED_HOST_SUFFIXES = (".chatgpt.com", ".openai.com")
TRUSTED_HOSTS = frozenset({"chatgpt.com", "openai.com"})


CONFIG_ID = re.compile(
    r"(?:asenvcfg_[A-Za-z0-9_-]{1,120}|"
    r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}~asenvcfg_[a-fA-F0-9]{32})"
)


def _check_config_id(value: Any) -> str | None:
    return None if isinstance(value, str) and CONFIG_ID.fullmatch(value) else "a cloud configuration ID"


def _check_name(value: Any) -> str | None:
    return None if isinstance(value, str) and _NAME_RE.match(value) else "a wire name ([A-Za-z][A-Za-z0-9_./:-]*)"


def _sharing_endpoint(value: str) -> bool:
    # This bridge never needs to publish a conversation, even under wire overrides.
    return bool(re.search(r"shar(?:e|ing)", urllib.parse.unquote(value), re.IGNORECASE))


def _check_rpc(value: Any) -> str | None:
    if isinstance(value, str) and _sharing_endpoint(value):
        return "a non-sharing RPC"
    return None if isinstance(value, str) and _RPC_RE.match(value) else "Service/Method"


def _check_prefix(value: Any) -> str | None:
    return None if isinstance(value, str) and _PREFIX_RE.match(value) else "a /package. prefix ending in '.'"


def _check_running_phase(value: Any) -> str | None:
    if value == "PHASE_DELETED":
        return "a running phase distinct from PHASE_DELETED"
    return _check_name(value)


def _check_field_path(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)*", value):
        return None
    return "a dot-separated field path inside spec"


def _check_header(value: Any) -> str | None:
    return None if isinstance(value, str) and _HEADER_RE.match(value) else "an HTTP header token"


def _check_text(value: Any) -> str | None:
    return None if isinstance(value, str) and _TEXT_RE.match(value) else "printable ASCII, 1-64 characters"


def _check_effort(value: Any) -> str | None:
    return None if isinstance(value, str) and _EFFORT_RE.match(value) else "a lowercase effort name"


def _check_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return "an https URL"
    parsed = urllib.parse.urlsplit(value)
    if _sharing_endpoint(parsed.path):
        return "a non-sharing API base"
    host = (parsed.hostname or "").lower()
    trusted = host in TRUSTED_HOSTS or any(host.endswith(s) for s in TRUSTED_HOST_SUFFIXES)
    if parsed.scheme != "https" or not trusted or parsed.query or parsed.fragment or parsed.username:
        return "an https URL on chatgpt.com or openai.com, without query or credentials"
    return None


def _check_window(value: Any) -> str | None:
    ok = value is None or (type(value) is int and 32_000 <= value <= 4_000_000)
    return None if ok else "null or an integer from 32000 to 4000000"


def _check_posix_dir(value: Any) -> str | None:
    ok = isinstance(value, str) and _PATH_RE.match(value) is not None and "{" not in value and ".." not in value
    return None if ok else "an absolute POSIX path without placeholders or '..'"


def _path_checker(default: str) -> Callable[[Any], str | None]:
    want = sorted(_PLACEHOLDER_RE.findall(default))

    def check(value: Any) -> str | None:
        if not isinstance(value, str) or not _PATH_RE.match(value):
            return "an absolute path"
        if _sharing_endpoint(value):
            return "a non-sharing endpoint"
        if sorted(_PLACEHOLDER_RE.findall(value)) != want:
            return f"a path with placeholders {want}"
        return None

    return check


# --- specs ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Spec:
    """One overridable entry.

    kind: scalar (replace), fixed (map with the default's keys only), open (map that may add keys;
    values from `choices`), extend (list unioned with the default), replace_list (list replacing it).
    """

    kind: str
    default: Any
    check: Callable[[Any], str | None] = _check_name
    choices: frozenset[str] = frozenset()
    per_key: Mapping[str, Callable[[Any], str | None]] = field(default_factory=dict)


ASB_METHOD_PREFIX = "/oaiproto.codex_app_server_backend."
ASB_METHODS: dict[str, str] = {
    "LIST_MODELS": "DiscoveryService/ListModels",
    "READ_RATE_LIMITS": "DiscoveryService/ReadAccountRateLimits",
    "PREWARM": "ThreadService/Prewarm",
    "RESUME": "ThreadService/Resume",
    "ATTACH": "ThreadService/Attach",
    "ADD_USER_MESSAGE": "ThreadService/AddUserMessage",
    "RESPOND_SERVER_REQUEST": "ThreadService/RespondServerRequest",
    "INTERRUPT_TURN": "ThreadService/InterruptTurn",
    "READ_THREAD": "ThreadService/ReadThread",
    "READ_ADMISSION_POLICY": "ThreadService/ReadThreadAdmissionPolicy",
    "LIST_THREADS": "ThreadService/ListThreads",
    "LIST_TURNS": "ThreadService/ListTurns",
    "LIST_ITEMS": "ThreadService/ListItems",
    "ARCHIVE_THREAD": "ThreadService/ArchiveThread",
    "FORK": "ThreadService/Fork",
    "UPDATE_CONFIG": "ThreadService/UpdateConfig",
    "UPDATE_THREAD_SETTINGS": "ThreadService/UpdateThreadSettings",
    "READ_ENVIRONMENT_SPEC": "EnvironmentService/ReadEnvironmentSpec",
    "RESUME_MANAGED_ENVIRONMENT": "EnvironmentService/ResumeManagedEnvironment",
    "EXECUTE_COMMAND": "EnvironmentService/ExecuteCommand",
    "READ_FILE": "EnvironmentService/ReadFile",
    "WRITE_FILE": "EnvironmentService/WriteFile",
    "READ_DIRECTORY": "EnvironmentService/ReadDirectory",
    "READ_ENVIRONMENT_STATUSES": "EnvironmentService/ReadEnvironmentStatuses",
    "READ_ENVIRONMENT_INFO": "EnvironmentService/ReadEnvironmentInfo",
    "GET_THREAD_EXECUTION_STATE": "ThreadService/GetThreadExecutionState",
}
# Attach notification key -> normalized driver handler. An override may add aliases for a renamed key.
NOTIFICATION_HANDLER_NAMES = frozenset(
    {
        "text_delta",
        "reasoning_delta",
        "item_completed",
        "item_started",
        "usage",
        "raw_item",
        "rerouted",
        "turn_started",
        "turn_completed",
        "error",
        "thread_gone",
    }
)
# AddUserMessage admission outcome -> what the driver does. started/queued/steered proceed (the latter
# two are reported); refused fails the turn at once with `admission_<outcome>`.
ADMISSION_CLASSES = frozenset({"started", "queued", "steered", "refused"})
TURN_STATUS_CLASSES = frozenset({"completed", "interrupted", "failed", "in_progress"})

_SPECS: dict[str, _Spec] = {
    "asb.base_url": _Spec("scalar", "https://codex-cloud-backend.chatgpt.com/grpc", _check_url),
    "asb.lease_end_path": _Spec("scalar", "leaseExpiresAt", _check_field_path),
    "asb.lease_running_phase": _Spec("scalar", "PHASE_RUNNING", _check_running_phase),
    "asb.lease_state_path": _Spec("scalar", "phase", _check_field_path),
    "asb.method_prefix": _Spec("scalar", ASB_METHOD_PREFIX, _check_prefix),
    "asb.methods": _Spec("fixed", ASB_METHODS, _check_rpc),
    "asb.originator": _Spec("scalar", "Codex Desktop", _check_text),
    "asb.headers": _Spec(
        "fixed",
        {
            "account_id": "ChatGPT-Account-Id",
            "product_sku": "X-OpenAI-Product-Sku",
            "originator": "originator",
            "fedramp": "X-OpenAI-Fedramp",
        },
        _check_header,
    ),
    "asb.product_sku": _Spec("scalar", "codex", _check_name),
    # Outbound enum strings, keyed by today's spelling; the value is what is sent.
    "asb.enums": _Spec(
        "fixed",
        {
            name: name
            for name in (
                "IMAGE_DETAIL_AUTO",
                "IMAGE_DETAIL_LOW",
                "IMAGE_DETAIL_HIGH",
                "IMAGE_DETAIL_ORIGINAL",
                "SANDBOX_MODE_READ_ONLY",
                "SANDBOX_MODE_DANGER_FULL_ACCESS",
                "ASK_FOR_APPROVAL_STRING_ON_REQUEST",
                "ASK_FOR_APPROVAL_STRING_NEVER",
                "REASONING_SUMMARY_STRING_AUTO",
                "REASONING_SUMMARY_STRING_CONCISE",
                "REASONING_SUMMARY_STRING_DETAILED",
                "REASONING_SUMMARY_STRING2_NONE",
                "ADD_USER_MESSAGE_REQUEST_MODE_STEER",
                "ADD_USER_MESSAGE_REQUEST_MODE_QUEUE",
                "ADD_USER_MESSAGE_REQUEST_MODE_START_IF_IDLE",
            )
        },
    ),
    "asb.media_fields": _Spec(
        "fixed",
        {
            "image": "image",
            "url": "url",
            "detail": "detail",
            "tool_image": "inputImage",
            "tool_url": "imageUrl",
            "generation": "imageGeneration",
            "generation_call": "imageGenerationCall",
        },
    ),
    "asb.add_user_message_fields": _Spec(
        "fixed",
        {
            "developer_instructions": "developerInstructions",
            "output_schema": "outputSchema",
            "config": "config",
            "environments": "environments",
            "summary": "summary",
            "mode": "mode",
            "turn_trigger": "turnTrigger",
            "turn_context": "turnContext",
            "approval_policy": "approvalPolicy",
            "sandbox_policy": "sandboxPolicy",
        },
    ),
    "asb.prewarm_label_fields": _Spec(
        "fixed",
        {
            "service_name": "serviceName",
            "product_metadata": "productMetadata",
            "client_metadata": "responsesapi_client_metadata",
        },
    ),
    "asb.notifications": _Spec(
        "open",
        {
            "itemAgentMessageDelta": "text_delta",
            "itemReasoningSummaryTextDelta": "reasoning_delta",
            "itemCompleted": "item_completed",
            "itemStarted": "item_started",
            "threadTokenUsageUpdated": "usage",
            "rawResponseItemCompleted": "raw_item",
            "modelRerouted": "rerouted",
            "turnStarted": "turn_started",
            "turnCompleted": "turn_completed",
            "error": "error",
            "threadArchived": "thread_gone",
            "threadClosed": "thread_gone",
            "threadDeleted": "thread_gone",
        },
        choices=NOTIFICATION_HANDLER_NAMES,
    ),
    "asb.ignored_notifications": _Spec(
        "extend",
        (
            "threadStatusChanged",
            # A managed container attached to the thread (measured 2026-12-14); its status is read
            # through EnvironmentService when it matters.
            "threadEnvironmentConnected",
            "turnModerationMetadata",
            "mcpServerStartupStatusUpdated",
            "serverRequestResolved",
            "itemReasoningSummaryPartAdded",
            "itemReasoningTextDelta",
            "itemCommandExecutionOutputDelta",
            "threadSettingsUpdated",
            "threadStarted",
            "threadNameUpdated",
            "accountRateLimitsUpdated",
            "turnDiffUpdated",
            "turnPlanUpdated",
            "itemPlanDelta",
            "warning",
            "configWarning",
            "deprecationNotice",
            "guardianWarning",
            "hookStarted",
            "hookCompleted",
            "modelVerification",
            "modelSafetyBufferingUpdated",
            "threadCompacted",
        ),
    ),
    "asb.server_requests": _Spec("open", {"itemToolCall": "tool_call"}, choices=frozenset({"tool_call"})),
    "asb.unsupported_server_requests": _Spec(
        "extend",
        (
            "itemCommandExecutionRequestApproval",
            "itemFileChangeRequestApproval",
            "itemToolRequestUserInput",
            "mcpServerElicitationRequest",
            "itemPermissionsRequestApproval",
            "accountChatgptAuthTokensRefresh",
            "attestationGenerate",
            "currentTimeRead",
            "applyPatchApproval",
            "execCommandApproval",
        ),
    ),
    "asb.admission_outcomes": _Spec(
        "open",
        {
            "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STARTED": "started",
            "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_QUEUED": "queued",
            "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STEERED": "steered",
            "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REJECTED": "refused",
            "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REFUSED": "refused",
            "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_DENIED": "refused",
        },
        choices=ADMISSION_CLASSES,
    ),
    "asb.turn_statuses": _Spec(
        "open",
        {
            "TURN_STATUS_COMPLETED": "completed",
            "COMPLETED": "completed",
            "TURN_STATUS_INTERRUPTED": "interrupted",
            "INTERRUPTED": "interrupted",
            "TURN_STATUS_CANCELLED": "interrupted",
            "CANCELLED": "interrupted",
            "TURN_STATUS_FAILED": "failed",
            "FAILED": "failed",
            "TURN_STATUS_IN_PROGRESS": "in_progress",
            "IN_PROGRESS": "in_progress",
            "TURN_STATUS_RUNNING": "in_progress",
            "RUNNING": "in_progress",
        },
        choices=TURN_STATUS_CLASSES,
    ),
    "backend.base_url": _Spec("scalar", "https://chatgpt.com/backend-api", _check_url),
    "backend.paths": _Spec(
        "fixed",
        {
            "dots": "/tbo",
            "primary_dot": "/tbo/primary",
            "dot": "/tbo/{dot}",
            "dot_room": "/tbo/{dot}/messaging-room",
            "dot_threads": "/tbo/{dot}/threads",
            "dot_by_thread": "/tbo/by-thread/{thread}",
            "dot_root_thread": "/tbo/{dot}/root-thread",
            "start_dot_thread": "/tbo/start_dot_thread/{dot}",
            "flora_executor": "/flora/cca/executor",
            "dot_computers": "/tbo/{dot}/computers",
            "dot_computer_action": "/tbo/{dot}/computers/{environment}/{action}",
            "dot_environment_status": "/tbo/{dot}/environment/status",
            "dot_environment_action": "/tbo/{dot}/environment/{action}",
            "dot_runtime_action": "/tbo/{dot}/runtime/{action}",
            "dot_automations": "/tbo/{dot}/automations",
            "dot_automation_action": "/tbo/{dot}/automations/{action}",
            "dot_activity_topics": "/tbo/{dot}/activity/topics",
            "dot_activity_items": "/tbo/{dot}/activity/topics/{topic}/items",
            # Account-wide plugin service (GitHub issue 55).
            "installed_plugins": "/ps/plugins/installed",
            "usage": "/wham/usage",
            "models": "/wham/models",
            "plan_limit_history": "/wham/usage/plan_limit_history",
            "daily_token_usage": "/wham/usage/daily-token-usage-breakdown",
            "daily_workspace_usage": "/wham/usage/daily-workspace-user-token-usage-breakdown",
            "reset_credits": "/wham/rate-limit-reset-credits",
            "thread_usage": "/wham/usage/thread_usage/query_v2",
            "accounts_check": "/accounts/check/v5",
        },
    ),
    "backend.room_paths": _Spec(
        "fixed",
        {
            "messages": "/messaging/rooms/{room}/messages",
            "live": "/messaging/rooms/{room}/live",
            "prepare": "/messaging/rooms/{room}/aeon/prepare",
            "ws_url": "/celsius/ws/user",
        },
    ),
    "backend.headers": _Spec("fixed", {"account_id": "ChatGPT-Account-Id"}, _check_header),
    "backend.room_headers": _Spec(
        "fixed",
        {
            "expected_account": "X-OpenAI-Expected-Account-Id",
            "client_version": "oai-client-version",
            "thread_route": "x-openai-thread-route",
        },
        _check_header,
    ),
    "backend.room_send_fields": _Spec(
        "fixed",
        {
            "content": "content",
            "text": "text",
            "attachments": "attachments",
            "request_id": "request_id",
            "idempotency_token": "idempotency_token",
            "timezone_offset_min": "timezone_offset_min",
            "reply_to": "reply_to",
            "reply_message_id": "message_id",
            "reply_target": "target",
        },
    ),
    "backend.room_message_fields": _Spec(
        "fixed",
        {
            "id": "id",
            "created_at": "created_at",
            "updated_at": "updated_at",
            "author": "account_user_id",
            "request_id": "request_id",
            "metadata": "message_metadata",
            "turn_trigger": "turn_trigger",
            "deleted_at": "deleted_at",
        },
    ),
    "backend.dot_fields": _Spec(
        "fixed",
        {
            "id": "id",
            "room": "messaging_room_id",
            "root_thread": "active_root_thread_id",
            "primary": "is_primary",
            "scope": "scope",
        },
    ),
    "ws.topics": _Spec("fixed", {"messaging": "calpico-chatgpt-messaging", "room_live_prefix": "calpico-room-live:"}),
    # Server event name -> the name this bridge handles (see ws.KNOWN_EVENTS).
    "ws.event_aliases": _Spec(
        "open",
        {},
        choices=frozenset(
            {
                "calpico-message-add",
                "calpico-message-update",
                "calpico-message-delete",
                "calpico-is-responding-heartbeat",
                "calpico-room-live",
                "calpico-room-live-state",
                "calpico-room-live-error",
                "calpico-room-read",
                "calpico-room-read-receipt",
            }
        ),
    ),
    "ws.live_fields": _Spec(
        "fixed",
        {
            "threads": "threads",
            "turn_id": "turn_id",
            "turn_status": "turn_status",
            "stream_state": "stream_state",
            "is_active": "is_active",
            "subscription_id": "subscription_id",
            "revision": "revision",
            "is_throttled": "is_throttled",
            "code": "code",
        },
    ),
    # Efforts accepted with no catalog row to decide (the catalog's own efforts are always accepted).
    "limits.extra_efforts": _Spec("extend", (), _check_effort),
    # Upper bound for a requested model_context_window when no catalog row states one.
    "limits.max_context_window": _Spec("scalar", None, _check_window),
    # Dot worker originators accepted as fork sources; empty keeps the built-in list.
    "worker.source_originators": _Spec("replace_list", (), _check_name),
    # Managed container environment config and its working directory (measured 2026-12-14).
    "cloud.managed_environment_config_id": _Spec("scalar", "asenvcfg_base", _check_config_id),
    "cloud.managed_cwd": _Spec("scalar", "/workspace", _check_posix_dir),
}
for _key, _spec in list(_SPECS.items()):
    if _key.endswith("paths"):
        per = {name: _path_checker(path) for name, path in _spec.default.items()}
        _SPECS[_key] = _Spec(_spec.kind, _spec.default, _spec.check, _spec.choices, per)


def spec_keys() -> list[str]:
    return sorted(_SPECS)


def default_value(key: str) -> Any:
    spec = _SPECS[key]
    return dict(spec.default) if isinstance(spec.default, dict) else spec.default


class WireError(ValueError):
    """The override file is not acceptable; the message names every problem found."""


def _merge(key: str, spec: _Spec, raw: Any, problems: list[str]) -> tuple[Any, list[str]]:
    """Validate one override and merge it onto the default. Returns (value, overridden dotted keys)."""
    changed: list[str] = []
    if spec.kind == "scalar":
        why = spec.check(raw)
        if why:
            problems.append(f"{key}: expected {why}")
            return spec.default, []
        return raw, ([key] if raw != spec.default else [])
    if spec.kind in ("fixed", "open"):
        if not isinstance(raw, dict):
            problems.append(f"{key}: expected an object")
            return dict(spec.default), []
        merged = dict(spec.default)
        for name, value in raw.items():
            path = f"{key}.{name}"
            if spec.kind == "fixed" and name not in spec.default:
                problems.append(f"{path}: unknown key")
                continue
            if spec.kind == "open":
                if _check_name(name):
                    problems.append(f"{path}: the key is not a wire name")
                    continue
                if value not in spec.choices:
                    problems.append(f"{path}: expected one of {sorted(spec.choices)}")
                    continue
            else:
                why = spec.per_key.get(name, spec.check)(value)
                if why:
                    problems.append(f"{path}: expected {why}")
                    continue
            if merged.get(name) != value:
                changed.append(path)
            merged[name] = value
        return merged, changed
    if not isinstance(raw, list):
        problems.append(f"{key}: expected a list")
        return tuple(spec.default), []
    bad = [v for v in raw if spec.check(v)]
    if bad:
        problems.append(f"{key}: expected {spec.check(bad[0])}")
        return tuple(spec.default), []
    if spec.kind == "replace_list":
        return tuple(dict.fromkeys(raw)), ([key] if raw else [])
    added = [v for v in raw if v not in spec.default]
    return tuple(dict.fromkeys([*spec.default, *raw])), ([key] if added else [])


def parse_wire(data: Any) -> tuple[dict[str, Any], list[str]]:
    """Validate an override document. Returns (values by dotted key, overridden keys); raises WireError."""
    if not isinstance(data, dict):
        raise WireError("wire.json must hold a JSON object.")
    problems: list[str] = []
    if data.get("version") != WIRE_VERSION:
        problems.append(f"version: expected {WIRE_VERSION}")
    values = {key: default_value(key) for key in _SPECS}
    changed: list[str] = []
    for section, body in data.items():
        if section == "version":
            continue
        if section not in _sections():
            problems.append(f"{section}: unknown section")
            continue
        if not isinstance(body, dict):
            problems.append(f"{section}: expected an object")
            continue
        for name, raw in body.items():
            key = f"{section}.{name}"
            spec = _SPECS.get(key)
            if spec is None:
                problems.append(f"{key}: unknown key")
                continue
            values[key], keys = _merge(key, spec, raw, problems)
            changed.extend(keys)
    if problems:
        raise WireError("; ".join(problems[:20]))
    return values, sorted(changed)


def _sections() -> set[str]:
    return {key.split(".", 1)[0] for key in _SPECS}


@dataclass(frozen=True)
class Wire:
    """The active wire values. `error` is set when an override file was refused (defaults in force)."""

    values: Mapping[str, Any]
    overrides: tuple[str, ...] = ()
    path: str | None = None
    error: str | None = None

    def value(self, key: str) -> Any:
        return self.values[key]

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path, "overrides": list(self.overrides), "active": bool(self.overrides)}
        if self.error:
            out["error"] = self.error
        return out


DEFAULT_WIRE = Wire({key: default_value(key) for key in _SPECS})


def load_wire(path: Path) -> Wire:
    """Load and validate `path`. Never raises: a missing file is the defaults, a bad one is refused loudly."""
    shown = str(path)
    try:
        if path.stat().st_size > MAX_WIRE_BYTES:
            raise WireError(f"wire.json is larger than {MAX_WIRE_BYTES} bytes.")
        data = json.loads(read_shared(path, encoding="utf-8-sig"))
        values, changed = parse_wire(data)
    except FileNotFoundError:
        return Wire(DEFAULT_WIRE.values, path=shown)
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, WireError) else f"{type(exc).__name__}: unreadable or not JSON"
        log.warning("wire overrides REFUSED, using the measured defaults (%s): %s", shown, reason)
        return Wire(DEFAULT_WIRE.values, path=shown, error=reason)
    if changed:
        log.warning("wire overrides active from %s: %s", shown, ", ".join(changed))
    return Wire(values, tuple(changed), shown)


# The file is stat()ed at most this often; table lookups between checks cost one dict read.
WIRE_RECHECK_S = 2.0
PROFILE_WIRE_TIMEOUT_S = 5.0
_lock = threading.Lock()
_bound_home: Path | None = None
_shared_wire: Wire | None = None
# path -> (file stamp, monotonic time of the last stat, wire)
_cache: dict[str, tuple[tuple[int, int] | None, float, Wire]] = {}


def bind_home(home: Path) -> None:
    """Make `home` the process's wire home (the CLI calls this once it resolved the profile)."""
    global _bound_home
    with _lock:
        _bound_home = Path(home)


@contextmanager
def shared_profile_wire(homes: Iterable[Path]) -> Iterator[None]:
    """Pin one agreed wire for the stdio process, including its background threads."""
    global _shared_wire
    explicit = bridge_env.get(ENV_WIRE_FILE)
    paths = [Path(explicit).expanduser()] if explicit else [home / ".dot_bridge" / WIRE_FILE for home in homes]
    verified = Future()

    def read_settings():
        try:
            verified.set_result(_common_settings(paths))
        except Exception as exc:
            verified.set_exception(exc)

    # A stalled filesystem must not hang the stdio handshake or process exit.
    threading.Thread(target=read_settings, daemon=True).start()
    try:
        common = verified.result(timeout=PROFILE_WIRE_TIMEOUT_S)
    except TimeoutError:
        raise ValidationError("Timed out checking profile wire settings. Check the selected homes and retry.") from None
    with _lock:
        previous = _shared_wire
        _shared_wire = Wire(common.values, common.overrides)
    try:
        yield
    finally:
        with _lock:
            _shared_wire = previous


def _common_settings(paths: list[Path]) -> Wire:
    common = None
    for path in paths:
        candidate = load_wire(path)
        if candidate.error:
            raise ValidationError("Check the wire settings before starting the combined MCP server.")
        if common is None:
            common = candidate
        elif candidate.values != common.values or candidate.overrides != common.overrides:
            raise ValidationError(
                "Selected profiles have different wire settings. Use separate MCP entries or configure one shared wire file."
            )
    assert common is not None
    return common


def wire_path() -> Path:
    explicit = bridge_env.get(ENV_WIRE_FILE)
    if explicit:
        return Path(explicit).expanduser()
    home = _bound_home
    if home is None:
        env_home = bridge_env.get("CODEX_HOME")
        home = Path(env_home).expanduser() if env_home else Path.home() / ".codex"
    return home / ".dot_bridge" / WIRE_FILE


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def active() -> Wire:
    """The process's wire. The file is re-read only when its mtime or size changed (checked at most
    every WIRE_RECHECK_S seconds)."""
    if _shared_wire is not None:
        return _shared_wire
    path = wire_path()
    key = str(path)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[1] < WIRE_RECHECK_S:
            return hit[2]
    stamp = _stamp(path)
    if hit is not None and hit[0] == stamp:
        with _lock:
            remember(_cache, key, (stamp, now, hit[2]))
        return hit[2]
    loaded = load_wire(path) if stamp is not None else Wire(DEFAULT_WIRE.values, path=key)
    with _lock:
        remember(_cache, key, (stamp, now, loaded))
    return loaded


def reload() -> Wire:
    """Forget every cached file and load the active one now (doctor, tests)."""
    with _lock:
        _cache.clear()
    return active()


def value(key: str) -> Any:
    return active().values[key]


def table(key: str) -> Mapping[str, Any]:
    return active().values[key]


class WireMap(Mapping[str, Any]):
    """A live read-only view of one wire table, optionally transformed per value."""

    def __init__(self, key: str, transform: Callable[[Any], Any] | None = None) -> None:
        self._key = key
        self._transform = transform

    def _data(self) -> Mapping[str, Any]:
        data = table(self._key)
        if self._transform is None:
            return data
        return {k: self._transform(v) for k, v in data.items()}

    def __getitem__(self, name: str) -> Any:
        raw = table(self._key)[name]
        return raw if self._transform is None else self._transform(raw)

    def __iter__(self) -> Iterator[str]:
        return iter(table(self._key))

    def __len__(self) -> int:
        return len(table(self._key))

    def __repr__(self) -> str:
        return f"WireMap({self._key!r}, {dict(self._data())!r})"


def _full_method(name: str) -> str:
    return str(value("asb.method_prefix")) + name


# Logical RPC name -> full method path, read through wire.json (`asb.method_prefix`, `asb.methods`).
RPC_METHODS: WireMap = WireMap("asb.methods", _full_method)


class WireSet(Set[str]):
    """A live read-only view of one wire list (or of a map's keys)."""

    def __init__(self, key: str) -> None:
        self._key = key

    def _data(self) -> Any:
        return table(self._key)

    def __contains__(self, item: object) -> bool:
        return item in self._data()

    def __iter__(self) -> Iterator[str]:
        return iter(self._data())

    def __len__(self) -> int:
        return len(self._data())

    def __repr__(self) -> str:
        return f"WireSet({self._key!r})"
