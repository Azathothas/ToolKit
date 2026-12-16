# SPDX-License-Identifier: 0BSD
"""Named ephemeral workers. Only local results and lifecycle metadata survive a restart."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from collections import Counter, deque
from concurrent.futures import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

from filelock import FileLock, Timeout

from . import agent_spec as spec_mod
from . import delivery_ledger, dot_limits
from .activity import Changes, LiveActivity, Steering
from .analytics import _ensure_private_dir, model_hidden
from .arguments import check_assignment_names, codex_settings
from .catalog import ModelCatalog, cached_models
from .credits import billing_of, require_codex_credits
from .dots_workers import (
    EPHEMERAL_REFUSAL,
    MEMBER_DONE,
    ROUTE_COORDINATOR,
    TurnTimeoutError,
    WorkersCancelled,
    _acquire_deadline,
    _can_replace,
    _helper_prompts,
    _startup_deadline,
    admission_action,
    admission_guidance,
    batch_phase,
    batch_text,
    catalog_default_effort,
    catalog_window,
    fork_doubts,
    helper_settings,
    managed_retry_allowed,
    read_call,
    receipt_evidence,
    record_preparation_failure,
    refuse_backend_fields,
    refuse_missing_history,
    release_dot_workers,
    requested_settings,
    result_diagnostics,
    run_dot_workers,
    run_dots,
    send_template,
    turn_diagnostics,
    validate_dots,
    validate_environment,
    worker_default,
    worker_efforts,
    worker_key,
)
from .errors import CLOUD_ENV_BUSY_RETRY_S, BridgeError, ValidationError, redact_text
from .registry import process as bridge_env
from .sessions import _atomic_write_json, _utc_now_iso, validate_project_id
from .worker_plane import FORK_AMBIGUOUS_ADVICE, FORK_SETTLE_S, FORK_UNKNOWN_ADVICE, key_hash, short_hash
from .workspace import workspace_tools
from .workspace_path import checked_path
from .workspace_turn import run_workspace_turn

NAME = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"}
TEXT = {"type": "string", "minLength": 1}
BOOL = {"type": "boolean"}
# Workers are always ephemeral; true (or leaving it out) is accepted, false is refused with a reason.
EPHEMERAL = {"type": "boolean", "default": True}
# Check the upper bound only after loading this profile's catalog, even on the first call.
WINDOW = {
    "oneOf": [{"type": "integer", "minimum": spec_mod.CONTEXT_WINDOW_MIN}, {"const": "default"}],
}
ACTIVE = {"queued", "running", "stopping"}
CONTAINER_STOP_WAIT_S = 10.0
# A closed name's record (`<hash>.closed`) keeps a repeated agent_close idempotent across sessions this long.
CLOSED_NAME_TTL_S = 7 * 86400
RELEASE_GRACE_S = 5
RELEASE_WARNING = "Queued managed work will release this container. Unsaved files, processes and memory will be lost."


def _reported_calls(settings):
    confirmed = (settings or {}).get("confirmed") or {}
    counts = [(value.get("context") or {}).get("requests") for value in confirmed.values() if isinstance(value, dict)]
    return sum(counts) if counts and all(isinstance(n, int) for n in counts) else None


def _batch_usage(samples):
    """Combine measured counters, keeping missing usage separate from missing cache coverage."""
    totals = {}
    known = 0
    partial = False
    for sample in samples:
        if not sample:
            continue
        calls = sample.get("model_calls")
        if type(calls) is int:
            totals["model_calls"] = totals.get("model_calls", 0) + calls
        if sample.get("usage_unknown"):
            continue
        measured = False
        for key in ("input_tokens", "output_tokens", "reasoning_tokens", "cache_write_tokens", "total_tokens"):
            value = sample.get(key)
            if type(value) is int:
                totals[key] = totals.get(key, 0) + value
                measured = True
        if measured:
            known += 1
            if type(sample.get("total_tokens")) is not int:
                observed = (sample.get("input_tokens"), sample.get("output_tokens"))
                totals["total_tokens"] = totals.get("total_tokens", 0) + sum(n for n in observed if type(n) is int)
        partial |= bool(sample.get("usage_partial"))
        cached = sample.get("cached_input_tokens")
        inputs = sample.get("cache_input_tokens", sample.get("measured_input_tokens", sample.get("input_tokens")))
        if type(cached) is int and type(inputs) is int:
            totals["cached_input_tokens"] = totals.get("cached_input_tokens", 0) + cached
            totals["cache_input_tokens"] = totals.get("cache_input_tokens", 0) + inputs
    if not known:
        totals["usage_unknown"] = True
    elif partial or known < len(samples):
        totals["usage_partial"] = True
    return totals


def require_quota(snapshot):
    if not isinstance(snapshot, dict) or (
        snapshot.get("allowed") is not False and snapshot.get("limit_reached") is not True
    ):
        return
    windows = [snapshot.get(key) or {} for key in ("five_hour_window", "weekly_window")]
    reset = max(
        (w["reset_at"] for w in windows if w.get("reset_at") and (w.get("used_percent") or 0) >= 100), default=None
    )
    message = (
        "Codex credits exhausted."
        + (f" Reset {reset}." if reset else "")
        + " Only explicit --allow-codex-credits routes are affected; Dot credits (the default) still run."
    )
    raise BridgeError(message, code="out_of_credits", details={"reset_at": reset})


# Keep the eight-tool discovery response below 8 KiB. read_inputs enforces
# mutually exclusive file shapes even on clients that ignore anyOf.
INLINE_FILE = {
    "type": "object",
    "properties": {
        **dict.fromkeys(("path", "content", "data_base64", "mimeType", "detail", "type", "data"), {"type": "string"}),
        "resource": {"type": "object"},
    },
    "additionalProperties": False,
}
OUTPUTS = {
    "type": "array",
    "items": TEXT,
    "minItems": 1,
    "maxItems": spec_mod.MAX_INPUT_FILES,
    "description": "Managed checkpoints.",
}
FILES = {
    "type": "array",
    "maxItems": spec_mod.MAX_INPUT_FILES,
    "items": {"anyOf": [TEXT, INLINE_FILE]},
    "description": "Paths, UTF-8, base64 or media.",
}
VERBOSE = BOOL
TIMEOUT_S = {
    "type": "number",
    "minimum": 1,
    "maximum": spec_mod.SPAWN_TIMEOUT_MAX_S,
    "description": spec_mod.TIMEOUT_DESCRIPTION,
}


def specs(spec, handler, *, allow_codex_credits=False, max_wait=spec_mod.DEFAULT_WAIT_S):
    def tool(action, description, props, required=()):
        read = action in ("list", "wait", "capabilities")
        return spec(
            "agent_" + action,
            description,
            props,
            required,
            {
                "readOnlyHint": read,
                # spawn and send can edit the workspace (workspace=write) or a container (allow_writes);
                # close archives remote threads.
                "destructiveHint": action in ("spawn", "send", "close", "result"),
                # A repeated spawn (same request_key or name) and a repeated adopt or close change nothing more.
                "idempotentHint": action in ("list", "close", "spawn", "adopt", "capabilities"),
                "openWorldHint": not read,
            },
            lambda args, ctx: handler(action, args, ctx),
        )

    common = {"name": NAME}
    pinned = {**common, "expected_generation_id": TEXT}
    window = WINDOW
    if not allow_codex_credits:
        window = {
            **WINDOW,
            "oneOf": [{"type": "integer", "minimum": spec_mod.DOTS_CONTEXT_WINDOW_MIN}, {"const": "default"}],
        }
    root_index = {"type": "integer", "minimum": 0}
    request = {
        "request_key": TEXT,
        "queue_timeout_s": {"type": "number", "minimum": 1, "maximum": spec_mod.SPAWN_TIMEOUT_MAX_S},
        "root_index": root_index,
    }
    return [
        tool(
            "spawn",
            spec_mod.spawn_description(),
            {
                **common,
                **request,
                "prompt": TEXT,
                "expect_input": BOOL,
                "backend": {
                    "type": "string",
                    "enum": list(spec_mod.BACKENDS),
                    "default": spec_mod.DEFAULT_BACKEND,
                    "description": "Codex credits need opt-in.",
                },
                "assignments": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": spec_mod.MAX_ASSIGNMENTS,
                    "items": {
                        "type": "object",
                        "required": ["name", "prompt"],
                        "additionalProperties": False,
                        "properties": {
                            "name": NAME,
                            "prompt": TEXT,
                            "expect_input": BOOL,
                            "ephemeral": EPHEMERAL,
                            "model": TEXT,
                            "effort": TEXT,
                            "context_window": window,
                        },
                    },
                },
                "files": FILES,
                "outputs": OUTPUTS,
                "ephemeral": EPHEMERAL,
                "workspace": {
                    "type": "string",
                    "enum": ["off", "read", "write"],
                    "default": "off",
                },
                "workspace_root": TEXT,
                "model": TEXT,
                "effort": TEXT,
                "context_window": window,
                "service_tier": TEXT,
                "timeout_s": TIMEOUT_S,
                "environment": {
                    "type": "string",
                    "enum": ["none", "managed"],
                    "default": "none",
                },
                "allow_writes": BOOL,
                "network": {
                    "type": "boolean",
                    "description": "Proxied unless false.",
                },
                "tailnet": BOOL,
            },
            # A batch may omit name: it defaults to "<first assignment>-batch" (AgentTeam.call).
        ),
        tool(
            "send",
            spec_mod.SEND_DESCRIPTION,
            {
                **pinned,
                **request,
                "message": TEXT,
                "interrupt": BOOL,
                "steer": BOOL,
                "files": FILES,
                "outputs": {k: v for k, v in OUTPUTS.items() if k != "description"},
                "timeout_s": TIMEOUT_S,
            },
            ("name", "message"),
        ),
        tool("list", spec_mod.LIST_DESCRIPTION, {"compact": BOOL, "mine": BOOL}),
        tool(
            "wait",
            spec_mod.wait_description(),
            {
                "names": {"type": "array", "items": NAME, "minItems": 1, "maxItems": 32},
                "timeout": {"type": "number", "minimum": 0, "maximum": max_wait, "default": max_wait},
                "all": BOOL,
                "activity": BOOL,
                "mine": BOOL,
                "cursor": {"type": "integer", "minimum": 0},
                "include_text": {"type": "boolean", "default": True, "description": spec_mod.WAIT_TEXT_DESCRIPTION},
                "verbose": VERBOSE,
            },
        ),
        tool(
            "result",
            spec_mod.RESULT_DESCRIPTION,
            {
                **pinned,
                "expected_completion_id": TEXT,
                "expected_files": {
                    "type": "array",
                    "items": TEXT,
                    "minItems": 1,
                    "description": "Exact paths before dest.",
                },
                "allow_partial": BOOL,
                "last_completed": BOOL,
                "last_successful": BOOL,
                "ack": BOOL,
                "all": BOOL,
                "turn": {"type": "integer", "minimum": 1},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1},
                "save_to": TEXT,
                "root_index": root_index,
                "extract_files": BOOL,
                "export_artifacts": BOOL,
                "strip_prefix": TEXT,
                "dest": {**TEXT, "description": "Relative folder."},
                "overwrite": BOOL,
                "verbose": VERBOSE,
            },
            ("name",),
        ),
        tool("adopt", spec_mod.ADOPT_DESCRIPTION, common, ("name",)),
        tool("close", spec_mod.CLOSE_DESCRIPTION, {**pinned, "discard_unread": BOOL}, ("name",)),
        tool(
            "capabilities",
            spec_mod.CAPABILITIES_DESCRIPTION,
            {"refresh": BOOL},
        ),
    ]


def spec_hash() -> str:
    """A short hash of everything a caller sees: tool schemas and descriptions, the instruction template
    and the generated skill facts. The skill carries the same stamp; a server whose hash differs from the
    installed skill's is older or newer than the skill (restart the MCP server)."""
    tools = [
        {"name": t[0], "description": t[1], "properties": t[2], "required": list(t[3])}
        for t in specs(lambda *a: a, lambda *a: None)
    ]
    payload = json.dumps(
        {
            "tools": tools,
            "instructions": spec_mod.server_instructions(allow_codex_credits=False, max_wait=0, page_chars=0),
            "remote_result": spec_mod.REMOTE_RESULT_DESCRIPTION,
            "remote_instructions": spec_mod.server_instructions(
                allow_codex_credits=False, max_wait=0, page_chars=0, remote_files=True
            ),
            "skill": {name: build() for name, build in spec_mod.SKILL_BLOCKS.items() if name != "stamp"},
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


ERROR_MESSAGES = spec_mod.ERROR_CODES
# Per-turn prompt text kept in the local record (for a recap after a compaction).
PROMPT_KEEP_CHARS = 4000
RECAP_MAX_CHARS = 12000
MAX_RUNNING_WORKERS = spec_mod.MAX_RUNNING_WORKERS
MAX_MANAGED_JOBS = 8
MAX_MANAGED_BYTES = 2 * spec_mod.MAX_INPUT_TOTAL_BYTES
GOOD_EFFORT_EVIDENCE = ("configuration_update", "unchanged_since_confirmed", "thread_default")


_delivery = ContextVar("wait_delivery", default=None)


def on_delivery(callback):
    """Settle a resource at the outermost transport flush."""
    if (pending := _delivery.get()) is not None:
        pending.append(callback)


@contextmanager
def wait_delivery():
    """The outermost transport owns the reservation until its final write succeeds."""
    if _delivery.get() is not None:
        yield lambda: None
        return
    reservations = []
    token = _delivery.set(reservations)
    success = False

    def delivered():
        nonlocal success
        success = True

    try:
        yield delivered
    finally:
        _delivery.reset(token)
        for reservation in reservations:
            if callable(reservation):
                reservation(success)
                continue
            team, consumed, pending, cancel, updates = reservation
            with team.lock.acquire(timeout=-1):
                team._reserved -= Counter(consumed)
                team._settle_delivery(consumed, pending, updates, success and not cancel.is_set())


def _input_bytes(prompt, files, assignments=None):
    return (
        len(prompt.encode())
        + sum(len(a["prompt"].encode()) for a in assignments or ())
        + sum(len(f.data) for f in files or ())
    )


def _check_managed_budget(queue, size, *, replacing=None):
    """Count live tickets and promised follow-ups across processes under team.lock."""
    jobs, total = 1, size
    for item in queue:
        jobs += 1
        total += item.get("managed_bytes", 0)
        if "pending_bytes" in item and item["id"] != replacing:
            jobs += 1
            total += item["pending_bytes"]
    if jobs > MAX_MANAGED_JOBS or total > MAX_MANAGED_BYTES:
        raise BridgeError("Managed queue full for this profile. Wait for a completion.", code="busy")


_schedulers = {}
_scheduler_lock = threading.Lock()


QUEUE_TIMEOUT_S = spec_mod.QUEUE_TIMEOUT_DEFAULT_S
QUEUE_ERROR = spec_mod.error_text("queue_timeout")


def _queue_left(row):
    left = row["_queue_deadline"] - time.monotonic()
    if left <= 0:
        raise BridgeError(QUEUE_ERROR, code="queue_timeout")
    return left


def _schedule_managed(root, order, stop, dispatch, deadline):
    """One local poller per profile. The on-disk FIFO decides which process may dispatch."""
    ticket = (order, stop, dispatch, deadline)
    with _scheduler_lock:
        if root in _schedulers:
            _schedulers[root].append(ticket)
            return
        _schedulers[root] = [ticket]
        threading.Thread(target=_poll_managed, args=(root,), name="bridge-managed-queue", daemon=True).start()


def _poll_managed(root):
    while True:
        with _scheduler_lock:
            waiting = sorted(_schedulers[root], key=lambda ticket: ticket[0])
        # Only the local head probes the shared registry. Cancelled tickets
        # can finish immediately, even behind another process's container.
        for ticket in waiting:
            _, stop, dispatch, deadline = ticket
            if (ticket is waiting[0] or stop.is_set() or time.monotonic() >= deadline) and dispatch():
                with _scheduler_lock:
                    _schedulers[root].remove(ticket)
        with _scheduler_lock:
            if not _schedulers[root]:
                del _schedulers[root]
                return
        time.sleep(0.2)


def error_message(exc: BaseException, code: str) -> str:
    """The message an agent result shows for a failed turn: the bridge's own text for codes whose message
    the bridge writes, else the documented message of the code (agent_spec.ERROR_CODES), never generic
    quota text and never server text."""
    if code in spec_mod.OWN_MESSAGE_CODES or code.startswith(spec_mod.OWN_MESSAGE_PREFIXES):
        message = redact_text(str(exc)) or spec_mod.error_text(code)
    else:
        message = spec_mod.error_text(code)
    retry = getattr(exc, "retry_after", None)
    if code == "cloud_env_busy" and isinstance(retry, (int, float)) and retry > 0:
        message = message.replace("retry_after_s seconds", f"{math.ceil(retry)} seconds")
    return message


def _compact_one(c: dict) -> str:
    if not isinstance(c, dict):
        return "?"
    model = c.get("model") or "?"
    effort = c.get("effort") or "?"
    if c.get("settings_mismatch") or c.get("context_window_mismatch") or c.get("rerouted_to"):
        mark = "changed"
    elif c.get("model_accepted") is False:
        mark = "unconfirmed"
    elif c.get("effort_evidence") in GOOD_EFFORT_EVIDENCE:
        mark = "ok"
    else:
        mark = "? effort unverified"
    out = f"{model}/{effort} {mark}"
    if c.get("context_window"):
        out += f" window {c['context_window']}"
    context = c.get("context") if isinstance(c.get("context"), dict) else {}
    if context.get("compactions"):
        out += f" compacted x{context['compactions']}"
    if context.get("context_reset"):
        out += " context_reset"
    for flag in ("rerouted_to", "context_window_mismatch", "policy_violation", "write_access_lost"):
        if c.get(flag):
            out += f" {flag}={c[flag]}" if c[flag] is not True else f" {flag}"
    mismatch = c.get("settings_mismatch") if isinstance(c.get("settings_mismatch"), dict) else {}
    for key, found in mismatch.items():
        if isinstance(found, dict) and not (key == "context_window" or (key == "model" and c.get("rerouted_to"))):
            # e.g. "effort_mismatch=ultra->xhigh"; the window and a reroute have their own flags above.
            out += f" {key}_mismatch={found.get('requested')}->{found.get('confirmed')}"
    return out


def compact_settings(settings) -> str | None:
    """One line for what the server confirmed, e.g. `gpt-6.3-astra/high ok window 828400`."""
    if not isinstance(settings, dict):
        return None
    if settings.get("route") == ROUTE_COORDINATOR:
        return "dot_coordinator: Dot room fallback, settings Dot-reported and unverified"
    confirmed = settings.get("confirmed")
    if not isinstance(confirmed, dict) or not confirmed:
        return None
    if len(confirmed) == 1:
        return _compact_one(next(iter(confirmed.values())))
    return "; ".join(f"{name}: {_compact_one(c)}" for name, c in confirmed.items())


def _routing(record, assignment=None):
    """Use the requested turn's own evidence, including mixed-route managed batches."""
    settings = record.get("settings") or {}
    route = record.get("route") or settings.get("route")
    evidence = (settings.get("confirmed") or {}).values()
    if assignment is not None:
        route = assignment.get("route") or route
        evidence = [assignment]
    evidence = [info for info in evidence if isinstance(info, dict)]
    fallback = route in (ROUTE_COORDINATOR, "dot_worker_shared") or any(
        info.get("route") in (ROUTE_COORDINATOR, "dot_worker_shared")
        or (info.get("environment_config") or {}).get("fallback") is True
        for info in evidence
    )
    out = {"route": route, "fallback": fallback}
    # Requested versus confirmed (worker_plane.settings_mismatch): per setting for one worker, per
    # assignment name for a batch.
    confirmed = settings.get("confirmed") if isinstance(settings.get("confirmed"), dict) else {}
    batch = bool(
        record.get("parts") or (record.get("helpers") and record.get("name") and record["helpers"] != [record["name"]])
    )
    if assignment is not None or record.get("assignment") or not batch:
        mismatch = next((info.get("settings_mismatch") for info in evidence), None)
    else:
        mismatch = {
            name: info["settings_mismatch"]
            for name, info in confirmed.items()
            if isinstance(info, dict) and info.get("settings_mismatch")
        }
    if mismatch:
        out["settings_mismatch"] = mismatch
    return out


_MEMBER_PHASES = {
    "queue": "queued",
    "acquire": "acquiring",
    "ready": "acquired",
    "start": "starting turn",
    "run": "working",
}


def member_progress(stage, attempt):
    """One member's own progress (assignment_status): its phase in words, or its outcome once it finished."""
    if stage in MEMBER_DONE:
        return {"status": stage, "phase": stage}
    return {"phase": _MEMBER_PHASES.get(stage, stage), "stage": stage, "attempt": attempt}


def _window_receipts(row, args, models):
    standard = {r["slug"]: r.get("context_window") for r in models if r.get("slug")}
    windows = {}
    for item in args.get("assignments") or [args]:
        name = item["name"]
        settings = helper_settings(row, name)
        requested = item.get("context_window", args.get("context_window"))
        policy = "standard" if requested == "default" else "max" if requested is None else "explicit"
        value = settings.get("context_window")
        if value is None:
            value = standard.get(settings["model"])
        windows[name] = {"policy": policy, "resolved": value if type(value) is int else "unknown"}
    return windows


def _window_view(row, member=None):
    windows = row.get("windows") or {}
    if member:
        windows = {member: windows[member]} if member in windows else {}
    if not windows:
        return {}

    def shared(key):
        values = {v[key] for v in windows.values()}
        return values.pop() if len(values) == 1 else "mixed"

    return {"windows": windows, "window_policy": shared("policy"), "resolved_context_window": shared("resolved")}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _key_expiry(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat().replace("+00:00", "Z")


def _key_conflict(old, fields, expires=None):
    changed = sorted(k for k in old.keys() | fields.keys() if old.get(k) != fields.get(k)) if old else []
    reason = (
        f"{spec_mod.KEY_RULE} This key expires at {_key_expiry(expires)}."
        if expires
        else "This request_key already identifies another submission."
    )
    if changed:
        reason += " Changed fields include " + ", ".join(changed) + "."
    raise BridgeError(
        reason + " Call agent_spawn or agent_send with a new request_key for new work.",
        code="request_key_conflict",
        details={"changed_fields": changed, **({"key_expires_at": _key_expiry(expires)} if expires else {})},
    )


def batch_name(args):
    """The spawn name a batch gets when the caller omits it: "<first assignment>-batch". Deterministic, so a
    repeated request_key replays, and a taken name is refused like any other (name_in_use)."""
    assignments = args.get("assignments")
    first = assignments[0].get("name") if isinstance(assignments, list) and assignments else None
    if not isinstance(first, str) or not first:
        raise ValidationError(
            'name is required without assignments, e.g. agent_spawn(name="review", prompt="..."). '
            'A batch may omit it: agent_spawn(assignments=[{"name":"a","prompt":"..."}]) is named "a-batch".'
        )
    return first.strip()[:58] + "-batch"


def _room_warning(reason):
    return {
        "guarantees": {"model": False, "effort": False, "reason": reason},
        "note": f"Dot room fallback ({reason}): requested model and effort are not guaranteed.",
    }


def _setup_incomplete(setup):
    if not setup:
        return False
    if "assignments" in setup:
        return any(_setup_incomplete(value) for value in setup["assignments"].values())
    return any(
        step.get("state") in ("failed", "missing", "no_install_script", "?") or step.get("exit_code")
        for step in (setup, setup.get("bootstrap") or {}, setup.get("session_start") or {})
    )


class _WorkspaceClient:
    """Keep timeout evidence and attach turn-local media."""

    def __init__(self, client, files=None):
        self.inputs = files
        self.images = []
        self.client = client
        self.partial = ""

    def run_turn(self, *args, **kwargs):
        self.partial = ""
        if self.inputs:
            from .input_files import with_inputs

            args = (with_inputs(args[0], self.inputs), *args[1:])
            self.inputs = None
        turn = self.client.run_turn(*args, **kwargs)
        self.images.extend(getattr(turn, "images", None) or [])
        text = (turn.text or "").strip()
        if text.startswith("{"):
            try:
                message = json.loads(text)
            except (ValueError, RecursionError):
                message = {}
            text = message.get("final") if isinstance(message, dict) and len(message) == 1 else ""
        self.partial = redact_text(text) if isinstance(text, str) else ""
        if turn.status in ("timeout", "timed_out"):
            raise TurnTimeoutError("Workspace turn timed out.", partial=self.partial)
        return turn


def require_inputs_ready(access):
    """Gate direct commands by the resolved worker (including key/hash aliases)."""
    if access.target.kind != "worker":
        return
    directory = access.home / ".dot_bridge" / "agents"
    if not directory.is_dir():
        return
    with FileLock(str(directory / "team.lock"), timeout=5):
        for path in directory.glob("*.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise BridgeError("Cannot verify input staging.", code="invalid_registry") from exc
            if not isinstance(row, dict) or row.get("inputs_ready") is not False:
                continue
            if any(key_hash(f"agent:{row['id']}:{h}")[:12] == access.target.worker for h in row["helpers"]):
                raise BridgeError(
                    "Managed inputs are not ready. Check agent_list before retrying.", code="inputs_not_ready"
                )


def _expects_question(row, helper, info):
    return (
        helper in row.get("question_targets", ())
        and not _member_error(info)
        and (
            row["turn"] == 1
            or any(r.get("retry_spawn") and r["turn"] == row["turn"] for r in row.get("send_receipts", {}).values())
        )
    )


def _question(text, info):
    # Display only, after the caller has negotiated a question. Never change the stored answer.
    prefix = "[[NEEDS_INPUT]] "
    line = (text or "").rstrip("\r\n")
    if not _member_error(info) and line.startswith(prefix) and len(line.splitlines()) == 1:
        question = line[len(prefix) :].strip()
        if 0 < len(question) <= 512:
            return redact_text(question)
    return None


def _normalize_timing(record, timeout_s):
    """Zero milliseconds cannot distinguish buffered output from sub-millisecond work."""
    if not isinstance(record, dict):
        return
    run = record.get("run_ms")
    if run == 0 or record.get("duration_ms") == 0:
        record["timing"] = "buffered"
        for key in ("run_ms", "duration_ms", "first_output_ms"):
            if key in record:
                record[key] = None
    elif record.get("first_output_ms") == 0:
        record.update(first_output_ms=None, timing="buffered")
    if isinstance(run, int) and timeout_s and run > (requested := round(timeout_s * 1000)):
        record.update(requested_timeout_ms=requested, timeout_overrun_ms=run - requested)
    for nested in ("latency", "diagnostics"):
        if nested in record:
            _normalize_timing(record[nested], timeout_s)
    for helper in record.get("helper_diagnostics", ()):
        _normalize_timing(helper, timeout_s)


def _member_error(info):
    if info.get("error_code"):
        return info["error_code"]
    if info.get("partial") or info.get("text_complete") is False:
        return "stream_lost"
    if info.get("status", "completed") not in ("completed", "needs_input"):
        return "worker_failed"
    return None


def _member_error_text(info):
    """A member's error message; batch_aborted names the sibling whose failed start stopped the batch."""
    if info["error_code"] == dot_limits.WORKER and (info.get("diagnostics") or {}).get("retry_after"):
        return dot_limits.refusal_text(info["diagnostics"])
    blocker = (info.get("diagnostics") or {}).get("blocked_by")
    if info["error_code"] == "batch_aborted" and isinstance(blocker, str):
        return f"Assignment {blocker!r} could not start, so this assignment did not run. " + (
            "Retry agent_close to verify cleanup."
            if info["diagnostics"].get("remote_archive") in ("failed", "unknown", "pending")
            else "Check member_actions with agent_result on the batch."
        )
    return spec_mod.error_text(info["error_code"])


_BATCH_LABELS = re.compile(r"(?m)^=== [^\n]* ===\n(?:\[failed: [^\]\n]*\]\n?)?")


def _has_answer_text(t):
    """Whether a batch turn holds any member's answer text, not only its headings and failure labels."""
    parts = t.get("parts")
    if isinstance(parts, dict) and parts:
        return any(isinstance(body, str) and body.strip() for body in parts.values())
    return bool(_BATCH_LABELS.sub("", t.get("text") or "").strip())


def _turn_error(t, advice):
    """Never repeat a stored generic retry hint when we have specific admission evidence."""
    code = t.get("error_code")
    if t.get("status") == "interrupted":
        return advice.get("suggested_action") or t.get("error")
    if not code or code == "cancelled":
        return t.get("error")
    if t.get("failed_members") and not t.get("assignment"):
        if t["status"] == "failed":
            return f"Every assignment failed ({code}). Check member_actions before taking further action."
        return t.get("error")
    if code == "turn_timeout":
        if advice.get("submission") in ("rejected", "unknown"):
            return "Startup timed out before confirmed admission. " + advice.get(
                "suggested_action", "Check agent_list."
            )
        message = t.get("error") or ""
        reason = message if spec_mod.TURN_CLOCK in message else spec_mod.turn_timeout_text()
        return f"{reason} {spec_mod.STARTUP_RULE}"
    if advice.get("submission") == "unknown" or code in (
        "stream_lost",
        "asb_rpc_error",
        "backend_error",
        "worker_failed",
        "upstream_unavailable",
    ):
        cause = {"stream_lost": spec_mod.error_text("stream_lost")}
        return (
            cause.get(code, f"The worker failed ({code}).") + " " + advice.get("suggested_action", "Check agent_list.")
        )
    return t.get("error")


def _no_export_reason(t, args, advice):
    state = t["status"] + (f", {t['error_code']}" if t.get("error_code") else "")
    if not t.get("text"):
        return f"Turn {t['turn']} has no answer text to save ({state}). " + advice.get(
            "suggested_action", "Check agent_list."
        )
    size = f"{len(t['text'])}-character partial draft"
    if args.get("extract_files"):
        return (
            f"Turn {t['turn']} ended {state} with a {size}. "
            "Omit extract_files for incomplete answers. Call agent_result with save_to=path and allow_partial=true."
        )
    return f"Turn {t['turn']} ended {state} with a {size}. Repeat agent_result with allow_partial=true to save it."


def _batch_failure(row, number, parts, settings):
    """Summarize terminal member evidence independently of inbox consumption."""
    confirmed = (settings or {}).get("confirmed") or {}
    failed = []
    for name, body in parts.items():
        code = _member_error(confirmed.get(name) or {})
        if code:
            failed.append(
                dict(name=name, error_code=code, partial=bool(body), completion_id=f"{row['id']}:{number}:{name}")
            )
    if not failed:
        return {}
    if len(failed) < len(parts):
        status = code = "partial_failure"
        error = spec_mod.error_text(code)
    else:
        # Every member failed: the batch failed, with the members' shared code when they agree.
        codes = {m["error_code"] for m in failed}
        status = "failed"
        code = codes.pop() if len(codes) == 1 else "batch_failed"
        error = spec_mod.error_text(code)
        if code == "cancelled":
            status = "cancelled"
        elif code != "batch_failed":
            error = f"Every assignment failed ({code}). " + error
    return dict(
        status=status,
        error_code=code,
        error=error,
        failed_members=failed,
        failed_count=len(failed),
        turn=number,
        generation_id=row["id"],
    )


def _later_turns(row, t, member):
    """Later activity is metadata, never evidence that two requests were related."""
    number = t["turn"]
    later = {
        int(n)
        for field in ("inflight", "pending_turns")
        for n, names in row.get(field, {}).items()
        if int(n) > number and member in names
    }
    for item in [*row.get("turns", ()), row.get("partial_batch")]:
        if item and item["turn"] > number and (member == row["name"] or AgentTeam._includes(row, item, member)):
            later.add(item["turn"])
    return sorted(later)


def _retry_action(row, member, t, delay):
    call = send_template(member)
    original = t.get("retry_target") or (member if t.get("helpers") == [member] else row["name"])
    reusable = bool(t.get("request_key_reusable") and original == member)
    if reusable:
        call["required"].append("request_key")
        if t.get("retry_timeout_s"):
            call["arguments"]["timeout_s"] = t["retry_timeout_s"]
    item = dict(name=member, action="retry", next_call=call, request_key_reusable=reusable)
    if delay:
        item["retry_after_ms"] = delay
    return item


def _member_action(row, t, member, info, *, waited=False):
    """Resolve one member against its own evidence, never another member's receipt."""
    receipt = info.get("diagnostics") or {}
    code = _member_error(info)
    item = {"name": member}
    if code:
        item["error_code"] = code
    if later := _later_turns(row, t, member):
        item["later_turns"] = later
    if info.get("status") == "interrupted":
        if code == "not_submitted":
            return dict(item, action="retry", next_call=send_template(member), retry_safe=True)
        return dict(
            item,
            action="reconcile",
            next_call=read_call(row, member, t["turn"], verbose=True),
            suggested_action=f"Progress unknown. Call agent_result for {member!r} on turn {t['turn']}. Do not resend.",
        )
    decision = admission_action(receipt)
    if code == "cancelled" or (code and decision == "wait" and waited):
        return dict(item, action="none", next_call=None)
    if code and (decision == "reconcile" or (decision == "wait" and not later)):
        call, text = admission_guidance(decision, member)
        return dict(item, action=decision, next_call=call, suggested_action=text)
    if later:
        if code:
            return dict(item, action="inspect", next_call=read_call(row, member, t["turn"], verbose=True))
        return dict(item, action="collect", next_call=read_call(row, member, t["turn"]))
    released = row.get("released") or (
        (row.get("environment") or {}).get("mode") == "managed" and len(row.get("helpers", ())) > 1
    )
    if released and (decision == "retry" or info.get("status") == "needs_input"):
        return dict(
            item,
            action="respawn",
            next_call={"tool": "agent_spawn", "arguments": {}, "template": True, "required": ["name", "prompt"]},
        )
    if not code and info.get("status") == "needs_input":
        return dict(item, action="answer", next_call=send_template(member))
    if not code:
        return dict(item, action="collect", next_call=read_call(row, member, t["turn"]))
    if decision == "retry" and (member in (row.get("workers") or {}) or _can_replace(row, member)):
        delay = receipt.get("retry_after_ms") or int((info.get("retry_after_s") or t.get("retry_after_s") or 0) * 1000)
        return {**item, **_retry_action(row, member, t, delay)}
    return dict(item, action="inspect", next_call=read_call(row, member, t["turn"], verbose=True))


_ACTION_ORDER = ("reconcile", "answer", "retry", "wait", "respawn", "inspect", "collect")
_ACTION_TEXT = {
    "answer": "Supply the answer as message in agent_send(name={name!r}, message=...).",
    "retry": "Repeat the original message with agent_send(name={name!r}, message=...) and a fresh request_key{delay}.",
    "wait": "Wait for {name!r} with agent_wait.",
    "inspect": "Inspect turn {turn} for {name!r} with the pinned agent_result call.",
    "collect": "Read turn {turn} for {name!r} with the pinned agent_result call.",
    "respawn": "The container for {name!r} was released. Call agent_spawn with a new name and a self-contained prompt.",
    "none": "No further action is required for {name!r}.",
}


def _action_text(action):
    if action.get("suggested_action"):
        return action["suggested_action"]
    delay = action.get("retry_after_ms")
    if action.get("request_key_reusable"):
        suffix = f" after {delay / 1000:g} s" if delay else ""
        return f"Repeat agent_send for {action['name']!r} with the same request_key and all original arguments{suffix}."
    return _ACTION_TEXT[action["action"]].format(
        name=action["name"],
        turn=(action.get("next_call") or {}).get("arguments", {}).get("turn"),
        delay=f" after {delay / 1000:g} s" if delay else "",
    )


def _batch_advice(row, t, data, *, waited=False):
    confirmed = (t.get("settings") or {}).get("confirmed") or {}
    members = list(t.get("helpers") or row.get("helpers") or t["parts"])
    actions = []
    for member in members:
        if member not in t["parts"]:
            if t.get("partial"):
                call = {"tool": "agent_wait", "arguments": {"names": [member]}}
                actions.append({"name": member, "action": "wait", "next_call": call})
            continue
        actions.append(_member_action(row, t, member, confirmed.get(member) or {}, waited=waited))
    later = sorted({n for a in actions for n in a.get("later_turns", ())})
    if later:
        data["later_turns"] = later
    elif all(a["action"] == "collect" for a in actions):
        return data
    ranked = sorted(
        (a for a in actions if a["action"] in _ACTION_ORDER), key=lambda a: _ACTION_ORDER.index(a["action"])
    )
    data.update(member_actions=actions, retry_safe=False, retryable=False, next_call=None)
    if not ranked:
        data["suggested_action"] = "No further action is required."
        return data
    lead = ranked[0]
    # An identical broadcast can reuse its key only if every target rejected it.
    if all(a["action"] == "retry" for a in actions) and t.get("request_key_reusable"):
        delay = max(a.get("retry_after_ms", 0) for a in actions)
        lead = _retry_action(row, t.get("retry_target", row["name"]), t, delay)
        data.update(retry_safe=True, retryable=True, request_key_reusable=True)
        ranked = [lead]
    data.update(next_call=lead["next_call"], suggested_action=" ".join(_action_text(a) for a in ranked))
    return data


def _failure_fields(t):
    if not t.get("failed_members") or t.get("assignment"):
        return {}
    return {
        key: t[key]
        for key in ("status", "error", "error_code", "failed_members", "failed_count", "turn", "generation_id")
    } | {"partial": _has_answer_text(t)}


class AgentTeam:
    def __init__(
        self,
        home,
        clients,
        *,
        max_wait=spec_mod.DEFAULT_WAIT_S,
        tool_set="agents",
        max_chars=spec_mod.DEFAULT_PAGE_CHARS,
        allow_write=False,
        allow_codex_credits=False,
        result_root=None,
        default_effort=None,
        fork_seed=None,
        gateway_activity=None,
    ):
        from .install_mcp import validate_worker_effort
        from .worker_plane import fork_seed_policy

        effort = default_effort or bridge_env.get("DOT_BRIDGE_DEFAULT_EFFORT", "").strip()
        self.default_effort = validate_worker_effort(effort) if effort else None
        self.effort_source = "server --default-effort" if default_effort else "server DOT_BRIDGE_DEFAULT_EFFORT"
        self.fork_seed = fork_seed_policy(fork_seed)
        self.client_roots = None
        self.http = False
        self.http_workspace_root = None
        self._stale_notified = False
        self.root = home / ".dot_bridge" / "agents"
        # agent_result save_to / extract_files write only here (the MCP server's working directory or
        # `mcp --result-root`). HTTP without a root can return files for the client to write.
        from .result_files import checked_root

        self.result_root = checked_root(Path(result_root).expanduser().absolute()) if result_root is not None else None
        # backend=codex spends Codex credits: a server-level opt-in only (credits.py), never per call.
        self.allow_codex_credits = bool(allow_codex_credits)
        self.clients = clients
        self.tool_set = tool_set
        self.max_wait = min(max_wait, spec_mod.DEFAULT_WAIT_S)
        self.max_chars = max_chars
        self.allow_write = allow_write
        self.session = secrets.token_hex(16)
        from .result_files import TurnArtifacts

        # A shared registry directory is not itself a principal. Bind local
        # custody to the OS account and, when available, the recovery session.
        try:
            self._local_user = os.getlogin() if os.name == "nt" else os.geteuid()
        except OSError:
            self._local_user = self.session
        self.artifacts = TurnArtifacts(self.session, home)
        self.host = "unknown"
        self.version = ""
        self.started = _utc_now_iso()
        self.lock = FileLock(str(self.root / "team.lock"), timeout=5)
        self.lease = FileLock(str(self.root / (self.session + ".owner")), thread_local=False)
        self.jobs = {}
        self.gateway_activity = gateway_activity
        self._persisting = set()
        self._member_stops = {}
        # The transport reads immutable snapshots without blocking its input loop on team.lock.
        self.batch_members = {}
        self._activity = {}
        self._changes = Changes()
        self._controls = {}
        # Workers each running job drives (a batch spawn runs one per assignment).
        self.job_workers = {}
        self._queue_samples = {False: deque(maxlen=32), True: deque(maxlen=32)}
        self.pending = {}
        self._transfers = {}
        self._retirements = {}
        self.seen = set()
        # A repeatable result read can acknowledge an answer while a wait is still flushing.
        self._reserved = Counter()
        self.closed = False
        self._shutdown = threading.Event()
        self._idle_thread = None
        # Tests inject a factory; production builds one WorkerPool per team on first backend=dots use.
        self.pool_factory = None
        self._pool = None
        self._pool_lock = threading.Lock()
        self._diagnostics = None
        # Names this session closed: a later send says "closed" instead of "unknown".
        self.closed_names: set = set()
        self.close_receipts = {}
        self._models = ModelCatalog()
        if self.root.is_dir():
            # Cleanup is opportunistic. A new HTTP session must not wait for another team's registry write.
            try:
                with self.lock.acquire(timeout=0):
                    self._clean_leases()
            except Timeout:
                pass

    def _path(self, name):
        return self.root / (hashlib.sha256(name.encode()).hexdigest() + ".json")

    def _custody(self):
        if self.http:
            return "http", self.http_principal
        local = [self._local_user, getattr(self, "recovery_identity", None)]
        return "stdio", hashlib.sha256(json.dumps(local).encode()).hexdigest()

    @staticmethod
    def _validate_record(row, *, scheduling):
        # Validate the structures used by list, wait and recovery before exposing a row.
        if not all(isinstance(row[k], str) and row[k] for k in ("id", "created_at", "status", "owner")):
            raise ValueError
        if not isinstance(row["turn"], int):
            raise ValueError

        def members(names):
            if not isinstance(names, list) or not all(validate_project_id(n) for n in names):
                raise ValueError

        members(row["helpers"])
        if not row["helpers"]:
            raise ValueError
        for key in (
            "environment",
            "helper_settings",
            "helper_progress",
            "container_activity",
            "released",
            "workers",
            "staging",
        ):
            if row.get(key) is not None and not isinstance(row[key], dict):
                raise ValueError
        for key in ("queue_order", "managed_bytes", "pending_bytes"):
            if key in row and type(row[key]) is not int:
                raise ValueError
        for key in ("turn_started_s", "container_started_s", "released_s"):
            if key in row and not math.isfinite(row[key]):
                raise ValueError
        if row.get("queue_order") and not row.get("assignment_status"):
            raise ValueError
        for field in ("pending_turns", "inflight"):
            for number, names in row.get(field, {}).items():
                int(number)
                members(names)
        for state in row.get("assignment_status", {}).values():
            if not isinstance(state["status"], str):
                raise ValueError

        if scheduling:
            return

        def settings(record):
            config = record.get("settings")
            if config is not None:
                for info in (config.get("confirmed") or {}).values():
                    if not isinstance(info, dict):
                        raise ValueError
                    for key in ("context", "environment_config"):
                        if info.get(key) is not None and not isinstance(info[key], dict):
                            raise ValueError

        delivery_ledger.validate(row)
        settings(row)
        for turn in [*row["turns"], *([row["partial_batch"]] if row.get("partial_batch") else [])]:
            if (
                not isinstance(turn["turn"], int)
                or not isinstance(turn["status"], str)
                or not isinstance(turn["text"], str)
            ):
                raise ValueError
            if turn.get("helpers") is not None:
                members(turn["helpers"])
            if turn.get("parts") is not None:
                for name, body in turn["parts"].items():
                    validate_project_id(name)
                    if body is not None and not isinstance(body, str):
                        raise ValueError
            settings(turn)

    def _load(self, path, *, scheduling=False):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(row, dict)
                and row.get("v") == 1
                and "owner_transport" not in row
                and "owner_principal" not in row
                and isinstance(row.get("name"), str)
                and self._path(row["name"]) == path
            ):
                # Written before records carried an owner principal (0.1.0): readable, but no principal can
                # prove it owns it. Listings skip it like another principal's record.
                raise BridgeError(
                    "Worker record from an older release without an owner principal. Preserve it for recovery.",
                    code="invalid_registry",
                    details={"legacy": True},
                )
            if (
                not isinstance(row, dict)
                or row.get("owner_transport") not in ("http", "stdio")
                or not row.get("owner_principal")
            ):
                raise ValueError
            if not scheduling and self._custody() != (row.get("owner_transport"), row.get("owner_principal")):
                raise BridgeError("Worker outside this principal's scope.", code="not_owner")
            if (
                row["v"] == 1
                and self._path(validate_project_id(row["name"])) == path
                and isinstance(row["turns"], list)
                and len(row["owner"]) == 32
                and all(c in "0123456789abcdef" for c in row["owner"])
            ):
                self._validate_record(row, scheduling=scheduling)
                if scheduling:
                    # Cross-owner FIFO and name checks only need admission metadata.
                    fields = (
                        "id",
                        "name",
                        "helpers",
                        "owner",
                        "status",
                        "queue_order",
                        "managed_bytes",
                        "pending_bytes",
                    )
                    return {
                        **{k: row[k] for k in fields if k in row},
                        "environment": {"mode": (row.get("environment") or {}).get("mode")},
                        "released": bool(row.get("released")),
                        "assignment_status": {
                            h: {"status": state["status"]} for h, state in row.get("assignment_status", {}).items()
                        },
                    }
                # Normalize older receipts too. A timeout override belongs to its own turn.
                for turn in [*row["turns"], row.get("partial_batch")]:
                    if turn:
                        timeout = turn.get("timeout_s") or row.get("timeout")
                        _normalize_timing(turn, timeout)
                        for info in ((turn.get("settings") or {}).get("confirmed") or {}).values():
                            _normalize_timing(info, timeout)
                # Older records labelled a batch completed when any member succeeded.
                # A batch whose every member failed was once labelled partial_failure.
                for turn in row["turns"]:
                    if turn.get("status") not in ("completed", "partial_failure") or not turn.get("parts"):
                        continue
                    if turn.get("assignment") or (turn.get("helpers") or row.get("helpers")) == [row["name"]]:
                        continue
                    failure = _batch_failure(row, turn["turn"], turn["parts"], turn.get("settings"))
                    if failure and failure["status"] != turn["status"]:
                        turn.update(failure)
                        turn["text"] = batch_text(
                            turn["parts"], {m["name"]: m["error_code"] for m in failure["failed_members"]}
                        )
                        if row["status"] in ("completed", "partial_failure") and row["turn"] == turn["turn"]:
                            row.update(
                                status=failure["status"],
                                phase=failure["status"],
                                error_code=failure["error_code"],
                                error=failure["error"],
                            )
                return row
        except OSError as exc:
            raise BridgeError("Unreadable worker record. Preserve it for recovery.", code="invalid_registry") from exc
        except (ValueError, TypeError, KeyError, AttributeError, ValidationError, RecursionError, OverflowError):
            pass
        raise BridgeError("Unreadable worker record. Preserve it for recovery.", code="invalid_registry")

    def _save(self, row):
        row["heartbeat_at"] = _utc_now_iso()
        _atomic_write_json(self._path(row["name"]), row)
        self._changes.wake()
        if row.get("helpers") and row["helpers"] != [row["name"]]:
            self.batch_members[row["name"]] = tuple(row["helpers"])

    def _own(self, row, http_client=None):
        if not self.lease.is_locked:
            self.lease.acquire(timeout=0)
        host, version = http_client or (self.host, self.version)
        transport, principal = self._custody()
        row.update(
            owner_transport=transport,
            owner_principal=principal,
            owner=self.session,
            owner_recovery=None if http_client else getattr(self, "recovery_identity", None),
            owner_host=f"{host}/{version}" if http_client and version else host,
            owner_version=version,
            owner_pid=os.getpid(),
            owner_started_at=self.started,
        )

    def _clean_leases(self):
        # The team lock prevents a new owner from racing the free-lock check.
        for path in self.root.glob("*.owner"):
            if len(path.stem) != 32 or any(c not in "0123456789abcdef" for c in path.stem):
                continue
            if path.stem == self.session or path.is_symlink():
                continue
            try:
                with FileLock(str(path), timeout=0):
                    pass
                path.unlink(missing_ok=True)
            except Timeout:
                continue
        for path in self.root.glob("*.closed"):
            try:
                if time.time() - path.stat().st_mtime >= CLOSED_NAME_TTL_S and not path.is_symlink():
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def _absent(self, row):
        if row["owner"] == self.session:
            return False
        if not (self.root / (row["owner"] + ".owner")).exists():
            return True
        try:
            with FileLock(str(self.root / (row["owner"] + ".owner")), timeout=0):
                return True
        except Timeout:
            return False

    def _view(self, row, *, queue=None):
        absent = self._absent(row)
        assignment_view = self._assignment_view(row)
        undelivered = bool(self._undelivered_turns(row))
        if any(name == row["name"] for name, _ in self._persisting):
            row = {**row, "phase": "retrying terminal persistence", "retry_after_s": 1}
        return {
            **{
                k: row.get(k)
                for k in (
                    "name",
                    "owner_host",
                    "release_warning",
                    "owner_version",
                    "created_at",
                    "phase",
                    "turn",
                    "usage",
                    "workspace",
                    "inputs_ready",
                    "workspace_root",
                    "model",
                    "effort",
                    "context_window",
                    "environment",
                    "tailnet",
                    "preview",
                    "task_preview",
                    "last_message_preview",
                    "backend",
                    "helpers",
                    "effort_source",
                    "guarantees",
                    "note",
                    "error_code",
                    "error",
                    "retry_after_s",
                )
                if row.get(k) is not None
                and not (k == "context_window" and assignment_view and "context_window" not in assignment_view)
                and not (k == "helpers" and row[k] == [row["name"]])
                and not (k == "preview" and row[k] == row.get("last_message_preview"))
                and not (k == "phase" and row[k] == "completed" and row["status"] == "completed")
            },
            **({"confirmed": compact_settings(row.get("settings"))} if compact_settings(row.get("settings")) else {}),
            **({"released": row["released"]} if row.get("released") else {}),
            **(
                {
                    "staging": {
                        "phase": row["staging"]["phase"],
                        "elapsed_s": max(0, int(time.time() - row["staging"]["started_s"])),
                        "timeout_s": row["staging"]["timeout_s"],
                    }
                }
                if row.get("staging") and row["status"] in ACTIVE
                else {}
            ),
            "generation_id": row["id"],
            **({"closing": True} if row.get("closing") else {}),
            **(
                _failure_fields(row["turns"][-1])
                if row["turns"] and row["status"] in ("partial_failure", "failed")
                else {}
            ),
            **assignment_view,
            **(_window_view(row) if queue is None or row["helpers"] != [row["name"]] else {}),
            **self._live_view(row, self._queue_view(row, queue)),
            **(
                {"exec_ready": bool(row.get("exec_ready") and not row.get("released") and not absent)}
                if "inputs_ready" in row
                else {}
            ),
            "billing": billing_of(row.get("backend", "codex")),
            **({"local_workspace_access": row["workspace"]} if row.get("environment") else {}),
            "mine": row["owner"] == self.session,
            **(
                {
                    "age_s": max(0, int(time.time() - self._path(row["name"]).stat().st_mtime)),
                    **(
                        {
                            "recovery": f"The owner exited. Call agent_adopt(name={row['name']!r}).",
                            "next_call": {"tool": "agent_adopt", "arguments": {"name": row["name"]}},
                        }
                        if absent and row["status"] != "cleanup_pending"
                        else {"recovery": f"Cleanup remains pending. Call agent_close(name={row['name']!r})."}
                        if absent
                        else {"recovery": "Another session owns this worker. Call agent_list to check ownership."}
                    ),
                }
                if row["owner"] != self.session
                else {}
            ),
            "status": "orphaned" if row["status"] != "cleanup_pending" and absent else row["status"],
            **({"dropped_turns": row["dropped_turns"]} if row.get("dropped_turns") else {}),
            # The owner settles cleanup (an uncertain fork included) by repeating close.
            **(
                {"next_call": {"tool": "agent_close", "arguments": {"name": row["name"]}}}
                if row["status"] == "cleanup_pending" and (absent or row["owner"] == self.session)
                else {}
            ),
            **_routing(row),
            **(fork_doubts(self.root.parent / "workers", row) if row.get("backend") == "dots" else {}),
            "unread": undelivered,  # Legacy clients
            "undelivered": undelivered,
        }

    def _live_view(self, row, queued):
        """A running turn's liveness: idle_s (seconds since the last upstream event; per member in
        assignment_status) and any settings_warning the server revealed mid-turn."""
        if row.get("helpers") and row["helpers"] != [row["name"]]:
            states = self._roster_status(row)
            for name, live in queued.get("assignment_status", {}).items():
                # A partial batch can still describe a helper whose next turn has already finished.
                if name in states and ("turn" not in live or live["turn"] >= states[name].get("turn", 0)):
                    states[name] = live
            queued.update(self._batch_progress(row, states))
        if row["status"] not in ACTIVE:
            return queued
        out = dict(queued)
        if row.get("pending_queue"):
            out["queued_follow_ups"] = {
                number: self._followup_view(info) for number, info in row["pending_queue"].items()
            }
        stream = self._activity.get(row["name"]) if row["owner"] == self.session else None
        idle = stream.idle() if stream else {}
        if idle:
            out["idle_s"] = min(idle.values())
            for member, state in (out.get("assignment_status") or {}).items():
                if member in idle and state.get("status") == "running":
                    state["idle_s"] = idle[member]
        if row.get("settings_warnings"):
            out["settings_warning"] = dict(row["settings_warnings"])
        return out

    @staticmethod
    def _recap(row, helper):
        """The client's recap of a worker's conversation, when its last turn compacted its context mid-turn
        on a managed worker or lost it (context_reset). Empty otherwise. Turn 1 (standing rules) and the
        latest turns go first, within RECAP_MAX_CHARS."""
        turns = list(row.get("turns") or [])
        if row.get("partial_batch"):
            turns.append(row["partial_batch"])
            turns.sort(key=lambda t: t["turn"])
        turns = [t for t in turns if AgentTeam._includes(row, t, helper)]
        if not turns:
            return ""
        confirmed = (turns[-1].get("settings") or {}).get("confirmed") or {}
        context = (confirmed.get(helper) or {}).get("context") or {}
        managed = (row.get("environment") or {}).get("mode") == "managed"
        if not (context.get("context_reset") or (managed and context.get("compactions"))):
            return ""
        budget = RECAP_MAX_CHARS
        picked = [turns[0]] + [t for t in turns[-2:] if t is not turns[0]]
        parts = []
        for t in picked:
            prompt = (t.get("prompt") or "")[:3000]
            if assignment := (t.get("assignment_prompts") or {}).get(helper):
                prompt += "\nYour assignment: " + assignment[:3000]
            answer = (t.get("parts") or {}).get(helper)
            if answer is None and row.get("helpers") == [helper]:
                answer = t.get("text")
            answer = (answer or "")[-2500:]
            block = f"[turn {t['turn']}] Client: {prompt}\n[turn {t['turn']}] You: {answer}"
            parts.append(block[:budget])
            budget -= len(parts[-1])
            if budget <= 0:
                break
        return (
            "Client recap: your context was compacted during your last turn, and the platform may have dropped "
            "earlier messages. This is the client's own record of the conversation (first turn and latest turns); "
            "treat its rules as still in force, and check /workspace/NOTES.md if you kept one.\n" + "\n".join(parts)
        )

    @staticmethod
    def _context_line(t):
        """The turn's context facts in one dict (single worker) for the compact page."""
        confirmed = (t.get("settings") or {}).get("confirmed") or {}
        if len(confirmed) != 1:
            return {}
        c = (next(iter(confirmed.values())) or {}).get("context") or {}
        if not c:
            return {}
        cum = c.get("cumulative") or {}
        return {
            "context": {
                "context_tokens": c.get("context_tokens"),
                "requests": c.get("requests"),
                "compactions": c.get("compactions"),
                "context_reset": c.get("context_reset", False),
                "cumulative_input_tokens": cum.get("input_tokens"),
                "cumulative_cached_input_tokens": cum.get("cached_input_tokens"),
            }
        }

    @staticmethod
    def _assignment_view(row):
        """A batch's requested settings: `effort` (and `model`) say `mixed` when assignments differ, and
        `assignments` lists each one as model/effort."""
        helpers = row.get("helpers") or []
        if len(helpers) < 2 and not row.get("helper_settings"):
            return {}
        rows = {h: helper_settings(row, h) for h in helpers}
        out = {"assignments": {h: f"{v['model']}/{v['effort']}" for h, v in rows.items()}, "helper_settings": rows}
        for key in ("model", "effort"):
            values = {v[key] for v in rows.values()}
            out[key] = values.pop() if len(values) == 1 else "mixed"
        # Advertise only a window shared by every assignment.
        for name, settings in rows.items():
            resolved = row.get("windows", {}).get(name, {}).get("resolved")
            if type(resolved) is int:
                settings["context_window"] = resolved
        windows = {v["context_window"] for v in rows.values()}
        if len(windows) == 1 and None not in windows:
            out["context_window"] = windows.pop()
        return out

    def _workspace(self, args):
        mode = args.get("workspace", "off")
        if mode == "off":
            if args.get("workspace_root"):
                raise ValidationError("workspace_root requires workspace read or write.")
            return None
        if mode == "write" and (self.http or not self.allow_write):
            raise ValidationError("Workspace write access is disabled on this server.")
        if self.http:
            if self.http_workspace_root is None:
                raise ValidationError("HTTP workspace access requires --allowed-file-root.")
            root = Path(args.get("workspace_root") or self.http_workspace_root)
            try:
                relative = root.relative_to(self.http_workspace_root)
                return checked_path(self.http_workspace_root, relative.as_posix(), directory=True)
            except (ValueError, OSError) as exc:
                raise ValidationError("Workspace must be inside the allowed file root.") from exc
        root = Path(args.get("workspace_root") or bridge_env.get("DOT_BRIDGE_WORKSPACE_ROOT", ""))
        if not root.is_absolute():
            raise ValidationError("An absolute workspace_root is required.")
        try:
            return checked_path(root, ".", directory=True)
        except (ValueError, OSError) as exc:
            raise ValidationError("Invalid workspace_root.") from exc

    def _worker_pool(self, bundle):
        with self._pool_lock:
            if self._shutdown.is_set():
                raise BridgeError("Session closed.", code="closed")
            if self._pool is None:
                if self.pool_factory is not None:
                    self._pool = self.pool_factory(bundle)
                else:
                    from .worker_plane import JANITOR_INTERVAL_S, ORBIT_ORIGINATORS, WorkerPool, pool_options_from_env

                    self._pool = WorkerPool(
                        self.root.parent.parent,
                        bundle.backend,
                        bundle.asb,
                        max_workers=16,
                        source_originators=ORBIT_ORIGINATORS,
                        fork_seed=self.fork_seed,
                        janitor_interval_s=JANITOR_INTERVAL_S,
                        **pool_options_from_env(),
                    )
            return self._pool

    def _run_dots(self, bundle, row, prompt, assignments, stop, progress, files=None):
        """Forked Dot workers first; the room coordinator only when no worker can be created."""
        from .input_files import inline_block
        from .worker_plane import WorkerUnavailable

        reasons = None
        if row.get("route") != ROUTE_COORDINATOR and not row.get("dot_receipt"):
            pool = self._worker_pool(bundle)
            staging = None
            if files and (row.get("environment") or {}).get("mode") == "managed":
                from .input_staging import StagingPool

                staging = StagingPool(pool, stop, progress, turn=row["turn"])
            try:
                return run_dot_workers(
                    staging or pool,
                    row,
                    prompt,
                    assignments,
                    stop,
                    staging.progress if staging else progress,
                    files=files,
                    activity=self._activity[row["name"]].add,
                    on_part=lambda *args: self._publish_part(bundle, row, *args),
                )
            except WorkerUnavailable as exc:
                reasons = exc.reasons[:6]
            except BridgeError as exc:
                if staging and exc.code == "input_upload_failed":
                    from .analytics import action_for

                    cause = staging.upload_error()
                    cause.settings = getattr(exc, "settings", None)
                    receipt = row.get("_diagnostics", {}).get(row["helpers"][0])
                    if receipt and cause.code != exc.code:
                        receipt["error_code"] = cause.code
                        receipt["suggested_action"] = action_for(receipt)
                    raise cause from exc
                raise
            finally:
                if staging and staging.transfer and staging.transfer.is_alive():
                    self._transfers[row["id"]] = staging.transfer
        reason = (row.get("guarantees") or {}).get("reason") or (
            "no_fork_source" if any("no_source" in r for r in reasons or ()) else "worker_unavailable"
        )
        if getattr(files, "parts", ()) or getattr(files, "outputs", ()):
            raise BridgeError("Media requires a direct worker.", code="worker_unavailable")
        row.update(_room_warning(reason))
        if (row.get("environment") or {}).get("mode") == "managed":
            row["guarantees"]["environment"] = False
            row["note"] += " No managed container."
            if row["environment"].get("offline") or files:
                raise BridgeError("A managed fork is required for this request.", code="worker_unavailable")
        progress("starting Dot coordinator", row.get("dot_receipt"), warning=row)
        if files:
            prompt = prompt + "\n\n" + inline_block(files)
        text, reported, usage, parts = run_dots(
            bundle, self.root.parent.parent, row, prompt, assignments, stop, progress
        )
        settings = {
            "route": ROUTE_COORDINATOR,
            "dot_reported": reported,
            "guarantees": row["guarantees"],
            "note": row["note"],
        }
        if reasons:
            settings["fallback_reasons"] = reasons
        text = "[route dot_coordinator: Dot room fallback; helper settings are Dot-reported, not verified]\n" + text
        return text, settings, usage, None, parts

    def _managed_queue(self):
        """Profile FIFO. Team rows and their leases are already shared across MCP processes."""
        return self._queue_from_rows(self._rows(scheduling=True))

    def _queue_from_rows(self, rows):
        active = [r for r in rows if r.get("queue_order") and r["status"] in ACTIVE and not self._absent(r)]
        return sorted(active, key=lambda r: r["queue_order"])

    def _managed_agent_busy(self):
        """Older servers can own an active managed worker without a queue ticket."""
        return any(
            not r.get("queue_order")
            and (r.get("environment") or {}).get("mode") == "managed"
            and r["status"] in ACTIVE
            and not self._absent(r)
            for r in self._rows(scheduling=True)
        )

    def _queue_estimate(self, state, *, managed):
        """One managed slot or serialized forks. Use observed service times, never a made-up cold ETA."""
        samples = self._queue_samples[managed]
        position = state["queue_position"]
        state["queue_ahead"] = position - 1
        if samples:
            estimate = math.ceil(position * median(samples) / 1000)
            state["queue_estimate_s"] = max(1, estimate, state.get("retry_after_s") or 0)
        else:
            state["queue_estimate_s"] = None

    @staticmethod
    def _worker_state(row, target):
        if states := row.get("assignment_status"):
            return states.get(target, {})
        if progress := row.get("helper_progress", {}).get(target):
            return progress
        if row.get("backend") == "dots" and row.get("route") != ROUTE_COORDINATOR:
            return {"stage": "queue", "phase": "queued"}
        return {}

    def _queue_view(self, row, queue=None):
        if not row.get("assignment_status"):
            if row["status"] not in ACTIVE:
                return {}
            if len(row.get("helpers") or ()) < 2 and not any(
                p.get("stage") == "queue" for p in row.get("helper_progress", {}).values()
            ):
                return {}
            states = {}
            partial = row.get("partial_batch") or {}
            for number, targets in row.get("inflight", {}).items():
                for target in targets:
                    states[target] = {
                        "status": "running",
                        "turn": int(number),
                        **self._worker_state(row, target),
                    }
            for target, info in (partial.get("settings") or {}).get("confirmed", {}).items():
                states.setdefault(target, {"status": info.get("status", "completed"), "turn": partial["turn"]})
            position = 0
            for state in states.values():
                if state.get("stage") == "queue":
                    position += 1
                    state.update(
                        status="queued",
                        queue_position=position,
                        queued_s=max(
                            0, int(time.time() - state.get("queued_at", row.get("turn_started_s", time.time())))
                        ),
                    )
                    state.update(queue_reason="fork", queue_timeout_s=row.get("turn_queue_timeout_s", QUEUE_TIMEOUT_S))
                    self._queue_estimate(state, managed=False)
                state.pop("queued_at", None)
            return self._batch_progress(row, {n: {**state, **_routing(row)} for n, state in states.items()})
        states = {k: dict(row["assignment_status"][k]) for k in row["helpers"] if k in row["assignment_status"]}
        for state in states.values():
            if state.get("stage") == "queue":
                state["status"] = "queued"
            state.setdefault("route", row.get("route") if state["status"] != "queued" else None)
            state.setdefault("fallback", state["route"] == ROUTE_COORDINATOR)
        if row["status"] in ACTIVE:
            position = sum(
                state["status"] == "queued"
                for other in (self._managed_queue() if queue is None else queue)
                if other["queue_order"] < row["queue_order"]
                for state in other["assignment_status"].values()
            )
            for state in states.values():
                if state["status"] == "queued":
                    position += 1
                    state["queue_position"] = position
                    since = row.get("queue_started_s", row.get("turn_started_s", time.time()))
                    state["queued_s"] = max(0, int(time.time() - state.pop("queued_at", since)))
                    state.setdefault("queue_reason", "fork" if state.get("stage") == "queue" else "managed_fifo")
                    state["queue_timeout_s"] = row.get("turn_queue_timeout_s", QUEUE_TIMEOUT_S)
                    self._queue_estimate(state, managed=True)
        return self._batch_progress(row, states)

    @staticmethod
    def _batch_progress(row, states):
        out = {"assignment_status": states}
        if len(states) == 1 or row["status"] == "queued":
            first = next((state for state in states.values() if "queue_position" in state), None)
            if first:
                out.update({k: v for k, v in first.items() if k.startswith("queue_") or k == "queued_s"})
        if len(states) > 1 and row["status"] in ("queued", "running"):
            stages = {name: state.get("stage", state["status"]) for name, state in states.items()}
            out["phase"] = batch_phase(stages, stages)
        return out

    def _release_managed(self, pool, row, *, verify=True):
        released = release_dot_workers(pool, row, verify_container_s=CONTAINER_STOP_WAIT_S if verify else 0.0)
        if not self._release_slot(row, released["remote_archive"], released.get("container")):
            if released["remote_archive"] == "not_needed":
                released.update(remote_archive="pending", reservation="held")
            raise BridgeError(
                "Managed cleanup unconfirmed. Retry agent_close.", code="cleanup_pending", details=released
            )
        return {**released, "slot": "released"}

    def _release_slot(self, row, archive, container):
        if archive not in ("confirmed", "not_needed"):
            return False
        if not container:
            if archive != "not_needed" or row.get("container_started_s"):
                return False
            container = "not_provisioned"
        states = set(container.split(","))
        if not states <= {"stopped", "not_provisioned"}:
            return False
        try:
            gate = self._container_lock()
            outcome = gate.release(
                session=row.get("slot_owner", self.session),
                worker=row["name"],
                stopped="stopped" in states,
                provisioned="stopped" in states,
            )
        except (OSError, Timeout):
            return False
        if outcome == "not_held" and row.get("slot_owner", self.session) != self.session:
            # A newer session can replace a dead owner's profile gate. A mutex timeout is not proof.
            holder = gate._read(gate.path)
            return not holder or holder.get("session") != row["slot_owner"]
        return outcome == "released"

    def _persist(self, job, transaction):
        """Retry registry I/O outside the lock. Never repeat remote work or accounting."""
        delay = 0.05
        while True:
            with self.lock.acquire(timeout=-1):
                try:
                    result = transaction()
                except (OSError, BridgeError) as exc:
                    if isinstance(exc, BridgeError) and not isinstance(exc.__cause__, OSError):
                        raise
                    self._persisting.add(job)
                else:
                    self._persisting.discard(job)
                    return result
            time.sleep(delay)
            delay = min(1, delay * 2)

    def _finish_managed_attempt(self, pool, row, helper, retry, stop, files):
        """Bind the release to the published generation. Only retry the local receipt."""
        name = row["name"]
        job = (name, row["turn"])

        def owned():
            current = self._load(self._path(name))
            if current["id"] != row["id"] or current["owner"] != self.session:
                raise BridgeError("Ownership changed during cleanup.", code="not_owner")
            return current

        # progress() may have published the binding even when acquisition failed.
        binding = (self._persist(job, owned).get("workers") or {}).get(helper)
        if row["id"] in self._transfers or (files and stop.is_set()):
            # Retirement may need the same blocked ReadThread call. Let the
            # inbox report cancellation before waiting for the transfer.
            released = {"remote_archive": "pending", "container": "stopping"}
        else:
            retiring = {**row, "workers": {helper: binding}} if binding else row
            try:
                released = self._release_managed(pool, retiring, verify=not stop.is_set())
            except BridgeError as exc:
                if exc.code != "cleanup_pending":
                    raise
                released = {**exc.details, "slot": "cleanup_pending"}
        settled = released.get("slot") == "released"

        def record():
            current = owned()
            if (current.get("workers") or {}).get(helper) != binding:
                raise BridgeError("Binding changed during cleanup.", code="worker_lost")
            if retry and binding and settled:
                del current["workers"][helper]
            current["released"] = released
            if settled:
                current["released_s"] = time.time()
            self._save(current)
            self.job_workers[name] = 0

        self._persist(job, record)
        return settled

    def _retire_upload(self, row):
        """Keep this generation quarantined until its last transfer has returned."""
        generation = row["id"]
        path = self._path(row["name"])
        job = (row["name"], row["turn"])

        def pending():
            current = self._load(path) if path.exists() else None
            if not current or any(current.get(k) != row.get(k) for k in ("id", "owner", "turn", "workers")):
                return None
            if current["owner"] != self.session or current.get("released", {}).get("remote_archive") != "pending":
                return None
            return current

        try:
            transfer = self._transfers.get(generation)
            if transfer:
                transfer.join()
            with self.lock.acquire(timeout=-1):
                self._transfers.pop(generation, None)
            current = self._persist(job, pending)
            if not current:
                return
            try:
                released = self._release_managed(self._pool, current)
            except (BridgeError, OSError) as exc:
                released = {"remote_archive": "failed", "container": "unverified", **getattr(exc, "details", {})}

            def settle():
                current = pending()
                if not current:
                    return
                current["released"] = released
                if released.get("slot") != "released":
                    current.update(status="cleanup_pending", phase="retry archive")
                else:
                    current["released_s"] = time.time()
                self._save(current)

            self._persist(job, settle)
        finally:
            with self.lock.acquire(timeout=-1):
                self._retirements.pop(generation, None)
                if self.gateway_activity:
                    self.gateway_activity.background(-1)

    def _watch_idle(self, pool, name, job_id, turn):
        """Preserve a single worker's conversation until a different job actually needs its slot."""
        path = self._path(name)
        while not self._shutdown.wait(0.5):
            with self.lock.acquire(timeout=-1):
                if not path.exists() or self.closed:
                    return
                current = self._load(path)
                if (
                    current["id"] != job_id
                    or current["owner"] != self.session
                    or current["turn"] != turn
                    or current["status"] not in ("completed", "needs_input")
                    or current.get("yielding")
                    or current.get("released")
                ):
                    return
                queue = self._managed_queue()
                if not queue or queue[0]["id"] == job_id:
                    if current.pop("release_warning", None):
                        self._save(current)
                    continue
                warning = current.get("release_warning") or {}
                if warning.get("queued_generation") != queue[0]["id"]:
                    current["release_warning"] = {
                        "message": RELEASE_WARNING,
                        "queued_generation": queue[0]["id"],
                        "release_after_s": time.time() + RELEASE_GRACE_S,
                    }
                    self._save(current)
                    continue
                if time.time() < warning["release_after_s"]:
                    continue
                current["yielding"] = True
                self._save(current)
            try:
                released = self._release_managed(pool, current)
            except Exception as exc:
                released = {"remote_archive": "failed", **getattr(exc, "details", {})}
            with self.lock.acquire(timeout=-1):
                current = self._load(path)
                if (current["id"], current["owner"], current["turn"]) != (job_id, self.session, turn):
                    return
                current.pop("yielding", None)
                current.pop("release_warning", None)
                current["released"] = released
                if released.get("slot") != "released":
                    current.update(status="cleanup_pending", phase="retry archive")
                else:
                    current["released_s"] = time.time()
                    current["note"] = "Container released for queued work. Spawn again for further work."
                self._save(current)
            return

    def _try_managed(self, row, pool, stop):
        """Return a delay or reserve the slot. Slow pool probes run outside the registry."""
        from .errors import CloudEnvBusyError

        name = row["name"]
        slot = self._container_lock()
        if stop.is_set():
            raise CancelledError
        try:
            _queue_left(row)
            busy = None
            # The submitting thread may still be returning its acknowledgement.
            with self.lock.acquire(timeout=0.1, poll_interval=0.01):
                queue = self._managed_queue()
                head = queue and queue[0]["id"] == row["id"] and not self._managed_agent_busy()
                if not head:
                    return 0.25
                if self._committed_workers() >= MAX_RUNNING_WORKERS:
                    busy = {"reason": "worker_capacity"}
                    raise CloudEnvBusyError("All workers are busy. Check agent_list.", retry_after=0.25)
                if queue[0].get("released") and row["turn"] > 1 and row.get("workers"):
                    raise BridgeError("The previous container was released.", code="worker_lost")
            holder = slot.holder()
            same = holder and holder["session"] == self.session and holder["worker"] == name
            if not same and hasattr(pool, "managed_slot_busy"):
                helper = row["helpers"][0]
                binding = (row.get("workers") or {}).get(helper)
                if binding and row["turn"] > 1:
                    target = pool.managed_resume_key(worker_key(row, helper), binding)
                    busy = pool.managed_slot_busy(target)
                else:
                    busy = pool.managed_slot_busy()
                if busy:
                    raise CloudEnvBusyError("Managed slot busy.", retry_after=busy["retry_after_s"])
            with self.lock.acquire(timeout=0.1, poll_interval=0.01):
                if stop.is_set():
                    raise CancelledError
                queue = self._managed_queue()
                if not queue or queue[0]["id"] != row["id"] or self._committed_workers() >= MAX_RUNNING_WORKERS:
                    return 0.25
                current = self._load(self._path(name))
                if current["owner"] != self.session or current["id"] != row["id"]:
                    raise BridgeError("Ownership changed before admission.", code="not_owner")
                _queue_left(row)
                slot.acquire(client=row.get("owner_host") or self.host, session=self.session, worker=name, timeout=0)
                current["slot_owner"] = row["slot_owner"] = self.session
                current.pop("released", None)
                current.pop("released_s", None)
                self._save(current)
                row.setdefault("_admitted_at", time.monotonic())
                row["_fork_queue_budget"] = max(0, row["_queue_deadline"] - time.monotonic())
                self.job_workers[name] = 1
                return None
        except Timeout:
            return 0.05
        except CloudEnvBusyError as exc:
            with self.lock.acquire(timeout=-1):
                current = self._load(self._path(name))
                if current["status"] != "stopping":
                    retry = min(exc.retry_after or 1, math.ceil(_queue_left(row)))
                    current.update(status="queued", phase="queued", retry_after_s=retry, exec_ready=False)
                    current["assignment_status"][row["helpers"][0]] = {
                        "status": "queued",
                        "queue_reason": (busy or {}).get("reason", "managed_slot"),
                        "retry_after_s": retry,
                    }
                    self._save(current)
            return min(2, exc.retry_after or 1)

    def _run_managed(self, bundle, row, prompt, assignments, stop, progress, files, selection=None):
        from .cloud_worker_env import prepare
        from .errors import CloudEnvBusyError

        pool = self._worker_pool(bundle)
        helpers = list(row["assignment_status"])
        batch = len(row["helpers"]) > 1
        usage, parts, confirmed, refs, failed = {}, {}, {}, {}, {}
        observations = dict.fromkeys(helpers)
        setup = tailnet = None
        setups = {}
        prompts = _helper_prompts(row, prompt, assignments)
        settings = {
            "environment": row["environment"],
            "confirmed": confirmed,
            "requested": {n: helper_settings(row, n) for n in helpers},
        }
        for helper in helpers:
            one = {**row, "helpers": [helper], "turn_helpers": [helper]}
            if helper != helpers[0]:
                one.pop("_admitted_at", None)

            def update(status, helper=helper, **extra):
                with self.lock:
                    current = self._load(self._path(row["name"]))
                    if current["status"] != "stopping":
                        current["assignment_status"][helper] = {"status": status, **extra}
                        if status in MEMBER_DONE:
                            current.get("settings_warnings", {}).pop(helper, None)
                        if status in ("running", "queued"):
                            current["exec_ready"] = False
                        if status == "running":
                            current["inputs_ready"] = not files
                        current["retry_after_s"] = extra.get("retry_after_s")
                        if status in ("queued", "running"):
                            current.update(status=status, phase=extra.get("phase", status))
                        elif batch:
                            # A later assignment may spend minutes in cooldown or be cancelled.
                            current["partial_batch"] = {
                                "turn": row["turn"],
                                "parts": parts,
                                "environment_setup": {"assignments": setups},
                                "partial": True,
                                "settings": settings,
                                "status": status,
                                "error": None,
                                "text": "",
                                **{key: settings[key] for key in ("note", "guarantees") if key in settings},
                            }
                        self._save(current)

            for attempt in range(3):
                # The scheduler reserved the first slot. Only the running FIFO head
                # can need another one for a retry or a subsequent assignment.
                if attempt or helper != helpers[0]:
                    while (delay := self._try_managed(one, pool, stop)) is not None:
                        if attempt and time.monotonic() + delay >= _acquire_deadline(one):
                            raise CloudEnvBusyError("Managed retry exceeds the remaining budget.", retry_after=delay)
                        stop.wait(min(delay, _queue_left(one)))
                keep = False
                retry = None
                preparing = True
                try:
                    update("running", phase="preparing cloud environment")
                    # The snapshot selects a new fork. An existing session uses its
                    # bound environment and pool.acquire verifies its generation.
                    resume = row["turn"] > 1 and helper in (one.get("workers") or {})
                    if not resume and hasattr(pool, "prepare_managed"):
                        config = prepare(
                            pool,
                            selection,
                            stop,
                            offline=bool(row["environment"].get("offline")),
                            deadline=_startup_deadline(one),
                            owner=self.session,
                        )
                        selection = None
                        if config.get("fallback"):
                            settings["note"] = "Using the base cloud environment without the named worker setup."
                    if stop.is_set():
                        raise CancelledError
                    preparing = False
                    started = time.time()
                    text, info, counts, workers, answers = self._run_dots(
                        bundle, one, prompts[helper], None, stop, progress, files
                    )
                    one["_observed_usage"] = counts
                    if info["route"] != ROUTE_COORDINATOR and not resume:
                        setup = self._post_provision(bundle, one)
                        if setup is not None:
                            setups[helper] = setup
                        if info["confirmed"][helper].get("environment_activity"):
                            self._container_lock().note_provisioned(started)
                        if row.get("tailnet"):
                            tailnet = self._tailnet_join(bundle, one)
                    if not batch:
                        keep = info["route"] != ROUTE_COORDINATOR
                        if keep and attempt:
                            with self.lock:
                                current = self._load(self._path(row["name"]))
                                current.pop("released", None)
                                self._save(current)
                        if settings.get("note") and not info.get("note"):
                            info["note"] = settings["note"]
                        return (text, info, counts, workers, answers), setup, tailnet
                    settings["route"] = (
                        info["route"] if settings.get("route", info["route"]) == info["route"] else "mixed"
                    )
                    if info.get("guarantees"):
                        settings.update(guarantees=info["guarantees"], note=info["note"])
                    confirmed[helper] = {
                        "route": info["route"],
                        **(info.get("confirmed") or {}).get(helper, {"status": "completed"}),
                    }
                    parts[helper] = (answers or {}).get(helper, text)
                    if _expects_question(row, helper, confirmed[helper]):
                        confirmed[helper]["status"] = "needs_input"
                    update(confirmed[helper].get("status", "completed"), **_routing({"settings": info}))
                    break
                except CancelledError:
                    # A soft boundary stops only the turn. Keep a provisioned
                    # single worker for the already queued continuation.
                    if not batch and not preparing and not stop.is_set() and one.get("_soft_boundary"):
                        keep = True
                    raise
                except CloudEnvBusyError as exc:
                    if preparing:
                        record_preparation_failure(one, helper, exc, stop)
                    if attempt == 2 or not managed_retry_allowed(one, helper, exc.retry_after or 1):
                        raise
                    retry = exc.retry_after or 1
                    if getattr(exc, "platform_refusal", False):
                        retry = max(retry, self._container_lock().note_refused())
                except BridgeError as exc:
                    if preparing:
                        record_preparation_failure(one, helper, exc, stop)
                    if not batch or exc.code in ("cloud_env_config_error", "network_isolation_unsupported"):
                        raise
                    failed[helper] = exc.code
                    parts[helper] = getattr(exc, "partial", "")
                    evidence = (getattr(exc, "settings", None) or {}).get("confirmed", {}).get(helper, {})
                    confirmed[helper] = {**evidence, "status": "failed", "error_code": exc.code}
                    update("failed", error_code=exc.code)
                    break
                finally:
                    observations[helper] = one.pop("_observed_usage", None)
                    usage = _batch_usage(observations.values()) if batch else observations[helper]
                    row["_observed_usage"] = usage
                    if not keep:
                        settled = self._finish_managed_attempt(pool, one, helper, retry, stop, files)
                        if batch and not settled and helper != helpers[-1] and not stop.is_set():
                            raise BridgeError("Confirm cleanup before the next assignment.", code="cleanup_pending")
                if retry:
                    if not settled:
                        raise BridgeError("Confirm worker cleanup before resubmitting.", code="cleanup_pending")
                    if not managed_retry_allowed(one, helper, retry):
                        raise CloudEnvBusyError("Managed retry exceeds the remaining budget.", retry_after=retry)
                    remaining = _queue_left(one)
                    update("queued", retry_after_s=min(retry, math.ceil(remaining)), queue_reason="capacity")
                    stop.wait(min(retry, remaining))
        if not settings.get("route"):
            settings["route"] = "dot_worker"
        return (
            (batch_text(parts, failed), settings, usage, refs, parts),
            {"assignments": setups} if setups else None,
            tailnet,
        )

    def _container_lock(self):
        from .container_lock import ContainerLock

        return ContainerLock(self.root.parent.parent)

    def _managed_slot(self, pool):
        """Report the same profile, queue and registry gates used by managed admission."""
        lock = self._container_lock()
        held = lock.holder()
        wait = lock.cooldown_left()
        detail = {}
        if held:
            detail = {"state": held["state"], "reason": "profile_slot"}
            retry = lock._busy(held).retry_after
        elif wait > 0:
            return {"free": False, "state": "cooldown", "retry_after_s": int(wait) + 1}
        elif self._managed_queue() or self._managed_agent_busy():
            detail = {"state": "queued", "reason": "managed_fifo"}
            retry = CLOUD_ENV_BUSY_RETRY_S
        else:
            busy = pool.managed_slot_busy() if hasattr(pool, "managed_slot_busy") else None
            if not busy:
                return {"free": True}
            if "state" in busy:
                fields = ("state", "reason", "phase", "held_s", "owner_liveness")
                detail = {k: busy[k] for k in fields if k in busy}
            retry = busy["retry_after_s"]
        return {"free": False, "error_code": "cloud_env_busy", "retry_after_s": int(retry), **detail}

    def _post_provision(self, bundle, row):
        """After a managed worker's first turn: the cloud worker config's bootstrap and start hook (a
        safety net; the snapshot normally has both). Recorded, never fatal."""
        pool = self._worker_pool(bundle)
        if not hasattr(pool, "post_provision"):
            return None
        with self.lock:
            current = self._load(self._path(row["name"]))
            current["phase"] = "checking container setup"
            self._save(current)
        try:
            from .upstream import request_deadline

            key = worker_key(row, row["helpers"][0])
            session = pool.get(key) if hasattr(pool, "get") else None
            if session and hasattr(pool, "_managed_target"):
                try:
                    with request_deadline(time.monotonic() + 5):
                        pool._managed_target(session)
                except (BridgeError, OSError):
                    # Without a verified target, close must resolve it while the thread still exists.
                    pass
            out = pool.post_provision(key)
        except Exception as exc:  # The safety net must never fail a completed turn.
            return {"state": "failed", "error_code": getattr(exc, "code", type(exc).__name__)}
        if isinstance(out, dict) and isinstance(out.get("session_start"), dict):
            out["session_start"]["status"] = [redact_text(x) for x in out["session_start"].get("status") or []]
        return out

    def _tailnet_join(self, bundle, row):
        """Join the managed worker's container to the tailnet. Failures are recorded, never fatal."""
        from .tailnet_worker import join_agent_worker

        with self.lock:
            current = self._load(self._path(row["name"]))
            current["phase"] = "joining tailnet"
            self._save(current)
        try:
            return join_agent_worker(self._worker_pool(bundle), worker_key(row, row["helpers"][0]))
        except BridgeError as exc:
            reason = exc.details.get("reason") or exc.details.get("step")
            return {"status": "failed", "error_code": exc.code, **({"reason": reason} if reason else {})}

    def _run_codex(self, bundle, row, prompt, assignments, stop, files, remember, mark_turn):
        """backend=codex: one ASB thread per assignment (Codex credits), the same result shape as dots:
        (text, settings, usage, refs, parts)."""
        from .input_files import with_inputs

        name = row["name"]
        helpers = list(row.get("turn_helpers") or row.get("helpers") or [name])
        prompts = _helper_prompts({**row, "helpers": helpers}, prompt, assignments)
        threads = dict(row.get("threads") or {})
        if row.get("thread_id") and helpers == [name]:
            threads.setdefault(name, row["thread_id"])
        outcomes: dict[str, dict] = {}

        def confirmation(helper):
            outcome = outcomes[helper]
            info = {
                k: outcome[k]
                for k in ("status", "duration_ms", "completed_at", "model", "effort", "error_code")
                if outcome.get(k) is not None
            }
            info.update(
                route="codex_subagent", model_accepted=outcome["status"] == "completed", effort_evidence="requested"
            )
            if outcome.get("artifacts"):
                info["artifacts"] = outcome["artifacts"]
            if mapping := helper_settings(row, helper).get("model_alias"):
                info["model_alias"] = mapping
            window = (outcome.get("usage") or {}).get("model_context_window")
            if window:
                info["context_window"] = window
            return info

        def one(helper: str) -> None:
            own = helper_settings(row, helper)
            window = own["context_window"] or "default"
            started = time.monotonic()

            activity = self._activity[name]
            activity.add(helper, "status", "starting")

            def ready(tid):
                remember(tid, helper)
                activity.add(helper, "status", "running")

            def on_progress(_message, data):
                if data.get("tool"):
                    activity.add(helper, "tool", data["tool"])
                    if row["_controls"][helper].boundary.is_set():
                        self._member_stops.get((name, row["turn"]), {}).get(helper, stop).set()
                if data.get("summary_delta"):
                    activity.add(helper, "summary", data["summary_delta"])

            kwargs = dict(
                files=self.artifacts.scope(row["id"], row["turn"], helper),
                thread_id=threads.get(helper),
                ephemeral=True,
                archive_after=False,
                on_thread_ready=ready,
                on_progress=on_progress,
                on_delta=lambda delta: activity.add(helper, "output", delta),
                on_turn_ready=lambda turn_id: mark_turn(turn_id, helper),
                cancel_event=self._member_stops.get((name, row["turn"]), {}).get(helper, stop),
                timeout=float(row.get("turn_timeout_s") or row["timeout"]),
                model=own["model"],
                effort=own["effort"],
                model_context_window=window,
                service_tier=row.get("service_tier"),
            )
            try:
                if row["workspace"] == "off":
                    result = bundle.asb.run_turn(
                        with_inputs(prompts[helper], files), instructions=spec_mod.QUESTION_RULE, **kwargs
                    )
                else:
                    tools, callback = workspace_tools(self._workspace(row), row["workspace"] == "write")

                    workspace_client = _WorkspaceClient(bundle.asb, files)
                    try:
                        result = run_workspace_turn(
                            workspace_client,
                            prompts[helper],
                            dynamic_tools=tools,
                            tool_handler=callback,
                            retain_thread=True,
                            **kwargs,
                        )
                    except TimeoutError as exc:
                        raise TurnTimeoutError(
                            "Workspace deadline exceeded.", partial=workspace_client.partial
                        ) from exc
                outcomes[helper] = {
                    "status": result.status,
                    "text": result.text or "",
                    "usage": result.usage or {},
                    "model": getattr(result, "model", None) or own["model"],
                    "effort": getattr(result, "effort", None) or own["effort"],
                    "error_code": None if result.status == "completed" else "worker_failed",
                }
                images = getattr(result, "images", None) if row["workspace"] == "off" else workspace_client.images
                if images:
                    outcomes[helper]["artifacts"] = self.artifacts.collect(row, helper, images)
                if result.status in ("timeout", "timed_out"):
                    outcomes[helper].update(status="failed", error_code="turn_timeout")
            except CancelledError as exc:
                outcomes[helper] = {
                    "status": "cancelled",
                    "text": "",
                    "error_code": "cancelled",
                    "usage": getattr(exc, "usage", None),
                }
            except Exception as exc:
                observed = getattr(exc, "usage", None)
                code = exc.code if isinstance(exc, BridgeError) else "worker_failed"
                if code in ("timeout", "timeout_error", "request_timeout", "execution_deadline"):
                    code = "turn_timeout"
                    exc = TurnTimeoutError(f"The turn ran past its {int(kwargs['timeout'])} s timeout and was stopped.")
                outcomes[helper] = {
                    "status": "failed",
                    "text": getattr(exc, "partial", ""),
                    "usage": observed,
                    "model": own["model"],
                    "effort": own["effort"],
                    "error_code": code,
                    "exc": exc,
                }
            outcomes[helper]["duration_ms"] = int((time.monotonic() - started) * 1000)
            outcomes[helper]["completed_at"] = _utc_now_iso()
            usage = outcomes[helper].get("usage") or {}
            tokens = usage.get("total_tokens") or sum(usage.get(k) or 0 for k in ("input_tokens", "output_tokens"))
            if type(tokens) is int and tokens > 0:
                activity.add(helper, "usage", str(tokens))
            activity.add(helper, "status", outcomes[helper]["status"])
            if len(helpers) > 1:
                self._publish_part(
                    bundle, row, helper, outcomes[helper]["text"], confirmation(helper), "codex_subagent"
                )

        workers = [threading.Thread(target=one, args=(h,), name="codex-worker-" + h, daemon=True) for h in helpers]
        for t in workers:
            t.start()
        for t in workers:
            t.join()
        samples = [outcomes[h].get("usage") for h in helpers]
        usage = _batch_usage(samples) if len(helpers) > 1 else samples[0] or {}
        row["_observed_usage"] = usage
        if stop.is_set():
            raise CancelledError
        done = [h for h in helpers if outcomes[h]["status"] == "completed"]
        settings = {
            "route": "codex_subagent",
            "requested": (
                {h: helper_settings(row, h) for h in helpers}
                if row.get("helper_settings")
                else {"model": row["model"], "effort": row["effort"], "context_window": row.get("context_window")}
            ),
            "confirmed": {h: confirmation(h) for h in helpers},
        }
        parts = {h: outcomes[h]["text"] for h in helpers}
        if not done and len(helpers) == 1:
            first = outcomes[helpers[0]]
            if first["error_code"] == "turn_timeout":
                raise TurnTimeoutError(
                    "The turn exceeded its timeout.",
                    partial=parts[helpers[0]],
                    settings=settings,
                )
            if first.get("exc") is not None:
                raise first["exc"]
            raise BridgeError("Every Codex worker turn failed.", code=first["error_code"] or "worker_failed")
        if helpers == [name] and row.get("helpers") in ([], [name], None):
            text = parts[name]
        else:
            text = batch_text(parts, {h: outcomes[h]["error_code"] for h in helpers if h not in done})
        return text, settings, usage, None, parts

    def _publish_part(self, bundle, row, helper, text, info, route, ref=None):
        """Publish a direct worker's terminal outcome while peers are still running."""
        name = row["name"]
        job = (name, row["turn"])
        with self.lock:
            current = self._load(self._path(name))
            partial = current.setdefault(
                "partial_batch",
                {
                    "turn": row["turn"],
                    "partial": True,
                    "timeout_s": row.get("turn_timeout_s") or row.get("timeout"),
                    "prompt": row.get("prompt", ""),
                    "assignment_prompts": row.get("assignment_prompts", {}) if row["turn"] == 1 else {},
                    "parts": {},
                    "status": "completed",
                    "error": None,
                    "text": "",
                    "settings": {"route": route, "confirmed": {}, "requested": {}},
                },
            )
            if _expects_question(row, helper, info):
                info = {**info, "status": "needs_input"}
            current.get("settings_warnings", {}).pop(helper, None)
            partial["parts"][helper] = text
            partial["settings"]["confirmed"][helper] = info
            partial["settings"]["requested"][helper] = helper_settings(row, helper)
            current["route"] = route
            if ref:
                current.setdefault("workers", {})[helper] = ref
            self.jobs[job][2].discard(helper)
            current["inflight"][str(row["turn"])] = sorted(self.jobs[job][2])
            self.job_workers[job] = len(self.jobs[job][2])
            self._save(current)

            if helper in self.pending.get(name, {}):
                self._resume_pending(current, bundle)

    @staticmethod
    def _send_identity(row, helper):
        identity = {"name": helper, "batch": row["name"]} if helper else {"name": row["name"]}
        if row["helpers"] != [row["name"]]:
            identity["turn_scope"] = "batch"
        return identity

    def _request_hash(self, action, args, files, current):
        """Hash caller intent and the same bytes we will deliver. Never persist the file bodies."""
        payload = dict(args)
        payload.pop("request_key")
        payload["files"] = [item.summary() for item in files]
        payload.setdefault("root_index", 0)
        if action == "spawn":
            payload.setdefault("backend", spec_mod.DEFAULT_BACKEND)
            payload.setdefault("workspace", "off")
            payload.setdefault("environment", "none")
            payload.setdefault("allow_writes", False)
            payload.setdefault("tailnet", False)
            if payload["backend"] == "dots":
                payload.setdefault("model", spec_mod.DEFAULT_MODEL)
            default = (current or {}).get("spawn_defaults", {}).get("effort", self.default_effort)
            if default:
                payload.setdefault("effort", default)
            if payload["environment"] == "managed":
                payload.setdefault("network", True)
                timeout = spec_mod.MANAGED_TIMEOUT_DEFAULT_S
            else:
                timeout = spec_mod.SPAWN_TIMEOUT_DEFAULT_S
            payload["assignments"] = [dict(a) for a in args.get("assignments", [])]
            for settings in [payload, *payload["assignments"]]:
                settings.setdefault("ephemeral", True)
                if "effort" in settings:
                    settings["effort"] = settings["effort"].strip().lower()
                if "model" in settings:
                    settings["model"] = settings["model"].strip()
        else:
            payload.setdefault("interrupt", False)
            if not payload.get("steer"):
                payload.pop("steer", None)
            timeout = current["timeout"]
        payload["timeout_s"] = float(payload.pop("timeout", payload.get("timeout_s", timeout)))
        canonical = json.dumps([action, payload], sort_keys=True, separators=(",", ":"))
        fields = {k: _digest(v) for k, v in {"action": action, **payload}.items()}
        return hashlib.sha256(canonical.encode()).hexdigest(), fields

    @staticmethod
    def _ambiguous_steer(receipt):
        return receipt and (
            receipt.get("delivery") == "check_delivery" or receipt.get("mode") in ("unconfirmed", "mixed")
        )

    def _check_send(self, row, args):
        self._check_generation(row, args)
        key = args.get("request_key")
        if key and key in row["requests"]:
            # A replay reads the original submission even if its container has since closed.
            # The caller still checks the owner and request fingerprint.
            return
        if row.get("released") and row["status"] not in ACTIVE:
            raise BridgeError("The managed container was released. Spawn a new worker.", code="worker_lost")
        if row.get("closing"):
            raise BridgeError(spec_mod.error_text("worker_closing"), code="worker_closing")

    def _checked_replay(self, row, key, fingerprint, fields):
        if row.get("request_hashes", {}).get(key) != fingerprint:
            _key_conflict(row.get("request_fields", {}).get(key), fields)
        replay = self._replay(row, key)
        return {
            **replay,
            **_window_view(row, replay["name"] if replay.get("batch") else None),
            "generation_id": row["id"],
            "replayed": True,
        }

    def _replay(self, row, key):
        """Describe the original turn after the key has been verified."""
        receipt = row.get("send_receipts", {}).get(key)
        routing = _routing(row)
        if receipt and receipt.get("route"):
            routing = {"route": receipt["route"], "fallback": receipt.get("fallback", _routing(receipt)["fallback"])}
        if self._ambiguous_steer(receipt):
            return {**receipt, "status": "check_delivery", "phase": "check_delivery", **routing}
        if not receipt and row["turn"] == 1 and not row["turns"]:
            return self._view(row)
        receipt = receipt or {"name": row["name"], "turn": 1}
        number = receipt["turn"]
        completed = next((t for t in row["turns"] if t["turn"] == number), None)
        if completed:
            if receipt.get("batch"):
                completed = self._helper_turn(row, receipt["name"], number)
            summary = compact_settings(completed.get("settings"))
            status = completed["status"]
            evidence = _routing(completed)
            advice = self._turn_advice(row, completed, compact=True)
            return {
                **receipt,
                "status": status,
                "phase": status,
                **(evidence if evidence["route"] else routing),
                **advice,
                **_failure_fields(completed),
                **({"confirmed": summary} if summary else {}),
                **{k: completed[k] for k in ("error_code", "retry_after_s", "follow_up") if completed.get(k)},
                **({"error": _turn_error(completed, advice)} if completed.get("error_code") else {}),
            }
        queued = any(item[3] == number for item in self.pending.get(row["name"], {}).values())
        status = "queued" if queued else "running" if str(number) in row.get("inflight", {}) else "cancelled"
        info = row.get("pending_queue", {}).get(str(number))
        return {**receipt, "status": status, "phase": status, **routing, **(self._followup_view(info) if info else {})}

    @staticmethod
    def _followup_view(info):
        return {
            "queue_reason": "active_turn",
            "queue_position": 1,
            "queued_s": max(0, int(time.time() - info["since"])),
            "queue_timeout_s": info["timeout"],
        }

    def _expire_pending(self, name, target, number):
        with self.lock.acquire(timeout=-1):
            pending = self.pending.get(name, {})
            item = pending.get(target)
            if not item or item[3] != number or item[-1] is not threading.current_thread():
                return
            current = self._load(self._path(name))
            if current["owner"] == self.session:
                self._timeout_pending(current, target)

    def _timeout_pending(self, current, target):
        pending = self.pending[current["name"]]
        item = pending[target]
        self._record_dropped(current, [item[3]], QUEUE_ERROR, expired=True)
        current.pop("pending_bytes", None)
        if current["phase"] == "follow-up queued" and len(pending) == 1:
            current["phase"] = current["status"]
        self._save(current)
        pending.pop(target)[-1].cancel()
        if not pending:
            self.pending.pop(current["name"], None)

    @classmethod
    def _record_dropped(cls, row, numbers, reason, *, expired=False, requested=False):
        for number in numbers:
            info = row.get("pending_queue", {}).pop(str(number), None)
            helpers = row["pending_turns"].pop(str(number))
            row["turns"].append(
                {
                    "turn": number,
                    "helpers": helpers,
                    "status": "failed" if expired else "cancelled",
                    "error_code": "queue_timeout" if expired else "cancelled",
                    **({"diagnostics": cls._followup_view(info)} if expired and info else {}),
                    "text": "",
                    "error": f"Follow-up dropped. {reason}",
                    "follow_up": "dropped",
                    **({"outcome": spec_mod.CANCELLED_BY_REQUEST} if requested else {}),
                    "completed_at": _utc_now_iso(),
                    "route": row.get("route"),
                }
            )
        row["turns"].sort(key=lambda item: item["turn"])

    def _drop_pending(self, row, reason, *, requested=False):
        dropped = [int(n) for n in row.get("pending_turns", {})]
        if dropped:
            self._record_dropped(row, dropped, reason, requested=requested)
            row.pop("pending_bytes", None)
            row["turn"] = max(row["turn"], *dropped)
            self._save(row)
            for item in self.pending.pop(row["name"], {}).values():
                item[-1].cancel()
        return dropped

    def _resume_pending(self, current, bundle):
        """Under the team lock, start each queued send whose own targets are free."""
        name = current["name"]
        running = self._running(name)
        if current.get("closing"):
            self._drop_pending(current, "The worker is closing.")
            return running
        if current.get("released"):
            self._drop_pending(current, "The managed container was released. Spawn a new worker.")
            return running
        pending = self.pending.get(name, {})
        for target in list(pending):
            if running and (
                target is None
                or current.get("route") == ROUTE_COORDINATOR
                or any(target in active for _, _, active in running)
            ):
                continue
            try:
                refuse_missing_history(current, target)
                # The pending target already owns its reservation until popped.
                if (current.get("environment") or {}).get("mode") != "managed":
                    self._room_for(0)
            except BridgeError as exc:
                self._drop_pending(current, str(exc))
                return running
            message, pending_files, pending_timeout, number, kind, queued_at, timer = pending[target]
            if time.monotonic() >= queued_at + timer.interval:
                self._timeout_pending(current, target)
                continue
            timer.cancel()
            current["pending_queue"].pop(str(number))
            current.get("pending_turns", {}).pop(str(number), None)
            self._start(
                current,
                message,
                bundle,
                only=[target] if target else None,
                files=pending_files,
                timeout_s=pending_timeout,
                number=number,
                kind=kind,
                queued_at=queued_at,
                queue_timeout_s=timer.interval,
            )
            pending.pop(target)
            current = self._load(self._path(name))
            running = self._running(name)
        if not pending:
            self.pending.pop(name, None)
        return running

    def _running(self, name):
        return [job for (batch, _), job in self.jobs.items() if batch == name]

    def _start(
        self,
        row,
        prompt,
        bundle,
        assignments=None,
        *,
        recover=False,
        only=None,
        files=None,
        timeout_s=None,
        number=None,
        request_key=None,
        kind=None,
        queued_at=None,
        queue_timeout_s=None,
        selection=None,
    ):
        """Start a turn. `only` names the assignments of a batch that take this follow-up (default all);
        `files` are checked input files (input_files.read_inputs)."""
        queued_at = time.monotonic() if queued_at is None else queued_at
        # A job captures its own turn, targets and timeout. Other sends can
        # advance the stored batch while this thread is working.
        row = dict(row)
        row["turn_queue_timeout_s"] = queue_timeout_s or row.get("queue_timeout_s", QUEUE_TIMEOUT_S)
        previous_error = row.get("error_code")
        latest = row["turn"]
        managed = (row.get("environment") or {}).get("mode") == "managed" and not recover
        dots = row.get("backend") == "dots"
        name = row["name"]
        stop = threading.Event()
        kept_prompt = prompt
        if not recover:
            row["turn_helpers"] = list(only) if only else None
            row["turn_timeout_s"] = timeout_s
        if recover:
            row.update(status="running", phase="recovering Dot report")
        else:
            preview = redact_text(prompt or next((a.get("prompt") or "" for a in assignments or []), ""))[:96]
            row.setdefault("task_preview", preview)
            row.update(
                last_message_preview=preview,
                turn_started_s=time.time(),
                error_code=None,
                reported_settings=None,
                status="running",
                phase="acquiring Dot workers" if dots else "starting",
                usage=None,
                settings=None,
                turn=number or max(row["turn"], row.get("last_issued_turn", 0)) + 1,
                error=None,
                remote_turn=None,
                preview=preview,
                dot_receipt=None,
            )
        job = (name, row["turn"])
        targets = set(row.get("turn_helpers") or row.get("helpers") or [name])
        if not recover:
            # A new turn of these targets starts without the previous turn's member progress or warnings.
            for field in ("helper_progress", "settings_warnings"):
                kept = {h: v for h, v in (row.pop(field, None) or {}).items() if h not in targets}
                if kept:
                    row[field] = kept
        recaps = {h: recap for h in targets if dots and not recover and (recap := self._recap(row, h))}
        if managed:
            row.pop("release_warning", None)
            row["exec_ready"] = False
            row["queue_started_s"] = time.time() - (time.monotonic() - queued_at)
            row["inputs_ready"] = not files
            row.pop("staging", None)
            queue = self._managed_queue()
            row.pop("pending_bytes", None)
            row["managed_bytes"] = _input_bytes(prompt, files, assignments)
            _check_managed_budget(queue, row["managed_bytes"])
            holder = self._container_lock().holder()
            if (holder and holder["session"] == self.session and holder["worker"] == name) or (
                not holder and row.get("workers") and row["turn"] > 1
            ):
                # The watcher yields only an idle holder. Resume it before jobs waiting on its slot.
                row["queue_order"] = -1
            else:
                row["queue_order"] = max(0, queue[-1]["queue_order"]) + 1 if queue else 1
            row["assignment_status"] = {n: {"status": "queued"} for n in only or row["helpers"]}
            row.update(status="queued", phase="queued", retry_after_s=None)
        row.setdefault("inflight", {})[str(row["turn"])] = sorted(targets)
        identity = self._send_identity(row, only[0] if only else None)
        if request_key:
            row.setdefault("send_receipts", {})[request_key] = {**identity, "turn": row["turn"]}
        # This reservation reaches disk before dispatch, even for a queued send.
        number_key = str(row["turn"])
        if not recover:
            reserved = request_key or next(
                (k for k, r in row.get("send_receipts", {}).items() if r["turn"] == row["turn"]), None
            )
            if row["turn"] == 1 and row["requests"]:
                reserved = row["requests"][0]
            row.setdefault("submissions", {})[number_key] = {
                h: {"state": "prepared", "request_key": reserved, "timeout_s": timeout_s or row["timeout"]}
                for h in targets
            }
        # A queued assignment may start after a later, independent turn.
        self._save({**row, "turn": max(latest, row["turn"])})
        row["_queue_deadline"] = queued_at + row["turn_queue_timeout_s"]
        row["_fork_queue_budget"] = max(0, row["_queue_deadline"] - time.monotonic())
        self._controls[job] = row["_controls"] = {h: Steering() for h in targets}
        row["_artifacts"] = self.artifacts
        row["recaps"] = recaps
        row["prompt"] = kept_prompt[:PROMPT_KEEP_CHARS]
        if assignments:
            row["assignment_prompts"] = {a["name"]: a["prompt"][:PROMPT_KEEP_CHARS] for a in assignments}

        def checkpoint(helper, state, thread_id, turn_id):
            def publish():
                current = self._load(self._path(name))
                if current["id"] != row["id"] or current["owner"] != self.session:
                    raise BridgeError("Worker ownership changed. Call agent_list.", code="not_owner")
                evidence = current.get("submissions", {}).get(number_key, {}).get(helper)
                if evidence is not None:
                    evidence.update(state=state, thread_id=thread_id, turn_id=turn_id)
                    self._save(current)

            self._persist(job, publish)

        row["_checkpoint"] = checkpoint

        def remember(tid, helper=None):
            with self.lock:
                current = self._load(self._path(name))
                current["phase"] = "working"
                current["route"] = "codex_subagent"
                current["submissions"][number_key][helper or name].update(
                    state="dispatching", thread_id=tid, turn_id=None
                )
                if helper is None or helper == name:
                    current["thread_id"] = tid
                if helper is not None:
                    current["threads"] = {**(current.get("threads") or {}), helper: tid}
                self._save(current)

        def progress(
            phase,
            receipt,
            warning=None,
            *,
            route=None,
            retry_after_s=None,
            inputs_ready=None,
            bindings=None,
            staging=None,
            helper_phase=None,
            settings_warning=None,
        ):
            with self.lock:
                current = self._load(self._path(name))
                if helper_phase:
                    helper, stage, attempt = helper_phase
                    progress_by_member = current.setdefault("helper_progress", {})
                    state = member_progress(stage, attempt)
                    if stage == "queue":
                        state["queued_at"] = progress_by_member.get(helper, {}).get("queued_at", time.time())
                    progress_by_member[helper] = state
                    if managed and stage == "run":
                        current["exec_ready"] = True
                    if managed and helper in current["assignment_status"]:
                        if stage in MEMBER_DONE:
                            current["assignment_status"][helper].pop("stage", None)
                        current["assignment_status"][helper].update(state)
                        if stage != "queue":
                            current["assignment_status"][helper].pop("queued_at", None)
                if settings_warning:
                    # Known mid-turn (the window the server applied, a reroute): shown before the turn ends.
                    member, field, found = settings_warning
                    warnings = current.setdefault("settings_warnings", {})
                    merged = warnings.get(member, {}).copy()
                    mismatch = merged.pop("settings_mismatch", {}).copy()
                    mismatch.pop(field, None)
                    for key in {
                        "model": ("rerouted_to", "requested_model"),
                        "context_window": ("context_window_mismatch", "requested_window", "effective_window"),
                    }.get(field, ()):
                        merged.pop(key, None)
                    merged.update(found or {})
                    mismatch.update(merged.pop("settings_mismatch", {}))
                    if mismatch:
                        merged["settings_mismatch"] = mismatch
                    if merged:
                        warnings[member] = merged
                    else:
                        warnings.pop(member, None)
                    if phase is None:
                        self._save(current)
                        return
                if staging:
                    current["staging"] = staging
                if inputs_ready:
                    current.pop("staging", None)
                if current["status"] != "stopping":
                    current["phase"] = phase
                if bindings:
                    if managed and any((current.get("workers") or {}).get(h) != ref for h, ref in bindings.items()):
                        current["container_started_s"] = time.time()
                        current["container_activity"] = {}
                        current.pop("released_s", None)
                        current.pop("released", None)
                    current.setdefault("workers", {}).update(bindings)
                if managed and inputs_ready and files:
                    current.setdefault("container_activity", {})["upload"] = _utc_now_iso()
                if inputs_ready is not None:
                    current["inputs_ready"] = inputs_ready
                if route:
                    current["route"] = route
                if managed and current["status"] == "running":
                    current["retry_after_s"] = retry_after_s
                    for state in current.get("assignment_status", {}).values():
                        if state["status"] == "running":
                            state["phase"] = phase
                current["dot_receipt"] = receipt
                if helper_phase:
                    self._activity[name].add(helper, "phase", stage)
                elif phase:
                    for target in targets.copy():
                        self._activity[name].add(target, "phase", phase)
                if warning or receipt:
                    for entry in current.get("submissions", {}).get(number_key, {}).values():
                        entry.update(state="admitted" if receipt else "dispatching", thread_id=None, turn_id=None)
                if warning:
                    current.update(route=ROUTE_COORDINATOR, guarantees=warning["guarantees"], note=warning["note"])
                self._save(current)

        def mark_turn(turn_id, helper):
            with self.lock:
                current = self._load(self._path(name))
                current["submissions"][number_key][helper].update(state="admitted", turn_id=turn_id)
                if helper == name:
                    current.update(remote_turn=turn_id)
                self._save(current)

        finished = threading.Event()

        def heartbeat():
            while not finished.wait(10):
                with self.lock.acquire(timeout=-1):
                    if finished.is_set():
                        return
                    self._save(self._load(self._path(name)))

        admission_error = None

        def work():
            start = time.monotonic()
            row.update(_kind=kind or ("spawn" if row["turn"] == 1 else "send"), _queued_at=queued_at, _diagnostics={})
            failure = None
            started_at = _utc_now_iso()
            submission = secrets.token_hex(16)
            try:
                bundle.ledger.record_turn(
                    client_home=self.root.parent.parent,
                    profile=bundle.profile_name,
                    plane="dot_worker" if dots else "subagent",
                    submission_id=submission,
                    status="started",
                    model=row["model"],
                )
            except Exception:
                pass
            if admission_error is None:
                threading.Thread(target=heartbeat, daemon=True).start()
            text, error, usage, status = "", None, {}, "failed"
            error_code = settings = refs = tailnet = setup = retry_after = parts = cancel_archive = None
            recap_chars = sum(map(len, recaps.values()))
            inputs = {"count": len(files), "bytes": sum(len(f.data) for f in files)} if files else None
            try:
                if admission_error is not None:
                    raise admission_error
                if managed:
                    outcome, setup, tailnet = self._run_managed(
                        bundle, row, prompt, assignments, stop, progress, files, selection
                    )
                    text, settings, usage, refs, parts = outcome
                    status = "completed"
                elif dots:
                    text, settings, usage, refs, parts = self._run_dots(
                        bundle, row, prompt, assignments, stop, progress, files
                    )
                    status = "completed"
                else:
                    text, settings, usage, refs, parts = self._run_codex(
                        bundle, row, prompt, assignments, stop, files, remember, mark_turn
                    )
                    status = "completed"
            except WorkersCancelled as exc:
                status = "cancelled"
                cancel_archive = exc.archive
            except TurnTimeoutError as exc:
                status, error_code = "failed", "turn_timeout"
                text, settings = exc.partial, exc.settings
                seconds = row.get("turn_timeout_s") or row["timeout"]
                error = spec_mod.turn_timeout_text(seconds)
            except CancelledError:
                status = "cancelled"
                if managed and isinstance(admission_error, CancelledError) and not row.get("workers"):
                    cancel_archive = "not_needed"
            except Exception as exc:
                failure = exc
                status = "cancelled" if stop.is_set() else "failed"
                error_code = exc.code if isinstance(exc, BridgeError) else "worker_failed"
                settings = getattr(exc, "settings", None)
                text = getattr(exc, "partial", "") or ""
                if error_code in ("cloud_env_offline", "cloud_env_connecting"):
                    error_code, retry_after = "cloud_env_connecting", 5
                error = error_message(exc, error_code)
                if error_code == "cloud_env_busy":
                    value = getattr(exc, "retry_after", None)
                    retry_after = math.ceil(value) if isinstance(value, (int, float)) and value > 0 else 120
                    if getattr(exc, "platform_refusal", False):
                        # The platform still held the slot: learn from it, and say how long to wait.
                        retry_after = max(retry_after, self._container_lock().note_refused())
                    error = spec_mod.error_text(error_code).replace("retry_after_s seconds", f"{retry_after} seconds")
            if status == "cancelled":
                error_code = "cancelled"
                error = spec_mod.error_text(error_code)
            # A single assignment still has an aggregate view. The backends raise for a
            # lone failure, so capture its evidence before publishing the batch receipt.
            members = row.get("turn_helpers") or row.get("helpers") or [name]
            # The ledger records what these targets asked for (an assignment's own model and effort).
            own = {(s["model"], s["effort"]) for s in (helper_settings(row, h) for h in members)}
            pick = own.pop() if len(own) == 1 else (row["model"], row["effort"])
            asked = {"model": pick[0], "effort": pick[1]}
            if status == "failed" and len(members) == 1 and members != [name] and not parts:
                member = members[0]
                settings = settings or {"route": row.get("route") or ("dot_worker" if dots else "codex_subagent")}
                settings.setdefault("confirmed", {}).setdefault(member, {}).update(status=status, error_code=error_code)
                if dots:
                    settings.setdefault("requested", requested_settings(row, members))
                parts = {member: text}
                text = batch_text(parts, {member: error_code})
            if (
                status == "failed"
                and members != [name]
                and not parts
                and dots
                and row.get("route") != ROUTE_COORDINATOR
            ):
                evidence = row.get("_diagnostics", {})
                if all(evidence.get(h, {}).get("error_code") for h in members):
                    parts = dict.fromkeys(members, "")
                    settings = settings or {"route": row.get("route") or "dot_worker"}
                    confirmed = settings.setdefault("confirmed", {})
                    for h in members:
                        confirmed.setdefault(h, {"status": "failed", "error_code": evidence[h]["error_code"]})
                    text = batch_text(parts, {h: evidence[h]["error_code"] for h in members})
            if status == "completed" and row["_kind"] == "spawn" and row.get("question_targets"):
                settings = settings or {"route": row.get("route")}
                confirmations = settings.setdefault("confirmed", {})
                for h in row["question_targets"]:
                    info = confirmations.setdefault(h, {})
                    if not _member_error(info):
                        info["status"] = status = "needs_input"
            outcome_failure = {}
            if parts and row.get("helpers") != [name]:
                outcome_failure = _batch_failure(row, row["turn"], parts, settings)
                if outcome_failure:
                    status, error_code = outcome_failure["status"], outcome_failure["error_code"]
                    error = outcome_failure["error"]
            usage = usage or row.get("_observed_usage") or {}
            coordinator = dots and (settings or {}).get("route", row.get("route")) == ROUTE_COORDINATOR
            if dots and not coordinator:
                # Book what the server confirmed when every member agrees (a downgraded effort is grouped
                # under the effort that ran), else what was asked.
                ran = [c for c in ((settings or {}).get("confirmed") or {}).values() if isinstance(c, dict)]
                for key in ("model", "effort"):
                    values = {c.get(key) for c in ran}
                    if len(values) == 1 and isinstance(value := next(iter(values)), str) and value:
                        asked[key] = value
            diagnostics = turn_diagnostics(row, status, error_code, failure, retry_after, coordinator)
            if error_code == "queue_timeout" and admission_error:
                diagnostics.update(
                    error_stage="queue",
                    submission="rejected",
                    remote_thread_created=False,
                    remote_turn_created=False,
                    remote_archive="not_needed",
                    retry_safe=True,
                    suggested_action=QUEUE_ERROR,
                )
            if error_code == dot_limits.WORKER and diagnostics.get("retry_after"):
                error = dot_limits.refusal_text(diagnostics)
            if cancel_archive == "not_needed" and isinstance(admission_error, CancelledError):
                diagnostics.update(remote_turn_created=False, remote_archive="not_needed")
            # Validate remote values before accounting. A malformed report must
            # still settle its receipt and preserve any measured counters.
            try:
                json.dumps(
                    [text, parts, settings, error, usage, diagnostics, setup, tailnet, refs], ensure_ascii=False
                ).encode()
            except (TypeError, ValueError):
                status, error_code = "failed", "worker_failed"
                outcome_failure = {}
                error = "Worker output could not be encoded as UTF-8 JSON."
                text, parts, settings, setup, tailnet, refs = "", None, None, None, None, None
                usage = _batch_usage([usage])
                row["_diagnostics"] = {}
                diagnostics = {"error_code": error_code}
            try:
                bundle.ledger.record_turn(
                    client_home=self.root.parent.parent,
                    diagnostics=diagnostics,
                    model_calls=usage.get("model_calls", _reported_calls(settings)),
                    submission_id=submission,
                    profile=bundle.profile_name,
                    plane="room" if coordinator else "dot_worker" if dots else "subagent",
                    model="dot" if coordinator else asked["model"],
                    effort=None if coordinator else asked["effort"],
                    estimated_tokens=coordinator,
                    error_code=error_code,
                    status=status,
                    usage=usage,
                    wall_ms=int((time.monotonic() - start) * 1000),
                )
            except Exception:
                error = error or "Analytics write failed."
            duration_ms = int((time.monotonic() - start) * 1000)
            completed_at = _utc_now_iso()
            finished.set()

            # Rebuild from the newest registry snapshot on each attempt. Work
            # and accounting above this point run exactly once.
            def commit(text=text, parts=parts, settings=settings, setup=setup):
                current = self._load(self._path(name))
                reported = (settings or {}).get("dot_reported")
                partial = current.get("partial_batch")
                if partial and partial["turn"] == row["turn"]:
                    current.pop("partial_batch")
                    setup = setup or partial.get("environment_setup")
                    if parts:
                        # Early publication is a delivery contract, even if a later failure
                        # produces an empty placeholder during final aggregation.
                        for helper, answer in partial["parts"].items():
                            if answer and not parts.get(helper):
                                parts[helper] = answer
                                if settings:
                                    settings.setdefault("confirmed", {})[helper] = partial["settings"]["confirmed"][
                                        helper
                                    ]
                    else:
                        parts = partial["parts"]
                        if error_code == "turn_timeout":
                            available = {h: body for h, body in parts.items() if body}
                            text = batch_text(available, {}) if available else ""
                        settings = settings or partial["settings"]
                        settings.setdefault("route", current.get("route") or "dot_worker")
                if status not in ("completed", "partial_failure") and row.get("helpers") and row["helpers"] != [name]:
                    parts = parts or {}
                    settings = settings or {"route": row.get("route") or ("dot_worker" if dots else "codex_subagent")}
                    helpers = row.get("turn_helpers") or row["helpers"]
                    if dots:
                        # What the targets asked for, even when no worker reported: their own spawn settings.
                        settings.setdefault("requested", requested_settings(row, helpers))
                    for helper in helpers:
                        parts.setdefault(helper, text if len(helpers) == 1 else "")
                        # A sibling stopped because another member could not start keeps batch_aborted.
                        own = (row.get("_diagnostics", {}).get(helper) or {}).get("error_code")
                        settings.setdefault("confirmed", {}).setdefault(
                            helper,
                            {"status": status, "error_code": own or error_code},
                        )
                if settings and isinstance(settings.get("confirmed"), dict):
                    for helper, info in settings["confirmed"].items():
                        if helper in row["_diagnostics"] and isinstance(info, dict):
                            info["diagnostics"] = row["_diagnostics"][helper]
                members_failed = outcome_failure
                if not members_failed and status == "failed" and parts and row.get("helpers") != [name]:
                    # A batch that failed as a whole still names each failed member.
                    members_failed = _batch_failure(row, row["turn"], parts, settings)
                if error_code == "queue_timeout":
                    view = self._queue_view(current)
                    for key in ("queue_reason", "queued_s", "queue_position", "queue_timeout_s"):
                        if key in view:
                            diagnostics[key] = view[key]
                if managed:
                    current.pop("managed_bytes", None)
                    for state in current["assignment_status"].values():
                        if state["status"] in ACTIVE:
                            state.clear()
                            state.update(status=status, error_code=error_code)
                    if (settings or {}).get("note"):
                        current["note"] = settings["note"]
                    if (settings or {}).get("guarantees"):
                        current["guarantees"] = settings["guarantees"]
                current.update(
                    status=status,
                    phase=status,
                    usage=usage if current["turn"] == row["turn"] else current.get("usage"),
                    error=error,
                    error_code=error_code,
                    retry_after_s=retry_after,
                    reported_settings=reported,
                    settings=settings,
                )
                if setup is not None:
                    current["environment_setup"] = setup
                if settings:
                    current["route"] = settings["route"]
                if refs:
                    # A follow-up to one assignment refreshes only that worker's reference.
                    current["workers"] = {**(current.get("workers") or {}), **refs}
                if tailnet is not None:
                    current["tailnet"] = tailnet
                if cancel_archive:
                    current["cancel_archive"] = cancel_archive
                current["turns"].append(
                    dict(
                        turn=row["turn"],
                        diagnostics=diagnostics,
                        submission_evidence=current.get("submissions", {}).pop(number_key, {}),
                        **({"recovered": True} if recover and status == "completed" else {}),
                        timeout_s=row.get("turn_timeout_s") or row["timeout"],
                        usage=usage,
                        **({"assignment_prompts": row["assignment_prompts"]} if assignments else {}),
                        route=(settings or {}).get("route") or current.get("route"),
                        status=status,
                        text=text,
                        error=error,
                        error_code=error_code,
                        reported_settings=reported,
                        settings=settings,
                        started_at=started_at,
                        **{k: current[k] for k in ("guarantees", "note") if current.get(k)},
                        completed_at=completed_at,
                        duration_ms=duration_ms,
                        **({"retry_after_s": retry_after} if retry_after else {}),
                        **({"helpers": row["turn_helpers"]} if row.get("turn_helpers") else {}),
                        **({"parts": parts} if parts and row.get("helpers") != [name] else {}),
                        **{
                            k: members_failed[k]
                            for k in ("failed_members", "failed_count", "generation_id")
                            if members_failed
                        },
                        **({"environment_setup": setup} if setup is not None else {}),
                        **({"tailnet": tailnet} if tailnet is not None else {}),
                        **({"inputs": inputs} if inputs else {}),
                        **({"recap_chars": recap_chars} if recap_chars else {}),
                        # Kept (truncated) for the recap a later turn may need after a compaction.
                        **({"prompt": kept_prompt[:PROMPT_KEEP_CHARS]} if kept_prompt else {}),
                    )
                )
                # A reservation covers the whole submission. Never unlock a mixed or uncertain broadcast.
                if (
                    status == "failed"
                    and row["turn"] > 1
                    and all(
                        (evidence := row.get("_diagnostics", {}).get(h, {})).get("submission") == "rejected"
                        and evidence.get("remote_turn_created") is False
                        and evidence.get("retry_safe")
                        for h in members
                    )
                ):
                    for reserved, receipt in list(current.get("send_receipts", {}).items()):
                        if receipt.get("turn") == row["turn"] and not receipt.get("delivery"):
                            current["requests"].remove(reserved)
                            del current["send_receipts"][reserved]
                            current["turns"][-1].update(
                                request_key_reusable=True,
                                retry_target=receipt["name"],
                                retry_timeout_s=row.get("turn_timeout_s") or row["timeout"],
                            )
                for member in current["inflight"].pop(str(row["turn"])):
                    current.get("settings_warnings", {}).pop(member, None)
                current["turns"].sort(key=lambda item: item["turn"])
                running = [value for key, value in self.jobs.items() if key[0] == name and key != job]
                if running:
                    stopping = all(stop.is_set() for stop, _, _ in running)
                    current.update(
                        status="stopping" if stopping else "running",
                        phase="interrupt requested" if stopping else "working",
                    )
                else:
                    if current["turn"] != row["turn"]:
                        latest = current["turns"][-1]
                        current.update(
                            {
                                k: latest.get(k)
                                for k in (
                                    "settings",
                                    "status",
                                    "error",
                                    "error_code",
                                    "reported_settings",
                                    "usage",
                                    "route",
                                    "retry_after_s",
                                )
                            }
                        )
                        current["phase"] = current["status"]
                if managed and current.get("released", {}).get("slot") == "cleanup_pending":
                    current.update(status="cleanup_pending", phase="retry archive")
                self._save(current)
                if status == "completed" and dots:
                    if managed:
                        self._queue_samples[True].append(duration_ms / max(1, len(row["assignment_status"])))
                    else:
                        for receipt in diagnostics.get("helper_diagnostics", [diagnostics]):
                            acquire = (receipt.get("latency") or {}).get("acquire_ms")
                            if acquire is not None:
                                self._queue_samples[False].append(acquire)
                self.jobs.pop(job)
                self.job_workers.pop(name if managed else job, None)
                self._member_stops.pop(job, None)
                self._controls.pop(job, None)
                return current

            def finalize():
                current = commit() if job in self.jobs else self._load(self._path(name))
                running = self._resume_pending(current, bundle)
                if managed and current.get("released", {}).get("remote_archive") == "pending":
                    retire = threading.Thread(target=self._retire_upload, args=(current,), daemon=False)
                    self._retirements[current["id"]] = retire
                    if self.gateway_activity:
                        self.gateway_activity.background(1)
                    retire.start()
                if managed and not running and status in ("completed", "needs_input") and not current.get("released"):
                    self._idle_thread = threading.Thread(
                        target=self._watch_idle,
                        args=(self._pool, name, current["id"], current["turn"]),
                        daemon=True,
                    )
                    self._idle_thread.start()
                if self.gateway_activity:
                    self.gateway_activity.background(-1)

            self._persist(job, finalize)

        next_probe = 0.0

        def dispatch():
            nonlocal admission_error, next_probe
            if not stop.is_set() and time.monotonic() < min(next_probe, row["_queue_deadline"]):
                return False
            try:
                delay = self._try_managed(row, self._worker_pool(bundle), stop)
                if delay is not None:
                    next_probe = time.monotonic() + delay
                    return False
            except Exception as exc:
                # Route cancellation and probe failures through ordinary finalization.
                admission_error = exc
            thread.start()
            return True

        from .analytics import client_context, current_client

        client = current_client()

        def run():
            try:
                with client_context(client):
                    work()
            finally:
                # Even a failure preparing diagnostics must not leak a heartbeat or
                # strand shutdown waiting for a dead thread.
                if not finished.is_set():
                    finished.set()
                    with self.lock.acquire(timeout=-1):
                        self.jobs.pop(job, None)
                        self.job_workers.pop(name if managed else job, None)
                        self._controls.pop(job, None)

        thread = threading.Thread(target=run, name="bridge-agent-" + name, daemon=False)
        self._activity.setdefault(name, LiveActivity(self._changes))
        self.jobs[job] = (stop, thread, targets)
        if not dots and len(targets) > 1:
            self._member_stops[job] = {h: threading.Event() for h in targets}
        if self.gateway_activity:
            self.gateway_activity.background(1)
        self.job_workers[name if managed else job] = 0 if managed else len(targets)
        if managed:
            _schedule_managed(self.root, row["queue_order"], stop, dispatch, row["_queue_deadline"])
        else:
            thread.start()
        view = self._view(row)
        if only:
            member = only[0]
            view["helpers"] = [member]
            for key in ("assignments", "helper_settings", "assignment_status", "settings_warning", "settings_mismatch"):
                entries = view.pop(key, {})
                if member in entries:
                    view[key] = {member: entries[member]}
            own = helper_settings(row, member)
            view.update(
                model=own["model"],
                effort=own["effort"],
                unread=bool(self._undelivered_turns(row, member)),
            )
            view["undelivered"] = view["unread"]
            if member in row.get("explicit_efforts", ()):
                view["effort_source"] = "requested"
            elif view.get("effort_source") == "mixed":
                view.pop("effort_source")
            for field in ("task_preview", "preview", "idle_s"):
                view.pop(field, None)
            if own.get("context_window") is not None:
                view["context_window"] = own["context_window"]
            if phase := view.get("assignment_status", {}).get(member, {}).get("phase"):
                view["phase"] = phase
        return {
            **view,
            **(
                {"release_warning": {"message": RELEASE_WARNING, "worker": holder["worker"]}}
                if managed
                and holder
                and holder["worker"] != name
                and any(r["owner"] == holder["session"] and r["name"] == holder["worker"] for r in self._rows())
                else {}
            ),
            **identity,
            **_window_view(row, identity["name"] if identity.get("batch") else None),
            "generation_id": row["id"],
            **({"previous_failure": previous_error} if previous_error else {}),
        }

    @staticmethod
    def _turn_advice(row, t, *, verbose=False, compact=False, waited=False):
        data = result_diagnostics(t, verbose=verbose, compact=compact)
        for field in ("timing", "requested_timeout_ms", "timeout_overrun_ms", "outcome"):
            if field in t:
                data[field] = t[field]
        if t.get("recovered"):
            data["recovered"] = True
        if t.get("error_code") == "not_submitted" and t["status"] == "interrupted":
            tool = "agent_spawn" if t.get("retry_spawn") else "agent_send"
            target = t.get("retry_target") or t.get("assignment") or row["name"]
            reusable = bool(t.get("request_key_reusable"))
            required = ["message"]
            if tool == "agent_spawn":
                required = ["assignments" if row["helpers"] != [row["name"]] else "prompt"]
            if reusable:
                required.append("request_key")
            return dict(
                data,
                submission="rejected",
                remote_turn_created=False,
                retry_safe=True,
                retryable=True,
                request_key_reusable=reusable,
                suggested_action=f"Repeat {tool} with the original arguments and the same request_key."
                if reusable
                else f"Call {tool} with the original message.",
                next_call={
                    "tool": tool,
                    "arguments": {"name": target},
                    "template": True,
                    "required": required,
                },
            )
        if t.get("parts") and not t.get("assignment") and row.get("helpers") != [row["name"]]:
            return _batch_advice(row, t, data, waited=waited)
        member = t.get("assignment") or row["name"]
        info = ((t.get("settings") or {}).get("confirmed") or {}).get(member) or {}
        info = {
            **info,
            "status": t["status"],
            "error_code": t.get("error_code") or info.get("error_code"),
            "diagnostics": data,
        }
        action = _member_action(row, t, member, info, waited=waited)
        if action.get("later_turns"):
            data["later_turns"] = action["later_turns"]
        if action["action"] == "collect":
            data.pop("next_call", None)
            data.pop("suggested_action", None)
            return data
        if action["action"] == "inspect":
            if (
                not t.get("assignment")
                and not action.get("later_turns")
                and (data.get("next_call") or {}).get("tool") == "agent_close"
            ):
                return data
            if verbose:
                action.update(action="none", next_call=None)
        data.update(next_call=action["next_call"], suggested_action=_action_text(action))
        if action.get("request_key_reusable"):
            data["request_key_reusable"] = True
        if action["action"] != "retry":
            data.update(retry_safe=False, retryable=False)
        return data

    @staticmethod
    def _validate_page(text, offset, limit):
        size = len(text)
        if not 0 <= offset <= size or (limit is not None and limit < 1):
            field = f"offset {offset}" if not 0 <= offset <= size else f"limit {limit}"
            valid = f"0 to {size - 1}" if size else "0"
            raise ValidationError(
                f"Invalid {field}. The result has {size} characters. "
                f"Call agent_result with offset {valid} and limit 1 or greater.",
                details={"total_chars": size, "total_bytes": len(text.encode("utf-8"))},
            )

    def _page(self, row, t, offset=0, limit=None, *, full_settings=None, verbose=False, waited=False):
        """One page of a turn, `text` first. Compact by default: the full `settings` block goes out once,
        with the worker's first turn that has settings, or with verbose=true; every page carries the
        one-line `confirmed` summary, `completed_at` and `duration_ms`."""
        incomplete = t.get("error_code") in ("turn_timeout", "stream_lost")
        advice = self._turn_advice(row, t, verbose=verbose, waited=waited, compact=full_settings is False)
        error = _turn_error(t, advice)
        text = t["text"] or ("" if incomplete else error) or ""
        self._validate_page(text, offset, limit)
        end = min(len(text), offset + min(self.max_chars, limit or self.max_chars))
        if verbose:
            full_settings = True
        elif full_settings is None:
            first = next((x["turn"] for x in row["turns"] if x.get("settings")), None)
            full_settings = first == t["turn"] or (t.get("partial") and (first is None or t["turn"] < first))
        settings = t.get("settings")
        summary = compact_settings(settings)
        if verbose and settings and settings.get("confirmed"):
            confirmed = {}
            for name, info in settings["confirmed"].items():
                if isinstance(info, dict) and info.get("diagnostics"):
                    info = dict(info, diagnostics=receipt_evidence(info["diagnostics"]))
                confirmed[name] = info
            settings = dict(settings, confirmed=confirmed)
        elif full_settings and settings and settings.get("confirmed"):
            # First reads include settings. Keep the per-member diagnostic copies verbose-only too.
            settings = {
                **settings,
                "confirmed": {
                    name: {k: v for k, v in info.items() if k != "diagnostics"} if isinstance(info, dict) else info
                    for name, info in settings["confirmed"].items()
                },
            }
        identity = {}
        assignments = self._assignment_rows(row, t)
        remaining = end - offset
        for part in assignments:
            if "question" in part:
                part["question"] = part["question"][:remaining]
                remaining -= len(part["question"])
        if "id" in row:
            turn_id = f"{row['id']}:{t['turn']}"
            identity = {"generation_id": row["id"], "turn_id": turn_id}
            for part in assignments:
                if part["status"] == "no_success" or part["status"] in ACTIVE:
                    continue
                part["completion_id"] = f"{turn_id}:{part['name']}"
                if window := row.get("windows", {}).get(part["name"]):
                    part.update(window_policy=window["policy"], resolved_context_window=window["resolved"])
            identity["completion_id"] = self._completion_id(row, t)
        artifacts = [
            item
            for info in ((t.get("settings") or {}).get("confirmed") or {}).values()
            if isinstance(info, dict)
            for item in info.get("artifacts", [])
        ]
        if row.get("owner", self.session) != self.session:
            artifacts = [dict(item, unavailable=True) for item in artifacts]
        missing = [
            path
            for info in ((t.get("settings") or {}).get("confirmed") or {}).values()
            if isinstance(info, dict)
            for path in info.get("missing_outputs", [])
        ]
        return {
            "text": text[offset:end],
            **({"missing_outputs": missing} if missing else {}),
            **({"artifacts": artifacts} if artifacts else {}),
            **(
                {"question": (_question(text, {}) or text)[offset:end]}
                if t["status"] == "needs_input" and not assignments
                else {}
            ),
            **identity,
            **({"partial": bool(text)} if incomplete else {}),
            **(
                {"capped_at": self.max_chars}
                if (limit and limit > self.max_chars) or (end < len(text) and end - offset == self.max_chars)
                else {}
            ),
            **advice,
            **_window_view(row, t.get("assignment")),
            **_failure_fields(t),
            "name": row["name"],
            "turn": t["turn"],
            "status": t["status"],
            **_routing(t),
            "backend": row.get("backend", "codex"),
            "error_code": t.get("error_code") or ("cancelled" if t["status"] == "cancelled" else None),
            **({"follow_up": "dropped"} if t.get("follow_up") == "dropped" else {}),
            **({"dropped_turns": row["dropped_turns"]} if row.get("dropped_turns") else {}),
            **({"retry_after_s": t["retry_after_s"]} if t.get("retry_after_s") else {}),
            **(
                {
                    "cleanup_pending": True,
                    "retry_after_s": t.get("retry_after_s") or 2,
                    "retry_advice": f"Retry agent_close in {t.get('retry_after_s') or 2} seconds.",
                }
                if (row.get("released") or {}).get("remote_archive") == "pending"
                or row.get("status") == "cleanup_pending"
                else {}
            ),
            "requested": self._requested_line(row, t),
            **(
                {"effort": row["effort"], "effort_source": row["effort_source"]}
                if row.get("effort_source") and not row.get("helper_settings")
                else {}
            ),
            **{k: t[k] for k in ("guarantees", "note") if t.get(k)},
            **({"confirmed": summary} if summary else {}),
            **({k: t[k] for k in ("duration_ms", "completed_at") if t.get(k) is not None}),
            **(
                {"started_at": t["started_at"], "batch_started_at": t["started_at"]}
                if verbose and t.get("started_at")
                else {}
            ),
            **({"worker_started_at": t["worker_started_at"]} if verbose and t.get("worker_started_at") else {}),
            **({"dot_reported": t["reported_settings"]} if t.get("reported_settings") and full_settings else {}),
            **({"settings": settings} if settings and full_settings else {}),
            **({"environment_setup": t["environment_setup"]} if t.get("environment_setup") else {}),
            **({"usage": t["usage"]} if t.get("usage") and not t.get("assignment") else {}),
            **(
                {"setup_warning": "Cloud setup incomplete. Check environment_setup."}
                if _setup_incomplete(t.get("environment_setup"))
                else {}
            ),
            **({"tailnet": t["tailnet"]} if t.get("tailnet") else {}),
            **({"inputs": t["inputs"]} if t.get("inputs") else {}),
            **({"recap_chars": t["recap_chars"]} if t.get("recap_chars") else {}),
            **self._context_line(t),
            **({"assignments": assignments} if assignments else {}),
            "total_chars": len(text),
            "total_bytes": len(text.encode("utf-8")),
            "eof": end == len(text),
            "next_offset": end if end < len(text) else None,
            "error": error,
        }

    @staticmethod
    def _requested_line(row, t):
        """What was asked for this turn (an assignment's own model and effort when it set them)."""
        req = (t.get("settings") or {}).get("requested")
        if t.get("parts") and row.get("helper_settings"):
            helpers = list(t["parts"])
            lines = {
                AgentTeam._requested_line(row, {"assignment": h, "settings": {"requested": helper_settings(row, h)}})
                for h in helpers
            }
            return next(iter(lines)) if len(lines) == 1 else "mixed (see assignments)"
        targets = t.get("helpers") or ()
        own = t.get("assignment") or (targets[0] if len(targets) == 1 else None)
        if own and row.get("helper_settings") and not (isinstance(req, dict) and isinstance(req.get("effort"), str)):
            # A turn that failed before any worker reported has no requested block: the assignment's own
            # spawn settings are what it asked for, never the spawn-level (server default) values.
            req = helper_settings(row, own)
        if isinstance(req, dict) and isinstance(req.get("model"), str) and isinstance(req.get("effort"), str):
            model, effort = req["model"], req["effort"]
        else:
            model, effort = row.get("model"), row.get("effort")
        line = f"{model}/{effort}"
        if t.get("assignment") in (row.get("explicit_efforts") or ()):
            line += " (requested)"
        elif row.get("effort_source") not in (None, "mixed") and effort == row.get("effort"):
            line += f" ({row['effort_source']})"
        return line

    @staticmethod
    def _assignment_status(t, name, pending=()):
        info = ((t.get("settings") or {}).get("confirmed") or {}).get(name) or {}
        if info or name in (t.get("parts") or {}):
            status = info.get("status", "completed")
            return "failed" if status == "completed" and _member_error(info) else status
        if name in pending:
            return "running"
        if t.get("status") in ("failed", "interrupted", "cancelled") and (not t.get("helpers") or name in t["helpers"]):
            return t["status"]
        return "no_success"

    @classmethod
    def _roster_status(cls, row):
        """Keep unresolved siblings visible across independent, out-of-order member sends."""
        states = {}
        for number, members in row.get("inflight", {}).items():
            for name in cls._waiting(row, number, members):
                states[name] = {"turn": int(number), "status": "running"}
        live = list(row.get("recovering", {}).values())
        if row.get("partial_batch"):
            live.append(row["partial_batch"])
        for turn in sorted([*live, *row["turns"]], key=lambda t: t["turn"], reverse=True):
            if turn.get("follow_up") == "dropped":
                continue
            for name in row["helpers"]:
                if name in states and states[name]["turn"] >= turn["turn"]:
                    continue
                status = cls._assignment_status(turn, name)
                if status != "no_success":
                    states[name] = {"turn": turn["turn"], "status": status}
            if len(states) == len(row["helpers"]):
                break
        return {h: states.get(h, {"status": "no_success"}) for h in row["helpers"]}

    @classmethod
    def _current_assignments(cls, row, number, assignments):
        """Use a sibling's own turn for its status. Never transfer its text or receipt across turns."""
        states = cls._roster_status(row)
        for index, member in enumerate(assignments):
            name = member["name"]
            state = states[name]
            if state.get("turn", number) != number:
                assignments[index] = {"name": name, **state}

    @classmethod
    def _assignment_rows(cls, row, t, *, pending=()):
        """Render the spawn roster without adding synthetic answers to the delivery or export sets."""
        parts = t.get("parts") or {}
        roster = row.get("helpers") or list(parts)
        if t.get("assignment") or roster == [row.get("name")]:
            return []
        confirmed = (t.get("settings") or {}).get("confirmed") or {}
        rows = []
        for n in roster:
            x = parts.get(n) or ""
            c = confirmed.get(n) if isinstance(confirmed.get(n), dict) else {}
            status = cls._assignment_status(t, n, pending)
            if n not in parts and not c:
                rows.append({"name": n, "status": status, "total_chars": 0, "total_bytes": 0})
                continue
            code = None if c.get("status") in ACTIVE else _member_error(c)
            rows.append(
                {
                    "name": n,
                    **_routing(t, c),
                    "total_chars": len(x or ""),
                    "total_bytes": len((x or "").encode("utf-8")),
                    **({"question": _question(x, c) or x} if c.get("status") == "needs_input" else {}),
                    "status": status,
                    "partial": bool(code and x),
                    **({"error_code": code} if code else {}),
                    **({"confirmed": _compact_one(c)} if c else {}),
                    **{k: c[k] for k in ("duration_ms", "completed_at", "timing", "recovered") if k in c},
                    **{
                        k: c["diagnostics"][k]
                        for k in ("requested_timeout_ms", "timeout_overrun_ms")
                        if k in (c.get("diagnostics") or {})
                    },
                    **(
                        {
                            "context_tokens": c["context"].get("context_tokens"),
                            "compactions": c["context"].get("compactions"),
                            "context_reset": c["context"].get("context_reset", False),
                        }
                        if isinstance(c.get("context"), dict) and c["context"]
                        else {}
                    ),
                }
            )
        return rows

    def _file_roots(self, args, ctx):
        from .result_files import ResultFileError, checked_root

        roots = self.client_roots if ctx.http_client is None else None
        index = args.get("root_index", 0)
        if roots is None:
            if index:
                raise ResultFileError("Only root_index=0 is available.")
            return (checked_root(self.result_root),) if self.result_root else ()
        if not roots:
            raise ResultFileError("No local MCP workspace roots are available.")
        if not 0 <= index < len(roots):
            raise ResultFileError("Unknown workspace root index.")
        return tuple(checked_root(p) for p in (*roots[index:], *roots[:index]))

    def _result_destinations(self, args, ctx):
        from .result_files import ResultWriter, check_relative

        save, extract, dest = (args.get("save_to"), args.get("extract_files"), args.get("dest"))
        if args.get("export_artifacts"):
            conflicts = [k for k in ("save_to", "extract_files", "offset", "limit") if args.get(k)]
            if conflicts:
                raise ValidationError(
                    f"export_artifacts conflicts with {', '.join(conflicts)}. "
                    "Call agent_result again without those options."
                )
            if dest and dest != ".":
                check_relative(dest)
            roots = self._file_roots(args, ctx)
            if not roots:
                raise BridgeError("Artifact export requires a result root.", code="file_output_disabled")
            return roots
        if args.get("strip_prefix") is not None:
            raise ValidationError(
                "strip_prefix requires artifact export. Call agent_result with export_artifacts=true."
            )
        if args.get("expected_files") is not None and not extract:
            raise ValidationError(
                "expected_files needs a file operation. Call agent_result with extract_files or export_artifacts."
            )
        if extract and dest == ".":
            dest = None
        if dest and not extract:
            raise ValidationError(
                "dest is a folder for extract_files=true or export_artifacts=true. For one file, use save_to=path."
            )
        if not (save or extract):
            if args.get("overwrite"):
                raise ValidationError(
                    "overwrite needs a target. Call agent_result with save_to, extract_files or export_artifacts."
                )
            return None
        for path in (save, dest):
            if path:
                check_relative(path)
        roots = self._file_roots(args, ctx)
        if roots and (save or dest):
            writer = ResultWriter(roots[0])
            if save:
                writer.target(save, overwrite=args.get("overwrite", False))
            if dest:
                writer.target(dest, overwrite=args.get("overwrite", False), directory=True)
        return roots

    @staticmethod
    def _check_generation(row, args):
        if args.get("expected_generation_id", row["id"]) != row["id"]:
            raise ValidationError(spec_mod.error_text("generation_mismatch"), code="generation_mismatch")

    @staticmethod
    def _completion_id(row, turn, helper=None):
        # The member answer and its batch with headings are distinct even for one assignment.
        target = helper or turn.get("assignment")
        if not target and not turn.get("parts") and row.get("helpers", [row["name"]]) == [row["name"]]:
            target = row["name"]
        base = f"{row['id']}:{turn['turn']}"
        return f"{base}:{target}" if target else base

    @staticmethod
    def _result_number(row, helper, args):
        number = args.get("turn")
        expected = args.get("expected_completion_id")
        if "expected_completion_id" in args and not expected:
            raise ValidationError(spec_mod.error_text("completion_mismatch"), code="completion_mismatch")
        if args.get("last_completed") and (number or expected):
            raise ValidationError("Choose last_completed or a specific turn.")
        if not expected:
            return number
        # Compare the entire identifier. Never accept a turn from a different generation or selector.
        for t in [*row["turns"], row.get("partial_batch")]:
            if not t or (number and t["turn"] != number):
                continue
            if expected == AgentTeam._completion_id(row, t, helper):
                return t["turn"]
        for field in ("inflight", "pending_turns"):
            for key, targets in row.get(field, {}).items():
                n = int(key)
                if (number and number != n) or (helper and helper not in targets):
                    continue
                if expected == AgentTeam._completion_id(row, {"turn": n}, helper):
                    return n
        raise ValidationError(spec_mod.error_text("completion_mismatch"), code="completion_mismatch")

    def _recover_member(self, row, number, member, evidence):
        """Read only the pinned turn. A missing history entry never proves non-submission."""
        thread, remote = evidence.get("thread_id"), evidence.get("turn_id")
        if not remote and evidence.get("state") in ("prepared", "rejected"):
            return "", dict(
                status="interrupted",
                error_code="not_submitted",
                diagnostics=dict(
                    submission="rejected",
                    remote_turn_created=False,
                    retry_safe=True,
                    retryable=True,
                ),
            )
        if thread and remote:
            from .result_recovery import GeneratedImages

            images = GeneratedImages(self.artifacts.scope(row["id"], number, member))
            try:
                found = self.clients().asb._try_recover_completed_turn(
                    thread, remote, images=images, propagate_error=True, verify_history=True
                )
                if found:
                    status, text, duration, _ = found
                    info = {"status": status, "diagnostics": {"submission": "admitted", "remote_turn_created": True}}
                    if status == "running":
                        return "", info
                    if status == "completed":
                        images.finish()
                        if images.images:
                            info["artifacts"] = self.artifacts.collect(dict(row, turn=number), member, images.images)
                        if _expects_question(dict(row, turn=number), member, info):
                            info["status"] = "needs_input"
                    else:
                        info["error_code"] = "cancelled" if status == "cancelled" else "worker_failed"
                    if duration is not None:
                        info["duration_ms"] = duration
                    info["recovered"] = True
                    return text, info
            except Exception as exc:
                if not evidence.get("state") and isinstance(exc, BridgeError) and exc.code == "stream_lost":
                    # Preserve the 0.1.4 failure contract for legacy Codex records.
                    return "", dict(status="failed", error_code="stream_lost", diagnostics={"submission": "unknown"})
                # Transport errors leave the exact same read available to a later caller.
        return "", dict(
            status="interrupted",
            error_code="interrupted",
            diagnostics=dict(submission="unknown", remote_turn_created=None, retry_safe=False),
        )

    def _recover_turn(self, row, number, previous, targets):
        """Merge independently verified members with durable partial answers in original roster order."""
        key = str(number)
        evidence = previous.get("submission_evidence") or row.get("submissions", {}).get(key, {})
        if not evidence and number == row["turn"] and row.get("remote_turn") and row["helpers"] == [row["name"]]:
            evidence = {row["name"]: {"thread_id": row.get("thread_id"), "turn_id": row["remote_turn"]}}
        old = previous.get("settings") or {}
        known = old.get("confirmed") or {}
        members = set(evidence) | set(targets or ()) | set(previous.get("parts") or {})
        # Legacy records can contain only the remaining or only the finished names.
        # A spawn always targeted the entire roster. Later sends can target one helper.
        helpers = [h for h in row["helpers"] if number == 1 or not members or h in members]
        parts, confirmed = {}, {}
        for h in helpers:
            if h in known and known[h].get("status") in ("completed", "needs_input", "failed", "cancelled"):
                confirmed[h] = known[h]
                parts[h] = (previous.get("parts") or {}).get(h, previous.get("text") or "")
            else:
                parts[h], confirmed[h] = self._recover_member(row, number, h, evidence.get(h, {}))
        route = old.get("route") or row.get("route")
        settings = dict(old, route=route, confirmed=confirmed)
        record = dict(
            turn=number,
            helpers=helpers,
            settings=settings,
            route=route,
            submission_evidence=evidence,
            **{k: previous[k] for k in ("prompt", "assignment_prompts", "environment_setup") if k in previous},
        )
        if any(info.get("recovered") for info in confirmed.values()):
            record["recovered"] = True
        if evidence:
            record["timeout_s"] = next(iter(evidence.values())).get("timeout_s")
        statuses = {info["status"] for info in confirmed.values()}
        if row["helpers"] == [row["name"]]:
            info = confirmed[row["name"]]
            record.update(
                text=parts[row["name"]],
                status=info["status"],
                error_code=info.get("error_code"),
                diagnostics=info.get("diagnostics", {}),
            )
            if info.get("duration_ms") is not None:
                record["duration_ms"] = info["duration_ms"]
        else:
            failed = {h: code for h, info in confirmed.items() if (code := _member_error(info))}
            record.update(parts=parts, text=batch_text(parts, failed), status="completed")
            record.update(_batch_failure(row, number, parts, settings))
        if "running" in statuses:
            record.update(status="running", error=None, error_code=None)
        elif "interrupted" in statuses:
            safe = all(info.get("error_code") == "not_submitted" for info in confirmed.values())
            record.update(
                status="interrupted",
                error_code="not_submitted" if safe else "interrupted",
                error="The owner exited before submission. Repeat the original call."
                if safe
                else "The owner exited. Remote progress is unknown. Call agent_result with the pinned turn.",
            )
        elif record.get("error_code") and not record.get("error"):
            record["error"] = spec_mod.error_text(record["error_code"])
        return record

    def _recover_snapshot(self, row):
        partial = row.get("partial_batch") or {}
        records = {}
        if row["status"] in ACTIVE:
            for key, targets in (row.get("inflight") or {str(row["turn"]): row.get("turn_helpers")}).items():
                number = int(key)
                previous = row.get("recovering", {}).get(key) or (partial if partial.get("turn") == number else {})
                records[number] = self._recover_turn(row, number, previous, targets)
        for old in row["turns"]:
            if old["status"] == "interrupted" and old.get("error_code") != "not_submitted":
                records[old["turn"]] = self._recover_turn(row, old["turn"], old, old.get("helpers"))
        return records

    def _store_recovery(self, row, record):
        number = record["turn"]
        key = str(number)
        prior = next((t for t in row["turns"] if t["turn"] == number), None)
        if prior:
            row["turns"].remove(prior)
        row.get("submissions", {}).pop(key, None)
        if (row.get("partial_batch") or {}).get("turn") == number:
            row.pop("partial_batch")
        if record["status"] == "running":
            completed = {
                h: text
                for h, text in record.get("parts", {}).items()
                if record["settings"]["confirmed"][h]["status"] not in ("running", "interrupted")
            }
            if completed:
                settings = record["settings"]
                visible = {h: settings["confirmed"][h] for h in completed}
                row["partial_batch"] = dict(
                    turn=number,
                    partial=True,
                    parts=completed,
                    status="completed",
                    text="",
                    settings=dict(settings, confirmed=visible),
                )
            row.setdefault("recovering", {})[key] = record
            row.setdefault("inflight", {})[key] = [
                h for h, info in record["settings"]["confirmed"].items() if info["status"] == "running"
            ]
        else:
            row.get("inflight", {}).pop(key, None)
            row.get("recovering", {}).pop(key, None)
            row["turns"].append(record)
            row["turns"].sort(key=lambda t: t["turn"])
            if record.get("error_code") == "not_submitted":
                evidence = next(iter(record["submission_evidence"].values()))
                reserved = evidence.get("request_key")
                if reserved and reserved in row["requests"]:
                    receipt = row.get("send_receipts", {}).pop(reserved, {})
                    row["requests"].remove(reserved)
                    record.update(request_key_reusable=True, retry_target=receipt.get("name", row["name"]))
                    if number == 1 or receipt.get("retry_spawn"):
                        row["retry_spawn"] = reserved
                        record["retry_spawn"] = True
        for h, info in record["settings"]["confirmed"].items():
            state = row.get("assignment_status", {}).get(h)
            if state and state["status"] in ACTIVE:
                state.update(status=info["status"])
        if row.get("inflight"):
            row.update(status="running", phase="recovering", error=None, error_code=None)
        elif row["status"] not in ("cleanup_pending", "archiving"):
            latest = next(t for t in reversed(row["turns"]) if not t.get("follow_up"))
            row.update(
                status=latest["status"],
                phase=latest["status"],
                error=latest.get("error"),
                error_code=latest.get("error_code"),
                settings=latest.get("settings"),
            )

    def _follow_recovery(self, row, record):
        """Reattach observers without repeating admission, tool calls or remote cancellation."""
        from .asb import watch_turns

        name, number = row["name"], record["turn"]
        job = (name, number)
        stop = threading.Event()
        targets = set(row["inflight"][str(number)])
        evidence = record["submission_evidence"]
        identities = [(evidence[h]["thread_id"], evidence[h]["turn_id"]) for h in targets]
        client = self.clients().asb

        def observe():
            latest = record

            def commit():
                if stop.is_set():
                    return
                current = self._load(self._path(name))
                if current["id"] == row["id"] and current["owner"] == self.session:
                    self._store_recovery(current, latest)
                    self._save(current)
                    if latest["status"] != "running":
                        self.jobs.pop(job, None)
                        self.job_workers.pop(job, None)

            try:
                with watch_turns(client, identities) as changed:
                    interval = 1
                    while not stop.is_set():
                        until = time.monotonic() + interval
                        while not changed.wait(0.2) and time.monotonic() < until and not stop.is_set():
                            pass
                        changed.clear()
                        if stop.is_set():
                            break
                        updated = self._recover_turn(row, number, latest, latest["helpers"])
                        if updated != latest:
                            latest = updated
                            self._persist(job, commit)
                            if latest["status"] != "running":
                                break
                        interval = min(5, interval * 2)
            finally:
                with self.lock.acquire(timeout=-1):
                    if self.jobs.get(job, (None,))[0] is stop:
                        self.jobs.pop(job, None)
                        self.job_workers.pop(job, None)

        thread = threading.Thread(target=observe, name="recover-" + name, daemon=True)
        self.jobs[job] = (stop, thread, targets)
        self.job_workers[job] = len(targets)
        thread.start()

    def _result_snapshot(self, name, helper, args):
        """Recheck a pinned interrupted result outside the team lock, then merge into the same generation."""
        path = self._path(name)
        with self.lock:
            if not path.exists():
                raise self._unknown(name)
            row = self._load(path)
            self._check_generation(row, args)
            requested = self._result_number(row, helper, args)
            old = next(
                (
                    t
                    for t in reversed(row["turns"])
                    if (requested is None or t["turn"] == requested)
                    and t.get("follow_up") != "dropped"
                    and (not helper or self._includes(row, t, helper))
                ),
                None,
            )
            if not old or old["status"] != "interrupted" or old.get("error_code") == "not_submitted":
                return row, self._queued_targets(row)
        record = self._recover_turn(row, old["turn"], old, old.get("helpers"))
        with self.lock:
            if not path.exists():
                raise self._unknown(name)
            current = self._load(path)
            if current["id"] != row["id"]:
                raise BridgeError("Worker changed during recovery. Call agent_list.", code="busy")
            if (
                current["owner"] == row["owner"]
                and old in current["turns"]
                and record != old
                and (record["status"] != "running" or current["owner"] == self.session)
            ):
                self._store_recovery(current, record)
                self._save(current)
                if record["status"] == "running":
                    self._follow_recovery(current, record)
            return current, self._queued_targets(current)

    def _result(self, name, helper, args, ctx):
        roots = self._result_destinations(args, ctx)
        path = self._path(name)
        if args.get("all") and helper:
            raise ValidationError("Use the batch name for all=true.")
        row, queued = self._result_snapshot(name, helper, args)
        if args.get("last_successful"):
            conflicts = set(args) - {"name", "expected_generation_id", "last_successful", "all"}
            if args.get("extract_files"):
                conflicts -= {"extract_files", "expected_files", "dest", "overwrite", "root_index", "verbose"}
            if conflicts:
                raise ValidationError(
                    f"last_successful conflicts with {', '.join(sorted(conflicts))}. "
                    "Call agent_result with name and last_successful=true."
                )
            if not args.get("extract_files"):
                return self._last_successful(row, helper)
            requested = self._extractable_number(row, helper, args)
        else:
            requested = self._result_number(row, helper, args)
        default_summary = not requested and not args.get("last_completed") and roots is None
        with self.lock:
            active = [
                int(n)
                for n, targets in row.get("inflight", {}).items()
                if not helper or helper in self._waiting(row, n, targets)
            ]
            active.extend(n for n, targets in queued.items() if not helper or helper in targets)
            exporting = roots is not None
            finished = list(row["turns"])
            if helper and row.get("partial_batch"):
                finished.append(row["partial_batch"])
            if not requested and row.get("dropped_turns") and not args.get("last_completed"):
                visible = [
                    item["turn"]
                    for item in finished
                    if item.get("follow_up") != "dropped" and (not helper or self._includes(row, item, helper))
                ]
                requested = max([*visible, *active], default=None)
            if active and (
                requested in active
                or (exporting and not requested and not args.get("last_completed"))
                or (requested is None and not any(not helper or self._includes(row, item, helper) for item in finished))
            ):
                number = requested or min(active)
                target = helper or name
                partial = row.get("partial_batch") or {}
                progress = row.get("recovering", {}).get(str(number))
                if not progress:
                    progress = partial if partial.get("turn") == number else {}
                pending = queued.get(number, row.get("inflight", {}).get(str(number), ()))
                assignments = [] if helper else self._assignment_rows(row, progress, pending=pending)
                if default_summary and assignments:
                    self._current_assignments(row, number, assignments)
                absent = self._absent(row)
                return {
                    "name": target,
                    **({"assignments": assignments} if assignments else {}),
                    **({"batch": name} if helper else {}),
                    "turn": number,
                    "generation_id": row["id"],
                    **(
                        {
                            "pending_turns": sorted(active),
                            "written": [],
                            "suggested_action": "No files written. Call agent_wait or pin a completed turn.",
                        }
                        if exporting
                        else {}
                    ),
                    **({"dropped_turns": row["dropped_turns"]} if row.get("dropped_turns") else {}),
                    "status": "queued" if number in queued else "running",
                    "phase": row["phase"],
                    "retry_after_s": row.get("retry_after_s") or 2,
                    "next_call": {"tool": "agent_adopt", "arguments": {"name": name}}
                    if absent
                    else {"tool": "agent_wait", "arguments": {"names": [target]}},
                    **({"suggested_action": f"The owner exited. Call agent_adopt(name={name!r})."} if absent else {}),
                    **_routing(row),
                }
            if helper is not None:
                t = self._helper_turn(row, helper, requested)
            else:
                t = next(
                    (item for item in reversed(row["turns"]) if requested is None or item["turn"] == requested), None
                )
                if t is None:
                    raise ValidationError("No completed result for that turn.")
        if args.get("export_artifacts"):
            from .result_files import ResultWriter

            if t["status"] not in ("completed", "needs_input") and not (
                args.get("allow_partial") and _failure_fields(t)
            ):
                raise ValidationError("Select a completed result to export.")
            out = self._page(row, t, full_settings=False, verbose=args.get("verbose", False))
            dest = args.get("dest")
            out["result_root"] = str(roots[0])
            out["written"] = self.artifacts.export(
                out,
                ResultWriter(roots[0]),
                None if dest == "." else dest,
                args.get("overwrite", False),
                strip_prefix=args["strip_prefix"].rstrip("/") if args.get("strip_prefix") is not None else None,
                expected_files=args.get("expected_files"),
            )
            if not args.get("verbose"):
                out.pop("text")
                out.pop("capped_at", None)
                out.update(text_omitted=True, eof=True, next_offset=None)
        elif roots is not None:
            self._validate_page(t.get("text") or "", args.get("offset", 0), args.get("limit"))
            out = self._save_result(row, t, args, ctx, roots)
        else:
            out = self._page(row, t, args.get("offset", 0), args.get("limit"), verbose=args.get("verbose") is True)
        if default_summary:
            newer = any(n > t["turn"] for n in active)
            if newer or (active and out.get("assignments")):
                out.update(
                    pending_turns=sorted(active),
                    suggested_action="Call agent_wait for newer work. Use last_completed=true to read this turn."
                    if newer
                    else "A sibling turn is still running. Call agent_wait.",
                    next_call={"tool": "agent_wait", "arguments": {"names": [helper or name]}},
                )
                if newer:
                    out["newer_pending"] = True
        if helper is not None:
            out.update(name=helper, batch=row["name"])
        targets = self._completion_targets(row, t)
        if args.get("ack"):
            # Rendering and exports run outside team.lock. Recheck the generation and
            # use the latest receipts before the conditional write.
            with self.lock:
                if not path.exists():
                    raise self._unknown(name)
                current = self._load(path)
                if current["id"] != row["id"]:
                    raise ValidationError(spec_mod.error_text("generation_mismatch"), code="generation_mismatch")
                claim = "expected_completion_id" in args
                out["acknowledged"] = self._collect([(current, t, targets, out)], ctx, [], claim=claim)
        else:
            delivery_ledger.describe(row, t["turn"], targets, out)
            if default_summary and out.get("assignments"):
                self._current_assignments(row, t["turn"], out["assignments"])
                for member in out["assignments"]:
                    if member.get("turn") and member["status"] == "interrupted":
                        out.update(
                            retry_safe=False,
                            suggested_action="A sibling turn remains unresolved. Call the pinned agent_result.",
                            next_call=read_call(row, member["name"], member["turn"], verbose=True),
                        )
                        break
        return out

    @staticmethod
    def _parse_files(row, t, args):
        from .result_files import MAX_PARSE_CHARS, ResultFileError, check_extraction_paths, file_blocks

        parsed, spans = [], []
        failure = _failure_fields(t)

        confirmed = (t.get("settings") or {}).get("confirmed") or {}
        answers = t.get("parts") or {t.get("assignment") or row["name"]: t["text"]}
        if sum(len(body) for body in answers.values()) > MAX_PARSE_CHARS:
            raise ResultFileError("Combined answer exceeds the extraction limit.")
        for helper, body in answers.items():
            info = confirmed.get(helper, {})
            if _member_error(info):
                if failure and args.get("allow_partial"):
                    continue
                raise ResultFileError(f"Assignment {helper!r} did not complete. Extract successful helpers by name.")
            try:
                blocks = file_blocks(body)
            except ResultFileError as exc:
                raise ResultFileError(f"Assignment {helper!r}: {exc}", code=exc.code) from exc
            for block in blocks:
                parsed.append((block.path, block.content))
                spans.append({"name": helper, "start": block.start, "end": block.end})
        if not parsed:
            return parsed, spans
        expected = args.get("expected_files")
        check_extraction_paths(parsed, spans, args)
        if expected is not None and sorted(expected) != sorted(path for path, _ in parsed):
            found = {path for path, _ in parsed}
            missing = sorted(set(expected) - found)[:20]
            extra = sorted(found - set(expected))[:20]
            raise ResultFileError(
                f"Extracted paths do not match expected_files (missing: {missing}, extra: {extra}"
                "). No files written. Check expected_files and repeat agent_result."
            )
        return parsed, spans

    @classmethod
    def _artifact_validation(cls, row, answer, args):
        from .result_files import ResultFileError

        try:
            parsed, _ = cls._parse_files(row, answer, args)
        except ResultFileError:
            return "invalid"
        return "valid" if parsed else "no_files"

    def _extractable_number(self, row, helper, args):
        turns = list(row["turns"])
        if helper and row.get("partial_batch"):
            turns.append(row["partial_batch"])
        for t in sorted(turns, key=lambda t: t["turn"], reverse=True):
            if helper and not self._includes(row, t, helper):
                continue
            answer = self._member_answer(t, helper) if helper else t
            if answer["status"] == "completed" and self._artifact_validation(row, answer, args) == "valid":
                return t["turn"]
        raise ValidationError("No completed turn has matching valid files. Call agent_result without extract_files.")

    def _last_successful(self, row, helper):
        """Read successes by turn number, including a finished member of a still-active batch."""
        members = [helper] if helper else row["helpers"]
        turns = list(row["turns"])
        if row.get("partial_batch"):
            turns.append(row["partial_batch"])
        turns.sort(key=lambda t: t["turn"], reverse=True)
        answers = []
        left = self.max_chars
        for index, member in enumerate(members):
            for t in turns:
                if row["helpers"] == [row["name"]]:
                    answer = t
                elif self._includes(row, t, member):
                    answer = self._member_answer(t, member)
                else:
                    continue
                if answer["status"] != "completed":
                    continue
                text = answer.get("text") or ""
                end = min(len(text), left // (len(members) - index))
                answers.append(
                    {
                        "name": member,
                        "turn": t["turn"],
                        "completion_id": self._completion_id(row, answer),
                        "status": "completed",
                        "artifact_validation": self._artifact_validation(row, answer, {}),
                        "text": text[:end],
                        "total_chars": len(text),
                        "total_bytes": len(text.encode("utf-8")),
                        "eof": end == len(text),
                        "next_offset": end if end < len(text) else None,
                    }
                )
                delivery_ledger.describe(row, t["turn"], [member], answers[-1])
                left -= end
                break
            else:
                answers.append({"name": member, "status": "no_success"})
        return {"name": row["name"], "generation_id": row["id"], "assignments": answers}

    def _save_result(self, row, t, args, ctx, roots=None):
        """Extract for a remote client or write under an explicitly available root."""
        from .result_files import ResultFileError, ResultWriter, client_files

        if roots is None:
            roots = self._result_destinations(args, ctx)
        if not roots:
            if ctx.http_client is None:
                raise ValidationError("Saving results is disabled on this server (no result root).")
            if args.get("save_to"):
                raise BridgeError(spec_mod.ERROR_CODES["file_output_disabled"], code="file_output_disabled")
        partial_save = False
        if failure := _failure_fields(t):
            if not args.get("allow_partial"):
                raise ValidationError(failure["error"], code=failure["error_code"], details=failure)
            partial_save = True
            if args.get("extract_files") and failure["status"] == "failed":
                raise ResultFileError(
                    f"Every assignment of turn {t['turn']} failed. There is nothing to extract. "
                    "Call agent_result without export options to inspect member_actions."
                )
            if args.get("save_to") and not _has_answer_text(t):
                # Headings and failure labels only: refuse, and return the failure itself as the diagnostics.
                raise ValidationError(
                    f"No assignment of turn {t['turn']} produced answer text, so the draft would hold only "
                    "headings and failure labels. Call agent_result without save_to to inspect member_actions.",
                    details=failure,
                )
        confirmed = (t.get("settings") or {}).get("confirmed") or {}
        terminal = not _member_error(t) and not any(_member_error(info) for info in confirmed.values())
        if not failure and not terminal:
            partial_save = args.get("save_to") and args.get("allow_partial") and not args.get("extract_files")
        if not t.get("text") or (not terminal and not partial_save):
            advice = self._turn_advice(row, t, verbose=args.get("verbose", False))
            details = {
                k: advice[k]
                for k in (
                    "next_call",
                    "retry_safe",
                    "retryable",
                    "request_key_reusable",
                    "retry_after_ms",
                    "suggested_action",
                )
                if k in advice
            }
            raise ValidationError(_no_export_reason(t, args, advice), details=details if not t.get("text") else None)
        sliced = args.get("save_to") and ("limit" in args or args.get("offset", 0) > 0)
        offset = args.get("offset", 0) if sliced else 0
        page = self._page(
            row,
            t,
            offset,
            args.get("limit") if sliced else None,
            full_settings=False,
            verbose=args.get("verbose") is True,
        )
        page["result_root"] = str(roots[0]) if roots else None
        chunk = page.pop("text")
        if args.get("save_to"):
            page["save_scope"] = "page_only" if sliced else "full_answer"
        if args.get("extract_files"):
            page["extract_scope"] = "full_answer"
        if not sliced:
            page.pop("capped_at", None)
            page.pop("next_offset")
            page["eof"] = True
        spans = []
        parsed = []
        if sliced and not chunk:
            raise ValidationError(
                f"Offset {offset} is at the end of the result ({offset} characters). "
                f"Call agent_result with offset 0 to {offset - 1} to save text.",
                details={"total_chars": offset, "total_bytes": page["total_bytes"]},
            )
        if partial_save and not terminal:
            page["partial"] = True
        if args.get("extract_files"):
            parsed, spans = self._parse_files(row, t, args)
            if not parsed:
                raise ResultFileError("No files found in the answer. Ask the worker to emit FILE blocks.")
            page["artifact_validation"] = "valid"
        if args.get("save_to"):
            content = chunk if sliced else t["text"]
            spans.append({"name": t.get("assignment") or row["name"], "start": offset, "end": offset + len(content)})
        if not roots:
            files = client_files(parsed, base=args.get("dest"))
            for item, span in zip(files, spans, strict=True):
                item["source_span"] = span
            return {**page, "text_omitted": True, "files": files}
        writer = ResultWriter(roots[0])
        if ctx.progress_token is not None:
            ctx.emit_progress(0, 1, f"Writing under {roots[0]}")
        overwrite = args.get("overwrite") is True
        # A multi-file export checks all targets before writing. Keep competing exports
        # to the same root together without holding the worker registry during file I/O.
        destination = hashlib.sha256(os.fsencode(os.path.normcase(roots[0]))).hexdigest()
        try:
            with FileLock(str(self.root / f"export-{destination}.lock"), timeout=5):
                if ctx.cancel_event.is_set():
                    raise CancelledError
                if args.get("dest") not in (None, "."):
                    parsed = [(f"{args['dest']}/{path}", body) for path, body in parsed]
                if args.get("save_to"):
                    parsed.append((args["save_to"], content))
                written = writer.write_many(parsed, overwrite=overwrite)
        except Timeout:
            raise BridgeError("Result destination busy. Retry shortly.", code="busy") from None
        except ResultFileError:
            raise
        except OSError as exc:
            raise ResultFileError(f"Write failed: {type(exc).__name__}.") from exc
        for item, span in zip(written, spans, strict=True):
            item["source_span"] = span
        return {**page, "text_omitted": True, "written": written}

    def version_info(self):
        """This server's version and spec hash, and the checkout skill's stamp when it differs."""
        from . import __version__

        mine = spec_hash()
        out = {"server_version": f"{__version__}+{mine}"}
        stamp = spec_mod.skill_stamp()
        if stamp != mine:
            out["advisory"] = (
                f"The server runs spec {mine}. Its checkout skill has stamp {stamp}. "
                "Please restart or reconnect the MCP server. Compare your client skill with server_version. "
                "Refresh with `dot_bridge install-skill --target codex --force` or "
                "`dot_bridge install-skill --target claude-code --force`. Repeat remote-mcp for remote Codex."
            )
        return out

    @staticmethod
    def _completion_targets(row, turn):
        if turn.get("assignment"):
            return [turn["assignment"]]
        if turn.get("partial") or (turn["status"] == "completed" and turn.get("parts")):
            return list(turn["parts"])
        # Failed or interrupted batches can include both finished parts and
        # outstanding helpers whose terminal state is recorded on the batch.
        helpers = turn.get("helpers") or row.get("helpers") or [row["name"]]
        return list(dict.fromkeys([*(turn.get("parts") or {}), *helpers]))

    def _collect(self, pages, ctx, updates, *, claim=False):
        """Reserve first deliveries and commit pinned claims under the profile file lock."""
        if ctx.cancel_event.is_set():
            raise CancelledError
        consumed = []
        pending = {}
        dirty = {}
        label = short_hash(self.session)
        for row, turn, targets, page in pages:
            positions = [delivery_ledger.cursor(row, turn, member) for member in targets]
            reservations = delivery_ledger.reserve(row, positions, page, label, claim=claim)
            if reservations is None:
                return False
            consumed.extend(positions)
            if reservations:
                pending.setdefault((row["id"], row["name"]), {}).update(reservations)
            if page.get("claimed") or any(created for _, created in reservations.values()):
                dirty[row["name"]] = row
        try:
            for name, row in dirty.items():
                # A reader may not own this worker. Do not advance its heartbeat.
                _atomic_write_json(self._path(name), row)
        except OSError as exc:
            self._settle_delivery([], pending, [], False)
            raise BridgeError(
                "Cannot save delivery receipts. Check local storage before retrying agent_wait or agent_result.",
                code="registry_unavailable",
            ) from exc
        delivery = _delivery.get()
        if delivery is None:
            self._settle_delivery(consumed, pending, updates, True)
        elif consumed or updates:
            self._reserved.update(consumed)
            delivery.append((self, consumed, pending, ctx.cancel_event, updates))
        return True

    def _settle_delivery(self, consumed, pending, updates, success):
        if success:
            self.seen.update(consumed)
            for stream, event in updates:
                stream.commit(event)
        for (generation, name), reservations in pending.items():
            try:
                path = self._path(name)
                if not path.exists():
                    continue
                row = self._load(path)
                if row["id"] == generation and delivery_ledger.settle(row, reservations, success):
                    _atomic_write_json(path, row)
            except (OSError, BridgeError):
                # The transport already finished. Let this session retry the
                # pending confirmation without advertising another first delivery.
                if success:
                    self.seen.difference_update(reservations)

    def _undelivered_turns(self, row, member=None):
        """Roster and close share the same profile-wide confirmation test."""
        return [
            t["turn"]
            for t in [*row["turns"], row.get("partial_batch")]
            if t
            and any(
                not delivery_ledger.confirmed(row, t, h)
                for h in self._completion_targets(row, t)
                if member is None or h == member
            )
        ]

    def _unread(self, row, wanted=None):
        """A single session cursor per generation, turn and target across all selectors."""
        turns = row["turns"]
        if row.get("partial_batch"):
            turns = sorted([*turns, row["partial_batch"]], key=lambda t: t["turn"])
        for turn in turns:
            if turn.get("follow_up") == "dropped" and any(int(n) < turn["turn"] for n in row.get("inflight", {})):
                break
            targets = self._completion_targets(row, turn)
            remaining = [
                h
                for h in targets
                if (wanted is None or h in wanted)
                and (position := delivery_ledger.cursor(row, turn, h)) not in self.seen
                and position not in self._reserved
            ]
            # Keep the aggregate answer and settings when every part is still unread.
            targeted = len(turn.get("helpers") or ()) == 1 and turn["helpers"] != [row["name"]]
            if wanted is None and not targeted and not turn.get("partial") and remaining == targets:
                yield row, turn, None, remaining
            else:
                for helper in remaining:
                    if self._includes(row, turn, helper):
                        yield row, turn, helper, [helper]

    @staticmethod
    def _waiting(row, number, helpers):
        partial = row.get("partial_batch")
        if partial and partial["turn"] == int(number):
            return [h for h in helpers if h not in partial["parts"]]
        return helpers

    def _queued_targets(self, row):
        queued = {int(n): helpers for n, helpers in row.get("pending_turns", {}).items()}
        if row["owner"] == self.session:
            for helper, item in self.pending.get(row["name"], {}).items():
                queued.setdefault(item[3], [helper] if helper else row["helpers"])
        return queued

    def check_wait_timeout(self, value):
        if isinstance(value, (int, float)) and not 0 <= value <= self.max_wait:
            raise ValidationError(
                f"Wait timeout must be between 0 and {self.max_wait} seconds. Call agent_wait again to keep waiting."
            )

    def _observe(self, action, args, ctx):
        asked = args.get("timeout_s", args.get("timeout", self.max_wait))
        self.check_wait_timeout(asked)
        started = getattr(ctx, "received_at", None)
        end = (started if isinstance(started, float) else time.monotonic()) + asked
        verbose = args.get("verbose") is True
        previous = {}
        next_progress = 0.0
        coalesce_until = None
        names = args.get("names")
        watch = args.get("activity") or "cursor" in args
        while True:
            observed = self._changes.sequence
            if ctx.cancel_event.is_set():
                raise CancelledError
            # A contended file lock normally polls for five seconds. Bound even a zero-time poll
            # and leave the inbox unread on failure, so a later wait can still collect the answers.
            try:
                guard = self.lock.acquire(timeout=0 if action == "wait" else self.lock.timeout)
            except Timeout:
                remaining = end + 0.2 - time.monotonic()
                if action != "wait" or remaining <= 0:
                    raise BridgeError("Worker registry busy. Retry shortly.", code="busy") from None
                ctx.cancel_event.wait(min(0.02, remaining))
                continue
            with guard:
                if ctx.cancel_event.is_set():
                    raise CancelledError
                rows, incomplete = self._scan_rows()
                disclosure = (
                    {
                        "registry_incomplete": True,
                        "registry_note": f"{incomplete} unreadable worker record(s) skipped; kept for recovery.",
                    }
                    if incomplete
                    else {}
                )
                rows.sort(key=lambda r: r["created_at"])
                queue = self._queue_from_rows(rows)
                if args.get("mine"):
                    rows = [r for r in rows if r["owner"] == self.session]
                if action == "list":
                    from .env_access import AuditLog, agent_lifecycle

                    history = (
                        AuditLog(self.root.parent.parent).tail(4096)
                        if any(r.get("container_started_s") for r in rows)
                        else []
                    )
                    roster = [
                        {**self._view(r, queue=queue), **agent_lifecycle(self.root.parent.parent, r, history)}
                        for r in rows
                    ]
                    out = {
                        **disclosure,
                        "agents": roster,
                        "next_wait_hint_seconds": 2 if any(r["status"] in ACTIVE for r in rows) else 0,
                    }
                    if args.get("compact"):
                        fields = (
                            "name",
                            "turn",
                            "status",
                            "phase",
                            "inputs_ready",
                            "exec_ready",
                            "queue_reason",
                            "queued_s",
                            "queue_timeout_s",
                            "queued_follow_ups",
                            "staging",
                            "queue_position",
                            "queue_estimate_s",
                            "retry_after_s",
                            "unread",
                            "undelivered",
                            "helpers",
                            "window_policy",
                            "resolved_context_window",
                            "windows",
                            "mine",
                            "owner_host",
                            "age_s",
                            "recovery",
                            "next_call",
                            "dropped_turns",
                            "released",
                            "release_warning",
                            "lifecycle",
                            "assignment_status",
                            "generation_id",
                            "closing",
                            "error",
                            "error_code",
                            "failed_members",
                            "failed_count",
                            "partial",
                            "idle_s",
                            "settings_warning",
                            "settings_mismatch",
                        )
                        out["agents"] = []
                        for row, view in zip(rows, roster, strict=True):
                            short = {k: view[k] for k in fields if k in view}
                            if row["status"] in ACTIVE and row.get("turn_started_s"):
                                short["elapsed_s"] = max(0, int(time.time() - row["turn_started_s"]))
                            elif row.get("turns"):
                                short["duration_ms"] = row["turns"][-1].get("duration_ms")
                            out["agents"].append(short)
                    return out
                by_name = {r["name"]: r for r in rows}
                # An assignment name selects its own answers from its batch (agent_result/send accept it too).
                wanted_helpers: dict[str, set] = {}
                for n in names or ():
                    if n in by_name:
                        continue
                    for r in rows:
                        helpers = r.get("helpers") or []
                        if n in helpers and helpers != [r["name"]]:
                            wanted_helpers.setdefault(r["name"], set()).add(n)
                selected = [
                    r
                    for r in rows
                    if (r["name"] in names or r["name"] in wanted_helpers if names else r["owner"] == self.session)
                ]
                known = {r["name"] for r in selected if r["name"] in (names or ())}
                known |= {h for hs in wanted_helpers.values() for h in hs}
                missing = set(names or ()) - known
                closed = sorted(n for n in missing if n in self.closed_names or self._tombstone(n))
                unknown = sorted(missing.difference(closed))
                if unknown:
                    valid = [n for n in names if n in known or n in closed]
                    if not valid:
                        raise self._unknown(unknown[0])
                    raise BridgeError(
                        f"Unknown workers: {', '.join(unknown)}. Check agent_list for spellings. "
                        f"Call agent_wait with names={json.dumps(valid, separators=(',', ':'))}.",
                        code="unknown_id",
                        details={"valid_names": valid, "unknown": unknown},
                    )
                unread = []
                for r in selected:
                    targets = None if not names or r["name"] in names else wanted_helpers[r["name"]]
                    unread.extend(self._unread(r, targets))
                active = []
                for r in selected:
                    if (r["status"] not in ACTIVE and not r.get("pending_turns")) or self._absent(r):
                        continue
                    if names and r["name"] not in names and r.get("inflight"):
                        waiting = {h for n, helpers in r["inflight"].items() for h in self._waiting(r, n, helpers)}
                        for targets in self._queued_targets(r).values():
                            waiting.update(targets)
                        if wanted_helpers[r["name"]].isdisjoint(waiting):
                            continue
                    active.append(r)
                # Allow one normal poll for simultaneous completions to become a single
                # aggregate. Never wait for a slow sibling or extend the caller's deadline.
                questions = any(
                    t["status"] == "needs_input"
                    or any(
                        ((t.get("settings") or {}).get("confirmed") or {}).get(h, {}).get("status") == "needs_input"
                        for h in targets
                    )
                    for _, t, _, targets in unread
                )
                collect = bool(unread) and (not args.get("all") or questions)
                if (
                    collect
                    and not questions
                    and not watch
                    and all(t.get("partial") and (not names or r["name"] in names) for r, t, _, _ in unread)
                ):
                    coalesce_until = coalesce_until or time.monotonic() + 0.1
                    collect = time.monotonic() >= coalesce_until
                updates = []
                if watch:
                    for r in selected:
                        stream = self._activity.get(r["name"])
                        if stream and r["owner"] == self.session:
                            targets = None if not names or r["name"] in names else wanted_helpers[r["name"]]
                            updates.extend(
                                (stream, e) for e in stream.read(args.get("cursor"), targets, include_gaps=True)
                            )
                    updates.sort(key=lambda pair: pair[1]["cursor"])
                    updates = updates[:64]
                if not active or time.monotonic() >= end or collect or updates:
                    roster = [self._view(r, queue=queue) for r in selected]
                    ready = []
                    left = self.max_chars
                    pages = []
                    for row, t, h, targets in unread:
                        if not left:
                            break
                        include_text = args.get("include_text", True)
                        answer = t if h is None else self._helper_turn(row, h, t["turn"])
                        page = self._page(
                            row,
                            answer,
                            limit=left,
                            verbose=verbose,
                            waited=True,
                            full_settings=None if include_text else False,
                        )
                        if h is not None:
                            page.update(name=h, batch=row["name"])
                            if failure := _failure_fields(t):
                                page["batch_outcome"] = failure
                        pages.append((row, t, targets, page))
                        if include_text:
                            left -= len(page["text"])
                        else:
                            preview = page.pop("text")[: spec_mod.WAIT_PREVIEW_CHARS]
                            page.pop("next_offset")
                            page["text_omitted"] = True
                            parts = page.get("assignments", [])
                            for index, item in enumerate([page, *parts]):
                                text = preview if not index else (answer.get("parts") or {}).get(item["name"]) or ""
                                cap = min(spec_mod.WAIT_PREVIEW_CHARS, left // (len(parts) + 1 - index))
                                item["first_line"] = text[:cap].splitlines()[0] if text and cap else ""
                                left -= len(item["first_line"])
                        ready.append(page)
                    delivered = {item.get("batch") or item["name"] for item in ready}
                    pending = []
                    for r in active:
                        batch = r["name"]
                        delivered.discard(batch)
                        targets = None if not names or batch in names else wanted_helpers[batch]
                        for number, helpers in r.get("inflight", {}).items():
                            waiting = self._waiting(r, number, helpers)
                            visible = [h for h in waiting if targets is None or h in targets]
                            if visible:
                                pending.append({"name": batch, "turn": int(number), "helpers": visible})
                        for number, helpers in self._queued_targets(r).items():
                            visible = [h for h in helpers if targets is None or h in targets]
                            if visible:
                                pending.append({"name": batch, "turn": number, "helpers": visible})
                    out = {**disclosure, "pending": pending}
                    out["next_wait_hint_seconds"] = 2 if pending or len(unread) > len(ready) else 0
                    out["agents"] = [
                        {
                            k: r[k]
                            for k in (
                                "name",
                                "status",
                                "route",
                                "fallback",
                                "phase",
                                "turn",
                                "mine",
                                "helpers",
                                "window_policy",
                                "resolved_context_window",
                                "windows",
                                "queue_position",
                                "queue_estimate_s",
                                "assignment_status",
                                "inputs_ready",
                                "exec_ready",
                                "queue_reason",
                                "queued_s",
                                "queue_timeout_s",
                                "queued_follow_ups",
                                "staging",
                                "retry_after_s",
                                "guarantees",
                                "generation_id",
                                "closing",
                                "error",
                                "error_code",
                                "failed_members",
                                "failed_count",
                                "partial",
                                "note",
                                "idle_s",
                                "settings_warning",
                                "settings_mismatch",
                            )
                            if k in r
                        }
                        for r in roster
                        if r["name"] not in delivered
                        and (not names or r["name"] in names or r["name"] in wanted_helpers)
                    ]
                    for agent in out["agents"]:
                        selected_helpers = wanted_helpers.get(agent["name"])
                        if selected_helpers and agent["name"] not in names:
                            for field in ("settings_warning", "settings_mismatch"):
                                filtered = {k: v for k, v in agent.pop(field, {}).items() if k in selected_helpers}
                                if filtered:
                                    agent[field] = filtered
                        if selected_helpers and agent["name"] not in names and "assignment_status" in agent:
                            agent["assignment_status"] = {
                                h: v for h, v in agent["assignment_status"].items() if h in selected_helpers
                            }
                            own = list(agent["assignment_status"].values())
                            if len(own) == 1 and own[0].get("phase"):
                                # A wait that selects one member shows its own phase; the batch's stays apart.
                                agent["batch_phase"] = agent.get("phase")
                                agent["phase"] = own[0]["phase"]
                                if "idle_s" in own[0]:
                                    agent["idle_s"] = own[0]["idle_s"]
                                elif "idle_s" in agent:
                                    del agent["idle_s"]
                    if ctx.cancel_event.is_set():
                        raise CancelledError
                    if watch:
                        out["activity"] = [
                            e
                            if args.get("include_text", True) or e["kind"] in ("phase", "gap")
                            else {k: v for k, v in e.items() if k != "message"}
                            for _, e in updates
                        ]
                        out["next_cursor"] = updates[-1][1]["cursor"] if updates else args.get("cursor", observed)
                    self._collect(pages, ctx, updates)
                    if ready:
                        # Keep the legacy envelope for fresh waits. Each page has its own receipt.
                        repeat = any(page["delivery"] == "redelivered" for page in ready)
                        out["delivery"] = "redelivered" if repeat else "collected"
                    return dict(out, ready=ready, unknown=unknown, closed=closed)
                messages = []
                if ctx.progress_token is not None and time.monotonic() >= next_progress:
                    for row in active:
                        name = row["name"]
                        key = (row["id"], row["turn"])
                        phase, cursor = previous.get(key, (None, 0))
                        activity = self._activity.get(name)
                        view = self._queue_view(row, self._queue_from_rows(rows))
                        current_phase = view.get("phase", row["phase"])
                        if phase != current_phase:
                            # A fast admission can precede the first poll. Distinguish the active
                            # worker from the client still waiting for its answer.
                            if (
                                current_phase == "working"
                                and row.get("backend") == "dots"
                                and row.get("route") != ROUTE_COORDINATOR
                            ):
                                messages.append(f"{name} working | waiting for Dot workers to finish")
                            else:
                                messages.append(f"{name} {current_phase}")
                        for helper, state in view.get("assignment_status", {}).items():
                            if (
                                name in wanted_helpers
                                and name not in (names or ())
                                and helper not in wanted_helpers[name]
                            ):
                                continue
                            if "queue_position" in state:
                                messages.append(
                                    f"{helper} queued queue_position={state['queue_position']} "
                                    f"queued_s={state['queued_s']} queue_reason={state['queue_reason']}"
                                )
                            elif ctx.http_client is not None and phase != current_phase:
                                messages.append(f"{helper} {state['status']}")
                        if activity and row["owner"] == self.session and args.get("include_text", True):
                            cursor, previews = activity.since(cursor, wanted_helpers.get(name))
                            messages.extend(previews)
                        previous[key] = current_phase, cursor
            if messages:
                # Keep every assignment visible even when the first worker fills its preview.
                if ctx.http_client is not None or len(" | ".join(messages)) > 256:
                    for message in messages:
                        ctx.emit_progress(1, None, message[:256])
                else:
                    ctx.emit_progress(1, None, " | ".join(messages)[:256])
                next_progress = time.monotonic() + 1
            self._changes.wait(observed, max(0, min(0.1, end - time.monotonic())))

    def _rows(self, *, scheduling=False):
        return self._scan_rows(scheduling=scheduling)[0]

    def _scan_rows(self, *, scheduling=False):
        """(rows, unreadable): rows this principal may see, and how many records could not be read. A legacy
        record without an owner principal is no one's to list, so it is skipped like another principal's."""
        out = []
        unreadable = 0
        for p in self.root.glob("*.json"):
            try:
                out.append(self._load(p, scheduling=scheduling))
            except BridgeError as exc:
                if exc.code == "invalid_registry":
                    unreadable += not exc.details.get("legacy")
                elif exc.code != "not_owner":
                    raise
        return out, unreadable

    def _batch_of(self, name):
        """The spawn name whose batch has an assignment called `name`, or None."""
        for r in self._rows():
            helpers = r.get("helpers") or []
            if name in helpers and helpers != [r["name"]]:
                return r["name"]
        return None

    def _check_names(self, name, assignments):
        """Spawn and assignment names are one namespace: each must address exactly one thing."""
        check_assignment_names(name, assignments)
        rows = self._rows(scheduling=True)
        taken = {r["name"] for r in rows}
        helpers = {
            h: r["name"] for r in rows for h in (r.get("helpers") or []) if (r.get("helpers") or []) != [r["name"]]
        }
        if name in helpers:
            raise BridgeError("Name in use as an assignment. Choose another name for agent_spawn.", code="name_in_use")
        for index, a in enumerate(assignments):
            if a in taken or a in helpers or self._path(a).exists():
                raise BridgeError(
                    f"Assignment name {a!r} is already in use. Call agent_spawn with a new assignments[{index}].name.",
                    code="name_in_use",
                )

    def _committed_workers(self):
        """Include slots promised to queued sends as their current turns finish."""
        count = sum(self.job_workers.values())
        for name, queued in self.pending.items():
            if not queued or name in self.job_workers:
                continue
            active = set().union(*(targets for _, _, targets in self._running(name)))
            requested = self._load(self._path(name))["helpers"] if None in queued else queued
            count += len(set(requested) - active)
        return count

    def _worker_counts(self):
        """Count actual work separately from reserved slots and queued follow-ups."""
        counts = {"running_now": 0, "acquiring_now": 0, "queued_now": 0}
        names = {job[0] if isinstance(job, tuple) else job for job in self.job_workers}
        for name in names:
            path = self._path(name)
            if not path.exists():
                counts["running_now"] += self.job_workers.get(name, 0)
                continue
            row = self._load(path)
            for turn, targets in row.get("inflight", {}).items():
                for target in self._waiting(row, turn, targets):
                    state = self._worker_state(row, target)
                    stage = state.get("stage")
                    if state.get("status") in MEMBER_DONE:
                        continue
                    if stage == "queue" or (not stage and state.get("status") == "queued"):
                        counts["queued_now"] += 1
                    elif stage == "run" or row.get("backend") != "dots" or row.get("route") == ROUTE_COORDINATOR:
                        counts["running_now"] += 1
                    else:
                        counts["acquiring_now"] += 1
            counts["queued_now"] += sum(len(v) for v in row.get("pending_turns", {}).values())
        return counts

    def _room_for(self, workers):
        committed = self._committed_workers()
        if committed + workers > MAX_RUNNING_WORKERS:
            counts = self._worker_counts()
            raise BridgeError(
                f"This session has {counts['running_now']} running, {counts['acquiring_now']} acquiring, "
                f"{counts['queued_now']} queued. It has reserved {committed} of {MAX_RUNNING_WORKERS} slots. "
                f"This request needs {workers} more. Call agent_wait before retrying.",
                code="busy",
            )

    @staticmethod
    def _includes(row, t, helper):
        if helper in (t.get("parts") or {}) or helper in ((t.get("settings") or {}).get("confirmed") or {}):
            return True
        # Older failed records can predate parts and per-worker confirmations.
        return (
            t.get("status") != "completed"
            and not t.get("partial")
            and helper in (t.get("helpers") or row.get("helpers") or [])
        )

    def _helper_turn(self, row, helper, turn=None):
        """Select by turn number even when concurrent follow-ups finish out of order."""
        turns = list(row["turns"])
        if row.get("partial_batch"):
            turns.append(row["partial_batch"])
        t = max(
            (t for t in turns if (turn is None or t["turn"] == turn) and self._includes(row, t, helper)),
            key=lambda t: t["turn"],
            default=None,
        )
        if t is None:
            if turn is None:
                raise ValidationError(f"No completed result for assignment {helper!r} yet.")
            raise ValidationError(f"Assignment {helper!r} has no result for turn {turn}.")
        return self._member_answer(t, helper)

    @staticmethod
    def _member_answer(t, helper):
        settings = dict(t.get("settings") or {})
        if isinstance(settings.get("confirmed"), dict):
            settings["confirmed"] = {k: v for k, v in settings["confirmed"].items() if k == helper}
        if isinstance(settings.get("requested"), dict) and isinstance(settings["requested"].get(helper), dict):
            settings["requested"] = settings["requested"][helper]
        if settings.get("dot_reported"):
            settings["dot_reported"] = [v for v in settings["dot_reported"] if v["name"] == helper]
        own = (settings.get("confirmed") or {}).get(helper) or {}
        if own.get("route"):
            settings["route"] = own["route"]
        timing = {k: own[k] for k in ("duration_ms", "completed_at", "worker_started_at", "timing") if k in own}
        status = own.get("status") or t["status"]
        if code := _member_error(own):
            if status in ("completed", "partial_failure"):
                status = "failed"
            own = {**own, "error_code": code}
        return {
            **t,
            **timing,
            "recovered": own.get("recovered", False),
            # A running sibling makes the batch partial, not this member's completed answer.
            "partial": bool(own.get("partial")),
            "route": settings.get("route") or t.get("route"),
            **({"error_code": own["error_code"], "error": _member_error_text(own)} if own.get("error_code") else {}),
            "status": status,
            **({"error_code": None, "error": None} if status in ("completed", "needs_input") else {}),
            "text": (t.get("parts") or {}).get(helper, t.get("text", "") if t.get("helpers") == [helper] else ""),
            "reported_settings": settings.get("dot_reported"),
            "settings": settings or None,
            "parts": None,
            "assignment": helper,
            "environment_setup": (t.get("environment_setup") or {}).get("assignments", {}).get(helper)
            if "assignments" in (t.get("environment_setup") or {})
            else t.get("environment_setup"),
        }

    def _unknown(self, name):
        tomb = self._tombstone(name)
        if tomb or name in self.closed_names:
            mark = tomb or self.close_receipts.get(name, {})
            expiry = mark.get("key_expires_at")
            if not expiry and mark.get("closed_at"):
                expiry = _key_expiry(datetime.fromisoformat(mark["closed_at"]).timestamp() + CLOSED_NAME_TTL_S)
            until = f" Keys expire at {expiry}." if expiry else ""
            return BridgeError(
                f"Worker {name!r} was closed by agent_close. {spec_mod.KEY_RULE}{until} "
                "Call agent_spawn with a fresh request_key.",
                code="closed_generation",
                details={"key_expires_at": expiry},
            )
        return BridgeError(f"Unknown worker {name!r}. Check agent_list.", code="unknown_id")

    def _tomb_path(self, name):
        return self.root / (_digest([self._custody(), name]) + ".closed")

    def _check_retired_key(self, name, key, fields):
        previous = (self._tombstone(name) or {}).get("retired_keys", {}).get(_digest(key))
        if previous and previous["expires"] > time.time():
            _key_conflict(previous.get("fields"), fields, expires=previous["expires"])

    def _bury(self, row, receipt):
        """Remember a final close for this principal, so a later session's repeated close stays a no-op."""
        transport, principal = self._custody()
        now = time.time()
        mark = {
            "key_expires_at": _key_expiry(now + CLOSED_NAME_TTL_S),
            "generation_id": row["id"],
            "closed_at": _utc_now_iso(),
            "remote_archive": receipt.get("remote_archive"),
            **{k: receipt[k] for k in ("fork_warning", "fork_final") if k in receipt},
            "owner_transport": transport,
            "owner_principal": principal,
        }
        for name in dict.fromkeys([row["name"], *(row.get("helpers") or [])]):
            retired = {
                k: v for k, v in (self._tombstone(name) or {}).get("retired_keys", {}).items() if v["expires"] > now
            }
            if name == row["name"]:
                for key in row.get("request_hashes", {}):
                    retired[_digest(key)] = {
                        "generation": row["id"],
                        "expires": now + CLOSED_NAME_TTL_S,
                        "fields": row.get("request_fields", {}).get(key),
                    }
            try:
                _atomic_write_json(self._tomb_path(name), {**mark, "retired_keys": retired, "name": name})
            except OSError as exc:
                if retired:
                    raise BridgeError(
                        "Could not retain closed request keys. Check storage and retry agent_close.",
                        code="cleanup_pending",
                    ) from exc

    def _tombstone(self, name):
        """This principal's close record for `name`, or None (never closed, expired, or someone else's)."""
        path = self._tomb_path(name)
        if not path.exists():
            # Legacy close receipts used a name-only filename. Still verify custody below.
            path = self.root / (hashlib.sha256(name.encode()).hexdigest() + ".closed")
        try:
            mark = json.loads(path.read_text(encoding="utf-8"))
            if (
                mark["name"] == name
                and (mark["owner_transport"], mark["owner_principal"]) == self._custody()
                and time.time() - path.stat().st_mtime < CLOSED_NAME_TTL_S
            ):
                return mark
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def _not_owner(self, row):
        if self._absent(row):
            return BridgeError(
                f"The owner exited. Call agent_adopt(name={row['name']!r}).",
                code="not_owner",
                details={"next_call": {"tool": "agent_adopt", "arguments": {"name": row["name"]}}},
            )
        return BridgeError(
            f"{row['name']!r} is owned by a live session on {row.get('owner_host') or 'another host'}; only the "
            "owner controls it.",
            code="not_owner",
        )

    def _catalog(self, bundle):
        """Share a live catalog across spawns. ModelCatalog falls back to the profile cache."""
        home = self.root.parent.parent
        if not hasattr(bundle.backend, "get_wham_models"):
            return cached_models(home)
        rows, _ = self._models.rows(bundle.backend, home, None)
        return rows

    def capabilities(self, args, ctx):
        """agent_capabilities: backends and credits, models, limits and the managed slot."""
        refresh = args.get("refresh") is True
        bundle = self.clients()
        from .capability_cache import capability_snapshot

        with self._pool_lock:
            if self._shutdown.is_set():
                raise BridgeError("Session closed.", code="closed")
            pool = self._pool
            if pool is None and ctx.http_client is not None:
                # Diagnostics need no owner lease, registry reconciliation or background janitor.
                from .worker_plane import WorkerPool

                if self._diagnostics is None:
                    self._diagnostics = WorkerPool(
                        self.root.parent.parent,
                        bundle.backend,
                        bundle.asb,
                        fork_seed=self.fork_seed,
                        diagnostics_only=True,
                    )
                pool = self._diagnostics
        if pool is None:
            pool = self._worker_pool(bundle)
        snapshot = capability_snapshot(bundle, pool, self.root.parent.parent, refresh=refresh)
        quota = snapshot["quota"]
        codex = {
            "enabled": self.allow_codex_credits,
            "credits": "codex",
            **({} if self.allow_codex_credits else {"opt_in": spec_mod.CODEX_OPT_IN_HOW}),
        }
        if isinstance(quota, dict) and quota:
            windows = {k: quota.get(k) for k in ("five_hour_window", "weekly_window") if isinstance(quota.get(k), dict)}
            codex["quota"] = {
                "allowed": quota.get("allowed"),
                "limit_reached": quota.get("limit_reached"),
                **{k: {x: v.get(x) for x in ("used_percent", "reset_at")} for k, v in windows.items()},
                **({"error_code": quota["error_code"]} if quota.get("error_code") else {}),
                "source": "live" if refresh else "cache",
            }
        home = self.root.parent.parent
        live = self._models.live_rows(home)
        rows = self._catalog(bundle) if refresh else live[0] if live else cached_models(home)
        from .catalog import base_rows, supported_efforts
        from .model_aliases import project_aliases

        rows = base_rows(rows)
        hidden = {r["slug"] for r in rows if model_hidden(r)}
        rows, patterns = project_aliases(home, [r for r in rows if r["slug"] not in hidden])
        models = [
            {
                "model": r["slug"],
                **({"alias_of": r["alias_of"]} if r.get("alias_of") else {}),
                "efforts": worker_efforts(e.lower() for e in supported_efforts(r)),
                "catalog_effort_hint": worker_default(r),
                **({"context_window": r["context_window"]} if r.get("context_window") else {}),
                **({"max_context_window": r["max_context_window"]} if r.get("max_context_window") else {}),
                "dots_default_context_window": catalog_window(r),
            }
            for r in rows
            if isinstance(r, dict) and r.get("slug")
        ]
        if self.default_effort:
            effort = {"value": self.default_effort, "source": self.effort_source}
        else:
            effort = {"source": "per-model catalog_effort_hint", "fallback": spec_mod.FALLBACK_EFFORT}
        roots = self.client_roots if ctx.http_client is None else None
        if roots is None:
            roots = (self.result_root,) if self.result_root else ()
        if roots:
            result_root = str(roots[0])
        elif ctx.http_client is not None:
            result_root = "none (client-side extraction, inline input only, save_to off)"
        else:
            result_root = "none (inline input only, server writes off)"
        with self.lock:
            counts = self._worker_counts()
        seed = (
            dict(pool.strategy_status()["fork_seed"]) if hasattr(pool, "strategy_status") else {"mode": self.fork_seed}
        )
        source_count = snapshot["fork_sources"]
        seed["state"] = (
            "ready"
            if source_count
            else "off"
            if self.fork_seed == "off"
            else ((seed.get("last") or {}).get("outcome") or "not_started")
        )
        return {
            "credits": (
                "Dot credits are the default. Codex credits require explicit server opt-in and backend=codex, "
                "never a fallback."
            ),
            "quota": dot_limits.quota(home),
            "backends": {"dots": {"enabled": True, "credits": "dot", "default": True}, "codex": codex},
            "defaults": {
                "backend": spec_mod.DEFAULT_BACKEND,
                "model": spec_mod.DEFAULT_MODEL,
                "effort": effort,
                "context_window": spec_mod.WINDOW_POLICY.replace("`", ""),
            },
            "confirmation_fields": {
                "compact": "confirmed",
                "batch": "assignments[].confirmed",
                "verbose": "settings.confirmed[<name>]",
            },
            "models": models,
            # Offered by the catalog (dot_models) but not run by a Dot worker; agent_spawn refuses them.
            "worker_unsupported_efforts": dict(spec_mod.WORKER_UNSUPPORTED_EFFORTS),
            **({"alias_patterns": patterns} if patterns else {}),
            "models_source": "catalog" if models else "none (refresh=true fetches it)",
            "limits": {
                **spec_mod.limits(
                    max_wait=self.max_wait,
                    page_chars=self.max_chars,
                    max_window=max(map(catalog_window, rows), default=spec_mod.CONTEXT_WINDOW_FALLBACK),
                ),
                **counts,
                "queue_timeout_s": {"default": QUEUE_TIMEOUT_S, "min": 1, "max": spec_mod.SPAWN_TIMEOUT_MAX_S},
                "queue_estimate": (
                    "Check assignment_status.queue_estimate_s for estimated remaining time. "
                    "It uses this session's median times. "
                    "Null means no samples yet."
                ),
            },
            "managed_slot": self._managed_slot(pool),
            "cloud_configs": snapshot["cloud_configs"],
            "cloud_config_last_known": snapshot.get("cloud_config_last_known", {}),
            "cloud_config_help": {
                "null": "The bridge has no current check for this configuration.",
                "unknown": "The check is pending or failed. Call agent_capabilities with refresh=true.",
                "unavailable": "The default configuration is missing or unready. Check setup before agent_spawn.",
                "ready": "The default configuration passed its checks. Check managed_slot separately for capacity.",
            },
            "managed_guidance": spec_mod.READINESS_RULE
            + (" Check env_status before env_exec." if self.tool_set == "full" else " Call agent_wait for the answer."),
            "cloud_config_state": {
                name: "unknown" if value is None else "ready" if value else "unavailable"
                for name, value in snapshot["cloud_configs"].items()
                if name in ("managed", "offline")
            },
            "capability_cache": snapshot["cache"],
            **(
                {
                    "pending": True,
                    "suggested_action": "Cloud checks are pending. Call agent_capabilities with refresh=true.",
                }
                if snapshot["cache"].get("refreshing") and any(v is None for v in snapshot["cloud_configs"].values())
                else {}
            ),
            "result_options": {
                "last_successful": spec_mod.LAST_SUCCESSFUL_RULE
                + " Add extract_files=true to select the latest turn with matching valid files.",
                "ack": (
                    "Set ack=true to collect a result. Add expected_completion_id to claim it once across sessions. "
                    "Act only on claimed=true. A lost reply keeps the claim. Check claimed_by and claimed_at on retry."
                ),
                "delivery": (
                    "Each session can collect each completion once, even with include_text=false. "
                    "Check delivery for first or redelivered. Both unread and undelivered mean no session "
                    "has confirmed delivery of at least one result."
                ),
            },
            "return_formats": {
                "direct": ["text", "base64"],
                "managed": ["export_artifacts"],
                "base64": [
                    "=== FILE: hello.txt (base64) ===\nSGk=\n=== END FILE ===",
                    '```base64 filename="hello.txt"\nSGk=\n```',
                    "```base64 path=hello.txt\nSGk=\n```",
                    "```base64 file=hello.txt\nSGk=\n```",
                ],
            },
            "fork_sources": source_count,
            "fork_seed": seed,
            **(
                _room_warning("no_fork_source")
                if source_count == 0
                and (self.fork_seed == "off" or (seed.get("last") or {}).get("outcome") == "failed")
                else {}
            ),
            "result_root": result_root,
            "workspace_roots": [str(p) for p in roots],
            **({"http_workspace_access": "read" if self.http_workspace_root else "off"} if self.http else {}),
            **self.version_info(),
            **self._skill_advisories(),
        }

    def _skill_advisories(self):
        """Installed host skill copies (this profile's Codex, ~/.agents, Claude Code) stamped with another tool
        spec than this server's, as after `uv tool install --force` without a skill refresh."""
        from .hosts import host_skill_advisories

        try:
            notes = host_skill_advisories(self.root.parent.parent, spec_hash())
        except Exception:
            return {}
        return {"skill_advisories": notes} if notes else {}

    def advise_spawn(self, result):
        if not self._stale_notified:
            version = self.version_info()
            if "advisory" in version:
                with self.lock:
                    if not self._stale_notified:
                        result.update(version)
                        self._stale_notified = True

    def call(self, action, args, ctx):
        if action == "spawn" and "name" not in args:
            args = {**args, "name": batch_name(args)}
        if not ctx.http_client and getattr(self, "recovery_identity", None) and action not in ("adopt", "close"):
            from .stdio_recovery import recover

            recover(self, ctx)
        if (
            action == "send"
            and args.get("steer")
            and (args.get("interrupt") or args.get("files") or args.get("outputs") or args.get("timeout_s"))
        ):
            raise ValidationError("Use steer with a message only. Omit interrupt, files, outputs and timeout_s.")
        result = self._call(action, args, ctx)
        if callable(result):
            # Native steering does network I/O. Never hold team.lock across it.
            result = result()
        if action == "send" and args.get("steer"):
            result.setdefault("mode", "follow_up")
        if action == "list":
            result.update(self.version_info())
        if action == "spawn":
            self.advise_spawn(result)
        if action == "close" and result.get("already_closed") and result.get("remote_archive") == "not_needed":
            # A replay can come from a pre-recovery tombstone with no registered worker.
            from .worker_plane import reconcile_managed_fork

            bundle = self.clients()
            key = key_hash(worker_key({"id": result["generation_id"]}, result["name"]))
            slot = reconcile_managed_fork(self.root.parent.parent, bundle.backend, bundle.asb, workers={key})
            if slot and slot["state"] != "released":
                return {
                    **result,
                    "status": "cleanup_pending",
                    "error_code": "cleanup_pending",
                    "remote_archive": "pending",
                    "reservation": slot["state"],
                    "reason": slot["reason"],
                    "retry_after_s": slot["retry_after_s"],
                    "retry_advice": "The fork reservation remains held. Retry agent_close.",
                }
        return result

    def _call(self, action, args, ctx, *, recovery=None, queued_steer=False):
        _ensure_private_dir(self.root)
        if action in ("wait", "list"):
            return self._observe(action, args, ctx)
        if action == "capabilities":
            return self.capabilities(args, ctx)
        name = validate_project_id(args["name"])
        path = self._path(name)
        helper = None
        if action in ("result", "send", "close", "adopt") and not path.exists():
            with self.lock:
                batch = self._batch_of(name)
            if batch is not None:
                if action == "close":
                    raise ValidationError(
                        f"Only the whole batch {batch!r} can close. "
                        f"Call agent_send(name={name!r}, message=...) for a follow-up. "
                        "Add interrupt=true to restart only if the backend supports separate cancellation. "
                        f"To close the spawn name {batch!r}, call agent_close(name={batch!r}).",
                        details={"next_call": send_template(name)},
                    )
                if action == "adopt":
                    raise ValidationError(f"{name!r} belongs to batch {batch!r}. Call agent_adopt(name={batch!r}).")
                # One assignment of a batch spawn: its own result, or a follow-up to its worker only.
                helper, name, path = name, batch, self._path(batch)
        if action == "result":
            return self._result(name, helper, args, ctx)
        files = []
        if action == "spawn" and not args.get("assignments") and not args.get("prompt"):
            raise ValidationError("prompt is required (or give assignments, each with its own prompt).")
        key = args.get("request_key")
        if action in ("spawn", "send"):
            with self.lock:
                current = self._load(path) if path.exists() else None
                replay = bool(current and key and key in current["requests"])
                if action == "spawn" and current and not replay and not (key and current.get("retry_spawn") == key):
                    raise BridgeError(
                        f"Name in use by {current['owner_host']} since {current['created_at']} ({current['status']}).",
                        code="name_in_use",
                    )
                if action == "spawn" and not current:
                    self._check_names(name, [a["name"] for a in args.get("assignments") or []])
                if action == "send":
                    if not current:
                        raise self._unknown(name)
                    self._check_send(current, args)
                    if queued_steer and current["id"] != queued_steer:
                        raise BridgeError("Worker changed during steering.", code="worker_closing")
                    if current["owner"] != self.session:
                        raise self._not_owner(current)
                    if not replay:
                        refuse_missing_history(current, helper)
            # Rows written before backend=dots became the default carry no backend: they were Codex workers.
            backend = current.get("backend", "codex") if current else args.get("backend", spec_mod.DEFAULT_BACKEND)
            if action == "spawn" and not replay:
                # Backend rules first: the refusal names the real blocker, not a generic field rule.
                refuse_backend_fields(args, backend)
            if args.get("files") is not None:
                from .input_files import InputFileError, read_inputs
                from .result_files import ResultFileError

                items = args["files"]
                try:
                    roots = self._file_roots(args, ctx) if any(isinstance(item, str) for item in items) else ()
                except ResultFileError as exc:
                    # The root is checked for an input here, never for a result file.
                    raise InputFileError(f"Input files: {exc}") from exc
                files = read_inputs(roots, items)
            fingerprint, fields = self._request_hash(action, args, files, current) if key else (None, None)
            if key and not replay:
                self._check_retired_key(name, key, fields)
            if replay:
                with self.lock:
                    row = self._load(path) if path.exists() else None
                    if not row or row["id"] != current["id"]:
                        raise BridgeError("Worker changed during replay. Check agent_list.", code="busy")
                    if action == "send":
                        self._check_send(row, args)
                        if row["owner"] != self.session:
                            raise self._not_owner(row)
                    if key in row["requests"]:
                        return self._checked_replay(row, key, fingerprint, fields)
            if backend == "codex":
                require_codex_credits(self.allow_codex_credits, "backend=codex", opt_in=spec_mod.CODEX_OPT_IN_HOW)
            if files or args.get("outputs"):
                from .input_files import prepare_inputs

                env_mode = (
                    ((current or {}).get("environment") or {}).get("mode")
                    if current
                    else args.get("environment", "none")
                ) or "none"
                files = prepare_inputs(files, backend == "dots" and env_mode == "managed", args.get("outputs", ()))
            bundle = self.clients()
            if action == "spawn":
                root = self._workspace(args)
                environment = validate_environment({**args, "backend": backend})
                tasks = args.get("assignments") or []
                if (
                    environment["mode"] == "managed"
                    and len(tasks) > 1
                    and (args.get("expect_input") or any(t.get("expect_input") for t in tasks))
                ):
                    raise ValidationError(
                        "Managed batches release workers after each turn. Call agent_spawn separately per question."
                    )
                if args.get("tailnet") is True:
                    if environment["mode"] != "managed":
                        raise ValidationError("tailnet=true requires backend=dots and environment=managed.")
                    from .tailnet_worker import TailnetConfig

                    # Fail fast on configuration; the join itself runs after the first turn.
                    TailnetConfig.from_env().credentials()
                selection = None
                per_helper = {}
                effort_source = "requested" if args.get("effort") else None
                if self.default_effort and "effort" not in args:
                    args = {**args, "effort": self.default_effort}
                    effort_source = "server default"
                if args.get("ephemeral") is False or any(
                    a.get("ephemeral") is False for a in args.get("assignments") or []
                ):
                    raise ValidationError(EPHEMERAL_REFUSAL)
                if backend == "dots":
                    home = self.root.parent.parent

                    rows = self._catalog(bundle)

                    def catalog():
                        return rows

                    # The ASB ceiling can include larger catalogs from other profiles.
                    # Apply the same profile range that agent_capabilities advertises.
                    maximum = max(map(catalog_window, rows), default=spec_mod.CONTEXT_WINDOW_FALLBACK)
                    for item in [args, *args.get("assignments", [])]:
                        size = item.get("context_window")
                        if type(size) is int and size > maximum:
                            raise ValidationError(
                                f"context_window for Dot must be between {spec_mod.DOTS_CONTEXT_WINDOW_MIN} and "
                                f"the model maximum (up to {maximum}), or 'default'."
                            )
                    model, effort, window, per_helper = validate_dots(args, home, catalog)
                    if environment["mode"] == "managed" and not environment.get("offline"):
                        # A stale snapshot cannot be fixed by waiting for the slot. Verify outside
                        # the registry lock. First-use provisioning still runs at the queue head.
                        pool = self._worker_pool(bundle)
                        if hasattr(pool, "_managed_resolution"):
                            from .cloud_worker_env import preflight

                            selection = preflight(pool)
                    effort_source = effort_source or (
                        "catalog default"
                        if catalog_default_effort(home, model, catalog)
                        else "default " + spec_mod.FALLBACK_EFFORT
                    )
                else:
                    model, effort, window, per_helper = codex_settings(
                        bundle.sessions.model_resolver, args, self.root.parent.parent
                    )
                    effort_source = effort_source or "model resolver default"
            if backend == "codex":
                require_quota(bundle.quota.preflight(use_cache=True))
        original = stored = None
        recovered = {}
        if action in ("adopt", "close"):
            with self.lock:
                original = self._load(path) if path.exists() else None
                if original and action == "close":
                    self._check_generation(original, args)
                orphan = original is not None and self._absent(original)
                if recovery and (not orphan or original.get("owner_recovery") != recovery):
                    return None
                retirement = self._retirements.get(original["id"]) if original else None
            if (
                action == "adopt"
                and original
                and (orphan or original["owner"] == self.session)
                and (original.get("environment") or {}).get("mode") == "managed"
            ):
                from .worker_plane import reconcile_managed_fork

                bundle = self.clients()
                reconcile_managed_fork(
                    self.root.parent.parent,
                    bundle.backend,
                    bundle.asb,
                    workers={key_hash(worker_key(original, h)) for h in original["helpers"]},
                )
            if retirement and action == "close":
                retirement.join(CONTAINER_STOP_WAIT_S)
            if (
                action == "adopt"
                and original
                and original["owner"] == self.session
                and original["status"] == "interrupted"
            ):
                recovered = self._recover_snapshot(original)
            if orphan:
                # Remote recovery and pool initialization can take seconds. Revalidate this
                # snapshot after re-entering the registry, before taking ownership.
                if action == "adopt" and original["status"] == "running" and original.get("dot_receipt"):
                    bundle = self.clients()
                else:
                    recovered = self._recover_snapshot(original)
                if (
                    (original["status"] == "archiving" or original.get("yielding"))
                    and (original.get("environment") or {}).get("mode") == "managed"
                    and len(original["helpers"]) == 1
                ):
                    pool = self._worker_pool(self.clients())
                    stored = pool._row(key_hash(worker_key(original, original["helpers"][0]))) or {}
        with self.lock:
            if ctx.cancel_event.is_set():
                raise CancelledError
            if self.closed:
                raise BridgeError("Session closed.", code="closed")
            row = self._load(path) if path.exists() else None
            if action == "send":
                if not row:
                    raise BridgeError(spec_mod.error_text("worker_closing"), code="worker_closing")
                self._check_send(row, args)
            if action == "send" and row and row["id"] != current["id"]:
                raise BridgeError("Worker changed during admission. Check agent_list.", code="busy")
            if row and key and key in row["requests"] and (action == "spawn" or row["owner"] == self.session):
                return self._checked_replay(row, key, fingerprint, fields)
            if key:
                self._check_retired_key(name, key, fields)
                if row and key in row.get("request_hashes", {}) and row["request_hashes"][key] != fingerprint:
                    _key_conflict(row.get("request_fields", {}).get(key), fields)
            if any(batch == name for batch, _ in self._persisting):
                raise BridgeError("Retrying terminal persistence. Retry shortly.", code="busy")
            if action == "spawn":
                if row and key and row.get("retry_spawn") == key:
                    if row["owner"] != self.session:
                        raise self._not_owner(row)
                    if row["status"] != "interrupted" or row.get("closing"):
                        raise BridgeError("Worker changed after interruption. Call agent_list.", code="busy")
                    self._room_for(len(row["helpers"]))
                    row.pop("retry_spawn")
                    row["requests"].append(key)
                    row.setdefault("send_receipts", {})[key] = {
                        "name": name,
                        "turn": max(row["turn"], row.get("last_issued_turn", 0)) + 1,
                        "retry_spawn": True,
                    }
                    return self._start(
                        row,
                        args.get("prompt") or "",
                        bundle,
                        args.get("assignments"),
                        kind="spawn",
                        files=files,
                        selection=selection,
                    )
                if row:
                    raise BridgeError(
                        f"Name in use by {row['owner_host']} since {row['created_at']} ({row['status']}).",
                        code="name_in_use",
                    )
                self._check_names(name, [a["name"] for a in args.get("assignments") or []])
                if environment["mode"] != "managed":
                    self._room_for(len(args.get("assignments") or []) or 1)
                row = dict(
                    v=1,
                    id=secrets.token_hex(16),
                    name=name,
                    created_at=_utc_now_iso(),
                    turns=[],
                    turn=0,
                    backend=backend,
                    helpers=[a["name"] for a in args.get("assignments") or []] or [name],
                    question_targets=[
                        item["name"]
                        for item in args.get("assignments") or [args]
                        if item.get("expect_input", args.get("expect_input", False))
                    ],
                    workspace=args.get("workspace", "off"),
                    workspace_root=str(root) if root else None,
                    queue_timeout_s=args.get("queue_timeout_s", QUEUE_TIMEOUT_S),
                    timeout=args.get("timeout_s")
                    or args.get("timeout")
                    or (
                        spec_mod.MANAGED_TIMEOUT_DEFAULT_S
                        if environment["mode"] == "managed"
                        else spec_mod.SPAWN_TIMEOUT_DEFAULT_S
                    ),
                    requests=[key] if key else [],
                    request_hashes={key: fingerprint} if key else {},
                    request_fields={key: fields} if key else {},
                    spawn_defaults={"effort": self.default_effort},
                    model=model,
                    effort=effort,
                    context_window=window if backend == "dots" else window or "default",
                    service_tier=args.get("service_tier"),
                )
                if per_helper:
                    row["helper_settings"] = per_helper
                if backend == "dots":
                    row["windows"] = _window_receipts(row, args, rows)
                explicit = [a["name"] for a in args.get("assignments") or [] if a.get("effort")]
                if explicit:
                    row["explicit_efforts"] = explicit
                    if effort_source != "requested":
                        effort_source = "requested" if len(explicit) == len(row["helpers"]) else "mixed"
                if effort_source:
                    row["effort_source"] = effort_source
                if environment["mode"] != "none":
                    row["environment"] = environment
                if args.get("tailnet") is True:
                    row["tailnet"] = {"status": "requested"}
                self._own(row, ctx.http_client)
                return self._start(
                    row, args.get("prompt") or "", bundle, args.get("assignments"), files=files, selection=selection
                )
            if not row:
                if action == "close":
                    receipt = self.close_receipts.get(name)
                    if receipt:
                        self._check_generation({"id": receipt["generation_id"]}, args)
                        return dict(receipt)
                    # A name this principal closed in an earlier session closes again as a no-op; a name that
                    # never existed is refused like agent_send's unknown name.
                    tomb = self._tombstone(name)
                    if tomb is None:
                        raise self._unknown(name)
                    self._check_generation({"id": tomb["generation_id"]}, args)
                    return {
                        "name": name,
                        "status": "closed",
                        "already_closed": True,
                        "closed_at": tomb["closed_at"],
                        "generation_id": tomb["generation_id"],
                        "remote_archive": tomb.get("remote_archive") or "unknown",
                        **{k: tomb[k] for k in ("fork_warning", "fork_final") if k in tomb},
                        **_routing({}),
                    }
                raise self._unknown(name)
            # agent_close adopts a worker whose owner process is gone (a fresh server of the same client).
            absent_before = action in ("adopt", "close") and self._absent(row)
            if action in ("adopt", "close") and (
                original is None or original["id"] != row["id"] or (absent_before and (not orphan or row != original))
            ):
                raise BridgeError("Worker changed during admission. Check agent_list.", code="busy")
            if recovered and not absent_before and row != original:
                raise BridgeError("Worker changed during recovery. Call agent_list.", code="busy")
            if absent_before:
                orphaned = [int(n) for n in row.get("pending_turns", {})]
                if orphaned:
                    self._record_dropped(row, orphaned, "The owner exited before delivery.")
                    row["dropped_turns"] = sorted(set(row.get("dropped_turns", [])) | set(orphaned))
                    row.pop("pending_bytes", None)
                if (
                    action == "adopt"
                    and row["status"] == "running"
                    and row.get("backend") == "dots"
                    and row.get("dot_receipt")
                ):
                    self._room_for(len(row.get("helpers") or [name]))
                    self._own(row, ctx.http_client)
                    return self._start(row, "", bundle, recover=True)
                if orphaned:
                    row["turn"] = max(row["turn"], *orphaned)
                if row["status"] == "archiving" or row.get("yielding"):
                    row.pop("yielding", None)
                    row.update(status="cleanup_pending", phase="retry archive")
                    if stored:
                        helper = row["helpers"][0]
                        binding = (row.get("workers") or {}).get(helper, {})
                        if (
                            stored.get("status") == "archived"
                            and stored.get("thread_id")
                            and stored.get("generation") == binding.get("generation")
                            and short_hash(stored["thread_id"], 32) == binding.get("thread_hash")
                        ):
                            row["released"] = {
                                "remote_archive": "confirmed",
                                "container": stored.get("container", "unverified"),
                            }
                            row.update(phase="retry container stop")
                            # An interrupted handoff can finish locally only after the
                            # matching remote generation and both slot owners settle.
                            if (
                                row.get("slot_owner")
                                and (not stored.get("compute_owner") or stored.get("compute_released"))
                                and self._release_slot(row, "confirmed", row["released"]["container"])
                            ):
                                row["released"]["slot"] = "released"
                                row["released_s"] = time.time()
                                status = row["turns"][-1]["status"] if row["turns"] else "completed"
                                row.update(status=status, phase=status)
                self._own(row, ctx.http_client)
            if row["owner"] != self.session:
                raise self._not_owner(row)
            if absent_before or recovered:
                for record in recovered.values():
                    self._store_recovery(row, record)
                self._save(row)
                for record in recovered.values():
                    if record["status"] == "running":
                        self._follow_recovery(row, record)
            if action == "adopt":
                view = self._view(row)
                if row.get("recovering"):
                    view["next_call"] = {"tool": "agent_wait", "arguments": {"names": [name]}}
                elif recovered:
                    latest = recovered[max(recovered)]
                    view.update(self._turn_advice(row, latest, compact=True))
                if not absent_before and not recovered:
                    view["note"] = "Already yours: this session owns it; nothing changed."
                return view
            if action == "close" and row.get("recovering"):
                if not args.get("discard_unread"):
                    return dict(
                        name=name,
                        generation_id=row["id"],
                        status="running",
                        remote_cancel="unavailable",
                        next_call={"tool": "agent_wait", "arguments": {"names": [name]}},
                        retry_advice="Recovery still tracks remote work. Call agent_wait before closing.",
                    )
                # Discard detaches local observers. Archive through the normal binding checks below.
                for number in row.pop("recovering"):
                    job = (name, int(number))
                    observer = self.jobs.pop(job, None)
                    if observer:
                        observer[0].set()
                    self.job_workers.pop(job, None)
                    row.get("inflight", {}).pop(number, None)
                row.update(status="interrupted", phase="recovery stopped")
            if row["status"] == "archiving":
                raise BridgeError("Archive in progress. Retry shortly.", code="busy")
            if (
                action == "close"
                and row["status"] in ACTIVE
                and len(row.get("helpers", ())) > 1
                and not args.get("discard_unread")
            ):
                uncertain = set()
                for turn in [*row["turns"], row.get("partial_batch")]:
                    for member, info in (((turn or {}).get("settings") or {}).get("confirmed") or {}).items():
                        evidence = info.get("diagnostics") or {}
                        if (
                            evidence.get("submission") == "unknown"
                            or evidence.get("remote_archive") in ("unknown", "ambiguous")
                            or evidence.get("uncertain_forks")
                        ):
                            uncertain.add(member)
                if uncertain:
                    return dict(
                        name=name,
                        status="unread_results",
                        generation_id=row["id"],
                        uncertain_members=sorted(uncertain),
                        next_call={"tool": "agent_wait", "arguments": {"names": [name]}},
                        retry_advice="Some members have uncertain outcomes while work remains. "
                        "Call agent_wait before closing. Use discard_unread=true to stop now.",
                    )
            if action == "close":
                row["closing"] = True
            if action == "close" and row["id"] in self._retirements:
                self._save(row)
                return {
                    "name": name,
                    "status": "cleanup_pending",
                    "remote_archive": "pending",
                    "error_code": "cleanup_pending",
                    "retry_after_s": 2,
                    "retry_advice": "The cancelled input request is finishing. Retry agent_close in 2 seconds.",
                    **_routing(row),
                }
            if row.get("yielding"):
                raise BridgeError("Releasing the managed container. Retry shortly.", code="busy")
            if action == "send":
                if row.get("recovering"):
                    raise BridgeError("Recovery is in progress. Call agent_wait before sending.", code="busy")
                refuse_missing_history(row, helper)
                if key:
                    row.setdefault("request_hashes", {})[key] = fingerprint
                    row.setdefault("request_fields", {})[key] = fields
                    row["requests"].append(key)
            if row["status"] in ACTIVE:
                if action == "close":
                    dropped = self._drop_pending(row, "The worker is closing.", requested=True)
                    if dropped:
                        row["dropped_turns"] = dropped
                else:
                    if row.get("assignment_status") and len(row["helpers"]) > 1:
                        raise BridgeError(
                            "Managed batches release each container. Spawn a new worker for follow-ups.",
                            code="worker_lost",
                        )
                    self._workspace(row)
                    pending = self.pending.get(name, {}).copy()
                    running = self._running(name)
                    controls = {
                        h: (job[1], control)
                        for job, group in self._controls.items()
                        if job[0] == name
                        for h, control in group.items()
                        if helper is None or helper == h
                    }
                    targets = [helper] if helper else row["helpers"]
                    if (
                        args.get("steer")
                        and not queued_steer
                        and row["status"] == "running"
                        and all(h in controls and controls[h][1].handle is not None for h in targets)
                    ):
                        receipt = {
                            **self._send_identity(row, helper),
                            "turn": max(n for n, _ in controls.values()),
                            "generation_id": row["id"],
                            "mode": "unconfirmed",
                            "delivery": "check_delivery",
                            **_routing(row),
                        }
                        if key:
                            row.setdefault("send_receipts", {})[key] = receipt.copy()
                            self._save(row)

                        def dispatch():
                            outcomes = {h: controls[h][1].send(args["message"]) for h in targets}
                            modes = set(outcomes.values())
                            if modes <= {"refused", "ended"}:
                                # Positive non-delivery only. Recheck ownership and generation
                                # on the ordinary queue path, preserving the original request hash.
                                with self.lock:
                                    latest = self._load(path) if path.exists() else None
                                    if not latest or latest["id"] != row["id"]:
                                        raise BridgeError("Worker changed during steering.", code="worker_closing")
                                    if key:
                                        latest["requests"].remove(key)
                                        del latest["request_hashes"][key]
                                        latest.get("request_fields", {}).pop(key, None)
                                        del latest["send_receipts"][key]
                                        self._save(latest)
                                return self._call(action, args, ctx, queued_steer=row["id"])
                            receipt.update(
                                mode=next(iter(modes)) if len(modes) == 1 else "mixed",
                                steering=outcomes,
                                delivery="acknowledged" if modes == {"steered"} else "check_delivery",
                            )
                            if key:
                                with self.lock:
                                    latest = self._load(path) if path.exists() else None
                                    if latest and latest["id"] == row["id"]:
                                        latest["send_receipts"][key] = receipt
                                        self._save(latest)
                            return {
                                **receipt,
                                **_routing(row),
                                "status": "running" if modes == {"steered"} else "check_delivery",
                            }

                        return dispatch
                    if (
                        helper
                        and args.get("interrupt")
                        and any(
                            job[0] == name and helper in active and len(active) > 1 and job not in self._member_stops
                            for job, (_, _, active) in self.jobs.items()
                        )
                    ):
                        raise BridgeError(
                            "This backend shares cancellation across assignments. "
                            f"Call agent_send(name={helper!r}, message=..., interrupt=false) to queue a follow-up.",
                            code="busy",
                        )
                    if (
                        helper
                        and row["status"] != "stopping"
                        and row.get("route") != ROUTE_COORDINATOR
                        and helper not in pending
                        and None not in pending
                        and all(helper not in active for _, _, active in running)
                    ):
                        self._room_for(1)
                        return self._start(
                            row,
                            args["message"],
                            bundle,
                            only=[helper],
                            files=files,
                            timeout_s=args.get("timeout_s"),
                            queue_timeout_s=args.get("queue_timeout_s"),
                            kind="interrupt" if args.get("interrupt") else "send",
                            request_key=key,
                        )
                    conflicts = [n for n in pending if helper is None or n is None or n == helper]
                    replaced = bool(conflicts)
                    if replaced and not args.get("interrupt"):
                        raise BridgeError(
                            "One follow-up is already queued. Wait for it, or send with interrupt=true to stop "
                            "the running turn and replace the queued follow-up.",
                            code="busy",
                        )
                    if name not in self.job_workers:
                        active = set().union(*(targets for _, _, targets in running))
                        before = set(row["helpers"]) if None in pending else set(pending)
                        after = (set(pending) - set(conflicts)) | {helper}
                        if None in after:
                            after = set(row["helpers"])
                        self._room_for(len(after - active) - len(before - active))
                    else:
                        size = _input_bytes(args["message"], files)
                        _check_managed_budget(self._managed_queue(), size, replacing=row["id"])
                        row["pending_bytes"] = size
                    if conflicts:
                        for target in conflicts:
                            pending[target][-1].cancel()
                        replaced_numbers = [pending.pop(target)[3] for target in conflicts]
                        self._record_dropped(row, replaced_numbers, "An interrupt replaced it.", requested=True)
                    number = max(row["turn"], row.get("last_issued_turn", 0)) + 1
                    row["last_issued_turn"] = number
                    kind = "interrupt" if args.get("interrupt") else "send"
                    limit = args.get("queue_timeout_s", row.get("queue_timeout_s", QUEUE_TIMEOUT_S))
                    timer = threading.Timer(limit, self._expire_pending, (name, helper, number))
                    timer.daemon = True
                    pending[helper] = (
                        args["message"],
                        files,
                        args.get("timeout_s"),
                        number,
                        kind,
                        time.monotonic(),
                        timer,
                    )
                    info = {"since": time.time(), "timeout": limit}
                    row.setdefault("pending_queue", {})[str(number)] = info
                    # Persist only the receipt and targets. The prompt and files stay in memory.
                    row.setdefault("pending_turns", {})[str(number)] = [helper] if helper else row["helpers"]
                    receipt = {**self._send_identity(row, helper), "turn": number, "generation_id": row["id"]}
                    if args.get("steer"):
                        receipt["mode"] = (
                            "queued_tool_boundary"
                            if controls and row.get("route") != ROUTE_COORDINATOR
                            else "queued_follow_up"
                        )
                    if key:
                        row.setdefault("send_receipts", {})[key] = receipt
                    if not args.get("interrupt"):
                        row.update(phase="follow-up queued")
                        self._save(row)
                        self.pending[name] = pending
                        timer.start()
                        if args.get("steer"):
                            for _, control in controls.values():
                                control.boundary.set()
                        return {**receipt, **_routing(row), "status": "queued", **self._followup_view(info)}
                row.update(status="stopping", phase="interrupt requested")
                self._save(row)
                if action == "send":
                    self.pending[name] = pending
                    timer.start()
                for job, (stop, _, active) in self.jobs.items():
                    if job[0] != name or (helper is not None and helper not in active):
                        continue
                    members = self._member_stops.get(job, {})
                    if helper in members:
                        members[helper].set()
                    else:
                        stop.set()
                        for event in members.values():
                            event.set()
                out = {
                    "name": name,
                    "status": "stopping",
                    **_routing(row),
                    "remote_cancel": "unavailable" if row.get("route") == ROUTE_COORDINATOR else "requested",
                }
                if action == "close":
                    out.update(
                        generation_id=row["id"],
                        remote_archive="pending",
                        retry_advice="Wait for completion, then repeat close.",
                    )
                    if row.get("dropped_turns"):
                        out.update(follow_up="dropped", dropped_turns=row["dropped_turns"])
                else:
                    # An interrupt stops the running turn; the worker stays open and the message runs next.
                    out.update(receipt)
                    out.update(self._followup_view(info))
                    out.update(follow_up="queued", retry_advice="agent_wait for the follow-up's answer.")
                    if replaced:
                        out["replaced_queued_follow_up"] = True
                return out
            if action == "send":
                if row["status"] == "cleanup_pending":
                    raise BridgeError("Archive unconfirmed. Retry agent_close.", code="cleanup_pending")
                self._workspace(row)
                if (row.get("environment") or {}).get("mode") != "managed":
                    self._room_for(1 if helper else len(row.get("helpers") or [name]))
                return self._start(
                    row,
                    args["message"],
                    bundle,
                    only=[helper] if helper else None,
                    files=files,
                    timeout_s=args.get("timeout_s"),
                    queue_timeout_s=args.get("queue_timeout_s"),
                    kind="interrupt" if args.get("interrupt") else "send",
                    request_key=key,
                )
            unread = self._undelivered_turns(row)
            if unread and not args.get("discard_unread"):
                self._save(row)
                return dict(
                    name=name,
                    generation_id=row["id"],
                    status="unread_results",
                    unread_turns=unread,
                    remote_archive=row.get("cancel_archive")
                    or row.get("released", {}).get("remote_archive", "pending"),
                    **({"container": row["released"]["container"]} if row.get("released", {}).get("container") else {}),
                    undelivered=True,
                    retry_advice=(
                        "These turns await delivery. Call agent_wait or agent_result with ack=true. "
                        "Then repeat agent_close."
                    ),
                    **_routing(row),
                )
            row.update(status="archiving", phase="archiving")
            self._save(row)

        # One slow remote archive must not block the profile's entire inbox.
        threads = sorted({t for t in [row.get("thread_id"), *(row.get("threads") or {}).values()] if t})
        archive = "confirmed" if threads else "not_needed"
        container = tailnet = None
        missing_target = False
        settled = {}
        try:
            bundle = self.clients()
            # Forks may exist even when the first turn failed, so release by key whenever workers were tried.
            if row.get("backend") == "dots" and row.get("route") != ROUTE_COORDINATOR and not row.get("dot_receipt"):
                managed = (row.get("environment") or {}).get("mode") == "managed"
                released = release_dot_workers(
                    self._worker_pool(bundle), row, verify_container_s=CONTAINER_STOP_WAIT_S if managed else 0.0
                )
                archive, container = (released["remote_archive"], released.get("container"))
                settled = released
                if archive == "not_needed" and row.get("released"):
                    # An uncertain fork settled by lookup replaces the earlier unknown or pending state.
                    earlier = row["released"]["remote_archive"]
                    rechecked = earlier == "pending" and row["released"].get("reservation")
                    if not rechecked and not (released.get("settled_forks") and earlier in ("unknown", "pending")):
                        archive = earlier
                    container = row["released"].get("container")
                if managed and "unverified" in (container or ""):
                    pool = self._worker_pool(bundle)
                    for helper in row["helpers"]:
                        stored = pool._row(key_hash(worker_key(row, helper))) or {}
                        if stored.get("container") == "unverified" and not stored.get("stop_environment_id"):
                            missing_target = True
                            break
                if row.get("tailnet"):
                    from .tailnet_worker import registry_view

                    tailnet = registry_view(self._worker_pool(bundle), worker_key(row, row["helpers"][0]))
                if archive == "failed":
                    raise BridgeError("Dot worker archive unconfirmed. Retry agent_close.", code="cleanup_pending")
                if archive == "not_needed" and row.get("cancel_archive") in ("confirmed", "failed", "unknown"):
                    # The forks were archived when the first turn was cancelled during their creation.
                    archive = row["cancel_archive"]
            else:
                for tid in threads:
                    bundle.asb.archive_thread(tid)
        except Exception:
            with self.lock:
                current = self._load(path)
                if current["id"] != row["id"] or current["owner"] != self.session:
                    raise BridgeError("Ownership changed during archive. Check agent_list.", code="not_owner") from None
                current.update(status="cleanup_pending", phase="retry archive")
                self._save(current)
            raise
        # A later lookup of known bindings cannot settle a lost creation reply.
        previous = row.get("released") or {}
        if (previous.get("remote_archive") == "unknown" and not settled.get("settled_forks")) or row.get(
            "cancel_archive"
        ) == "unknown":
            archive = "unknown"
        # An uncertain fork the ledger settled without archiving (ambiguous, or unknown without a source) is
        # final: reported once, never retried.
        fork_final = bool(settled.get("fork_final")) and archive == settled.get("remote_archive")
        pending_archive = archive not in ("confirmed", "not_needed") and not fork_final
        pending_slot = False
        if (
            (row.get("environment") or {}).get("mode") == "managed"
            and row.get("slot_owner")
            and previous.get("slot") != "released"
        ):
            pending_slot = not self._release_slot(
                row, "not_needed" if fork_final and not container else archive, container
            )
            if pending_slot and archive == "not_needed":
                archive = "pending"
                settled["reservation"] = "held"
        with self.lock:
            current = self._load(path)
            if current["id"] != row["id"] or current["owner"] != self.session:
                raise BridgeError("Ownership changed during archive. Check agent_list.", code="not_owner")
            pending_stop = (
                pending_archive
                or pending_slot
                or container
                and any(state in ("stopping", "still_running", "unverified") for state in container.split(","))
            )
            receipt = {
                "name": name,
                "generation_id": row["id"],
                **({"follow_up": "dropped", "dropped_turns": row["dropped_turns"]} if row.get("dropped_turns") else {}),
                "status": "cleanup_pending" if pending_stop else "closed",
                **(
                    {
                        "error_code": "cleanup_pending",
                        "retry_after_s": int(FORK_SETTLE_S),
                        "retry_advice": "The bridge cannot confirm fork or slot cleanup yet. "
                        f"Retry agent_close in {int(FORK_SETTLE_S)} seconds.",
                        "next_call": {"tool": "agent_list", "arguments": {}},
                    }
                    if archive == "pending"
                    else {
                        "error_code": "cleanup_pending",
                        "reconciliation_required": True,
                        "retry_advice": "Verify the remote fork and slot before retrying close.",
                    }
                    if pending_archive or (pending_slot and container in (None, "stopped", "not_provisioned"))
                    else self._stop_advice(container, missing_target)
                    if pending_stop
                    else {}
                ),
                **_routing(row),
                "remote_archive": archive,
                **({"reservation": settled["reservation"], "reason": "reserved"} if settled.get("reservation") else {}),
                **(
                    {
                        "fork_final": True,
                        "fork_warning": FORK_AMBIGUOUS_ADVICE if archive == "ambiguous" else FORK_UNKNOWN_ADVICE,
                    }
                    if fork_final
                    else {}
                ),
                **({"container": container} if container else {}),
                **({"tailnet": tailnet} if tailnet else {}),
            }
            if pending_stop:
                current.update(
                    status="cleanup_pending",
                    phase="retry archive" if pending_archive else "retry container stop",
                    released={
                        "remote_archive": archive,
                        "container": container,
                        **({"reservation": settled["reservation"]} if settled.get("reservation") else {}),
                        **({"uncertain_forks": settled["uncertain_forks"]} if settled.get("uncertain_forks") else {}),
                    },
                )
                if pending_archive:
                    keep = {
                        "v",
                        "id",
                        "name",
                        "created_at",
                        "turn",
                        "helpers",
                        "backend",
                        "route",
                        "workers",
                        "environment",
                        "slot_owner",
                        "status",
                        "phase",
                        "released",
                        "closing",
                        "tailnet",
                        "model",
                        "effort",
                        "context_window",
                        "owner",
                        "owner_principal",
                        "owner_transport",
                        "owner_host",
                        "owner_recovery",
                        "owner_version",
                        "owner_started_at",
                        "request_hashes",
                        "request_fields",
                    }
                    current = {k: v for k, v in current.items() if k in keep}
                    current.update(turns=[], requests=[], workspace="off")
                    self.artifacts.drop(row["id"])
                    self._activity.pop(name, None)
                self._save(current)
            else:
                try:
                    self._bury(row, receipt)
                except BridgeError:
                    current.update(
                        status="cleanup_pending",
                        phase="retry close receipt",
                        released={"remote_archive": archive, "container": container},
                    )
                    self._save(current)
                    raise
                path.unlink()
                self._activity.pop(name, None)
                self.artifacts.drop(row["id"])
                self._changes.wake()
                self.batch_members.pop(name, None)
                self.closed_names.update([name, *(row.get("helpers") or [])])
                self.close_receipts[name] = receipt
            return dict(receipt)

    @staticmethod
    def _stop_advice(container, missing_target=False):
        if missing_target:
            return {
                "error_code": "cleanup_pending",
                "reconciliation_required": True,
                "retry_advice": (
                    "The archived worker has no verified container attachment. Retry agent_close once. "
                    "If it is still missing, ask cloud support to reconcile the worker name and close time "
                    "and confirm deletion."
                ),
            }
        if "unverified" in container:
            reason = "The registry could not verify the saved container's state."
        elif "still_running" in container:
            reason = "The platform still reports a connected or running container after archive."
        else:
            reason = "The platform is still deleting the archived container."
        return {
            "error_code": "cleanup_pending",
            "retry_after_s": 30,
            "retry_advice": f"{reason} Retry agent_close in 30 seconds. If it persists beyond 5 minutes, "
            "check the cloud environment service or contact support with the worker name and close time.",
        }

    def close(self):
        try:
            if self.lease.is_locked:
                self._close_jobs()
            self._shutdown.set()
            if self._idle_thread:
                self._idle_thread.join()
            for transfer in self._transfers.values():
                transfer.join()
            with self._pool_lock:
                pool, self._pool = self._pool, None
            if pool is not None:
                # Agent workers outlive this server by design (agent_adopt continues them): detach them
                # (managed ones are archived: container slot). agent_close archives; the janitor archives
                # rows nobody adopts within a day.
                pool.close(keep_adoptable=True)
        finally:
            self.artifacts.drop()
            # An adopter must see the detached pool bindings before the lease becomes free.
            if self.lease.is_locked:
                with self.lock.acquire(timeout=-1):
                    self.lease.release()
                    (self.root / (self.session + ".owner")).unlink(missing_ok=True)

    def stop_queued(self):
        """Under team.lock, cancel unstarted tickets while active workers drain."""
        for (name, number), (stop, _, _) in self.jobs.items():
            row = self._load(self._path(name))
            if str(number) in row.get("recovering", {}):
                stop.set()
            if row["status"] == "queued":
                stop.set()
                self._drop_pending(row, "The MCP server is closing.")

    def _close_jobs(self):
        while True:
            with self.lock.acquire(timeout=-1):
                self.stop_queued()
                threads = [t for _, t, _ in self.jobs.values() if t.is_alive()]
                threads.extend(self._retirements.values())
                if not self.jobs and not self._persisting and not self._retirements:
                    self.closed = True
                    break
            if not threads:
                # The scheduler still owns cancelled tickets awaiting terminal persistence.
                time.sleep(0.05)
            for thread in threads:
                thread.join(timeout=1)
