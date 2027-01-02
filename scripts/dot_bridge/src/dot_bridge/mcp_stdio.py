# SPDX-License-Identifier: 0BSD
"""MCP JSON-RPC dispatcher and production UTF-8 stdio server (`dot_bridge mcp`).

One shared McpDispatcher powers both stdio (`dot_bridge mcp`) and Streamable-HTTP
(`/mcp` in `dot_bridge serve`). Supports MCP protocol versions 2025-06-18 and
2026-07-28, structuredContent + text, tool annotations, progress notifications,
notifications/cancelled cascade abort, and server-side security boundaries for
file access, destructive tools, and sandbox overrides.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Any

from filelock import Timeout

from . import __version__, agent_spec, lock_holder
from . import env_access as _env_limits
from .agent_spec import is_worker_tool
from .agents import INLINE_FILE, NAME, AgentTeam, batch_name, wait_delivery
from .agents import specs as agent_specs
from .analytics import (
    AnalyticsLedger,
    QuotaInspector,
    attach_usage_sources,
    component_error,
    discover_unified_models,
    quota_fields,
    record_refusal,
)
from .arguments import TASK, WINDOW, check
from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_SANDBOX_MODE, AsbClient, _validate_context_window
from .auth import AuthManager
from .backend import DEFAULT_MAX_DOWNLOAD_BYTES, DotsBackendClient, dot_display_label
from .catalog import cached_models
from .delegate import DEFAULT_DELEGATE_TIMEOUT, DelegationManager
from .dots_workers import retry_seconds
from .errors import (
    UPSTREAM_GENERIC_CODES,
    BridgeError,
    ValidationError,
    WorkspaceOfflineError,
    classify_upstream,
    redact_text,
    upstream_status,
)
from .exec_recorder import default_exec_log_dir
from .exec_store import (
    find_and_kill_dot_processes,
    get_agent_activity,
    get_command_output,
    summarize_agents,
)
from .mcp_message import drop_output, refusal, valid_id
from .profiles import ProfileContext
from .redaction import protect_tool, tool_error
from .registry import failure_for
from .registry import process as bridge_env
from .sessions import (
    DEFAULT_PROJECT_TIMEOUT,
    MAX_PROJECT_TIMEOUT,
    WORKSPACE_MODES,
    ProjectSessionManager,
    parse_context_window_arg,
)
from .team_report import team_report
from .wait_any import wait_any
from .workspace_path import checked_path
from .ws import DotsWsClient, wait_for_dot_reply

SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
MAX_RESULT_CHARS = 100_000
STDIO_WORKERS = 16
STDIO_WAIT_WORKERS = 8

DESTRUCTIVE_GATED_TOOLS = frozenset(
    {
        "dot_elicitation_respond",
        "dot_computer_action",
        "dot_cloud_computer_action",
        "dot_automation_action",
        "dot_project_reset",
        "dot_project_archive",
        "dot_exec_kill",
        "dot_delegate_cancel",
        "env_start",
        "env_stop",
        "env_exec",
        "env_write",
        # R2: tool set compute and env_* parity (mcp_compute.DESTRUCTIVE).
        "compute_up",
        "compute_replace",
        "compute_clone",
        "compute_exec",
        "compute_job",
        "compute_push",
        "compute_pull",
        "compute_away",
        "compute_extend",
        "compute_down",
        "compute_checkpoint",
        "compute_reap",
        "env_push",
        "env_pull",
    }
)
# They move files of the computer that runs the server, and only below one folder of it.
FILE_TOOLS = frozenset({"dot_upload_file", "dot_download_file", "compute_push", "compute_pull", "env_push", "env_pull"})


def files_off(http: bool) -> str:
    """The option that decides. Over stdio the folder is the working directory unless they are disabled."""
    return "no --allowed-file-root" if http else "--disable-file-tools"


# worker_close and worker_send(interrupt) act only on the caller's own workers (ownership is enforced), so a
# remote client can always clean up after itself; they are not gated.

# dot_cloud_computer_status values that mean the Dot's own workspace must be woken before env_* can use it.
DOT_WORKSPACE_OFFLINE = frozenset({"offline", "asleep", "sleeping", "stopped", "paused", "disconnected"})

SERVER_INSTRUCTIONS = (
    "dot_delegate and dot_project_run use the Dot room and Dot credits by default. "
    "Subagent mode spends Codex credits and requires --allow-codex-credits. "
    "Codex credits are never a fallback. Each subagent handles one request. "
    "Use dot_delegate with wait=false for background work. Poll dot_delegate_wait_any. "
    "Read dot_delegate_status for details. Use dot_delegate_cancel to stop work."
)

DOT_PROP = {"type": "string", "description": "Dot display name or id. Defaults to the primary Dot."}
PROFILE_PROP = {
    "type": "string",
    "description": "Optional cg_profile name (only allowed when server started with --allow-cross-profile).",
}


PLANE_PROP = {
    "type": "string",
    "enum": ["room", "subagent"],
    "default": "room",
    "description": "room uses Dot credits by default. subagent requires Codex credit opt-in.",
}

WORKSPACE_PROP = {
    "type": "string",
    "enum": list(WORKSPACE_MODES),
    "default": "off",
    "description": (
        "Local callbacks require ephemeral subagent turns with fallback and cross-profile access off. "
        "Fanout uses one mode for all tasks, each requiring ephemeral=true."
    ),
}


def _check_agent_fields(tool, args):
    """Give corrective messages before the generic schema check loses the constraint."""
    for option, minimum in (("root_index", 0), ("cursor", 0), ("turn", 1)):
        value = args.get(option)
        if type(value) is int and value < minimum:
            raise ValidationError(f"{option} must be an integer of at least {minimum}. Call {tool} with a valid index.")
    files = args.get("files")
    if isinstance(files, list) and len(files) > agent_spec.MAX_INPUT_FILES:
        raise ValidationError(f"Got {len(files)} files. Send at most {agent_spec.MAX_INPUT_FILES} files per call.")
    items = [("arguments", args)]
    assignments = args.get("assignments")
    if tool in ("worker_send", "worker_spawn"):
        for option in ("timeout_s", "queue_timeout_s"):
            value = args.get(option, 1)
            if type(value) not in (int, float) or not 1 <= value <= agent_spec.SPAWN_TIMEOUT_MAX_S:
                raise ValidationError(
                    f"{option} must be 1 to {agent_spec.SPAWN_TIMEOUT_MAX_S} seconds. Call {tool} with a valid value."
                )
    if isinstance(assignments, list):
        if not 1 <= len(assignments) <= agent_spec.MAX_ASSIGNMENTS:
            raise ValidationError(
                f"Provide 1 to {agent_spec.MAX_ASSIGNMENTS} assignments. Split larger groups across spawns."
            )
        items.extend((f"assignments[{i}]", a) for i, a in enumerate(assignments) if isinstance(a, dict))
    names = args.get("names")
    if isinstance(names, list) and len(names) <= 32:
        items.extend((f"names[{i}]", {"name": n}) for i, n in enumerate(names))
    for location, item in items:
        if "name" in item and (not isinstance(item["name"], str) or not re.fullmatch(NAME["pattern"], item["name"])):
            raise ValidationError(
                f"Invalid worker name in {location}. Use 1-64 ASCII letters, digits, dots, underscores or hyphens. "
                "Start with a letter or digit, for example worker-1."
            )
        for key in ("prompt", "message"):
            if key in item and isinstance(item[key], str) and not item[key].strip():
                raise ValidationError(f"{location}.{key} must contain non-blank text. Describe the task.")
        if tool == "worker_spawn" and args.get("backend", agent_spec.DEFAULT_BACKEND) == "dots":
            window = item.get("context_window", "default")
            minimum = agent_spec.DOTS_CONTEXT_WINDOW_MIN
            if window != "default" and type(window) is not int:
                raise ValidationError(
                    f"{location}.context_window requires an integer of at least {minimum} tokens or 'default'. "
                    "Call worker_spawn with a valid window."
                )


def _spawn_machine_assignments(team, args, ctx):
    """Start independent named workers using the same checks and receipts as individual spawns."""
    from . import machine_workers

    shared = args.copy()
    assignments = shared.pop("assignments")
    if any(key in shared for key in ("name", "workdir", "expected_generation_id")):
        raise ValidationError("Give each machine assignment its own name. Omit the batch name, workdir and generation.")
    names = [item["name"] for item in assignments]
    if len(set(names)) != len(names):
        raise ValidationError("Give every assignment a different worker name.")
    common_prompt = shared.pop("prompt", "")
    calls = []
    workers = machine_workers.MachineWorkers.of(team)
    for item in assignments:
        call = shared | item
        if common_prompt:
            call["prompt"] = common_prompt + "\n\n" + item["prompt"]
        workers._check_spawn(call)
        calls.append(call)

    def spawn(call):
        try:
            return machine_workers.call(team, "spawn", call, ctx)
        except BridgeError as exc:
            return {"name": call["name"], **tool_error("worker_spawn", exc, http=ctx.http_client is not None)}

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(copy_context().run, spawn, call) for call in calls]
        receipts = [future.result() for future in futures]
    started = [part["name"] for part in receipts if "code" not in part]
    out = dict(environment="machine", workers=receipts)
    if started:
        out["next_call"] = dict(tool="worker_wait", arguments=dict(names=started))
    if not started:
        first = receipts[0]
        out.update({key: first[key] for key in ("code", "error_code")})
        out.update(status="failed", error=f"All submissions failed. {first['name']}: {first['error']}")
    elif len(started) < len(calls):
        out.update(status="partial_failure", error="See the submission receipt for each worker.")
    return out


def _delegate_wait_any(
    manager: DelegationManager,
    args: dict[str, Any],
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    ids = args.get("ids")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 32
        or any(not isinstance(item, str) or not item.strip() for item in ids)
    ):
        raise ValidationError("ids must contain 1 to 32 nonempty strings")
    timeout = args.get("timeout", 0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 <= timeout <= 120:
        raise ValidationError("timeout must be a number between 0 and 120")

    stop = cancel_event if cancel_event is not None else threading.Event()
    deadline = time.monotonic() + timeout
    while True:
        if stop.is_set():
            raise CancelledError()
        ready, remaining = wait_any(manager, ids, timeout=0.0)
        budget = deadline - time.monotonic()
        if ready is not None or budget <= 0:
            break
        if stop.wait(min(0.1, budget)):
            raise CancelledError()

    records = [ready] if ready is not None else []
    for worker_id in remaining:
        if stop.is_set():
            raise CancelledError()
        records.append(manager.status(worker_id, wait=False))
    if stop.is_set():
        raise CancelledError()
    return {
        "ready": ready,
        "remaining": list(remaining),
        "report": team_report(records),
    }


def _workspace_options(args: dict[str, Any], ctx: CallContext, allowed_root: Path | None) -> tuple[Path | None, str]:
    mode = args.get("workspace", "off")
    if mode == "off":
        return None, "off"
    if mode not in WORKSPACE_MODES:
        raise ValidationError("workspace must be 'off', 'read' or 'write'.")
    if args.get("profile") or args.get("allow_cross_profile"):
        raise ValidationError("Workspace access disallows profile overrides and cross-profile access.")
    base = Path(bridge_env.get("DOT_BRIDGE_WORKSPACE_ROOT", ""))
    if not base.is_absolute():
        raise ValidationError("DOT_BRIDGE_WORKSPACE_ROOT must be set to an absolute path.")
    if ctx.http_client is not None:
        from .sessions import validate_project_id
        from .workspace_path import checked_path

        if mode != "read" or allowed_root is None:
            raise ValidationError("HTTP workspace access requires read mode and --allowed-file-root.")
        try:
            for task in args.get("tasks", [args]):
                pid = validate_project_id(task["project_id"])
                project = checked_path(base, pid, directory=True)
                project.relative_to(allowed_root)
        except (KeyError, TypeError, OSError, ValueError) as exc:
            raise ValidationError("Each project must be inside the allowed file root.") from exc
    return base, mode


def _as_int(
    value: Any, name: str, *, default: int | None = None, minimum: int | None = None, maximum: int | None = None
) -> int:
    if value is None:
        if default is not None:
            return default
        raise ValidationError(f"{name} must be an integer.")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer.")
    if minimum is not None and value < minimum:
        raise ValidationError(f"{name} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise ValidationError(f"{name} must be <= {maximum}.")
    return value


def _as_float(
    value: Any,
    name: str,
    *,
    default: float | None = None,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if value is None:
        if default is not None:
            return default
        raise ValidationError(f"{name} must be a number.")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be a number.")
    fval = float(value)
    if fval != fval:
        raise ValidationError(f"{name} must be a finite number.")
    if minimum is not None and fval < minimum:
        raise ValidationError(f"{name} must be >= {minimum}.")
    if maximum is not None and fval > maximum:
        raise ValidationError(f"{name} must be <= {maximum}.")
    return fval


def _as_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be a JSON object.")
    return dict(value)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    properties: dict[str, Any]
    required: tuple[str, ...]
    annotations: dict[str, bool]
    handler: Callable[[dict[str, Any], CallContext], Any]


@dataclass
class CallContext:
    request_id: str | None
    progress_token: str | int | float | None
    cancel_event: threading.Event
    emit_progress: Callable[[float, float | None, str], None]
    profile_ctx: ProfileContext
    # Only stdio has no HTTP identity. Anonymous HTTP clients still use HTTP file policy.
    http_client: tuple[str, str] | None = None
    scope: str = ""
    received_at: float | None = None
    routed_profile: str | None = None
    profile_reason: str | None = None


@dataclass
class _ToolRequest:
    key: str
    workers: set[tuple[str, str]]
    received_at: float = field(default_factory=time.monotonic)
    cancel: threading.Event = field(default_factory=threading.Event)


def client_identity(info: Any) -> tuple[str, str]:
    """Bound untrusted MCP labels before retaining them in sessions and worker records."""

    def label(key: str, size: int) -> str:
        value = info.get(key) if isinstance(info, dict) else None
        return " ".join(redact_text(value).split())[:size] if isinstance(value, str) else ""

    return label("name", 80) or "unknown", label("version", 48)


@dataclass
class _ProfileClients:
    backend: DotsBackendClient
    asb: AsbClient
    ws: DotsWsClient
    delegates: DelegationManager
    profile_name: str = "default"
    ledger: AnalyticsLedger | None = None
    quota: QuotaInspector | None = None
    sessions: ProjectSessionManager | None = None

    def __post_init__(self) -> None:
        if self.ledger is None:
            self.ledger = AnalyticsLedger(self.backend.auth.codex_home)
        if self.quota is None:
            self.quota = QuotaInspector(self.backend, self.asb, self.ledger)
        if self.sessions is None:
            self.sessions = ProjectSessionManager(
                self.backend,
                self.asb,
                profile_name=self.profile_name,
                ws_client=self.ws,
                ledger=self.ledger,
                quota=self.quota,
            )


def advertisements(specs, *, http: bool, workspace: bool, remote_files: bool, supervise: bool) -> dict[str, Any]:
    """Build the wire listing without opening a profile or running a handler."""
    tools = []
    for spec in specs:
        if spec.name == "dot_supervise" and not supervise:
            continue
        description = spec.description
        if not workspace and spec.name in FILE_TOOLS:
            description = f"Disabled ({files_off(http)})."
        properties = spec.properties
        if http and spec.name in ("worker_spawn", "dot_project_run", "dot_project_fanout"):
            properties = dict(properties)
            if not workspace:
                properties.pop("workspace_root", None)
                properties["workspace"] = {
                    "type": "string",
                    "enum": ["off"],
                    "description": "Workspace off. Inline files OK."
                    if spec.name == "worker_spawn"
                    else "Workspace off.",
                }
            else:
                properties["workspace"] = {
                    **properties["workspace"],
                    "enum": ["off", "read"],
                    "description": (
                        "--allowed-file-root"
                        if spec.name == "worker_spawn"
                        else "Read project under --allowed-file-root with an ephemeral Codex subagent, "
                        "no fallback or cross-profile access."
                    ),
                }
        if remote_files and spec.name == "worker_result":
            description = agent_spec.REMOTE_RESULT_DESCRIPTION
        if remote_files and spec.name in ("worker_spawn", "worker_send"):
            properties = {
                **properties,
                "files": {
                    **properties["files"],
                    "items": INLINE_FILE,
                    "description": "Inline only.",
                },
            }
        if spec.name == "worker_spawn":
            if http and workspace:
                properties["workspace"].pop("default", None)
            # Use the same transport-specific schema without advertising it twice.
            batch = properties["assignments"]
            item = batch["items"]
            fields = {
                **item["properties"],
                "files": {"$ref": "#/properties/files"},
                "name": {"$ref": "#/properties/name"},
            }
            if "default" not in properties["ephemeral"]:
                # The mixed-backend listing also explains the conditional thread default.
                fields["context_window"] = {"$ref": "#/properties/context_window"}
            properties = {**properties, "assignments": {**batch, "items": {**item, "properties": fields}}}
        if is_worker_tool(spec.name):
            # Omit repeated type and nonempty-string hints
            # from discovery only. Dispatch still validates the full schemas.
            def compact(field, new=spec.name == "worker_spawn"):
                # A bound of 0 or 1 says nothing about a count or an index, and 32 files are rarely reached.
                bound = {
                    "minimum": (0, 1),
                    "minItems": (1,),
                    "minLength": (1,),
                    "maxItems": (agent_spec.MAX_INPUT_FILES,),
                }
                field = {k: v for k, v in field.items() if v not in bound.get(k, ())}
                if field == NAME and not new:
                    return {"type": "string"}
                if field == NAME:
                    # In the regular expressions of JSON Schema, \w is exactly A-Za-z0-9_.
                    return {**field, "pattern": field["pattern"].replace("A-Za-z0-9._-", r"\w.-")}
                if field == INLINE_FILE:
                    # Every part but resource is text. The bytes say more in the descriptions.
                    return {
                        "type": "object",
                        "properties": {k: {} if k != "resource" else v for k, v in field["properties"].items()},
                    }
                if "anyOf" in field:
                    return {**field, "anyOf": [compact(one) for one in field["anyOf"]]}
                if field == {"type": "string", "minLength": 1}:
                    return {"type": "string"}
                if field.get("type") == "string" and field.get("enum"):
                    return {k: v for k, v in field.items() if k != "type"}
                if "items" in field:
                    return {**field, "items": compact(field["items"])}
                if "properties" in field:
                    return {**field, "properties": {k: compact(v) for k, v in field["properties"].items()}}
                return field

            full = properties
            properties = {name: compact(field) for name, field in properties.items()}
            if spec.name == "worker_wait":  # An empty list waits for nothing, and nobody guesses the end.
                properties["names"].update({k: full["names"][k] for k in ("minItems", "maxItems")})
        tools.append(
            {
                "name": spec.name,
                "description": description,
                "inputSchema": {
                    "type": "object",
                    "properties": properties,
                    # An empty list says nothing; omitting it keeps tools/list inside its 8 KiB budget.
                    **({"required": list(spec.required)} if spec.required else {}),
                    "additionalProperties": False,
                },
                "annotations": {
                    **spec.annotations,
                    **(
                        {"openWorldHint": False}
                        if spec.name.startswith("dot_exec_")
                        or spec.name
                        in (
                            "dot_project_list",
                            "dot_project_status",
                            "dot_delegate_status",
                            "dot_delegate_wait_any",
                        )
                        else {}
                    ),
                },
            }
        )
    return {"tools": tools}


@dataclass
class _EnvironmentLease:
    worker: str
    manager: Any
    owner: str

    def close(self):
        try:
            self.manager.stop(self.worker, owner=self.owner, session_close=True)
        except (BridgeError, OSError):
            # Environments journals unresolved cleanup for doctor / env gc.
            pass
        finally:
            self.manager.release_owner()


class McpDispatcher:
    """Shared MCP JSON-RPC dispatcher for stdio and Streamable-HTTP transports."""

    def __init__(
        self,
        profile_ctx: ProfileContext,
        *,
        profiles: dict[str, ProfileContext] | None = None,
        allow_direct_refresh: bool = False,
        base_url: str | None = None,
        asb_url: str | None = None,
        allowed_file_root: Path | None = None,
        stdio_supervise: bool = False,
        enable_destructive_tools: bool = True,
        allow_danger_sandbox: bool = False,
        tool_set: str = "workers",
        max_wait_seconds: int = agent_spec.DEFAULT_WAIT_S,
        max_result_chars: int = 6000,
        allow_workspace_write: bool = False,
        client_factory: Callable[[ProfileContext], _ProfileClients] | None = None,
        allow_codex_credits: bool = False,
        result_root: Path | None = None,
        default_effort: str | None = None,
        default_model: str | None = None,
        codex_default_effort: str | None = None,
        fork_seed: str | None = None,
    ) -> None:
        for option, value, most in (
            ("--max-wait-seconds", max_wait_seconds, agent_spec.WAIT_CAP_LIMIT_S),
            ("--max-result-chars", max_result_chars, MAX_RESULT_CHARS),
        ):
            if not 1 <= value <= most:
                raise ValidationError(f"{option} must be from 1 to {most}, not {value}.")
        route_context = profile_ctx
        self.profiles = profiles or {}
        self._max_wait = min(max_wait_seconds, agent_spec.DEFAULT_WAIT_S)
        self._init_params = {}
        self._client_roots = None
        if self.profiles:
            profile_ctx = next(iter(self.profiles.values()))
            self._profile_locks = {p.codex_home: threading.RLock() for p in self.profiles.values()}
        self.team = None
        self._team_lock = threading.Lock()
        self._standalone: dict[str | tuple[Path, str], _EnvironmentLease] = {}
        self._stdio_owner = "stdio-" + secrets.token_hex(16)
        self._http_teams: dict[tuple[Path, bool, str], AgentTeam] = {}
        self._http_diagnostics: dict[tuple[Path, bool, str], AgentTeam] = {}
        self._closed = False
        self.tool_set = tool_set
        # Server-level opt-in for Codex credits (credits.py): worker_spawn backend=codex, dot_delegate
        # mode=subagent and project plane=subagent. Never a per-call argument.
        self.allow_codex_credits = bool(allow_codex_credits)
        if tool_set in ("workers", "full"):
            self._team_options = dict(
                max_wait=max_wait_seconds,
                tool_set=tool_set,
                max_chars=max_result_chars,
                allow_write=allow_workspace_write,
                allow_codex_credits=allow_codex_credits,
                result_root=result_root,
                default_effort=default_effort,
                default_model=default_model,
                codex_default_effort=codex_default_effort,
                fork_seed=fork_seed,
            )
            if not self.profiles:
                self.team = AgentTeam(
                    profile_ctx.codex_home, lambda: self._get_clients(profile_ctx), **self._team_options
                )
        self.profile_ctx = profile_ctx
        self.allow_direct_refresh = allow_direct_refresh
        self.base_url = base_url
        self.asb_url = asb_url
        self.allowed_file_root = allowed_file_root.expanduser().resolve() if allowed_file_root is not None else None
        self.stdio_supervise = stdio_supervise
        self._supervise_root = self.allowed_file_root if stdio_supervise else None
        self.enable_destructive_tools = enable_destructive_tools
        self.allow_danger_sandbox = allow_danger_sandbox
        self._client_factory = client_factory
        self._clients_lock = threading.Lock()
        self._clients_by_home: dict[str, _ProfileClients] = {}
        self._inflight_lock = threading.Condition()
        self._inflight: dict[str, threading.Event] = {}
        self._worker_queues: dict[tuple[str, str], list[str]] = {}
        self._batch_spawns: dict[str, tuple[tuple[str, str], set[tuple[str, str]]]] = {}
        self._tools: dict[str, ToolSpec] = self._build_tools()
        if self.profiles:
            from .mcp_profiles import ProfileRouter

            self.router = ProfileRouter(self.profiles, self._agent_team, self._max_wait, route_context)
            self._tools = self.router.tools(self._tools)

    def cancel_all_inflight(self) -> None:
        with self._inflight_lock:
            for event in self._inflight.values():
                event.set()
            self._inflight_lock.notify_all()
        with self._clients_lock:
            bundles = list(self._clients_by_home.values())
        for bundle in bundles:
            if self.tool_set == "full":
                bundle.delegates.drain()
            bundle.delegates.cancel_all()

    def _agent_team(self, ctx: CallContext, *, inspect_only: bool = False) -> AgentTeam:
        if not self.profiles and ctx.http_client is None:
            assert self.team is not None
            return self.team
        profile = ctx.profile_ctx
        key = (profile.codex_home, profile.allow_cross_profile, ctx.scope)
        if self.profiles and ctx.http_client is None:
            return self._local_team(profile, key)
        try:
            parts = json.loads(ctx.scope)
            principal, _ = parts
            if not isinstance(principal, str) or not principal or not isinstance(parts, list):
                raise ValueError
        except (ValueError, TypeError):
            principal = ctx.scope or secrets.token_hex(16)
        diagnostics_key = (profile.codex_home, profile.allow_cross_profile, principal)
        with self._team_lock:
            if self._closed:
                raise BridgeError("Dispatcher closed.", code="closed")
            team = self._http_teams.get(key)
            if team is None and inspect_only:
                team = self._http_diagnostics.get(diagnostics_key)
            if team is None:
                options = {**self._team_options, "result_root": self.team.result_root}
                team = AgentTeam(profile.codex_home, lambda: self._get_clients(profile), **options)
                team.pool_factory = self.team.pool_factory
                team.http = True
                if shares := getattr(self, "gateway_shares", None):
                    team.gateway_use = lambda credits="dot": shares.use(profile.name, credits)
                team.http_principal = hashlib.sha256(principal.encode()).hexdigest()
                if principal != "loopback-anon":
                    team.http_peer = self._http_peer
                if inspect_only:
                    self._http_diagnostics[diagnostics_key] = team
                else:
                    self._http_teams[key] = team
            team.http_workspace_root = self.allowed_file_root
            team.result_root = self.team.result_root
            return team

    def _local_team(self, profile, key):
        from .stdio_recovery import identity

        with self._profile_locks[profile.codex_home]:
            with self._team_lock:
                if self._closed:
                    raise BridgeError("Dispatcher closed.", code="closed")
                if team := self._http_teams.get(key):
                    return team
            team = AgentTeam(profile.codex_home, lambda: self._get_clients(profile), **self._team_options)
            with self._team_lock:
                if not self._closed:
                    team.host = getattr(self, "client_name", "unknown")
                    team.version = getattr(self, "client_version", "")
                    team.recovery_identity = identity(team.root, team.host, self._init_params)
                    team.client_roots = self._client_roots
                    self._http_teams[key] = team
                    return team
            team.close()
            raise BridgeError("Dispatcher closed.", code="closed")

    def _set_roots(self, roots):
        with self._team_lock:
            self._client_roots = roots
            if self.team:
                self.team.client_roots = roots
            for team in self._http_teams.values():
                if not team.http:
                    team.client_roots = roots

    def _http_peer(self, team, owner):
        # Snapshot the map without taking the dispatcher lock under the registry lock.
        return next(
            (
                p
                for p in self._http_teams.copy().values()
                if p.session == owner
                and p.root == team.root
                and p.http_principal == team.http_principal
                and not p.closed
            ),
            None,
        )

    def detach_environments(self, scope, *, ending):
        """Called under the team map lock after HTTP admission drains."""
        leases = [lease for lease in self._standalone.values() if lease.owner == scope]
        if leases and not ending:
            return None
        from .mcp_compute import detach_compute  # R2: compute ownership keeps a session and ends with it

        if not detach_compute(self, scope, ending=ending):
            return None
        for lease in leases:
            del self._standalone[lease.worker]
        return leases

    def _env_owner(self, ctx):
        if ctx.http_client is None:
            return self._stdio_owner
        if not ctx.scope:
            raise BridgeError("Missing session scope.", code="not_owner")
        return ctx.scope

    def _lease_key(self, ctx, worker):
        return (ctx.profile_ctx.codex_home, worker) if self.profiles else worker

    def _owned_lease(self, ctx, worker):
        with self._team_lock:
            lease = self._standalone.get(self._lease_key(ctx, worker))
            if not lease or lease.owner != self._env_owner(ctx) or lease.manager.home != ctx.profile_ctx.codex_home:
                raise BridgeError(
                    "Unknown environment in this session. Use the MCP session that started it. "
                    "For an opted-in CLI handle, call env_start(adopt_worker=HANDLE) on local stdio. "
                    "After owner exit, run dot_bridge env stop --recover --worker HANDLE.",
                    code="unknown_id",
                )
            return lease

    def close(self) -> None:
        with self._team_lock:
            self._closed = True
            teams = [*self._http_teams.values(), *self._http_diagnostics.values()]
            self._http_teams.clear()
            self._http_diagnostics.clear()
            leases, self._standalone = self._standalone, {}
        for lease in leases.values():
            lease.close()
        for team in teams:
            team.close()
        if self.team:
            self.team.close()
        self.cancel_all_inflight()
        with self._clients_lock:
            for bundle in self._clients_by_home.values():
                bundle.backend.close()
                bundle.asb.close()
            self._clients_by_home.clear()

    def _get_clients(self, ctx: ProfileContext, requested_profile: str | None = None) -> _ProfileClients:
        target = ctx.resolve_target(requested_profile)
        # Key by (codex_home, allow_cross_profile) so mixed pinned/unpinned HTTP callers never share or freeze flags.
        key = f"{target.codex_home}|xprof={int(bool(target.allow_cross_profile))}"
        if self.profiles:
            with self._profile_locks[target.codex_home]:
                with self._clients_lock:
                    if self._closed:
                        raise BridgeError("Dispatcher closed.", code="closed")
                    if bundle := self._clients_by_home.get(key):
                        return bundle
                bundle = self._create_clients(target)
                with self._clients_lock:
                    if not self._closed:
                        self._clients_by_home[key] = bundle
                        return bundle
                bundle.backend.close()
                bundle.asb.close()
                raise BridgeError("Dispatcher closed.", code="closed")
        with self._clients_lock:
            bundle = self._clients_by_home.get(key)
            if bundle is None:
                bundle = self._clients_by_home[key] = self._create_clients(target)
            return bundle

    def _create_clients(self, target):
        if self._client_factory is not None:
            bundle = self._client_factory(target)
        else:
            auth = AuthManager(target.codex_home, allow_direct_refresh=self.allow_direct_refresh)
            backend = DotsBackendClient(auth, base_url=self.base_url)
            asb = AsbClient(auth, asb_url=self.asb_url)
            ws = DotsWsClient(backend)
            ledger = AnalyticsLedger(target.codex_home)
            quota = QuotaInspector(backend, asb, ledger)
            delegates = DelegationManager(
                backend,
                asb,
                ws_client=ws,
                ledger=ledger,
                profile_name=target.name,
            )
            sessions = ProjectSessionManager(
                backend,
                asb,
                profile_name=target.name,
                ws_client=ws,
                ledger=ledger,
                quota=quota,
            )
            # Efforts and windows of the profile's cached catalog become acceptable at once.
            cached_models(target.codex_home)
            bundle = _ProfileClients(
                backend=backend,
                asb=asb,
                ws=ws,
                delegates=delegates,
                profile_name=target.name,
                ledger=ledger,
                quota=quota,
                sessions=sessions,
            )
        # The server's Codex-credit opt-in governs every manager it hands out.
        for manager in (getattr(bundle, "delegates", None), getattr(bundle, "sessions", None)):
            if manager is not None:
                manager.allow_codex_credits = self.allow_codex_credits
        if self.tool_set == "full":
            bundle.delegates.results_root = target.codex_home / ".dot_bridge" / "delegations"
        if bundle.ledger is not None:
            bundle.ledger.host = getattr(self, "client_name", None)
            bundle.ledger.host_version = getattr(self, "client_version", None)
        return bundle

    @staticmethod
    def _request_key(request_id: Any, scope: str) -> str:
        if not valid_id(request_id):
            raise ValidationError("Request ID must be a string or integer.")
        if isinstance(request_id, float):
            request_id = int(request_id)
        if not scope and isinstance(request_id, int):
            return str(request_id)
        return json.dumps([scope, request_id], separators=(",", ":"))

    def cancel_request(
        self, request_id: Any, scope: str = "", *, allowance: Callable[[], tuple[bool, int]] | None = None
    ) -> int | None:
        """Return None for no live call, zero on cancellation or the rate-limit delay."""
        # IDs can be reused once an RPC returns. Never look up detached jobs by RPC ID.
        if not valid_id(request_id):
            return None
        key = self._request_key(request_id, scope)
        with self._inflight_lock:
            ev = self._inflight.get(key)
            if ev is None or ev.is_set():
                return None
            if allowance:
                allowed, retry = allowance()
                if not allowed:
                    return retry
            ev.set()
            self._inflight_lock.notify_all()
            return 0

    def admit_tool(self, req_id: Any, params: dict[str, Any], scope: str) -> _ToolRequest:
        """Reserve the ID and worker order before reading more input or starting an HTTP stream."""
        key = self._request_key(req_id, scope)
        workers = set()
        primary = None
        args = params.get("arguments")
        if isinstance(args, dict) and params.get("name") in (
            "worker_spawn",
            "worker_send",
            "worker_adopt",
            "worker_close",
            "worker_result",
        ):
            if isinstance(args.get("name"), str):
                primary = (scope, args["name"])
                workers.add(primary)
            if params["name"] == "worker_spawn" and isinstance(args.get("assignments"), list):
                if "name" not in args and args["assignments"] and isinstance(args["assignments"][0], dict):
                    try:
                        primary = (scope, batch_name(args))
                    except ValidationError:
                        pass  # Leave invalid arguments to normal schema validation.
                    else:
                        workers.add(primary)
                for item in args["assignments"][: agent_spec.MAX_ASSIGNMENTS]:
                    if isinstance(item, dict) and isinstance(item.get("name"), str):
                        workers.add((scope, item["name"]))
        request = _ToolRequest(key, workers)
        with self._inflight_lock:
            if key in self._inflight:
                raise ValidationError("Duplicate active request ID.")
            if primary:
                if params["name"] == "worker_spawn" and len(workers) > 1:
                    self._batch_spawns[key] = (primary, workers.copy())
                # A pipelined spawn may not have published the batch yet. Expand
                # parent operations only, so sibling sends can still overlap.
                for batch, members in self._batch_spawns.values():
                    if batch == primary:
                        workers.update(members)
                with self._team_lock:
                    team = (
                        self.team
                        if not scope
                        else next((team for k, team in self._http_teams.items() if k[2] == scope), None)
                    )
                    teams = self._http_teams.values() if self.profiles else [team] if team else []
                    for owner in teams:
                        workers.update((scope, n) for n in owner.batch_members.get(primary[1], ()))
            self._inflight[key] = request.cancel
            for worker in workers:
                self._worker_queues.setdefault(worker, []).append(key)
        return request

    def _await_turn(self, request: _ToolRequest) -> None:
        with self._inflight_lock:
            self._inflight_lock.wait_for(
                lambda: (
                    request.cancel.is_set() or all(self._worker_queues[w][0] == request.key for w in request.workers)
                )
            )
            if request.cancel.is_set():
                raise CancelledError

    def finish_tool(self, request: _ToolRequest) -> None:
        with self._inflight_lock:
            del self._inflight[request.key]
            self._batch_spawns.pop(request.key, None)
            for worker in request.workers:
                queue = self._worker_queues[worker]
                queue.remove(request.key)
                if not queue:
                    del self._worker_queues[worker]
            self._inflight_lock.notify_all()

    def handle_message(
        self,
        msg: Any,
        *,
        scope: str = "",
        profile_override: ProfileContext | None = None,
        emit_notification: Callable[[dict[str, Any]], None] | None = None,
        http_client: tuple[str, str] | None = None,
        admitted: _ToolRequest | None = None,
    ) -> dict[str, Any] | None:
        """Process one parsed JSON-RPC message. Returns response dict, or None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") not in (None, "2.0"):
            return _rpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object.")

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and (refused := refusal(msg)):
            return _rpc_error(*refused)
        if not isinstance(method, str) or not method:
            if has_id:
                return _rpc_error(req_id, -32600, "Invalid Request: missing string method.")
            return None

        params = msg.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if has_id:
                return _rpc_error(req_id, -32602, "Invalid params: expected JSON object.")
            return None

        if not has_id:
            if method == "notifications/cancelled":
                target_id = params.get("requestId")
                if target_id is not None:
                    self.cancel_request(target_id, scope)
            return None

        if self.profiles and (profile_override is not None or scope or http_client is not None):
            return _rpc_error(req_id, -32602, "--profiles requires stdio.")
        if (profile_override is not None or scope) and http_client is None:
            http_client = ("unknown", "")
        try:
            if method == "initialize":
                result = self._handle_initialize(params, http=http_client is not None or bool(scope))
            elif method == "ping":
                result = {}
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "resources/templates/list":
                result = {"resourceTemplates": []}
            elif method == "tools/list":
                result = self._handle_tools_list(
                    profile_override or (self.profile_ctx if http_client is not None else None)
                )
            elif method == "tools/call":
                request = admitted or self.admit_tool(req_id, params, scope)
                try:
                    self._await_turn(request)
                    from .analytics import client_context

                    client = http_client[0] if http_client else getattr(self, "client_name", None)
                    with client_context(client), wait_delivery() as delivered:
                        result = self._handle_tools_call(
                            request,
                            params,
                            profile_override=profile_override,
                            emit_notification=emit_notification,
                            http_client=http_client,
                            scope=scope,
                        )
                        if delivers(result):
                            delivered()
                except ValidationError as exc:
                    if not self.profiles:
                        record_refusal(
                            profile_override or self.profile_ctx, params.get("name"), params.get("arguments"), exc
                        )
                    raise
                finally:
                    self.finish_tool(request)
            else:
                return _rpc_error(
                    req_id, -32601, f"Method not found: {method}. This server has tools/list and tools/call."
                )
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except CancelledError:
            return _rpc_error(req_id, -32800, "Request cancelled by client.")
        except ValidationError as exc:
            return _rpc_error(req_id, -32602, str(exc))
        except Exception:
            return _rpc_error(req_id, -32603, "Internal error. Check the operation status before retrying.")

    @cached_property
    def _server_version(self):
        # All supported protocol versions advertise the same loaded tool specification.
        return AgentTeam.version_info(check_skill=False)["server_version"]

    def _handle_initialize(self, params: dict[str, Any], *, http: bool = False) -> dict[str, Any]:
        info = params.get("clientInfo")
        if not http and isinstance(info, dict):
            self._init_params = params
            self.client_name, self.client_version = client_identity(info)
            if self.team:
                self.team.host = self.client_name
                self.team.version = self.client_version
                from .stdio_recovery import identity

                self.team.recovery_identity = identity(self.team.root, self.client_name, params)
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            negotiated = requested
        else:
            negotiated = DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": negotiated,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {
                "name": "dot-bridge",
                "version": __version__,
                **({"server_version": self._server_version} if self.team or self.profiles else {}),
            },
            # R2: tool set compute has its own server instructions (mcp_compute.INSTRUCTIONS).
            "instructions": _compute_instructions()
            if self.tool_set == "compute"
            else SERVER_INSTRUCTIONS
            if not self.team and not self.profiles
            else agent_spec.server_instructions(
                tool_set=self.tool_set,
                allow_codex_credits=self.allow_codex_credits,
                max_wait=self._max_wait,
                page_chars=self._team_options["max_chars"],
                remote_files=http and self.team.result_root is None,
            ),
        }

    def _supervise_enabled(self, profile_override: ProfileContext | None = None) -> bool:
        # HTTP always supplies a profile override, even for the default principal.
        if not self.stdio_supervise or self._supervise_root is None or profile_override is not None:
            return False
        try:
            checked_path(self._supervise_root, ".", directory=True)
        except (OSError, ValueError):
            return False
        return True

    def _handle_tools_list(self, profile_override: ProfileContext | None = None) -> dict[str, Any]:
        http = profile_override is not None
        return advertisements(
            self._tools.values(),
            http=http,
            workspace=self.allowed_file_root is not None,
            remote_files=http and self.team is not None and self.team.result_root is None,
            supervise=self._supervise_enabled(profile_override),
        )

    def _handle_tools_call(
        self,
        request: _ToolRequest,
        params: dict[str, Any],
        *,
        profile_override: ProfileContext | None,
        emit_notification: Callable[[dict[str, Any]], None] | None,
        http_client: tuple[str, str] | None = None,
        scope: str = "",
    ) -> dict[str, Any]:
        name = params.get("name")
        if name == "dot_supervise" and not self._supervise_enabled(profile_override):
            raise ValidationError("Unknown tool: 'dot_supervise'. Check tools/list.")
        if not isinstance(name, str) or not name:
            raise ValidationError("tools/call needs the name of a tool as a string. tools/list has the names.")
        if name not in self._tools:
            from .new_names import tool_hint

            raise ValidationError(f"Unknown tool: {name!r}." + (tool_hint(name) or " Check tools/list."))
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValidationError("tools/call arguments must be a JSON object.")

        if name in DESTRUCTIVE_GATED_TOOLS and not self.enable_destructive_tools:
            selected = "compute" if self.tool_set == "compute" else "full"  # R2: name the set in use
            recovery = (
                f"Ask the gateway operator about --enable-destructive-tools for the {selected} tool set."
                if http_client is not None
                else f"Restart `dot_bridge mcp --tool-set {selected}` without --disable-destructive-tools."
            )
            message = f"This server has disabled {name}. {recovery}"
            refusal = {"error": message, "code": "destructive_tool_disabled", "error_code": "destructive_tool_disabled"}
            refusal["error"] = _refusal_text(refusal)
            return {
                "content": [{"type": "text", "text": refusal["error"]}],
                "structuredContent": refusal,
                "isError": _reports_failure(name, refusal),
            }

        if name == "dot_supervise":
            action = arguments.get("action")
            expected = {"action", "job_id"}
            if action == "run":
                expected.update(("objective", "project_ids"))
            if action not in ("run", "resume", "status") or arguments.keys() != expected:
                raise ValidationError("Invalid arguments for dot_supervise.")

        spec = self._tools[name]
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        progress_token = meta.get("progressToken")
        if type(progress_token) not in (str, int, float):
            progress_token = None
        progress_counter = 0.0
        progress_lock = threading.Lock()

        def _emit_progress(progress: float, total: float | None, message: str) -> None:
            nonlocal progress_counter
            if emit_notification is None or progress_token is None:
                return
            with progress_lock:
                progress_counter = max(progress_counter + 1.0, progress)
                payload: dict[str, Any] = {
                    "progressToken": progress_token,
                    "progress": progress_counter,
                    "message": redact_text(message)[:256],
                }
                if total is not None:
                    payload["total"] = total
                emit_notification({"jsonrpc": "2.0", "method": "notifications/progress", "params": payload})

        ctx = CallContext(
            request_id=request.key,
            progress_token=progress_token,
            cancel_event=request.cancel,
            emit_progress=_emit_progress,
            profile_ctx=profile_override or self.profile_ctx,
            http_client=http_client,
            scope=scope,
            received_at=request.received_at,
        )

        try:
            # An answer of the tool, like every other wrong argument: a model reads that and can repair its call, and
            # clients may keep a protocol error from it (MCP 2025-11-25, tools, "Error Handling").
            for req_field in spec.required:
                if req_field not in arguments or arguments[req_field] is None:
                    raise ValidationError(f"Missing required argument {req_field!r} for tool {name}.")
            if name == "worker_wait" and "timeout_s" in arguments:
                arguments = dict(arguments)
                seconds = arguments.pop("timeout_s")
                if "timeout" in arguments and arguments["timeout"] != seconds:
                    raise ValidationError("Conflicting wait timeouts.")
                arguments["timeout"] = seconds
            if name == "worker_wait":
                maximum = spec.properties["timeout"]["maximum"]
                value = arguments.get("timeout", 0)
                if type(value) not in (int, float) or not 0 <= value <= maximum:
                    raise ValidationError(
                        f"Wait timeout must be between 0 and {maximum} seconds. Call worker_wait with a valid timeout."
                    )
                if self.team:
                    self.team.check_wait_timeout(value)
            if name == "worker_spawn" and "timeout" in arguments:
                arguments = dict(arguments)
                legacy = arguments.pop("timeout")
                if "timeout_s" in arguments and arguments["timeout_s"] != legacy:
                    raise ValidationError("Conflicting timeouts. Use timeout_s in seconds.")
                arguments["timeout_s"] = legacy
            if is_worker_tool(name):
                _check_agent_fields(name, arguments)
            properties = spec.properties
            if name == "worker_spawn" and arguments.get("backend", agent_spec.DEFAULT_BACKEND) == "dots":
                # Resolve both bounds against the selected model, including assignment overrides.
                window = {"oneOf": [{"type": "integer"}, {"const": "default"}]}
                batch = properties["assignments"]
                item = batch["items"]
                item = {**item, "properties": {**item["properties"], "context_window": window}}
                properties = {**properties, "context_window": window, "assignments": {**batch, "items": item}}
            if name == "worker_result":
                # The result reader checks bounds against the selected turn and reports its length.
                properties = {**properties, "offset": {"type": "integer"}, "limit": {"type": "integer"}}
            if name.startswith("env_") and "target" in properties:
                _env_limits.allow(arguments.get("target"), name.removeprefix("env_"))
            # The listing leaves this one out (advertisements), so a refusal does not offer it.
            hidden = ("workspace_root",) if http_client is not None and self.allowed_file_root is None else ()
            check(arguments, {"type": "object", "properties": properties, "additionalProperties": False}, hidden=hidden)
            if name == "dot_delegate" and arguments.get("mode", "room") == "subagent" and "dot" in arguments:
                raise ValidationError("dot applies only to room mode.")
            if name == "dot_delegate" and arguments.get("mode", "room") == "room" and "ephemeral" in arguments:
                raise ValidationError(
                    "A room retains messages. Ephemeral work needs mode=subagent (Codex credits, opt-in "
                    "--allow-codex-credits)."
                )
            if self.profiles and is_worker_tool(name):
                data = self.router.call(name, arguments, ctx, spec.handler)
            elif self.profiles and name.startswith(("compute_", "env_")):
                from . import mcp_profile_leases

                data = mcp_profile_leases.call(self, name, arguments, ctx, spec.handler)
            elif self.profiles and name.startswith("dot_") and "profile" in arguments:
                arguments = arguments.copy()
                ctx.profile_ctx = self.profiles[arguments.pop("profile")]
                data = spec.handler(arguments, ctx)
            else:
                data = spec.handler(arguments, ctx)
            structured = data if isinstance(data, dict) else {"items": data}
            if (
                name == "worker_wait"
                and emit_notification is not None
                and (
                    http_client is not None
                    or not progress_counter
                    or any(r.get("status") == "needs_input" for r in structured["ready"])
                )
            ):
                # A fast worker can finish before the first poll. Supply its terminal state
                # outside the team lock, before the final JSON-RPC result.
                for row in structured["ready"]:
                    for part in row.get("assignments") or [row]:
                        ctx.emit_progress(1, None, f"{part['name']} {part.get('status', row['status'])}")
            if name == "worker_wait" and not progress_counter and structured.get("activity"):
                latest = structured["activity"][-1]
                detail = latest.get("message") or latest.get("operation") or f"{latest['elapsed_s']}s elapsed"
                ctx.emit_progress(1, None, f"{latest['name']} {latest['kind']} {detail}")
            if progress_token is not None and not progress_counter:
                ctx.emit_progress(1, None, f"{name} {structured.get('status') or 'finished'}")
            if name == "dot_delegate_wait_any" and structured.get("ready"):
                for worker in structured["report"]["workers"]:
                    if worker["id"] == structured["ready"]["id"]:
                        worker.pop("text_preview", None)
            pages = (
                structured.get("ready", [])
                if name == "worker_wait"
                else [structured]
                if name == "worker_result"
                else []
            )
            # Normalize legacy rows before constructing the final block list.
            # The CLI compatibility layer would otherwise rebuild a text-only answer.
            for page in pages:
                setup = page.get("environment_setup") or {}
                if (setup.get("bootstrap") or {}).get("state") == "no_install_script":
                    setup["bootstrap"] = {"state": "skipped", "reason": "no_install_script"}
            failed = _reports_failure(name, structured)
            if name == "worker_wait" and arguments.get("include_text") is False and not arguments.get("verbose"):
                # Classify full pages first so hidden artifacts and drafts still count.
                structured["ready"] = [agent_spec.wait_receipt(page) for page in pages]
            inline = []
            # The files are on disk. The reply carries a second copy only on request.
            if arguments.get("inline_artifacts") is True and any(
                p.get("written") and p.get("artifacts") for p in pages
            ):

                def cache_for(page):
                    owner = self.profiles.get(page.get("profile"), ctx.profile_ctx)
                    return self._agent_team(replace(ctx, profile_ctx=owner)).artifacts

                inline.extend(_artifact_content(cache_for, pages))
            seen_retries = {}
            if is_worker_tool(name):
                structured = _project_retries(structured, self._tools, seen_retries)
            text_view = (
                _project_retries(structured, self._tools, seen_retries, text_only=True) if seen_retries else structured
            )
            if (name == "worker_wait" and arguments.get("include_text") is False and not arguments.get("verbose")) or (
                name == "worker_list" and arguments.get("compact") and not arguments.get("name")
            ):
                # Text-only consumers need the next action and its pin. Detailed
                # measurements and member confirmations are available on targeted reads.
                text_view = dict(text_view)
                if name == "worker_wait" and text_view.get("ready"):
                    for group in ("unknown", "closed", "agents"):
                        if text_view.get(group) == []:
                            del text_view[group]
                for group in ("ready", "agents"):
                    if group in text_view:
                        text_view[group] = [_compact_text_entry(entry, group) for entry in text_view[group]]
            content = _answer_content(name, text_view) + inline
            return {"content": content, "structuredContent": structured, "isError": failed}
        except (BridgeError, Timeout) as exc:
            if isinstance(exc, Timeout):
                exc = lock_holder.error(exc, http=http_client is not None)
            # `error_code` mirrors `code` so refusals and failed turns share one field across backends.
            if (
                name.startswith("env_")
                and arguments.get("target") != "dot-workspace"
                and exc.code == "cloud_env_offline"
            ):
                delay = retry_seconds(exc, 5)
                exc = BridgeError(agent_spec.error_text(exc.code), code="cloud_env_connecting")
                exc.retry_after = delay
            cleanup = exc.details.get("cleanup") if name.startswith("env_") else None
            if name.startswith(("dot_", "env_")):
                exc = classify_upstream(exc, arguments)
            err_payload = tool_error(name, exc, http=http_client is not None)
            if not self.profiles or (ctx.routed_profile and ctx.profile_ctx.codex_home.is_dir()):
                err_payload.update(record_refusal(ctx.profile_ctx, name, arguments, exc))
            if is_worker_tool(name):
                guidance = (
                    "key_expires_at",
                    "question",
                    "next_call",
                    "next_call_template",
                    "suggested_action",
                    "retry_safe",
                    "retryable",
                    "request_key_reusable",
                    "retry_after_ms",
                    "retry_after_s",
                    "permitted_actions",
                )
                err_payload.update({k: exc.details[k] for k in guidance if k in exc.details})
                if exc.code == "recovering":
                    err_payload["status"] = "recovering"
                if name == "worker_result" and "written" in exc.details:
                    for key in ("written", "result_root", "status", "turn", "generation_id", "member_turns"):
                        if key in exc.details:
                            err_payload[key] = exc.details[key]
                if "skipped_turns" in exc.details:
                    err_payload["status"] = exc.details.get("status", "failed")
                if exc.code == "result_file_refused" and exc.details.get("outputs_incomplete"):
                    fields = (
                        "status",
                        "phase",
                        "available",
                        "outputs_incomplete",
                        "files_incomplete",
                        "repair_call",
                        "missing_outputs",
                        "recovered_paths",
                        "owner_lost",
                        "capture",
                        "written",
                    )
                    err_payload.update({k: exc.details[k] for k in fields if k in exc.details})
                err_payload.update(
                    {
                        k: exc.details[k]
                        for k in (
                            "changed_fields",
                            "unchanged_since_turn",
                            "freshness_unknown",
                            "stale_outputs",
                            "total_chars",
                            "total_bytes",
                            "valid_names",
                            "unknown",
                            "available_turns",
                            "selected_turn",
                            "skipped_turns",
                        )
                        if k in exc.details
                    }
                )
            if exc.code in ("partial_failure", "newer_turn_pending") or "failed_members" in exc.details:
                keys = ("generation_id", "turn", "status", "failed_members", "failed_count", "partial", "pending_turns")
                err_payload.update({k: exc.details[k] for k in keys if k in exc.details})
            if isinstance(cleanup, dict) and cleanup.get("state") == "cleanup_pending":
                err_payload.update(
                    cleanup=cleanup,
                    status="cleanup_pending",
                    suggested_action=cleanup.get("recovery", "Lease cleanup remains pending. Run dot_bridge env gc."),
                    retry_safe=False,
                    retryable=False,
                )
            if name.startswith("env_") and exc.code in ("unknown_id", "cloud_env_expired"):
                err_payload.update(suggested_action=err_payload["error"], retryable=False, retry_safe=False)
            if name.startswith("env_") and exc.code == "cleanup_pending" and exc.details.get("worker"):
                err_payload.update(worker=exc.details["worker"])
                if exc.details.get("setup_error"):
                    err_payload["setup_error"] = exc.details["setup_error"]
            if exc.code == "worker_lost":
                err_payload.update({k: exc.details[k] for k in ("acquisition", "next_call") if k in exc.details})
            if ctx.routed_profile:
                err_payload["profile"] = ctx.routed_profile
            if ctx.profile_reason:
                err_payload["profile_reason"] = ctx.profile_reason
            if name == "worker_spawn" and self.team is not None:
                self._agent_team(ctx).advise_spawn(err_payload)
            if exc.code == "out_of_credits":
                err_payload.update(reset_at=exc.details.get("reset_at"))
            if exc.code == "cloud_env_busy" and name in ("worker_spawn", "env_start"):
                if name == "worker_spawn" or not (arguments.get("draft") or arguments.get("adopt_worker")):
                    err_payload["error"] += " " + agent_spec.ENV_DRAFT_HINT
                err_payload["error"] += " " + agent_spec.MACHINE_HINT
            if exc.code == "cloud_env_busy" and exc.details.get("holder"):
                err_payload.update(holder=exc.details["holder"], holder_worker=exc.details.get("worker"))
            if is_worker_tool(name):
                err_payload = _project_retries(err_payload, self._tools, {})
            text = _refusal_text(err_payload)
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": err_payload,
                "isError": _reports_failure(name, err_payload),
            }

    def _require_file_root(self, tool_name: str, ctx: CallContext) -> Path:
        http = ctx.http_client is not None
        state = self._file_tools(http)
        if state["state"] == "off":
            recovery = (
                "Ask the gateway operator to start it with --allowed-file-root DIR."
                if http
                else "Name an existing folder there."
                if self.allowed_file_root
                else "Start it without that option."
            )
            raise ValidationError(
                f"{tool_name} is disabled on this server ({state['reason']}). {recovery}", code="file_tools_disabled"
            )
        return self.allowed_file_root

    def _file_tools(self, http: bool) -> dict[str, str]:
        """Where a path of an upload has to be. A client of a gateway gets no path of that computer."""
        if self.allowed_file_root is None:
            return {"state": "off", "reason": files_off(http)}
        root = {} if http else {"root": str(self.allowed_file_root)}
        if not self.allowed_file_root.is_dir():
            return {"state": "off", "reason": "--allowed-file-root names no folder", **root}
        return {"state": "on", **root}

    def _env_tools(self, ro: dict[str, Any], destructive: dict[str, Any]) -> list[ToolSpec]:
        from dataclasses import replace

        from .mcp_compute import env_parity_specs, require_http_session  # R2: env_* parity tools

        specs = _env_tool_specs(self, ro, destructive) + env_parity_specs(self, ToolSpec, ro, destructive)
        # 0.2.0: over HTTP every env_* tool needs an initialized MCP session; sessionless requests are refused.
        return [replace(spec, handler=require_http_session(self, spec.handler)) for spec in specs]

    def _build_tools(self) -> dict[str, ToolSpec]:
        def agent_call(action, args, ctx):
            from . import machine_workers

            if ctx.http_client is not None and (shares := getattr(self, "gateway_shares", None)):
                if action == "capabilities" and not args.get("slot_only"):
                    shares.require_usage_read(ctx.profile_ctx.name)
                if action == "spawn" and (error := shares.paused(ctx.profile_ctx.name, args.get("backend", "dots"))):
                    raise error
            team = self._agent_team(ctx, inspect_only=action == "capabilities")
            commands = ctx.http_client is None or self.enable_destructive_tools
            if commands and action == "spawn" and args.get("environment") == "machine" and args.get("assignments"):
                return _spawn_machine_assignments(team, args, ctx)
            result = machine_workers.call(team, action, args, ctx, commands=commands)
            if action == "capabilities":
                from .mcp_compute import scope_capability_holders

                scope_capability_holders(self, ctx, result)
                if "dot_upload_file" in self._tools and not args.get("slot_only"):
                    result["file_tools"] = self._file_tools(ctx.http_client is not None)
            return result

        named = (
            agent_specs(ToolSpec, agent_call, allow_codex_credits=self.allow_codex_credits, max_wait=self._max_wait)
            if self.team or self.profiles
            else []
        )
        if self.tool_set == "workers":
            return {spec.name: spec for spec in named}
        ro = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
        write_safe = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
        write_idem = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
        destructive = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}
        if self.tool_set == "compute":
            # R2 registration point: tool set compute serves env_* and compute_* only (mcp_compute.py).
            from .mcp_compute import compute_tool_specs

            specs = [*self._env_tools(ro, destructive), *compute_tool_specs(self, ToolSpec, ro, destructive)]
            return {spec.name: spec for spec in specs}

        def _bundle(args: dict[str, Any], ctx: CallContext) -> _ProfileClients:
            req_profile = args.get("profile")
            return self._get_clients(ctx.profile_ctx, str(req_profile) if req_profile else None)

        def h_dot_list(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            dots = b.backend.list_dots(use_cache=not bool(args.get("refresh")))
            return {
                "dots": [
                    {
                        "name": dot_display_label(d),
                        "display_name": d.get("display_name"),
                        "id": d.get("id"),
                        "primary": bool(d.get("is_primary")),
                        "scope": d.get("scope"),
                        "room_id": d.get("messaging_room_id"),
                    }
                    for d in dots
                ]
            }

        def h_dot_send(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.send_message(
                str(args.get("text") or ""),
                dot_name=args.get("dot"),
                reply_to=args.get("reply_to"),
                attachments=args.get("attachments"),
                idempotency_token=args.get("idempotency_token"),
            )

        def h_dot_read(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            after = args.get("after")
            wait_seconds = _as_float(args.get("wait_seconds"), "wait_seconds", default=0.0, minimum=0.0)
            if wait_seconds > 0 and not after:
                raise ValidationError("wait_seconds > 0 requires `after` message id.")
            if after and wait_seconds > 0:
                dot_obj, room_id = b.backend.resolve_dot(args.get("dot"))
                step = [0.0]

                def _prog(msg: str, _meta: dict[str, Any]) -> None:
                    step[0] += 1.0
                    ctx.emit_progress(step[0], None, msg)

                msgs = wait_for_dot_reply(
                    b.backend,
                    dot=dot_obj,
                    room_id=room_id,
                    after=str(after),
                    wait_seconds=wait_seconds,
                    cancel_event=ctx.cancel_event,
                    on_progress=_prog,
                    ws_client=b.ws,
                )
                return {"dot": dot_obj.get("display_name"), "room_id": room_id, "messages": msgs}
            limit = _as_int(args.get("limit"), "limit", default=20, minimum=1, maximum=50)
            return b.backend.read_messages_page(
                args.get("dot"),
                limit=limit,
                after=after,
                before=args.get("before"),
                around=args.get("around"),
                reply_root_message_id=args.get("reply_root_message_id"),
            )

        def h_dot_react(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            if bool(args.get("remove")):
                return b.backend.remove_reaction(
                    str(args["message_id"]),
                    str(args["reaction"]),
                    dot_name=args.get("dot"),
                    attachment_id=args.get("attachment_id"),
                    attachment_part_id=args.get("attachment_part_id"),
                )
            return b.backend.add_reaction(
                str(args["message_id"]),
                str(args["reaction"]),
                dot_name=args.get("dot"),
                attachment_id=args.get("attachment_id"),
                attachment_part_id=args.get("attachment_part_id"),
            )

        def h_dot_mark_read(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.mark_read(dot_name=args.get("dot"), last_read_at=args.get("last_read_at"))

        def h_dot_upload_file(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            root = self._require_file_root("dot_upload_file", ctx)
            b = _bundle(args, ctx)
            return b.backend.upload_file(
                str(args["path"]),
                dot_name=args.get("dot"),
                allowed_root=root,
                deny_sensitive=True,
            )

        def h_dot_download_file(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            root = self._require_file_root("dot_download_file", ctx)
            b = _bundle(args, ctx)
            max_bytes = _as_int(
                args.get("max_bytes"),
                "max_bytes",
                default=DEFAULT_MAX_DOWNLOAD_BYTES,
                minimum=1,
                maximum=DEFAULT_MAX_DOWNLOAD_BYTES,
            )
            return b.backend.download_file(
                str(args["file_id"]),
                str(args["dest_path"]),
                dot_name=args.get("dot"),
                max_bytes=max_bytes,
                allowed_root=root,
                deny_sensitive=True,
            )

        def h_dot_elicitation_get(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.get_elicitation(str(args["message_id"]), dot_name=args.get("dot"))

        def h_dot_elicitation_respond(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            response_obj = _as_dict(args["response"], "response")
            return b.backend.respond_elicitation(
                str(args["message_id"]),
                response_obj,
                dot_name=args.get("dot"),
            )

        def h_dot_threads(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            if args.get("thread_id"):
                return b.backend.get_dot_by_thread(str(args["thread_id"]))
            if bool(args.get("root_only")):
                return b.backend.get_root_thread(dot_name=args.get("dot"))
            limit = _as_int(args.get("limit"), "limit", default=100, minimum=1, maximum=100)
            return b.backend.list_threads(
                dot_name=args.get("dot"),
                limit=limit,
                cursor=args.get("cursor"),
                include_hidden=bool(args.get("include_hidden")),
            )

        def h_dot_start_thread(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            body = _as_dict(args["body"], "body") if args.get("body") is not None else None
            return b.backend.start_dot_thread(dot_name=args.get("dot"), body=body)

        def h_dot_computers(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.list_computers(
                dot_name=args.get("dot"),
                include_cloud=bool(args.get("include_cloud")),
                include_shareable_computers=bool(args.get("include_shareable_computers", True)),
            )

        def h_dot_computer_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.computer_action(
                str(args["environment_id"]),
                str(args["action"]),
                dot_name=args.get("dot"),
            )

        def h_dot_environment_status(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.environment_status(dot_name=args.get("dot"))

        def h_dot_environment_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.environment_action(str(args["action"]), dot_name=args.get("dot"))

        def h_dot_runtime_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.runtime_action(str(args["action"]), dot_name=args.get("dot"))

        def h_dot_automations(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            limit = _as_int(args.get("limit"), "limit", default=100, minimum=1, maximum=100)
            return b.backend.list_automations(
                dot_name=args.get("dot"),
                limit=limit,
                cursor=args.get("cursor"),
            )

        def h_dot_automation_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            payload_obj = _as_dict(args["payload"], "payload")
            return b.backend.automation_action(
                str(args["action"]),
                payload_obj,
                dot_name=args.get("dot"),
            )

        def h_dot_activity(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            if args.get("topic_id"):
                return b.backend.list_activity_items(str(args["topic_id"]), dot_name=args.get("dot"))
            return b.backend.list_activity_topics(dot_name=args.get("dot"))

        def h_dot_plugins(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.list_plugins(dot_name=args.get("dot"))

        def require_usage_read(args, ctx):
            if ctx.http_client is not None and (shares := getattr(self, "gateway_shares", None)):
                shares.require_usage_read(ctx.profile_ctx.resolve_target(args.get("profile")).name)

        def h_dot_usage(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            require_usage_read(args, ctx)
            b = _bundle(args, ctx)
            usage = quota_fields(b.backend.get_usage())
            out: dict[str, Any] = dict(usage) if isinstance(usage, dict) else {"usage": usage}
            if bool(args.get("include_credits")):
                try:
                    out["reset_credits"] = quota_fields(b.backend.get_rate_limit_reset_credits())
                except BridgeError as exc:
                    component_error(out, "reset_credits_error", exc)
            attach_usage_sources(
                out, b.backend, history=args.get("include_history"), breakdown=args.get("include_breakdown")
            )
            return out

        def h_dot_models(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            if ctx.http_client is not None and (shares := getattr(self, "gateway_shares", None)):
                profile = ctx.profile_ctx.resolve_target(args.get("profile"))
                if refusal := shares.paused(profile.name, "both"):
                    raise refusal
            b = _bundle(args, ctx)
            out = discover_unified_models(
                b.backend,
                b.asb,
                include_hidden=bool(args.get("include_hidden", False)),
            )
            if isinstance(out, dict):
                from .agent_spec import WORKER_UNSUPPORTED_EFFORTS

                # The catalog's efforts; a Dot worker (worker_spawn) cannot run these.
                out["worker_unsupported_efforts"] = dict(WORKER_UNSUPPORTED_EFFORTS)
            return out

        def gateway_call(ctx, args, fn, *pos, background=False, **kwargs):
            shares = getattr(self, "gateway_shares", None)
            if shares and ctx.http_client is not None:
                profile = ctx.profile_ctx.resolve_target(args.get("profile"))
                if background:
                    credits = "codex" if kwargs.get("mode") == "subagent" else "dot"
                    if error := shares.paused(profile.name, credits):
                        raise error
                    kwargs["gateway_use"] = lambda: shares.use(profile.name, credits)
                else:
                    return shares.call(profile.name, "mcp", fn, *pos, **kwargs)
            return fn(*pos, **kwargs)

        def h_dot_delegate(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            timeout = _as_float(args.get("timeout"), "timeout", default=DEFAULT_DELEGATE_TIMEOUT, minimum=1.0)
            cw = parse_context_window_arg(args.get("context_window"), field_name="context_window")
            if isinstance(cw, int):
                _validate_context_window(cw)
            step = [0.0]

            def _prog(msg: str, _meta: dict[str, Any]) -> None:
                step[0] += 1.0
                ctx.emit_progress(step[0], None, msg)

            return gateway_call(
                ctx,
                args,
                b.delegates.delegate,
                str(args["task"]),
                background=True,
                name=args.get("name"),
                queue_timeout=args.get("queue_timeout"),
                dot=args.get("dot"),
                ephemeral=args.get("ephemeral", False),
                mode=str(args.get("mode") or "room"),
                wait=bool(args.get("wait", True)),
                model=args.get("model"),
                effort=args.get("effort") or None,
                model_context_window=cw,
                service_tier=args.get("service_tier"),
                timeout=timeout,
                request_id=ctx.request_id,
                sandbox_mode=DEFAULT_SANDBOX_MODE,
                approval_policy=DEFAULT_APPROVAL_POLICY,
                allow_danger_sandbox=self.allow_danger_sandbox,
                on_progress=_prog if args.get("wait", True) else None,
                cancel_event=ctx.cancel_event if args.get("wait", True) else None,
            )

        def h_dot_delegate_status(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            timeout = _as_float(args.get("timeout"), "timeout", default=DEFAULT_DELEGATE_TIMEOUT, minimum=0.0)
            return b.delegates.status(
                str(args["id"]),
                wait=bool(args.get("wait", False)),
                timeout=timeout,
                cancel_event=ctx.cancel_event,
            )

        def h_dot_delegate_wait_any(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            valid, unknown = [], []
            for worker_id in dict.fromkeys(args["ids"]):
                try:
                    b.delegates.status(worker_id)
                except BridgeError:
                    unknown.append(worker_id)
                else:
                    valid.append(worker_id)
            if not valid:
                raise ValidationError("Unknown IDs. Check the delegation IDs.", code="unknown_id")
            out = _delegate_wait_any(b.delegates, {**args, "ids": valid}, ctx.cancel_event)
            out["unknown"] = unknown
            if self.tool_set == "full":
                roster = b.delegates.recent()
                if set(valid).issubset(r["id"] for r in roster):
                    out["report"] = team_report(roster)
                    out["report"]["workers"] = roster
            return out

        def h_dot_delegate_cancel(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.delegates.cancel(str(args["id"]))

        def h_dot_project_run(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            workspace_base, workspace = _workspace_options(args, ctx, self.allowed_file_root)
            if workspace != "off" and args.get("ephemeral") is not True:
                raise ValidationError("Workspace access requires ephemeral=true.")
            b = _bundle(args, ctx)
            assert b.sessions is not None
            timeout = _as_float(
                args.get("timeout"),
                "timeout",
                default=DEFAULT_PROJECT_TIMEOUT,
                minimum=1.0,
                maximum=MAX_PROJECT_TIMEOUT,
            )
            cw = parse_context_window_arg(args.get("context_window"), field_name="context_window")
            if isinstance(cw, int):
                _validate_context_window(cw)
            step = [0.0]

            def _prog(msg: str, _meta: dict[str, Any]) -> None:
                step[0] += 1.0
                ctx.emit_progress(step[0], None, msg)

            return gateway_call(
                ctx,
                args,
                b.sessions.run,
                str(args["project_id"]),
                str(args["prompt"]),
                workspace_base=workspace_base,
                workspace=workspace,
                plane=str(args.get("plane") or "room"),
                dot=args.get("dot"),
                model=args.get("model"),
                effort=args.get("effort"),
                service_tier=args.get("service_tier"),
                context_window=cw,
                ephemeral=bool(args.get("ephemeral", False)),
                fallback_plane=str(args.get("fallback_plane") or "none"),
                allow_cross_profile=bool(args.get("allow_cross_profile", False))
                and ctx.profile_ctx.allow_cross_profile,
                timeout=timeout,
                allow_danger_sandbox=self.allow_danger_sandbox,
                cancel_event=ctx.cancel_event,
                on_progress=_prog,
            )

        def h_dot_supervise(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            root = self._supervise_root
            if root is None or not self._supervise_enabled() or "profile" in args:
                raise ValidationError("Unknown tool: 'dot_supervise'. Check tools/list.")
            from .supervise_store import checkpoint

            profile = ctx.profile_ctx
            active = getattr(profile, "active", None) or getattr(profile, "active_profile", profile)
            home = getattr(active, "codex_home", None) or getattr(active, "home", None)
            if not isinstance(home, Path) or not home.is_absolute():
                raise ValidationError("Active profile home is unavailable.")
            try:
                with checkpoint(home, root, args) as (s, save):
                    if args["action"] != "status" and s["phase"] != "done":
                        from .supervise import execute

                        execute(_bundle(args, ctx).sessions, s, save, ctx.cancel_event)
                    return {
                        "job_id": s["job_id"],
                        **(
                            {"test_execution": "tests not run"}
                            if args["action"] == "run" and bridge_env.get("DOT_BRIDGE_PODMAN") != "1"
                            else {}
                        ),
                        "phase": s["phase"],
                        "round": s["round"],
                        "pending": len(s["pending"]),
                        "results": [
                            {
                                "id": r["id"],
                                "project_id": r["project_id"],
                                "round": r["round"],
                                "ok": r["ok"],
                                "summary": redact_text(r["summary"]),
                                "tests": redact_text(r["tests"]),
                            }
                            for r in s["results"]
                        ],
                        "usage": {
                            k: v
                            for k, v in s["usage"].items()
                            if k in ("input_tokens", "output_tokens", "total_tokens", "missing")
                        },
                        "report": redact_text(s["report"]),
                    }
            except CancelledError:
                raise
            except BlockingIOError:
                raise ValidationError("Job busy. Retry after the current run.", code="busy") from None
            except ValueError as exc:
                message = str(exc)
                if message == "Unknown job":
                    raise ValidationError("Unknown job. Check the job ID.", code="unknown_id") from None
                if message == "Job already exists":
                    raise ValidationError("Job already exists. Use resume.", code="duplicate_job") from None
                if message == "Missing or unsafe directory":
                    raise ValidationError(
                        "Check the workspace root and project directories.", code="workspace_missing"
                    ) from None
                raise ValidationError("Invalid dot_supervise arguments, checkpoint or protocol.") from None
            except Exception:
                raise RuntimeError("dot_supervise execution failed.") from None

        supervise_tools: list[ToolSpec] = []
        if self._supervise_enabled():
            supervise_tools.append(
                ToolSpec(
                    "dot_supervise",
                    "Run requires objective and 1-4 project_ids. Resume or inspect job "
                    "status. Each project writes to its own scratch folder. No automatic merges. "
                    + ("Tests available." if bridge_env.get("DOT_BRIDGE_PODMAN") == "1" else "Tests unavailable."),
                    {
                        "action": {"type": "string", "enum": ["run", "resume", "status"]},
                        "job_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$"},
                        "objective": {"type": "string"},
                        "project_ids": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 4,
                            "uniqueItems": True,
                            "items": {"type": "string", "pattern": "^(?!svlead-)[A-Za-z0-9][A-Za-z0-9_-]{0,47}$"},
                        },
                    },
                    ("action", "job_id"),
                    write_safe,
                    h_dot_supervise,
                )
            )

        def h_dot_project_fanout(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            workspace_base, workspace = _workspace_options(args, ctx, self.allowed_file_root)
            b = _bundle(args, ctx)
            assert b.sessions is not None
            tasks = args.get("tasks")
            if not isinstance(tasks, list):
                raise ValidationError("tasks must be an array of {project_id, prompt} objects.")
            max_workers = _as_int(args.get("max_workers"), "max_workers", default=6, minimum=1, maximum=8)
            timeout = _as_float(
                args.get("timeout"),
                "timeout",
                default=DEFAULT_PROJECT_TIMEOUT,
                minimum=1.0,
                maximum=MAX_PROJECT_TIMEOUT,
            )
            return gateway_call(
                ctx,
                args,
                b.sessions.fanout,
                tasks,
                workspace_base=workspace_base,
                workspace=workspace,
                max_workers=max_workers,
                default_plane=str(args.get("plane") or "room"),
                default_model=args.get("model"),
                default_effort=args.get("effort"),
                default_fallback_plane=str(args.get("fallback_plane") or "none"),
                on_phase=lambda pid, phase: ctx.emit_progress(1, None, f"{pid} {phase}"),
                allow_cross_profile=bool(args.get("allow_cross_profile", False))
                and ctx.profile_ctx.allow_cross_profile,
                timeout=timeout,
                allow_danger_sandbox=self.allow_danger_sandbox,
                cancel_event=ctx.cancel_event,
            )

        def h_dot_project_list(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            items = b.sessions.list_projects()
            return {"projects": items, "count": len(items)}

        def h_dot_project_status(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            return b.sessions.status(str(args["project_id"]))

        def h_dot_project_reset(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            return b.sessions.reset(
                str(args["project_id"]),
                archive_remote=bool(args.get("archive_remote", True)),
            )

        def h_dot_project_archive(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            return b.sessions.archive(
                str(args["project_id"]),
                remove_record=bool(args.get("remove", False)),
            )

        def h_dot_analytics(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            if args.get("include_history") or args.get("include_breakdown"):
                require_usage_read(args, ctx)
            b = _bundle(args, ctx)
            assert b.ledger is not None
            out = b.ledger.summarize(
                since=args.get("since"),
                project=args.get("project"),
                group_by=args.get("group_by"),
            )
            if args.get("group_by") == "client" and not args.get("project"):
                from .usage_report import reported_gateway_client_hours

                http = ctx.http_client is not None
                gateway_profile = self.profile_ctx if http else ctx.profile_ctx.resolve_target(args.get("profile"))
                out["gateway_client_hours"] = reported_gateway_client_hours(
                    gateway_profile.codex_home, args.get("since"), http=http
                )
            attach_usage_sources(
                out, b.backend, history=args.get("include_history"), breakdown=args.get("include_breakdown")
            )
            return out

        def h_dot_quota(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            from .mcp_compute import visible_leases
            from .slot_holders import scoped_quota

            import httpx

            from . import dot_limits, network

            require_usage_read(args, ctx)
            home = ctx.profile_ctx.resolve_target(args.get("profile")).codex_home
            try:
                b = _bundle(args, ctx)
                assert b.quota is not None
                report = b.quota.snapshot(
                    include_history=bool(args.get("include_history", False)),
                    include_breakdown=bool(args.get("include_breakdown", False)),
                    include_flags=bool(args.get("include_flags", False)),
                )
            except (httpx.TransportError, OSError, BridgeError) as exc:
                fault = network.failure(exc)
                if not fault or isinstance(exc, BridgeError) and exc.code == "reauth_required":
                    raise
                report = {
                    "dot": dot_limits.snapshot(home, redact_members=ctx.http_client is not None),
                    "codex_error": fault["fault_code"],
                    "message": "Live Codex quota is unavailable. Check the connection and call dot_quota again.",
                }
            if "dot" not in report:
                return report
            owned = visible_leases(self, ctx, home=home)
            return dict(report, dot=scoped_quota(report["dot"], owned, http=ctx.http_client is not None))

        def _exec_log_dir(args: dict[str, Any], ctx: CallContext) -> Path:
            target = ctx.profile_ctx.resolve_target(args.get("profile"))
            return default_exec_log_dir(target.codex_home)

        def h_dot_exec_agents(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            days = _as_int(args.get("days"), "days", default=3, minimum=1, maximum=30)
            return summarize_agents(_exec_log_dir(args, ctx), days=days)

        def h_dot_exec_activity(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            days = _as_int(args.get("days"), "days", default=3, minimum=1, maximum=30)
            limit = _as_int(args.get("limit"), "limit", default=50, minimum=1, maximum=500)
            return get_agent_activity(_exec_log_dir(args, ctx), str(args["thread_id"]), limit=limit, days=days)

        def h_dot_exec_command_output(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            days = _as_int(args.get("days"), "days", default=3, minimum=1, maximum=30)
            max_chars = _as_int(args.get("max_chars"), "max_chars", default=32_768, minimum=256, maximum=262_144)
            return get_command_output(
                _exec_log_dir(args, ctx), str(args["tool_call_id"]), days=days, max_chars=max_chars
            )

        def h_dot_exec_kill(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            # log_dir lets the kill reach the live proxy's control endpoint first (protocol-level
            # process/terminate); the process-tree scan still runs as the fallback.
            return find_and_kill_dot_processes(
                str(args["thread_id"]),
                tool_call_id=args.get("tool_call_id"),
                dry_run=bool(args.get("dry_run", False)),
                log_dir=_exec_log_dir(args, ctx),
            )

        specs = [
            ToolSpec(
                "dot_list",
                "List ChatGPT Dots on the active account.",
                {"refresh": {"type": "boolean"}, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_list,
            ),
            ToolSpec(
                "dot_send",
                "Send a message or attachments to a Dot room.",
                {
                    "text": {"type": "string"},
                    "dot": DOT_PROP,
                    "reply_to": {"type": "string"},
                    "attachments": {"type": "array", "items": {"type": "object"}},
                    "idempotency_token": {"type": "string"},
                    "profile": PROFILE_PROP,
                },
                (),
                write_safe,
                h_dot_send,
            ),
            ToolSpec(
                "dot_read",
                "Read messages from a Dot room, optionally waiting via WebSocket push.",
                {
                    "dot": DOT_PROP,
                    "limit": {"type": "integer"},
                    "after": {"type": "string"},
                    "before": {"type": "string"},
                    "around": {"type": "string"},
                    "reply_root_message_id": {"type": "string"},
                    "wait_seconds": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_read,
            ),
            ToolSpec(
                "dot_react",
                "Add or remove an emoji reaction on a Dot room message.",
                {
                    "message_id": {"type": "string"},
                    "reaction": {"type": "string"},
                    "remove": {"type": "boolean"},
                    "dot": DOT_PROP,
                    "attachment_id": {"type": "string"},
                    "attachment_part_id": {"type": "string"},
                    "profile": PROFILE_PROP,
                },
                ("message_id", "reaction"),
                write_idem,
                h_dot_react,
            ),
            ToolSpec(
                "dot_mark_read",
                "Mark a Dot room read up to an ISO-8601 UTC timestamp.",
                {"dot": DOT_PROP, "last_read_at": {"type": "string"}, "profile": PROFILE_PROP},
                (),
                write_idem,
                h_dot_mark_read,
            ),
            ToolSpec(
                "dot_upload_file",
                "Upload a local file (within server allowed root) to a Dot room.",
                {"path": {"type": "string", "minLength": 1}, "dot": DOT_PROP, "profile": PROFILE_PROP},
                ("path",),
                write_safe,
                h_dot_upload_file,
            ),
            ToolSpec(
                "dot_download_file",
                "Download a file attachment from a Dot room into the server allowed root.",
                {
                    "file_id": {"type": "string"},
                    "dest_path": {"type": "string"},
                    "max_bytes": {"type": "integer"},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("file_id", "dest_path"),
                destructive,
                h_dot_download_file,
            ),
            ToolSpec(
                "dot_elicitation_get",
                "Inspect an interactive card or elicitation on a Dot message.",
                {"message_id": {"type": "string"}, "dot": DOT_PROP, "profile": PROFILE_PROP},
                ("message_id",),
                ro,
                h_dot_elicitation_get,
            ),
            ToolSpec(
                "dot_elicitation_respond",
                "Submit an approval or form response to a Dot elicitation.",
                {
                    "message_id": {"type": "string"},
                    "response": {"type": "object"},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("message_id", "response"),
                destructive,
                h_dot_elicitation_respond,
            ),
            ToolSpec(
                "dot_threads",
                "List Codex threads owned by a Dot, look up a Dot by thread_id, or fetch its root thread.",
                {
                    "dot": DOT_PROP,
                    "thread_id": {"type": "string"},
                    "root_only": {"type": "boolean"},
                    "limit": {"type": "integer"},
                    "cursor": {"type": "string"},
                    "include_hidden": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_threads,
            ),
            ToolSpec(
                "dot_start_thread",
                "Start a new thread owned by a Dot.",
                {"dot": DOT_PROP, "body": {"type": "object"}, "profile": PROFILE_PROP},
                (),
                write_safe,
                h_dot_start_thread,
            ),
            ToolSpec(
                "dot_computers",
                "List local and shareable computers linked to a Dot.",
                {
                    "dot": DOT_PROP,
                    "include_cloud": {"type": "boolean"},
                    "include_shareable_computers": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_computers,
            ),
            ToolSpec(
                "dot_computer_action",
                "Connect, replace or disconnect one of a Dot's computers.",
                {
                    "environment_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["connect", "connect-and-replace", "disconnect"]},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("environment_id", "action"),
                destructive,
                h_dot_computer_action,
            ),
            ToolSpec(
                "dot_cloud_computer_status",
                "Read the cloud/local runtime environment status for a Dot.",
                {"dot": DOT_PROP, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_environment_status,
            ),
            ToolSpec(
                "dot_cloud_computer_action",
                "Wake or recreate a Dot environment.",
                {
                    "action": {"type": "string", "enum": ["wake", "recreate"]},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("action",),
                destructive,
                h_dot_environment_action,
            ),
            ToolSpec(
                "dot_runtime_action",
                "Pause or resume a Dot runtime.",
                {
                    "action": {"type": "string", "enum": ["pause", "resume"]},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("action",),
                # Worst case: a pause may stop work in progress, which resume need not restore.
                destructive,
                h_dot_runtime_action,
            ),
            ToolSpec(
                "dot_automations",
                "List automations configured on a Dot.",
                {
                    "dot": DOT_PROP,
                    "limit": {"type": "integer"},
                    "cursor": {"type": "string"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_automations,
            ),
            ToolSpec(
                "dot_automation_action",
                "Update status or remove a Dot automation.",
                {
                    "action": {"type": "string", "enum": ["set_status", "remove"]},
                    "payload": {
                        "type": "object",
                        "description": "For remove, pass id from dot_automations. For set_status, pass id and status. "
                        "Check any field details in the error.",
                    },
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("action", "payload"),
                destructive,
                h_dot_automation_action,
            ),
            ToolSpec(
                "dot_activity",
                "List Dot activity topics or items inside a specific topic.",
                {"dot": DOT_PROP, "topic_id": {"type": "string"}, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_activity,
            ),
            ToolSpec(
                "dot_plugins",
                "List installed plugins visible to this profile's sign-in.",
                {
                    "dot": {"type": "string", "description": "Validate this Dot without filtering the list."},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_plugins,
            ),
            ToolSpec(
                "dot_usage",
                "Read ChatGPT/Codex usage quota from /wham/usage with optional history and breakdowns.",
                {
                    "include_credits": {"type": "boolean"},
                    "include_history": {"type": "boolean"},
                    "include_breakdown": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_usage,
            ),
            ToolSpec(
                "dot_models",
                "List Codex Cloud models merged with /wham/models context windows and supported efforts.",
                {"include_hidden": {"type": "boolean"}, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_models,
            ),
            ToolSpec(
                "dot_delegate",
                "Delegate to the persistent Dot room (default) or an isolated subagent (Codex credit opt-in).",
                {
                    "task": {"type": "string", "minLength": 1},
                    "name": {"type": "string", "minLength": 1},
                    "ephemeral": {"type": "boolean"},
                    "queue_timeout": {"type": "number", "minimum": 0, "maximum": 120},
                    "dot": DOT_PROP,
                    "mode": {"type": "string", "enum": ["room", "subagent"], "default": "room"},
                    "wait": {"type": "boolean", "default": True},
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "context_window": WINDOW,
                    "service_tier": {"type": "string"},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("task",),
                write_safe,
                h_dot_delegate,
            ),
            ToolSpec(
                "dot_delegate_status",
                "Poll or wait for the status of an active or completed delegation.",
                {
                    "id": {"type": "string", "minLength": 1},
                    "wait": {"type": "boolean", "default": False},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("id",),
                ro,
                h_dot_delegate_status,
            ),
            ToolSpec(
                "dot_delegate_wait_any",
                "Poll in input order by default. Wait up to 120 seconds. Repeat with remaining IDs for more answers.",
                {
                    "ids": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "minItems": 1,
                        "maxItems": 32,
                    },
                    "timeout": {"type": "number", "minimum": 0, "maximum": 120, "default": 0},
                    "profile": PROFILE_PROP,
                },
                ("ids",),
                ro,
                h_dot_delegate_wait_any,
            ),
            ToolSpec(
                "dot_delegate_cancel",
                "Cancel an active delegation and interrupt its backend turn.",
                {"id": {"type": "string"}, "profile": PROFILE_PROP},
                ("id",),
                destructive,
                h_dot_delegate_cancel,
            ),
            *supervise_tools,
            ToolSpec(
                "dot_project_run",
                "Run a project in a shared Dot room or a subagent session.",
                {
                    "workspace": WORKSPACE_PROP,
                    "project_id": {"type": "string"},
                    "prompt": {"type": "string"},
                    "plane": PLANE_PROP,
                    "dot": DOT_PROP,
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "service_tier": {"type": "string"},
                    "context_window": WINDOW,
                    "ephemeral": {"type": "boolean"},
                    "fallback_plane": {"type": "string", "enum": ["none", "room"]},
                    "allow_cross_profile": {"type": "boolean"},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("project_id", "prompt"),
                write_safe,
                h_dot_project_run,
            ),
            ToolSpec(
                "dot_project_fanout",
                "Execute turns across multiple projects in parallel.",
                {
                    "workspace": WORKSPACE_PROP,
                    "tasks": {"type": "array", "items": TASK, "minItems": 1, "maxItems": 32},
                    "max_workers": {"type": "integer"},
                    "plane": PLANE_PROP,
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "fallback_plane": {"type": "string", "enum": ["none", "room"]},
                    "allow_cross_profile": {"type": "boolean"},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("tasks",),
                write_safe,
                h_dot_project_fanout,
            ),
            ToolSpec(
                "dot_project_list",
                "List registered persistent project sessions for the active profile.",
                {"profile": PROFILE_PROP},
                (),
                ro,
                h_dot_project_list,
            ),
            ToolSpec(
                "dot_project_status",
                "Inspect one project session and its aggregated local token analytics.",
                {"project_id": {"type": "string"}, "profile": PROFILE_PROP},
                ("project_id",),
                ro,
                h_dot_project_status,
            ),
            ToolSpec(
                "dot_project_reset",
                "Reset a project session, optionally archiving its remote cloud thread.",
                {"project_id": {"type": "string"}, "archive_remote": {"type": "boolean"}, "profile": PROFILE_PROP},
                ("project_id",),
                destructive,
                h_dot_project_reset,
            ),
            ToolSpec(
                "dot_project_archive",
                "Archive a project session and its remote cloud thread.",
                {"project_id": {"type": "string"}, "remove": {"type": "boolean"}, "profile": PROFILE_PROP},
                ("project_id",),
                destructive,
                h_dot_project_archive,
            ),
            ToolSpec(
                "dot_analytics",
                "Summarize usage, quota and latency. Group by client for hourly counts.",
                {
                    "since": {"type": "string"},
                    "project": {"type": "string"},
                    "group_by": {
                        "type": "string",
                        "enum": [
                            "model",
                            "project",
                            "profile",
                            "plane",
                            "effort",
                            "day",
                            "host",
                            "account",
                            "pool",
                            "surface",
                            "client",
                        ],
                    },
                    "include_history": {"type": "boolean"},
                    "include_breakdown": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_analytics,
            ),
            ToolSpec(
                "dot_quota",
                "Show reported Codex credit windows from backend-api usage, ASB or response headers, and "
                "locally observed Dot worker and room signals for this profile. Member or workspace "
                "scope is not measured.",
                {
                    "include_history": {"type": "boolean"},
                    "include_breakdown": {"type": "boolean"},
                    "include_flags": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_quota,
            ),
            ToolSpec(
                "dot_exec_agents",
                "Summarize Plane 3 local exec-server agent threads, running commands, and file/HTTP activity.",
                {"days": {"type": "integer", "minimum": 1, "maximum": 30}, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_exec_agents,
            ),
            ToolSpec(
                "dot_exec_activity",
                "Inspect recent Plane 3 exec-server commands, file operations, and exits for one thread_id.",
                {
                    "thread_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    "days": {"type": "integer", "minimum": 1, "maximum": 30},
                    "profile": PROFILE_PROP,
                },
                ("thread_id",),
                ro,
                h_dot_exec_activity,
            ),
            ToolSpec(
                "dot_exec_command_output",
                "Read bounded redacted stdout/stderr and exit code for one Plane 3 exec-server tool_call_id.",
                {
                    "tool_call_id": {"type": "string"},
                    "days": {"type": "integer", "minimum": 1, "maximum": 30},
                    "max_chars": {"type": "integer", "minimum": 256, "maximum": 262144},
                    "profile": PROFILE_PROP,
                },
                ("tool_call_id",),
                ro,
                h_dot_exec_command_output,
            ),
            ToolSpec(
                "dot_exec_kill",
                "Find and optionally tree-terminate local exec-server child processes tagged with CODEX_THREAD_ID.",
                {
                    "thread_id": {"type": "string"},
                    "tool_call_id": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                ("thread_id",),
                destructive,
                h_dot_exec_kill,
            ),
        ]
        if self.tool_set == "full":
            specs.extend(self._env_tools(ro, destructive))
            from .mcp_compute import compute_tool_specs  # R2: the full set also serves compute_*

            specs.extend(compute_tool_specs(self, ToolSpec, ro, destructive))
            specs.append(
                ToolSpec(
                    "dot_delegate_list",
                    "List this profile's recent background or saved delegations.",
                    {"profile": PROFILE_PROP},
                    (),
                    {**ro, "openWorldHint": False},
                    lambda args, ctx: {"workers": _bundle(args, ctx).delegates.recent()},
                )
            )
        return {spec.name: protect_tool(spec, _bundle) for spec in [*specs, *named]}


ENV_TARGET_PROPS: dict[str, Any] = {
    "worker": {
        "type": "string",
        "description": "Lease handle, or a container Dot worker's name, key or key-hash prefix.",
    },
    "target": {
        "type": "string",
        "enum": ["dot-workspace", "pc"],
        # env_access.PC_VERBS. The value stays in every schema: it is an old one, and the refusal says why.
        "description": "dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.",
    },
}
ENV_CAP_PROP = {
    "type": "integer",
    "minimum": 1,
    "maximum": _env_limits.MAX_OUTPUT_CAP,
    "description": f"Bytes returned (default {_env_limits.DEFAULT_OUTPUT_CAP}).",
}


def _env_access(dispatcher: Any, args: dict[str, Any], ctx: Any) -> Any:
    from .env_access import _HANDLE, open_target

    worker = args.get("worker")
    if bool(worker) == bool(args.get("target")):
        raise ValidationError(
            "Give worker or target, exactly one of them. worker is a lease handle or the name of a worker. "
            "tools/list shows the values of target for this tool."
        )
    if worker and not args.get("target") and _HANDLE.fullmatch(worker):
        lease = dispatcher._owned_lease(ctx, worker)
        manager = lease.manager
        return open_target(manager.home, manager.backend, manager.asb, worker=worker, owner=lease.owner)
    elif worker and not args.get("target"):
        if dispatcher.tool_set == "compute":
            # R2: tool set compute has no worker_* workers; only env_start handles and targets resolve.
            raise ValidationError("In tool set compute, worker takes an env_start handle (env-...) or use target.")
        from .dots_workers import worker_key
        from .worker_plane import key_hash

        team = dispatcher._agent_team(ctx)
        with team.lock:
            path = team._path(worker)
            if path.exists():
                row = team._load(path)
                worker = worker_key(row, row["helpers"][0])
            else:
                # Resolve aliases against this principal's generations before
                # consulting the shared worker registry.
                prefix = re.fullmatch("[0-9a-f]{8,64}", worker)
                matches = [
                    (r, key)
                    for r in team._rows()
                    for helper in r["helpers"]
                    if (key := worker_key(r, helper)) == worker or (prefix and key_hash(key).startswith(worker))
                ]
                if len(matches) != 1:
                    raise team._unknown(worker)
                row, worker = matches[0]
        if (row.get("released") or {}).get("slot") == "released" and row.get("status") in ("completed", "needs_input"):
            raise BridgeError(
                "The worker released its container. Start a new managed worker with worker_spawn.",
                code="cloud_env_expired",
            )
        if (
            row
            and (row.get("environment") or {}).get("mode") == "managed"
            and row.get("status") in ("queued", "running")
        ):
            phase = row.get("phase")
            if row["status"] == "queued" or phase == "preparing cloud environment" or not row.get("workers"):
                status = (
                    "queued"
                    if row["status"] == "queued"
                    else "preparing"
                    if phase == "preparing cloud environment"
                    else "connecting"
                )
                raise BridgeError(
                    f"The managed worker is {status}. Check worker_list and retry.",
                    code="environment_not_ready",
                    details={
                        "status": status,
                        "phase": phase or status,
                        "retry_after_s": row.get("retry_after_s") or 5,
                    },
                )
    bundle = dispatcher._get_clients(ctx.profile_ctx)
    return open_target(ctx.profile_ctx.codex_home, bundle.backend, bundle.asb, worker=worker, target=args.get("target"))


def _env_tool_specs(dispatcher: Any, ro: dict[str, Any], destructive: dict[str, Any]) -> list[ToolSpec]:
    """Agent-free EnvironmentService tools (full tool set only). Every call is audited locally.

    env_exec runs any command and env_write overwrites files, so both are destructive: a client that
    auto-approves non-destructive tools must still ask before them.
    """

    def h_exec(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        from .agents import require_inputs_ready

        access = _env_access(dispatcher, args, ctx)
        require_inputs_ready(access)
        return access.exec(
            args.get("argv"),
            cwd=args.get("cwd"),
            timeout_ms=args.get("timeout_ms"),
            output_bytes_cap=args.get("output_bytes_cap"),
        )

    def h_read(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        return _env_access(dispatcher, args, ctx).read(str(args["path"]), output_bytes_cap=args.get("output_bytes_cap"))

    def h_write(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        import base64

        has_text, has_b64 = isinstance(args.get("text"), str), isinstance(args.get("data_base64"), str)
        if has_text == has_b64:
            raise ValidationError("Give exactly one of text or data_base64.")
        try:
            data = args["text"].encode("utf-8") if has_text else base64.b64decode(args["data_base64"], validate=True)
        except ValueError as exc:
            raise ValidationError("data_base64 is not valid base64.") from exc
        return _env_access(dispatcher, args, ctx).write(str(args["path"]), data)

    def h_status(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        from .cloud_env import PHASE_STOPPED, connection_status

        status = {}
        try:
            from .env_access import _HANDLE

            worker = args.get("worker")
            if worker and not args.get("target") and _HANDLE.fullmatch(worker):
                try:
                    lease = dispatcher._owned_lease(ctx, worker)
                except BridgeError:
                    if released := environments(ctx).released_status(worker, owner=dispatcher._env_owner(ctx)):
                        return released
                    raise
                if pending := lease.manager.pending_status(worker, owner=lease.owner):
                    return pending
            access = _env_access(dispatcher, args, ctx)
            status = connection_status(access.status())
            if status.get("status") in ("connecting", "disconnected") or status.get("phase") in PHASE_STOPPED:
                return status
            return {**status, "info": access.info()}
        except BridgeError as exc:
            if exc.code == "environment_not_ready" and exc.details.get("status"):
                return exc.details
            if args.get("target") == "dot-workspace" or exc.code not in ("cloud_env_offline", "environment_not_ready"):
                raise
            return {**status, "status": "connecting", "phase": "starting", "retry_after_s": retry_seconds(exc, 5)}

    def dot_workspace(handler):
        """Probe the Dot only for explicit offline or ambiguous service failures."""

        def run(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
            try:
                return handler(args, ctx)
            except BridgeError as exc:
                if args.get("target") != "dot-workspace":
                    raise
                status_code = upstream_status(exc)
                if exc.code != "cloud_env_offline" and (
                    exc.code not in UPSTREAM_GENERIC_CODES
                    or (status_code is not None and status_code < 500 and status_code != 408)
                ):
                    raise
                try:
                    state = dispatcher._get_clients(ctx.profile_ctx).backend.environment_status()
                except BridgeError:
                    raise exc from None
                status = str(state.get("status") or "").strip().lower() if isinstance(state, dict) else ""
                if status == "connecting":
                    busy = BridgeError(agent_spec.error_text("cloud_env_connecting"), code="cloud_env_connecting")
                    busy.retry_after = retry_seconds(exc, 5)
                    raise busy from exc
                if status in DOT_WORKSPACE_OFFLINE:
                    raise WorkspaceOfflineError(
                        f"The Dot workspace is {status}. {failure_for('workspace_offline').recovery}"
                    ) from exc
                raise

        return run

    def environments(ctx):
        from .env_access import Environments

        bundle = dispatcher._get_clients(ctx.profile_ctx)
        return Environments(ctx.profile_ctx.codex_home, bundle.backend, bundle.asb)

    def h_start(args, ctx):
        from .agents import on_delivery

        owner = dispatcher._env_owner(ctx)
        manager = environments(ctx)
        if "adopt_worker" in args:
            if ctx.http_client is not None or args.get("draft"):
                raise ValidationError("Adoption needs local stdio. Call env_start with only adopt_worker on stdio.")
            result = manager.adopt(args["adopt_worker"], owner)
        else:
            result = manager.start(
                draft=args.get("draft", False),
                cancel=ctx.cancel_event,
                owner=owner,
                transferable=ctx.http_client is None,
            )
        worker = result["worker"]
        lease = _EnvironmentLease(worker, manager, owner)

        def rollback():
            if result.get("adopted"):
                manager.undo_adoption(worker, owner)
            else:
                lease.close()

        def settle(success):
            if success and not ctx.cancel_event.is_set():
                return
            with dispatcher._team_lock:
                if dispatcher._standalone.get(dispatcher._lease_key(ctx, worker)) is not lease:
                    return
                del dispatcher._standalone[dispatcher._lease_key(ctx, worker)]
            rollback()

        with dispatcher._team_lock:
            if not dispatcher._closed and not ctx.cancel_event.is_set():
                dispatcher._standalone[dispatcher._lease_key(ctx, worker)] = lease
                on_delivery(settle)
                return result
        rollback()
        raise BridgeError("Environment startup cancelled.", code="cancelled")

    def h_stop(args, ctx):
        worker = args["worker"]
        try:
            lease = dispatcher._owned_lease(ctx, worker)
        except BridgeError as exc:
            if exc.code != "unknown_id":
                raise
            # Failed starts never entered the standalone map. Only stop can use this fallback.
            manager = environments(ctx)
            record = manager.record(worker) or {}
            if record.get("state") != "cleanup_pending":
                raise
            return manager.stop(
                worker,
                owner=dispatcher._env_owner(ctx),
                pending_only=True,
                setup_owner=dispatcher._agent_team(ctx).session
                if record.get("setup_owner") and dispatcher.tool_set != "compute"  # R2: tool set compute has no team
                else None,
            )
        result = lease.manager.stop(worker, owner=lease.owner)
        lease.manager.release_owner()
        with dispatcher._team_lock:
            if dispatcher._standalone.get(dispatcher._lease_key(ctx, worker)) is lease:
                del dispatcher._standalone[dispatcher._lease_key(ctx, worker)]
        return result

    return [
        ToolSpec(
            "env_start",
            "Start a lease without a model turn (fork, or draft=true). Container quota usage is "
            "unmeasured. Pass its handle as worker to env_* calls and env_stop. "
            "Stdio drafts end at session close.",
            {
                "draft": {
                    "type": "boolean",
                    "description": "Use a separate draft slot on a configuration you own. Stop it with env_stop.",
                },
                "adopt_worker": {
                    "type": "string",
                    "pattern": "^env-[a-f0-9]{32}$",
                    "description": "Local stdio only. Take over a CLI opt-in or a lease after its stdio process exits.",
                },
            },
            (),
            destructive,
            h_start,
        ),
        ToolSpec(
            "env_stop",
            "Archive or discard a standalone environment and verify termination.",
            {
                "worker": {
                    "type": "string",
                    "pattern": "^env-[a-f0-9]{32}$",
                    "description": "Lease handle from env_start.",
                }
            },
            ("worker",),
            destructive,
            h_stop,
        ),
        ToolSpec(
            "env_exec",
            "Run one command (argv) directly in a cloud environment, with no agent. Returns exit_code, stdout "
            "and stderr (capped).",
            {
                **ENV_TARGET_PROPS,
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "cwd": {"type": "string", "description": "Absolute directory (worker default /workspace)."},
                "timeout_ms": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": _env_limits.MAX_TIMEOUT_MS,
                    "default": _env_limits.DEFAULT_TIMEOUT_MS,
                },
                "output_bytes_cap": ENV_CAP_PROP,
            },
            ("argv",),
            destructive,
            dot_workspace(h_exec),
        ),
        ToolSpec(
            "env_read",
            "Read one file from a cloud environment: UTF-8 text, or base64 for binary data (capped).",
            {**ENV_TARGET_PROPS, "path": {"type": "string"}, "output_bytes_cap": ENV_CAP_PROP},
            ("path",),
            ro,
            dot_workspace(h_read),
        ),
        ToolSpec(
            "env_write",
            "Write one file in a cloud environment (text or data_base64). Written through a partial file, "
            "verified by sha256, then renamed into place.",
            {
                **ENV_TARGET_PROPS,
                "path": {"type": "string"},
                "text": {"type": "string"},
                "data_base64": {"type": "string"},
            },
            ("path",),
            destructive,
            dot_workspace(h_write),
        ),
        ToolSpec(
            "env_status",
            "Status, phase, shell and working directory of a cloud environment (also target=pc).",
            dict(ENV_TARGET_PROPS),
            (),
            ro,
            dot_workspace(h_status),
        ),
    ]


def _compute_instructions() -> str:
    from .mcp_compute import INSTRUCTIONS

    return INSTRUCTIONS


# Tools whose result carries worker text: (field holder kind). Some MCP clients (Claude Code) show
# structuredContent instead of content, so the answer stays in BOTH: `text` in structuredContent (each
# ready row keeps its own), and content leads with the answer, then one metadata line.
_ANSWER_ONE = ("worker_result", "dot_delegate_status", "dot_delegate")
_ANSWER_ROWS = ("worker_wait", "dot_delegate_wait_any")
_META_KEYS = (
    "name",
    "profile",
    "id",
    "turn",
    "batch",
    "status",
    "outcome",
    "route",
    "fallback",
    "error_code",
    "confirmed",
    "duration_ms",
    "queued_ms",
    "staging_ms",
    "turn_deadline",
    "time_left_s",
    "total_chars",
    "total_bytes",
    "eof",
    "completion_id",
    "delivery",
    "delivery_modes",
    "legacy_delivery",
    "delivery_pending",
    "first_delivered_at",
    "first_delivered_by",
    "claimed",
    "claimed_at",
    "claimed_by",
    "partial",
    "capped_at",
    "save_scope",
    "inline_incomplete",
    "batch_turn",
    "member_turn",
    "member_turns",
    "member_ready_ms",
    "batch_collection_ms",
    "selected_turn",
    "skipped_turns",
    "available_turns",
    "artifact_validation",
    "manifest_checked",
    "require_fresh",
    "allowed_unchanged",
    "unchanged_since_turn",
    "stale_outputs",
    "freshness_unknown",
    "omitted_from_earlier_turns",
    "files_incomplete",
    "repair_call",
    "missing_outputs",
    "next_offset",
    "retry_after",
    "retry_after_source",
    "retry_at",
    "retry_in_s",
    "reset_at",
    "reset_in_s",
    "observed_at",
    "age_s",
    "retry_after_s",
    "retry_after_ms",
    "newer_pending",
    "pending_turns",
    "suggested_action",
    "setup_warning",
    "note",
)


def _meta_line(row: dict[str, Any]) -> str:
    parts = []
    if "acknowledged" in row:
        parts.extend(f"{k}={row[k]}" for k in ("acknowledged", "generation_id") if k in row)
    settings = row.get("settings") or {}
    if settings.get("default_substituted_from"):
        parts.extend(
            f"{k}={settings[k]}"
            for k in ("default_substituted_from", "default_substituted_to", "reason", "refused_at")
            if k in settings
        )
    elif settings.get("substitutions"):
        parts.append("substitutions=" + _wire_json(settings["substitutions"]))
    for key in _META_KEYS:
        value = row.get(key)
        if value is None and key != "next_offset":
            continue
        if key == "next_offset" and row.get("total_chars") is None:
            continue
        parts.append(f"{key}={value if value is not None else 'none'}")
    if row.get("next_call") and not row.get("suggested_action"):
        parts.append("next_call=" + row["next_call"]["tool"])
    return " ".join(parts)


def _artifact_content(cache_for, pages):
    import base64

    remaining = agent_spec.MAX_INPUT_TOTAL_BYTES
    for page in pages:
        reasons = set()
        for item in page.get("artifacts", []):
            try:
                data = cache_for(page).read(page, item)
            except BridgeError:
                item["unavailable"] = True
                reasons.add("The bridge could not reread some files for inline delivery.")
                continue
            if len(data) > remaining:
                item["deferred"] = True
                reasons.add("Some files exceed the remaining inline size limit.")
                continue
            remaining -= len(data)
            encoded = base64.b64encode(data).decode("ascii")
            mime = item["mimeType"]
            if mime.startswith("image/"):
                yield {"type": "image", "mimeType": mime, "data": encoded}
            else:
                yield {
                    "type": "resource",
                    "resource": {"uri": "dot-bridge://artifact/" + item["id"], "mimeType": mime, "blob": encoded},
                }
        if reasons:
            page["inline_incomplete"] = True
            if page.get("status") == "completed":
                hint = "Read the files listed in written under result_root."
                page.update(
                    status="partial",
                    error=" ".join([*sorted(reasons), hint]),
                    suggested_action=hint,
                    next_call=None,
                    retry_safe=False,
                    retryable=False,
                )


def delivers(result: dict[str, Any]) -> bool:
    """Commit delivered pages even when all their turns failed. Refusals carry a code."""
    if not result.get("isError"):
        return True
    data = result.get("structuredContent")
    return isinstance(data, dict) and "code" not in data and bool(data.get("ready") or data.get("status"))


def _refusal_text(payload):
    """Mirror only public recovery fields for clients that hide structuredContent."""
    code = payload["error_code"]
    prefix = f"HTTP {payload['status_code']} ({code})." if "status_code" in payload else f"[{code}]"
    text = f"{prefix} {payload['error']}"
    if "retry_after_s" in payload:
        text += f" Wait at least {payload['retry_after_s']} seconds before retrying."
    fields = (
        "profile",
        "profile_reason",
        "retryable",
        "retry_safe",
        "request_key_reusable",
        "retry_after_s",
        "retry_after_ms",
        "error_stage",
        "correlation_id",
        "selected_turn",
        "skipped_turns",
    )
    hints = [
        f"{k}={json.dumps(payload[k]) if isinstance(payload[k], bool) else payload[k]}" for k in fields if k in payload
    ]
    if payload.get("written"):
        hints.append(f"status={payload['status']}")
        hints.append("written=" + json.dumps([item["path"] for item in payload["written"]], ensure_ascii=False))
    if hints:
        text += "\n" + " ".join(hints)
    for key in ("suggested_action", "advisory"):
        if payload.get(key) and payload[key] not in text:
            text += "\n" + payload[key]
    return text


def _reports_failure(name: str, structured: dict[str, Any]) -> bool:
    """A failed publication remains a refusal even if some files reached disk."""
    if (
        structured.get("code")
        and structured.get("error")
        and (name == "worker_result" or not (structured.get("written") or structured.get("saved_artifacts")))
    ):
        if is_worker_tool(name):
            structured["outcome"] = "refused" if structured.get("error_code") == "cyber_policy" else "rpc_failure"
        return True
    pages = structured.get("ready", []) if name == "worker_wait" else [structured]
    outcomes = set()
    for page in pages:
        if page.get("error_code") == "cyber_policy":
            page.update(outcome="refused", retry_safe=False, retryable=False)
            outcomes.add("refused")
            continue
        if not page.get("partial") and page.get("status") not in (
            "failed",
            "partial_failure",
            "cancelled",
            "outputs_incomplete",
            "interrupted",
        ):
            continue
        text = page.get("text") or ""
        error = page.get("error") or ""
        echoed = page.get("total_chars", len(text)) == len(error) and text in error
        usable = any(page.get(k) for k in ("written", "saved_artifacts", "files"))
        usable = usable or any(
            not item.get("unavailable") and item.get("available", True) for item in page.get("artifacts", [])
        )
        # A model summary cannot substitute for any of the requested files.
        if not (page.get("outputs_incomplete") or page.get("status") == "outputs_incomplete"):
            fallback = not page.get("failed_members") and text.strip() and not echoed
            usable = usable or page.get("has_answer_text", fallback)
        if not is_worker_tool(name):
            return page.get("error_code") == "orbit_daily_limit" and not usable
        # Owner loss can drop a follow-up. Remote recovery alone cannot identify who cancelled a turn.
        if page.get("outcome") == agent_spec.CANCELLED_BY_REQUEST or (
            page.get("status") == "cancelled" and page.get("follow_up") != "dropped" and not page.get("recovered")
        ):
            page["outcome"] = agent_spec.CANCELLED_BY_REQUEST
        else:
            page["outcome"] = "usable_draft" if usable else "worker_failure"
        if name != "worker_wait" or not page.get("historical"):
            outcomes.add(page["outcome"])
    if name == "worker_wait" and pages:
        counts = dict(completed=0, failed=0, cancelled=0)
        for page in pages:
            if page.get("historical") and not structured.get("batch_counts"):
                continue
            for member in page.get("assignments") or [page]:
                status = member.get("status")
                if member.get("outputs_incomplete") or status == "outputs_incomplete":
                    counts["outputs_incomplete"] = counts.get("outputs_incomplete", 0) + 1
                    counts["failed"] += 1
                elif status == "needs_input":
                    key = "needs_input" if member.get("question_current", True) else "historical_questions"
                    counts[key] = counts.get(key, 0) + 1
                elif status in counts:
                    counts[status] += 1
                elif status in ("interrupted", "partial_failure"):
                    counts["failed"] += 1
        if totals := structured.get("batch_counts"):
            structured["delivery_counts"] = counts
            counts = totals.copy()
            if counts["failed"]:
                structured["status"] = "partial_failure" if counts["completed"] else "failed"
        structured["counts"] = counts
        if (totals or any(p.get("historical") for p in pages)) and counts["completed"] == sum(counts.values()) > 0:
            structured.update(status="completed", outcome="completed")
            return False
        if structured.get("question") or counts.get("needs_input"):
            structured["status"] = "needs_input"
        elif counts.get("outputs_incomplete"):
            structured["status"] = "outputs_incomplete"
        elif counts.get("historical_questions") and counts["completed"]:
            structured.setdefault("status", "completed")
        if counts["completed"] and (counts["failed"] or counts["cancelled"]):
            structured["outcome"] = "mixed"
            return False
    if outcomes:
        priority = ("refused", "usable_draft", "worker_failure", agent_spec.CANCELLED_BY_REQUEST)
        structured["outcome"] = next(outcome for outcome in priority if outcome in outcomes)
        if structured["outcome"] == "refused":
            structured.update(retry_safe=False, retryable=False)
    return False


def _project_retries(page, tools, seen, path="#", *, text_only=False):
    """Keep one executable retry per structured reply and point duplicate guidance to it."""
    if isinstance(page, list):
        return [_project_retries(row, tools, seen, f"{path}/{i}", text_only=text_only) for i, row in enumerate(page)]
    if not isinstance(page, dict):
        return page
    page = page.copy()
    field = "next_call" if page.get("next_call") else "next_call_template"
    call = page.get(field) or {}
    tool = call.get("tool") if isinstance(call, dict) else None
    if tool in ("worker_spawn", "worker_send") and isinstance(call.get("arguments"), dict):
        args = call["arguments"].copy()
        missing = list(call.get("required", ()))
        unsupported = []
        for key, value in list(args.items()):
            schema = tools[tool].properties.get(key) if tool in tools else None
            try:
                if schema is None:
                    raise ValidationError("Option unavailable on this transport.")
                check(value, schema)
            except ValidationError:
                del args[key]
                unsupported.append(key)
                missing.append(key)
        if missing:
            page.update(
                next_call=None,
                next_call_template=dict(call, arguments=args, template=True, required=list(dict.fromkeys(missing))),
            )
            if unsupported:
                page["next_call_template"]["unsupported_here"] = unsupported
        elif field == "next_call" and "request_key" in args:
            identity = json.dumps(call, sort_keys=True)
            if identity in seen and (text_only or not page.get("pending_operations")):
                page["next_call"] = None
                page["next_call_ref"] = seen[identity]
                if text_only:
                    supplied = {k: v for k, v in args.items() if k not in ("prompt", "message", "assignments")}
                    page["next_call_template"] = dict(
                        tool=tool, arguments=supplied, template=True, required=sorted(args.keys() - supplied.keys())
                    )
            elif page.get("retry_safe") or "proof" in page:
                seen[identity] = path + "/next_call"
    for key in (
        "ready",
        "agents",
        "workers",
        "pending",
        "assignments",
        "member_actions",
        "unsent_members",
        "recovery_summary",
        "files_to_rescue",
        "details",
    ):
        if key in page:
            page[key] = _project_retries(page[key], tools, seen, f"{path}/{key}", text_only=text_only)
    if isinstance(states := page.get("assignment_status"), dict):
        page["assignment_status"] = {
            name: _project_retries(row, tools, seen, f"{path}/assignment_status/{name}", text_only=text_only)
            for name, row in states.items()
        }
    return page


def _wire_json(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _compact_text_entry(entry, group):
    """Keep the decision executable for clients that display only MCP text."""
    fields = (
        "name",
        "profile",
        "turn",
        "batch_turn",
        "member_turn",
        "phase",
        "unread",
        "generation_id",
        "fork_capacity",
    )
    short = {k: entry[k] for k in fields if k in entry}
    short.update(agent_spec.compact_decisions(entry))
    # A batch can have a safe result alongside an uncertain sibling. Keep that
    # sibling's decision in text even when its ordinary status details are elided.
    for group_name in ("assignments", "assignment_status"):
        parts = entry.get(group_name) or ()
        members = parts.items() if isinstance(parts, dict) else ((part["name"], part) for part in parts)
        for name, part in members:
            member = agent_spec.compact_decisions(part)
            for key in ("batch_turn", "member_turn"):
                if key in part:
                    member[key] = part[key]
            if member:
                short.setdefault("assignment_status", {})[name] = member
    if "detail_call" not in short and (pin := entry.get("generation_id")) and entry.keys() - short.keys():
        args = dict(name=entry["name"], expected_generation_id=pin)
        if group == "ready" and entry.get("turn"):
            short["detail_call"] = dict(tool="worker_result", arguments=dict(args, turn=entry["turn"], verbose=True))
        else:
            short["detail_call"] = dict(tool="worker_list", arguments=args)
    if (short.get("detail_call") or {}).get("arguments", {}).get("expected_generation_id") == entry.get(
        "generation_id"
    ):
        short.pop("generation_id", None)  # The executable detail call already carries this pin.
    return short


def _answer_content(name: str, structured: dict[str, Any]) -> list[dict[str, str]]:
    """content blocks: the answer text first, then a compact one-line metadata summary per answer."""
    if name == "bridge_capabilities" and "profiles" in structured:
        body = structured.copy()
        rows = body.pop("profiles")
        return [{"type": "text", "text": "\n".join([*(_wire_json(row) for row in rows), _wire_json(body)])}]
    rows: list[dict[str, Any]] = []
    if name in _ANSWER_ONE:
        rows = [structured]
    elif name in _ANSWER_ROWS:
        ready = structured.get("ready")
        rows = [r for r in (ready if isinstance(ready, list) else [ready]) if isinstance(r, dict)]
    answered = [r for r in rows if isinstance(r.get("text"), str) and r["text"]]
    if not answered:
        if name in ("worker_result", "worker_wait") and structured.get("error_code") == "model_unavailable":
            return [
                {"type": "text", "text": "model_unavailable: " + structured["error"] + "\n" + _wire_json(structured)}
            ]
        if name == "worker_result" and structured.get("owner_lost") and structured.get("never_captured"):
            return [
                {
                    "type": "text",
                    "text": "Never captured: "
                    + ", ".join(structured["never_captured"])
                    + "\n"
                    + _wire_json(structured),
                }
            ]
        if name == "worker_result" and structured.get("outputs_incomplete"):
            first = "outputs_incomplete: " + ", ".join(structured.get("missing_outputs") or ["manifest unavailable"])
            return [{"type": "text", "text": first + "\n" + _wire_json(structured)}]
        if name in _ANSWER_ONE and structured.get("written"):
            files = ", ".join(f"{w['path']} ({w['bytes']} B)" for w in structured["written"][:20])
            return [
                {
                    "type": "text",
                    "text": f"[{name}] wrote {len(structured['written'])} file(s) under "
                    f"{structured['result_root']}: {files}\n{_meta_line(structured)}",
                }
            ]
        text = _wire_json(structured) if name == "worker_wait" else json.dumps(structured, ensure_ascii=False)
        settings = structured.get("settings") or {}
        if name == "worker_spawn" and settings.get("default_substituted_from"):
            text = (
                f"Using {settings['default_substituted_to']} for omitted models. "
                f"The default {settings['default_substituted_from']} was refused at {settings['refused_at']}.\n" + text
            )
        if name == "worker_spawn" and structured.get("model_refusals"):
            warnings = []
            for obs in structured["model_refusals"]:
                alt = obs.get("accepted_alternative")
                alternative = f" Accepted alternative: {alt}." if alt else " No accepted alternative observed."
                if (use := obs.get("use")) and use != alt:
                    alternative += f" The default is {use}."
                warnings.append(f"Account refused {obs['model']} {obs['age_s']}s ago.{alternative}")
            text = " ".join(warnings) + "\n" + text
        return [{"type": "text", "text": text}]
    if len(answered) == 1:
        first = answered[0]
        text = first["text"]
        if name == "worker_result" and "acknowledged" in first:
            keys = ("acknowledged", "claimed", "blocking_member", "claimed_by", "generation_id", "status", "turn")
            text = " ".join(f"{k}={first[k]}" for k in keys if k in first) + "\n" + text
    else:
        text = "\n\n".join(
            f"=== {r.get('name') or r.get('id')} turn {r.get('turn')} ===\n{r['text']}" for r in answered
        )
    warnings = []
    for row in rows:
        if row.get("owner_lost") and row.get("never_captured"):
            warnings.append("Never captured: " + ", ".join(row["never_captured"]))
        if row.get("error_code") == "model_unavailable":
            warnings.append("model_unavailable: " + str(row.get("error") or "Choose an accepted model."))
        if row.get("outputs_incomplete") or row.get("status") == "outputs_incomplete":
            warnings.append("outputs_incomplete: " + ", ".join(row.get("missing_outputs") or ["manifest unavailable"]))
        for warning in ("stale_outputs", "freshness_unknown"):
            if paths := row.get(warning):
                warnings.append(warning + ": " + ", ".join(paths))
    if unsent := structured.get("unsent_members"):
        warnings.append("Unsent assignments: " + ", ".join(item["name"] for item in unsent))
    if warnings:
        text = "\n".join([*warnings, text])
    meta = "; ".join(f"[{name}] " + _meta_line(r) for r in rows)
    if name == "worker_wait":
        for key in ("profile_errors", "profile_notes"):
            if structured.get(key):
                meta += f" {key}=" + _wire_json(structured[key])
    if name == "worker_wait" and (counts := structured.get("counts")):
        meta += " outcome=mixed" if structured.get("outcome") == "mixed" else ""
        meta += " " + " ".join(f"{key}={value}" for key, value in counts.items())
    if name in ("worker_result", "worker_wait"):
        questions = [
            f"{part['name']}: {part['question']}"
            for row in rows
            for part in row.get("assignments") or [row]
            if part.get("question") and part.get("question_current", True)
        ]
        if questions:
            meta = "needs_input " + " | ".join(questions) + "\n" + meta
    if name == "worker_wait" and structured.get("pending"):
        meta += " pending=" + ", ".join(f"{p['name']} turn {p['turn']}" for p in structured["pending"])
    return [{"type": "text", "text": text}, {"type": "text", "text": meta}]


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": redact_text(message)}}


def _workspace_roots(result: Any) -> tuple[Path, ...]:
    """Only local, existing directory URIs. Never turn a remote authority into a UNC lookup."""
    from urllib.parse import unquote, urlsplit

    from .result_files import checked_root

    roots = result.get("roots") if isinstance(result, dict) else None
    paths = []
    for item in roots if isinstance(roots, list) else ():
        uri = item.get("uri") if isinstance(item, dict) else None
        if not isinstance(uri, str):
            continue
        try:
            parsed = urlsplit(uri)
            if (
                parsed.scheme != "file"
                or parsed.netloc.lower() not in ("", "localhost")
                or parsed.query
                or parsed.fragment
            ):
                continue
            raw = unquote(parsed.path, errors="strict")
            if not raw.startswith("/") or raw.startswith("//") or "\\" in raw or "\x00" in raw:
                continue
            path = Path(raw[1:] if os.name == "nt" else raw)
            if path.is_absolute() and ".." not in path.parts:
                paths.append(checked_root(path))
        except (ValueError, OSError, ValidationError, RuntimeError):
            continue
    return tuple(dict.fromkeys(paths))


def run_stdio_server(
    dispatcher: McpDispatcher,
    *,
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    """Run the newline-delimited JSON-RPC stdio loop with concurrent tool execution & cancellation."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout

    reconf_in = getattr(in_stream, "reconfigure", None)
    if callable(reconf_in):
        try:
            reconf_in(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    reconf_out = getattr(out_stream, "reconfigure", None)
    if callable(reconf_out):
        try:
            reconf_out(encoding="utf-8", errors="replace", newline="\n")
        except (OSError, ValueError):
            pass

    close_reason = None
    reader_gone = False
    write_lock = threading.Lock()
    # Keep observers runnable even when every general worker is in a slow backend.
    workers = ThreadPoolExecutor(STDIO_WORKERS, thread_name_prefix="mcp-tool")
    waiters = ThreadPoolExecutor(STDIO_WAIT_WORKERS, thread_name_prefix="mcp-wait")
    pending = {workers: set(), waiters: set()}
    supports_roots = False
    roots_request = None
    roots_ready = threading.Event()
    roots_ready.set()

    def _send(obj: dict[str, Any]) -> None:
        nonlocal close_reason, reader_gone
        line = _wire_json(obj) + "\n"
        with write_lock:
            try:
                written = out_stream.write(line)
                if isinstance(written, int) and written != len(line):
                    raise OSError("Incomplete MCP response write.")
                out_stream.flush()
            except (OSError, ValueError) as exc:
                close_reason, reader_gone = f"standard output failed ({type(exc).__name__})", True
                raise

    def _run_async(parsed: dict[str, Any], request: _ToolRequest) -> None:
        params = parsed.get("params")
        arguments = params.get("arguments") if isinstance(params, dict) else None
        if isinstance(arguments, dict) and any(k in arguments for k in ("files", "save_to", "extract_files")):
            end = time.monotonic() + 5
            while not roots_ready.wait(0.05):
                if request.cancel.is_set() or time.monotonic() >= end:
                    break
        with wait_delivery() as delivered:
            reply = dispatcher.handle_message(parsed, emit_notification=_send, admitted=request)
            if reply is not None:
                _send(reply)
                if "result" in reply and delivers(reply["result"]):
                    delivered()

    # Only the stdio transport opts in. HTTP shares the dispatcher implementation.
    from .registry import process as environ

    previous_supervise = dispatcher.stdio_supervise
    previous_supervise_root = dispatcher._supervise_root
    previous_tools = dispatcher._tools
    try:
        root = Path(environ.get("DOT_BRIDGE_WORKSPACE_ROOT", "").strip())
        try:
            dispatcher._supervise_root = root.resolve() if root.is_absolute() and root.is_dir() else None
        except (OSError, RuntimeError, ValueError):
            dispatcher._supervise_root = None
        dispatcher.stdio_supervise = dispatcher._supervise_root is not None
        dispatcher._tools = dispatcher._build_tools()
        if dispatcher.profiles:
            dispatcher._tools = dispatcher.router.tools(dispatcher._tools)
        for raw_line in in_stream:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except ValueError as exc:
                _send(_rpc_error(None, -32700, f"Parse error: {exc}"))
                continue

            if isinstance(parsed, dict) and (dispatcher.team is not None or dispatcher.profiles):
                method = parsed.get("method")
                if method == "initialize":
                    params = parsed.get("params")
                    caps = params.get("capabilities") if isinstance(params, dict) else None
                    supports_roots = isinstance(caps, dict) and isinstance(caps.get("roots"), dict)
                    if supports_roots:
                        dispatcher._set_roots(())
                        roots_ready.clear()
                elif supports_roots and method in ("notifications/initialized", "notifications/roots/list_changed"):
                    # Invalidate immediately. Late replies to an earlier list must never restore revoked roots.
                    dispatcher._set_roots(())
                    roots_ready.clear()
                    roots_request = "roots-" + secrets.token_hex(12)
                    _send({"jsonrpc": "2.0", "id": roots_request, "method": "roots/list", "params": {}})
                    continue
                elif method is None and ("result" in parsed or "error" in parsed):
                    if roots_request and parsed.get("id") == roots_request:
                        dispatcher._set_roots(_workspace_roots(parsed.get("result")))
                        roots_request = None
                        roots_ready.set()
                    continue

            # Process notifications (including notifications/cancelled) inline so active tools unblock.
            if isinstance(parsed, dict) and "id" not in parsed:
                dispatcher.handle_message(parsed, emit_notification=_send)
                continue

            if (
                isinstance(parsed, dict)
                and parsed.get("method") == "tools/call"
                and parsed.get("jsonrpc") in (None, "2.0")
                and isinstance(parsed.get("params", {}), dict)
                and valid_id(parsed["id"])
            ):
                params = parsed.get("params", {})
                pool = waiters if params.get("name") == "worker_wait" else workers
                # Only this reader mutates pending. Never block it behind a full executor queue:
                # notifications, root replies and cancellations must still get through.
                limit = STDIO_WAIT_WORKERS if pool is waiters else 2 * STDIO_WORKERS
                pending[pool] = {task for task in pending[pool] if not task.done()}
                if len(pending[pool]) >= limit:
                    _send(_rpc_error(parsed["id"], -32000, "Server busy. Retry shortly."))
                    continue
                try:
                    request = dispatcher.admit_tool(parsed["id"], params, "")
                except ValidationError as exc:
                    _send(_rpc_error(parsed["id"], -32602, str(exc)))
                    continue
                try:
                    pending[pool].add(pool.submit(_run_async, parsed, request))
                except RuntimeError:
                    dispatcher.finish_tool(request)
                    _send(_rpc_error(parsed["id"], -32603, "Cannot schedule tool call."))
            else:
                reply = dispatcher.handle_message(parsed, emit_notification=_send)
                if reply is not None:
                    _send(reply)
    except KeyboardInterrupt:
        close_reason = "interrupted"
        return 130
    except (OSError, ValueError) as exc:
        close_reason = close_reason or type(exc).__name__
        return 1
    except BaseException as exc:
        close_reason = close_reason or type(exc).__name__
        raise
    finally:
        # Allow normal piped requests to finish before cancelling any still-running work on EOF.
        _, unfinished = wait(pending[workers] | pending[waiters], timeout=5)
        if unfinished:
            dispatcher.cancel_all_inflight()
        workers.shutdown()
        waiters.shutdown()
        dispatcher.stdio_supervise = previous_supervise
        dispatcher._supervise_root = previous_supervise_root
        dispatcher._tools = previous_tools
        dispatcher.close()
        if reader_gone and stdout is None:  # Only for the stream of this process, never for one of a caller.
            drop_output(out_stream)
        if sys.stderr is not None:
            try:
                print(
                    f"MCP server closed: {close_reason or 'standard input reached EOF'}.", file=sys.stderr, flush=True
                )
            except (OSError, ValueError):
                drop_output(sys.stderr)
    return int(close_reason is not None)
