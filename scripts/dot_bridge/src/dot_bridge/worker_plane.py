# SPDX-License-Identifier: 0BSD
"""Dot worker plane: one forked Dot worker thread per conversation key.

A worker is a fork of an existing Dot-managed worker thread (originator `orbit_cca*`) through its
first turn, with no environment. Turns on it are admitted on the Dot's quota, honour per-turn model
and effort, and call client tools natively through UpdateConfig dynamic tools. The same session and
turn machinery also drives a Prewarm thread (`origin="prewarm"`, Codex credits), which a pool refuses
unless it was built with `allow_codex_credits=True` (the operator's explicit opt-in, see credits.py).

Local state lives in `$CODEX_HOME/.dot_bridge/workers/`: a versioned registry keyed by the sha256 of
the caller's key, and a cached source list. Thread ids are stored there (local operational state)
and are shown elsewhere only as short hashes.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import hashlib
import json
import logging
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import weakref
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filelock import Timeout
from websockets.exceptions import WebSocketException

from .profile_locks import FileLock
from .gateway_share import AccountPaused
from . import dot_limits, network
from .analytics import _ensure_private_dir, estimate_tokens
from .artifacts import FileScope
from .asb import (
    CLOUD_BUILTIN_NAMESPACES,
    DEFAULT_APPROVAL_POLICY,
    DEFAULT_TURN_TIMEOUT_S,
    NEVER_APPROVAL_POLICY,
    TERMINAL_TURN_STATES,
    TURN_AWAITING_TOOLS,
    TURN_COMPLETED,
    AsbInvalidArgumentError,
    AsbTurnDriver,
    Throttled,
    ToolCall,
    TurnEvent,
    TurnInput,
    WorkerStartup,
    _validate_context_window,
    _validate_effort,
    alias_tool_name,
    auto_compact_limit,
    check_generation_tool,
    checked_input,
    classify_turn_error,
    note_drift,
    rejected_before_commit,
    restore_drift,
    retry_rpc,
    startup_timeout,
    take_drift,
    transient_rpc,
    unalias_tool_name,
    worker_startup,
)
from .cache import remember
from .cloud_env import (
    NONE,
    EnvironmentSpec,
    EnvService,
    computer_environment,
    remember_target,
    validate_pc_root,
    wait_stopped,
)
from .container_lock import COOLDOWN_MAX_S, ContainerLock, _hash, compute_root
from .credits import require_codex_credits
from .drift import add_drift, read_drift
from .errors import (
    CLOUD_ENV_BUSY_RETRY_S,
    AsbRpcError,
    PolicyRefusal,
    AuthError,
    BridgeError,
    CloudEnvBusyError,
    ModelUnavailableError,
    RegistryUnavailableError,
    RpcUnavailableError,
    ThreadNotFoundError,
    ToolNotAdvertisedError,
    UpstreamForbidden,
    UsageLimitExceededError,
    ValidationError,
    WorkspaceCreditsExhaustedError,
)
from .fileio import atomic_replace, read_shared
from .fork_ledger import FINAL_STATES, ForkLedger, epoch_of, peek_made
from .registry import process as bridge_env
from .sessions import _atomic_write_json
from .upstream import backoff, request_deadline, retry_owner

_log = logging.getLogger(__name__)

# HTTP sessions, background capability probes and the provider can all have
# different pools reading the same profile. Only actual scans change this state.
_discovery_lock = threading.Lock()
_discovery_warnings: dict[Path, tuple[str, ...]] = {}

__all__ = [
    "ORBIT_ORIGINATORS",
    "DotWorkerLimitError",
    "ToolCall",
    "TurnEvent",
    "TurnHandle",
    "WorkerPool",
    "WorkerSession",
    "WorkerSource",
    "WorkerUnavailable",
    "map_tools",
    "pool_options_from_env",
    "short_hash",
]

ORBIT_ORIGINATORS: tuple[str, ...] = ("orbit_cca", "orbit_cca_web", "orbit_cca_desktop", "orbit_cca_mobile")
ROUTE_DOT_WORKER = "dot_worker"
ROUTE_CODEX_PREWARM = "codex_prewarm"
# A Dot worker thread used in place, sharing history with the Dot's own worker (direct_source).
ROUTE_DOT_WORKER_SHARED = "dot_worker_shared"
# Creation strategies. Each is a `_strategy_<name>` method on WorkerPool; the pool tries its chain in order.
KNOWN_STRATEGIES: tuple[str, ...] = ("prewarm_orbit", "fork", "fork_full", "direct_source", "worker_tool_create")
# Direct worker creation via prewarm_orbit remains opt-in. Source seeding has its own policy.
CREATION_STRATEGIES: tuple[str, ...] = ("fork", "fork_full", "direct_source", "worker_tool_create")
# What the Dot quota admission rests on, per strategy, so an operator can see which label is load-bearing.
BILLING_BASIS: dict[str, str] = {
    "prewarm_orbit": "client_service_label",
    "fork": "forked_dot_thread",
    "fork_full": "forked_dot_thread",
    "direct_source": "shared_dot_thread",
    "prewarm": "codex_credits",
}
# prewarm_orbit labels (measured 2026-12-14): admission follows serviceName alone.
ORBIT_SERVICE_NAME = "orbit_cca_desktop"
ORBIT_CLIENT_METADATA: dict[str, str] = {"aeon_kind": "orbit"}
AEON_ID_PATHS: tuple[tuple[str, ...], ...] = (("selection", "aeon_id"), ("profile", "id"), ("id",))
STRATEGIES_ENV = "DOT_BRIDGE_WORKER_STRATEGIES"
SUBAGENTS_ENV = "DOT_BRIDGE_WORKER_SUBAGENTS"
SPARES_ENV = "DOT_BRIDGE_WORKER_SPARES"
SUBAGENT_POLICIES: tuple[str, ...] = ("client", "worker")
# No server setting disables the worker's built-in collaboration tools (measured 2026-12-14: agents.max_threads
# and agents.max_depth must be > 0; guessed feature flags are accepted and ignored). `client` therefore applies
# the server minimum and says so in the developer preamble.
WORKSPACE_WRITE_SANDBOX_MODE = "SANDBOX_MODE_WORKSPACE_WRITE"
# A turn whose first request is below this share of the previous turn's final context lost its history.
CONTEXT_RESET_RATIO = 0.6

SUBAGENT_LIMIT_CONFIG: dict[str, Any] = {"agents": {"max_threads": 1, "max_depth": 1}}
SUBAGENT_CLIENT_PREAMBLE = (
    "Use only permitted client tools to read or change files or run commands. "
    "Client calls need no worker attachment. Never execute on the worker itself. "
    "Dispatcher transport for client calls is allowed. Never use the built-in "
    "collaboration or multi-agent tools (spawn_agent, send_message, wait_agent, followup_task, list_agents, "
    "interrupt_agent). Delegate only through a delegation tool the client provides; otherwise do the work yourself."
)
MAX_SPARES = 4
TURN_REDUNDANCY_ENV = "DOT_BRIDGE_WORKER_TURN_REDUNDANCY"
ORIGINS: dict[str, str] = {"fork": ROUTE_DOT_WORKER, "prewarm": ROUTE_CODEX_PREWARM}
REGISTRY_SCHEMA_VERSION = 1
SOURCE_TTL_S = 600.0
SEED_TIMEOUT_S = 90.0
FORK_QUEUE_TIMEOUT_S = 90.0
FORK_BACKOFF_S = (0.5, 1.5)
# A Fork reply lost to a 5xx or a reset: a fork of its source made inside the attempt's window, widened by
# this clock-skew allowance on either side, can be the attempt's own. Settled only by a lookup this long
# after the attempt.
FORK_LOOKUP_SKEW_S = 30.0
FORK_SETTLE_S = 15.0
# Give in-flight replies time to appear in peer journals. Age never proves ownership.
FORK_PEER_GRACE_S = 90.0
FORK_AMBIGUOUS_ADVICE = "The bridge could not identify this fork safely. It left the candidates untouched."
FORK_UNKNOWN_ADVICE = "The bridge lacks a complete fork record. Check worker_list before starting another worker."
# The wait after a seed that may still act (a room message, or a seeder that never reported back).
SEED_RETRY_S = 300.0
# The waits after consecutive failures of a seed that acts on nothing but its own thread.
SEED_WAITS_S = (5, 10, 20, 40, 80, 160, 300)
SEED_TASK = "Reply only READY. Do not use tools, read files, or take any other action."
SOURCE_PAGE_LIMIT = 50  # the /tbo threads endpoint caps a page at 50
MAX_SOURCE_PAGES = 10
# ListTurns pages read to find a source's true first turn (ListTurnsRequest has cursor and sort_direction).
TURN_PAGE_LIMIT = 100
MAX_TURN_PAGES = 20
# A fork through the first turn inherits exactly that turn; more means lastTurnId was not honoured.
MAX_INHERITED_TURNS = 1
# UpdateConfig attempts on a retryable error before the per-turn alternative is used.
UPDATE_CONFIG_ATTEMPTS = 3
UPDATE_CONFIG_BACKOFF_S = 0.5
# Admission: sessions awaiting a client tool do not count against max_workers, so a main agent paused on
# its sub-agents never blocks them. Live threads (paused ones included) stay under this multiple.
HARD_CAP_FACTOR = 2
# Janitor: rows of dead owners unused this long are archived; a managed row sooner (it holds the
# account's managed fork slot). At most JANITOR_MAX_ARCHIVES archive RPCs per pass.
JANITOR_IDLE_S = 3600.0
# worker_send must still find its worker. While the agent record is open, a direct fork is kept this long.
OPEN_WORKER_IDLE_S = 86400.0
JANITOR_MANAGED_IDLE_S = 1800.0
JANITOR_INTERVAL_S = 600.0
# Another process can look at the lease file of a pool at the moment in which the pool locks it.
LEASE_WAIT_S = 5.0
JANITOR_MAX_ARCHIVES = 8
CLOSE_CONCURRENCY = 8
MAX_FORK_SOURCES = 3
DISCOVERY_CONCURRENCY = 8
ARCHIVED_ROW_RETENTION_S = 86400.0
# Root Dot threads; never forkable as workers.
ROOT_THREAD_SOURCES: frozenset[str] = frozenset({"aeon"})
# Server wording for a fork of a thread that still has an external environment attached.
ENVIRONMENT_REFUSAL = "forking a thread with an external environment is not supported"
CUSTOM_TOOL_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"input": {"type": "string"}},
    "required": ["input"],
}
MAX_CUSTOM_FORMAT_CHARS = 4000
ACTIVE_STATES = ("active", "idle")
# Rows that may still hold the account's managed fork slot.
CONTAINER_HOLDING_STATES = ("active", "idle", "archive_failed", "archiving")
# Seconds `dot-worker close` and worker_close wait for ReadEnvironmentStatuses to report the container stopped
# (measured: about 30 s after archiving).
CONTAINER_STOP_WAIT_S = 90.0


@dataclass
class _ForkReservation:
    slot: ContainerLock
    key: str
    owner: str
    dispatched: bool = False

    def receipt(self):
        return {"compute_owner": self.owner, "compute_account": self.slot.dir.parent.name}

    def release(self):
        return self.slot.release(session=self.owner, worker=self.key, stopped=True, provisioned=False) == "released"


_reservation: ContextVar[_ForkReservation | None] = ContextVar("compute_reservation", default=None)


# The only step that helps an account whose Dot has never started a worker.
FIRST_SOURCE = (
    "This account has no Dot worker to fork: ask your Dot in the Dot app to start one background coding worker "
    "and to keep its thread open after the first answer, which makes the first source."
)


class WorkerUnavailable(BridgeError):
    """No Dot worker could be created. `details["reasons"]` lists one short reason per attempt."""

    code = "worker_unavailable"

    def __init__(self, message: str, reasons: list[str]) -> None:
        super().__init__(message, details={"reasons": list(reasons)})
        self.reasons = list(reasons)


class StrategyFailed(BridgeError):
    """A creation strategy did not produce a thread; the pool moves on to the next one."""

    code = "strategy_failed"

    def __init__(self, message: str, *, code: str, reasons: list[str] | None = None, outcome: str = "failed") -> None:
        super().__init__(message, code=code)
        self.reasons = list(reasons or [])
        self.outcome = outcome


@dataclass(frozen=True)
class ClientToolPolicy:
    """Codex's execution context for a single provider turn with no attached environment."""

    sandbox: str
    network: bool
    never: bool

    def sandbox_policy(self) -> dict[str, Any]:
        if self.sandbox == "danger-full-access":
            return {"danger_full_access": {}}
        kind = "workspace_write" if self.sandbox == "workspace-write" else "read_only"
        return {kind: {"network_access": self.network}}


@dataclass(frozen=True)
class CreateRequest:
    model: str
    context_window: int | None
    specs: list[dict[str, Any]]
    developer_instructions: str | None
    base_instructions: str | None = None
    environment: EnvironmentSpec = NONE


@dataclass(frozen=True)
class Created:
    thread_id: str
    strategy: str
    source_originator: str | None
    isolation: str = "isolated"
    archive_on_release: bool = True
    tools_applied: bool = False
    subagents: dict[str, Any] = field(default_factory=dict)
    # How tools and instructions reached the thread: update_config, update_config_retry,
    # per_turn_instructions (UpdateConfig unavailable, no client tools) or creation (Prewarm).
    config_path: str | None = None
    # Turns the fork inherited from its source at fork time (verified by ListTurns); None when unverified.
    # Reported as `fork_inherited_turns`: fixed for the worker's life, not a count of its own turns.
    inherited_turns: int | None = None
    fork_history: str | None = None
    # The fork's thread-level reasoningEffort (ReadThread at creation). A turn that asks for this effort
    # gets no configurationUpdate, so it is the evidence for that effort.
    thread_effort: str | None = None
    # Which environment config a managed fork was created on: {source, config, name?, detail?}.
    environment_config: dict[str, Any] | None = None


def fork_seed_policy(value: str | None = None) -> str:
    policy = (value or bridge_env.get("DOT_BRIDGE_FORK_SEED") or "auto").strip().lower()
    if policy not in ("auto", "room", "prewarm", "off"):
        raise ValidationError("fork_seed must be auto, room, prewarm or off.")
    return policy


def pool_options_from_env(
    environ: dict[str, str] | None = None,
    *,
    strategies: list[str] | tuple[str, ...] | None = None,
    spares: int | None = None,
) -> dict[str, Any]:
    """Operator settings. Explicit `strategies` (CLI) win over the environment's comma list; listing
    direct_source or prewarm_orbit is the only way to enable either."""
    env = bridge_env if environ is None else environ
    out: dict[str, Any] = {}
    raw = (env.get(STRATEGIES_ENV) or "").strip()
    names = tuple(strategies) if strategies else tuple(n.strip() for n in raw.split(",") if n.strip())
    if names:
        out["strategies"] = names
        out["allow_direct_source"] = "direct_source" in names
    if (env.get(TURN_REDUNDANCY_ENV) or "").strip() == "1":
        out["turn_redundancy"] = True
    policy = (env.get(SUBAGENTS_ENV) or "").strip()
    if policy:
        out["subagents"] = policy
    spares_override = spares
    spares = (env.get(SPARES_ENV) or "").strip()
    if spares:
        if not spares.isdigit():
            raise ValidationError(f"{SPARES_ENV} must be a whole number.")
        out["spares"] = int(spares)
    if spares_override is not None:
        out["spares"] = spares_override
    return out


class DotWorkerLimitError(UsageLimitExceededError):
    """The Dot refused a worker turn for quota. Subclass of UsageLimitExceededError on purpose."""

    code = "dot_worker_limit"


def short_hash(value: str, length: int = 12) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).isoformat().replace("+00:00", "Z")


def _effort_of(thread: Any) -> str | None:
    """A thread's own reasoning effort (`reasoningEffort`, proto enum or plain), lowercased; else None."""
    if not isinstance(thread, dict):
        return None
    for key in ("reasoningEffort", "reasoning_effort", "effort"):
        value = thread.get(key)
        if isinstance(value, str) and value.strip():
            text = value.strip().lower().removeprefix("reasoning_effort_")
            if text and text not in ("unspecified", "none") and all(c.isalnum() or c in "_-" for c in text):
                return text
    return None


# Skills the dot-bridge cloud worker config installs (cloud_worker/README.md). A forked worker's own skill
# list comes from its source thread, so it is told where they are.
MANAGED_SKILL_PATHS = ("~/.agents/skills/cloud-worker-ops/SKILL.md", "~/.agents/skills/tailbridge/SKILL.md")


@functools.lru_cache(maxsize=1)
def managed_setup_note() -> str:
    """The start skill of the dot-bridge cloud worker config plus where its skills are, for the preamble."""
    from .cloud_worker_env import start_skill_text

    try:
        start = start_skill_text().strip()
    except Exception:  # An installed copy may ship without cloud_worker/: the paths still help.
        start = "Run `cw-session-start` once at the start of the task and read /workspace/AGENTS.md."
    return (
        "This container comes from the operator's dot-bridge cloud worker environment. Its start "
        "instructions:\n\n"
        + start
        + "\n\nSkills installed in the container (read the file with your shell when the task needs it): "
        + ", ".join(MANAGED_SKILL_PATHS)
        + ". Machine notes: /workspace/AGENTS.md."
    )


def _archive_result(row, status, now):
    if status == "archive_failed":
        attempts = row.get("archive_attempts", 0) + 1
        row.update(archive_attempts=attempts, archive_retry_at=_iso(now + min(3600, 30 * 2 ** min(attempts - 1, 7))))
    else:
        row.pop("archive_retry_at", None)
        row.pop("archive_attempts", None)
        if status in ("archived", "released"):
            row.pop("running_receipt", None)
            row.pop("uncertain_dispatch", None)


def _parse_iso(value: Any) -> float | None:
    """Epoch seconds of a stored ISO stamp. A stamp without a zone is UTC, as every writer here emits."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.timestamp()


def _turn_sort_key(turn: dict[str, Any]) -> tuple[int, float, str]:
    """Order turns by start time: an int64 (number or digit string) or an ISO stamp; unknown sorts last."""
    raw = turn.get("startedAt", turn.get("started_at"))
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return (0, float(raw), "")
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        return (0, float(raw.strip()), "")
    parsed = _parse_iso(raw)
    if parsed is not None:
        return (0, parsed, "")
    return (1, 0.0, str(raw or ""))


def _config_path(attempts: int) -> str:
    return "update_config" if attempts <= 1 else "update_config_retry"


def _turn_values(res: dict[str, Any]) -> list[dict[str, Any]]:
    data = res.get("data")
    turns = data.get("values") if isinstance(data, dict) else res.get("turns")
    return [t for t in turns or [] if isinstance(t, dict) and isinstance(t.get("id"), str)]


# --- tool mapping ---


def _function_spec(name: str, description: str, schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    return {"function": {"name": name, "description": description, "inputSchema": schema}}


def _custom_description(tool: dict[str, Any]) -> str:
    text = str(tool.get("description") or "")
    fmt = tool.get("format")
    note = "Pass the raw tool input as the `input` string."
    if isinstance(fmt, dict) and fmt.get("type") == "grammar" and isinstance(fmt.get("definition"), str):
        syntax = fmt.get("syntax") or "grammar"
        note += f" It must match this {syntax}:\n" + fmt["definition"][:MAX_CUSTOM_FORMAT_CHARS]
    return (text + "\n\n" + note).strip()


def map_tools(
    tools: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str | None], tuple[str, str | None, str]], list[str]]:
    """Map Responses-style tool specs to DynamicToolSpec wrappers.

    Returns (specs, meta, skipped) where meta maps (server name, server namespace) to
    (client name, client namespace, kind) and skipped lists unsupported tool types.
    """
    specs: list[dict[str, Any]] = []
    meta: dict[tuple[str, str | None], tuple[str, str | None, str]] = {}
    skipped: list[str] = []

    def one(tool: dict[str, Any], namespace: str | None, server_ns: str | None) -> dict[str, Any] | None:
        check_generation_tool(tool)
        kind = tool.get("type")
        if kind not in ("function", "custom"):
            skipped.append(str(kind))
            return None
        if kind == "function" and isinstance(tool.get("function"), dict):
            tool = {"type": "function", **tool["function"]}
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValidationError("Every tool needs a name.")
        if kind == "function":
            server_name = name if server_ns else alias_tool_name(name)
            meta[(server_name, server_ns)] = (name, namespace, "function")
            return _function_spec(server_name, str(tool.get("description") or ""), tool.get("parameters"))
        server_name = name if server_ns else alias_tool_name(name)
        meta[(server_name, server_ns)] = (name, namespace, "custom")
        return _function_spec(server_name, _custom_description(tool), dict(CUSTOM_TOOL_INPUT_SCHEMA))

    def order(tool):
        if not isinstance(tool, dict):
            raise ValidationError("Each tool must be an object.")
        function = tool.get("function")
        name = function.get("name") if isinstance(function, dict) else tool.get("name")
        kind = str(tool.get("type"))
        return ({"function": 0, "custom": 1, "namespace": 2}.get(kind, 3), kind, str(name))

    for tool in sorted(tools or [], key=order):
        if tool.get("type") == "namespace":
            ns = tool.get("name")
            if not isinstance(ns, str) or not ns.strip():
                raise ValidationError("A namespace tool needs a name.")
            server_ns = "local__" + ns if ns in CLOUD_BUILTIN_NAMESPACES else ns
            inner = [one(t, ns, server_ns) for t in sorted(tool.get("tools") or [], key=order)]
            values = [spec for spec in inner if spec is not None]
            if values:
                specs.append(
                    {
                        "namespace": {
                            "name": server_ns,
                            "description": str(tool.get("description") or ""),
                            "tools": {"values": values},
                        }
                    }
                )
            continue
        spec = one(tool, None, None)
        if spec is not None:
            specs.append(spec)
    return specs, meta, skipped


def tools_fingerprint(
    specs: list[dict[str, Any]], developer_instructions: str | None, environment: str = "none"
) -> str:
    payload: dict[str, Any] = {"tools": specs, "instructions": developer_instructions or ""}
    if environment != "none":
        payload["environment"] = environment
    blob = json.dumps(payload, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --- sources ---


@dataclass
class WorkerSource:
    thread_id: str
    originator: str
    turn_count: int
    first_turn_id: str | None
    archived: bool = False
    prewarm_seed: bool = False

    def to_dict(self, *, show_ids: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "thread": self.thread_id if show_ids else short_hash(self.thread_id),
            "originator": self.originator,
            "turn_count": self.turn_count,
        }
        if show_ids and self.first_turn_id:
            out["first_turn"] = self.first_turn_id
        return out


def _thread_id_of(res: dict[str, Any]) -> str:
    thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
    tid = thread.get("id") or res.get("threadId")
    return tid if isinstance(tid, str) else ""


def _fork_identity(reply, source):
    """Reject malformed or contradictory receipts before using them for cleanup."""
    if not isinstance(reply, dict):
        return None
    thread = reply.get("thread", {})
    if not isinstance(thread, dict):
        return None
    ids = [row[k] for row, k in ((thread, "id"), (reply, "threadId"), (reply, "thread_id")) if k in row]
    if not ids or any(not isinstance(t, str) or not t or t.strip() != t or t == source for t in ids):
        return None
    return ids[0] if len(set(ids)) == 1 else None


def _environment_refused(exc: AsbRpcError) -> bool:
    # Only choose an alternate request shape after an independently confirmed rejection.
    return (
        exc.__cause__ is None
        and exc.status_code in (None, 200, 400)
        and exc.rpc_code in (None, 3, "3", "INVALID_ARGUMENT")
        and str(exc).lower().strip().rstrip(".").endswith(ENVIRONMENT_REFUSAL)
    )


def _journal_budget():
    startup = worker_startup.get()
    if startup is None:
        return 0.25
    # Even after cancellation, attempt a nonblocking write of any receipt.
    return 0 if startup.stop.is_set() else max(0, min(0.25, startup.deadline - time.monotonic()))


def _unknown_creation(message):
    startup = worker_startup.get()
    if startup:
        startup.thread_created, startup.archive = None, "unknown"
    return BridgeError(message, code="worker_unavailable")


# --- registry ---


class _CorruptRegistry(ValueError):
    pass


def _parse_registry(text: str) -> dict[str, dict[str, Any]]:
    """Rows of a registry document. Raises _CorruptRegistry for damage, BridgeError for a schema this
    code does not know (a newer writer's file is never overwritten or quarantined)."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise _CorruptRegistry("not JSON") from exc
    if not isinstance(data, dict):
        raise _CorruptRegistry("not an object")
    if data.get("schema_version") != REGISTRY_SCHEMA_VERSION:
        if isinstance(data.get("schema_version"), int):
            raise BridgeError("Unsupported worker registry version.", code="invalid_registry")
        raise _CorruptRegistry("no schema_version")
    rows = data.get("workers")
    if not isinstance(rows, dict) or not all(isinstance(v, dict) for v in rows.values()):
        raise _CorruptRegistry("malformed workers table")
    return rows


class ForkArchiving(BridgeError):
    def __init__(self):
        super().__init__("The fork is being archived. Choose another fork.", code="busy")


def _retry_fork_publication(acquire):
    """A fresh acquisition may choose another fork if GC wins at publication."""

    @functools.wraps(acquire)
    def retry(pool, key, **options):
        try:
            return acquire(pool, key, **options)
        except ForkArchiving:
            if options.get("binding") is not None or options.get("_spare_for") is not None:
                raise
        return acquire(pool, key, **options)

    return retry


def _registry_directory():
    return Path.home() / ".dot_bridge" / "registries"


def _known_registries(directory):
    return {Path(read_shared(path)) for path in directory.glob("*.root")}


@contextmanager
def registry_publication(root, directory):
    """Serialize physical fork claims and publications across this user's profile homes."""
    _ensure_private_dir(directory)
    lock = FileLock(str(directory / "publication.lock"), timeout=10, is_singleton=True)
    with lock:
        resolved = root.resolve()
        pointer = directory / (key_hash(os.path.normcase(str(resolved))) + ".root")
        if not pointer.exists():
            from .fileio import atomic_write_text

            atomic_write_text(pointer, str(resolved), private=True)
        yield


def _check_fork_publication(directory, threads, *, local=None, rows=None):
    if not threads:
        return
    for root in _known_registries(directory):
        current = rows if root == local else WorkerRegistry(root).load(repair=False)
        if any(
            row.get("status") in ("archiving", "archived") and row.get("thread_id") in threads
            for row in current.values()
        ):
            raise ForkArchiving()


def _same_archive(current, row):
    """Both are the archived row of one container worker. The other check may only have added its result."""
    return bool(current) and all(
        current.get(k) == row.get(k) for k in ("status", "thread_id", "generation", "compute_owner")
    )


class WorkerElsewhere(BridgeError):
    """A living process on this home has the worker of this key."""

    code = "busy"

    def __init__(self, row):
        # Idle: that process runs no turn on it, so the thread stands still.
        self.idle = row.get("status") == "idle"
        pid = row.get("owner_pid")
        super().__init__(
            f"This worker key is held by another live process{f' (PID {pid})' if type(pid) is int else ''}. "
            "Retry, or stop that process if it should not run."
        )


# A turn saves its worker several times. Each copy is a second forced write, which a loaded disk makes the client wait for.
COPY_S = 60


def _owned(row):
    """The row without what every turn changes: what remains says which worker exists and whose it is."""
    lasting = {k: v for k, v in row.items() if k not in ("last_used_at", "turns", "requested", "confirmed")}
    lasting["status"] = "live" if row.get("status") in ("active", "idle") else row.get("status")
    return lasting | {"made": (row.get("confirmed") or {}).get("environment")}


class WorkerRegistry:
    """`registry.json` with a schema version, written atomically under a file lock.

    `registry.json.bak` is the last good copy. A save renews it if a worker begins, ends or gets another
    owner, and otherwise once in `COPY_S`, so only the activity in it can be older. A damaged registry is moved
    aside to `registry.corrupt-<stamp>.json` and the backup is loaded, loudly (warning log and
    `recovered`); with no usable backup the load fails with `invalid_registry`.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.directory = _registry_directory()
        self.path = root / "registry.json"
        self.backup = root / "registry.json.bak"
        self.lock = FileLock(str(root / "registry.lock"), timeout=10)
        self.recovered: list[dict[str, Any]] = []

    def load(self, *, repair=True) -> dict[str, dict[str, Any]]:
        """Callers hold `lock`. Preview mode reads the backup without restoring it."""
        try:
            try:
                text = read_shared(self.path)
            except FileNotFoundError:
                try:
                    return self._copy()
                except FileNotFoundError:
                    return {}
                except _CorruptRegistry as exc:
                    raise BridgeError(
                        "Invalid worker backup. Restore the registry before retrying.", code="invalid_registry"
                    ) from exc
            return _parse_registry(text)
        except OSError as exc:
            raise BridgeError("Unreadable worker registry. Preserve it for recovery.", code="invalid_registry") from exc
        except _CorruptRegistry as exc:
            return self._recover(str(exc), repair=repair)

    def _copy(self):
        """The rows of the copy. It can be from before a turn that runs now, and only the owner knows that none does."""
        rows = _parse_registry(read_shared(self.backup))
        for row in rows.values():
            if row.get("status") == "idle" and row.get("owner"):
                row["status"] = "active"
        return rows

    def _recover(self, reason: str, *, repair=True) -> dict[str, dict[str, Any]]:
        try:
            rows = self._copy()
        except (OSError, _CorruptRegistry, BridgeError) as exc:
            raise BridgeError(
                f"Worker registry is damaged ({reason}) and has no usable backup. Preserve it for recovery.",
                code="invalid_registry",
            ) from exc
        if not repair:
            return rows
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")
        quarantine = self.root / f"registry.corrupt-{stamp}.json"
        atomic_replace(self.path, quarantine)
        self.save(rows)
        event = {"at": _iso(time.time()), "reason": reason, "quarantined": quarantine.name, "rows": len(rows)}
        self.recovered.append(event)
        _log.warning(
            "worker registry damaged (%s): moved to %s, restored %d rows from the last good backup",
            reason,
            quarantine.name,
            len(rows),
        )
        return rows

    def save(self, rows: dict[str, dict[str, Any]], *, undo_claim=None) -> None:
        with registry_publication(self.root, self.directory):
            previous = self.load(repair=False)
            live = (*ACTIVE_STATES, "spare")
            threads = set()
            for key, row in rows.items():
                old = previous.get(key, {})
                if row.get("status") not in live or not row.get("thread_id"):
                    continue
                if old != row:
                    threads.add(row["thread_id"])
            if any(
                old.get("thread_id") in threads
                and (
                    old.get("status") == "archived"
                    or (old.get("status") == "archiving" and (not undo_claim or old.get("archive_claim") != undo_claim))
                )
                for old in previous.values()
            ):
                raise ForkArchiving()
            _check_fork_publication(self.directory, threads, local=self.root.resolve(), rows=rows)
            # A worker name can be reused before its previous physical fork ages out.
            for key, old in previous.items():
                if (
                    old.get("status") == "archived"
                    and old.get("archive_claim")
                    and key in rows
                    and rows[key].get("thread_id") != old.get("thread_id")
                ):
                    rows[key_hash("retired:" + old["archive_claim"])] = old
            self._save(rows)

    def _copy_due(self, rows):
        # Compared with the copy itself, so a write that failed is made up by the next save.
        try:
            copy = _parse_registry(read_shared(self.backup))
            age = time.time() - self.backup.stat().st_mtime
        except (OSError, UnicodeError, _CorruptRegistry, BridgeError):
            return True
        owners = [{key: _owned(row) for key, row in found.items()} for found in (rows, copy)]
        return owners[0] != owners[1] or not 0 <= age < COPY_S

    def _save(self, rows):
        payload = {"schema_version": REGISTRY_SCHEMA_VERSION, "workers": rows}
        _atomic_write_json(self.path, payload)
        if not self._copy_due(rows):
            return
        # The primary is the commit point. Never compensate a committed fork or spare transfer.
        try:
            _atomic_write_json(self.backup, payload)
        except OSError:
            _log.warning("Worker registry committed but backup refresh failed. The next save will retry.")
            try:
                self.backup.unlink(missing_ok=True)
            except OSError:
                _log.warning("Could not remove the stale registry backup.")

    def update(self, khash: str, fn: Callable[[dict[str, Any] | None], dict[str, Any] | None]) -> dict[str, Any] | None:
        try:
            self.lock.acquire()
        except Timeout as exc:
            raise RegistryUnavailableError(
                "The worker registry is locked by another process; retry shortly.", code="registry_busy"
            ) from exc
        try:
            rows = self.load()
            row = fn(rows.get(khash))
            if row is None:
                rows.pop(khash, None)
            else:
                rows[khash] = row
            self.save(rows)
            return row
        finally:
            self.lock.release()

    def move(self, khash: str, target: str) -> bool:
        """Give the record of a failed archive another key. False when there is no such record."""
        try:
            with self.lock:
                rows = self.load()
                if rows.get(khash, {}).get("status") != "archive_failed":
                    return False
                rows[target] = rows.pop(khash)
                self.save(rows)
                return True
        except Timeout:
            return False  # The next acquisition reports the busy registry.


# --- sessions and turns ---


_attempt: ContextVar[tuple[float, dict[str, int]] | None] = ContextVar("worker_attempt", default=None)


@contextmanager
def worker_timings() -> Iterator[dict[str, int]]:
    """Observe one gateway attempt without installing an MCP deadline or retry policy."""
    fields: dict[str, int] = {}
    token = _attempt.set((time.monotonic(), fields))
    try:
        yield fields
    finally:
        _attempt.reset(token)


def record_queue_wait(fields, *, admission_ms=None):
    """Report only observed waits, including time spent waiting for a fork slot."""
    if admission_ms is not None:
        fields["admission_queue_ms"] = admission_ms
    fields["queue_ms"] = fields.get("admission_queue_ms", 0) + fields.get("fork_queue_ms", 0)


def _record_span(key, start, *, startup=None):
    attempt = _attempt.get()
    if not attempt and not startup:
        return
    elapsed = max(0, int((time.monotonic() - start) * 1000))
    if attempt:
        fields = attempt[1]
        fields[key] = fields.get(key, 0) + elapsed
        if key == "fork_queue_ms":
            record_queue_wait(fields)
    if startup:
        timings = startup.timings
        timings[key] = timings.get(key, 0) + elapsed


@contextmanager
def _measure(key):
    if _attempt.get() is None:
        yield
        return
    start = time.monotonic()
    try:
        yield
    finally:
        _record_span(key, start)


@contextmanager
def _gate_wait(gate):
    # Measure acquisition even on refusal. Exclude time spent holding the gate.
    with ExitStack() as stack:
        with _measure("fork_queue_ms"):
            stack.enter_context(gate)
        yield


_fork_wait_lock = threading.Lock()
_fork_waiting = {}


def fork_waiters(root):
    """Observed gateway order, independent of cross-process file lock acquisition."""
    with _fork_wait_lock:
        now = time.monotonic()
        return [
            dict(queue_position=i, elapsed_ms=int((now - start) * 1000))
            for i, start in enumerate(_fork_waiting.get(root, {}).values(), 1)
        ]


def fork_concurrency():
    limit = bridge_env.get("DOT_BRIDGE_FORK_CONCURRENCY", "2").strip()
    if limit not in {str(n) for n in range(1, 9)}:
        raise ValidationError("DOT_BRIDGE_FORK_CONCURRENCY must be between 1 and 8.")
    return int(limit)


class TurnHandle:
    """A running turn. Events are resumable across calls; tool outputs may come from any thread."""

    def __init__(self, session: WorkerSession, driver: AsbTurnDriver) -> None:
        self.session = session
        self._driver = driver
        # Never restored from the registry. A recovered turn has no local submission receipt.
        self.instruction_key: tuple[str, str] | None = None
        self.instruction_text: str | None = None
        self.instruction_epoch = driver.instruction_epoch
        self.instruction_context = session.last_context
        self._attempt = _attempt.get()

    @property
    def status(self) -> str:
        return self._driver.status

    @property
    def turn_id(self) -> str | None:
        return self._driver.turn_id

    @property
    def stop_confirmed(self) -> bool:
        return self._driver.stop_confirmed

    @property
    def closed_by_service(self) -> bool:
        return self._driver.closed_by_service

    @property
    def text(self) -> str:
        return self._driver.text

    @property
    def images(self) -> list[dict]:
        return list(self._driver.generated.images)

    @property
    def text_complete(self) -> bool:
        return self._driver.text_complete

    @property
    def partial_text(self) -> str:
        return getattr(self._driver, "partial_text", "") or self._driver.text

    @property
    def usage(self) -> dict[str, Any]:
        return self._driver.meter.report()

    @property
    def last_call_usage(self) -> dict[str, Any]:
        return dict(self._driver.usage)

    @property
    def thread_total(self) -> dict[str, Any]:
        return {k: v for k, v in (self._driver.meter.baseline or {}).items() if k.endswith("_tokens")}

    @property
    def signals(self) -> dict[str, Any]:
        return dict(self._driver.signals)

    def note_instruction_steer(self, text: str, *, accepted: bool, epoch) -> None:
        # Steers can reassert the policy after compaction. Never assume an uncertain steer stuck.
        signals = self._driver.signals
        if accepted:
            self.instruction_epoch = epoch
            self.instruction_key = (self.session.fingerprint, key_hash(text))
            signals["instructions"] = "message"
            signals["instruction_tokens_estimate"] = signals.get("instruction_tokens_estimate", 0) + estimate_tokens(
                text
            )
        else:
            self.instruction_key = None
            signals["instructions"] = "unconfirmed"

    @property
    def error_code(self) -> str | None:
        return self.session._map_code(self._driver.error_code)

    @property
    def error_message(self) -> str | None:
        return self._driver.error_message

    @property
    def upstream_error(self):
        return self._driver.upstream_error

    @property
    def run_ms(self) -> int:
        return self._driver.run_ms

    @property
    def first_event_ms(self) -> int | None:
        return self._driver.first_event_ms

    @property
    def first_output_ms(self) -> int | None:
        value = self._driver.first_output_ms
        if self._attempt and value is not None:
            start, fields = self._attempt
            fields.setdefault("first_output_ms", max(0, int((self._driver._admitted_at - start) * 1000) + value))
        return value

    def wrote_since(self, moment: float) -> bool:
        """The service sent output of this turn, and something after this moment of the monotonic clock."""
        return self._driver.first_output_ms is not None and self._driver._last_event_at >= moment

    def when_over(self, then: Callable[[], None]) -> None:
        self._driver.when_over(then)

    def events(self, *, timeout: float | None = None) -> Iterator[TurnEvent]:
        for event in self._driver.events(timeout=timeout):
            if event.kind == "subAgentActivity" and self.session.subagents.get("policy") == "client":
                event = dataclasses.replace(event, data={**event.data, "policy_violation": "cloud_subagent"})
            if event.type == "failed" and event.code:
                mapped = self.session._map_code(event.code)
                if mapped != event.code:
                    event = dataclasses.replace(event, code=mapped)
            yield event

    def pending_tool_calls(self) -> list[ToolCall]:
        return self._driver.pending_tool_calls()

    def submit_tool_output(self, request_id: str, output: TurnInput, *, success: bool = True) -> None:
        self._driver.submit_tool_output(request_id, output, success=success)

    def interrupt(self) -> None:
        self._driver.interrupt("interrupted")

    def wait(self, timeout: float | None = None) -> str:
        return self._driver.wait(timeout)


@contextmanager
def _spare_budget(deadline, cancel):
    """The hedge owns the deadline. A failed spare must never start a retry loop."""
    if deadline is None:
        yield
        return
    token = retry_owner.set(True)
    try:
        with request_deadline(deadline, cancel=cancel):
            yield
    finally:
        retry_owner.reset(token)


class WorkerSession:
    """One bound worker thread. At most one turn runs at a time."""

    def __init__(
        self,
        pool: WorkerPool,
        *,
        key: str,
        thread_id: str,
        generation: int,
        origin: str,
        source_originator: str | None,
        requested: dict[str, Any],
        confirmed: dict[str, Any],
        tool_meta: dict[tuple[str, str | None], tuple[str, str | None, str]],
        fingerprint: str,
        strategy: str = "fork",
        isolation: str = "isolated",
        archive_on_release: bool = True,
        developer_instructions: str | None = None,
        subagents: dict[str, Any] | None = None,
        environment: EnvironmentSpec = NONE,
    ) -> None:
        self.pool = pool
        self.key = key
        self.running_receipt = None
        self.key_hash = key_hash(key)
        self.capture_only = False
        self.thread_id = thread_id
        self.generation = generation
        self.origin = origin
        self.route = ROUTE_DOT_WORKER_SHARED if isolation == "shared" else ORIGINS[origin]
        self.strategy = strategy
        self.isolation = isolation
        self.archive_on_release = archive_on_release
        self.source_originator = source_originator
        self.requested = requested
        self.confirmed = confirmed
        self.confirmed.setdefault("route", self.route)
        self.confirmed.setdefault("isolation", isolation)
        self.subagents = dict(subagents or confirmed.get("subagents") or {})
        if self.subagents:
            self.confirmed["subagents"] = dict(self.subagents)
        # Effort the server last confirmed; a configurationUpdate is emitted only when it changes.
        self.effective_effort: str | None = confirmed.get("effort") if confirmed.get("effort_evidence") else None
        self.environment = environment
        # Kept in memory only (environment ids are never persisted); resolved per process.
        self.pc_environment_id: str | None = None
        # Keep raw client text. Rebuild the preamble with the current environment policy.
        self.client_instructions = developer_instructions
        self.tool_meta = tool_meta
        self.fingerprint = fingerprint
        # Reported on every turn: how tools/instructions were applied, and the turns the fork inherited
        # from its source when it was created (fixed for the worker's life; older rows say inherited_turns).
        self.config_path: str | None = confirmed.get("config_path")
        self.inherited_turns: int | None = confirmed.get("fork_inherited_turns", confirmed.get("inherited_turns"))
        self.confirmed.pop("inherited_turns", None)
        if self.inherited_turns is not None:
            self.confirmed["fork_inherited_turns"] = self.inherited_turns
        self.thread_effort: str | None = confirmed.get("thread_effort")
        self.environment_config: dict[str, Any] | None = confirmed.get("environment_config")
        # The previous turn's context report (compactions, context_tokens) for reset detection.
        self.last_context: dict[str, Any] | None = (
            confirmed.get("context") if isinstance(confirmed.get("context"), dict) else None
        )
        # In-process recency (monotonic): LRU eviction must not follow a wall-clock step.
        self.last_used = pool.monotonic()
        self._lock = threading.Lock()
        self._turn: TurnHandle | None = None
        self._starting_spare = False
        self._usage_baseline = None
        self._usage_gap = False

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._turn is not None and self._turn.status not in TERMINAL_TURN_STATES

    @property
    def awaiting_tools(self) -> bool:
        """The turn is paused on client tool calls: the server does no work for it meanwhile."""
        with self._lock:
            return self._turn is not None and self._turn.status == TURN_AWAITING_TOOLS

    def settings(self) -> dict[str, Any]:
        return {
            "requested": dict(self.requested),
            "confirmed": dict(self.confirmed),
            "route": self.route,
            "environment": self.environment.to_dict(),
        }

    def check_capacity(self, status):
        if status.get("failure") == "caas_session_limit_reached":
            slot = ContainerLock.compute(compute_root(self.pool.home, self.pool.asb))
            delay = slot.note_refused()
            raise CloudEnvBusyError("Managed environment capacity refused.", retry_after=delay)

    def container_status(self) -> dict[str, Any] | None:
        """The managed container's registry status and phase (measured: `starting`/connecting while it
        provisions, `running`/connected once ready), or None for a worker without one."""
        if self.environment.mode != "managed":
            return None
        env_id = self.pool._container_env_id(self)
        if env_id is None:
            return {"status": "not_attached", "phase": None}
        try:
            status = EnvService(self.pool.asb).status(env_id)
            self.check_capacity(status)
            return status
        except CloudEnvBusyError as exc:
            return {"status": "disconnected", "phase": "failed", "error": exc.code, "retry_after_s": exc.retry_after}
        except BridgeError as exc:
            if exc.code == "cloud_env_offline":
                from .dots_workers import retry_seconds

                return {"status": "connecting", "phase": "starting", "retry_after_s": retry_seconds(exc, 5)}
            return {"status": "unreadable", "phase": None, "error": exc.code}

    def upload_files(
        self,
        files: list[Any],
        *,
        timeout_s: float,
        marker: bool = True,
        cancel_event: threading.Event | None = None,
        poll_s: float = 3.0,
    ) -> dict[str, Any]:
        """Write input files into the managed container under /workspace (EnvironmentService WriteFile),
        then the ready marker listing them. On a first turn the container appears only once the turn
        starts, so this waits (up to `timeout_s`) for it to be attached, connected and running."""
        from .input_files import MANAGED_ROOT, READY_MARKER, marker_text

        if self.environment.mode != "managed":
            raise ValidationError("Input files are uploaded only to a managed container.")
        from .input_archive import InputService

        started = time.monotonic()
        deadline = started + timeout_s

        def remaining(cap: float) -> float:
            if cancel_event is not None and cancel_event.is_set():
                raise BridgeError("The upload was cancelled.", code="cancelled")
            left = deadline - time.monotonic()
            if left <= 0:
                raise BridgeError("Input upload deadline exceeded.", code="input_upload_failed")
            return min(left, cap)

        svc = InputService(self.pool.asb, remaining)
        env_id: str | None = None
        while True:
            remaining(poll_s)
            env_id = env_id or self.pool._managed_target(self)
            if env_id is not None:
                try:
                    st = svc.status(env_id, timeout=remaining(30))
                except BridgeError:
                    st = {}
                self.check_capacity(st)
                if st.get("status") == "connected" and st.get("phase") in (None, "running"):
                    break
            if time.monotonic() >= deadline:
                raise BridgeError(
                    "The container did not come up in time for the input files.", code="input_upload_failed"
                )
            if cancel_event is not None:
                cancel_event.wait(remaining(poll_s))
            else:
                time.sleep(remaining(poll_s))
        try:
            from .input_archive import upload_archive
            from .input_staging import _current

            upload = _current.get()
            individual = upload_archive(svc, env_id, files, remaining, upload) if upload else files
            folders = sorted({MANAGED_ROOT + "/" + f.path.rsplit("/", 1)[0] for f in individual if "/" in f.path})
            if folders:
                result = svc.execute(
                    env_id,
                    ["mkdir", "-p", *folders],
                    cwd=MANAGED_ROOT,
                    timeout_ms=max(1, int(remaining(30) * 1000)),
                    rpc_timeout=remaining(60),
                )
                if result["exit_code"] != 0:
                    raise BridgeError("Cannot create input folders.", code="input_upload_failed")

            def write_input(f):
                svc.write_file(env_id, f"{MANAGED_ROOT}/{f.path}", f.data, timeout=remaining(300))

            # The first write invalidates a prior turn's marker. Batch the remaining independent
            # write/readback pairs, carrying the staging context and deadline into every thread.
            if individual and (not upload or not upload.written):
                write_input(individual[0])
                individual = individual[1:]
            if len(individual) == 1:
                write_input(individual[0])
            elif individual:
                with ThreadPoolExecutor(max_workers=4, thread_name_prefix="managed-input") as executor:
                    for start in range(0, len(individual), 4):
                        batch = [
                            executor.submit(copy_context().run, write_input, f) for f in individual[start : start + 4]
                        ]
                        for task in batch:
                            task.result()
            if marker:
                svc.write_file(env_id, f"{MANAGED_ROOT}/{READY_MARKER}", marker_text(files), timeout=remaining(300))
        except BridgeError as exc:
            if marker:
                try:
                    svc.write_file(
                        env_id, f"{MANAGED_ROOT}/{READY_MARKER}", marker_text(files, exc.code), timeout=remaining(30)
                    )
                except BridgeError:
                    pass
            raise BridgeError(
                "The input files could not be written into the container.",
                code="input_upload_failed",
                details={
                    "cause": exc.code,
                    **({"write_access_lost": True} if exc.details.get("write_access_lost") else {}),
                },
            ) from exc
        return {
            "delivery": "managed_upload",
            "count": len(files),
            "bytes": sum(len(f.data) for f in files),
            "seconds": round(time.monotonic() - started, 1),
        }

    def _instruction_fields(self, handle: TurnHandle | None, override: str | None = None) -> dict[str, Any]:
        """Use only this generation's admitted message as evidence, never a successful bind.

        A steer shares its active turn. A new turn can reuse only a completed predecessor.
        Fingerprint the effective policy too, since writes and network can change in place.
        """
        prior = self._turn
        # Steers share the effective policy pinned at start, including a per-call override.
        if handle is None and prior and prior.status not in TERMINAL_TURN_STATES and prior.instruction_text is not None:
            text = prior.instruction_text
        else:
            text = self.pool.effective_instructions(
                override or self.client_instructions, self.environment, setup=self.environment_config
            )
        if not text and (prior is None or prior.instruction_key is None):
            return {}
        text = text or ""
        key = (self.fingerprint, key_hash(text))
        context = self.last_context or {}
        signals = prior.signals if prior else {}
        reuse = (
            self.isolation == "isolated"
            and self.config_path != "per_turn_instructions"
            and prior is not None
            and prior.instruction_key == key
            and prior.turn_id
            and signals.get("instructions") in ("message", "retained")
            and (handle is None or prior.status == TURN_COMPLETED)
            and prior.instruction_epoch == prior._driver.instruction_epoch
            and not (
                prior.instruction_context is not self.last_context
                and (context.get("context_reset") or (context.get("compactions") and not prior._driver.compacted))
            )
        )
        if handle is not None:
            handle.instruction_key = key
            handle.instruction_text = text
            if prior:
                handle._driver.replayed_compactions = prior._driver.replayed_compactions
                if prior._driver.compacted and prior.turn_id:
                    handle._driver.replayed_compactions.add(prior.turn_id)
            if reuse:
                handle._driver.retained_instructions = text
            handle._driver.signals["instructions"] = "retained" if reuse else "message"
            handle._driver.signals["instruction_tokens_estimate"] = 0 if reuse else estimate_tokens(text)
        return {} if reuse else {"developer_instructions": text}

    def _turn_fields(
        self,
        client_policy: ClientToolPolicy | None = None,
        *,
        handle: TurnHandle | None = None,
        override: str | None = None,
    ) -> dict[str, Any]:
        """Per-turn AddUserMessage fields: the context window (re-asserted every turn, see
        TOOL-57 anomaly b), the environment's sandbox policy and, for pc_readonly, the PC itself."""
        fields = self._instruction_fields(handle, override)
        window = self.requested.get("context_window")
        if self.origin == "fork" and self.isolation == "isolated" and isinstance(window, int):
            # The auto-compact limit goes with the window: left alone it stays the model's default (sized
            # for the default window), so a tool loop on a smaller window overshoots it and the server
            # compacts late, from far beyond the window (QA round 3: 190k on a 128k window, then the
            # worker's next turn had lost its whole conversation).
            config: dict[str, Any] = {
                "model_context_window": window,
                "model_auto_compact_token_limit": auto_compact_limit(window),
            }
            if self.subagents.get("mechanism") == "preamble+agents_limit":
                config.update(SUBAGENT_LIMIT_CONFIG)
            fields["config"] = config
        env = self.environment
        if not env.own_tools:
            # Only the isolated client-tool path has no worker filesystem. Reassert
            # the empty environment alongside the policy, even on a reused fork.
            if client_policy and self.isolation == "isolated" and self.tool_meta:
                fields["environments"] = []
                fields["sandbox_policy"] = client_policy.sandbox_policy()
                fields["approval_policy"] = NEVER_APPROVAL_POLICY if client_policy.never else DEFAULT_APPROVAL_POLICY
                fields["allow_danger_sandbox"] = client_policy.never or client_policy.sandbox == "danger-full-access"
            return fields
        fields["sandbox_policy"] = env.sandbox_policy()
        if env.mode == "pc_readonly":
            # The worker reads only the operator's selected root (never the home folder by default).
            root = validate_pc_root(env.pc_cwd)
            if self.pc_environment_id is None:
                self.pc_environment_id = computer_environment(self.pool.backend, "user")
                _log.warning(
                    "pc_readonly worker %s: a remote model reads files on THIS PC under the selected root",
                    short_hash(self.thread_id, 8),
                )
            fields["environments"] = [{"existing": {"environment_id": self.pc_environment_id, "cwd": root}}]
        return fields

    def _map_code(self, code: str | None) -> str | None:
        if code == "usage_limit_exceeded" and self.route in (ROUTE_DOT_WORKER, ROUTE_DOT_WORKER_SHARED):
            return DotWorkerLimitError.code
        return code

    def _resolve_tool(self, raw_name: str, namespace: str | None) -> tuple[str, str | None, str]:
        """Map a worker tool call to the client tool it names. Only (name, namespace) pairs advertised in
        this worker's current tool list resolve; anything else is refused (ToolNotAdvertisedError) and
        answered to the worker, never forwarded: a client may dispatch by name from a wider registry."""
        found = self.tool_meta.get((raw_name, namespace))
        if found is not None:
            return found
        if namespace is None:
            # The server dropped the namespace: accept only an unambiguous advertised name, and count it.
            named = [meta for (name, _ns), meta in self.tool_meta.items() if name == raw_name]
            if len(named) == 1:
                note_drift("toolCallNamespace", ["missing"], home=self.pool.home)
                return named[0]
        raise ToolNotAdvertisedError(
            f"Tool {unalias_tool_name(raw_name)!r}"
            + (f" in namespace {namespace!r}" if namespace else "")
            + " was not offered in this request; use only the tools you were given."
        )

    def binding(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "key_hash": self.key_hash[:12],
            "thread_hash": short_hash(self.thread_id, 32),
        }

    def matches_binding(self, expected: dict[str, Any]) -> bool:
        current = self.binding()
        return all(expected.get(k, v) == v for k, v in current.items())

    def _mark_provisioning(self, possible: bool) -> bool:
        """Persist possible first dispatch before sending, even if admission loses its reply."""
        changed = False

        def mark(row):
            nonlocal changed
            if (
                not row
                or row.get("thread_id") != self.thread_id
                or row.get("generation") != self.generation
                or row.get("owner") != self.pool.owner
                or row.get("status") not in ACTIVE_STATES
            ):
                raise BridgeError("Managed worker changed before dispatch.", code="worker_lost")
            if possible and (name := getattr(worker_startup.get(), "capture_owner", None)):
                row["capture_record"] = hashlib.sha256(name.encode()).hexdigest()
            if row.get("provisioning_possible") is False or not possible:
                row["provisioning_possible"] = possible
                changed = True
            return row

        self.pool.registry.update(self.key_hash, mark)
        return changed

    def _claim_tool_timeout(self, turn_id) -> bool | None:
        """Claim the timeout before sending it. A successor must never race that RPC with the client result.

        False: the call went on elsewhere. None: nobody can say at present, so ask again later."""
        registry = self.pool.registry

        def ours(row):
            # Without a record no other gateway can take this worker.
            return row is None or (
                row.get("owner") == self.pool.owner
                and self.pool._custody(self, row) == "ours"
                and not (turn_id and row.get("left_turn") == turn_id)
            )

        try:
            with registry.lock:
                rows = registry.load()
                row = rows.get(self.key_hash)
                if not ours(row):
                    return False
                if row is not None and turn_id and row.get("tool_timeout_turn") != turn_id:
                    row["tool_timeout_turn"] = turn_id
                    registry.save(rows)
                return True
        except (BridgeError, OSError) as exc:
            # The disk may become writable and a successor may take the worker while our RPC is in flight.
            _log.warning("Tool timeout claim unavailable (%s). Retrying before sending it.", type(exc).__name__)
            return None

    def tool_timeout_started(self, turn_id: str) -> bool:
        row = self.pool._row(self.key_hash) or {}
        return bool(turn_id and row.get("tool_timeout_turn") == turn_id)

    def recover_existing(self, turn_id, answered=(), *, files: FileScope | None = None, receipt=None):
        with self._lock:
            if self._turn is not None and self._turn.status not in TERMINAL_TURN_STATES:
                if self._turn.turn_id == turn_id:
                    if self._turn._driver.generated.files != files:
                        raise BridgeError("Worker file scope changed.", code="worker_lost")
                    return self._turn
                raise BridgeError("A different turn is active.", code="busy")
            driver = AsbTurnDriver(
                self.pool.asb,
                self.thread_id,
                files=files,
                drift_home=self.pool.home,
                tool_resolver=self._resolve_tool,
                tool_deadline_s=self.pool.tool_deadline_s,
                still_ours=self._claim_tool_timeout,
                turn_timeout_s=self.pool.turn_timeout_s,
                on_finish=self._on_finish,
            )
            if self.route != ROUTE_CODEX_PREWARM:
                driver.limit_scope = dot_limits.scope(self.pool.home)
            if self._turn is not None and self._turn.turn_id == turn_id:
                driver.generated.reuse(self._turn._driver.generated)
            driver.signals["instructions"] = "unverified"
            self._turn = handle = TurnHandle(self, driver)
        driver.recover_existing(turn_id, answered)
        if self.pool.gateway_recover:
            self.pool.gateway_recover(handle, receipt)
        return handle

    @_measure("attach_ms")
    def start_turn(
        self,
        text: TurnInput,
        *,
        files: FileScope | None = None,
        deadline: float | None = None,
        model: str,
        effort: str | None,
        client_policy: ClientToolPolicy | None = None,
        developer_instructions: str | None = None,
        output_schema: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TurnHandle:
        if not isinstance(model, str) or not model.strip():
            raise ValidationError("model is required.")
        text = checked_input(text)
        norm_effort = _validate_effort(effort) if effort is not None else None
        driver = AsbTurnDriver(
            self.pool.asb,
            self.thread_id,
            deadline=deadline,
            files=files,
            drift_home=self.pool.home,
            tool_resolver=self._resolve_tool,
            tool_deadline_s=self.pool.tool_deadline_s,
            still_ours=self._claim_tool_timeout,
            turn_timeout_s=self.pool.turn_timeout_s,
            on_finish=self._on_finish,
        )
        if self.route != ROUTE_CODEX_PREWARM:
            dot_limits.admit(self.pool.home)
            driver.limit_scope = dot_limits.scope(self.pool.home)
        handle = TurnHandle(self, driver)
        with self._lock:
            if self._turn is not None and self._turn.status not in TERMINAL_TURN_STATES:
                raise BridgeError("A turn is already running on this worker.", code="busy")
            if self._turn is not None and self._turn.turn_id:
                driver._pre_existing_turns.add(self._turn.turn_id)
            if self.pool._released(self):
                raise BridgeError("Worker was released.", code="worker_released")
            fields = self._turn_fields(client_policy, handle=handle, override=developer_instructions)
            if self.pool._released(self):
                raise BridgeError("Worker released during preflight.", code="worker_released")
            if self._usage_baseline is not None:
                driver.meter.baseline = dict(self._usage_baseline)
                driver.meter.baseline_gap = self._usage_gap
            if self.route != ROUTE_CODEX_PREWARM:
                driver.probe_dispatch = dot_limits.admit(self.pool.home, dispatch=True)
            self._turn = handle
            self._starting_spare = False
        self.requested.update(model=model.strip(), effort=norm_effort)
        self.last_used = self.pool.monotonic()
        redundancy: dict[str, Any] = {}
        if self.pool.turn_redundancy and self.route != ROUTE_CODEX_PREWARM:
            redundancy = {
                "turn_context": {
                    "originator": self.source_originator or ORBIT_SERVICE_NAME,
                    "modelSlug": model.strip(),
                },
                "mode": "start_if_idle",
            }
        try:
            first_dispatch = False
            try:
                first_dispatch = self.environment.mode == "managed" and self._mark_provisioning(True)
                with _spare_budget(deadline, cancel_event):
                    driver.start(
                        text,
                        model=model.strip(),
                        effort=norm_effort,
                        output_schema=output_schema,
                        resume=True,
                        cancel_event=cancel_event,
                        **fields,
                        **redundancy,
                    )
            except BaseException as exc:
                dot_limits.finish_probe(
                    self.pool.home, getattr(driver, "limit_scope", None), getattr(driver, "probe_dispatch", None)
                )
                startup = worker_startup.get()
                if first_dispatch and isinstance(exc, CloudEnvBusyError):
                    slot = ContainerLock.compute(compute_root(self.pool.home, self.pool.asb))
                    exc.retry_after = max(exc.retry_after or 0, slot.note_refused())
                    exc.capacity_recorded = True
                if first_dispatch and (rejected_before_commit(exc) or (startup and startup.submission == "rejected")):
                    self._mark_provisioning(False)
                raise
        except UsageLimitExceededError as exc:
            self.pool._record(self, status="idle")
            if self.route != ROUTE_CODEX_PREWARM and not isinstance(
                exc, (DotWorkerLimitError, Throttled, WorkspaceCreditsExhaustedError)
            ):
                dot_limits.remember_worker(self.pool.home, exc, key=driver.limit_scope)
                raise DotWorkerLimitError(
                    str(exc),
                    method=exc.method,
                    rpc_code=exc.rpc_code,
                    status_code=exc.status_code,
                    codex_error_info=exc.codex_error_info,
                    retry_after=exc.retry_after,
                    details=exc.details,
                ) from exc
            raise
        except ModelUnavailableError as exc:
            from . import model_health

            if self.route != ROUTE_CODEX_PREWARM:
                model_health.observe_refusal(self.pool.home, driver.limit_scope, model, exc)
            raise
        except ThreadNotFoundError:
            self.pool._record(self, status="lost")
            raise
        self.pool._record(self, status="active")
        # A short refusal can finish while start() is still publishing its handle.
        if handle.status in TERMINAL_TURN_STATES:
            self.pool._record(self, status="lost" if handle.error_code == "thread_not_found" else "idle")
        return handle

    def _on_finish(self, driver: AsbTurnDriver) -> None:
        """Rebuild `confirmed` for the turn that just ended, from server-side signals only."""
        # Keep the thread watermark for replay detection, but never bill across a gap.
        self._usage_baseline = driver.meter.baseline
        self._usage_gap = driver.status != TURN_COMPLETED or not driver.meter.calls or driver.meter.baseline_gap
        signals = driver.signals
        if self.environment.mode == "managed" and driver.error_code == "cloud_env_busy":
            ContainerLock.compute(compute_root(self.pool.home, self.pool.asb)).note_refused()
        if self._map_code(driver.error_code) == dot_limits.WORKER:
            dot_limits.remember_worker(
                self.pool.home, driver.upstream_error, turn=driver.turn_id, key=getattr(driver, "limit_scope", None)
            )
        elif self.route != ROUTE_CODEX_PREWARM and driver.status == TURN_COMPLETED:
            dot_limits.remember_success(self.pool.home, getattr(driver, "limit_scope", None), turn=driver.turn_id)
        if driver.status != TURN_COMPLETED:
            dot_limits.finish_probe(
                self.pool.home, getattr(driver, "limit_scope", None), getattr(driver, "probe_dispatch", None)
            )
        confirmed: dict[str, Any] = {
            "route": self.route,
            "isolation": self.isolation,
            "strategy": self.strategy,
            "billing_basis": BILLING_BASIS.get(self.strategy),
        }
        for name in ("instructions", "instruction_tokens_estimate"):
            if name in signals:
                confirmed[name] = signals[name]
        if self.subagents:
            confirmed["subagents"] = dict(self.subagents)
        if self.config_path:
            confirmed["config_path"] = self.config_path
        if self.confirmed.get("fork_history"):
            confirmed["fork_history"] = self.confirmed["fork_history"]
        if self.inherited_turns is not None or "fork_history" in confirmed:
            confirmed["fork_inherited_turns"] = self.inherited_turns
        if self.thread_effort is not None:
            confirmed["thread_effort"] = self.thread_effort
            confirmed["inherited_thread_effort"] = self.thread_effort
        if signals.get("tool_not_advertised"):
            # Calls the worker made to tools the client did not offer; refused, never forwarded.
            confirmed["tool_not_advertised"] = list(signals["tool_not_advertised"])
        if signals.get("subAgentActivity"):
            confirmed["subagent_activity"] = list(signals["subAgentActivity"])[-8:]
            if self.subagents.get("policy") == "client":
                # Cloud sub-agents ran although the client policy forbids them: report, never hide.
                confirmed["policy_violation"] = "cloud_subagent"
        update = signals.get("configurationUpdate")
        asked = self.requested.get("effort")
        if isinstance(update, dict) and update.get("effort"):
            self.effective_effort = update["effort"]
            confirmed["effort_evidence"] = "configuration_update"
        elif self.effective_effort is not None:
            confirmed["effort_evidence"] = "unchanged_since_confirmed"
        elif (
            self.thread_effort is not None
            and driver.status == TURN_COMPLETED
            and (asked is None or asked == self.thread_effort)
        ):
            # The server emits a configurationUpdate only when the effort differs from the thread's own
            # (measured): a completed turn at the thread's effort ran at that effort.
            self.effective_effort = self.thread_effort
            confirmed["effort_evidence"] = "thread_default"
        else:
            confirmed["effort_evidence"] = "unverified"
        # Always present (None when unproven), so every worker's confirmed block has the same keys.
        confirmed["effort"] = self.effective_effort
        if signals.get("modelContextWindow"):
            confirmed["context_window"] = signals["modelContextWindow"]
            confirmed["context_window_evidence"] = "turn"
        elif self.confirmed.get("context_window"):
            confirmed["context_window"] = self.confirmed["context_window"]
            confirmed["context_window_evidence"] = "previous_turn"
        asked = self.requested.get("context_window")
        effective = confirmed.get("context_window")
        if type(asked) is int and asked > 0 and type(effective) is int:
            confirmed["effective_window_percent"] = round(100 * effective / asked, 2)
        if self.environment.own_tools:
            confirmed["environment"] = self.environment.to_dict()
            if self.environment_config:
                confirmed["environment_config"] = dict(self.environment_config)
            if signals.get("environmentActivity"):
                confirmed["environment_activity"] = signals["environmentActivity"]
        if driver.first_output_ms is not None:
            confirmed["first_output_ms"] = driver.first_output_ms
        confirmed["model_accepted"] = driver.status == TURN_COMPLETED
        if driver.status == TURN_COMPLETED:
            confirmed["model"] = self.requested.get("model")
        if isinstance(update, dict) and update.get("model"):
            confirmed["model"] = update["model"]
        rerouted = signals.get("modelRerouted")
        if isinstance(rerouted, dict) and rerouted.get("to_model"):
            confirmed["rerouted_to"] = rerouted["to_model"]
            confirmed["model"] = rerouted["to_model"]
        if driver.status == TURN_COMPLETED and self.route != ROUTE_CODEX_PREWARM:
            from . import model_health

            model_health.observe(
                self.pool.home, getattr(driver, "limit_scope", None), confirmed.get("model"), accepted=True
            )
        if driver.usage:
            confirmed["usage"] = driver.meter.report()
            confirmed["last_call_usage"] = dict(driver.usage)
            if driver.meter.baseline is not None:
                confirmed["thread_total"] = {k: v for k, v in driver.meter.baseline.items() if k.endswith("_tokens")}
        context = driver.context_report() if hasattr(driver, "context_report") else {}
        if context:
            previous = self.last_context or {}
            # The conversation was lost: the previous turn compacted, and this turn starts far below where
            # it ended without compacting first (QA round 3: a managed worker's next turn knew nothing).
            reset = bool(
                previous.get("compactions")
                and previous.get("context_tokens")
                and not context.get("compacted_before_first_request")
                and context["first_input_tokens"] < previous["context_tokens"] * CONTEXT_RESET_RATIO
            )
            context["context_reset"] = reset
            confirmed["context"] = context
            self.last_context = context
        mismatch = settings_mismatch(self.requested, dict(confirmed, status=driver.status))
        if mismatch:
            confirmed["settings_mismatch"] = mismatch
            if "context_window" in mismatch:
                confirmed["context_window_mismatch"] = True
        self.confirmed = confirmed
        self.last_used = self.pool.monotonic()
        status = "lost" if driver.error_code == "thread_not_found" else "idle"
        self.pool._record(self, status=status, turn_finished=True)
        self.pool.flush_drift()


def turn_confirmation(info, status=None):
    """Discard inherited settings as evidence of what a failed turn actually ran."""
    if info.get("model_accepted") is not False and (info.get("status") or status) not in (
        "failed",
        "refused",
        "cancelled",
        "interrupted",
        "partial_failure",
    ):
        return info
    # Legacy confirmed blocks predate evidence labels. An explicit model and settings in
    # such a block remain the recorded confirmation of that turn.
    legacy_confirmed = bool(info.get("model") and "model_accepted" not in info)
    result = dict(info)
    if info.get("effort_evidence") != "configuration_update" and not (
        legacy_confirmed and "effort_evidence" not in info
    ):
        result["effort"] = None
    if info.get("context_window_evidence") != "turn" and not (
        legacy_confirmed and "context_window_evidence" not in info
    ):
        result.pop("context_window", None)
        result.pop("context_window_mismatch", None)
        result.pop("effective_window_percent", None)
    if mismatch := result.pop("settings_mismatch", None):
        verified = {key: value for key, value in mismatch.items() if result.get(key) is not None}
        if verified:
            result["settings_mismatch"] = verified
    return result


def settings_mismatch(requested: dict, confirmed: dict) -> dict[str, dict[str, Any]]:
    """Requested versus server-confirmed model, effort and context window, one entry per setting the server
    confirmed differently: {"effort": {"requested": "ultra", "confirmed": "xhigh"}}. A setting the server has
    not confirmed (None) is no mismatch; effort_evidence and context_window_evidence say so. A window counts
    when the server applied less than 90% of the request (it normally applies 95%). Every receipt, wait,
    result and list view, and the mid-turn settings_warning, read this one comparison."""
    out: dict[str, dict[str, Any]] = {}
    confirmed = turn_confirmation(confirmed)
    for key in ("model", "effort"):
        asked, got = requested.get(key), confirmed.get(key)
        if isinstance(asked, str) and isinstance(got, str) and got and asked.strip().lower() != got.strip().lower():
            out[key] = {"requested": asked, "confirmed": got}
    asked, got = requested.get("context_window"), confirmed.get("context_window")
    if type(asked) is int and asked > 0 and type(got) is int and got < asked * 0.9:
        out["context_window"] = {"requested": asked, "confirmed": got}
    return out


def _process_start(pid):
    """OS process birth stamp, independent of wall-clock changes and PID reuse."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = wintypes.HANDLE
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                # Only ERROR_INVALID_PARAMETER proves that the PID does not exist.
                return "" if ctypes.get_last_error() == 87 else None
            handle = wintypes.HANDLE(handle)
            try:
                times = [wintypes.FILETIME() for _ in range(4)]
                if kernel.GetProcessTimes(handle, *(ctypes.byref(v) for v in times)):
                    return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            finally:
                kernel.CloseHandle(handle)
        elif Path("/proc/self/stat").exists():
            stamp = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[19]
            return stamp.decode("ascii")
        else:
            return subprocess.check_output(["ps", "-p", str(pid), "-o", "lstart="], timeout=2).decode().strip()
    except (OSError, ValueError, OverflowError, IndexError, subprocess.SubprocessError):
        return None
    return None


def _pid_alive(pid):
    if os.name == "nt":
        return _process_start(pid) != ""
    from .container_lock import _pid_alive as alive

    return alive(pid)


def owner_locked(path):
    # FileLock can create, truncate or unlink the lease file. A shared lock
    # on its existing first byte detects the exclusive owner without writing.
    try:
        with path.open("rb") as lease:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lease.fileno(), msvcrt.LK_NBRLCK, 1)
            else:
                import fcntl

                fcntl.flock(lease.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _fork_owner(registry, slot, held):
    path = registry.root / "managed-owner.json"
    try:
        proof = json.loads(read_shared(path))
    except FileNotFoundError:
        return "unknown", None
    if not isinstance(proof, dict) or any(proof.get(k) != held.get(k) for k in ("session", "worker")):
        return "unknown", None
    owner, pid = proof.get("owner"), proof.get("pid")
    if (
        proof.get("account") != slot.dir.parent.name
        or proof.get("host") != _hash(slot.host)
        or not isinstance(owner, str)
        or not re.fullmatch("[a-f0-9]{32}", owner)
        or type(pid) is not int
        or pid <= 0
        or not isinstance(proof.get("process_start"), str)
        or not proof["process_start"].strip()
    ):
        return "unknown", None
    lease = registry.root / (owner + ".owner")
    if not _pid_alive(pid):
        return "dead", lease
    started = _process_start(pid)
    if not started:
        return "unknown", lease
    return ("alive" if started == proof["process_start"] else "dead"), lease


def _claim_phase(registry, held, journal, view):
    """Check both copies without triggering registry repair. Label unreadable evidence too."""
    worker, session = held["worker"], held["session"]
    for label, path in (("registry", registry.path), ("registry_backup", registry.backup)):
        view["blocked_check"] = label
        try:
            rows = _parse_registry(read_shared(path))
        except FileNotFoundError:
            continue
        if worker in rows or any(r.get("compute_owner") == session for r in rows.values()):
            return "registered"
    view["blocked_check"] = "fork_journal"
    data = journal._load()
    keys = {worker, session}
    if keys.intersection(data["made"]):
        return "fork_journal"
    for ref, entry in data["uncertain"].items():
        claim = entry.get("reservation", {})
        if (
            claim.get("worker") == worker
            or claim.get("compute_owner") == session
            or ref in keys
            or entry["source"] in keys
            or keys.intersection(entry["archived"])
        ):
            return "fork_journal"
    view.pop("blocked_check")
    return "acquiring"


def _legacy_receipt(agents, held, view):
    """Only the full worker hash binds an account reservation to this profile's close history."""
    view["blocked_check"] = "closed_generation"
    matches = []
    for path in agents.iterdir():
        if path.suffix != ".closed":
            continue
        mark = json.loads(read_shared(path))
        if not isinstance(mark, dict) or path.is_symlink():
            return None
        generation, name = mark.get("generation_id"), mark.get("name")
        if (
            not isinstance(generation, str)
            or not re.fullmatch("[a-f0-9]{32}", generation)
            or not isinstance(name, str)
            or not name
        ):
            return None
        if key_hash(f"agent:{generation}:{name}") == held["worker"]:
            matches.append(mark)
    if len(matches) != 1:
        return None
    mark = matches[0]
    closed = epoch_of(mark.get("closed_at"))
    if (
        closed is None
        or not held["since"] <= closed <= time.time()
        or mark.get("remote_archive") not in ("not_needed", "confirmed")
        or mark.get("status", "closed") != "closed"
    ):
        return None
    view["blocked_check"] = "active_generation"
    for path in agents.iterdir():
        if path.suffix != ".json":
            continue
        row = json.loads(read_shared(path))
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not re.fullmatch("[a-f0-9]{32}", row["id"])
            or row["id"] == mark["generation_id"]
        ):
            return None
    return mark


@contextmanager
def _acquiring(lock):
    """Serialize opening and retiring the same inode, never the work under the lock."""
    if os.name != "posix":
        with lock.acquire(timeout=0):
            yield
        return
    path = Path(lock.lock_file)
    guard = FileLock(str(path.with_name(path.name[:2] + ".acquire.guard")))
    with ExitStack() as held:
        with guard.acquire(timeout=1, poll_interval=0.005):
            held.enter_context(lock.acquire(timeout=0))
            original = path.lstat()
        try:
            yield
        finally:
            if lock.lock_counter == 1:
                with suppress(OSError, Timeout), guard.acquire(timeout=1, poll_interval=0.005):
                    # Older callers take the key lock without the guard. Retire it while we still own it.
                    current = path.lstat()
                    if current.st_size == 0 and os.path.samestat(original, current):
                        path.unlink()


def _legacy_fork(slot, held, registry, journal, leases, gate, view, inspect_only):
    from .env_access import _verified_computers

    worker, session = held["worker"], held["session"]
    agents = registry.root.parent / "agents"
    view.update(reason="owner_unknown", blocked_check="process_identity")
    if (
        any(
            k in held
            for k in ("pid", "process_start", "owner_pid", "owner_started_at", "process_start_time", "start_time")
        )
        or held.get("v") != 1
        or held.get("holder") != f"managed session {session[:8]}"
        or not re.fullmatch("[a-f0-9]{64}", worker)
    ):
        return

    # The account file historically had no process fields. Never downgrade a damaged sidecar.
    def local_proof():
        view["blocked_check"] = "reservation_changed"
        if slot.holder() != held:
            return None
        view["blocked_check"] = "process_identity"
        try:
            proof = json.loads(read_shared(registry.root / "managed-owner.json"))
        except FileNotFoundError:
            pass
        else:
            if (
                not isinstance(proof, dict)
                or proof.get("worker") in (None, worker)
                or proof.get("session") in (None, session)
            ):
                return None
        view["blocked_check"] = "age"
        acquired = epoch_of(held.get("acquired_at"))
        if (
            acquired is None
            or abs(held["since"] - acquired) > 2
            or slot.clock() - max(held["since"], acquired) <= COOLDOWN_MAX_S + 300
        ):
            return None
        mark = _legacy_receipt(agents, held, view)
        if not mark:
            return None
        view["phase"] = _claim_phase(registry, held, journal, view)
        if view["phase"] != "acquiring":
            return None
        view["blocked_check"] = "owner_lock"
        owners = {session, worker, mark["generation_id"]}
        # The profile gate uses the agent name and team session, unlike the account slot.
        profile = leases.legacy_slot
        local = profile._read(profile.path)
        if local is not None and local.get("worker") in (mark["name"], worker):
            owner = local.get("session")
            if not isinstance(owner, str) or not re.fullmatch("[a-f0-9]{32}", owner):
                return None
            owners.add(owner)
        for record in (held, mark):
            if "owner" in record:
                owner = record["owner"]
                if not isinstance(owner, str) or not re.fullmatch("[a-f0-9]{32}", owner):
                    return None
                owners.add(owner)
        view["blocked_check"] = "pending_draft"
        identities = owners | {key_hash(owner) for owner in owners}
        for row in leases.records().values():
            if row["mode"] != "draft" or row.get("account") not in (None, slot.dir.parent.name):
                continue
            links = [
                row[k] for k in ("setup_owner", "owner", "compute_owner", "worker", "session") if row.get(k) is not None
            ]
            if not links or any(not isinstance(link, str) or not link or link in identities for link in links):
                return None
        return mark, owners

    initial = local_proof()
    if not initial:
        return
    view.update(blocked_check="inventory", inventory="unverified")
    if inspect_only:
        return
    with request_deadline(time.monotonic() + 10):
        _verified_computers(leases.backend)
    view["inventory"] = "clear"
    # Do not hold the team or registry locks across the inventory request.
    with ExitStack() as locks:
        view["blocked_check"] = "owner_lock"
        locks.enter_context(gate or FileLock(str(registry.root / "managed.lock"), timeout=0))
        locks.enter_context(_acquiring(FileLock(str(registry.root / (worker + ".acquire.lock")))))
        for label, lock in (
            ("closed_generation", FileLock(str(agents / "team.lock"))),
            ("registry", registry.lock),
            ("fork_journal", journal.lock),
            ("pending_draft", leases.lock),
            ("owner_lock", leases.legacy_slot.mutex),
            ("reservation_changed", slot.mutex),
        ):
            view["blocked_check"] = label
            locks.enter_context(lock.acquire(timeout=0))
        current = local_proof()
        if not current:
            return
        view["blocked_check"] = "closed_generation"
        if current != initial:
            return
        view["blocked_check"] = "owner_lock"
        for owner in sorted(current[1]):
            for root in (agents, registry.root):
                path = root / (owner + ".owner")
                if path.is_symlink():
                    return
                if path.exists():
                    locks.enter_context(FileLock(str(path), timeout=0))
        checks = dict(
            legacy=True, closed_generation=True, no_references=True, inventory=True, age=True, owner_unlocked=True
        )
        ref = key_hash(f"{worker}:{session}")
        view["blocked_check"] = "journal_write"
        journal.record_reconciliation(ref, state="prepared", age_s=view["age_s"], checks=checks)
        view["blocked_check"] = "reservation_changed"
        if slot.release(session=session, worker=worker, stopped=False, provisioned=False) != "released":
            return
        view.pop("holder", None)
        view.update(state="released", reason="legacy_closed", checks=checks)
        for key in ("blocked_check", "retry_after_s", "recovery"):
            view.pop(key)
        try:
            journal.record_reconciliation(ref, state="released", age_s=view["age_s"], checks=checks)
        except OSError:
            # The prepared record already contains the complete proof. Never restore a released slot.
            view["journal_state"] = "prepared"


def _reconcile_profile_stop(leases, held, inspect_only, *, gate=None):
    """The legacy queue gate records a team name, not the account fork's worker hash."""
    from .env_access import _verified_computers
    from .slot_holders import profile_holder

    slot = leases.legacy_slot
    session, name = held.get("session"), held.get("worker")
    profile = slot.dir
    agents = profile / "agents"
    registry = WorkerRegistry(profile / "workers")
    journal = ForkLedger(registry.root, time.time)
    view = dict(
        state="stopping",
        phase="unknown",
        reason="profile_slot",
        holder=profile_holder(leases.home, held),
        owner_liveness="unknown",
        blocked_check="reservation",
        retry_after_s=120,
        recovery=f'dot_bridge --codex-home "{leases.home}" env gc --json',
    )
    if not all(isinstance(k, str) and k for k in (session, name)) or session.startswith("env-"):
        return view
    try:
        since = epoch_of(held.get("since"))
        if since is None or since > slot.clock() or slot.path.is_symlink():
            return view
        view["age_s"] = int(slot.clock() - since)
        if inspect_only:
            return view
        account = leases.slot

        def proof():
            view["blocked_check"] = "reservation_changed"
            if slot.holder() != held or account.holder():
                return None
            view["blocked_check"] = "registry"
            if any(
                ("account" not in r or r["mode"] == "fork") and r.get("state") != "unverified_stopped"
                for r in leases.records().values()
            ):
                return None
            try:
                rows = _parse_registry(read_shared(registry.path))
            except FileNotFoundError:
                rows = {}
            if any(
                (row.get("environment") or {}).get("mode") == "managed"
                and (
                    row.get("status") in CONTAINER_HOLDING_STATES
                    or row.get("container") in ("stopping", "still_running", "unverified", "not_archived")
                )
                for row in rows.values()
            ):
                return None
            if journal._load()["uncertain"]:
                return None
            view["blocked_check"] = "active_generation"
            for path in agents.glob("*.json"):
                row = json.loads(read_shared(path))
                if (
                    not isinstance(row, dict)
                    or path.is_symlink()
                    or row.get("name") == name
                    or row.get("slot_owner") == session
                ):
                    return None
            closed = []
            for path in agents.glob("*.closed"):
                mark = json.loads(read_shared(path))
                if not isinstance(mark, dict) or path.is_symlink():
                    return None
                if (
                    mark.get("name") == name
                    and mark.get("slot_owner") == session
                    and mark.get("generation_id") == held.get("generation_id")
                    and re.fullmatch("[a-f0-9]{32}", str(held.get("slot_id")))
                    and mark.get("slot_id") == held["slot_id"]
                    and mark.get("container") in ("stopped", "not_provisioned")
                    and mark.get("remote_archive") in ("confirmed", "not_needed")
                    and mark.get("status", "closed") == "closed"
                    and since <= (epoch_of(mark.get("closed_at")) or 0) <= slot.clock()
                    and re.fullmatch("[a-f0-9]{32}", str(mark.get("generation_id")))
                ):
                    closed.append(mark)
            return closed if len(closed) <= 1 else None

        initial = proof()
        if initial is None:
            return view
        if not initial:
            view.update(blocked_check="inventory", inventory="unverified")
            with request_deadline(time.monotonic() + 10):
                _verified_computers(leases.backend)
            view["inventory"] = "clear"
        view["blocked_check"] = "owner_lock"
        with ExitStack() as locks:
            for lock in (
                gate or FileLock(str(registry.root / "managed.lock")),
                FileLock(str(agents / "team.lock")),
                registry.lock,
                journal.lock,
                leases.lock,
                slot.mutex,
                account.mutex,
            ):
                locks.enter_context(lock.acquire(timeout=0))
            if re.fullmatch("[a-f0-9]{32}", session):
                owner = agents / (session + ".owner")
                if owner.is_symlink():
                    return view
                if owner.exists():
                    locks.enter_context(FileLock(str(owner), timeout=0))
            if proof() != initial:
                return view
            if (
                slot.release(
                    session=session,
                    worker=name,
                    stopped=True,
                    slot_id=held.get("slot_id"),
                    generation=held.get("generation_id"),
                )
                == "released"
            ):
                view.pop("holder", None)
                view.update(state="released", reason="profile_closed" if initial else "inventory_clear")
                for key in ("blocked_check", "retry_after_s", "recovery"):
                    view.pop(key)
    except (Timeout, OSError, BridgeError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    return view


def reconcile_managed_fork(
    home, backend, asb, *, registry=None, gate=None, workers=None, inspect_only=False, diagnose=False
):
    from .env_access import Environments

    account = _reconcile_account_fork(
        home, backend, asb, registry=registry, gate=gate, workers=workers, inspect_only=inspect_only, diagnose=diagnose
    )
    if workers is not None or not diagnose:
        return account
    leases = Environments(home, backend, asb)
    held = leases.legacy_slot.holder()
    if not held or held.get("state") != "stopping":
        return account
    profile = _reconcile_profile_stop(leases, held, inspect_only)
    if account and account["state"] != "released":
        return {**account, "profile_slot": profile}
    return {**profile, **({"account_slot": account} if account else {})}


def _reconcile_account_fork(
    home, backend, asb, *, registry=None, gate=None, workers=None, inspect_only=False, diagnose=False, expected=None
):
    """Inspect one account fork. Exclude standalone leases and never archive a remote candidate."""
    from .env_access import Environments, _verified_computers
    from .slot_holders import shared_holder

    slot = ContainerLock.compute(compute_root(home, asb))
    held = slot.holder()
    if expected is not None and expected != (slot.dir.parent.name, held):
        return None
    if not held or str(held.get("session", "")).startswith("env-"):
        return None
    if workers is not None and held.get("worker") not in workers:
        return None
    registry = registry or WorkerRegistry(home / ".dot_bridge" / "workers")
    since = held.get("since")
    age = max(0, int(slot.clock() - since)) if type(since) in (int, float) and epoch_of(since) is not None else None
    view = {
        "state": held.get("state", "held"),
        "reason": "reserved",
        "holder": shared_holder(home, slot.dir, held),
        "phase": "unknown",
        "owner_liveness": "unknown",
        "age_s": age,
        "acquired_at": held.get("acquired_at"),
        "inspect_command": "dot_bridge compute list --json",
        "retry_after_s": 120,
        "recovery": f'dot_bridge --codex-home "{home}" env gc --json',
    }
    if age is None:
        view["blocked_check"] = "age"
        return view
    if view["state"] not in ("held", "stopping") or not all(
        isinstance(held.get(k), str) and held[k] for k in ("worker", "session")
    ):
        view["blocked_check"] = "reservation_changed"
        return view
    try:
        view["blocked_check"] = "process_identity"
        live, lease = _fork_owner(registry, slot, held)
        view["owner_liveness"] = live
        journal = ForkLedger(registry.root, time.time)
        if live == "unknown" and re.fullmatch("[a-f0-9]{48}", held["session"]):
            _legacy_fork(slot, held, registry, journal, Environments(home, backend, asb), gate, view, inspect_only)
            return view
        view["phase"] = _claim_phase(registry, held, journal, view)
        if live == "unknown" and view["phase"] == "acquiring":
            view["blocked_check"] = "process_identity"
        if live == "unknown" and diagnose and not inspect_only and view["phase"] == "acquiring":
            # A clear inventory cannot identify the owner. Report the two checks independently.
            view.update(reason="owner_unknown", inventory="unverified")
            with request_deadline(time.monotonic() + 10):
                _verified_computers(backend)
            view["inventory"] = "clear"
        if live != "dead" or inspect_only or view["phase"] != "acquiring":
            return view
        view["blocked_check"] = "owner_lock"
        owner_lock = FileLock(str(lease), timeout=0) if lease.exists() else nullcontext()
        with gate or FileLock(str(registry.root / "managed.lock"), timeout=0), owner_lock:
            if slot.holder() != held:
                return view
            view.update(reason="inventory_unverified", inventory="unverified", blocked_check="inventory")
            with request_deadline(time.monotonic() + 10):
                _verified_computers(backend)
            view.update(reason="reservation_changed", inventory="clear", blocked_check="reservation_changed")
            with registry.lock.acquire(timeout=0), journal.lock.acquire(timeout=0), slot.mutex.acquire(timeout=0):
                if slot.holder() != held or _fork_owner(registry, slot, held)[0] != "dead":
                    return view
                view["phase"] = _claim_phase(registry, held, journal, view)
                if view["phase"] != "acquiring":
                    return view
                outcome = slot.release(session=held["session"], worker=held["worker"], stopped=False, provisioned=False)
                if outcome == "released":
                    view.update(state="released", reason="owner_exited")
                    view.pop("retry_after_s")
                    view.pop("recovery")
    except (Timeout, OSError, BridgeError, ValueError, OverflowError, RecursionError):
        # Missing, foreign or unreadable evidence never authorizes a release.
        pass
    if view["state"] == "released":
        view.pop("holder", None)
    return view


def recheck_account_reservation(home, backend, asb, expected):
    """Probe the selected fork independently of the worker archive budget."""
    detail = _reconcile_account_fork(home, backend, asb, expected=expected)
    if not detail or detail["phase"] != "registered":
        return bool(detail and detail["state"] == "released")
    account, held = expected
    key = held["worker"]
    registry = WorkerRegistry(home / ".dot_bridge" / "workers")
    with registry.lock.acquire(timeout=0):
        row = _parse_registry(read_shared(registry.path)).get(key)
    if (
        not row
        or row.get("status") != "archived"
        or row.get("compute_released")
        or row.get("compute_owner") != held["session"]
        or row.get("compute_account") != account
        or not row.get("container")
    ):
        return False
    # Reuse the generation-checked stop path only. Never call release_hash,
    # which could dispatch an archive if the worker changed under us.
    pool = WorkerPool(home, backend, asb, diagnostics_only=True, spares=0, fork_seed="off")
    try:
        result = pool._recheck_stop(key, row, 3)
        return result["container"] in ("stopped", "not_provisioned")
    finally:
        pool.close()


def managed_worker_block(rows, khash=None):
    for h, row in rows.items():
        if h == khash or row.get("compute_released") or (row.get("environment") or {}).get("mode") != "managed":
            continue
        live = row.get("status") in CONTAINER_HOLDING_STATES
        pending = row.get("status") == "archived" and row.get("container") not in ("stopped", "not_provisioned")
        if live or pending:
            return {
                "holder": h[:12],
                "state": "held" if live else "stopping",
                "reason": "live_managed_worker" if live else "container_stopping",
                "retry_after_s": int(CLOUD_ENV_BUSY_RETRY_S),
            }
    return None


def standalone_blocks_managed(lease):
    return ("account" not in lease or lease.get("mode") == "fork") and lease.get("state") != "unverified_stopped"


def managed_reservation_status(home, backend, asb, rows, khash=None, *, registry=None, gate=None):
    from .env_access import Environments
    from .slot_holders import holder, shared_holder, unknown_holder, reservation_info
    from .reservations import previous_claims, recover_dead

    root = compute_root(home, asb)
    leases = Environments(home, backend, asb)

    def describe(label, key, lease=None):
        info = reservation_info(home, root)
        if info["holder"] != label:
            with suppress(BridgeError, OSError, ValueError, Timeout):
                for claim in previous_claims(leases, root):
                    if claim.key == key:
                        return dict(claim.describe(), account_changed=True)
            info.update(holder=label, acquired_at=None, owner_liveness="unknown")
        elif info["owner_liveness"] == "dead" and recover_dead(leases, root, key, lease=lease, gate=gate):
            return None
        return info

    while worker := managed_worker_block(rows, khash):
        keys = [key for key in rows if key.startswith(worker["holder"])]
        if len(keys) != 1:
            return {**worker, "holder": unknown_holder()}
        key = keys[0]
        if info := describe(holder(home, key, "worker"), key):
            return {**worker, **info}
        rows = {h: r for h, r in rows.items() if h != key}
    for handle, row in leases.records().items():
        if standalone_blocks_managed(row):
            label = unknown_holder() if row.get("reservation_released") else holder(home, handle, row["mode"])
            if info := describe(label, handle, row):
                return {"state": "held", "reason": "standalone", "retry_after_s": 120, **info}
    slot = ContainerLock.compute(root)
    detail = reconcile_managed_fork(home, backend, asb, registry=registry, gate=gate)
    held = slot.holder()
    if held and (not khash or held.get("session") != rows.get(khash, {}).get("compute_owner")):
        if detail and detail["state"] != "released":
            return {**detail, "held_s": detail["age_s"]}
        return {
            "state": "held",
            "reason": "reserved",
            "retry_after_s": 120,
            "holder": shared_holder(home, slot.dir, held),
        }
    profile = leases.legacy_slot.holder()
    if profile and profile.get("state") == "stopping":
        detail = _reconcile_profile_stop(leases, profile, False, gate=gate)
        if detail["state"] != "released":
            return detail
    if left := slot.cooldown_left():
        return {"state": "cooldown", "reason": "capacity", "retry_after_s": math.ceil(left)}
    return None


class ForkQueue:
    """Reserve in spawn order, before scheduler or source discovery can reorder workers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.waiting = {}

    def reserve(self, names):
        with self.lock:
            tickets = {name: ForkTicket(self) for name in names}
            self.waiting.update(dict.fromkeys(tickets.values()))
            return tickets


class ForkTicket:
    def __init__(self, queue):
        self.queue = queue

    def ready(self):
        with self.queue.lock:
            return self not in self.queue.waiting or next(iter(self.queue.waiting)) is self

    def finish(self):
        with self.queue.lock:
            self.queue.waiting.pop(self, None)


class WorkerPool:
    """Binds caller keys to worker threads; see module docstring."""

    gateway_seed = None
    gateway_recover = None

    def __init__(
        self,
        home: Path,
        backend: Any,
        asb: Any,
        *,
        max_workers: int = 4,
        source_originators: tuple[str, ...] = ORBIT_ORIGINATORS,
        state_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        tool_deadline_s: float = 900.0,
        turn_timeout_s: float | None = None,
        source_ttl_s: float = SOURCE_TTL_S,
        fork_seed: str | None = None,
        strategies: tuple[str, ...] | None = None,
        allow_direct_source: bool = False,
        turn_redundancy: bool = False,
        subagents: str = "client",
        spares: int = 1,
        janitor_interval_s: float | None = None,
        diagnostics_only: bool = False,
        update_config_backoff_s: float = UPDATE_CONFIG_BACKOFF_S,
        allow_codex_credits: bool = False,
    ) -> None:
        """`clock` stamps stored rows (UTC wall time); `monotonic` measures in-process ages. A
        `janitor_interval_s` starts a background gc (bounded per pass) for long-lived processes."""
        if max_workers < 1:
            raise ValidationError("max_workers must be at least 1.")
        if not source_originators:
            raise ValidationError("source_originators must not be empty.")
        if subagents not in SUBAGENT_POLICIES:
            raise ValidationError(f"subagents must be one of {SUBAGENT_POLICIES}.")
        if not 0 <= int(spares) <= MAX_SPARES:
            raise ValidationError(f"spares must be between 0 and {MAX_SPARES}.")
        if strategies is None:
            strategies = CREATION_STRATEGIES
        unknown = [name for name in strategies if name not in KNOWN_STRATEGIES]
        if unknown or not strategies:
            raise ValidationError(f"Unknown creation strategies {unknown}; expected some of {KNOWN_STRATEGIES}.")
        self.home = home
        self.backend = backend
        self.asb = asb
        self.max_workers = int(max_workers)
        self.more_workers = lambda: 0  # A gateway adds the ones for the places that the user opened.
        self.source_originators = tuple(source_originators)
        self.root = state_dir or (home / ".dot_bridge" / "workers")
        self.fork_concurrency = fork_concurrency()
        self._scan_lock = threading.Lock()
        self.clock = clock
        self.monotonic = monotonic
        self.tool_deadline_s = float(tool_deadline_s)
        if turn_timeout_s is None:
            client_cap = getattr(asb, "turn_timeout_s", None)
            turn_timeout_s = client_cap if isinstance(client_cap, (int, float)) else DEFAULT_TURN_TIMEOUT_S
        # Passed to every turn driver explicitly; counted over server time only (asb.AsbTurnDriver).
        self.turn_timeout_s = float(turn_timeout_s)
        self.update_config_backoff_s = float(update_config_backoff_s)
        self.source_ttl_s = float(source_ttl_s)
        self.fork_seed = fork_seed_policy(fork_seed)
        self.strategies = tuple(strategies)
        self.allow_direct_source = bool(allow_direct_source)
        # origin="prewarm" spends Codex credits: refused unless the operator opted in.
        self.allow_codex_credits = bool(allow_codex_credits)
        # Optional AddUserMessage redundancy (turnContext + START_IF_IDLE); off unless the operator asks.
        self.turn_redundancy = bool(turn_redundancy)
        self._aeon_id: str | None = None
        self.subagents = subagents
        # Unbound pre-created workers, keyed by the context window they were made with. They do not count
        # against max_workers (at most MAX_SPARES exist), are registry rows (status "spare") and are
        # archived on close.
        self.spares_target = int(spares)
        self._spares: dict[int | None, list[tuple[Created, str]]] = {}
        self._refilling: set[int | None] = set()
        self._refill_threads: list[threading.Thread] = []
        self._closing = False
        self.last_scan: dict[str, Any] = {}
        # A seam for the Fork environments field: [] is required today; None retries with [] on the
        # external-environment refusal.
        self.fork_environments: list[dict[str, Any]] | None = []
        # Which environment config a managed worker forks onto (a seam for tests).
        from .cloud_worker_env import resolve as _resolve_env_config
        from .cloud_worker_env import resolve_offline as _resolve_offline

        self.env_config_resolver: Callable[[Any, Path], Any] = lambda client, path: _resolve_env_config(
            client, path, use_cache=False
        )
        self.offline_config_resolver: Callable[[Any, Path], Any] = lambda client, path: _resolve_offline(
            client, path, use_cache=False
        )
        self.registry = WorkerRegistry(self.root)
        self.registry_directory = self.registry.directory
        self._managed_lock = FileLock(str(self.root / "managed.lock"), timeout=0)
        self.forks = ForkLedger(self.root, clock, lock_budget=_journal_budget)
        self.owner = secrets.token_hex(16)
        self._lock = threading.RLock()
        self._key_locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
        self._acquisition_gates = weakref.WeakValueDictionary()
        self._preparing: Counter[str] = Counter()
        self.pending_outputs: set[str] = set()
        self._sessions: dict[str, WorkerSession] = {}
        self._reserved = 0
        self._sources: list[WorkerSource] | None = None
        self._sources_at = 0.0  # monotonic
        self._sources_wall = 0.0  # the wall stamp the source cache file carries
        self._turn_sort_supported = True
        self.last_janitor: dict[str, Any] = {}
        self._janitor_stop = threading.Event()
        self._janitor: threading.Thread | None = None
        self._lease = FileLock(str(self.root / (self.owner + ".owner")), thread_local=False)
        self._diagnostics_only = diagnostics_only
        if diagnostics_only:
            return
        _ensure_private_dir(self.root)
        # Under the lock that also covers each removal of a lease file. Nobody can remove this one as unowned.
        with self.registry.lock:
            self._lease.acquire(timeout=LEASE_WAIT_S)
        self.startup_reconciliation = self.reconcile()
        if janitor_interval_s is not None:
            self.start_janitor(float(janitor_interval_s))

    # --- lifecycle ---

    def close(self, *, keep_adoptable: bool = False) -> dict[str, int]:
        """Archive every spare and release every session.

        Default: every session is archived. `keep_adoptable=True` (the gateway, whose restart must
        resume a conversation mid tool call, and worker_adopt) detaches environment-free sessions so the
        next process adopts them with their history; the janitor archives any nobody adopts within
        JANITOR_IDLE_S. Keep a managed session only while required outputs await collection."""
        self._janitor_stop.set()
        janitor, self._janitor = self._janitor, None
        if janitor is not None:
            janitor.join(timeout=30)
        with self._lock:
            self._closing = True
            refills = list(self._refill_threads)
        for t in refills:
            t.join(timeout=120)
        with self._lock:
            spares = [item for lst in self._spares.values() for item in lst]
            self._spares.clear()
            sessions = list(self._sessions.values())
            self._sessions.clear()
        counts = {"archived": 0, "failed": 0, "detached": 0}

        def release(session: WorkerSession) -> str:
            if keep_adoptable and (
                session.environment.mode != "managed"
                or session.key in self.pending_outputs
                or self._running_receipt(session.running_receipt, session.thread_id)
            ):
                self._record(session, status="idle", detach=True)
                return "detached"
            turn = session._turn
            if turn is not None and session.busy:
                turn.interrupt()
            try:
                outcome, _ = self._retire(session)
            except (BridgeError, Timeout, OSError) as exc:
                _log.warning("worker %s not released on close: %s", short_hash(session.thread_id, 8), exc)
                return "failed"
            return "archived" if outcome in ("confirmed", "not_needed") else "failed"

        jobs: list[Callable[[], str]] = [
            lambda item=item: "archived" if self._discard_spare(item) == "archived" else "failed" for item in spares
        ]
        jobs += [lambda s=s: release(s) for s in sessions]
        if jobs:
            # Shutdown makes one archive RPC per worker; run them side by side so it stays short.
            with ThreadPoolExecutor(max_workers=min(CLOSE_CONCURRENCY, len(jobs))) as ex:
                for result in ex.map(lambda job: job(), jobs):
                    counts[result] += 1
        if self._lease.is_locked:
            self._lease.release()
            (self.root / (self.owner + ".owner")).unlink(missing_ok=True)
        return counts

    # --- janitor ---

    def start_janitor(self, interval_s: float = JANITOR_INTERVAL_S) -> None:
        """Run `janitor_pass` now and then every `interval_s` on a daemon thread (gateway, MCP server)."""
        if interval_s <= 0:
            raise ValidationError("janitor interval must be positive.")
        with self._lock:
            if self._janitor is not None or self._closing:
                return
            t = threading.Thread(target=self._janitor_loop, args=(interval_s,), name="worker-gc", daemon=True)
            self._janitor = t
        t.start()
        if not self._diagnostics_only:
            from .env_access import Environments, ManagedRecovery

            recovery = ManagedRecovery(Environments(self.home, self.backend, self.asb), self._janitor_stop)
            try:
                threading.Thread(target=recovery.run, name="managed-recovery", daemon=True).start()
            except RuntimeError:
                # A transient failure to start the timer cannot veto admission.
                _log.warning("Managed recovery timer unavailable, retrying from worker GC")
                self._managed_recovery = recovery

    def _janitor_loop(self, interval_s: float) -> None:
        while True:
            self.janitor_pass()
            if recovery := getattr(self, "_managed_recovery", None):
                recovery.tick()
            if self._janitor_stop.wait(interval_s):
                return

    def janitor_pass(self, *, limit: int = JANITOR_MAX_ARCHIVES) -> dict[str, Any]:
        """One bounded gc: dead owners' rows idle for JANITOR_IDLE_S (managed: JANITOR_MANAGED_IDLE_S).
        Never raises: the outcome is kept in `last_janitor` and logged."""
        try:
            self._keep_lease()
            # reconcile also prunes archived rows past retention, so a long-lived registry stays small.
            pruned = self.reconcile()["pruned"]
            out = self.gc(
                older_than_s=JANITOR_IDLE_S,
                managed_older_than_s=JANITOR_MANAGED_IDLE_S,
                limit=limit,
                open_older_than_s=OPEN_WORKER_IDLE_S,
            )
            if pruned:
                out["pruned"] = pruned
        except Exception as exc:  # noqa: BLE001 - the janitor must outlive one failed pass
            out = {"error": exc.code if isinstance(exc, BridgeError) else type(exc).__name__}
            _log.warning("worker janitor pass failed: %s", out["error"])
        else:
            if out.get("archived") or out.get("failed"):
                _log.info("worker janitor: %s", out)
        self.last_janitor = {"at": _iso(self.clock()), **out}
        return out

    def _owner_alive(self, owner: Any) -> bool:
        if not isinstance(owner, str) or len(owner) != 32:
            return False
        if owner == self.owner:
            return True
        path = self.root / (owner + ".owner")
        return owner_locked(path)

    def _reconcile_rows(self, rows):
        now = self.clock()
        counts = {"orphaned": 0, "pruned": 0}
        orphan_environments = {}
        for khash in list(rows):
            row = rows[khash]
            if row.get("status") in ("archived", "released"):
                archived_at = _parse_iso(row.get("archived_at") or row.get("last_used_at")) or 0.0
                if row.get("compute_owner") and not row.get("compute_released"):
                    continue
                if now - archived_at >= ARCHIVED_ROW_RETENTION_S:
                    rows.pop(khash)
                    counts["pruned"] += 1
                continue
            if row.get("owner") and not self._owner_alive(row.get("owner")):
                row.update(owner=None, owner_pid=None)
                if row.get("status") == "active":
                    row["status"] = "idle"
                counts["orphaned"] += 1
                if (row.get("environment") or {}).get("mode") in ("managed", "pc_readonly") and not self._receipt_key(
                    row
                ):
                    orphan_environments[khash[:40]] = row
        if orphan_environments:
            from . import replay

            replay.recover_worker_locators(self.home, orphan_environments)
        return counts

    def reconcile(self, *, dry_run=False) -> dict[str, int]:
        """Release rows whose owner process is gone and prune expired archived rows."""
        if dry_run:
            return self._reconcile_rows(self.registry.load(repair=False))
        with self.registry.lock:
            rows = self.registry.load()
            counts = self._reconcile_rows(rows)
            self.registry.save(rows)
            for path in self.root.glob("*.owner"):
                if len(path.stem) == 32 and path.stem != self.owner and not self._owner_alive(path.stem):
                    # Windows keeps a file that an owner of an older release opens at this moment.
                    with suppress(PermissionError):
                        path.unlink(missing_ok=True)
        return counts

    def flush_drift(self) -> None:
        """Add this process's new drift counts to `drift.json` so doctor in another process sees them."""
        delta = take_drift(self.home)
        if not delta:
            return
        try:
            add_drift(self.root, delta)
        except (OSError, Timeout):
            restore_drift(self.home, delta)

    def _released(self, session: WorkerSession) -> bool:
        # Read without the pool lock (one dict lookup is atomic): start_turn calls this while holding the
        # session lock, and admission takes the pool lock before session locks, so locking here would
        # invert that order.
        return self._sessions.get(session.key) is not session

    def _custody(self, session, row):
        """Under the registry lock: who has the thread of this session now.

        `ours`: this pool, or no row says otherwise. `free`: the process that took the row is gone.
        `elsewhere`: a living process has it. `replaced`: the key has another thread, or the thread is archived."""
        if row is None:
            return "ours"
        if (
            row.get("status") in ("archived", "released", "archive_failed", "archiving")
            or row.get("thread_id") != session.thread_id
            or row.get("generation", 1) != session.generation
        ):
            return "replaced"
        owner = row.get("owner")
        if owner == self.owner:
            return "ours"  # Also a lost worker. Its retirement still owes the container slot.
        if self._owner_alive(owner):
            return "elsewhere"
        return "free" if row.get("status") in ACTIVE_STATES else "replaced"

    def _keep_custody(self, session) -> bool:
        """Whether this pool can go on with its cached session. A row without a living owner is taken back."""
        self._keep_lease()
        with self.registry.lock:
            rows = self.registry.load()
            row = rows.get(session.key_hash)
            state = self._custody(session, row)
            if state == "free":
                self._check_compute_owner(session.key_hash, row)
                row.update(owner=self.owner, owner_pid=os.getpid())
                self.registry.save(rows)
        return state in ("ours", "free")

    def _keep_lease(self) -> None:
        """Renew the lease file if somebody removed it. Releases up to 0.2.0 remove one that they saw just before
        its owner had locked it. Without the file every other process takes the workers of this one for free."""
        path = self.root / (self.owner + ".owner")
        if path.exists():
            return
        with self._lock:
            if self._closing or self._diagnostics_only or path.exists():
                return
            _log.warning("worker lease file is gone, renewed")
            self._lease.release()
            self._lease.acquire(timeout=LEASE_WAIT_S)

    def _record(
        self, session: WorkerSession, *, status: str, turn_finished: bool = False, detach: bool = False
    ) -> None:
        now = _iso(self.clock())

        def apply(row: dict[str, Any] | None) -> dict[str, Any] | None:
            state = self._custody(session, row)
            # A session that this pool gave away stays with whoever takes it next.
            if row is None or not (state == "ours" or (state == "free" and not self._released(session))):
                return row
            row.update(
                owner=self.owner,
                owner_pid=os.getpid(),
                status=status,
                last_used_at=now,
                requested=dict(session.requested),
                confirmed=dict(session.confirmed),
                tools_fingerprint=session.fingerprint,
            )
            if session.running_receipt:
                row["running_receipt"] = session.running_receipt
            if turn_finished:
                row["turns"] = int(row.get("turns") or 0) + 1
            if detach:
                row.update(owner=None, owner_pid=None)
            return row

        try:
            self.registry.update(session.key_hash, apply)
        except (BridgeError, Timeout, OSError) as exc:
            # The in-memory session stays authoritative for this process; the row is healed on next write.
            session.confirmed.setdefault("registry_error", type(exc).__name__)

    def bound_origin(self, key: str) -> str | None:
        """Origin of a worker created before its binding recorded credit history."""
        with self._lock:
            session = self._sessions.get(key)
        if session is not None:
            return session.origin
        return (self._row(key_hash(key)) or {}).get("origin")

    def requested_window(self, key: str) -> int | None:
        """The context window that the worker of this key was made with, also if it is archived."""
        with self._lock:
            session = self._sessions.get(key)
        if session is not None:
            return session.requested.get("context_window")
        try:
            row = self._row(key_hash(key)) or {}
        except (BridgeError, Timeout, OSError):
            return None
        return (row.get("requested") or {}).get("context_window")

    def leave_turn(self, key: str, turn_id: str | None) -> None:
        """End a paused turn whose tool result goes on at another account.

        First the mark, which every process on this home reads before it answers an open call for the client. Then the
        turn at the service, wherever its reader is. The worker is archived in the background: the new one must not wait.
        """
        from .upstream import request_deadline

        khash = key_hash(key)

        def mark(row):
            return row if row is None else row | {"left_turn": turn_id}

        row = self.registry.update(khash, mark) or {}
        with self._lock:
            session = self._sessions.get(key)
        live = session._turn if session is not None and session.busy else None
        try:
            with request_deadline(time.monotonic() + 2):
                if live is not None:
                    live.interrupt()
                elif row.get("thread_id"):
                    self.asb.interrupt_turn(row["thread_id"], turn_id=turn_id)
        except PolicyRefusal:
            raise
        except (BridgeError, OSError) as exc:
            _log.warning("left turn not interrupted: %s", type(exc).__name__)
        finally:
            if live is not None and live.status not in TERMINAL_TURN_STATES:
                live._driver.detach()

        def archive():
            with suppress(BridgeError, Timeout, OSError):  # Its owner or the janitor archives it later.
                self.release(key)

        threading.Thread(target=archive, name="left-worker", daemon=True).start()

    def hand_over(self, keys) -> int:
        """Leave these sessions to the next process on this home, as `close` does. The caller proved that no
        request uses them. One write of the registry covers all, so a successor waits only for a moment."""
        with self._lock:
            sessions = {}
            for key in keys:
                session = self._sessions.get(key)
                # A container ends with its gateway. Its session stays until close, with the outputs that it owes.
                if session is not None and session.environment.mode != "managed" and not session._starting_spare:
                    sessions[session.key_hash] = self._sessions.pop(key)
        if not sessions:
            return 0
        now = _iso(self.clock())
        with self.registry.lock:
            rows = self.registry.load()
            for khash, session in sessions.items():
                row = rows.get(khash)
                if row is not None and row.get("owner") == self.owner and self._custody(session, row) == "ours":
                    row.update(status="idle", last_used_at=now, owner=None, owner_pid=None)
            self.registry.save(rows)
        return len(sessions)

    # --- sources ---

    def discover_sources(self, *, refresh: bool = False) -> list[WorkerSource]:
        """Forkable Dot worker threads, best first. Memory (monotonic TTL), then the disk cache (wall
        TTL), then a scan. When the scan fails or finds nothing, the last good list is used whatever
        its age, reported as `last_scan.sources_stale`. An empty child list is normal for a prewarm seed."""
        mono, now = self.monotonic(), self.clock()
        with self._lock:
            if not refresh and self._sources is not None and 0 <= mono - self._sources_at < self.source_ttl_s:
                return list(self._sources)
        if not refresh:
            cached = self._load_source_cache(now)
            if cached is not None:
                with self._lock:
                    self._sources, self._sources_at, self._sources_wall = cached[0], mono, cached[1]
                return list(cached[0])
        # Keep diagnostics local until publication. Concurrent scans of this pool
        # must not classify a seed against another scan's errors.
        try:
            sources, scan = self._scan_sources()
        except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
            raise
        except BridgeError as exc:
            stale = self._load_source_cache(now, allow_stale=True)
            if not stale or not stale[0]:
                raise
            return self._use_stale(stale, f"scan_{exc.code}", mono, {})
        cached = self._load_source_cache(now, allow_stale=True)
        if cached and sources:
            # A dedicated parentless seed is invisible to the normal child listers.
            seeds = [source for source in cached[0] if source.prewarm_seed]
            if seeds:
                sources = seeds + [source for source in sources if source.thread_id != seeds[0].thread_id]
        if not sources:
            stale = cached
            if stale and stale[0]:
                return self._use_stale(stale, "scan_empty", mono, scan)
        with self._lock:
            self._report_discovery(scan)
            self._sources, self._sources_at, self._sources_wall = sources, mono, now
        # A concurrent empty scan must never overwrite a just-published parentless seed.
        # Only _drop_source may explicitly remove the last known source.
        if sources:
            self._save_source_cache(sources, now)
        return list(sources)

    def _report_discovery(self, scan: dict[str, Any], stale_reason: str | None = None) -> None:
        self.last_scan = scan
        reasons = tuple(scan.get("degraded_reasons", ()))
        state = (stale_reason, *reasons) if stale_reason else reasons
        with _discovery_lock:
            if not state:
                _discovery_warnings.pop(self.root, None)
                return
            if _discovery_warnings.get(self.root) == state:
                return
            remember(_discovery_warnings, self.root, state)
        if stale_reason:
            _log.warning(
                "Dot worker source discovery degraded (%s): using the last good list from %s",
                ", ".join(state),
                scan["stale_since"],
            )
        else:
            _log.warning("Dot worker source discovery degraded: %s (lister %s)", ", ".join(reasons), scan["lister"])

    def _use_stale(
        self, stale: tuple[list[WorkerSource], float], reason: str, mono: float, scan: dict[str, Any]
    ) -> list[WorkerSource]:
        sources, at = stale
        # Both listers enumerate children only. Errors reading unrelated children
        # (e.g. purged threads) cannot explain the absence of a parentless seed.
        expected = reason == "scan_empty" and len(sources) == 1 and self._is_prewarm_seed(sources[0], at)
        if expected:
            _log.debug("Empty child scan: using the parentless prewarm seed from %s", _iso(at))
        scan = {
            **scan,
            "degraded": not expected or bool(scan.get("degraded_reasons")),
            "sources_stale": True,
            "stale_reason": reason,
            "stale_since": _iso(at),
            "sources": len(sources),
        }
        with self._lock:
            self._report_discovery(scan, None if expected else reason)
            # Kept for one TTL so a failing lister is not hammered; the disk stamp stays the old one.
            self._sources, self._sources_at, self._sources_wall = list(sources), mono, at
        return list(sources)

    def _is_prewarm_seed(self, source: WorkerSource, at: float) -> bool:
        if source.prewarm_seed:
            return True
        # Older caches lack the marker. A successful prewarm records its outcome just
        # after publishing the source. A subsequent child scan has a newer cache stamp.
        seed = self.strategy_status()["fork_seed"]["last"] or {}
        recorded = _parse_iso(seed.get("at"))
        return (
            seed.get("outcome") == "ok"
            and seed.get("reasons") in (["auto", "prewarm"], ["prewarm"])
            and recorded is not None
            and 0 <= recorded - at <= SEED_RETRY_S
        )

    def _source_cache_path(self) -> Path:
        return self.root / "sources.json"

    def _load_source_cache(self, now: float, *, allow_stale: bool = False) -> tuple[list[WorkerSource], float] | None:
        cached = self._read_source_cache()
        if cached is None:
            return None
        sources, at, originators = cached
        # A stamp in the future (clock stepped back) is not fresh.
        if originators != self.source_originators or (not allow_stale and not 0 <= now - at < self.source_ttl_s):
            return None
        return sources, at

    def _read_source_cache(self) -> tuple[list[WorkerSource], float, tuple[str, ...]] | None:
        try:
            data = json.loads(read_shared(self._source_cache_path()))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("schema_version") != REGISTRY_SCHEMA_VERSION:
            return None
        at = _parse_iso(data.get("refreshed_at"))
        originators = data.get("originators")
        if (
            at is None
            or not isinstance(originators, list)
            or not originators
            or not all(isinstance(o, str) for o in originators)
        ):
            return None
        out: list[WorkerSource] = []
        rows = data.get("sources") or []
        if not isinstance(rows, list):
            return None
        for row in rows:
            try:
                out.append(
                    WorkerSource(
                        thread_id=str(row["thread_id"]),
                        originator=str(row["originator"]),
                        turn_count=int(row["turn_count"]),
                        first_turn_id=row.get("first_turn_id"),
                        prewarm_seed=row.get("prewarm_seed") is True,
                    )
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                return None
        return out, at, tuple(originators)

    def _save_source_cache(self, sources: list[WorkerSource], now: float, *, required: bool = False) -> None:
        payload = {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "refreshed_at": _iso(now),
            "originators": list(self.source_originators),
            "sources": [dataclasses.asdict(s) for s in sources],
        }
        try:
            _atomic_write_json(self._source_cache_path(), payload)
        except OSError:
            # A parentless seed cannot be rediscovered by the child listers.
            if required:
                raise

    def _list_tbo_children(self) -> tuple[int, list[str]]:
        """Plane 1 `/tbo/{dot}/threads` (hidden included): (threads seen, child thread ids)."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_SOURCE_PAGES):
            startup = worker_startup.get()
            with request_deadline(startup.deadline) if startup else nullcontext():
                startup_timeout(90)
                res = self.backend.list_threads(limit=SOURCE_PAGE_LIMIT, cursor=cursor, include_hidden=True)
                startup_timeout(90)
            items.extend(t for t in res.get("items") or [] if isinstance(t, dict))
            cursor = res.get("cursor") or res.get("next_cursor")
            if not cursor:
                break
        children = [t["thread_id"] for t in items if t.get("parent_thread_id") and isinstance(t.get("thread_id"), str)]
        return len(items), children

    def _list_asb_children(self) -> tuple[int, list[str]]:
        """ASB ListThreads filtered by originator (server side): Dot child threads that are not our own
        forks. The alternative lister when `/tbo` fails or lists none."""
        values: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_SOURCE_PAGES):
            res = self.asb.list_threads(limit=TURN_PAGE_LIMIT, cursor=cursor, originators=self.source_originators)
            data = res.get("data")
            page = data.get("values") if isinstance(data, dict) else res.get("threads")
            values.extend(t for t in page or [] if isinstance(t, dict))
            cursor = res.get("nextCursor") or res.get("next_cursor")
            if not cursor:
                break
        with self.registry.lock:
            ours = {r.get("thread_id") for r in self.registry.load().values()}
        children = [
            t["id"]
            for t in values
            if isinstance(t.get("id"), str)
            and (t.get("parentThreadId") or t.get("parent_thread_id"))
            and not (t.get("forkedFromId") or t.get("forked_from_id"))
            and t["id"] not in ours
        ]
        return len(values), children

    def _list_turns_page(self, tid: str, cursor: str | None) -> dict[str, Any]:
        """One ListTurns page, oldest first when the server takes sort_direction. A server that refuses the
        field is asked again without it (then the order is checked page by page) and remembered."""
        if self._turn_sort_supported:
            try:
                return self.asb.list_turns(tid, limit=TURN_PAGE_LIMIT, cursor=cursor, sort_direction="asc")
            except AsbInvalidArgumentError:
                self._turn_sort_supported = False
                note_drift("listTurnsSort", ["refused"], home=self.home)
        return self.asb.list_turns(tid, limit=TURN_PAGE_LIMIT, cursor=cursor)

    def _first_turn(self, tid: str, call: Callable[[Callable[[], dict[str, Any]]], dict[str, Any] | None]) -> Any:
        """(turn count, first turn id, complete) from ListTurns, paged oldest first. A source can hold more
        than one page of turns; a page sorted newest first, or a truncated walk whose order the server did
        not honour, never yields a guessed first turn (None)."""
        turns: list[dict[str, Any]] = []
        cursor: str | None = None
        ascending: bool | None = None
        complete = False
        for _ in range(MAX_TURN_PAGES):
            res = call(lambda c=cursor: self._list_turns_page(tid, c))
            if res is None:
                return None
            page = _turn_values(res)
            if ascending is None and len(page) > 1:
                keys = [_turn_sort_key(t) for t in page]
                ascending = keys == sorted(keys)
            turns.extend(page)
            cursor = res.get("nextCursor") or res.get("next_cursor")
            if not cursor or not page:
                complete = True
                break
        if not turns:
            return 0, None, complete
        ordered = sorted(turns, key=_turn_sort_key)
        if complete:
            return len(ordered), ordered[0]["id"], True
        return len(ordered), (turns[0]["id"] if ascending else None), False

    def _scan_sources(self) -> tuple[list[WorkerSource], dict[str, Any]]:
        lister = "tbo"
        degraded: list[str] = []
        tbo_failed = False
        try:
            seen, children = self._list_tbo_children()
        except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
            raise
        except BridgeError as exc:
            tbo_failed = True
            degraded.append(f"tbo_{exc.code}")
            seen, children = 0, []
        if not children:
            try:
                alt_seen, alt_children = self._list_asb_children()
            except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
                raise
            except BridgeError as exc:
                if tbo_failed:
                    raise BridgeError(
                        "Neither Dot thread lister answered.",
                        code="discovery_failed",
                        details={"reasons": [*degraded, f"asb_list_threads_{exc.code}"]},
                    ) from exc
                degraded.append(f"asb_list_threads_{exc.code}")
                alt_seen, alt_children = 0, []
            if alt_children or tbo_failed:
                lister, seen, children = "asb_list_threads", alt_seen, alt_children
        errors: dict[str, int] = {}
        errors_lock = threading.Lock()
        read_errors = []

        def call(fn: Callable[[], dict[str, Any]]) -> dict[str, Any] | None:
            # retry_rpc suppresses the transport's own retries and honors Retry-After.
            try:
                return retry_rpc(fn)
            except ThreadNotFoundError:
                code = "purged"
            except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
                raise
            except AsbRpcError as exc:
                code = exc.code
                with errors_lock:
                    read_errors.append(exc)
            with errors_lock:
                errors[code] = errors.get(code, 0) + 1
            return None

        def read(tid: str) -> WorkerSource | None:
            res = call(lambda: self.asb.read_thread(tid))
            if res is None:
                return None
            thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
            originator = thread.get("originator")
            if originator not in self.source_originators:
                return None
            if res.get("archived") or thread.get("archived") or thread.get("threadSource") in ROOT_THREAD_SOURCES:
                return None
            first = self._first_turn(tid, call)
            if first is None or not first[0]:
                return None
            count, first_id, complete = first
            if not complete:
                with errors_lock:
                    errors["turns_truncated"] = errors.get("turns_truncated", 0) + 1
            return WorkerSource(tid, str(originator), count, first_id)

        context = copy_context()

        def read_scoped(tid):
            return context.copy().run(read, tid)

        with ThreadPoolExecutor(max_workers=DISCOVERY_CONCURRENCY) as pool:
            found = [s for s in pool.map(read_scoped, children) if s is not None]
            # Only a usable alternative source shows that TBO missed one.
            if found and lister == "asb_list_threads" and not tbo_failed:
                degraded.append("tbo_empty")
            # A profile can list only purged or empty children while a new coding worker is
            # already visible through ASB. Recheck before asking the room to create anything.
            if not found and children and lister == "tbo":
                try:
                    alt_seen, alt_children = self._list_asb_children()
                except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
                    raise
                except BridgeError as exc:
                    degraded.append(f"asb_list_threads_{exc.code}")
                else:
                    more = set(alt_children).difference(children)
                    found.extend(s for s in pool.map(read_scoped, more) if s is not None)
                    if found:
                        degraded.append("tbo_no_sources")
                        lister, seen, children = "asb_list_threads", alt_seen, alt_children
        if not found and read_errors and (startup := worker_startup.get()):
            startup.cause = read_errors[0]
        rank = {o: i for i, o in enumerate(self.source_originators)}
        found.sort(key=lambda s: (rank.get(s.originator, len(rank)), s.turn_count, s.thread_id))
        return found, {
            "lister": lister,
            "threads": seen,
            "children": len(children),
            "sources": len(found),
            "errors": errors,
            **({"degraded": True, "degraded_reasons": degraded} if degraded else {}),
        }

    def _drop_source(self, source: WorkerSource) -> None:
        with self._lock:
            if self._sources is not None:
                self._sources = [s for s in self._sources if s.thread_id != source.thread_id]
                self._save_source_cache(self._sources, self._sources_wall or self.clock())

    # --- creation strategies ---

    def strategy_status(self) -> dict[str, Any]:
        """The configured chain and each strategy's last recorded outcome (also from other processes)."""
        try:
            data = json.loads(read_shared(self.root / "strategies.json"))
            outcomes = data.get("outcomes") if data.get("schema_version") == REGISTRY_SCHEMA_VERSION else {}
        except (OSError, ValueError, AttributeError):
            outcomes = {}
        chain = []
        for name in self.strategies:
            enabled = (name != "direct_source" or self.allow_direct_source) and name != "worker_tool_create"
            chain.append({"name": name, "enabled": enabled, "last": (outcomes or {}).get(name)})
        for name in KNOWN_STRATEGIES:
            if name not in self.strategies:
                chain.append({"name": name, "enabled": False, "configured": False, "last": (outcomes or {}).get(name)})
        return {
            "chain": chain,
            "billing_basis": dict(BILLING_BASIS),
            "fork_seed": {"mode": self.fork_seed, "last": (outcomes or {}).get("fork_seed")},
        }

    def _seed_wait(self) -> tuple[float, dict[str, Any]]:
        """Seconds until the next seed may start, with the record of the last one."""
        last = self.strategy_status()["fork_seed"]["last"] or {}
        at = _parse_iso(last.get("at"))
        if (
            at is None
            or last.get("outcome") not in ("failed", "starting")
            or last.get("reasons", [])[:1] != [self.fork_seed]
        ):
            return 0, last
        age = self.clock() - at
        # The stored stamp is rounded, so it can lie just after the clock that wrote it.
        age = round(age, 3)
        wait = last.get("retry_after_s")
        wait = wait if isinstance(wait, (int, float)) else SEED_RETRY_S
        return (wait - age if 0 <= age < wait else 0), last

    def _note_seed_failure(self, exc: BaseException, attempts: list[str], budget: WorkerStartup) -> None:
        """Record the failure and its wait. A steady wait of minutes outlasts every client retry."""
        failures = (self._seed_wait()[1].get("failures") or 0) + 1
        wait = SEED_WAITS_S[min(failures, len(SEED_WAITS_S)) - 1]
        code = getattr(exc, "code", type(exc).__name__)
        extra = self._room_hold()
        if "room" in attempts:
            # A second room message could act twice. In `auto` only that message waits so long.
            extra = {"room_after": self.clock() + SEED_RETRY_S}
        if self.fork_seed == "room":
            wait = SEED_RETRY_S
        elif code == "worker_unavailable" or budget.thread_created is None or budget.turn_created is None:
            # The lost seed can leave one idle thread behind.
            wait = max(wait, 40)
        final = isinstance(exc, (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal))
        if isinstance(exc, BridgeError) and not final and getattr(exc, "retry_after", None) is None:
            exc.retry_after = wait
        self._note_strategy("fork_seed", "failed", code, attempts, failures=failures, retry_after_s=wait, **extra)

    def _room_hold(self) -> dict[str, float]:
        """The time before which no new seed message may go to the room, while it lies ahead."""
        until = (self.strategy_status()["fork_seed"]["last"] or {}).get("room_after")
        held = isinstance(until, (int, float)) and 0 < until - self.clock() <= SEED_RETRY_S
        return {"room_after": until} if held else {}

    def _no_source(self) -> StrategyFailed:
        wait, last = self._seed_wait() if self.fork_seed != "off" else (0, {})
        if wait <= 0:
            return StrategyFailed("No Dot worker thread is available.", code="no_source")
        cause = f"seed_{last['outcome']}:{last.get('code') or 'unreported'}"
        exc = StrategyFailed("No Dot worker thread is available.", code="no_source", reasons=["no_source", cause])
        exc.retry_after = math.ceil(wait)
        return exc

    def _note_strategy(self, name: str, outcome: str, code: str | None, reasons: list[str], **extra: Any) -> None:
        path = self.root / "strategies.json"
        entry = {"outcome": outcome, "code": code, "reasons": reasons[:8], "at": _iso(self.clock()), **extra}
        try:
            with self.registry.lock:
                try:
                    data = json.loads(read_shared(path))
                    if not isinstance(data, dict) or data.get("schema_version") != REGISTRY_SCHEMA_VERSION:
                        data = {}
                except (OSError, ValueError):
                    data = {}
                outcomes = data.get("outcomes") if isinstance(data.get("outcomes"), dict) else {}
                outcomes[name] = entry
                _atomic_write_json(path, {"schema_version": REGISTRY_SCHEMA_VERSION, "outcomes": outcomes})
        except (OSError, Timeout):
            # Diagnostics only; creation itself already succeeded or failed on its own terms.
            pass

    def _room_seed(self, deadline: float) -> list[WorkerSource]:
        from .dots_workers import room_lock

        with room_lock(self.home, max(0, deadline - time.monotonic())):
            if time.monotonic() >= deadline:
                raise TimeoutError
            key = secrets.token_hex(16)
            with request_deadline(deadline):
                sent = retry_rpc(
                    lambda: self.backend.send_message(
                        "Use your Dot background coding worker feature to start one new cloud coding worker on Dot "
                        "credits. Name it dot-bridge-fork-seed. Leave its thread open. Its entire task is: "
                        + SEED_TASK,
                        idempotency_token=key,
                    )
                )
            if not sent.get("message_id"):
                raise StrategyFailed("Seed submission unconfirmed.", code="unconfirmed")
        while not self._closing:
            sources = self.discover_sources(refresh=True)
            if sources:
                return sources
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(2, left))
        raise TimeoutError

    def _prewarm_seed(self, model: str, deadline: float) -> list[WorkerSource]:
        created = self._strategy_prewarm_orbit(CreateRequest(model, None, [], None))
        startup = worker_startup.get()

        def seed_turn():
            try:
                return self.asb.run_turn(
                    SEED_TASK,
                    thread_id=created.thread_id,
                    model=model,
                    ephemeral=False,
                    timeout=startup_timeout(max(0.01, deadline - time.monotonic())),
                )
            except (AsbRpcError, WebSocketException, ConnectionError, TimeoutError) as exc:
                # A transport adapter can lose the method along with the reply.
                # Only a known pre-send operation or explicit refusal permits replay.
                method = str(getattr(exc, "method", "") or "")
                if (
                    startup
                    and startup.turn_created is False
                    and not method.endswith(("Attach", "Resume"))
                    and not rejected_before_commit(exc)
                ):
                    startup.turn_created = None
                raise

        try:
            result = retry_rpc(seed_turn, admission=True)
            if result.status != "completed":
                raise StrategyFailed("Seed turn failed.", code="seed_turn_failed")
            # A prewarm has no parent, so neither child lister is required to return it.
            first = self._first_turn(created.thread_id, retry_rpc)
            if not first or not first[1] or created.source_originator not in self.source_originators:
                raise StrategyFailed("Prewarm has no forkable turn.", code="no_source")
            sources = [
                WorkerSource(created.thread_id, created.source_originator, first[0], first[1], prewarm_seed=True)
            ]
            now = self.clock()
            self._save_source_cache(sources, now, required=True)
            with self._lock:
                self._sources, self._sources_at, self._sources_wall = sources, self.monotonic(), now
            return list(sources)
        except BaseException as exc:
            self._discard_unregistered(created.thread_id, NONE)
            if isinstance(exc, PolicyRefusal):
                raise
            if startup and (startup.archive == "failed" or startup.turn_created is None):
                raise BridgeError("Seed admission or cleanup unconfirmed.", code="worker_unavailable") from exc
            raise

    def _seed_locked(self, model: str, deadline: float, attempts: list[str], *, clean=False) -> list[WorkerSource]:
        """Recheck after acquiring the profile lock, including other servers' published seeds."""
        sources = self.discover_sources(refresh=True)
        if clean:
            sources = [s for s in sources if s.prewarm_seed]
        if sources or time.monotonic() >= deadline or self._closing:
            return sources
        wait, last = self._seed_wait()
        if wait > 0:
            return []
        hold = self._room_hold()
        kept = hold | ({"failures": last["failures"]} if last.get("failures") else {})

        attempts.append(self.fork_seed)
        if self.fork_seed != "room":
            if self.fork_seed == "auto":
                attempts.append("prewarm")
            try:
                with self.gateway_seed() if self.gateway_seed else nullcontext():
                    self._note_strategy("fork_seed", "starting", None, attempts, **kept)
                    return self._prewarm_seed(model, deadline)
            except (AccountPaused, AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
                raise
            except CancelledError:
                raise
            except Exception as exc:
                if (
                    getattr(exc, "code", None) == "worker_unavailable"
                    or self.fork_seed != "auto"
                    or hold
                    or self._closing
                    or time.monotonic() >= deadline
                ):
                    raise
                attempts.append(getattr(exc, "code", type(exc).__name__))
                sources = self.discover_sources(refresh=True)
                if sources:
                    attempts.append("existing")
                    return sources
                attempts.append("room")
        with self.gateway_seed() if self.gateway_seed else nullcontext():
            self._note_strategy("fork_seed", "starting", None, attempts, **kept)
            return self._room_seed(deadline)

    def _seed_sources(self, model: str, *, clean=False) -> list[WorkerSource]:
        # The caller's bound includes the lock and discovery RPCs. A late RPC keeps the file lock
        # until it settles, so a concurrent process cannot send a second room request.
        parent = worker_startup.get()
        deadline = time.monotonic() + startup_timeout(SEED_TIMEOUT_S)
        found: list[WorkerSource] = []
        failures = []
        budget = WorkerStartup(
            deadline,
            parent.stop if parent else threading.Event(),
            lambda *_: None,
            registry_key=parent.registry_key if parent else None,
        )

        def seed():
            try:
                with budget.activate(), FileLock(str(self.root / "seed.lock"), timeout=startup_timeout(SEED_TIMEOUT_S)):
                    attempts: list[str] = []
                    try:
                        found.extend(self._seed_locked(model, deadline, attempts, clean=clean))
                        if found and attempts:
                            self._note_strategy("fork_seed", "ok", None, attempts)
                    except Exception as exc:
                        failures.append(exc)
                        if not isinstance(exc, AccountPaused):
                            self._note_seed_failure(exc, attempts or [self.fork_seed], budget)
            except Timeout:
                return  # The active seeder owns the outcome.
            except (CancelledError, BridgeError) as exc:
                failures.append(exc)

        thread = threading.Thread(target=seed, name="dot-fork-seed", daemon=True)
        thread.start()
        thread.join(max(0, deadline - time.monotonic()))
        if thread.is_alive():
            raise _unknown_creation("Seed deadline expired. Check discovery before retrying.")
        if parent:
            parent.attempts = max(parent.attempts, budget.attempts)
            parent.peak_attempts = max(parent.peak_attempts, budget.peak_attempts)
            if failures:
                parent.cause = failures[0]
                parent.thread_created, parent.archive = budget.thread_created, budget.archive
                parent.turn_created = budget.turn_created
                parent.cleanup_binding = budget.cleanup_binding
                parent.timings.update(budget.timings)
        if failures and (
            getattr(failures[0], "code", None) == "worker_unavailable"
            or isinstance(
                failures[0],
                (AccountPaused, CancelledError, AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal),
            )
        ):
            raise failures[0]
        return list(found)

    def _sources_or_fail(self, model: str) -> list[WorkerSource]:
        try:
            # Recheck the cache after the first cold scan, rather than scanning once per helper.
            if not self._scan_lock.acquire(timeout=startup_timeout(FORK_QUEUE_TIMEOUT_S)):
                raise BridgeError("Source discovery queue timed out.", code="worker_unavailable")
            try:
                sources = self.discover_sources()
            finally:
                self._scan_lock.release()
        except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
            raise
        except BridgeError as exc:
            if exc.code in ("worker_unavailable", "turn_timeout", "upstream_unavailable"):
                raise
            raise StrategyFailed("Sources could not be listed.", code="discovery_" + exc.code) from exc
        startup = worker_startup.get()
        if not sources and startup and startup.cause:
            raise BridgeError("Source discovery failed.", code="worker_unavailable") from startup.cause
        if not sources and self.fork_seed != "off":
            sources = self._seed_sources(model)
        startup_timeout(FORK_QUEUE_TIMEOUT_S)
        if not sources:
            raise self._no_source()
        return sources

    @staticmethod
    def _queue_budget(startup):
        """The fork count and source gates share one budget across retries."""
        if startup is None or startup.queue_timeout_s is None:
            return FORK_QUEUE_TIMEOUT_S
        spent = startup.timings.get("fork_queue_ms", 0) / 1000
        if startup.queued_at is not None:
            spent += time.monotonic() - startup.queued_at
        left = startup.queue_timeout_s - spent
        if left <= 0:
            raise BridgeError("The fork queue wait expired. Check worker_list before retrying.", code="queue_timeout")
        return left

    @contextmanager
    def _fork_slot(self):
        """Profile-wide counting semaphore, including other stdio servers and spare refills."""
        token = object()
        attempt = _attempt.get()

        registered = False

        def waiting(since):
            nonlocal registered
            if attempt and not registered:
                with _fork_wait_lock:
                    waits = _fork_waiting.setdefault(self.root, {})
                    waits[token] = since
                    attempt[1].setdefault("queue_position", len(waits))
                    registered = True

        def acquired():
            nonlocal registered
            if not registered:
                return
            registered = False
            with _fork_wait_lock:
                waits = _fork_waiting.get(self.root)
                if waits:
                    waits.pop(token, None)
                    if not waits:
                        del _fork_waiting[self.root]

        try:
            with self._take_fork_slot(waiting):
                acquired()
                yield
        finally:
            acquired()

    def fork_slot_free(self) -> bool:
        """Whether a fork could start now. Another start can still take the slot first."""
        for index in range(self.fork_concurrency):
            try:
                with FileLock(str(self.root / f"fork-slot-{index}.lock"), timeout=0):
                    return True
            except Timeout:
                pass
        return False

    @contextmanager
    def _take_fork_slot(self, waiting):
        startup = worker_startup.get()
        queued = time.monotonic()
        if startup:
            startup.phase("queue")
        while True:
            left = startup_timeout(FORK_QUEUE_TIMEOUT_S)
            left = min(left, self._queue_budget(startup), queued + FORK_QUEUE_TIMEOUT_S - time.monotonic())
            if left <= 0:
                raise BridgeError("Profile fork queue timed out.", code="worker_unavailable")
            ticket = getattr(startup, "fork_ticket", None)
            if startup and startup.stop.is_set():
                raise CancelledError
            if ticket and not ticket.ready():
                time.sleep(min(0.01, left))
                continue
            for index in range(self.fork_concurrency):
                slot = FileLock(str(self.root / f"fork-slot-{index}.lock"))
                try:
                    slot.acquire(timeout=0)
                except Timeout:
                    continue
                try:
                    if ticket:
                        ticket.finish()
                    yield
                finally:
                    slot.release()
                return
            if startup and startup.stop.is_set():
                raise CancelledError
            waiting(queued)
            time.sleep(min(0.05, left))

    def _fork_sources(self, request: CreateRequest, *, strategy: str, through_first_turn: bool) -> Created:
        sources = self._sources_or_fail(request.model)
        try:
            with _gate_wait(self._fork_slot()):
                return self._fork_available(request, sources, strategy, through_first_turn)
        except StrategyFailed as exc:
            if exc.code != "inherited_history" or self.fork_seed == "off" or not through_first_turn:
                raise
            reasons = exc.reasons
        clean = self._seed_sources(request.model, clean=True)
        if not clean:
            # Sources exist, so this is not the account without a first source.
            raise StrategyFailed(
                "No source has a usable history.", code="no_source", reasons=[*reasons, "clean_seed_unavailable"]
            )
        with _gate_wait(self._fork_slot()):
            return self._fork_available(request, clean, strategy, through_first_turn)

    def _fork_available(self, request, sources, strategy, through_first_turn) -> Created:
        startup = worker_startup.get()
        last_error = None
        config = (
            {
                "model_context_window": request.context_window,
                "model_auto_compact_token_limit": auto_compact_limit(request.context_window),
            }
            if request.context_window
            else None
        )
        reasons: list[str] = []
        codes: list[str] = []
        env_record: dict[str, Any] | None = None
        managed_envs: list[dict[str, Any]] = []
        for source in sources[:MAX_FORK_SOURCES]:
            label = short_hash(source.thread_id, 8)
            if through_first_turn and not source.first_turn_id:
                reasons.append(f"{label}:no_first_turn")
                continue
            gate = self._source_gate(source.thread_id)
            envs = self.fork_environments
            retries = 0
            while True:
                lost: bool | None = None
                try:
                    if startup and startup.stage != "queue":
                        startup.phase("queue", retries + 1)
                    with _gate_wait(self._wait_source(gate)):
                        startup_timeout(FORK_QUEUE_TIMEOUT_S)
                        if request.environment.mode == "managed":
                            if env_record is None or request.environment.offline:
                                # Recheck isolation after queueing and before every retry.
                                managed_envs, env_record = self.resolve_environment_config(
                                    offline=request.environment.offline
                                )
                            envs = managed_envs
                        if startup:
                            startup.phase("fork", retries + 1)
                            startup.remaining(90)
                        began = time.monotonic()
                        claim = _reservation.get() if request.environment.mode == "managed" else None
                        ref = self._begin_fork(source.thread_id, claim)
                        try:
                            if claim:
                                claim.dispatched = True
                            res = self.asb.fork_thread(
                                source.thread_id,
                                last_turn_id=source.first_turn_id if through_first_turn else None,
                                ephemeral=False,
                                environments=envs,
                                config=config,
                            )
                            made = _fork_identity(res, source.thread_id)
                            if not made:
                                raise _unknown_creation(
                                    "Fork returned no verified thread. Call worker_close to check cleanup."
                                )
                        except BaseException as exc:
                            rejected = rejected_before_commit(exc)
                            if claim and rejected:
                                claim.dispatched = False
                            self._finish_dispatch(ref, uncertain=not rejected)
                            if claim and rejected and isinstance(exc, CloudEnvBusyError):
                                exc.retry_after = max(exc.retry_after or 0, claim.slot.note_refused())
                            if not rejected:
                                if startup:
                                    startup.thread_created, startup.archive = None, "unknown"
                                    startup.uncertain_forks.append(ref)
                                if not claim and transient_rpc(exc):
                                    lost = self._settle_fork(ref, gated=True, witness=True) in (
                                        "clear",
                                        "confirmed",
                                        "not_needed",
                                    )
                                if isinstance(exc, BridgeError) and not isinstance(exc, AsbRpcError):
                                    raise _unknown_creation(
                                        "Fork outcome unknown. Call worker_close to check cleanup."
                                    ) from exc
                            raise
                        else:
                            with registry_publication(self.root, self.registry_directory):
                                try:
                                    _check_fork_publication(self.registry_directory, {made})
                                except ForkArchiving:
                                    self._finish_dispatch(ref)
                                    reasons.append(f"{label}:archiving")
                                    break
                                self._finish_dispatch(ref, made=made)
                        finally:
                            _record_span("fork_ms", began, startup=startup)
                except Timeout as exc:
                    raise BridgeError("Fork source is busy. Retry shortly.", code="worker_unavailable") from exc
                except (UsageLimitExceededError, CloudEnvBusyError) as exc:
                    if startup and not rejected_before_commit(exc):
                        startup.thread_created, startup.archive = None, "unknown"
                    elif isinstance(exc, CloudEnvBusyError) and rejected_before_commit(exc):
                        exc.platform_refusal = True
                    raise
                except ThreadNotFoundError as exc:
                    if not rejected_before_commit(exc):
                        raise _unknown_creation("Fork outcome unknown.") from exc
                    reasons.append(f"{label}:source_not_found")
                    codes.append("not_found")
                    self._drop_source(source)
                    break
                except PolicyRefusal:
                    raise
                except AsbRpcError as exc:
                    last_error = exc
                    if not rejected_before_commit(exc):
                        if lost and self._retry_lost_fork(startup, retries, exc):
                            retries += 1
                            continue
                        failure = _unknown_creation("Fork outcome unknown.")
                        if request.environment.offline:
                            # Check whether the isolation guarantee changed during admission.
                            self.resolve_offline_config()
                        raise failure from exc
                    env = _environment_refused(exc)
                    if env and envs is None:
                        reasons.append(f"{label}:environment_retry")
                        envs = []
                        continue
                    if not env and transient_rpc(exc):
                        if retries < len(FORK_BACKOFF_S):
                            delay = backoff(0, exc.retry_after, base=FORK_BACKOFF_S[retries])
                            if delay <= 10 and delay < startup_timeout(FORK_QUEUE_TIMEOUT_S):
                                retries += 1
                                if startup:
                                    if startup.stop.wait(delay):
                                        raise CancelledError from exc
                                else:
                                    time.sleep(delay)
                                continue
                            raise BridgeError("Fork retry exceeds deadline.", code="worker_unavailable") from exc
                        if startup:
                            raise BridgeError("Fork retries exhausted.", code="worker_unavailable") from exc
                        reasons.append(f"{label}:fork_retry_exhausted")
                    code = "environment" if env else exc.code
                    reasons.append(f"{label}:{code}")
                    codes.append(code)
                    break
                except (WebSocketException, ConnectionError, TimeoutError) as exc:
                    if lost and self._retry_lost_fork(startup, retries, exc):
                        retries += 1
                        continue
                    if startup and startup.stage == "fork":
                        startup.thread_created, startup.archive = None, "unknown"
                    raise BridgeError("Fork outcome unknown.", code="worker_unavailable") from exc
                thread_id = made
                if startup:
                    startup.thread_created, startup.archive = True, "pending"
                try:
                    if startup:
                        startup.phase("verify")
                    inherited = self._inherited_turns(thread_id)
                    if self._history_allowed(inherited, thread_id, source.prewarm_seed and through_first_turn):
                        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
                        return Created(
                            thread_id=thread_id,
                            strategy=strategy,
                            source_originator=str(thread.get("originator") or source.originator),
                            inherited_turns=inherited,
                            fork_history="bounded",
                            thread_effort=self._thread_effort(thread_id, thread),
                            environment_config=env_record,
                        )
                except BaseException:
                    self._discard_unregistered(thread_id, request.environment)
                    raise
                self._discard_unregistered(thread_id, request.environment)
                if startup and startup.archive == "failed":
                    raise BridgeError("Fork cleanup unconfirmed.", code="cleanup_pending")
                reasons.append(f"{label}:inherited_turns_{inherited}")
                codes.append("inherited_history")
                break
        raise StrategyFailed(
            "No source could be forked.", code=codes[-1] if codes else "no_source", reasons=reasons
        ) from last_error

    def _thread_effort(self, thread_id: str, thread: dict[str, Any]) -> str | None:
        """The fork's thread-level reasoning effort: from the Fork reply, else ReadThread; None if unknown."""
        value = _effort_of(thread)
        if value is None:
            try:
                res = self.asb.read_thread(thread_id)
            except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
                raise
            except Exception as exc:  # Unknown effort only means "unverified" later; never fail the fork.
                _log.debug("thread effort of a new fork unread: %s", getattr(exc, "code", type(exc).__name__))
                return None
            if isinstance(res, dict):
                value = _effort_of(res.get("thread") if isinstance(res.get("thread"), dict) else res)
        return value

    def _history_allowed(self, count: int | None, thread_id: str, verified_prewarm: bool) -> bool:
        """All fork strategies must prove an empty history or a single inert seed."""
        return count == 0 or (count == 1 and (verified_prewarm or self._clean_seed(thread_id)))

    def _clean_seed(self, thread_id: str) -> bool:
        """A single inherited assignment can still leak. Accept only the inert seed dialogue."""
        try:
            result = retry_rpc(lambda: self.asb.list_items(thread_id, limit=10))
        except (AuthError, UpstreamForbidden, UsageLimitExceededError, CancelledError, PolicyRefusal):
            raise
        except BridgeError:
            return False
        if result.get("nextCursor") or result.get("next_cursor"):
            return False
        items = (result.get("data") or {}).get("values") or []
        if len(items) != 2 or not all(isinstance(i, dict) for i in items):
            return False
        user = next((i.get("userMessage") for i in items if i.get("userMessage")), {})
        reply = next((i.get("agentMessage") for i in items if i.get("agentMessage")), {})
        if not isinstance(user, dict) or not isinstance(reply, dict) or reply.get("text") != "READY":
            return False
        content = user.get("content")
        return content in ([{"type": "text", "text": SEED_TASK}], [{"text": SEED_TASK}]) or (
            content is None and user.get("text") == SEED_TASK
        )

    @_measure("verify_ms")
    def _inherited_turns(self, thread_id: str) -> int | None:
        """Turns a new fork holds (ListTurns, at most MAX_INHERITED_TURNS + 1 read); None when unreadable,
        which disqualifies a bounded fork. Never report a truncated page as an exact count."""
        try:
            res = retry_rpc(lambda: self.asb.list_turns(thread_id, limit=MAX_INHERITED_TURNS + 1))
        except (AuthError, UpstreamForbidden, UsageLimitExceededError, CancelledError, PolicyRefusal):
            raise
        except (BridgeError, WebSocketException, ConnectionError, TimeoutError) as exc:
            raise BridgeError("Inherited turn count unverified.", code="worker_unavailable") from exc
        data = res.get("data")
        values = data.get("values") if isinstance(data, dict) else res.get("turns")
        if not isinstance(values, list) or res.get("nextCursor") or res.get("next_cursor"):
            return None
        return len(values)

    # --- forks whose reply was lost ---

    @staticmethod
    @contextmanager
    def _wait_source(gate):
        startup = worker_startup.get()
        end = time.monotonic() + startup_timeout(FORK_QUEUE_TIMEOUT_S)
        while True:
            remaining = min(
                end - time.monotonic(), startup_timeout(FORK_QUEUE_TIMEOUT_S), WorkerPool._queue_budget(startup)
            )
            try:
                gate.acquire(timeout=max(0, min(remaining, 0.05)), poll_interval=0.01)
                break
            except Timeout:
                if time.monotonic() >= end:
                    raise
        try:
            WorkerPool._queue_budget(startup)
            yield
        finally:
            gate.release()

    def _source_gate(self, source):
        root = compute_root(self.home, self.asb)
        _ensure_private_dir(root)
        return FileLock(str(root / f"fork-{short_hash(source, 32)}.lock"), timeout=FORK_QUEUE_TIMEOUT_S)

    def _begin_fork(self, source, claim=None):
        now = self.clock()
        try:
            reservation = {**claim.receipt(), "worker": claim.key} if claim else None
            # If the writer dies, cover the entire possible request window.
            return self.forks.open(source, now, now + FORK_QUEUE_TIMEOUT_S, reservation=reservation)
        except (Timeout, OSError) as exc:
            raise BridgeError(
                "The bridge could not record the fork. Check the fork journal before retrying.",
                code="worker_unavailable",
            ) from exc

    def _finish_dispatch(self, ref, **outcome):
        try:
            self.forks.finish_dispatch(ref, **outcome)
        except (Timeout, OSError) as exc:
            # The intent remains durable. A missing receipt never authorizes an archive.
            _log.warning("Could not update the fork journal. Check worker_list (%s).", type(exc).__name__)

    def _retry_lost_fork(self, startup: WorkerStartup | None, retries: int, exc: BaseException) -> bool:
        """Wait out one bounded backoff before repeating a cleared Fork; False past the budget."""
        if retries >= len(FORK_BACKOFF_S):
            return False
        delay = backoff(0, getattr(exc, "retry_after", None), base=FORK_BACKOFF_S[retries])
        left = startup.deadline - time.monotonic() if startup else FORK_QUEUE_TIMEOUT_S
        if delay > 10 or delay + 1.0 >= left:
            return False
        if startup:
            if startup.stop.wait(delay):
                raise CancelledError from exc
        else:
            time.sleep(delay)
        return True

    def _peer_forks(self) -> set[str] | None:
        """Fork ids other dot_bridge profiles on this machine hold: their registry rows and fork journals,
        found through the cg_profile registry and read without their locks. Two profiles can share one
        account, so these are never ours to archive. None when a peer's state exists but cannot be read."""
        from .profiles import discover_profiles

        try:
            profiles = discover_profiles()
        except (BridgeError, OSError):
            return None
        own = os.path.normcase(str(self.root.resolve()))
        ids: set[str] = set()
        roots = {p.codex_home / ".dot_bridge" / "workers" for p in profiles} | _known_registries(
            self.registry_directory
        )
        for root in roots:
            root = root.resolve()
            if os.path.normcase(str(root)) == own:
                continue
            found = None
            for _ in range(3):  # a read can race an atomic replace on Windows
                found = self._peer_state(root)
                if found is not None:
                    break
                time.sleep(0.1)
            if found is None:
                return None
            ids |= found
        return ids

    @staticmethod
    def _peer_state(root: Path) -> set[str] | None:
        made = peek_made(root)
        if made is None:
            return None
        leases = WorkerPool._leased_threads(root)
        if leases is None:
            return None
        damaged = False
        for name in ("registry.json", "registry.json.bak"):
            try:
                rows = _parse_registry(read_shared(root / name))
            except FileNotFoundError:
                continue
            except (OSError, _CorruptRegistry, BridgeError, UnicodeError):
                damaged = True
                continue
            if any(not isinstance(r.get("thread_id"), str) or not r["thread_id"].strip() for r in rows.values()):
                return None
            return made | leases | {r["thread_id"] for r in rows.values()}
        return None if damaged else made | leases

    @staticmethod
    def _leased_threads(root):
        from .env_access import Environments

        try:
            rows = Environments(root.parent.parent, None, None).records()
        except BridgeError:
            return None
        return {r["thread_id"] for r in rows.values() if isinstance(r.get("thread_id"), str)}

    def _fork_lookup(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """Exclude known receipts. A window match alone never establishes ownership."""
        source = entry["source"]
        with self.registry.lock.acquire(timeout=startup_timeout(0.25)):
            known = {r.get("thread_id") for r in self.registry.load().values()}
        leases = self._leased_threads(self.home / ".dot_bridge" / "workers")
        if leases is None:
            return None
        known |= self.forks.made() | self.forks.archived() | leases
        low, high = entry["began"] - FORK_LOOKUP_SKEW_S, entry["ended"] + FORK_LOOKUP_SKEW_S
        out = {"candidates": {}, "seen": False, "incomplete": False}
        cursor = None
        startup = worker_startup.get()
        for _ in range(1 if startup else MAX_SOURCE_PAGES):
            startup_timeout(30)
            res = self.asb.list_threads(limit=TURN_PAGE_LIMIT, cursor=cursor, originators=self.source_originators)
            if not isinstance(res, dict):
                return None
            data = res.get("data")
            page = data.get("values") if isinstance(data, dict) else res.get("threads")
            if not isinstance(page, list):
                return None
            for thread in page:
                tid = thread.get("id") if isinstance(thread, dict) else None
                if not isinstance(tid, str) or not tid or tid.strip() != tid:
                    out["incomplete"] = True
                    continue
                created = epoch_of(thread.get("createdAt", thread.get("created_at")))
                parent = thread.get("forkedFromId", thread.get("forked_from_id"))
                if tid == source or tid in known:
                    out["seen"] |= parent == source
                    continue
                if entry["state"] == "ambiguous":
                    if created is not None and not low <= created <= high:
                        continue
                    try:
                        response = self.asb.read_thread(tid)
                    except ThreadNotFoundError:
                        continue
                    detail = response.get("thread", response)
                    if detail.get("id", detail.get("threadId")) != tid:
                        out["incomplete"] = True
                        continue
                    if (
                        any(response.get(key) is True for key in ("isArchived", "is_archived", "archived"))
                        or detail.get("archived") is True
                    ):
                        continue
                    if created is None:
                        created = epoch_of(detail.get("createdAt", detail.get("created_at")))
                    parent = detail.get("forkedFromId", detail.get("forked_from_id", parent))
                if created is None:
                    out["incomplete"] = True
                    continue
                if entry["state"] == "ambiguous" and not low <= created <= high:
                    continue
                if not isinstance(parent, str) or not parent or parent.strip() != parent:
                    out["incomplete"] = True
                    continue
                if parent != source:
                    continue
                out["seen"] = True
                if low <= created <= high:
                    out["candidates"][tid] = created
            cursor = res.get("nextCursor", res.get("next_cursor"))
            if cursor is None or cursor == "":
                return out
            if not isinstance(cursor, str):
                return None
        return None

    def _settle_fork(self, ref: str, *, gated: bool = False, witness: bool = False, cleanup: bool = False) -> str:
        """Reload and commit under the dispatch gate. Leave incomplete work to the janitor."""
        try:
            startup_timeout(1)
            entry = self.forks.entry(ref)
            if not entry or (
                entry["state"] in FINAL_STATES
                and not (cleanup and (entry.get("cleanup") or entry["state"] == "ambiguous"))
            ):
                return entry["state"] if entry else "unknown"
            gate = nullcontext() if gated else self._source_gate(entry["source"]).acquire(timeout=startup_timeout(0.25))
            with gate:
                entry = self.forks.entry(ref)
                if not entry or (
                    entry["state"] in FINAL_STATES
                    and not (cleanup and (entry.get("cleanup") or entry["state"] == "ambiguous"))
                ):
                    return entry["state"] if entry else "unknown"
                if job := entry.get("cleanup"):
                    now = self.clock()
                    if now >= job["expires"]:
                        self.forks.record(ref, [], state="ambiguous", reason="lookup_expired")
                        return "ambiguous"
                    if now < job["next"]:
                        return "pending"
                    if tid := job.get("receipt"):
                        outcome = self._archive_journal_receipt(ref, tid)
                        if outcome == "confirmed":
                            return "confirmed"
                        self.forks.record(ref, [])
                        return "pending"
                try:
                    startup = worker_startup.get()
                    with request_deadline(startup.deadline, cancel=startup.stop) if startup else nullcontext():
                        listed = self._fork_lookup(entry)
                except Exception:
                    listed = None
                now = self.clock()
                settled = now >= entry["ended"] + FORK_SETTLE_S
                state = reason = None
                if listed is None:
                    if settled and entry.get("checks", 0) >= 2:
                        state, reason = "ambiguous", "incomplete_listing"
                elif listed["incomplete"]:
                    if settled:
                        state, reason = "ambiguous", "incomplete_identity"
                elif witness and not listed["seen"]:
                    pass
                else:
                    candidates = listed["candidates"]
                    peers = self._peer_forks() if candidates and not startup else set()
                    if peers is None:
                        state, reason = "ambiguous", "peer_unreadable"
                    elif unknown := candidates.keys() - peers:
                        if settled and (
                            len(unknown) > 1 or all(now >= candidates[k] + FORK_PEER_GRACE_S for k in unknown)
                        ):
                            state, reason = "ambiguous", "unverified_ownership"
                    elif settled:
                        state = "confirmed" if entry["archived"] else "not_needed"
                    elif witness:
                        return "clear"
                if state and (claim := entry.get("reservation")) and not self._release_fork_claim(claim):
                    state = None
                self.forks.record(ref, [], state=state, reason=reason, recheck=cleanup)
                return state or "pending"
        except Timeout:
            # A long Fork can occupy the gate for an entire janitor pass.
            try:
                self.forks.record(ref, [])
            except (OSError, Timeout):
                pass
            return "pending"
        except Exception as exc:
            _log.info("Fork lookup pending (%s)", getattr(exc, "code", type(exc).__name__))
            try:
                # Count the attempt, so that a check that always fails still ends.
                self.forks.record(ref, [])
            except OSError:
                pass
            return "pending"

    def _release_fork_claim(self, claim):
        # An unregistered managed Fork cannot provision until AddUserMessage.
        # A registered worker owns its own stop and release lifecycle.
        root = compute_root(self.home, self.asb)
        if root.name != claim["compute_account"]:
            return False
        slot = ContainerLock.compute(root)
        key, owner = claim["worker"], claim["compute_owner"]
        with FileLock(str(self.root / "managed.lock"), timeout=0):
            with self.registry.lock:
                if self.registry.load().get(key, {}).get("compute_owner") == owner:
                    return True
            # Owner-loss recovery may already have freed this exact claim, even several leases ago.
            held = slot.holder()
            if not held or held.get("session") != owner:
                return True
            from .env_access import _verified_computers

            _verified_computers(self.backend)
            return _ForkReservation(slot, key, owner).release()

    def reconcile_forks(self, refs: list[str] | None = None, *, limit: int = JANITOR_MAX_ARCHIVES) -> dict[str, str]:
        """Settle uncertain Fork attempts (`refs`, else up to `limit` open ones): ref -> state, see
        `_settle_fork`; clear reads as pending here. Never raises for one attempt."""
        try:
            wanted = list(dict.fromkeys(refs)) if refs is not None else self.forks.unsettled()[:limit]
        except (OSError, Timeout):
            return {ref: "pending" for ref in refs or ()}
        out = {}
        for ref in wanted:
            state = self._settle_fork(ref)
            out[ref] = "pending" if state == "clear" else state
        return out

    def _primary_aeon_id(self) -> str:
        if self._aeon_id is None:
            primary = self.backend.get_primary_dot()
            for path in AEON_ID_PATHS:
                value: Any = primary
                for part in path:
                    value = value.get(part) if isinstance(value, dict) else None
                if isinstance(value, str) and value.strip():
                    self._aeon_id = value.strip()
                    break
            else:
                raise StrategyFailed("The primary Dot has no id.", code="no_aeon_id")
        return self._aeon_id

    def _strategy_prewarm_orbit(self, request: CreateRequest) -> Created:
        if request.environment.own_tools:
            raise StrategyFailed("Environment workers are forks only.", code="unsupported")
        try:
            startup = worker_startup.get()
            with request_deadline(startup.deadline) if startup else nullcontext():
                aeon_id = retry_rpc(self._primary_aeon_id)
        except StrategyFailed:
            raise
        except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
            raise
        except BridgeError as exc:
            raise StrategyFailed("The primary Dot could not be read.", code="primary_" + exc.code) from exc
        try:
            res, subagents = retry_rpc(
                lambda: self._prewarm_with_policy(
                    model=request.model,
                    dynamic_tools=request.specs or None,
                    model_context_window=request.context_window,
                    ephemeral=False,
                    instructions=request.base_instructions,
                    developer_instructions=request.developer_instructions,
                    service_name=ORBIT_SERVICE_NAME,
                    product_metadata={"aeon": {"aeon_id": aeon_id}},
                    client_metadata=dict(ORBIT_CLIENT_METADATA),
                ),
                mutation=True,
            )
        except PolicyRefusal:
            raise
        except (AsbRpcError, WebSocketException, ConnectionError, TimeoutError) as exc:
            if not rejected_before_commit(exc):
                raise _unknown_creation("Prewarm outcome unknown.") from exc
            if isinstance(exc, (AsbInvalidArgumentError, RpcUnavailableError)):
                raise StrategyFailed("Prewarm with Dot labels failed.", code=exc.code) from exc
            raise StrategyFailed("Prewarm rejected.", code="admission_refused") from exc
        thread_id = _thread_id_of(res).strip() if isinstance(res, dict) else ""
        if not thread_id:
            raise _unknown_creation("Prewarm returned no thread identity.")
        if startup:
            startup.thread_created, startup.archive = True, "pending"
        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
        return Created(
            thread_id=thread_id,
            strategy="prewarm_orbit",
            source_originator=str(thread.get("originator") or ORBIT_SERVICE_NAME),
            tools_applied=True,
            subagents=subagents,
        )

    def _strategy_fork(self, request: CreateRequest) -> Created:
        return self._fork_sources(request, strategy="fork", through_first_turn=True)

    def _strategy_fork_full(self, request: CreateRequest) -> Created:
        return self._fork_sources(request, strategy="fork_full", through_first_turn=False)

    def _strategy_direct_source(self, request: CreateRequest) -> Created:
        if not self.allow_direct_source:
            raise StrategyFailed("Direct source use is disabled.", code="disabled", outcome="disabled")
        if request.environment.own_tools:
            raise StrategyFailed("A shared source keeps its own environment.", code="unsupported")
        if request.specs:
            # Dynamic tools on the Dot's own worker would change that worker for the Dot as well.
            raise StrategyFailed("A shared source cannot take client tools.", code="unsupported")
        if request.context_window:
            raise StrategyFailed("A shared source keeps its own context window.", code="unsupported")
        with self.registry.lock:
            rows = self.registry.load()
        with self._lock:
            used = {s.thread_id for s in self._sessions.values()}
        used |= {r.get("thread_id") for r in rows.values() if r.get("status") in ACTIVE_STATES}
        for source in self._sources_or_fail(request.model):
            with registry_publication(self.root, self.registry_directory):
                try:
                    _check_fork_publication(self.registry_directory, {source.thread_id})
                except ForkArchiving:
                    continue
            if source.thread_id not in used:
                return Created(
                    thread_id=source.thread_id,
                    strategy="direct_source",
                    source_originator=source.originator,
                    isolation="shared",
                    archive_on_release=False,
                )
        raise StrategyFailed("Every source is already bound.", code="no_source")

    def _strategy_worker_tool_create(self, request: CreateRequest) -> Created:
        # Reserved hook: a worker creating a durable thread through its own tool. Under evaluation.
        raise StrategyFailed("Not implemented.", code="not_implemented", outcome="not_implemented")

    def _create_worker(self, request: CreateRequest) -> Created:
        reasons: list[str] = []
        last_error = None
        retry_after = None
        fault = {}
        for name in self.strategies:
            startup_timeout(FORK_QUEUE_TIMEOUT_S)
            strategy = getattr(self, "_strategy_" + name)
            try:
                created = strategy(request)
            except UsageLimitExceededError as exc:
                self._note_strategy(name, "failed", exc.code, [])
                if isinstance(exc, (DotWorkerLimitError, Throttled, WorkspaceCreditsExhaustedError)):
                    raise
                dot_limits.remember_worker(self.home, exc)
                raise DotWorkerLimitError(
                    str(exc),
                    method=exc.method,
                    rpc_code=exc.rpc_code,
                    status_code=exc.status_code,
                    codex_error_info=exc.codex_error_info,
                    retry_after=exc.retry_after,
                    details=exc.details,
                ) from exc
            except (AuthError, UpstreamForbidden, PolicyRefusal) as exc:
                self._note_strategy(name, "failed", exc.code, [])
                raise
            except StrategyFailed as exc:
                last_error = exc
                retry_after = getattr(exc, "retry_after", None) or retry_after
                fault = network.failure(exc, "acquire") or fault
                self._note_strategy(name, exc.outcome, exc.code, exc.reasons)
                reasons.extend(f"{name}:{r}" for r in (exc.reasons or [exc.code]))
                if exc.code == "inherited_history":
                    break
                if exc.code == "no_source" and "prewarm_orbit" not in self.strategies:
                    # Every fork strategy shares the same bound and the same source requirement.
                    break
                continue
            except BridgeError as exc:
                self._note_strategy(name, "failed", exc.code, [])
                last_error = exc
                fault = network.failure(exc, "acquire") or fault
                startup = worker_startup.get()
                if startup and startup.archive == "failed":
                    raise
                if exc.code in (
                    "cleanup_pending",
                    "network_isolation_unsupported",
                    "worker_unavailable",
                    "cloud_env_busy",
                    "upstream_unavailable",
                    "queue_timeout",
                    "turn_timeout",
                ):
                    raise
                reasons.append(f"{name}:{exc.code}")
                continue
            self._note_strategy(name, "ok", None, [])
            return created
        if any(r.endswith(":fork_retry_exhausted") for r in reasons):
            raise BridgeError("Fork retries exhausted.", code="worker_unavailable") from last_error
        missing = any(r.endswith(":no_source") and not r.startswith("direct_source:") for r in reasons)
        if request.environment.mode == "managed" and worker_startup.get() is not None:
            # WorkerUnavailable invites coordinator fallback. A room cannot supply a managed container.
            reason = (
                FIRST_SOURCE + " Check bridge_capabilities(refresh=true) for fork_seed."
                if missing
                else "Managed worker creation failed. Check worker_result for acquisition and cleanup details."
            )
            failure = BridgeError(reason, code="worker_unavailable")
            failure.retry_after = retry_after
            raise failure from last_error
        # Disabled or unimplemented alternatives may follow a failed network strategy.
        message = FIRST_SOURCE if missing else "No worker creation strategy succeeded."
        if retry_after:
            message += f" The bridge starts a new seed worker in {retry_after} seconds. Retry the request then."
        failure = WorkerUnavailable(message, reasons)
        failure.retry_after = retry_after
        failure.details.update(fault)
        raise failure from last_error

    # --- sub-agent policy ---

    @staticmethod
    def _bridge_setup(environment, setup):
        from .cloud_worker_env import worker_config_name

        return (
            environment.mode == "managed"
            and not environment.offline
            and setup
            and worker_config_name(setup.get("name"))
            and str(setup.get("source")).endswith(":named")
            and setup.get("bridge_setup", True)
        )

    def effective_instructions(
        self,
        developer_instructions: str | None,
        environment: EnvironmentSpec = NONE,
        *,
        setup: dict[str, Any] | None = None,
    ) -> str | None:
        """`setup` is a managed worker's environment_config: a container built from the dot-bridge cloud
        worker config gets its start skill and skill paths (a fork does not list the config's skills)."""
        preamble = environment.preamble()
        if preamble is None:
            if self.subagents != "client":
                return developer_instructions
            preamble = SUBAGENT_CLIENT_PREAMBLE
        elif self._bridge_setup(environment, setup):
            preamble += "\n\n" + managed_setup_note()
        # Each worker keeps this text, and those of one client have the same. sys.intern keeps it once while it is used.
        return sys.intern(preamble + ("\n\n" + developer_instructions if developer_instructions else ""))

    def prepare_managed(self, *, offline: bool) -> dict[str, Any]:
        """Run on the queue head, outside the MCP request and team lock."""
        from . import cloud_worker_env as cloud

        if offline:
            try:
                self.resolve_offline_config()
            except BridgeError as exc:
                if not exc.details.get("needs_setup"):
                    raise
                cloud.ensure_config(self.asb, self.home, offline=True, timeout_s=900)
                self.resolve_offline_config()
            return {}
        res = self._managed_resolution()
        setup = {}
        if res.needs_setup or (res.name == cloud.CONFIG_NAME and cloud._snapshot_pending(self.home).exists()):
            try:
                _, setup = cloud.ensure_config(self.asb, self.home)
            except (PolicyRefusal, CloudEnvBusyError, cloud.CloudEnvConfigError):
                raise
            except BridgeError as exc:
                if exc.code in ("turn_timeout", "cancelled"):
                    raise
                # First-use setup failed: one documented code with the cause, never a cleanup code that
                # talks about an archive (GitHub issue 54). Its lease was settled before this point.
                left = (exc.details.get("cleanup") or {}).get("worker")
                action = (exc.details.get("cleanup") or {}).get("recovery")
                raise cloud.CloudEnvConfigError(
                    f"First-use cloud setup failed ({cloud.setup_cause(exc)}). The task was not sent. "
                    + (action or ("Run dot_bridge env gc." if left else "Run dot_bridge configuration verify.")),
                    details={
                        "cause": cloud.setup_cause(exc),
                        **({"cleanup": exc.details["cleanup"]} if left else {}),
                    },
                ) from exc
            res = self._managed_resolution()
            if res.config_id == cloud.BASE_CONFIG_ID:
                raise cloud.CloudEnvConfigError("The prepared cloud environment is unavailable.")
        record = res.public()
        if setup and setup.get("status") == "published_cleanup_pending":
            record.update(status=setup["status"], cleanup=setup.get("previous_cleanup") or setup["cleanup"])
        record["fallback"] = res.config_id == cloud.BASE_CONFIG_ID
        return record

    def resolve_offline_config(self) -> Any:
        """The network-disabled config (cloud_worker_env.resolve_offline); raises network_isolation_unsupported."""
        return self.offline_config_resolver(self.asb, self.home)

    def resolve_environment_config(self, *, offline: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """The Fork `environments` of a managed worker and its public record. The operator's own config
        ("dot-bridge cloud worker", cloud_worker_env.resolve) is used when it resolves; otherwise the
        fork may use a reported base fallback. Explicit, pending or failed lookups fail closed.
        Offline forks require the verified network-disabled config."""
        if offline:
            res = self.resolve_offline_config()
            record = res.public()
            record.update(fallback=False, network="disabled", network_description="disabled (proxy refuses data)")
            return [{"managed": {"environment_config_id": res.config_id, "cwd": res.cwd}}], record
        from .cloud_worker_env import BASE_CONFIG_ID, preflight

        res = preflight(self)
        record = res.public()
        record["fallback"] = res.config_id == BASE_CONFIG_ID
        envs = [{"managed": {"environment_config_id": res.config_id, "cwd": res.cwd}}]
        return envs, record

    def _managed_resolution(self):
        from . import cloud_worker_env

        try:
            return self.env_config_resolver(self.asb, self.home)
        except (PolicyRefusal, cloud_worker_env.CloudEnvConfigError):
            raise
        except Exception as exc:  # A lookup failure must never stop a worker: the base config works.
            return cloud_worker_env.Resolution(
                cloud_worker_env.BASE_CONFIG_ID,
                cloud_worker_env.WORKSPACE_CWD,
                "fallback:base",
                f"lookup failed: {getattr(exc, 'code', type(exc).__name__)}",
            )

    def _subagent_info(self, mechanism: str | None) -> dict[str, Any]:
        if self.subagents == "worker":
            return {"policy": "worker", "mechanism": "cloud_delegation_on"}
        return {"policy": "client", "mechanism": mechanism, "native_disable": "unavailable"}

    def _prewarm_with_policy(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        startup_timeout(90)
        kwargs["developer_instructions"] = self.effective_instructions(kwargs.get("developer_instructions"))
        if self.subagents == "client":
            try:
                return self.asb.prewarm(extra_config=dict(SUBAGENT_LIMIT_CONFIG), **kwargs), self._subagent_info(
                    "preamble+agents_limit"
                )
            except AsbInvalidArgumentError:
                startup_timeout(90)
                return self.asb.prewarm(**kwargs), self._subagent_info("preamble")
        return self.asb.prewarm(**kwargs), self._subagent_info(None)

    def _update_config(self, thread_id: str, **kwargs: Any) -> int:
        """UpdateConfig with a bounded retry on retryable errors. Returns the attempts used. Invalid
        arguments, a missing thread or method, quota and auth errors are raised at once."""
        for attempt in range(1, UPDATE_CONFIG_ATTEMPTS + 1):
            try:
                startup_timeout(90)
                self.asb.update_config(thread_id, **kwargs)
                return attempt
            except (AsbInvalidArgumentError, ThreadNotFoundError, RpcUnavailableError, UsageLimitExceededError):
                raise
            except PolicyRefusal:
                raise
            except AsbRpcError as exc:
                if retry_owner.get() or attempt >= UPDATE_CONFIG_ATTEMPTS:
                    raise
                delay = backoff(attempt - 1, exc.retry_after, base=self.update_config_backoff_s)
                startup = worker_startup.get()
                if startup:
                    startup.phase("verify", attempt + 1)
                if delay > 10 or delay >= startup_timeout(90):
                    raise
                time.sleep(delay)
        raise AssertionError("unreachable")

    @_measure("verify_ms")
    def _bind(
        self,
        thread_id: str,
        specs: list[dict[str, Any]],
        developer_instructions: str | None,
        *,
        origin: str,
        environment: EnvironmentSpec = NONE,
        setup: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Apply tools, instructions and the sub-agent policy to an isolated thread via UpdateConfig.
        A managed worker's environments field is never sent: [] would detach its container.

        Returns (sub-agent info, config path). When UpdateConfig stays unavailable after its retries
        and there are no client tools, the instructions travel on every AddUserMessage instead
        (`per_turn_instructions`; AddUserMessageRequest has developer_instructions but no dynamic
        tools). With client tools there is no per-turn alternative: `update_config_unavailable`."""
        envs = [] if origin == "fork" and environment.mode != "managed" else None
        instructions = self.effective_instructions(developer_instructions, environment, setup=setup) or ""
        try:
            if self.subagents == "client":
                try:
                    attempts = self._update_config(
                        thread_id,
                        dynamic_tools=specs,
                        developer_instructions=instructions,
                        environments=envs,
                        config=dict(SUBAGENT_LIMIT_CONFIG),
                    )
                    return self._subagent_info("preamble+agents_limit"), _config_path(attempts)
                except AsbInvalidArgumentError:
                    mechanism: str | None = "preamble"
            else:
                mechanism = None
            attempts = self._update_config(
                thread_id, dynamic_tools=specs, developer_instructions=instructions, environments=envs
            )
            return self._subagent_info(mechanism), _config_path(attempts)
        except (ThreadNotFoundError, UsageLimitExceededError):
            raise
        except PolicyRefusal:
            raise
        except AsbRpcError as exc:
            if specs:
                raise BridgeError(
                    "UpdateConfig is unavailable, and client tools cannot be attached any other way.",
                    code="update_config_unavailable",
                    details={"cause": exc.code},
                ) from exc
            _log.warning("UpdateConfig unavailable (%s): instructions go on every turn instead", exc.code)
            mechanism = "preamble" if self.subagents == "client" else None
            return self._subagent_info(mechanism), "per_turn_instructions"

    def _create(
        self,
        origin: str,
        *,
        model: str,
        context_window: int | None,
        specs: list[dict[str, Any]],
        developer_instructions: str | None,
        base_instructions: str | None = None,
        environment: EnvironmentSpec = NONE,
    ) -> Created:
        if origin == "prewarm" and environment.own_tools:
            raise ValidationError("Worker environments are available on the worker plane only.")
        if origin == "prewarm":
            res, subagents = self._prewarm_with_policy(
                model=model,
                dynamic_tools=specs or None,
                model_context_window=context_window,
                ephemeral=False,
                instructions=base_instructions,
                developer_instructions=developer_instructions,
            )
            thread_id = _thread_id_of(res)
            if not thread_id:
                raise AsbRpcError("Prewarm did not return a thread id.", method="ThreadService/Prewarm")
            return Created(
                thread_id=thread_id,
                strategy="prewarm",
                source_originator=None,
                subagents=subagents,
                config_path="creation",
            )
        created = self._create_worker(
            CreateRequest(model, context_window, specs, developer_instructions, base_instructions, environment)
        )
        if created.isolation == "shared":
            mechanism = "preamble" if self.subagents == "client" else None
            return dataclasses.replace(created, subagents=self._subagent_info(mechanism))
        if created.tools_applied:
            return dataclasses.replace(created, config_path=created.config_path or "creation")
        try:
            subagents, path = self._bind(
                created.thread_id,
                specs,
                developer_instructions,
                origin="fork",
                environment=environment,
                setup=created.environment_config,
            )
            if environment.mode == "managed" and environment.allow_writes and created.environment_config is not None:
                created = dataclasses.replace(
                    created,
                    environment_config={**created.environment_config, "thread_sandbox": self._thread_sandbox(created)},
                )
            return dataclasses.replace(created, subagents=subagents, config_path=path)
        except BaseException:
            self._discard_unregistered(created.thread_id, environment)
            raise

    def _discard_unregistered(self, thread_id: str, environment: EnvironmentSpec) -> None:
        """Keep failed cleanup visible to gc even before the caller's key has a row."""
        startup = worker_startup.get()
        started = time.monotonic()
        # Cleanup must still run after cancellation or expiry of the admission budget.
        token = worker_startup.set(None)
        try:
            outcome = self._archive_quietly(thread_id)
        finally:
            worker_startup.reset(token)
        if startup:
            startup.archive = outcome
            startup.timings["close_ms"] = int((time.monotonic() - started) * 1000)
        claim = _reservation.get() if environment.mode == "managed" else None
        if outcome == "confirmed":
            if claim:
                claim.dispatched = False
            return
        row = {
            **(claim.receipt() if claim else {}),
            "thread_id": thread_id,
            "status": "archive_failed",
            "origin": "fork",
            "environment": environment.to_dict(),
            "last_used_at": _iso(self.clock()),
        }
        _archive_result(row, "archive_failed", self.clock())
        try:
            # Keep a failed, unregistered MCP fork reachable by worker_close.
            if startup and startup.registry_key:

                def save_failed(old):
                    if old and old.get("status") not in ("archived", "released"):
                        return old
                    row["generation"] = int((old or {}).get("generation") or 0) + 1
                    if environment.mode == "managed":
                        row["provisioning_possible"] = startup.turn_created is not False
                    return row

                saved = self.registry.update(startup.registry_key, save_failed)
                if saved == row:
                    startup.cleanup_binding = {
                        "generation": row["generation"],
                        "key_hash": startup.registry_key[:12],
                        "thread_hash": short_hash(thread_id, 32),
                    }
                    return
            self.registry.update(claim.key if claim else key_hash("cleanup:" + thread_id), lambda _: row)
        except Exception as exc:
            _log.error("Could not record failed fork cleanup (%s)", type(exc).__name__)

    def _thread_sandbox(self, created: Created) -> str:
        """Set the writable worker's thread-level sandbox mode to workspace-write (best effort).

        QA 2026-12-14 saw /workspace turn read-only mid-turn on a writable worker, the whole file system read
        only (the read_only sandbox's signature), while each turn sends a workspace_write sandbox policy.
        The thread's own mode is otherwise the forked source's read-only default, and anything that rebuilds
        the turn context from the thread config mid-turn would fall back to it. Setting the thread mode too
        removes that fallback. A refusal is recorded, never fatal; the worker still detects WRITE_ACCESS_LOST."""
        try:
            self._update_config(created.thread_id, sandbox=WORKSPACE_WRITE_SANDBOX_MODE)
            return "workspace_write"
        except (ThreadNotFoundError, UsageLimitExceededError):
            raise
        except PolicyRefusal:
            raise
        except AsbRpcError as exc:
            return f"refused:{exc.code}"

    def _archive_quietly(self, thread_id: str) -> str:
        try:
            self.asb.archive_thread(thread_id)
            return "confirmed"
        except ThreadNotFoundError:
            return "confirmed"
        except Exception:
            return "failed"

    # --- public API ---

    def _key_lock(self, key: str) -> threading.Lock:
        with self._lock:
            return self._key_locks.setdefault(key, threading.Lock())

    def _acquisition_gate(self, khash):
        # A replacement may retire a detached row inside its own acquisition.
        # Reuse that lock within this pool, while other pools contend on its file.
        with self._lock:
            gate = self._acquisition_gates.get(khash)
            if gate is None:
                gate = self._acquisition_gates[khash] = FileLock(str(self.root / f"{khash}.acquire.lock"))
            return gate

    @contextmanager
    def _acquisition_lock(self, khash: str):
        lock = self._acquisition_gate(khash)
        with ExitStack() as locks:
            try:
                locks.enter_context(_acquiring(lock))
            except Timeout as exc:
                raise BridgeError("Another process is acquiring this worker key.", code="busy") from exc
            yield

    @contextmanager
    def preparing_turn(self, key: str):
        """Keep an acquired worker out of idle eviction until its caller dispatches or gives up."""
        with self._lock:
            self._preparing[key] += 1
        try:
            yield
        finally:
            with self._lock:
                self._preparing[key] -= 1
                if not self._preparing[key]:
                    del self._preparing[key]

    def _occupancy(self) -> tuple[int, int]:
        """(slots counted against max_workers, live threads). Callers hold `_lock`. Spares are not
        counted, and neither is a session whose turn waits on client tools (it uses no server time)."""
        counted = sum(1 for s in self._sessions.values() if not s.awaiting_tools) + self._reserved
        return counted, len(self._sessions) + self._reserved

    def _reserve_slot(self, key: str, *, evict=True) -> None:
        with self._lock:
            if key in self._sessions:
                return
            counted, live = self._occupancy()
            most = self.max_workers + self.more_workers()
            if counted < most and live < most * HARD_CAP_FACTOR:
                self._reserved += 1
                return
            if not evict:
                raise BridgeError("No free worker slot.", code="busy")
            victim, victim_lock = None, None
            for cand in sorted(
                (
                    s
                    for s in self._sessions.values()
                    if not s.busy
                    and not s._starting_spare
                    and s.key not in self.pending_outputs
                    and s.key not in self._preparing
                ),
                key=lambda s: s.last_used,
            ):
                # Its key lock keeps a concurrent acquire of that key from adopting it mid-archive.
                cand_lock = self._key_locks.setdefault(cand.key, threading.Lock())
                if cand.environment.mode == "managed" and self._capture_held(
                    cand.key_hash,
                    dict(environment={"mode": "managed"}, thread_id=cand.thread_id, generation=cand.generation),
                ):
                    continue
                if cand_lock.acquire(blocking=False):
                    victim, victim_lock = cand, cand_lock
                    break
            if victim is None or victim_lock is None:
                error = BridgeError(
                    f"All {most} workers are busy (live {live}, cap {most * HARD_CAP_FACTOR}).", code="busy"
                )
                error.slots, error.option = most, "--worker-max"
                raise error
            self._sessions.pop(victim.key, None)
            self._reserved += 1
        # The least recently used idle worker gives way: archived (its container released), never only
        # detached, so an evicted fork cannot linger on the account.
        try:
            self._retire(victim)
        except (BridgeError, Timeout, OSError) as exc:
            _log.warning("evicted worker %s not released: %s", short_hash(victim.thread_id, 8), exc)
        finally:
            victim_lock.release()

    @_measure("acquire_ms")
    @_retry_fork_publication
    def acquire(
        self,
        key: str,
        *,
        model: str,
        effort: str | None,
        context_window: int | None,
        tools: list[dict[str, Any]],
        developer_instructions: str | None,
        fresh: bool = False,
        origin: str = "fork",
        base_instructions: str | None = None,
        environment: EnvironmentSpec | None = None,
        binding: dict[str, Any] | None = None,
        _spare_for: WorkerSession | None = None,
    ) -> WorkerSession:
        """Bind `key` to a worker. `base_instructions` reach only Prewarm-created threads (forks keep the Dot's).

        An `environment` other than none runs the worker's own tools there: client `tools` are not
        registered, and a different environment mode needs a new fork."""
        if self._diagnostics_only:
            raise BridgeError("Diagnostics cannot acquire workers.", code="worker_unavailable")
        env = environment or NONE
        if not isinstance(key, str) or not key:
            raise ValidationError("key is required.")
        if origin not in ORIGINS:
            raise ValidationError(f"origin must be one of {sorted(ORIGINS)}.")
        if origin == "prewarm":
            require_codex_credits(self.allow_codex_credits, "A Prewarm worker (origin prewarm)")
        elif not (binding and binding.get("state") == "active" and binding.get("turn_id")):
            dot_limits.admit(self.home, claim=True)
        if not isinstance(model, str) or not model.strip():
            raise ValidationError("model is required.")
        norm_effort = _validate_effort(effort) if effort is not None else None
        window = _validate_context_window(context_window)
        if env.own_tools and origin != "fork":
            raise ValidationError("Worker environments are available on the worker plane only.")
        if env.own_tools:
            specs, meta, skipped = [], {}, []
            fingerprint = tools_fingerprint([], developer_instructions, env.mode)
        else:
            specs, meta, skipped = map_tools(tools)
            fingerprint = tools_fingerprint(specs, developer_instructions)
        khash = key_hash(key)
        startup = worker_startup.get()
        if startup:
            startup.registry_key = khash
        with self._key_lock(key), self._acquisition_lock(khash):
            with self._lock:
                session = self._sessions.get(key)
                if _spare_for is not None and (
                    self._closing or session is not None or self._sessions.get(_spare_for.key) is not _spare_for
                ):
                    raise BridgeError("Spare unavailable.", code="busy")
            if session is not None and session._starting_spare:
                raise BridgeError("This spare is reserved.", code="busy")
            if session is not None and not self._keep_custody(session):
                if session.busy:
                    raise BridgeError("A turn is running on this worker.", code="busy")
                # Another process has the key now. Its record decides from here on, as after a restart.
                with self._lock:
                    if self._sessions.get(key) is session:
                        self._sessions.pop(key)
                session = None
            if binding is not None:
                self._check_binding(self._row(khash), binding)
            if session is None and not fresh:
                session = self._adopt(key, khash, origin, meta, fingerprint, binding)
            if binding is not None and (session is None or not session.matches_binding(binding)):
                raise BridgeError("Worker history is unavailable.", code="worker_lost")
            if session is not None:
                # A different context window needs a new fork: the window is fixed when the thread is made.
                compatible = (
                    session.origin == origin
                    and (window is None or session.requested.get("context_window") == window)
                    and not (session.isolation == "shared" and specs)
                    and session.environment.mode == env.mode
                    and session.environment.offline == env.offline
                    and (session.strategy != "fork_full" or session.confirmed.get("fork_history") == "bounded")
                )
                if fresh or not compatible:
                    if binding is not None:
                        raise BridgeError("Worker history is incompatible.", code="worker_lost")
                    if session.busy:
                        raise BridgeError("A turn is running on this worker.", code="busy")
                    generation = session.generation + 1
                    if self._retire(session)[0] == "failed":
                        raise BridgeError("Retry worker cleanup before replacement.", code="cleanup_pending")
                    session = None
                else:
                    # A steer sends the session's current rights and rules. Never change them under a running turn.
                    if session.busy and (session.environment != env or session.fingerprint != fingerprint):
                        raise BridgeError("A turn is running on this worker.", code="busy")
                    if session.fingerprint != fingerprint and session.isolation == "shared":
                        session.fingerprint = fingerprint
                    elif session.fingerprint != fingerprint:
                        session.subagents, session.config_path = self._bind(
                            session.thread_id,
                            specs,
                            developer_instructions,
                            origin=origin,
                            environment=env,
                            setup=session.environment_config,
                        )
                        session.fingerprint = fingerprint
                        session.tool_meta = meta
                    # Publish changes only after a successful bind. A busy/rejected request
                    # must not replace the running turn's rules for a subsequent steer.
                    session.environment = env
                    session.client_instructions = developer_instructions
                    session.requested.update(
                        model=model.strip(), effort=norm_effort, tools=len(meta), skipped_tools=skipped
                    )
                    self._record(session, status="idle" if not session.busy else "active")
                    return session
            else:
                previous = self._row(khash)
                if _spare_for is not None and previous is not None:
                    raise BridgeError("Spare key already used.", code="busy")
                generation = int(previous.get("generation") or 0) + 1 if previous else 1
                if previous and previous.get("status") in ("archiving", "archive_failed"):
                    raise BridgeError("Worker cleanup in progress.", code="busy")
                if previous and previous.get("status") in ACTIVE_STATES and previous.get("thread_id"):
                    if self._owner_alive(previous.get("owner")) and previous.get("owner") != self.owner:
                        raise WorkerElsewhere(previous)
                    detached = self._session_from_row(key, previous, {})
                    if self._retire(detached, detached=previous)[0] == "failed":
                        raise BridgeError("Retry worker cleanup before replacement.", code="cleanup_pending")
            expected = self._row(khash)
            if expected and (
                expected.get("status") in (*ACTIVE_STATES, "archiving", "archive_failed")
                or int(expected.get("generation") or 0) != generation - 1
            ):
                raise BridgeError("Worker binding changed.", code="busy")
            # Spares have no environment, so only environment-free workers use them.
            spare = (
                self._pop_spare(window) if origin == "fork" and not base_instructions and not env.own_tools else None
            )
            if _spare_for is not None and (
                spare is None
                or spare[0].isolation != "isolated"
                or not spare[0].archive_on_release
                or spare[0].strategy not in ("fork", "fork_full")
                or spare[0].environment_config
                or spare[0].thread_id == _spare_for.thread_id
            ):
                if spare is not None:
                    self._return_spare(window, spare)
                raise BridgeError("No matching Dot spare.", code="busy")
            gate = self._managed_gate(khash) if env.mode == "managed" else None
            claim = None
            try:
                if gate is not None:
                    slot = ContainerLock.compute(compute_root(self.home, self.asb))
                    owner = "v2-" + secrets.token_hex(24)
                    # Publish proof before taking the durable slot. A crash before the fork journal
                    # opens must still leave the next process enough evidence to release this claim.
                    if held := slot.holder():
                        raise slot._busy(held, self.home)
                    _atomic_write_json(
                        self.root / "managed-owner.json",
                        {
                            "session": owner,
                            "worker": khash,
                            "account": slot.dir.parent.name,
                            "host": _hash(slot.host),
                            "owner": self.owner,
                            "pid": os.getpid(),
                            "process_start": _process_start(os.getpid()),
                        },
                    )
                    slot.acquire(client="managed", session=owner, worker=khash, profile_home=self.home)
                    claim = _ForkReservation(slot, khash, owner)
                self._reserve_slot(key, evict=_spare_for is None)
            except BaseException:
                if spare is not None:
                    self._return_spare(window, spare)
                if gate is not None:
                    gate.release()
                if claim:
                    claim.release()
                raise
            token = _reservation.set(claim)
            try:
                created = self._lease_spare(spare, specs, developer_instructions) if spare else None
                if created is None:
                    if _spare_for is not None:
                        raise BridgeError("Dot spare unavailable.", code="busy")
                    created = self._create(
                        origin,
                        model=model.strip(),
                        context_window=window,
                        specs=specs,
                        developer_instructions=developer_instructions,
                        base_instructions=base_instructions,
                        environment=env,
                    )
            except BaseException:
                with self._lock:
                    self._reserved -= 1
                if gate is not None:
                    gate.release()
                if claim and not claim.dispatched:
                    claim.release()
                raise
            finally:
                _reservation.reset(token)
            requested = {
                "model": model.strip(),
                "effort": norm_effort,
                "context_window": window,
                "tools": len(meta),
                "skipped_tools": skipped,
                "origin": origin,
                "base_instructions": bool(base_instructions),
            }
            if env.own_tools:
                requested.update(environment=env.mode, client_tools="not_registered", client_tools_offered=len(tools))
            session = WorkerSession(
                self,
                key=key,
                thread_id=created.thread_id,
                generation=generation,
                origin=origin,
                source_originator=created.source_originator,
                requested=requested,
                confirmed={
                    "strategy": created.strategy,
                    "billing_basis": BILLING_BASIS.get(created.strategy),
                    **({"config_path": created.config_path} if created.config_path else {}),
                    **(
                        {"fork_history": created.fork_history, "fork_inherited_turns": created.inherited_turns}
                        if created.fork_history
                        else {}
                    ),
                    **({"thread_effort": created.thread_effort} if created.thread_effort else {}),
                    **({"environment_config": created.environment_config} if created.environment_config else {}),
                },
                tool_meta=meta,
                fingerprint=fingerprint,
                strategy=created.strategy,
                isolation=created.isolation,
                archive_on_release=created.archive_on_release,
                developer_instructions=developer_instructions,
                subagents=created.subagents,
                environment=env,
            )
            session._starting_spare = _spare_for is not None
            if created.inherited_turns == 0:
                # Only a freshly verified empty fork has a known zero total.
                session._usage_baseline = {}
            now = _iso(self.clock())
            row = {
                "key_hash": khash,
                "thread_id": created.thread_id,
                "generation": generation,
                "origin": origin,
                "route": session.route,
                "strategy": created.strategy,
                "isolation": created.isolation,
                "billing_basis": BILLING_BASIS.get(created.strategy),
                "archive_on_release": created.archive_on_release,
                "source_originator": created.source_originator,
                "created_at": now,
                "last_used_at": now,
                "requested": dict(requested),
                "confirmed": dict(session.confirmed),
                "tools_fingerprint": fingerprint,
                "status": "idle",
                "owner": self.owner,
                "owner_pid": os.getpid(),
                "turns": 0,
            }
            if env.own_tools:
                row["environment"] = env.to_dict()
            if env.mode == "managed":
                row["provisioning_possible"] = False
                row.update(claim.receipt())
            try:
                if spare and spare[0].thread_id == created.thread_id:
                    with self.registry.lock:
                        rows = self.registry.load()
                        source = rows.get(spare[1]) or {}
                        if (
                            source.get("status") != "spare"
                            or source.get("owner") != self.owner
                            or source.get("thread_id") != created.thread_id
                            or rows.get(khash) != expected
                        ):
                            raise BridgeError("Spare binding changed.", code="busy")
                        del rows[spare[1]]
                        rows[khash] = row
                        self.registry.save(rows)
                else:

                    def commit(current):
                        if current != expected:
                            raise BridgeError("Worker binding changed.", code="busy")
                        return row

                    self.registry.update(khash, commit)
            except BaseException as exc:
                # Unregistered, the fork would be invisible to gc and its slot (and a managed container)
                # held forever: archive it, give the slot back, and fail typed.
                with self._lock:
                    self._reserved -= 1
                if isinstance(exc, ForkArchiving):
                    if claim:
                        claim.release()
                    raise
                if spare and spare[0].thread_id == created.thread_id:
                    # The registry still owns cleanup, even if the write outcome is uncertain.
                    raise RegistryUnavailableError("Could not commit the spare transfer.") from exc
                if startup and created.archive_on_release:
                    token = _reservation.set(claim)
                    try:
                        self._discard_unregistered(created.thread_id, env)
                        outcome = startup.archive
                    finally:
                        _reservation.reset(token)
                else:
                    outcome = self._archive_quietly(created.thread_id) if created.archive_on_release else "not_needed"
                if claim and outcome == "confirmed":
                    claim.release()
                _log.warning(
                    "worker registry write failed after creation (%s); remote archive %s",
                    type(exc).__name__,
                    outcome,
                )
                if isinstance(exc, (BridgeError, Timeout, OSError)):
                    raise RegistryUnavailableError(
                        f"The worker registry could not be written. Remote archive: {outcome}. Check cleanup.",
                        details={"remote_archive": outcome, "cause": getattr(exc, "code", type(exc).__name__)},
                    ) from exc
                raise
            finally:
                if gate is not None:
                    gate.release()
            with self._lock:
                self._reserved -= 1
                self._sessions[key] = session
            if _spare_for is None and origin == "fork" and created.isolation == "isolated" and not env.own_tools:
                self._schedule_refill(window, model.strip())
            return session

    def _row(self, khash: str) -> dict[str, Any] | None:
        with self.registry.lock:
            return self.registry.load().get(khash)

    # --- managed containers ---

    def container_holder(self, khash: str | None = None) -> str | None:
        """The key hash of a live managed worker (other than `khash`), or None."""
        with self.registry.lock:
            rows = self.registry.load()
        for h, row in rows.items():
            if h == khash:
                continue
            env = row.get("environment") if isinstance(row.get("environment"), dict) else {}
            if env.get("mode") == "managed" and row.get("status") in CONTAINER_HOLDING_STATES:
                return h
        return None

    def capture_session(self, key, binding):
        """Borrow the pinned fork for file reads without taking its lease or adding it to this pool."""
        with self._key_lock(key):
            khash = key_hash(key)
            row = self._row(khash)
            self._check_managed_binding(khash, row, binding)
            self._check_compute_owner(khash, row)
            session = self._session_from_row(key, row, {})
            session.capture_only = True
            return session

    def managed_resume_key(self, key, binding):
        """Exclude only the exact managed history this turn can adopt."""
        khash = key_hash(key)
        row = self._row(khash)
        self._check_managed_binding(khash, row, binding)
        if row.get("owner") != self.owner and self._owner_alive(row.get("owner")):
            raise BridgeError("Another session owns this worker. Call worker_list.", code="worker_lost")
        return khash

    def _check_managed_binding(self, khash, row, binding):
        self._check_binding(row, binding)
        if (
            binding.get("key_hash") != khash[:12]
            or not binding.get("thread_hash")
            or (row.get("environment") or {}).get("mode") != "managed"
            or row.get("origin") != "fork"
        ):
            raise BridgeError("Managed worker history is unavailable.", code="worker_lost")

    def _unbound_archive(self, khash):
        """Owner loss can precede publication of both the worker binding and the agent's fork refs."""
        slot = ContainerLock.compute(compute_root(self.home, self.asb))
        detail = reconcile_managed_fork(
            self.home, self.backend, self.asb, registry=self.registry, gate=self._managed_lock, workers={khash}
        )
        refs = [
            ref
            for ref, item in self.forks._load()["uncertain"].items()
            if (claim := item.get("reservation"))
            and claim["worker"] == khash
            and claim["compute_account"] == slot.dir.parent.name
            and item["state"] == "open"
        ]
        state = "not_needed"
        if refs:
            from .fork_ledger import combine

            state = combine(list(self.reconcile_forks(refs).values())) or "pending"
        held = slot.holder()
        if held and held.get("worker") == khash:
            return {
                "remote_archive": "pending",
                "reservation": "held",
                "reason": (detail or {}).get("reason", "reserved"),
                "uncertain_forks": refs,
            }
        return {"remote_archive": state, **({"uncertain_forks": refs} if refs else {})}

    def managed_slot_busy(self, khash: str | None = None) -> dict[str, Any] | None:
        """Admission preview. The atomic claim in acquire is authoritative."""
        with self.registry.lock:
            rows = self.registry.load()
        return managed_reservation_status(
            self.home, self.backend, self.asb, rows, khash, registry=self.registry, gate=self._managed_lock
        )

    def _check_compute_owner(self, khash, row):
        if not row or "compute_owner" not in row or row.get("compute_released"):
            return
        root = compute_root(self.home, self.asb)
        slot = ContainerLock.compute(root)
        if (
            row.get("compute_account") == root.name
            and row.get("status") == "archived"
            and slot.released(row["compute_owner"], khash)
        ):
            return
        held = slot.holder()
        if (
            row.get("compute_account") != root.name
            or not held
            or held.get("session") != row["compute_owner"]
            or held.get("worker") != khash
        ):
            raise BridgeError("Managed reservation changed.", code="cleanup_pending")

    def _finish_reservation(self, khash, row, state):
        """Leave the receipt retryable if deletion succeeded but unlock failed."""
        if not row or not row.get("compute_owner") or state not in ("stopped", "not_provisioned"):
            return state
        if row.get("compute_released"):
            return state
        root = compute_root(self.home, self.asb)
        if row.get("compute_account") != root.name:
            return "unverified"
        claim = _ForkReservation(ContainerLock.compute(root), khash, row["compute_owner"])

        def settle(current):
            if (
                _same_archive(current, row)
                and not current.get("compute_released")
                and (claim.slot.released(claim.owner, khash) or claim.release())
            ):
                current["compute_released"] = True
            return current

        saved = self.registry.update(khash, settle)
        if saved is None:
            return state  # The janitor returned the slot and forgot the row.
        return state if _same_archive(saved, row) and saved.get("compute_released") else "unverified"

    def post_provision(self, key: str) -> dict[str, Any] | None:
        """After a managed worker's first turn: the cloud worker config's bootstrap and start hook, as a
        safety net (cloud_worker_env.post_provision). None when the worker is not on that config."""
        from .cloud_worker_env import post_provision

        session = self.get(key)
        if session is None or session.environment.mode != "managed":
            return None
        setup = session.environment_config or {}
        if not self._bridge_setup(session.environment, setup):
            return {"state": "skipped", "reason": "base_config"}
        env_id = self._managed_target(session)
        if env_id is None:
            return {"state": "skipped", "reason": "not_provisioned"}
        return post_provision(self.asb, env_id)

    def _managed_gate(self, khash: str) -> FileLock:
        """Serialize local registry changes before taking the durable account fork slot."""
        gate = self._managed_lock
        try:
            gate.acquire(timeout=0)
        except Timeout as exc:
            raise CloudEnvBusyError(
                "Another managed fork is being created in this profile.",
                retry_after=CLOUD_ENV_BUSY_RETRY_S,
            ) from exc
        try:
            holder = self.container_holder(khash)
            busy = self.managed_slot_busy()
            if holder and not busy:
                holder = self.container_holder(khash)
            if not holder and busy:
                from .slot_holders import reservation_text

                raise CloudEnvBusyError(
                    "Managed slot unavailable. " + reservation_text(busy), retry_after=busy["retry_after_s"]
                )
        except BaseException:
            gate.release()
            raise
        if holder is not None:
            gate.release()
            from .slot_holders import reservation_text

            info = busy or {}
            raise CloudEnvBusyError(
                f"Container Dot worker {holder[:12]} holds the container fork slot for this workspace "
                "for the bridge host's OS user. Close it "
                f"(`dot_bridge dot-worker close {holder[:12]}` or worker_close) and retry in a few minutes: an "
                "archived worker's container frees its slot only after it stops. " + reservation_text(info),
                retry_after=CLOUD_ENV_BUSY_RETRY_S,
            )
        return gate

    def _managed_target(self, session: WorkerSession) -> str | None:
        from .env_access import managed_environment_id

        target = managed_environment_id(self.asb, self.backend, session.thread_id)
        if getattr(session, "capture_only", False):
            # A reader verifies the binding at both ends of the transfer. Only the owner sets stop targets.
            row = self._row(session.key_hash)
            self._check_managed_binding(session.key_hash, row, session.binding())
            self._check_compute_owner(session.key_hash, row)
            if not target or row.get("stop_environment_id", target) != target:
                raise BridgeError(
                    "The original workspace cannot be verified. Call worker_list.", code="environment_unverified"
                )
            return target
        if target:
            remember_target(session, target)
        return target

    def _container_env_id(self, session: WorkerSession, *, strict: bool = False) -> str | None:
        if session.environment.mode != "managed":
            return None
        try:
            if not strict:
                return self._managed_target(session)
            row = self._row(session.key_hash)
            if not row or row.get("thread_id") != session.thread_id or row.get("generation", 1) != session.generation:
                raise BridgeError("Managed worker changed before retirement.", code="worker_lost")
            if row.get("stop_environment_id"):
                return row["stop_environment_id"]
            from .env_access import managed_environment_id

            target = managed_environment_id(self.asb, self.backend, session.thread_id)
            if not target and row.get("provisioning_possible") is not False:
                raise BridgeError("Managed attachment unknown.", code="environment_unverified")
            return target
        except (BridgeError, OSError):
            if strict:
                raise
            return None

    def _container_after_archive(self, env_id: str | None, outcome: str, verify_s: float) -> str:
        """stopped | stopping | still_running | unverified | not_provisioned | not_archived."""
        if outcome != "confirmed":
            return "not_archived"
        if env_id is None:
            return "not_provisioned"
        if verify_s <= 0:
            return "stopping"
        return wait_stopped(EnvService(self.asb), env_id, timeout_s=verify_s)

    @staticmethod
    def _check_binding(row, binding):
        thread = (row or {}).get("thread_id")
        if (
            not thread
            or row.get("status") not in ACTIVE_STATES
            or row.get("generation") != binding.get("generation")
            or binding.get("thread_hash", short_hash(thread, 32)) != short_hash(thread, 32)
        ):
            raise BridgeError("Worker history is unavailable.", code="worker_lost")

    def _adopt(
        self,
        key: str,
        khash: str,
        origin: str,
        meta: dict[tuple[str, str | None], tuple[str, str | None, str]],
        fingerprint: str,
        binding: dict[str, Any] | None = None,
    ) -> WorkerSession | None:
        """Rebind a key whose previous owner process exited, keeping the thread and its history."""
        row = self._row(khash)
        if (
            row is None
            or row.get("status") not in ACTIVE_STATES
            or row.get("origin") != origin
            or not isinstance(row.get("thread_id"), str)
        ):
            return None
        self._reserve_slot(key)
        try:
            with self._lock, self.registry.lock:
                rows = self.registry.load()
                row = rows.get(khash)
                if binding is not None:
                    self._check_binding(row, binding)
                if row is None or row.get("status") not in ACTIVE_STATES or row.get("origin") != origin:
                    self._reserved -= 1
                    return None
                if row.get("owner") and row.get("owner") != self.owner and self._owner_alive(row.get("owner")):
                    raise WorkerElsewhere(row)
                self._check_compute_owner(khash, row)
                row.update(owner=self.owner, owner_pid=os.getpid())
                self.registry.save(rows)
        except BaseException:
            with self._lock:
                self._reserved -= 1
            raise
        session = self._session_from_row(key, row, meta if row.get("tools_fingerprint") == fingerprint else {})
        with self._lock:
            self._reserved -= 1
            self._sessions[key] = session
        return session

    def _session_from_row(
        self, key: str, row: dict[str, Any], meta: dict[tuple[str, str | None], tuple[str, str | None, str]]
    ) -> WorkerSession:
        origin = row.get("origin") if row.get("origin") in ORIGINS else "fork"
        shared = row.get("isolation") == "shared"
        session = WorkerSession(
            self,
            key=key,
            thread_id=row["thread_id"],
            generation=int(row.get("generation") or 1),
            origin=origin,
            source_originator=row.get("source_originator"),
            requested=dict(row.get("requested") or {}),
            confirmed=dict(row.get("confirmed") or {}),
            tool_meta=meta,
            fingerprint=row.get("tools_fingerprint") or "",
            strategy=str(row.get("strategy") or "fork"),
            isolation="shared" if shared else "isolated",
            # Never archive a shared Dot thread, whatever an older row says.
            archive_on_release=not shared and row.get("archive_on_release", True) is not False,
            environment=EnvironmentSpec.from_dict(row.get("environment")),
        )
        session.running_receipt = self._receipt_key(row)
        return session

    def _capture_held(self, khash, worker):
        """The atomic agent plan is the hold. It predates dispatch and survives both owners."""
        from . import rescue
        from .result_files import TurnArtifacts

        if (worker.get("environment") or {}).get("mode") != "managed":
            return False
        try:
            directory = self.root.parent / "agents"
            ref = worker.get("capture_record")
            if ref and not re.fullmatch("[0-9a-f]{64}", ref):
                return True
            # Pre-upgrade rows lack the direct reference. Match the full generation key.
            paths = [directory / f"{ref}.json"] if ref else directory.glob("*.json")
            for path in paths:
                if path.is_symlink():
                    return True
                row = json.loads(read_shared(path))
                if row.get("discard_outputs"):
                    continue
                if not row.get("captures"):
                    if ref:
                        return True
                    continue
                for member in row["helpers"]:
                    if key_hash(f"agent:{row['id']}:{member}") != khash:
                        continue
                    binding = row.get("workers", {}).get(member) or {}
                    if binding.get("generation", worker.get("generation")) != worker.get("generation"):
                        continue
                    if binding.get("thread_hash") and binding["thread_hash"] != short_hash(worker["thread_id"], 32):
                        continue
                    blobs = TurnArtifacts("", self.root.parent.parent)
                    turns = {str(t["turn"]): t for t in row["turns"]}
                    for key, plans in row["captures"].items():
                        plan = plans.get(member)
                        if not plan:
                            continue
                        turn = turns.get(key, {})
                        info = ((turn.get("settings") or {}).get("confirmed") or {}).get(member, {})
                        submissions = turn.get("submission_evidence") or row.get("submissions", {}).get(key, {})
                        evidence = submissions.get(member, {})
                        if (
                            evidence.get("state") in ("prepared", "rejected")
                            or turn.get("error_code") == "not_submitted"
                        ):
                            continue
                        if info.get("error_code") == "not_submitted":
                            continue
                        if plan.get("active") or turn.get("unresolved"):
                            return True
                        if not turn and not plan.get("files_terminal") and "images" not in plan:
                            return True
                        verified = blobs.verified(row["id"], int(key), plan)
                        abandoned = set(plan.get("abandoned", ())) & set(row.get("abandoned_outputs", ()))
                        missing = set(rescue.remaining(row, plan, member)) - abandoned
                        held = row.get("held_workspace", {})
                        if (
                            held.get("name") == member
                            and held["turn"] == key
                            and held.get("handoff") in row.get("inflight", {})
                            and not plan.get("capture_error")
                            and all(rescue.published(turn, plan, member, i) for i in verified.values())
                        ):
                            # Only a fresh, successful absence probe on this exact plan lets
                            # the batch move its slot to a previously unsent assignment.
                            for p, count in held["absence"].items():
                                attempt = plan["attempts"][p]
                                if (
                                    count > 0
                                    and attempt["tries"] == count
                                    and attempt["cause"] == "missing_in_workspace"
                                ):
                                    missing.discard(p)
                        if not plan["paths"] or missing or set(plan.get("items", ())) - verified.keys():
                            return True
                        images = [i for i in info.get("artifacts", []) if i.get("generated")]
                        if any(not blobs.available(row["id"], int(key), i) for i in images or plan.get("images", [])):
                            return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return True
        return False

    def _archive_protected(self, khash, row, rows):
        tid = row["thread_id"]
        return self._capture_held(khash, row) or any(
            key != khash
            and other.get("thread_id") == tid
            and (
                other.get("status") in (*ACTIVE_STATES, "spare")
                or self._owner_alive(other.get("owner"))
                or self._capture_held(key, other)
            )
            for key, other in rows.items()
        )

    def _thread_bound(self, tid, *, exclude=None):
        """Caller holds the pool lock while checking this process's bindings."""
        return any(s is not exclude and s.thread_id == tid for s in self._sessions.values()) or any(
            spare.thread_id == tid for spares in self._spares.values() for spare, _ in spares
        )

    def _thread_leased_elsewhere(self, tid):
        peers = self._peer_forks()
        leases = self._leased_threads(self.root)
        return peers is None or leases is None or tid in peers or tid in leases

    def _archive_claimed(self, key, snapshot, claim):
        """The persistent token excludes publishers while the archive RPC runs unlocked."""
        tid = snapshot["thread_id"]
        with self._lock, self.registry.lock:
            rows = self.registry.load()
            row = rows.get(key)
            if (
                not row
                or row.get("archive_claim") != claim
                or row.get("thread_id") != tid
                or row.get("generation") != snapshot.get("generation")
                or row.get("status") != "archiving"
                or row.get("owner") != self.owner
            ):
                return "kept"
            protected = self._thread_bound(tid) or self._archive_protected(key, row, rows)
            if protected or self._thread_leased_elsewhere(tid):
                row.pop("archive_claim")
                row.update({field: snapshot.get(field) for field in ("status", "owner", "owner_pid")})
                if "archive_claim" in snapshot:
                    row["archive_claim"] = snapshot["archive_claim"]
                self.registry.save(rows, undo_claim=claim)
                return "kept"
        if snapshot.get("status") == "archiving":
            # The previous collector may have died on either side of the RPC.
            try:
                reply = self.asb.read_thread(tid)
                detail = reply.get("thread", reply)
                ids = [obj[k] for obj in (reply, detail) for k in ("id", "threadId", "thread_id") if k in obj]
                if not ids or any(value != tid for value in ids):
                    return "unverified"
                archived = [
                    obj[k] for obj in (reply, detail) for k in ("isArchived", "is_archived", "archived") if k in obj
                ]
                if any(type(flag) is not bool for flag in archived) or (True in archived and False in archived):
                    return "unverified"
                if True in archived:
                    return "confirmed"
            except ThreadNotFoundError:
                return "confirmed"
            except (BridgeError, OSError, AttributeError):
                return "unverified"
        return self._archive_quietly(tid)

    def _archive_journal_receipt(self, ref, tid):
        key = key_hash("journal:" + ref)
        with self._lock, self.registry.lock, registry_publication(self.root, self.registry_directory):
            rows = self.registry.load()
            if (
                self._thread_bound(tid)
                or key in rows
                or any(r.get("thread_id") == tid for r in rows.values())
                or self._thread_leased_elsewhere(tid)
            ):
                return "kept"
            claim = secrets.token_hex(16)
            rows[key] = dict(
                thread_id=tid,
                origin="fork",
                status="archiving",
                archive_journal=ref,
                archive_claim=claim,
                owner=self.owner,
                owner_pid=os.getpid(),
                last_used_at=_iso(self.clock()),
            )
            self.registry.save(rows)
        outcome = self._archive_quietly(tid)
        if outcome == "confirmed":
            self.forks.record(ref, [tid], state="confirmed")
        self.registry.update(
            key,
            lambda row: (
                (None if outcome == "confirmed" else dict(row, owner=None, owner_pid=None))
                if row and row.get("archive_claim") == claim
                else row
            ),
        )
        return outcome

    def _forget_collected_compute(self, key, snapshot):
        def remove(row):
            if (
                row
                and row.get("status") == "archived"
                and row.get("thread_id") == snapshot.get("thread_id")
                and row.get("generation") == snapshot.get("generation")
                and (not row.get("compute_owner") or row.get("compute_released"))
            ):
                return None
            return row

        self.registry.update(key, remove)

    def _claim_archive(self, khash, snapshot, *, owned=False):
        """Exclude adoption or new admission before touching the worker or its tailnet."""
        with self.registry.lock, registry_publication(self.root, self.registry_directory):
            rows = self.registry.load()
            current = rows.get(khash)
            if not current or current != snapshot:
                return None
            if owned:
                if current.get("owner") != self.owner or current.get("status") == "archiving":
                    return None
            elif self._owner_alive(current.get("owner")):
                return None
            if self._archive_protected(khash, current, rows) or self._thread_leased_elsewhere(current["thread_id"]):
                return None
            claim = secrets.token_hex(16)
            current.update(status="archiving", owner=self.owner, owner_pid=os.getpid(), archive_claim=claim)
            self.registry.save(rows)
            return claim

    @staticmethod
    def _receipt_key(row):
        if row.get("uncertain_dispatch"):
            from . import replay

            locator = replay.verified_locator(row)
            if locator:
                return locator["receipt"]
        return row.get("running_receipt")

    def _running_receipt(self, key, thread):
        if not key:
            return False
        from . import replay

        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
            raise BridgeError("Invalid running turn reference. Check replay status.", code="invalid_binding")
        try:
            prior = replay.Receipt(
                self.home / ".dot_bridge" / "replay" / (key + ".json"), recover_missing=True, recover_damaged=True
            )
        except BridgeError as exc:
            if exc.code != "invalid_binding":
                raise
            return True
        if not prior.data:
            return True
        if prior.data.get("state") in ("active", "submitting") or prior.data.get("phase") == "expired":
            saved = prior.data.copy()
            if saved.get("phase") == "expired":
                saved["phase"] = saved.get("prior_phase")
            result = replay.lookup(self.asb, thread, saved)
            if result.outcome == "not_admitted" and not saved.get("turn_id") and not saved.get("submitted"):
                return False
            return result.status not in replay.TERMINAL_STATUSES
        return prior.data.get("state") not in ("complete", "refused", "frontier") and prior.data.get("phase") not in (
            "terminal",
            "not_admitted",
        )

    def _retire(
        self, session: WorkerSession, *, verify_container_s: float = 0.0, detached=None
    ) -> tuple[str, str | None]:
        """Archive (or release) a session. Returns (remote_archive, container); container is None for
        workers without a managed container."""
        if self._running_receipt(session.running_receipt, session.thread_id):
            raise BridgeError(
                "Earlier environment work still needs its worker. Check replay status.", code="cleanup_pending"
            )
        claim = None
        if session.environment.mode == "managed":
            worker = detached or self._row(session.key_hash)
            self._check_compute_owner(session.key_hash, worker)
            if detached is None:
                if (
                    not worker
                    or worker.get("thread_id") != session.thread_id
                    or worker.get("generation", 1) != session.generation
                ):
                    raise BridgeError("Managed generation changed. Call worker_list.", code="not_owner")
                claim = self._claim_archive(session.key_hash, worker, owned=True)
                if not claim:
                    raise BridgeError(
                        "Managed retirement lacks proof of delivery. Call worker_adopt.", code="cleanup_pending"
                    )
        if detached is not None:
            claim = self._claim_archive(session.key_hash, detached)
            if not claim:
                raise BridgeError("Worker ownership changed. Retry close.", code="not_owner")
        with self._lock:
            if self._sessions.get(session.key) is session:
                self._sessions.pop(session.key)
        lookup_failed = False
        try:
            env_id = self._container_env_id(session, strict=True)
        except (BridgeError, OSError):
            lookup_failed = True
            env_id = None
        if session.environment.mode == "managed":
            # An opt-in tailnet node leaves (and is verified gone) while the container still runs.
            from .tailnet_worker import leave_before_archive

            leave_before_archive(self, session.key_hash, env_id)
        if session.archive_on_release:
            outcome = (
                self._archive_claimed(session.key_hash, detached, claim)
                if detached is not None
                else self._archive_quietly(session.thread_id)
            )
            if outcome == "unverified":
                self.registry.update(
                    session.key_hash,
                    lambda r: dict(r, owner=None, owner_pid=None) if r and r.get("archive_claim") == claim else r,
                )
            if outcome in ("kept", "unverified"):
                raise BridgeError("Worker ownership changed before archive.", code="not_owner")
            status = "archived" if outcome == "confirmed" else "archive_failed"
        else:
            outcome, status = "not_needed", "released"
        container = (
            "unverified"
            if lookup_failed and outcome == "confirmed"
            else self._container_after_archive(env_id, outcome, verify_container_s)
            if session.environment.mode == "managed"
            else None
        )
        now = _iso(self.clock())

        def apply(row: dict[str, Any] | None) -> dict[str, Any] | None:
            if (
                row is None
                or row.get("thread_id") != session.thread_id
                or row.get("generation", 1) != session.generation
            ):
                return row
            if claim:
                if row.get("status") != "archiving" or row.get("archive_claim") != claim:
                    return row
                row.pop("archive_claim")
            _archive_result(row, status, self.clock())
            row.update(status=status, owner=None, owner_pid=None, last_used_at=now)
            if status == "archived":
                row["archived_at"] = now
            if container is not None:
                row["container"] = container
                if env_id and container in ("stopping", "still_running", "unverified", "not_archived"):
                    row["stop_environment_id"] = env_id
            return row

        saved = self.registry.update(session.key_hash, apply)
        if container:
            if (
                not saved
                or saved.get("thread_id") != session.thread_id
                or saved.get("generation", 1) != session.generation
                or saved.get("status") != status
            ):
                # The registry changed, but the outcome of this archive request stands.
                return outcome, "unverified"
            container = self._finish_reservation(session.key_hash, saved, container)
        return outcome, container

    # --- warm spares ---

    def _spare_total(self) -> int:
        return sum(len(lst) for lst in self._spares.values())

    def spare_status(self) -> dict[str, Any]:
        with self._lock:
            ready = {str(w or "default"): len(lst) for w, lst in self._spares.items() if lst}
        return {"target": self.spares_target, "ready": ready}

    def _pop_spare(self, window: int | None) -> tuple[Created, str] | None:
        with self._lock:
            lst = self._spares.get(window)
            return lst.pop(0) if lst else None

    def _return_spare(self, window: int | None, spare: tuple[Created, str]) -> None:
        with self._lock:
            if not self._closing and self._spare_total() < self.spares_target:
                self._spares.setdefault(window, []).insert(0, spare)
                return
        self._discard_spare(spare)

    def _discard_spare(self, spare: tuple[Created, str]) -> str:
        created, khash = spare
        outcome = self._archive_quietly(created.thread_id)
        final = "archived" if outcome == "confirmed" else "archive_failed"
        stamp = _iso(self.clock())

        def apply(row: dict[str, Any] | None) -> dict[str, Any] | None:
            if row is None or row.get("thread_id") != created.thread_id:
                return row
            _archive_result(row, final, self.clock())
            row.update(status=final, owner=None, owner_pid=None, archived_at=stamp)
            return row

        try:
            self.registry.update(khash, apply)
        except (BridgeError, Timeout, OSError):
            # The archive already happened or is recorded as failed for gc; the row heals on next write.
            pass
        return final

    def acquire_spare(
        self, key: str, *, primary: WorkerSession, deadline: float, cancel: threading.Event
    ) -> WorkerSession | None:
        """Consume one warm same-pool fork. Never evict, adopt, refill or create on a miss."""
        if (
            not re.fullmatch(r"gw1:hedge:[0-9a-f]{32}", key)
            or primary.pool is not self
            or primary.route != ROUTE_DOT_WORKER
            or primary.strategy not in ("fork", "fork_full")
            or primary.isolation != "isolated"
            or primary.environment.mode != "none"
            or primary.tool_meta
            or primary.requested.get("base_instructions")
            or primary.requested.get("skipped_tools")
            or cancel.is_set()
            or not time.monotonic() < deadline
        ):
            return None
        try:
            with _spare_budget(deadline, cancel):
                session = self.acquire(
                    key,
                    model=primary.requested["model"],
                    effort=primary.requested.get("effort"),
                    context_window=primary.requested.get("context_window"),
                    tools=[],
                    developer_instructions=primary.client_instructions,
                    fresh=True,
                    _spare_for=primary,
                )
        except BridgeError as exc:
            if exc.code in ("busy", "cancelled"):
                return None
            raise
        if cancel.is_set() or time.monotonic() >= deadline or self._closing:
            self.release(key, binding=session.binding())
            return None
        return session

    def _lease_spare(
        self, spare: tuple[Created, str], specs: list[dict[str, Any]], developer_instructions: str | None
    ) -> Created | None:
        """Re-check a spare and bind tools/instructions to it. None (spare archived) when it is unusable."""
        created, khash = spare
        with registry_publication(self.root, self.registry_directory):
            try:
                _check_fork_publication(self.registry_directory, {created.thread_id})
            except ForkArchiving:
                return None
        try:
            res = self.asb.read_thread(created.thread_id)
            if res.get("archived"):
                raise ThreadNotFoundError("spare archived")
            origin = "prewarm" if created.strategy == "prewarm_orbit" else "fork"
            subagents, path = self._bind(created.thread_id, specs, developer_instructions, origin=origin)
        except (AuthError, UpstreamForbidden, UsageLimitExceededError, PolicyRefusal):
            self._discard_spare(spare)
            raise
        except BridgeError:
            self._discard_spare(spare)
            return None
        return dataclasses.replace(created, subagents=subagents, tools_applied=True, config_path=path)

    def _schedule_refill(self, window: int | None, model: str) -> None:
        if self.spares_target <= 0:
            return
        with self._lock:
            if self._closing or self._refilling or self._spare_total() >= self.spares_target:
                return
            self._refilling.add(window)
            t = threading.Thread(target=self._refill, args=(window, model), name="worker-spare", daemon=True)
            self._refill_threads = [r for r in self._refill_threads if r.is_alive()] + [t]
        t.start()

    def _refill(self, window: int | None, model: str) -> None:
        try:
            while True:
                with self._lock:
                    # One target covers all context windows.
                    if self._closing or self._spare_total() >= self.spares_target:
                        return
                    self._reserved += 1
                try:
                    created = self._create(
                        "fork", model=model, context_window=window, specs=[], developer_instructions=None
                    )
                except Exception:
                    # Creation outcomes are already recorded per strategy; a failed refill waits for the next bind.
                    return
                finally:
                    with self._lock:
                        self._reserved -= 1
                if created.isolation == "shared":
                    return
                khash = key_hash("spare:" + secrets.token_hex(16))
                now = _iso(self.clock())
                row = {
                    "key_hash": khash,
                    "thread_id": created.thread_id,
                    "generation": 1,
                    "origin": "fork",
                    "route": ROUTE_DOT_WORKER,
                    "strategy": created.strategy,
                    "isolation": created.isolation,
                    "billing_basis": BILLING_BASIS.get(created.strategy),
                    "source_originator": created.source_originator,
                    "created_at": now,
                    "last_used_at": now,
                    "requested": {"context_window": window},
                    "confirmed": {},
                    "status": "spare",
                    "owner": self.owner,
                    "owner_pid": os.getpid(),
                    "turns": 0,
                }
                try:
                    self.registry.update(khash, lambda _old, row=row: row)
                except ForkArchiving:
                    return
                except (BridgeError, Timeout, OSError):
                    self._archive_quietly(created.thread_id)
                    return
                with self._lock:
                    if not self._closing and self._spare_total() < self.spares_target:
                        self._spares.setdefault(window, []).append((created, khash))
                        continue
                self._discard_spare((created, khash))
                return
        finally:
            with self._lock:
                self._refilling.discard(window)

    def get(self, key: str) -> WorkerSession | None:
        with self._lock:
            return self._sessions.get(key)

    def _recheck_stop(self, khash, row, timeout_s):
        """The container of a row whose archive is already confirmed. The janitor can check it at the same time."""
        self._check_compute_owner(khash, row)
        state = row["container"]
        if state in ("stopping", "still_running", "unverified"):
            env_id = row.get("stop_environment_id")
            if not env_id:
                try:
                    from .env_access import managed_environment_id

                    env_id = managed_environment_id(self.asb, self.backend, row["thread_id"])
                except (BridgeError, OSError):
                    env_id = None
            state = wait_stopped(EnvService(self.asb), env_id, timeout_s=timeout_s) if env_id else "unverified"

            def record(current):
                # A stop that the other check verified is final.
                if _same_archive(current, row) and current.get("container") not in ("stopped", "not_provisioned"):
                    current["container"] = state
                    if state == "stopped":
                        current.pop("stop_environment_id", None)
                    elif env_id:
                        current["stop_environment_id"] = env_id
                return current

            saved = self.registry.update(khash, record)
            if saved is None:
                # The janitor forgets a row only after it verified the stop and returned the slot.
                return {"remote_archive": "confirmed", "container": "stopped" if row.get("compute_owner") else state}
            if not _same_archive(saved, row):
                return {"remote_archive": "confirmed", "container": "unverified"}
            row, state = saved, saved["container"]
        state = self._finish_reservation(khash, row, state)
        return {"remote_archive": "confirmed", "container": state}

    def release(
        self, key: str, *, archive: bool = True, verify_container_s: float = 0.0, binding: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Archive (or detach) a key's worker. A managed worker's result carries `container`, verified
        stopped through ReadEnvironmentStatuses for up to `verify_container_s` seconds."""
        khash = key_hash(key)
        with self._key_lock(key):
            with self._lock:
                session = self._sessions.get(key)
            if binding and session is not None and not session.matches_binding(binding):
                raise BridgeError("Worker binding changed before close.", code="worker_lost")
            if session is not None and session._turn is not None and session.busy:
                session._turn.interrupt()
                session._turn.wait(timeout=15)
            detached = None
            if session is None:
                row = self._row(khash)
                if (
                    binding
                    and row
                    and (
                        row.get("generation") != binding.get("generation")
                        or (
                            binding.get("thread_hash")
                            and binding["thread_hash"] != short_hash(row.get("thread_id") or "", 32)
                        )
                    )
                ):
                    raise BridgeError("Worker binding changed before close.", code="worker_lost")
                if archive and row and row.get("status") == "archived" and row.get("container"):
                    return self._recheck_stop(khash, row, verify_container_s)
                if not row or row.get("status") in ("archived", "released") or not row.get("thread_id"):
                    return self._unbound_archive(khash)
                if self._owner_alive(row.get("owner")) and row.get("owner") != self.owner:
                    raise BridgeError("This worker key is held by another live process.", code="not_owner")
                if not archive:
                    return {"remote_archive": "not_needed"}
                detached = row
                session = self._session_from_row(key, row, {})
            if not archive:
                with self._lock:
                    self._sessions.pop(key, None)
                self._record(session, status="idle", detach=True)
                return {"remote_archive": "not_needed"}
            outcome, container = self._retire(session, verify_container_s=verify_container_s, detached=detached)
            out: dict[str, Any] = {"remote_archive": outcome}
            if container is not None:
                out["container"] = container
            return out

    def replace_refused(self, key: str, binding: dict[str, Any]) -> None:
        """Archive the worker of a refused turn and free its key for the next one. A failed archive never
        stops the next worker: the record moves to a key of its own, and the janitor repeats the archive."""
        try:
            outcome = self.release(key, binding=binding)["remote_archive"]
        except BridgeError as exc:
            outcome = exc.code
        if outcome in ("confirmed", "not_needed"):
            return
        with self._key_lock(key):
            moved = self.registry.move(key_hash(key), key_hash("refused:" + secrets.token_hex(16)))
        _log.warning("The fork of a refused turn is not archived yet (%s). Moved for the janitor: %s", outcome, moved)

    def _detach_idle(self, session, snapshot, threshold, *, dry_run):
        """Release an expired local binding without racing a turn start, key acquisition or capture."""
        key_lock = self._key_lock(session.key)
        if not key_lock.acquire(blocking=False):
            return None
        try:
            with self._lock, session._lock:
                if (
                    self._sessions.get(session.key) is not session
                    or self.monotonic() - session.last_used < threshold
                    or session._starting_spare
                    or session.key in self._preparing
                    or session.key in self.pending_outputs
                    or (session._turn and session._turn.status not in TERMINAL_TURN_STATES)
                ):
                    return None
                with nullcontext() if dry_run else self.registry.lock:
                    rows = self.registry.load(repair=False) if dry_run else self.registry.load()
                    if rows.get(session.key_hash) != snapshot or self._archive_protected(
                        session.key_hash, snapshot, rows
                    ):
                        return None
                    detached = dict(snapshot, owner=None, owner_pid=None)
                    if not dry_run:
                        rows[session.key_hash] = detached
                        self.registry.save(rows)
                        self._sessions.pop(session.key)
                    return detached
        finally:
            key_lock.release()

    def gc(
        self,
        *,
        older_than_s: float,
        managed_older_than_s: float | None = None,
        limit: int | None = None,
        dry_run: bool = False,
        open_older_than_s: float | None = None,
    ) -> dict[str, Any]:
        """Archive idle forks unused for `older_than_s` (managed: `managed_older_than_s`) whose owner is
        gone; retry failed archives. At most `limit` archive RPCs (the rest wait for the next pass).
        With `open_older_than_s`, a direct fork of an open agent record is kept that long instead.

        Ages come from stored UTC stamps. A stamp in the future (the clock stepped back, or another
        host's clock) never ages a row: it is kept and counted as `clock_skew`."""
        now = self.clock()
        if dry_run:
            rows = self.registry.load(repair=False)
            reconciliation = self._reconcile_rows(rows)
        else:
            with self.registry.lock:
                rows = self.registry.load()
        with self._lock:
            live = {s.key_hash: s for s in self._sessions.values()}
        out: dict[str, Any] = {"archived": 0, "failed": 0, "kept": 0, "released": 0}
        if dry_run:
            out.update(
                registry_reconciliation=reconciliation,
                dry_run=True,
                profile_root=str(self.home),
                would_archive=[],
                would_release=[],
                would_recheck=[],
            )
        budget = limit
        opened: set[str] | None = set()
        if open_older_than_s is not None:
            from .dots_workers import open_worker_keys

            opened = open_worker_keys(self.root.parent / "agents")
        for khash, row in rows.items():
            status = row.get("status")
            if status == "archived" and row.get("compute_owner") and not row.get("compute_released"):
                if budget is not None:
                    if budget <= 0:
                        out["deferred"] = out.get("deferred", 0) + 1
                        continue
                    budget -= 1
                if dry_run:
                    out["would_recheck"].append(khash[:12])
                    continue
                try:
                    state = self._recheck_stop(khash, row, 0)["container"]
                except BridgeError:
                    state = "unverified"
                if state in ("stopped", "not_provisioned"):
                    self._forget_collected_compute(khash, row)
                else:
                    out["containers_stopping"] = out.get("containers_stopping", 0) + 1
                continue
            if status not in ("idle", "active", "archive_failed", "lost", "spare", "archiving") or not row.get(
                "thread_id"
            ):
                continue
            if budget is not None and budget <= 0:
                out["deferred"] = out.get("deferred", 0) + 1
                continue
            last = _parse_iso(row.get("last_used_at")) or 0.0
            age = now - last
            managed = (row.get("environment") or {}).get("mode") == "managed"
            threshold = managed_older_than_s if managed and managed_older_than_s is not None else older_than_s
            if not managed and open_older_than_s is not None and (opened is None or khash in opened):
                threshold = max(threshold, open_older_than_s)
            owner_alive = self._owner_alive(row.get("owner")) and row.get("owner") != self.owner
            # A spare is useless to anyone but its owner, so a dead owner's spare is archived at once.
            orphan_spare = status == "spare" and not self._owner_alive(row.get("owner"))
            if status == "spare" and not orphan_spare:
                out["kept"] += 1
                continue
            if age < 0 and not orphan_spare:
                out["kept"] += 1
                out["clock_skew"] = out.get("clock_skew", 0) + 1
                continue
            if status == "archive_failed" and now < (_parse_iso(row.get("archive_retry_at")) or 0):
                out["retry_deferred"] = out.get("retry_deferred", 0) + 1
                continue
            if not orphan_spare and (
                owner_alive or (status not in ("archive_failed", "archiving") and age < threshold)
            ):
                out["kept"] += 1
                continue
            if self._running_receipt(self._receipt_key(row), row["thread_id"]):
                out["kept"] += 1
                continue
            session = live.get(khash)
            shared = row.get("isolation") == "shared" or row.get("archive_on_release") is False
            if not shared:
                with self._lock:
                    bound = self._thread_bound(row["thread_id"], exclude=session)
                if bound or self._thread_leased_elsewhere(row["thread_id"]):
                    out["kept"] += 1
                    continue
            if session:
                if status != "idle" or row.get("owner") != self.owner or row.get("origin") != "fork" or age < threshold:
                    out["kept"] += 1
                    continue
                row = self._detach_idle(session, row, threshold, dry_run=dry_run)
                if row is None:
                    out["kept"] += 1
                    continue
            # Adoption preserves the thread id. Recheck the entire snapshot and
            # claim the row under the same lock used by _adopt, before any RPC.
            if dry_run:
                if managed:
                    try:
                        self._check_compute_owner(khash, row)
                    except BridgeError:
                        out["kept"] += 1
                        continue
                if self._owner_alive(row.get("owner")) or self._archive_protected(khash, row, rows):
                    out["kept"] += 1
                    continue
                out["would_release" if shared else "would_archive"].append(
                    dict(
                        key=khash[:12],
                        thread=short_hash(row["thread_id"]),
                        status=status,
                        origin=row.get("origin"),
                        isolation=row.get("isolation"),
                        idle_s=int(age),
                        managed=managed,
                    )
                )
                if budget is not None:
                    budget -= 1
                continue
            if managed:
                if self._capture_held(khash, row):
                    out["kept"] += 1
                    continue
                # Capture the attachment before archive, even when the original
                # process died before a turn. Use the same receipt as explicit close.
                session = self._session_from_row("hash:" + khash, row, {})
                session.key_hash = khash
                try:
                    outcome, container = self._retire(session, detached=row)
                except BridgeError:
                    out["kept"] += 1
                    continue
                if budget is not None:
                    budget -= 1
                if outcome == "confirmed":
                    if container in ("not_provisioned", "stopped"):
                        self._forget_collected_compute(khash, row)
                    else:
                        out["containers_stopping"] = out.get("containers_stopping", 0) + 1
                out["archived" if outcome == "confirmed" else "failed"] += 1
                continue
            claim = self._claim_archive(khash, row)
            if not claim:
                out["kept"] += 1
                continue
            if budget is not None:
                budget -= 1
            outcome = "not_needed" if shared else self._archive_claimed(khash, row, claim)
            if outcome == "unverified":
                self.registry.update(
                    khash,
                    lambda r, claim=claim: (
                        dict(r, owner=None, owner_pid=None) if r and r.get("archive_claim") == claim else r
                    ),
                )
                out["kept"] += 1
                continue
            if outcome == "kept":
                out["kept"] += 1
                if budget is not None:
                    budget += 1
                continue
            stamp = _iso(self.clock())
            final = "released" if shared else "archived" if outcome == "confirmed" else "archive_failed"
            if final == "archived" and row.get("archive_journal"):
                self.forks.record(row["archive_journal"], [row["thread_id"]], state="confirmed")

            def apply(current, *, claim=claim, final=final, stamp=stamp):
                if current is None or current.get("archive_claim") != claim or current.get("status") != "archiving":
                    return current
                if final == "archived":
                    current["archived_at"] = stamp
                else:
                    current.pop("archive_claim")
                _archive_result(current, final, self.clock())
                current.update(status=final, owner=None, owner_pid=None)
                return current

            self.registry.update(khash, apply)
            out["released" if shared else "archived" if outcome == "confirmed" else "failed"] += 1
        attempts = self.forks.gc_attempts(now, manual=limit is None, recheck_interval=JANITOR_INTERVAL_S)
        refs = list(attempts)[:budget]
        if dry_run:
            out["would_reconcile"] = {ref: attempts[ref] for ref in refs}
        elif refs:
            out["uncertain_forks"] = {ref: self._settle_fork(ref, cleanup=True) for ref in refs}
        return out

    def list_registry(self, *, show_ids: bool = False) -> list[dict[str, Any]]:
        with self.registry.lock:
            rows = self.registry.load()
        out = []
        for khash, row in sorted(rows.items(), key=lambda kv: str(kv[1].get("created_at") or "")):
            tid = row.get("thread_id") or ""
            out.append(
                {
                    "key": khash if show_ids else khash[:12],
                    "thread": tid if show_ids else (short_hash(tid) if tid else None),
                    "generation": row.get("generation"),
                    "route": row.get("route"),
                    "strategy": row.get("strategy"),
                    "billing_basis": row.get("billing_basis"),
                    "isolation": row.get("isolation"),
                    "source_originator": row.get("source_originator"),
                    "status": row.get("status"),
                    **{k: row[k] for k in ("archive_retry_at", "archive_attempts") if k in row},
                    "owner_live": self._owner_alive(row.get("owner")),
                    "created_at": row.get("created_at"),
                    "last_used_at": row.get("last_used_at"),
                    "turns": row.get("turns", 0),
                    "environment": (row.get("environment") or {}).get("mode", "none"),
                    "container": row.get("container"),
                    **({"tailnet": _tailnet_view(row.get("tailnet"))} if row.get("tailnet") else {}),
                    "requested": {k: v for k, v in (row.get("requested") or {}).items() if k != "skipped_tools"},
                    "confirmed": {k: v for k, v in (row.get("confirmed") or {}).items() if k != "usage"},
                }
            )
        return out

    def resolve_key_hash(self, token: str) -> str:
        """Map a caller key, or a registry key-hash prefix of at least 8 characters, to a key hash."""
        with self.registry.lock:
            rows = self.registry.load()
        direct = key_hash(token)
        if direct in rows:
            return direct
        if len(token) >= 8 and all(c in "0123456789abcdef" for c in token):
            matches = [h for h in rows if h.startswith(token)]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ValidationError("Ambiguous worker key prefix.")
        raise BridgeError("Unknown worker key.", code="unknown_id")

    def release_hash(self, khash: str, *, verify_container_s: float = CONTAINER_STOP_WAIT_S) -> dict[str, Any]:
        """Archive a registry row by key hash (CLI `dot-worker close`); refuses rows of a live owner."""
        with self._lock:
            local = next((s for s in self._sessions.values() if s.key_hash == khash), None)
        if local is not None:
            return self.release(local.key, verify_container_s=verify_container_s)
        row = self._row(khash)
        if row and row.get("status") == "archived" and row.get("container"):
            return self._recheck_stop(khash, row, verify_container_s)
        if not row or row.get("status") in ("archived", "released") or not row.get("thread_id"):
            return self._unbound_archive(khash)
        session = self._session_from_row("hash:" + khash, row, {})
        session.key_hash = khash
        outcome, container = self._retire(session, verify_container_s=verify_container_s, detached=row)
        out: dict[str, Any] = {"remote_archive": outcome}
        if container is not None:
            out["container"] = container
        return out


@dataclass
class ProbeReport:
    ok: bool
    timings_ms: dict[str, int] = field(default_factory=dict)
    requested: dict[str, Any] = field(default_factory=dict)
    confirmed: dict[str, Any] = field(default_factory=dict)
    checks: dict[str, bool] = field(default_factory=dict)
    remote_archive: str = "not_needed"
    error_code: str | None = None
    error: str | None = None
    source_originator: str | None = None
    network_failure: dict | None = None

    def to_dict(self) -> dict[str, Any]:
        result = dataclasses.asdict(self)
        result.update(result.pop("network_failure") or {})
        return result


def probe_worker(
    pool: WorkerPool,
    *,
    model: str,
    effort: str | None,
    context_window: int | None,
    timeout: float = 180.0,
) -> ProbeReport:
    """Fork one worker, run one synthetic marker turn, verify server-side signals, archive."""
    marker = "PROBE-" + secrets.token_hex(4).upper()
    key = "probe:" + secrets.token_hex(8)
    report = ProbeReport(ok=False, requested={"model": model, "effort": effort, "context_window": context_window})
    handle = turn_started = None
    phase = "acquire"
    t0 = time.monotonic()
    try:
        session = pool.acquire(
            key,
            model=model,
            effort=effort,
            context_window=context_window,
            tools=[],
            developer_instructions="Connectivity probe. Answer exactly as instructed.",
            fresh=True,
        )
        report.source_originator = session.source_originator
        report.timings_ms["acquire"] = int((time.monotonic() - t0) * 1000)
        t1 = time.monotonic()
        # The marker is split so the prompt never contains it literally; only a real reply joins it.
        phase = "admission"
        turn_started = time.time()
        head, tail = marker[:9], marker[9:]
        handle = session.start_turn(
            f"Synthetic probe. Reply with only the concatenation of '{head}' and '{tail}', no spaces.",
            model=model,
            effort=effort,
        )
        report.timings_ms["admission"] = int((time.monotonic() - t1) * 1000)
        phase = "turn"
        for _ in handle.events(timeout=timeout):
            pass
        if handle.status not in TERMINAL_TURN_STATES:
            handle.interrupt()
            handle.wait(15)
        report.timings_ms["turn"] = int((time.monotonic() - t1) * 1000)
        report.confirmed = dict(session.confirmed)
        evidence = session.confirmed.get("effort_evidence")
        report.checks = {
            "completed": handle.status == TURN_COMPLETED,
            "marker": marker in "".join((handle.text or "").split()),
            # Unverified (no configurationUpdate and no baseline) is reported, not failed; a mismatch fails.
            "effort_not_contradicted": effort is None
            or evidence == "unverified"
            or session.confirmed.get("effort") == effort,
            "context_window_reported": bool(session.confirmed.get("context_window")),
            "not_rerouted": "rerouted_to" not in session.confirmed,
        }
        report.confirmed["effort_verified"] = evidence != "unverified" and session.confirmed.get("effort") == effort
        if handle.status != TURN_COMPLETED:
            report.error_code, report.error = handle.error_code, handle.error_message
            report.network_failure = network.failure(getattr(handle, "upstream_error", None), phase)
        report.ok = all(report.checks.values())
    except Exception as exc:
        if isinstance(exc, BridgeError):
            report.error_code, report.error = exc.code, str(exc)
        else:
            report.error_code, report.error = classify_turn_error(exc)
        if isinstance(exc, WorkerUnavailable):
            report.confirmed = {"reasons": exc.reasons}
        report.network_failure = network.failure(exc, phase)
    finally:
        if handle is not None or report.error_code == PolicyRefusal.code:
            try:
                from .analytics import AnalyticsLedger
                from .profiles import resolve_profile

                AnalyticsLedger(pool.home).record_turn(
                    profile=resolve_profile(codex_home=pool.home).name,
                    plane="worker",
                    probe=True,
                    status=handle.status if handle else "failed",
                    error_code=report.error_code,
                    model=model,
                    usage=handle.usage if handle else {},
                    turn_started=turn_started,
                )
            except Exception:
                _log.debug("Could not record the probe turn", exc_info=True)
        try:
            report.remote_archive = pool.release(key)["remote_archive"]
        except BridgeError as exc:
            report.remote_archive = "failed:" + exc.code
            if (
                report.error_code != PolicyRefusal.code
                and not report.network_failure
                and (fault := network.failure(exc, "release"))
            ):
                report.ok = False
                report.network_failure = fault
                report.error_code, report.error = exc.code, str(exc)
        report.timings_ms["total"] = int((time.monotonic() - t0) * 1000)
    return report


# A check with its fork, its turn and the archive of its worker. The turn gets the first number.
CHECK_TURN_S, CHECK_TIMEOUT_S = 30.0, 60.0
CHECK_QUEUE_S = 2.0


def recheck_model(pool: WorkerPool) -> dict[str, Any] | None:
    """Ask the service with one small turn whether it takes a refused model again. None when no check is due.

    Only a completed turn that ran on the model itself counts as a return. The default never changes, and a
    check that fails never fails the view that asked for it."""
    try:
        return _recheck_model(pool)
    except (BridgeError, OSError) as exc:
        _log.warning("The check of a refused model failed: %s", getattr(exc, "code", type(exc).__name__))
        return {"outcome": "unknown"}


def _recheck_model(pool: WorkerPool) -> dict[str, Any] | None:
    from . import model_health

    home = pool.home
    due = model_health.due_check(home)
    if due is None:
        return None
    limit = dot_limits.health(home)
    if dot_limits.blocked(limit) or limit.get("probe_due"):
        return {"model": due, "outcome": "postponed", "reason": dot_limits.WORKER}
    if not pool.fork_slot_free():
        return {"model": due, "outcome": "postponed", "reason": "fork_queue"}  # The work of the user goes first.
    model = model_health.claim_check(home)
    if model is None:
        return None  # Another process has it.
    end = time.monotonic() + CHECK_TIMEOUT_S
    # Another start can take the slot in this moment. The limits of a start also hold in the queue for a slot.
    startup = WorkerStartup(end, threading.Event(), lambda stage, attempt: None, queue_timeout_s=CHECK_QUEUE_S)
    with startup.activate(), request_deadline(end):
        report = probe_worker(pool, model=model, effort="low", context_window=None, timeout=CHECK_TURN_S)
    if report.error_code == "queue_timeout":
        model_health.note_check(home, model, None)
        return {"model": model, "outcome": "postponed", "reason": "fork_queue"}
    ran = report.confirmed.get("model")
    result = {"model": model, "outcome": "unknown"}
    if report.error_code == "model_unavailable":
        result["outcome"] = "refused"
    elif report.checks.get("completed") and ran == model:
        result["outcome"] = "taken"
    elif report.checks.get("completed"):
        result.update(outcome="rerouted", rerouted_to=ran)
    elif report.error_code in (dot_limits.WORKER, dot_limits.DAILY) and "turn" in report.timings_ms:
        # A refused model ended its turn with the model code also while the account was at its limit.
        # So this code points to a return. Only a completed turn proves one.
        result["outcome"] = "limit"
    if report.error_code and result["outcome"] != "refused":
        result["error_code"] = report.error_code
    model_health.note_check(home, model, result["outcome"])
    return result


# --- operator surfaces (CLI `dot-worker`, doctor) ---


def _tailnet_view(record: Any) -> dict[str, Any] | None:
    from .tailnet_worker import safe_view

    return safe_view(record)


def _status_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        counts[str(row.get("status"))] = counts.get(str(row.get("status")), 0) + 1
    return counts


def _agent_recovery(pool, keys):
    """Read only agent records visible to this CLI principal, using the MCP file decision."""
    from .agents import AgentTeam, worker_key

    if not keys or not getattr(pool, "home", None):
        return {}
    team = AgentTeam(pool.home, lambda: None)
    recovery = {}
    try:
        for row in team._rows():
            if row.get("discard_outputs") or row.get("abandoned_outputs"):
                continue
            if not row.get("captures") and (row.get("environment") or {}).get("mode") != "managed":
                continue
            view = None
            for member in row["helpers"]:
                if member in row.get("released_names", ()):
                    continue
                digest = key_hash(worker_key(row, member))
                if digest in keys:
                    if view is None:
                        view = team._capture_state(row)
                        team._project(row, view)
                    if view.get("suggested_action") or view.get("outputs_incomplete"):
                        recovery[digest] = view
        return recovery
    finally:
        team.close()


def workers_command(
    pool: WorkerPool,
    action: str,
    *,
    show_ids: bool = False,
    refresh: bool = False,
    model: str = "gpt-6.2-sol",
    effort: str | None = "low",
    context_window: int | None = None,
    older_than_s: float | None = None,
    dry_run: bool = False,
    key: str | None = None,
) -> dict[str, Any]:
    if action == "list":
        out: dict[str, Any] = {}
        try:
            out["sources"] = [s.to_dict(show_ids=show_ids) for s in pool.discover_sources(refresh=refresh)]
            out["scan"] = pool.last_scan or {"cached": True}
        except BridgeError as exc:
            out["sources_error"] = exc.code
            out.update(network.failure(exc, "discovery"))
        rows = pool.list_registry(show_ids=show_ids)
        managed = {pool.resolve_key_hash(item["key"]): item for item in rows if item.get("environment") == "managed"}
        for digest, view in _agent_recovery(pool, managed).items():
            managed[digest]["recovery"] = view
        out.update(
            registry=rows, counts=_status_counts(rows), strategies=pool.strategy_status(), spares=pool.spare_status()
        )
        out.update(dot_limits.worker_recovery(pool.home))
        if pool.registry.recovered:
            out["registry_recovered"] = list(pool.registry.recovered)
        if pool.last_janitor.get("archived") or pool.last_janitor.get("failed") or pool.last_janitor.get("error"):
            out["janitor"] = dict(pool.last_janitor)
        return out
    if action == "probe":
        return probe_worker(pool, model=model, effort=effort, context_window=context_window).to_dict()
    if action == "gc":
        receipt = pool.gc(
            older_than_s=JANITOR_IDLE_S if older_than_s is None else older_than_s,
            open_older_than_s=OPEN_WORKER_IDLE_S if older_than_s is None else None,
            managed_older_than_s=JANITOR_MANAGED_IDLE_S if older_than_s is None else older_than_s,
            dry_run=dry_run,
        )
        if not dry_run:
            receipt["registry_reconciliation"] = pool.startup_reconciliation
        return receipt
    if action == "close":
        if not key:
            raise ValidationError("A worker key or key-hash prefix is required.")
        digest = pool.resolve_key_hash(key)
        recovery = _agent_recovery(pool, {digest})
        if digest in recovery:
            return dict(recovery[digest], remote_archive="pending")
        return pool.release_hash(digest)
    raise ValidationError(f"Unknown workers action {action!r}.")


def doctor_section(pool: WorkerPool, *, probe: bool = False) -> tuple[dict[str, Any], list[str]]:
    """`doctor --live` worker_plane section and its advisories. Runs a live probe only when asked."""
    advisories: list[str] = []
    section: dict[str, Any] = {}
    try:
        sources = pool.discover_sources(refresh=True)
        section["source_count"] = len(sources)
        section["source_originators"] = sorted({s.originator for s in sources})
        section["scan"] = pool.last_scan
        if not sources and "prewarm_orbit" not in pool.strategies:
            advisories.append("No Dot worker source to fork. The room fallback cannot guarantee model or effort.")
    except BridgeError as exc:
        section["source_error"] = exc.code
        advisories.append(f"Dot worker sources unavailable ({exc.code}).")
    section["registry"] = _status_counts(pool.list_registry())
    if pool.registry.recovered:
        section["registry_recovered"] = list(pool.registry.recovered)
        advisories.append("The worker registry was damaged and restored from its last good backup.")
    if pool.last_scan.get("degraded"):
        advisories.append(
            "Dot worker source discovery is degraded ("
            + ", ".join(pool.last_scan.get("degraded_reasons") or [pool.last_scan.get("stale_reason") or "stale"])
            + ")."
        )
    section["strategies"] = pool.strategy_status()
    section["subagents"] = pool.subagents
    section["drift"] = read_drift(pool.root)
    if section["drift"]:
        advisories.append("ASB or room wire drift seen (unknown event or field names); see worker_plane.drift.")
    if checked := recheck_model(pool):
        section["model_check"] = checked
    if probe:
        report = probe_worker(pool, model="gpt-6.2-sol", effort="low", context_window=None).to_dict()
        section["probe"] = report
        if not report["ok"]:
            advisories.append(f"Dot worker probe failed ({report.get('error_code') or 'checks'}).")
    return section, advisories
