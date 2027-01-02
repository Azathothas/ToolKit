# SPDX-License-Identifier: 0BSD
"""Named ephemeral workers. Only local results and lifecycle metadata survive a restart."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid
from collections import Counter, deque
from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from filelock import Timeout

from .profile_locks import FileLock
from . import advice as decisions
from . import agent_spec as spec_mod
from . import delivery_files, delivery_ledger, dot_limits, model_health, rescue, retained_inputs
from .activity import Changes, LiveActivity, Steering
from .analytics import _ensure_private_dir
from .arguments import check_assignment_names, codex_settings
from .catalog import ModelCatalog, cached_models
from .container_lock import SLOT_HELD_BY
from .credits import billing_of, require_codex_credits, workspace_exhausted, workspace_text
from .dots_workers import (
    EPHEMERAL_REFUSAL,
    MEMBER_DONE,
    ROUTE_COORDINATOR,
    TurnTimeoutError,
    WorkersCancelled,
    _acquire_deadline,
    _helper_prompts,
    _startup_deadline,
    admission_action,
    batch_phase,
    batch_text,
    beside_answer,
    catalog_default_effort,
    catalog_window,
    fork_doubts,
    fresh_fork,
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
    retry_seconds,
    run_dot_workers,
    run_dots,
    turn_diagnostics,
    validate_dots,
    validate_environment,
    worker_key,
)
from .errors import (
    CLOUD_ENV_BUSY_RETRY_S,
    BridgeError,
    PolicyRefusal,
    SignInMissing,
    ValidationError,
    redact_text,
    require_sign_in,
)
from .fileio import read_shared, settled
from .input_files import member_files
from .registry import process as bridge_env
from .sessions import _atomic_write_json, _utc_now_iso, validate_project_id
from .worker_plane import (
    FORK_AMBIGUOUS_ADVICE,
    FORK_SETTLE_S,
    FORK_UNKNOWN_ADVICE,
    key_hash,
    short_hash,
    turn_confirmation,
)
from .workspace import workspace_tools
from .workspace_path import checked_path
from .workspace_turn import run_workspace_turn

NAME = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"}
TEXT = {"type": "string", "minLength": 1}
BOOL = {"type": "boolean"}
# Check the upper bound only after loading this profile's catalog, even on the first call.
WINDOW = {
    "oneOf": [{"type": "integer", "minimum": spec_mod.CONTEXT_WINDOW_MIN}, {"const": "default"}],
}
ACTIVE = {"queued", "running", "stopping"}
_log = logging.getLogger(__name__)
CONTAINER_STOP_WAIT_S = 10.0
SENT_REFUSED = (
    "The fork or draft slot or its container was unavailable (session limit or connection) after this turn was "
    "submitted. Do not submit the work again before you check what the turn did. "
    "View capacity with bridge_capabilities(slot_only=true)."
)
# Pending cleanup is retried in the background after these waits, then at the last interval.
CLEANUP_RETRY_S = (20, 45, 120, 300, 600)
# After this time a record stops waiting for proof and reports what is known.
CLEANUP_GIVE_UP_S = 86400
CLEANUP_GIVEN_UP = "Cleanup stayed unconfirmed for a day. The bridge stopped checking and left remote work untouched."
# A closed name's record (`<hash>.closed`) keeps a repeated worker_close idempotent across sessions this long.
CLOSED_NAME_TTL_S = 7 * 86400
RELEASE_GRACE_S = 5
# How long uncaptured outputs or a turn without a proven end keep a container while other work waits for it.
RELEASE_CAPTURE_S = 600
# A running turn without any stream event for this long is looked up at the service once.
SILENCE_CHECK_S = 300
SILENCE_ENDED = "The turn ended at the service. Call worker_wait to collect it. Do not send the task again."
# Backoff for a release that the service has not confirmed.
RELEASE_RETRY_S = 15.0
RELEASE_RETRY_MAX_S = 300.0
# How long worker_wait and worker_list compete for a held registry lock before they read without it.
REGISTRY_GRACE_S = 1.0
# Who only looks at the lock of an owner holds it for a moment. A living owner keeps it longer than this.
OWNER_LOOK_S = 1.0
# worker_adopt answers after ADOPT_ANSWER_S while a slow recovery goes on, but only if this session has the worker by
# then. Who meets a living owner needs OWNER_LOOK_S alone to see it, and up to 5 s for the registry before that.
ADOPT_ANSWER_S = 1.5
ADOPT_DECIDE_S = 8.0
REGISTRY_BUSY_NOTE = (
    "Other sessions hold the worker registry. No news was collected. agents shows the last saved state. "
    "Call worker_wait again, or worker_result for a finished turn."
)
RELEASE_WARNING = "Queued managed work will release this container. Unsaved files, processes and memory will be lost."


def _reported_calls(settings):
    confirmed = (settings or {}).get("confirmed") or {}
    counts = [(value.get("context") or {}).get("requests") for value in confirmed.values() if isinstance(value, dict)]
    return sum(counts) if counts and all(isinstance(n, int) for n in counts) else None


def _cleanup_since(row, member=None):
    """When the oldest unfinished cleanup of this record, or of one closing member, first ran."""
    states = row.get("member_cleanup", {})
    times = [state["since"] for name, state in states.items() if member in (None, name)]
    return row.get("cleanup_since") or min(times, default=None)


def _since_queue(row):
    """Elapsed time to one observation. Staging, execution and transfer can overlap."""
    return max(0, int((time.monotonic() - row["_queued_at"]) * 1000))


def _member_usage(row, members, settings, status):
    """Pair observations with their own confirmation before discarding worker state."""
    confirmed = (settings or {}).get("confirmed") or {}
    samples = row.get("_member_usage") or {}
    entries = []
    for member in members:
        own = confirmed.get(member) or {}
        requested = helper_settings(row, member)
        sample = samples.get(member) or {}
        context = own.get("context") or {}
        entries.append(
            {
                "model": own.get("model") or requested["model"],
                "route": own.get("route") or (settings or {}).get("route"),
                "effort": own.get("effort") or requested["effort"],
                "model_source": "confirmed" if own.get("model") else "requested",
                "effort_source": "confirmed" if own.get("effort") else "requested",
                "status": _member_status(own, status),
                "error_code": own.get("error_code"),
                "wall_ms": own.get("duration_ms"),
                "model_calls": sample.get("model_calls", context.get("requests")),
                "usage_partial": bool(sample.get("usage_partial") or context.get("usage_partial")),
                "usage": sample,
            }
        )
    return entries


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
    if any(not sample or sample.get("reasoning_tokens") is None or sample.get("usage_unknown") for sample in samples):
        totals.pop("reasoning_tokens", None)
    from .pricing import merge_buckets

    merge_buckets(totals, [s for s in samples if s and not s.get("usage_unknown")])
    if peaks := [s["peak_input_tokens"] for s in samples if s and "peak_input_tokens" in s]:
        totals["peak_input_tokens"] = max(peaks)
    if not known:
        totals["usage_unknown"] = True
    elif partial or known < len(samples):
        totals["usage_partial"] = True
    return totals


class AdmissionLimit(BridgeError):
    """Quota or local worker capacity refused the request before admission."""


def require_quota(snapshot):
    if not isinstance(snapshot, dict) or (
        snapshot.get("allowed") is not False and snapshot.get("limit_reached") is not True
    ):
        return
    if workspace_exhausted(snapshot):
        raise AdmissionLimit(
            workspace_text(snapshot) + " Only explicit --allow-codex-credits routes are affected.",
            code="out_of_workspace_credits",
        )
    windows = [snapshot.get(key) or {} for key in ("five_hour_window", "weekly_window")]
    reset = max(
        (w["reset_at"] for w in windows if w.get("reset_at") and (w.get("used_percent") or 0) >= 100), default=None
    )
    message = (
        "Codex credits exhausted."
        + (f" Reset {reset}." if reset else "")
        + " Only explicit --allow-codex-credits routes are affected; Dot credits (the default) still run."
    )
    raise AdmissionLimit(message, code="out_of_credits", details={"reset_at": reset})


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
}
FILES = {
    "type": "array",
    "maxItems": spec_mod.MAX_INPUT_FILES,
    "items": {"anyOf": [TEXT, INLINE_FILE]},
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
            spec_mod.worker_tool(action),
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

    def told(field, text):
        """What a model gets wrong without a word. The tool list has a byte budget, so names speak for the rest."""
        return {**field, "description": text}

    common = {"name": NAME}
    generation = {"expected_generation_id": {"type": "string"}}
    pinned = {**common, **generation}
    member_ephemeral = {"type": "boolean", "default": True}
    ephemeral = told(member_ephemeral, "Omit for Dot workers.")
    if allow_codex_credits:
        ephemeral = {**BOOL, "description": "Default true unless Codex worker"}
        member_ephemeral = BOOL
    window = WINDOW
    if not allow_codex_credits:
        window = {
            **WINDOW,
            "oneOf": [{"type": "integer", "minimum": spec_mod.DOTS_CONTEXT_WINDOW_MIN}, {"const": "default"}],
        }
    root_index = {"type": "integer", "minimum": 0}
    request = {
        "force": told(BOOL, "Try once despite a known limit."),
        "request_key": told(TEXT, "Repeat it after a lost reply."),
        "queue_timeout_s": {"type": "number", "minimum": 1, "maximum": spec_mod.SPAWN_TIMEOUT_MAX_S},
        "root_index": root_index,
    }
    return [
        tool(
            "spawn",
            spec_mod.spawn_description(),
            {
                **pinned,
                **request,
                "prompt": TEXT,
                "expect_input": BOOL,
                "backend": {
                    "type": "string",
                    "enum": list(spec_mod.BACKENDS),
                    "default": spec_mod.DEFAULT_BACKEND,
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
                            "ephemeral": member_ephemeral,
                            "model": TEXT,
                            "effort": TEXT,
                            "context_window": window,
                            "files": FILES,
                        },
                    },
                },
                "files": FILES,
                "outputs": told(OUTPUTS, "Files it must return."),
                "require_fresh": told(BOOL, "Refuse unchanged outputs."),
                "ephemeral": ephemeral,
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
                    "enum": ["none", "managed", "machine"],
                    "default": "none",
                },
                "machine": TEXT,
                "workdir": TEXT,
                "allow_writes": BOOL,
                "network": BOOL,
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
                "force": BOOL,
                "request_key": TEXT,
                "message": TEXT,
                "require_fresh": BOOL,
                "interrupt": told(BOOL, "Stop the running turn first."),
                "steer": told(BOOL, "Add to the running turn."),
                "files": FILES,
                "outputs": {k: v for k, v in OUTPUTS.items() if k != "description"},
                "timeout_s": TIMEOUT_S,
            },
            ("name", "message"),
        ),
        tool(
            "list",
            spec_mod.LIST_DESCRIPTION,
            {
                **generation,
                "compact": BOOL,
                "mine": BOOL,
                "name": {"type": "string"},
                "generation_id": {"type": "string"},
                "current": BOOL,
            },
        ),
        tool(
            "wait",
            spec_mod.wait_description(),
            {
                **generation,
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
                **common,
                "expected_generation_id": told(generation["expected_generation_id"], "Refuse a replaced worker."),
                "expected_completion_id": TEXT,
                "expected_files": {
                    "type": "array",
                    "items": TEXT,
                    "minItems": 1,
                },
                "expected_sha256": {"type": "object", "additionalProperties": {"type": "string"}},
                "allow_partial": BOOL,
                "last_completed": told(BOOL, "Latest finished turn."),
                "last_successful": BOOL,
                "ack": told(BOOL, "Mark as read."),
                "all": BOOL,
                "turn": {"type": "integer", "minimum": 1, "description": "Default: latest."},
                "member_turn": {"type": "integer", "minimum": 1},
                "offset": {"type": "integer", "minimum": 0, "description": "next_offset of a page."},
                "limit": {"type": "integer", "minimum": 1},
                "save_to": told(TEXT, "New file. With offset or limit only that page."),
                "root_index": root_index,
                "extract_files": told(BOOL, "Write its FILE blocks to dest."),
                "export_artifacts": told(BOOL, "Save its files to dest."),
                "unpublished_only": BOOL,
                "snapshot": BOOL,
                "inline_artifacts": BOOL,
                "require_fresh": BOOL,
                "strip_prefix": TEXT,
                "dest": told(TEXT, "Relative folder."),
                "overwrite": BOOL,
                "verbose": VERBOSE,
            },
            ("name",),
        ),
        tool("adopt", spec_mod.ADOPT_DESCRIPTION, pinned, ("name",)),
        tool(
            "close",
            spec_mod.CLOSE_DESCRIPTION,
            {
                **pinned,
                "clear_fork_cleanup": BOOL,
                "release_rejected": BOOL,
                "discard_unread": told(BOOL, "Close with unread answers."),
                "abandon": {"type": "array", "items": TEXT},
            },
            ("name",),
        ),
        tool(
            "capabilities",
            spec_mod.CAPABILITIES_DESCRIPTION,
            {"refresh": BOOL, "slot_only": BOOL},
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
def wait_delivery(*, partial=False):
    """The outermost flush settles delivered pages. A failed part releases its own reservations."""
    parent = _delivery.get()
    if parent is not None and not partial:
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
        if success and parent is not None:
            parent.extend(reservations)
            reservations = ()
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
        raise BridgeError(
            "Managed queue full for this profile. Call worker_list before retrying. " + spec_mod.MACHINE_HINT,
            code="busy",
            details=dict(retryable=True, retry_safe=True, request_key_reusable=True),
        )


_schedulers = {}
_scheduler_lock = threading.Lock()


QUEUE_TIMEOUT_S = spec_mod.QUEUE_TIMEOUT_DEFAULT_S
QUEUE_ERROR = spec_mod.error_text("queue_timeout")


def _queue_left(row):
    left = row["_queue_deadline"] - time.monotonic()
    if left <= 0:
        holder = row.get("_slot_holder")
        raise BridgeError(
            f"{QUEUE_ERROR} {_holder_text(holder)}" if holder else QUEUE_ERROR,
            code="queue_timeout",
            details=dict(holder=holder) if holder else None,
        )
    return left


def _holder_text(holder):
    who = f"worker {holder['worker']!r} ({holder['holder']})" if holder.get("worker") else holder["holder"]
    age = f" for {holder['age_s']} s" if "age_s" in holder else ""
    text = f"{SLOT_HELD_BY} {who}{age}, state {holder['state']}. {holder['free_with']}"
    if holder.get("inspect_command"):
        text += f" Profile {holder['profile']}, since {holder['acquired_at']}, owner process {holder['owner_liveness']}. Run {holder['inspect_command']}."
    return text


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


def error_message(exc: BaseException, code: str, model_provider: str | None = None) -> str:
    """The message an agent result shows for a failed turn: the bridge's own text for codes whose message
    the bridge writes, else the documented message of the code (agent_spec.ERROR_CODES), never generic
    quota text and never server text."""
    # A refusal that names the slot holder was written here too.
    own = code in spec_mod.OWN_MESSAGE_CODES or (getattr(exc, "details", None) or {}).get("holder")
    if own or code.startswith(spec_mod.OWN_MESSAGE_PREFIXES):
        message = redact_text(str(exc)) or spec_mod.error_text(code, model_provider)
    else:
        message = spec_mod.error_text(code, model_provider)
    retry = getattr(exc, "retry_after", None)
    if code == "cloud_env_busy" and isinstance(retry, (int, float)) and retry > 0:
        message = message.replace("retry_after_s seconds", f"{math.ceil(retry)} seconds")
    return message


RECOVERY_NOTE = (
    "Turn history lacks usage and may omit settings. "
    "Only saved confirmations appear here. Check worker_result with verbose=true for details."
)


# Pricing inputs that the compact agent views omit; records and the ledger keep them.
_PRICING_DETAIL = frozenset({"tier_tokens", "peak_input_tokens"})


def _compact_receipt(page):
    """Leave full member evidence on the pinned result and targeted roster."""
    for key in ("member_actions", "windows", "lifecycle", "guarantees", "usage", "timing"):
        page.pop(key, None)
    settings = page.pop("settings", None) or {}
    if settings.get("default_substituted_from"):
        # The settings below name both models already.
        for key in ("requested_model", "effective_model"):
            page.pop(key, None)
    changes = {
        k: v
        for k, v in settings.items()
        if k
        in (
            "default_substituted_from",
            "default_substituted_to",
            "reason",
            "refused_at",
            "refused_model",
            "substitutions",
        )
    }
    if changes:
        page["settings"] = changes
    if page.get("suggested_action") == "Work or file collection is pending. Wait for completion.":
        page.pop("suggested_action")
    fields = (
        "name",
        "status",
        "phase",
        "turn",
        "member_turn",
        "batch_turn",
        "queue_reason",
        "queue_position",
        "confirmed",
        "error_code",
        "completion_id",
        "fallback",
        "question_current",
        "outputs_incomplete",
        "unread",
        "first_line",
        "delivery",
        "delivery_modes",
    )
    for part in [*(page.get("assignment_status") or {}).values(), *(page.get("assignments") or [])]:
        if isinstance(part, dict):
            keep = set(fields).union(spec_mod.COMPACT_DECISION_FIELDS)
            call = part.get("next_call") or {}
            args = call.get("arguments") or {}
            ordinary = {
                "worker_wait": "Work or file collection is pending. Wait for completion.",
                "worker_result": f"Read {args.get('name')!r} turn {args.get('turn')} with worker_result.",
            }
            if (
                part.get("status") in ("running", "completed")
                and not part.get("error_code")
                and not part.get("terminal_state")
                and call.get("tool") in ordinary
                and part.get("suggested_action") == ordinary[call["tool"]]
            ):
                keep.difference_update(("suggested_action", "next_call"))
                if part.get("retryable") == page.get("retryable"):
                    keep.discard("retryable")
            for key in part.keys() - keep:
                del part[key]


def _compact_one(c: dict) -> str:
    if not isinstance(c, dict):
        return "?"
    if c.get("recovered") and not c.get("model") and not c.get("effort"):
        return "Recovered without model or effort confirmation." + (
            " Instructions unverified." if c.get("instructions") == "unverified" else ""
        )
    if c.get("status") == "cancelled" and (not c.get("model") or c.get("model_accepted") is False):
        return "Settings unconfirmed because the turn was cancelled."
    verified = turn_confirmation(c)
    if verified is not c and not any(verified.get(k) for k in ("model", "effort", "context_window")):
        return "unconfirmed"
    c = verified
    model = c.get("model") or "unconfirmed"
    effort = c.get("effort") or ("unconfirmed" if c.get("recovered") else "?")
    if c.get("settings_mismatch") or c.get("context_window_mismatch") or c.get("rerouted_to"):
        mark = "changed"
    elif c.get("model_accepted") is False:
        mark = "unconfirmed"
    elif c.get("effort_evidence") in GOOD_EFFORT_EVIDENCE:
        mark = "ok"
    else:
        mark = "effort unverified" if c.get("recovered") else "? effort unverified"
    out = f"{model}/{effort} {mark}"
    if c.get("instructions") in ("unverified", "not_delivered", "unconfirmed"):
        out += f" instructions={c['instructions']}"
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
    """One line for what the server confirmed, e.g. `gpt-6.2-astra/high ok window 828400`."""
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


# Turn kinds that carry a user message to a worker. Each goes through omitted-model selection and its guard.
ADMITTED_KINDS = ("spawn", "send", "interrupt")


def _strip_hint(found, expected):
    """The shared leading folder whose removal makes the extracted paths equal expected_files, if any."""
    parts = [path.split("/") for path in found]
    if not parts or not expected:
        return None
    depth = 0
    while all(len(p) > depth + 1 for p in parts) and len({p[depth] for p in parts}) == 1:
        depth += 1
    for cut in range(depth, 0, -1):
        if {"/".join(p[cut:]) for p in parts} == set(expected):
            return "/".join(parts[0][:cut])
    return None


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
    catalog = {r["slug"]: r for r in models if r.get("slug")}
    windows = {}
    for item in args.get("assignments") or [args]:
        name = item["name"]
        settings = helper_settings(row, name)
        requested = item.get("context_window", args.get("context_window"))
        policy = "standard" if requested == "default" else "max" if requested is None else "explicit"
        value = settings.get("context_window")
        model = catalog.get(settings["model"], {})
        standard = model.get("context_window")
        if value is None:
            value = standard
        windows[name] = {"policy": policy, "resolved": value if type(value) is int else "unknown"}
        if type(value) is int:
            windows[name]["estimated_effective"] = value * 95 // 100
            original = (
                standard if policy == "standard" else requested if policy == "explicit" else catalog_window(model)
            )
            if type(original) is int and value < original:
                windows[name]["clamped_from"] = original
    return windows


def _window_view(row, member=None, *, estimates=True):
    windows = row.get("windows") or {}
    if member:
        windows = {member: windows[member]} if member in windows else {}
    if not windows:
        return {}

    if not estimates:
        # Completed results carry confirmed settings. Keep the original request and clamp.
        windows = {h: {k: v for k, v in w.items() if k != "estimated_effective"} for h, w in windows.items()}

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
    tool = "worker_send" if "message" in fields else "worker_spawn"
    hint = f"Call {tool} with a new request_key for new work."
    raise BridgeError(
        reason + " " + hint,
        code="request_key_retired" if expires else "request_key_conflict",
        details={
            "changed_fields": changed,
            "suggested_action": hint,
            "request_key_reusable": False,
            "retryable": False,
            "retry_safe": False,
            **({"key_expires_at": _key_expiry(expires)} if expires else {}),
        },
    )


def batch_name(args):
    """The spawn name a batch gets when the caller omits it: "<first assignment>-batch". Deterministic, so a
    repeated request_key replays, and a taken name is refused like any other (name_in_use)."""
    assignments = args.get("assignments")
    first = assignments[0].get("name") if isinstance(assignments, list) and assignments else None
    if not isinstance(first, str) or not first:
        raise ValidationError(
            'name is required without assignments, e.g. worker_spawn(name="review", prompt="..."). '
            'A batch may omit it: worker_spawn(assignments=[{"name":"a","prompt":"..."}]) is named "a-batch".'
        )
    return first.strip()[:58] + "-batch"


def _room_warning(reason):
    from .worker_plane import FIRST_SOURCE

    note = f"Dot room fallback ({reason}): requested model and effort are not guaranteed."
    return {
        "guarantees": {"model": False, "effort": False, "reason": reason},
        "note": f"{note} {FIRST_SOURCE}" if reason == "no_fork_source" else note,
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
                row = json.loads(read_shared(path))
            except (OSError, ValueError) as exc:
                raise BridgeError("Cannot verify input staging.", code="invalid_registry") from exc
            if not isinstance(row, dict) or row.get("inputs_ready") is not False:
                continue
            if any(key_hash(f"agent:{row['id']}:{h}")[:12] == access.target.worker for h in row["helpers"]):
                raise BridgeError(
                    "Managed inputs are not ready. Check worker_list before retrying.", code="inputs_not_ready"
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


def _silence(seconds):
    at = datetime.fromtimestamp(time.time() - seconds, UTC).isoformat(timespec="seconds")
    return dict(silent_s=seconds, last_event_at=at)


def _question(text, info):
    # Display only, after the caller has negotiated a question. Never change the stored answer.
    prefix = "[[NEEDS_INPUT]] "
    line = (text or "").rstrip("\r\n")
    if not _member_error(info) and line.startswith(prefix) and len(line.splitlines()) == 1:
        question = line[len(prefix) :].strip()
        if 0 < len(question) <= 512:
            return redact_text(question)
    return None


def _model_clock(evidence, *, running=False):
    if "staging_ms" not in evidence:
        return {}
    end = evidence["deadline_s"]
    clock = dict(staging_ms=evidence["staging_ms"], turn_deadline=datetime.fromtimestamp(end, UTC).isoformat())
    if running and not evidence.get("model_finished"):
        clock["time_left_s"] = max(0, round(end - time.time(), 2))
    return clock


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
    if info.get("status") == "cancelled":
        return "cancelled"
    if info.get("error_code"):
        return info["error_code"]
    if info.get("partial") or info.get("text_complete") is False:
        return "stream_lost"
    if info.get("status", "completed") not in ("completed", "needs_input"):
        return "worker_failed"
    return None


def _complete_answer(turn):
    confirmed = (turn.get("settings") or {}).get("confirmed") or {}
    return not _member_error(turn) and not any(_member_error(info) for info in confirmed.values())


def _member_status(info, default="completed"):
    """Use the same member outcome for billing, roster entries and individual reads."""
    status = info.get("status") or default
    if status in ("completed", "partial_failure") and _member_error(info):
        return "failed"
    return status


def _check_named_model_refusals(observations):
    # Suppress back-to-back submissions for one minute. A later named call can test recovery.
    for observation in observations:
        if observation["age_s"] < 60:
            alternative = observation.get("accepted_alternative")
            step = f"Use {alternative}." if alternative else "Call bridge_capabilities for alternatives."
            raise ValidationError(
                f"Dot refused {observation['model']} for this account {observation['age_s']}s ago. {step}",
                code="model_unavailable",
            )


def _member_error_text(info):
    """A member's error message; batch_aborted names the sibling whose failed start stopped the batch."""
    if info["error_code"] == "cyber_policy" and info.get("policy_error"):
        return info["policy_error"]
    if info["error_code"] == "model_unavailable" and info.get("model_error"):
        return info["model_error"]
    if info["error_code"] == "input_upload_failed" and info.get("staging_error"):
        return info["staging_error"]
    if info["error_code"] == dot_limits.WORKER and (info.get("diagnostics") or {}).get("retry_after"):
        return dot_limits.refusal_text(info["diagnostics"])
    blocker = (info.get("diagnostics") or {}).get("blocked_by")
    if info["error_code"] == "batch_aborted" and isinstance(blocker, str):
        return f"Assignment {blocker!r} could not start, so this assignment did not run. " + (
            "Retry worker_close to verify cleanup."
            if info["diagnostics"].get("remote_archive") in ("failed", "unknown", "pending")
            else "Check member_actions with worker_result on the batch."
        )
    return spec_mod.error_text(info["error_code"])


_BATCH_LABELS = re.compile(r"(?m)^=== [^\n]* ===\n(?:\[failed: [^\]\n]*\]\n?)?")


def _has_answer_text(t):
    """Whether a batch turn holds any member's answer text, not only its headings and failure labels."""
    parts = t.get("parts")
    if isinstance(parts, dict) and parts:
        return any(isinstance(body, str) and body.strip() for body in parts.values())
    return bool(_BATCH_LABELS.sub("", t.get("text") or "").strip())


QUEUE_EXPIRED = "The queue wait expired before admission."


def _turn_error(t, advice):
    """A turn's cause is independent of the current delivery decision."""
    code = t.get("error_code")
    if code == dot_limits.WORKER and (data := t.get("diagnostics") or {}).get("retry_after"):
        return dot_limits.refusal_text(data)
    if code in ("model_unavailable", "cyber_policy", dot_limits.WORKER):
        return t.get("error") or spec_mod.error_text(code)
    if t.get("failed_members") and not t.get("assignment"):
        return f"Every assignment failed ({code})." if t["status"] == "failed" else "Some assignments failed."
    if code == "cancelled":
        if t.get("follow_up") == "dropped":
            return "The queued follow-up was cancelled before admission."
        return "The worker turn was cancelled."
    if t.get("status") == "interrupted":
        return "The worker turn was interrupted."
    if code == "queue_timeout":
        holder = (t.get("error") or "").partition(SLOT_HELD_BY)[1:]
        return "The queue wait expired before admission. " + "".join(holder) if any(holder) else QUEUE_EXPIRED
    if advice.get("submission") == "unknown" and advice.get("error_stage") == "start":
        return f"{code}. {decisions.UNCERTAIN_START}"
    if code == "turn_timeout":
        if advice.get("submission") in ("rejected", "unknown"):
            return "Startup timed out before confirmed admission."
        message = t.get("error") or ""
        reason = message if spec_mod.TURN_CLOCK in message else spec_mod.turn_timeout_text()
        return reason.split(spec_mod.DRAFT_RECOVERY)[0].strip() + " " + spec_mod.STARTUP_RULE
    if code == "stream_lost":
        return "The bridge could not verify the final answer."
    if advice.get("submission") == "unknown" or code in (
        "asb_rpc_error",
        "backend_error",
        "worker_failed",
        "upstream_unavailable",
    ):
        return f"The worker failed ({code})."
    return t.get("error")


def _ended(t):
    code = t.get("error_code")
    return f"{t['status']}, {code}" if code and code != t["status"] else t["status"]


def _no_export_reason(t, advice):
    step = advice.get("suggested_action", "Check worker_list.")
    return f"Turn {t['turn']} ended and has no answer text to save ({_ended(t)}). No file was written. {step}"


def _unaccepted_draft(t, args):
    size = f"{len(t['text'])}-character partial draft"
    if args.get("extract_files"):
        return (
            f"Turn {t['turn']} ended {_ended(t)} with a {size}. "
            "Omit extract_files for incomplete answers. Call worker_result with save_to=path and allow_partial=true."
        )
    return f"Turn {t['turn']} ended {_ended(t)} with a {size}. Repeat worker_result with allow_partial=true to save it."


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
        error = spec_mod.error_text(code, row.get("backend", "codex"))
        if code == "cancelled":
            status = "cancelled"
        elif code in ("model_unavailable", dot_limits.WORKER):
            error = " ".join(dict.fromkeys(_member_error_text(confirmed[m["name"]]) for m in failed))
        elif code != "batch_failed":
            error = f"Every assignment failed ({code}). " + error
    policy_errors = [_member_error_text(confirmed[m["name"]]) for m in failed if m["error_code"] == "cyber_policy"]
    if policy_errors:
        code, error = "cyber_policy", " ".join(dict.fromkeys(policy_errors))
    return dict(
        status=status,
        error_code=code,
        error=error,
        failed_members=failed,
        failed_count=len(failed),
        turn=number,
        generation_id=row["id"],
    )


def _batch_status(status, parts, settings):
    """A successful batch still needs a reply if any selected member asked for one."""
    if status == "completed" and parts:
        confirmed = (settings or {}).get("confirmed") or {}
        if any((confirmed.get(h) or {}).get("status") == "needs_input" for h in parts):
            return "needs_input"
    return status


def _batch_view(row, number, parts, settings):
    """Build the text labels and status from the same member failures."""
    failure = _batch_failure(row, number, parts, settings)
    labels = {m["name"]: m["error_code"] for m in failure.get("failed_members", ())}
    status = _batch_status("completed", parts, settings)
    return {"parts": parts, "text": batch_text(parts, labels), "status": status, **failure}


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


def _dropped_advice(row, member=None):
    """Surface an abandoned follow-up even when recovery returned a good earlier answer."""
    for turn in row.get("turns", ()):
        if (
            turn.get("follow_up") == "dropped"
            and (not row.get("closing") or turn["turn"] in row.get("dropped_turns", ()))
            and (member is None or member in turn.get("helpers", ()))
            and turn.get("outcome") != spec_mod.CANCELLED_BY_REQUEST
            and not rescue.replacement_turn(row, turn, row["name"])
        ):
            return dict(
                status="partial_failure", error_code=turn["error_code"], error="A follow-up never reached admission."
            )
    return {}


def _terminal_state(row, t, member, info, waited, code, decision):
    receipt = info.get("diagnostics") or {}
    if not code:
        return None
    if info.get("outcome") == spec_mod.CANCELLED_BY_REQUEST or t.get("outcome") == spec_mod.CANCELLED_BY_REQUEST:
        return spec_mod.CANCELLED_BY_REQUEST
    if t.get("follow_up") == "dropped" and rescue.replacement_turn(row, t, member):
        return "superseded"
    if t.get("follow_up") == "dropped":
        return "queue_expired" if code == "queue_timeout" else "dropped"
    if code == "cancelled" and not (info.get("recovered") or t.get("recovered")):
        return spec_mod.CANCELLED_BY_REQUEST
    rejected = code in ("not_submitted", "queue_timeout") or decision == "retry"
    if rejected and rescue.replacement_turn(row, t, member):
        return "superseded"
    if code == "not_submitted":
        return "not_submitted"
    if decision == "reconcile":
        return None
    if (
        code == "queue_timeout"
        and receipt.get("submission") == "rejected"
        and receipt.get("remote_turn_created") is False
        and receipt.get("remote_archive") in ("confirmed", "not_needed")
    ):
        return "queue_expired"
    if receipt.get("submission") == "rejected":
        return None
    if code in ("turn_timeout", "stream_lost"):
        body = t["parts"].get(member) if t.get("parts") else t.get("text")
        if body and body.strip():
            return "timeout_draft" if code == "turn_timeout" else "stream_draft"
    if decision == "wait" or code in ("turn_timeout", "stream_lost"):
        if not waited and row.get("id") and not delivery_ledger.confirmed(row, t, member):
            return "undelivered"
        return "timeout_empty" if code == "turn_timeout" else "delivered"
    return None


def _failure_fields(t):
    if t.get("assignment") or not (t.get("failed_members") or t.get("omitted_members")):
        return {}
    return {
        key: t[key]
        for key in ("status", "error", "error_code", "failed_members", "failed_count", "turn", "generation_id")
    } | {"partial": _has_answer_text(t)}


PERSIST_TIMEOUT_S = 5.0


class AgentTeam:
    gateway_use = None  # Only teams created by an HTTP gateway use its account shares.

    def __init__(
        self,
        home,
        clients,
        *,
        max_wait=spec_mod.DEFAULT_WAIT_S,
        tool_set="workers",
        max_chars=spec_mod.DEFAULT_PAGE_CHARS,
        allow_write=False,
        allow_codex_credits=False,
        result_root=None,
        default_effort=None,
        default_model=None,
        codex_default_effort=None,
        fork_seed=None,
        gateway_activity=None,
    ):
        from .worker_plane import fork_seed_policy

        effort = default_effort or bridge_env.get("DOT_BRIDGE_DEFAULT_EFFORT", "").strip()
        if effort:
            from .install_mcp import validate_worker_effort

        self.default_effort = validate_worker_effort(effort) if effort else None
        self.codex_default_effort = codex_default_effort
        self.effort_source = "server --default-effort" if default_effort else "server DOT_BRIDGE_DEFAULT_EFFORT"
        # An operator's choice counts as a named model: a refusal is reported, never replaced.
        model = default_model or bridge_env.get("DOT_BRIDGE_DEFAULT_MODEL", "").strip()
        if model:
            from .install_mcp import validate_worker_model

        self.default_model = validate_worker_model(model) if model else None
        self.fork_seed = fork_seed_policy(fork_seed)
        self.client_roots = None
        self.http = False
        self.http_peer = None
        self.http_workspace_root = None
        self._stale_notified = False
        self.root = home / ".dot_bridge" / "agents"
        # worker_result save_to / extract_files write only here (the MCP server's working directory or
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
        self.artifacts = TurnArtifacts(
            self.session, home, has_multiple_roots=lambda: not self.http and len(self.client_roots or ()) > 1
        )
        self._capturing = {}
        self._rescues = {}
        self._admission_leases = {}
        self._drained = threading.Condition()
        self.host = "unknown"
        self.version = ""
        self.started = _utc_now_iso()
        self.lock = FileLock(str(self.root / "team.lock"), timeout=5)
        self.lease = FileLock(str(self.root / (self.session + ".owner")), thread_local=False)
        self.jobs = {}
        self.gateway_activity = gateway_activity
        self._persisting = set()
        self._storage_failures = {}
        self._member_stops = {}
        self._archiving_members = set()
        self._discard_closes = {}
        self._finishing_closes = set()
        # The transport reads immutable snapshots without blocking its input loop on team.lock.
        self.batch_members = {}
        self._activity = {}
        self._changes = Changes()
        self._controls = {}
        # Workers each running job drives (a batch spawn runs one per assignment).
        self.job_workers = {}
        from .worker_plane import ForkQueue

        self._fork_queue = ForkQueue()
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
        self._cleaner = None
        self._cleaner_lock = threading.Lock()
        self._cleanup_due = threading.Event()
        self._cleanup_retries = {}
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
                    retained_inputs.sweep(self.root)
            except (Timeout, OSError):
                retained_inputs.schedule(self.root, time.time() + 1)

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
        if "adopting" in row and not re.fullmatch("[0-9a-f]{32}", row["adopting"]):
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
                for name, info in (config.get("confirmed") or {}).items():
                    if not isinstance(info, dict):
                        raise ValueError
                    config["confirmed"][name] = turn_confirmation(info, record.get("status"))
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
            row = json.loads(read_shared(path))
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
                if not scheduling:
                    if "timeout" not in row:
                        managed = (row.get("environment") or {}).get("mode") == "managed"
                        row["timeout"] = (
                            spec_mod.MANAGED_TIMEOUT_DEFAULT_S if managed else spec_mod.SPAWN_TIMEOUT_DEFAULT_S
                        )
                    retained_inputs.scrub_retry_inputs(row)
                if scheduling:
                    # Cross-owner FIFO and name checks only need admission metadata.
                    fields = (
                        "id",
                        "name",
                        "helpers",
                        "released_names",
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
                    if (
                        not failure
                        and _batch_status(turn["status"], turn["parts"], turn.get("settings")) == "needs_input"
                    ):
                        turn["status"] = "needs_input"
                        if row["status"] == "completed" and row["turn"] == turn["turn"]:
                            row.update(status="needs_input", phase="needs_input")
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
                if (row.get("environment") or {}).get("mode") == "managed":
                    # Older keyed submissions may retain only the hash of the requested path list.
                    for request, fields in row.get("request_fields", {}).items():
                        receipt = row.get("send_receipts", {}).get(request, {})
                        origin = row.get("request_origins", {}).get(request, {})
                        spawn = origin.get("action") == "spawn" or fields.get("action") == _digest("spawn")
                        if not receipt and not spawn:
                            continue
                        number = str(receipt.get("turn", 1))
                        if any(
                            str(t["turn"]) == number
                            and (t.get("follow_up") == "dropped" or t.get("error_code") == "not_submitted")
                            for t in row["turns"]
                        ):
                            continue
                        digest = fields.get("outputs")
                        if not digest or digest == _digest([]):
                            continue
                        targets = [receipt["name"]] if receipt.get("batch") else row["helpers"]
                        plans = row.setdefault("captures", {}).setdefault(number, {})
                        for member in targets:
                            plans.setdefault(member, dict(paths=[], manifest_hash=digest))
                    for turn in row["turns"]:
                        key = str(turn["turn"])
                        for h, info in ((turn.get("settings") or {}).get("confirmed") or {}).items():
                            plan = row.get("captures", {}).get(key, {}).get(h)
                            # A receipt can outlive the capture index. Generated media has no workspace path.
                            items = {i["path"]: i for i in info.get("artifacts", []) if not i.get("generated")}
                            paths = [*items, *info.get("missing_outputs", [])]
                            if paths and not (plan and plan["paths"]):
                                plan = row.setdefault("captures", {}).setdefault(key, {}).setdefault(h, {})
                                # A surviving subset cannot prove the original declaration.
                                if not plan.get("manifest_hash") or plan["manifest_hash"] == _digest(paths):
                                    plan["paths"] = paths
                            if plan:
                                # Recover lost pins before synchronizing a stale terminal receipt.
                                for path_name, item in items.items():
                                    plan.setdefault("items", {}).setdefault(path_name, item)
                                    plan.setdefault("digests", {}).setdefault(path_name, item["sha256"])
                                if plan["paths"]:
                                    self._sync_outputs(info, plan)
                return row
        except OSError as exc:
            raise BridgeError("Unreadable worker record. Preserve it for recovery.", code="invalid_registry") from exc
        except (ValueError, TypeError, KeyError, AttributeError, ValidationError, RecursionError, OverflowError):
            pass
        raise BridgeError("Unreadable worker record. Preserve it for recovery.", code="invalid_registry")

    def _save(self, row):
        if source := row.get("retry_inputs"):
            if row.get("closing"):
                row.pop("retry_inputs")
            else:
                # Large member retries retain equality proofs and attachment descriptors.
                source = row["retry_inputs"] = dict(
                    source, assignments=[task.copy() for task in source.get("assignments", ())]
                )
                for group in [source, *source["assignments"]]:
                    options = {k: v for k, v in group.items() if k not in ("name", "files", "assignments", "_omitted")}
                    kept = decisions.bounded_arguments(options)
                    for key in options.keys() - kept.keys():
                        group.setdefault("_omitted", {})[key] = _digest(group.pop(key))
        rescue.prune_replay_arguments(row)
        if row["status"] in ("cleanup_pending", "archiving"):
            row.setdefault("cleanup_since", time.time())
        else:
            row.pop("cleanup_since", None)
        row["heartbeat_at"] = _utc_now_iso()
        # Delivery receipts are reusable. Keep the original operation identity independently.
        for key, receipt in row.get("send_receipts", {}).items():
            row.setdefault("request_origins", {}).setdefault(
                key,
                dict(
                    action="spawn" if receipt.get("retry_spawn") else "send", turn=receipt["turn"], name=receipt["name"]
                ),
            )
        # Only a new dispatch marker carries this guard. Acquire it at the write,
        # after obtaining the registry lock, and release it before any RPC.
        with row.pop("_dispatch_guard", nullcontext()):
            _atomic_write_json(self._path(row["name"]), row)
        if row["status"] == "cleanup_pending":
            self._start_cleaner()
            self._cleanup_due.set()
        self._changes.wake()
        if row.get("helpers") and row["helpers"] != [row["name"]]:
            self.batch_members[row["name"]] = tuple(row["helpers"])

    def _own(self, row, http_client=None):
        if not self.lease.is_locked:
            self.lease.acquire(timeout=0)
        host, version = http_client or (self.host, self.version)
        transport, principal = self._custody()
        if row.get("owner") and row["owner"] != self.session:
            row["attachment_owner_from"] = row["turn"] + 1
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

    def _absent(self, row, wait=0):
        """Whether the owner of a row is gone. Without `wait`, another look at its lock can hide that for a moment."""
        if row["owner"] == self.session:
            return False
        return not self.owner_present(self.root, row["owner"], wait)

    @staticmethod
    def owner_present(root, owner, wait=0):
        path = root / (owner + ".owner")
        if not path.exists():
            return False
        try:
            with FileLock(str(path), timeout=wait):
                return False
        except Timeout:
            return True

    def _adoption_pending(self, row):
        owner = row.get("adopting")
        return bool(owner and not self._absent({"owner": owner}))

    def _adopting_here(self, row):
        """The reservation of this worker is ours. Another program can hold it while our own attempt still runs."""
        lease = self._admission_leases.get(self._path(row["name"]))
        return bool(lease and Path(lease.lock_file).name == f"{row.get('adopting')}.owner")

    def _transfer_progress(self, row, *, recovery_only=False):
        files = []
        for number, plans in row.get("captures", {}).items():
            for member, plan in plans.items():
                if self._collecting(row, plan) and (not recovery_only or plan.get("recollecting")):
                    saved = self.artifacts.verified(row["id"], int(number), plan)
                    files.append(
                        dict(
                            name=member,
                            turn=int(number),
                            collector=short_hash(plan.get("collector") or row["owner"]),
                            files_done=len(saved),
                            files_total=len(plan["paths"]),
                            paths=[p for p in plan["paths"] if p not in saved],
                        )
                    )
        return files

    def _adoption_poll(self, row, *, discard=False, member=None, number=None):
        progress = self._transfer_progress(row)
        controls = {}
        if not discard and self._path(row["name"]) in self._rescues:
            controls = dict(
                self._recovery_controls(row),
                name=member or row["name"],
                turn=number or row["turn"],
                error_code="recovering",
            )
        if progress and not discard:
            transfer = self._scoped_transfer(self._transfer_advice(row["id"], progress), number, member)
            if controls:
                if poll := transfer.get("next_call"):
                    transfer["transfer_call"] = poll
                return dict(transfer, **controls, generation_id=row["id"], phase="recovering", available=False)
            if transfer.get("transfer_state"):
                return dict(
                    name=member or row["name"],
                    generation_id=row["id"],
                    turn=transfer["files_to_rescue"][0]["turn"],
                    phase="capture",
                    permitted_actions=["observe"],
                    **transfer,
                )
            return dict(
                name=member or row["name"],
                generation_id=row["id"],
                turn=number or row["turn"],
                status="running",
                phase="recovering",
                available=False,
                retry_after_s=2,
                permitted_actions=["observe"],
                **transfer,
            )
        return (
            dict(
                name=row["name"],
                generation_id=row["id"],
                turn=row["turn"],
                status="running",
                phase="recovering",
                available=False,
                retry_after_s=2,
            )
            | self._guidance(row, discard=discard)
            | controls
        )

    @staticmethod
    def _transfer_advice(generation_id, progress):
        return dict(
            transfer_state="in_progress",
            status="running",
            available=False,
            files_to_rescue=progress,
            retry_after_s=2,
            collector=progress[0]["collector"],
            retryable=True,
            retry_safe=True,
            suggested_action="File collection is running. Poll this turn in two seconds.",
            next_call=dict(
                tool="worker_result",
                arguments=dict(
                    name=progress[0]["name"], turn=progress[0]["turn"], expected_generation_id=generation_id
                ),
            ),
        )

    @staticmethod
    def _scoped_transfer(decision, number, member):
        """Keep a pinned transfer's progress, collector and continuation on the same entry."""
        if not decision.get("transfer_state") or not (member or number):
            return decision
        selected, other = [], []
        for entry in decision["files_to_rescue"]:
            if (not member or entry["name"] == member) and (not number or entry["turn"] == number):
                selected.append(entry)
            else:
                other.append(entry)
        if not other:
            return decision
        generation_id = decision["next_call"]["arguments"]["expected_generation_id"]
        background = AgentTeam._transfer_advice(generation_id, other)
        if selected:
            return dict(AgentTeam._transfer_advice(generation_id, selected), background_transfer=background)
        return dict(
            background_transfer=background, next_call=None, suggested_action="File collection continues on other work."
        )

    @staticmethod
    def _sync_outputs(info, plan):
        items = plan.get("items", {})
        extra = [item for item in info.get("artifacts", []) if item["path"] not in plan["paths"]]
        info["artifacts"] = [items[p] for p in plan["paths"] if p in items] + extra
        info.pop("missing_outputs", None)
        if missing := [p for p in plan["paths"] if p not in items]:
            info["missing_outputs"] = missing

    def _facts(self, row, member=None, *, discard=False, omitted=None, collected=()):
        adopting = self._adoption_pending(row)
        lost = bool(row.get("owner") and self._absent(row) and not adopting)
        peer = row.get("owner", self.session) != self.session and not lost
        if adopting:
            peer = not self._adopting_here(row)
        pending = self._pending_work(row, member)
        items = list(rescue.observations(row, self.artifacts))
        for item in items:
            retry = item.get("unsent", {})
            if retry.get("omitted_hashes", ({}, {}))[1]:
                retry["arguments"].pop("assignments", None)
        if row.get("held_workspace"):
            # A managed handoff can advance only one assignment. Publish the
            # same next reservation in the batch and each dependent member.
            first_retry = None
            for item in items:
                retry = item.get("unsent", {})
                if retry.get("tool") == "worker_spawn" and not retry.get("repeated"):
                    if first_retry is None:
                        first_retry = retry
                    else:
                        item["unsent"] = first_retry
        outstanding = [
            dict(
                name=i["name"],
                proof=i["rejection_proof"],
                **decisions.call_fields(
                    dict(
                        tool="worker_spawn",
                        arguments=i["unsent"]["arguments"],
                        template=True,
                        required=i["unsent"]["required"],
                        **({"attachments": i["unsent"]["attachments"]} if i["unsent"].get("attachments") else {}),
                    )
                ),
            )
            for i in items
            if i.get("rejection_proof")
            and not any(i["name"] in members and n > i["turn"] for n, members in pending.items())
        ]
        # An accepted queued operation survives unrelated later turns. Keep the
        # ordered identities visible even when the next action is to wait or read.
        pending_operations = {}
        if row.get("dropped_turns"):
            for item in decisions.ordered_retries(items):
                retry = item["unsent"]
                if key := retry["arguments"].get("request_key"):
                    pending_operations.setdefault(
                        (item["turn"], key),
                        dict(turn=item["turn"], tool=retry["tool"], name=retry["arguments"]["name"], request_key=key),
                    )
        if member:
            outstanding = [entry for entry in outstanding if entry["name"] == member]
            items = [i for i in items if i["name"] == member]
        if omitted:
            items.append(omitted)
        roots = getattr(self, "client_roots", None) if not self.http else None
        index = omitted["selection"].get("root_index", 0) if omitted else 0
        root = (roots[index] if roots else None) if roots is not None else self.result_root
        turns = {t["turn"]: t for t in row["turns"]}
        if partial := row.get("partial_batch"):
            turns[partial["turn"]] = partial
        for item in items:
            # Even an empty terminal answer has a status receipt required by close.
            # Project this response's reservations, without treating an omitted body as read.
            t, h = turns[item["turn"]], item["name"]
            if item.get("question"):
                item["question"] = _question(item["question"], {}) or item["question"]
            if (
                not rescue.answer(t, h)
                and not item.get("unsent")
                and (not item.get("uncertain") or item.get("legacy_submission"))
                and not delivery_ledger.confirmed(row, t, h)
                and delivery_ledger.cursor(row, t, h) not in collected
            ):
                item["offset"] = 0
            if (
                item.get("question")
                or item.get("text_missing")
                or "damaged_blocks" in item
                or item.get("unsent", {}).get("tool") == "worker_send"
            ):
                try:
                    refuse_missing_history(row, item["name"])
                except BridgeError:
                    item["send_blocked"] = "The worker history is unavailable. Do not resend."
                if row.get("released") or row.get("closing"):
                    item["send_blocked"] = "The worker cannot accept another message."
                if any(t.get("unresolved") for t in row.get("turns", ())):
                    item["send_blocked"] = "A previous submission remains unresolved. Do not resend."
            if item.get("dest") and root:
                base = item["dest"]
                index = 0
                while (Path(root) / item["dest"]).exists():
                    index += 1
                    item["dest"] = f"{base}-{index}"
        batch_retry_pending = row.get("status") in ACTIVE and any(
            item.get("unsent", {}).get("tool") == "worker_spawn" for item in items
        )
        keyed_batch = len(row.get("helpers", ())) > 1 and any(
            call.get("tool") == "spawn"
            and call.get("retry")
            and (
                call.get("retry_of")
                or call.get("retry_members")
                or any(
                    receipt.get("retry_spawn") and receipt.get("turn") == int(number)
                    for receipt in row.get("send_receipts", {}).values()
                )
            )
            for number, call in row.get("original_calls", {}).items()
        )
        retry_states = self._roster_status(row) if keyed_batch else {}
        return dict(
            name=row["name"],
            id=row.get("id"),
            member=member,
            peer=peer,
            lost=lost,
            transfer=self._transfer_advice(row["id"], progress)
            if (lost or peer) and (progress := self._transfer_progress(row, recovery_only=not lost))
            else None,
            recovering=bool(row.get("recovering") or adopting),
            pending=bool(pending or adopting or batch_retry_pending or (not member and row.get("status") in ACTIVE)),
            discard=discard or row.get("id") in self._discard_closes,
            items=items,
            writable=bool(root),
            retire=bool(
                (
                    row.get("closing")
                    and any(
                        t.get("outcome") == spec_mod.CANCELLED_BY_REQUEST or t["status"] == "cancelled"
                        for t in row["turns"]
                    )
                )
                or row.get("rescuing")
                or row.get("released")
                or row.get("status") == "cleanup_pending"
            ),
            cleanup_pending=row.get("status") == "cleanup_pending",
            pending_operations=list(pending_operations.values()),
            batch_retry_pending=batch_retry_pending,
            outstanding=outstanding if row.get("owner") == self.session else [],
            batch_counts=self._retry_batch_counts(retry_states) if retry_states else None,
            failed_batch_member=next(
                (
                    (h, entry["turn"])
                    for h, entry in retry_states.items()
                    if self._batch_count_status(entry) in ("failed", "cancelled")
                ),
                None,
            )
            if not member
            else None,
        )

    @staticmethod
    def _batch_count_status(state):
        status = state["status"]
        return "failed" if status in ("interrupted", "partial_failure", "outputs_incomplete") else status

    @classmethod
    def _retry_batch_counts(cls, states):
        counts = dict(completed=0, failed=0, cancelled=0)
        for state in states.values():
            status = cls._batch_count_status(state)
            counts[status] = counts.get(status, 0) + 1
        return counts

    def _pending_work(self, row, member=None):
        pending = {}
        for key, helpers in row.get("inflight", {}).items():
            pending[int(key)] = set(self._waiting(row, key, helpers))
        for number, helpers in self._queued_targets(row).items():
            pending.setdefault(number, set()).update(helpers)
        for key, plans in row.get("captures", {}).items():
            for h, plan in plans.items():
                if self._collecting(row, plan):
                    pending.setdefault(int(key), set()).add(h)
        if self._adoption_pending(row) or row.get("id") in self._discard_closes:
            pending.setdefault(row["turn"], set()).update(row["helpers"])
        for helpers in pending.values():
            helpers.difference_update(row.get("released_names", ()))
        return {
            n: sorted(hs if member is None else hs & {member})
            for n, hs in pending.items()
            if hs and (member is None or member in hs)
        }

    def _closing(self, row):
        """(turn, members) of a batch whose last member has ended and whose outcome this session writes just now."""
        partial = row.get("partial_batch")
        if not partial or row.get("owner") != self.session or (row["name"], partial["turn"]) not in self.jobs:
            return None
        if row.get("inflight", {}).get(str(partial["turn"])) != []:
            return None
        return partial["turn"], [h for _, t, h, _ in self._unread(row, set(partial["parts"])) if t is partial]

    def _guidance(self, row, member=None, *, discard=False, collected=()):
        facts = self._facts(row, member, discard=discard, collected=collected)
        if member and facts["pending_operations"]:
            facts = self._facts(row, discard=discard, collected=collected)
        return decisions.guidance(facts)

    @staticmethod
    def _substitution_receipt(row, number=None, member=None, member_turns=None):
        helpers = [member] if member else row.get("helpers", ())
        receipts = {}
        for helper in helpers:
            turn = (member_turns or {}).get(helper, number or row.get("turn"))
            snapshots = row.get("substitutions", {})
            # Older journals recorded changes only. A later retry cannot describe an earlier turn.
            per = snapshots.get(str(turn))
            if per is None:
                prior = max((int(n) for n in snapshots if int(n) <= turn), default=None)
                per = snapshots.get(str(prior))
            if per is None and row.get("default_substitution"):
                original = row.get("original_calls", {}).get("1", {})
                if "model" not in original.get("members", {}).get(helper, ()):
                    per = {helper: row["default_substitution"]}
            receipt = (per or {}).get(helper)
            if receipt and receipt.get("refused_model", receipt.get("default_substituted_from")) != receipt.get(
                "default_substituted_to"
            ):
                receipts[helper] = receipt
        if not receipts:
            return {}
        first = next(iter(receipts.values()))
        if len(receipts) == len(helpers) and all(value == first for value in receipts.values()):
            return first
        return {"substitutions": receipts}

    def _project(self, row, page, member=None, *, collected=(), generation_view=False):
        """Attach one generation decision and independent decisions to its displayed members."""
        if provenance := self._substitution_receipt(row, page.get("turn"), member, page.get("member_turns")):
            page["settings"] = {**(page.get("settings") or {}), **provenance}
            if refused := provenance.get("default_substituted_from"):
                page.update(requested_model=refused, effective_model=provenance["default_substituted_to"])
        own = row.get("helper_settings") or {}
        aliases = {own.get(h, {}).get("model_alias") for h in ([member] if member else row.get("helpers", ()))}
        if len(aliases) == 1 and (alias := aliases.pop()):
            requested, _, effective = alias.partition("->")
            page.update(requested_model=requested, effective_model=effective)
        facts = self._facts(row, member, collected=collected)
        if not page.get("outputs_incomplete"):
            # Damaged blocks that nobody declared concern only the page that shows them.
            for item in facts["items"]:
                item.pop("damaged_blocks", None)
        if row.get("helpers") != [row["name"]] and page.get("turn"):
            page["batch_turn"] = page["turn"]
        page.pop("first_read", None)
        page.update(self._delivery_state(row, member, items=facts["items"], collected=collected))
        facts["cancelled_turn"] = page.get("status") == "cancelled"
        displayed_member = member or (page.get("name") if page.get("name") in row.get("helpers", ()) else None)
        if (
            not facts["pending_operations"]
            and page.get("follow_up") == "superseded"
            and (replacement := page.get("superseded_by"))
        ):
            decision = dict(
                retryable=False,
                retry_safe=False,
                request_key_reusable=False,
                next_call=dict(
                    tool="worker_result",
                    arguments=dict(name=page["name"], turn=replacement, expected_generation_id=row["id"]),
                ),
                suggested_action=f"Read the replacement result for turn {replacement}.",
            )
        elif member and facts["pending_operations"]:
            decision = self._guidance(row, collected=collected)
        else:
            decision = decisions.guidance(facts)
        self._apply_rescue(
            page,
            decision,
            number=None if generation_view else page.get("turn"),
            member=displayed_member,
        )
        actions = []
        states = page.get("assignment_status") or {}
        parts = page.get("assignments") or []
        for h, part in [(p["name"], p) for p in parts if isinstance(p, dict)] + list(states.items()):
            if h != row["name"] and (number := part.get("turn")):
                part["batch_turn"] = number
                part["member_turn"] = self._send_identity(row, h, number)["member_turn"]
            if provenance := self._substitution_receipt(row, part.get("turn"), h):
                part["settings"] = {**(part.get("settings") or {}), **provenance}
            if h in row.get("released_names", ()):
                self._apply_rescue(part, {})
                continue
            if member and h != member:
                own_facts = self._facts(row, h, collected=collected)
            else:
                own_facts = facts
            own = dict(
                own_facts,
                member=h,
                failed_batch_member=None,
                outstanding=[entry for entry in own_facts["outstanding"] if entry["name"] == h],
                items=[i for i in own_facts["items"] if i["name"] == h],
                cancelled_turn=part.get("status") == "cancelled",
                pending=bool(self._pending_work(row, h))
                or (own_facts["pending"] and any(i.get("unsent") for i in own_facts["items"] if i["name"] == h)),
            )
            part.pop("first_read", None)
            part.update(self._delivery_state(row, h, items=own["items"], collected=collected))
            guidance = decision if facts["pending_operations"] else decisions.guidance(own)
            guidance = self._apply_rescue(part, guidance, number=part.get("turn"), member=h)
            if not states and guidance["suggested_action"] != decisions.DELIVERED:
                kind = "answer" if guidance.get("question") else "retry" if guidance.get("retry_safe") else "inspect"
                actions.append(dict(name=h, action=kind, **guidance))
        if actions:
            page["member_actions"] = actions
        else:
            page.pop("member_actions", None)
        if row.get("recovering") and page.get("phase") == "recovering":
            page.update(self._recovery_controls(row))
        return page

    @classmethod
    def _queued_selection(cls, row, number, member):
        helpers = [member] if member else row["helpers"]
        if "model" not in row or "effort" not in row:
            # Older records can lack the spawn settings needed for a selection receipt.
            return {}
        requested = {h: helper_settings(row, h) for h in helpers}
        models = {s["model"] for s in requested.values()}
        windows = {s["context_window"] for s in requested.values()}
        return dict(
            effective_model=models.pop() if len(models) == 1 else "mixed",
            resolved_context_window=windows.pop() if len(windows) == 1 else "mixed",
            settings=dict(
                requested=requested[helpers[0]] if len(helpers) == 1 else requested,
                **cls._substitution_receipt(row, number, member),
            ),
        )

    def _capture_view(self, row, number=None, helper=None, *, assignments=None):
        state = self._capture_state(row, number, helper, assignments=assignments)
        if state or row.get("rescuing"):
            self._apply_rescue(state, self._guidance(row, helper), number=number, member=helper)
        return state

    def _capture_state(self, row, number=None, helper=None, *, assignments=None):
        """Show transfer progress and verify completed manifests, including older turns on close."""
        if self._adoption_pending(row):
            return self._adoption_poll(row, member=helper, number=number)
        result = {}
        absent = self._absent(row) if row.get("captures") else False
        for key, states in reversed(list(row.get("captures", {}).items())):
            if number is not None and int(key) != number:
                continue
            turn = next((t for t in row["turns"] if t["turn"] == int(key)), None)
            partial = row.get("partial_batch") or {}
            if not turn and partial.get("turn") == int(key):
                turn = partial
            for member, state in states.items():
                if member in row.get("released_names", ()):
                    continue
                if helper and helper != member:
                    continue
                info = (((turn or {}).get("settings") or {}).get("confirmed") or {}).get(member, {})
                if turn and turn.get("partial") and not info and not state.get("active"):
                    continue
                if turn and not self._declared_turn(turn, member, info):
                    continue
                paths = state["paths"]
                if number is None and state.get("continued_by"):
                    pending = rescue.remaining(row, state, member)
                    paths = [p for p in paths if p in pending or p in state.get("items", {})]
                    if not paths:
                        continue
                saved = self.artifacts.verified(row["id"], int(key), state)
                missing = [p for p in paths if p not in saved]
                active = self._collecting(row, state)
                committed = bool(turn) and not active
                never = [p for p in missing if p not in state.get("items", {})]
                damaged = [p for p in missing if p not in never]
                facts = dict(
                    answer_status=info.get("status")
                    or (turn or {}).get("status")
                    or state.get("files_terminal")
                    or state.get("remote_status")
                    or row["status"],
                    answer_error_code=info.get("error_code")
                    or (
                        (turn or {}).get("error_code")
                        if ((turn or {}).get("helpers") or row["helpers"]) == [member]
                        else None
                    ),
                    files_status="collecting" if active else "complete" if paths and not missing else "incomplete",
                    never_captured=never if turn or active or absent else [],
                    damaged_outputs=damaged,
                )
                if not turn and not active and not any(a.get("tries") for a in state.get("attempts", {}).values()):
                    facts.update(files_status="not_attempted_yet")
                gone = (row.get("released") or {}).get("container") in ("stopped", "not_provisioned")
                gone = gone or state.get("capture_error") in ("worker_lost", "cloud_env_expired")
                snapshot = dict(
                    turn=int(key),
                    assignment=member,
                    available=committed and bool(paths) and not missing,
                    files_done=len(saved),
                    files_total=len(paths) if paths else None,
                    bytes=sum(i["bytes"] for i in saved.values()),
                    current_file=state.get("current_file"),
                    current_bytes=state.get("current_bytes", 0),
                    transfer_ms=state.get("transfer_ms", 0),
                    last_remote_observation=state.get("last_remote_observation"),
                    remote_status=state.get("remote_status"),
                    last_durable_checkpoint=state.get("last_durable_checkpoint"),
                    workspace_reachable=False if gone else state.get("workspace_reachable"),
                )
                if missing:
                    failures = snapshot["failures"] = {}
                    for path in missing:
                        attempt = state.get("attempts", {}).get(path, {})
                        failures[path] = {
                            "cause": "in_progress"
                            if active and path == state.get("current_file")
                            else "workspace_gone"
                            if gone and attempt.get("cause") != "missing_in_workspace"
                            else attempt.get("cause", "transfer_failed" if path in damaged else "not_tried"),
                            "tries": attempt.get("tries", 0),
                            "last_try": attempt.get("last_try"),
                        }
                if state.get("finished_at"):
                    snapshot["transferred_at"] = state["finished_at"]
                if committed and (at := turn.get("capture_committed_at") or turn.get("completed_at")):
                    snapshot["committed_at"] = at
                if active or (not committed and state.get("files_terminal")):
                    facts.update(phase="capture", files_status="collecting")
                if absent:
                    facts["owner_lost"] = True
                if state.get("capture_error"):
                    snapshot["capture_error"] = state["capture_error"]
                if state.get("remote_status") == "running" and key in row.get("recovering", {}):
                    snapshot["next_poll_at"] = state.get("next_poll_at")
                if state.get("changed_outputs"):
                    snapshot["changed_outputs"] = state["changed_outputs"]
                if active:
                    collector = short_hash(state.get("collector") or row["owner"])
                    facts.update(
                        collector=collector,
                        transfer_state="in_progress",
                        files_to_rescue=[
                            dict(
                                name=member,
                                turn=int(key),
                                paths=missing,
                                files_done=len(saved),
                                files_total=len(paths),
                                collector=collector,
                            )
                        ],
                    )
                    snapshot["transfer_ms"] += max(0, int((time.time() - state.get("reported_s", time.time())) * 1000))
                    assignment = (assignments or {}).get(member)
                    if assignment and assignment.get("turn", int(key)) == int(key):
                        assignment.update(status="running", phase="capture", error_code=None)
                    if never and snapshot["workspace_reachable"]:
                        facts["collection_note"] = "The container is running. Collecting files never captured before."
                    facts.update(retry_after_s=2)
                    return {**facts, "phase": "capture", "capture": snapshot, "status": "running", "available": False}
                if not result and (number is not None or int(key) == row["turn"]):
                    result.update(facts, capture=snapshot, available=snapshot["available"])
                if (paths and not missing) or not turn:
                    continue
                unverifiable = self.artifacts.unpinned_history(row, int(key), member, state, missing)
                cause = "The bridge never captured some declared files. " if never else ""
                if damaged:
                    cause += "The stored copy is damaged or missing. "
                    facts["files_status"] = "damaged"
                if unverifiable or state.get("changed_outputs"):
                    facts["files_status"] = "unverified_history"
                    snapshot["unverified_history"] = unverifiable or state["changed_outputs"]
                    if unverifiable:
                        cause += "A later turn used this workspace without an original digest. "
                elif gone and not damaged:
                    facts["files_status"] = "unavailable"
                elif facts["answer_status"] not in ("completed", "needs_input") and not state.get("files_terminal"):
                    facts["files_status"] = "pending"
                decision = dict(
                    **facts,
                    status="failed"
                    if not saved and state.get("capture_error") and not state.get("items")
                    else "outputs_incomplete",
                    phase="outputs_incomplete",
                    outputs_incomplete=True,
                    available=False,
                    capture=snapshot,
                    missing_outputs=missing if paths else None,
                    partial=True,
                    error_code="result_file_refused",
                    error=(
                        cause or "The bridge could not verify all required outputs. "
                        if paths
                        else "The old worker record lacks the output names. "
                    ).rstrip(),
                )
                cause_code = info.get("error_code")
                if not cause_code and ((turn or {}).get("helpers") or row["helpers"]) == [member]:
                    cause_code = (turn or {}).get("error_code")
                if cause_code == "model_unavailable":
                    decision.update(
                        status="failed",
                        error_code="model_unavailable",
                        answer_error_code="model_unavailable",
                        file_error=decision["error"],
                        error=info.get("model_error")
                        or info.get("error")
                        or turn.get("error")
                        or "Choose an accepted model.",
                    )
                assignment = (assignments or {}).get(member)
                if assignment and assignment.get("turn", int(key)) == int(key):
                    assignment.update(
                        status=decision["status"], phase=decision["phase"], error_code=decision["error_code"]
                    )
                if not result.get("outputs_incomplete"):
                    result = decision
        # Generated images have no workspace path to recollect. Check their blobs separately.
        if (row.get("environment") or {}).get("mode") == "managed":
            for turn in reversed(row["turns"]):
                if number is not None and turn["turn"] != number:
                    continue
                for member, info in ((turn.get("settings") or {}).get("confirmed") or {}).items():
                    if helper and helper != member:
                        continue
                    images = [i for i in info.get("artifacts", []) if i.get("generated")]
                    missing = [i["path"] for i in images if not self.artifacts.available(row["id"], turn["turn"], i)]
                    if missing:
                        return self._unavailable_artifacts(missing, len(images) - len(missing))
        return result

    @staticmethod
    def _apply_rescue(page, decision, *, number=None, member=None):
        if page.get("error_code") == "cyber_policy":
            decision = decisions.policy_guidance()
        decision = AgentTeam._scoped_transfer(decision, number, member)
        for field in (
            "next_call",
            "next_call_template",
            "suggested_action",
            "question",
            "ack_gap",
            "read_cursor",
            "detail_call",
            "outstanding_ranges",
            "pending_operations",
            "unsent_members",
        ):
            page.pop(field, None)
        for field in ("retry_safe", "retryable", "request_key_reusable"):
            if field in page and field not in decision:
                page[field] = False
        page.update(decision)
        if page.get("error_code") == "model_unavailable" and page.get("error"):
            page["suggested_action"] = page["error"] + (
                " " + decision["suggested_action"] if decision.get("next_call") else ""
            )
        elif (
            page.get("outputs_incomplete")
            and page.get("error")
            and page.get("error") != "Declared FILE blocks missing."
        ):
            if page["error"] not in page.get("suggested_action", ""):
                page["suggested_action"] = page["error"] + " " + page.get("suggested_action", "")
        elif page.get("superseded_by"):
            page["suggested_action"] = f"This turn was superseded by turn {page['superseded_by']}. " + (
                decision.get("suggested_action", "") if decision.get("next_call") else "Inspect the replacement turn."
            )
        elif page.get("status") in ("failed", "cancelled", "interrupted", "partial_failure") and page.get(
            "suggested_action", ""
        ).startswith(decisions.DELIVERED):
            page["suggested_action"] = f"Review the {page['status']} turn ({page.get('error_code') or page['status']})."

        return decision

    @staticmethod
    def _unavailable_artifacts(missing, done, *, peer=False):
        action = (
            "Call worker_result with export_artifacts=true in the original session."
            if peer
            else "Restore the original bytes from an independent copy before using these files."
        )
        cause = (
            "The artifacts belong to another session."
            if peer
            else "The bridge could not verify the selected artifacts."
        )
        return dict(
            status="outputs_incomplete",
            phase="outputs_incomplete",
            outputs_incomplete=True,
            partial=True,
            available=False,
            missing_outputs=missing,
            capture=dict(available=False, files_total=done + len(missing), files_done=done),
            error_code="result_file_refused",
            error=cause.rstrip(),
            next_call=None,
            suggested_action=action,
            retryable=False,
            retry_safe=False,
        )

    def _view(self, row, *, queue=None, member=None, collected=()):
        if self._adoption_pending(row):
            return dict(self._adoption_poll(row, member=member), mine=self._adopting_here(row))
        absent = self._absent(row)
        assignment_view = self._assignment_view(row)
        live = self._live_view(row, self._queue_view(row, queue))
        terminal = row["turns"][-1] if row.get("turns") else None
        if row["status"] in ("completed", "needs_input", "failed", "cancelled", "partial_failure") and row.get(
            "helpers"
        ) != [row["name"]]:
            sources = self._selected_turns(row, None, {})
            if len({source["turn"] for source in sources.values()}) > 1:
                terminal = self._compose_batch(row, sources)
                live.update(_failure_fields(terminal))
                live["status"] = terminal["status"]
                live["confirmed"] = compact_settings(terminal["settings"])
                live["member_turns"] = terminal["member_turns"]
        if (
            not absent
            and terminal
            and live.get("status", row["status"]) in ("failed", "cancelled", "interrupted", "partial_failure")
            and terminal["turn"] == row["turn"]
            and terminal.get("error_code")
        ):
            advice = self._turn_advice(row, terminal, compact=True)
            live["error"] = _turn_error(terminal, advice)
            for field in (
                "terminal_state",
                "superseded_by",
                "next_call",
                "retry_safe",
                "retryable",
                "request_key_reusable",
                "suggested_action",
            ):
                if field in advice:
                    live[field] = advice[field]
        if not absent and live.get("status", row["status"]) == "completed":
            live.update(_dropped_advice(row))
        if terminal and terminal.get("recovered") and terminal["turn"] == row["turn"]:
            live["recovered"] = True
        if not absent and terminal and row["status"] in ("completed", "partial_failure", "needs_input"):
            live.update(delivery_files.incomplete(self.artifacts, row, terminal, live.get("assignment_status")))
            for h in rescue.members(row, terminal):
                flags = delivery_files.freshness(self.artifacts, row, terminal, h)
                if flags:
                    if h in live.get("assignment_status", {}):
                        live["assignment_status"][h].update(flags)
                    if len(row["helpers"]) == 1:
                        live.update(flags)
        if row.get("dropped_turns") and row.get("inflight"):
            active = max(map(int, row["inflight"]))
            live.update(turn=active, active_turn=active, latest_submission=max(row["turn"], *row["dropped_turns"]))
        warning = row.get("release_warning") or {}
        if "release_after_s" in warning:
            remaining = max(0, math.ceil(warning["release_after_s"] - time.time()))
            live["release_warning"] = dict(warning, release_after_s=remaining)
        if any(name == row["name"] for name, _ in self._persisting.copy()):
            row = {**row, "phase": "retrying terminal persistence", "retry_after_s": 1}
        page = {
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
            # The roster keeps the 0.1.15 usage counters; the per-tier pricing detail stays in the record (#150).
            **(
                {"usage": {k: v for k, v in row["usage"].items() if k not in _PRICING_DETAIL}}
                if isinstance(row.get("usage"), dict)
                else {}
            ),
            **({"confirmed": compact_settings(row.get("settings"))} if compact_settings(row.get("settings")) else {}),
            **({"released": row["released"]} if row.get("released") else {}),
            **(
                {
                    "staging": {
                        "phase": row["staging"]["phase"],
                        **{k: row["staging"][k] for k in ("files_done", "files_total", "bytes") if k in row["staging"]},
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
            **live,
            **(
                {"exec_ready": False, "inputs_ready": False}
                if "inputs_ready" in row and (row.get("recovering") or absent)
                else {"exec_ready": bool(row["inputs_ready"] and row.get("exec_ready") and not row.get("released"))}
                if "inputs_ready" in row
                else {}
            ),
            "billing": billing_of(row.get("backend", "codex")),
            **({"local_workspace_access": row["workspace"]} if row.get("environment") else {}),
            "mine": row["owner"] == self.session,
            **({"owner_lost": True} if absent else {}),
            **(
                {
                    "age_s": max(0, int(time.time() - self._path(row["name"]).stat().st_mtime)),
                }
                if row["owner"] != self.session
                else {}
            ),
            "status": "orphaned"
            if row["status"] != "cleanup_pending" and absent
            else live.get("status", row["status"]),
            **({"cleanup_age_s": max(0, int(time.time() - since))} if (since := _cleanup_since(row, member)) else {}),
            **({"dropped_turns": row["dropped_turns"]} if row.get("dropped_turns") else {}),
            **_routing(row),
            **(fork_doubts(self.root.parent / "workers", row) if row.get("backend") == "dots" else {}),
            **self._capture_state(
                row, row["turn"] if row["status"] in ACTIVE else None, assignments=live.get("assignment_status")
            ),
        }
        if (
            terminal
            and terminal["turn"] == row["turn"]
            and row.get("turn_started_s")
            and terminal.get("error_code")
            and rescue.rejected(terminal, row["name"])
        ):
            page.update(
                age_s=max(0, int(time.time() - row["turn_started_s"])),
                error=terminal.get("error"),
                error_code=terminal["error_code"],
            )
        self._project(row, page, member, collected=collected, generation_view=member is None)
        if (
            page["status"] == "completed"
            and not page["undelivered"]
            and page.get("suggested_action") == decisions.DELIVERED
        ):
            # The roster already says completed and undelivered=false.
            page.pop("unread_turns", None)
            page.pop("suggested_action")
            page.pop("next_call")
        if row["owner"] != self.session and page.get("suggested_action"):
            page["recovery"] = page["suggested_action"]
        return page

    def _live_view(self, row, queued):
        """A running turn's liveness: silent_s and last_event_at of its last upstream event (per member in
        assignment_status), the one service check after a long silence, and any settings_warning the
        server revealed mid-turn."""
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
        idle, silent = stream.liveness() if stream else ({}, set())
        if row.get("backend") != "dots" or row.get("route") == ROUTE_COORDINATOR:
            silent = set()
        if silent:
            # The driver also receives notifications that do not yield a public turn event.
            for job, controls in self._controls.items():
                if job[0] == row["name"]:
                    for member, control in controls.items():
                        if getattr(control.handle, "first_event_ms", None) is not None:
                            silent.discard(member)
        if idle:
            out.update(_silence(min(idle.values())))
            checks = {member: self._check_silence(row, stream, member, idle[member]) for member in idle}
            if len(idle) == 1 and (check := next(iter(checks.values()))):
                out["silence_check"] = check
            if silent and silent == idle.keys():
                out["stream_status"] = "no_events"
            for member, state in (out.get("assignment_status") or {}).items():
                if member in idle and state.get("status") == "running":
                    state.update(_silence(idle[member]))
                    if checks[member]:
                        state["silence_check"] = checks[member]
                    if member in silent:
                        state["stream_status"] = "no_events"
        if row.get("settings_warnings"):
            out["settings_warning"] = dict(row["settings_warnings"])
        return out

    def _check_silence(self, row, stream, member, silent_s):
        """After SILENCE_CHECK_S without an event, read the turn's state from the service once.

        The report informs the caller. Silence alone never ends or resubmits work."""
        if silent_s < SILENCE_CHECK_S:
            return None
        last = stream.last.get(member)
        checked, report = stream.checks.get(member, (None, None))
        if checked == last:
            return report
        numbers = [int(n) for n, members in row.get("inflight", {}).items() if member in members]
        evidence = row.get("submissions", {}).get(str(max(numbers, default=0)), {}).get(member) or {}
        thread, remote = evidence.get("thread_id"), evidence.get("turn_id")
        if not thread or not remote:
            return None
        report = {"status": "checking"}
        stream.checks[member] = last, report

        def check():
            try:
                found = self.clients().asb._try_recover_completed_turn(thread, remote, propagate_error=True)
                result = dict(status=found[0] if found else "unknown")
                if found and found[0] != "running":
                    result["suggested_action"] = SILENCE_ENDED
            except Exception as exc:
                result = dict(status="unknown", error_code=getattr(exc, "code", type(exc).__name__))
            stream.checks[member] = last, dict(result, checked_at=_utc_now_iso())
            self._changes.wake()

        threading.Thread(target=check, name="silence-" + row["name"], daemon=True).start()
        return report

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
                    self._start_cleaner()
                if self.gateway_use:
                    self._pool.gateway_seed = self.gateway_use
            return self._pool

    def _run_dots(self, bundle, row, prompt, assignments, stop, progress, files=None):
        """Forked Dot workers first; the room coordinator only when no worker can be created."""
        from .input_files import inline_block
        from .worker_plane import WorkerUnavailable

        reasons = None
        if row.get("route") != ROUTE_COORDINATOR and not row.get("dot_receipt"):
            job = (row["name"], row["turn"])
            pool = self._worker_pool(bundle)
            # Standalone acquisition failures have no settings. Supply the same status
            # as a batch member to the existing replacement guard, only on a proven retry.
            call = row.get("original_calls", {}).get(str(row["turn"]), {})
            if (prior := call.get("retry_of")) and row["helpers"] == [row["name"]] and call["tool"] == "spawn":
                row["turns"] = [
                    dict(t, settings={"confirmed": {row["name"]: {"status": "failed"}}})
                    if t["turn"] == prior
                    and t["status"] == "failed"
                    and not t.get("settings")
                    and rescue.rejected(t, row["name"])
                    else t
                    for t in row["turns"]
                ]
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
                with self.lock:
                    stops = self._member_stops.pop(job, {})
                    if any(event.is_set() for event in stops.values()):
                        raise WorkersCancelled() from exc
                reasons = exc.reasons[:6]
            except BridgeError as exc:
                if staging and exc.code == "input_upload_failed":
                    from .analytics import action_for

                    cause = staging.upload_error()
                    cause.settings = getattr(exc, "settings", None)
                    receipt = row.get("_diagnostics", {}).get(row["helpers"][0])
                    if receipt and cause.code == "input_upload_failed":
                        receipt["input_route"] = staging.route
                        reusable = (
                            staging.turn > 1
                            and staging.handle is None
                            and staging.transfer
                            and not staging.transfer.is_alive()
                            and not stop.is_set()
                            and receipt.get("retry_safe")
                            and receipt.get("thread_reused")
                            and row["helpers"] == [row["name"]]
                        )
                        receipt["retryable"] = bool(reusable)
                    if receipt and cause.code != exc.code:
                        receipt["error_code"] = cause.code
                        receipt["suggested_action"] = action_for(receipt)
                    raise cause from exc
                raise
            finally:
                if staging and (receipt := row.get("_diagnostics", {}).get(row["helpers"][0])):
                    receipt.update(staging.facts())
                if staging and staging.transfer and staging.transfer.is_alive():
                    self._transfers[row["id"]] = staging.transfer
        reason = (row.get("guarantees") or {}).get("reason") or (
            "no_fork_source" if any("no_source" in r for r in reasons or ()) else "worker_unavailable"
        )
        if getattr(files, "by_member", None):
            raise BridgeError("Private files require separate workers. Retry worker_spawn.", code="worker_unavailable")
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
        """One managed slot or parallel fork slots. Use observed service times, never a made-up cold ETA."""
        samples = self._queue_samples[managed]
        position = state["queue_position"]
        state["queue_ahead"] = position - 1
        if samples:
            slots = 1 if managed else self._fork_limit()
            estimate = math.ceil(math.ceil(position / slots) * median(samples) / 1000)
            state["queue_estimate_s"] = max(1, estimate, state.get("retry_after_s") or 0)
        else:
            state["queue_estimate_s"] = None

    def _fork_limit(self):
        from .worker_plane import fork_concurrency

        limit = getattr(self._pool, "fork_concurrency", None)
        return limit if type(limit) is int else fork_concurrency()

    def _fork_view(self, row, states):
        """Rank observed waiters from the same owner. File locks do not promise FIFO."""
        if not any(s.get("stage") == "queue" for s in states.values()):
            return
        rows = [row]
        if row.get("owner"):
            rows.extend(
                other
                for other in self._rows()
                if other["owner"] == row["owner"] and other["name"] != row["name"] and other["status"] in ACTIVE
            )
        waiting = sorted(
            (item.get("turn_started_s", state.get("queued_at", 0)), item["name"], item["helpers"].index(name), name)
            for item in rows
            for name, state in (item.get("assignment_status") or item.get("helper_progress") or {}).items()
            if state.get("stage") == "queue"
        )
        for position, (_, batch, _, name) in enumerate(waiting, 1):
            if batch != row["name"] or name not in states:
                continue
            state = states[name]
            since = state.pop("queued_at", row.get("turn_started_s", time.time()))
            state.update(
                status="queued",
                phase="queued",
                queue_position=position,
                queue_scope="session_observed",
                queue_reason="fork",
                queue_timeout_s=row.get("turn_queue_timeout_s", QUEUE_TIMEOUT_S),
                queued_s=max(0, int(time.time() - since)),
            )
            self._queue_estimate(state, managed=False)

    @staticmethod
    def _worker_state(row, target):
        if states := row.get("assignment_status"):
            return states.get(target, {})
        if progress := row.get("helper_progress", {}).get(target):
            return progress
        if row.get("backend") == "dots" and row.get("route") != ROUTE_COORDINATOR:
            return {"stage": "acquire", "phase": "acquiring"}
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
                states.setdefault(target, {"status": _member_status(info), "turn": partial["turn"]})
            self._fork_view(row, states)
            return self._batch_progress(row, {n: {**state, **_routing(row)} for n, state in states.items()})
        states = {k: dict(row["assignment_status"][k]) for k in row["helpers"] if k in row["assignment_status"]}
        for name, state in states.items():
            if state["status"] in ACTIVE:
                evidence = row.get("submissions", {}).get(str(row["turn"]), {}).get(name, {})
                state.update(_model_clock(evidence, running=state["status"] == "running"))
                state.setdefault("route", row.get("route") if state["status"] != "queued" else None)
                state.setdefault("fallback", None)
                continue
            for turn in reversed(row.get("turns", ())):
                info = ((turn.get("settings") or {}).get("confirmed") or {}).get(name)
                if info:
                    state.update(_routing(turn, info), turn=turn["turn"])
                    # Each member's own one-line confirmation, as bridge_capabilities.settings_paths advertises.
                    if line := _compact_one(info):
                        state["confirmed"] = line
                    diag = info.get("diagnostics") or {}
                    state.update({k: diag[k] for k in ("staging_ms", "turn_deadline") if k in diag})
                    break
            else:
                state.setdefault("route", None)
                state.setdefault("fallback", None)
        self._fork_view(row, states)
        if row["status"] in ACTIVE:
            position = sum(
                state["status"] == "queued"
                for other in (self._managed_queue() if queue is None else queue)
                if other["queue_order"] < row["queue_order"]
                for state in other["assignment_status"].values()
            )
            for state in states.values():
                if state["status"] == "queued" and state.get("stage") != "queue":
                    position += 1
                    state["queue_position"] = position
                    since = row.get("queue_started_s", row.get("turn_started_s", time.time()))
                    state["queued_s"] = max(0, int(time.time() - state.pop("queued_at", since)))
                    state.setdefault("queue_reason", "managed_fifo")
                    state["queue_timeout_s"] = row.get("turn_queue_timeout_s", QUEUE_TIMEOUT_S)
                    self._queue_estimate(state, managed=True)
        return self._batch_progress(row, states)

    def _fork_capacity(self, rows, selected):
        """Count selected members, accounting for other forks already occupying this profile."""
        limit = self._fork_limit()
        running = waiting = occupied = 0
        acquiring = []
        for row in rows:
            if (
                row.get("backend") != "dots"
                or row.get("route") == ROUTE_COORDINATOR
                or (row.get("environment") or {}).get("mode") == "managed"
                or row.get("status") not in ACTIVE
                or (row.get("owner") != self.session and self._absent(row))
            ):
                continue
            for number, members in row.get("inflight", {}).items():
                for member in self._waiting(row, number, members):
                    state = self._worker_state(row, member)
                    stage = state.get("stage")
                    included = member in selected.get(row["id"], ())
                    if state.get("status") in MEMBER_DONE:
                        continue
                    if stage == "queue" or state.get("queue_reason") == "fork":
                        waiting += included
                    elif stage == "acquire" and member not in row.get("workers", {}):
                        # Before the first queue event, use reservation order and available slots.
                        acquiring.append(
                            (row.get("turn_started_s", 0), row["id"], row["helpers"].index(member), included)
                        )
                    elif stage == "fork":
                        occupied += 1
                        running += included
        free = max(0, limit - occupied)
        for rank, (_, _, _, included) in enumerate(sorted(acquiring)):
            if rank < free:
                running += included
            else:
                waiting += included
        return dict(limit=limit, running_now=running, queued=waiting)

    @staticmethod
    def _batch_progress(row, states):
        out = {"assignment_status": states}
        if len(states) == 1:
            state = next(iter(states.values()))
            out.update({k: state[k] for k in ("staging_ms", "turn_deadline", "time_left_s") if k in state})
        if row["status"] == "queued" and (row.get("environment") or {}).get("mode") == "managed":
            out["capacity_hint"] = spec_mod.DRAFT_HINT
        if len(states) == 1 or row["status"] == "queued":
            first = next((state for state in states.values() if "queue_position" in state), None)
            if first:
                out.update({k: v for k, v in first.items() if k.startswith("queue_") or k == "queued_s"})
                if len(states) == 1 and row["status"] in ("running", "queued"):
                    out.update(status="queued", phase="queued")
        if len(states) > 1 and row["status"] in ("queued", "running"):
            stages = {name: state.get("stage", state["status"]) for name, state in states.items()}
            out["phase"] = batch_phase(stages, stages)
        return out

    def _release_managed(self, pool, row, *, verify=True):
        options = {"slot_passed_on": True} if self._slot_passed_on(row) else {}
        released = release_dot_workers(
            pool, row, verify_container_s=CONTAINER_STOP_WAIT_S if verify else 0.0, **options
        )
        if not self._release_slot(row, released["remote_archive"], released.get("container")):
            if released["remote_archive"] == "not_needed":
                released.update(remote_archive="pending", reservation="held")
            raise BridgeError(
                "Managed cleanup unconfirmed. Retry worker_close.", code="cleanup_pending", details=released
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
                slot_id=row.get("slot_id"),
                generation=row.get("id") if row.get("slot_id") else None,
            )
        except (OSError, Timeout):
            return False
        if outcome == "not_held" and row.get("slot_id"):
            # A release may have committed before its local receipt. Check the
            # exact lease under the gate mutex, never touch a successor's slot.
            try:
                with gate.mutex:
                    holder = gate._read(gate.path)
                    if not holder:
                        return not gate.path.exists()
                    # A second lease of this same generation does not settle a stopped container.
                    return holder.get("slot_id") != row["slot_id"] and (
                        states == {"not_provisioned"} or holder.get("generation_id") != row["id"]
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
        deadline = time.monotonic() + PERSIST_TIMEOUT_S
        try:
            while True:
                try:
                    with self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
                        result = transaction()
                        self._storage_failures.pop(job, None)
                        return result
                except (OSError, Timeout, BridgeError) as exc:
                    if (
                        isinstance(exc, BridgeError)
                        and exc.code != "registry_unavailable"
                        and not isinstance(exc.__cause__, OSError)
                    ):
                        raise
                    self._persisting.add(job)
                    left = deadline - time.monotonic()
                    if left <= 0:
                        error = BridgeError(
                            "The bridge could not save worker progress. Restore registry access. "
                            "End this session and call worker_adopt from a new session. Do not resend.",
                            code="registry_unavailable",
                            details=dict(retry_safe=False, retryable=False, next_call=None),
                        )
                        self._storage_failures[job] = error
                        self._changes.wake()
                        raise error from exc
                    time.sleep(min(delay, left))
                    delay = min(1, delay * 2)
        finally:
            self._persisting.discard(job)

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
                if current.get("held_workspace", {}).get("name") == helper:
                    held = current.pop("held_workspace")
                    current["captures"][held["turn"]][helper]["retired"] = True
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
        except BridgeError as exc:
            if exc.code != "registry_unavailable":
                raise
        finally:
            self._retirements.pop(generation, None)
            if self.gateway_activity:
                self.gateway_activity.background(-1)

    def _watch_idle(self, name, job_id, turn):
        try:
            self._watch_slot(self._worker_pool(self.clients()), name, job_id, turn)
        except (Timeout, OSError, BridgeError):
            # Preserve custody on storage failure. An explicit close can recheck the binding.
            return

    def _keep_slot(self, row):
        """Watch the container slot of a finished or adopted worker until other work needs it."""
        if not row.get("slot_id") or (row.get("released") or {}).get("slot") == "released":
            return
        target = (row["name"], row["id"], row["turn"])
        watching = self._idle_thread
        if watching and watching.is_alive() and watching.target == target:
            return
        thread = threading.Thread(target=self._watch_idle, args=target, daemon=True)
        thread.target = target
        self._idle_thread = thread
        thread.start()

    def _ledger_ids(self, row):
        """The remote thread and turn of a single-member turn. The ledger stores short hashes only."""
        try:
            saved = json.loads(read_shared(self._path(row["name"])))
            (entry,) = saved["submissions"][str(row["turn"])].values()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}
        return {k: entry[k] for k in ("thread_id", "turn_id") if entry.get(k)}

    def _shared_slot(self, pool):
        """The slot that every profile of this login shares, or None for a pool without one."""
        from .container_lock import ContainerLock, compute_root

        try:
            return ContainerLock.compute(compute_root(pool.home, pool.asb))
        except (AttributeError, OSError, BridgeError):
            return None

    def _uncaptured(self, row):
        """What releasing the container would lose: capture, uncaptured (files), unsettled (a turn) or None."""
        view = self._capture_view(row)
        if view.get("phase") == "capture":
            return "capture"
        failures = (view.get("capture") or {}).get("failures") or {}
        if view.get("status") and any(f.get("cause") != "missing_in_workspace" for f in failures.values()):
            return "uncaptured"
        if any(t["status"] == "interrupted" and t.get("error_code") != "not_submitted" for t in row["turns"]):
            # Nothing proves that this turn ended. It can still run in the container.
            return "unsettled"

    def _slot_passed_on(self, row):
        """Whether the slot of this worker is free or has gone to another one. Then its container is gone too.

        An owner that left, or the janitor, can finish the release. Neither of them writes this record."""
        if not row.get("slot_id"):
            return False
        gate = self._container_lock()

        def passed():
            left = gate._read(gate.path)
            return left.get("slot_id") != row["slot_id"] if left else not gate.path.exists()

        try:
            if not passed():
                return False
            with gate.mutex:
                return passed()
        except (OSError, Timeout, BridgeError):
            return False

    def _yield_slot(self, row):
        """Fence new turns, and stop waiting for files that the container cannot supply."""
        lost = []
        for plans in row.get("captures", {}).values():
            for plan in plans.values():
                if absent := [p for p in plan["paths"] if p not in plan.get("items", {})]:
                    # A retired plan starts no transfer, so the answer stays readable.
                    plan.update(abandoned=absent, retired=True)
                    lost.extend(absent)
        if lost:
            row["abandoned_outputs"] = lost
        row["yielding"] = True
        self._save(row)

    def _watch_lock(self):
        """The registry lock for a watcher. A busy registry must not end the watch: nothing would start it again."""
        while True:
            try:
                return self.lock.acquire(timeout=PERSIST_TIMEOUT_S)
            except Timeout:
                if self._shutdown.is_set():
                    raise

    def _watch_slot(self, pool, name, job_id, turn):
        """Keep a finished worker's container for follow-ups until other work needs the slot.

        An unread answer never holds the slot. A release that could not be confirmed is retried until it is."""
        path = self._path(name)
        shared = self._shared_slot(pool)
        delay = RELEASE_RETRY_S
        retry_at = 0.0
        recollected = False
        while not self._shutdown.wait(0.5):
            if time.monotonic() < retry_at:
                continue
            with self._watch_lock():
                if not path.exists() or self.closed:
                    return
                current = self._load(path)
                if (
                    current["id"] != job_id
                    or current["owner"] != self.session
                    or current["turn"] != turn
                    or current["status"] == "archiving"
                    or current.get("yielding")
                ):
                    return
                if current["status"] in ACTIVE:
                    # An adopted worker can still finish its turn.
                    continue
                recollect = False
                if released := current.get("released"):
                    if released.get("slot") == "released":
                        return
                    if current["id"] in self._retirements:
                        # The upload retirement still owns this release.
                        continue
                elif self._slot_passed_on(current):
                    if self._has_collectors(current):
                        continue
                else:
                    queue = self._managed_queue()
                    waiting = queue[0]["id"] if queue and queue[0]["id"] != job_id else None
                    asked = None if waiting or not shared else shared.wanted()
                    if asked:
                        waiting = "another profile"
                    if not waiting:
                        if current.pop("release_warning", None):
                            self._save(current)
                        continue
                    warning = current.get("release_warning") or {}
                    if warning.get("queued_generation") != waiting:
                        current["release_warning"] = {
                            "message": RELEASE_WARNING,
                            "queued_generation": waiting,
                            "release_after_s": time.time() + RELEASE_GRACE_S,
                        }
                        self._save(current)
                        recollected = False
                        continue
                    late = time.time() - warning["release_after_s"]
                    if late < 0 or (asked and asked < warning["release_after_s"]):
                        # Another profile cannot withdraw its request. Only a new one proves that it still waits.
                        continue
                    if self._has_collectors(current):
                        continue
                    if state := self._uncaptured(current):
                        # The container holds the only copy or live work. Wait for it, but not for good.
                        if state == "capture" or late < RELEASE_CAPTURE_S:
                            continue
                        recollect = not recollected
                if not recollect:
                    self._yield_slot(current)
            if recollect:
                recollected = True
                try:
                    self._recollect(current)
                except (BridgeError, OSError):
                    pass
                # The wait or the worker can have changed during the transfer. Check both again.
                continue
            try:
                released = self._release_managed(pool, current)
            except Exception as exc:
                released = {"remote_archive": "failed", **getattr(exc, "details", {})}
            with self._watch_lock():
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
                    if held := current.pop("held_workspace", None):
                        # A batch kept this workspace for one member. It is gone, so nothing can be recollected.
                        current["captures"][held["turn"]][held["name"]]["retired"] = True
                    if current["status"] == "cleanup_pending" and current["turns"]:
                        # The cleanup is complete. Show how the last turn ended again.
                        status = current["turns"][-1]["status"]
                        current.update(status=status, phase=status)
                self._save(current)
            if released.get("slot") == "released":
                return
            retry_at = time.monotonic() + delay
            delay = min(RELEASE_RETRY_MAX_S, delay * 2)

    def _slot_holder(self, busy=None):
        """Who holds the managed slot, for how long, in which state, and the step that frees it."""
        gate = self._container_lock()
        busy = busy or {}
        try:
            held = gate.holder()
            if not held and busy.get("reason") != "standalone":
                # The session that took the slot is gone, but its worker keeps the container.
                left = gate._read(gate.path)
                row = self._load(self._path(left["worker"])) if left and left.get("worker") else {}
                done = (row.get("released") or {}).get("slot") == "released"
                if left and not done and row.get("slot_id") == left.get("slot_id"):
                    held = left
        except BridgeError:
            held = None
        cleanup = "ask the gateway operator to check cleanup." if self.http else "run dot_bridge env gc."
        if not held or not held.get("worker"):
            if busy.get("state") not in ("held", "stopping"):
                return None
            what = "a standalone environment" if busy.get("reason") == "standalone" else "another profile or session"
            if not self.http and isinstance(busy.get("holder"), dict) and busy["holder"].get("kind") == "worker":
                from .slot_holders import reservation_text

                what = reservation_text(busy)
            return dict(
                holder=what,
                state=busy["state"],
                **({"age_s": busy["held_s"]} if busy.get("held_s") is not None else {}),
                free_with=f"Close it in its own session. If its process is gone, {cleanup}",
            )
        name = held["worker"]
        # The record also has the start of the session name, which no view shows.
        client = held["holder"].partition(" session ")[0]
        out = dict(worker=name, holder=client, age_s=gate.held_s(held), state=held["state"])
        if not self.http:
            from .slot_holders import profile_holder, reservation_facts

            home = self.root.parent.parent
            label = profile_holder(home, held)
            out.update(profile=label.get("profile") or "unknown", **reservation_facts(home, gate, held, label))
        try:
            row = self._load(self._path(name))
        except BridgeError:
            # Another principal's worker, or a record that no longer exists.
            row = None
            if self.http:
                # The gateway serves several principals. None of them sees the worker names of another.
                out = dict(holder="another session", age_s=out["age_s"], state=out["state"])
        if held["state"] == "stopping":
            return dict(out, free_with=cleanup.capitalize())
        if not row:
            return dict(out, free_with=f"Its own session must call worker_close. If that session ended, {cleanup}")
        target = dict(name=name, expected_generation_id=row["id"])
        out["state"] = row["status"]
        if row["status"] in ACTIVE and not self._absent(row):
            wait = "Call worker_wait. " if row["owner"] == self.session else ""
            return dict(out, free_with=f"It still works. {wait}Queued work gets the slot after its turn.")
        if row["owner"] == self.session:
            return dict(out, free_with="Call worker_close.", free_call=dict(tool="worker_close", arguments=target))
        if self._absent(row):
            call = dict(tool="worker_adopt", arguments=target)
            step = "Its session ended. Call worker_adopt. Queued work gets the slot after its turn."
            return dict(out, free_with=step, free_call=call)
        return dict(out, free_with="Its own session must call worker_close.")

    def _try_managed(self, row, pool, stop):
        """Return a delay or reserve the slot. Slow pool probes run outside the registry."""
        from .errors import CloudEnvBusyError

        name = row["name"]
        slot = self._container_lock()
        helper = (row.get("turn_helpers") or row["helpers"])[0]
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
                    raise CloudEnvBusyError("All workers are busy. Check worker_list.", retry_after=0.25)
                if queue[0].get("released") and row["turn"] > 1 and helper in (row.get("workers") or {}):
                    raise BridgeError("The previous container was released.", code="worker_lost")
            holder = slot.holder()
            same = holder and holder["session"] == self.session and holder["worker"] == name
            if not same and hasattr(pool, "managed_slot_busy"):
                binding = (row.get("workers") or {}).get(helper)
                if binding and row["turn"] > 1:
                    target = pool.managed_resume_key(worker_key(row, helper), binding)
                    busy = pool.managed_slot_busy(target)
                else:
                    busy = pool.managed_slot_busy()
                if busy:
                    # The holder in this profile sees the queue itself, and also when a job leaves it.
                    own = busy.get("reason") in ("live_managed_worker", "container_stopping")
                    if not own and (shared := self._shared_slot(pool)):
                        shared.want()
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
                reservation = slot.acquire(
                    client=row.get("owner_host") or self.host,
                    session=self.session,
                    worker=name,
                    timeout=0,
                    generation=row["id"],
                )
                current["slot_id"] = row["slot_id"] = reservation["slot_id"]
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
            with self.lock.acquire(timeout=PERSIST_TIMEOUT_S):
                current = self._reload(self._path(name), row["id"])
                if current["status"] != "stopping":
                    retry = min(2, exc.retry_after or 1, math.ceil(_queue_left(row)))
                    current.update(status="queued", phase="queued", retry_after_s=retry, exec_ready=False)
                    holder = row["_slot_holder"] = self._slot_holder(busy)
                    current["assignment_status"][helper] = {
                        "status": "queued",
                        "queue_reason": (busy or {}).get("reason", "managed_slot"),
                        "retry_after_s": retry,
                        **({"queue_holder": holder} if holder else {}),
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
        batch_files = files
        for helper in helpers:
            files = member_files(batch_files, helper)
            one = {**row, "helpers": [helper], "turn_helpers": [helper]}
            if helper != helpers[0]:
                one.pop("_admitted_at", None)

            def update(status, helper=helper, files=files, **extra):
                if status in MEMBER_DONE:
                    # The final commit still holds this member's answer.
                    with beside_answer("Member status"):
                        publish(status, helper, files, **extra)
                    return
                try:
                    publish(status, helper, files, **extra)
                except OSError as exc:
                    raise BridgeError("Worker registry busy.", code="registry_unavailable") from exc

            def publish(status, helper, files, **extra):
                if batch and status not in ("queued", "running"):
                    # A later assignment may spend minutes in cooldown or be cancelled.
                    if helper in confirmed:
                        confirmed[helper]["member_ready_ms"] = _since_queue(row)
                    row["_partial_batch"] = {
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
                with self.lock:
                    current = self._reload(self._path(row["name"]), row["id"])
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
                            current["partial_batch"] = row["_partial_batch"]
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
                    # The snapshot selects a new fork. An existing session uses its
                    # bound environment and pool.acquire verifies its generation.
                    resume = row["turn"] > 1 and helper in (one.get("workers") or {})
                    if not row["_force_limit"] and row.get("route") != ROUTE_COORDINATOR:
                        # A refusal gives a new slot back in the cleanup below. An existing container stays.
                        keep = resume and not batch
                        dot_limits.admit(self.root.parent.parent)
                        keep = False
                    update("running", phase="preparing cloud environment")
                    config = {}
                    if not resume and hasattr(pool, "prepare_managed"):
                        config = prepare(
                            pool,
                            selection,
                            stop,
                            offline=bool(row["environment"].get("offline")),
                            deadline=_startup_deadline(one),
                            owner=self.session,
                            closing=self._shutdown,
                        )
                        selection = None
                        if config.get("fallback"):
                            settings["note"] = "Using the base cloud environment without the named worker setup."
                    if stop.is_set():
                        raise CancelledError
                    preparing = False
                    started = time.time()
                    try:
                        text, info, counts, workers, answers = self._run_dots(
                            bundle, one, prompts[helper], None, stop, progress, files
                        )
                    except Exception as exc:
                        if not batch and resume and getattr(exc, "code", None) == "input_upload_failed":
                            keep = bool(one.get("_diagnostics", {}).get(helper, {}).get("retryable"))
                        elif getattr(files, "outputs", ()):
                            keep = self._capture_after_failure(one, helper, exc, batch)
                        raise
                    one["_observed_usage"] = counts
                    if info["route"] != ROUTE_COORDINATOR and not resume:
                        setup = self._post_provision(bundle, one)
                        if config.get("cleanup"):
                            setup = {**(setup or {}), "snapshot_cleanup": config["cleanup"]}
                            settings["note"] = config["cleanup"]["recovery"]
                        if setup is not None:
                            setups[helper] = setup
                        if info["confirmed"][helper].get("environment_activity"):
                            with beside_answer("Slot cooldown"):
                                self._container_lock().note_provisioned(started)
                        if row.get("tailnet"):
                            tailnet = self._tailnet_join(bundle, one)
                    if not batch:
                        keep = info["route"] != ROUTE_COORDINATOR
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
                    if confirmed[helper].get("missing_outputs"):
                        # A managed batch shares one slot. Releasing it would destroy the only copy.
                        keep = True
                        for remaining in helpers[helpers.index(helper) + 1 :]:
                            parts[remaining] = ""
                            failed[remaining] = "not_submitted"
                            confirmed[remaining] = dict(
                                status="failed",
                                error_code="not_submitted",
                                diagnostics=dict(submission="rejected", remote_turn_created=False),
                            )
                        break
                    if _expects_question(row, helper, confirmed[helper]):
                        confirmed[helper]["status"] = "needs_input"
                    update(_member_status(confirmed[helper]), **_routing({"settings": info}))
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
                    if exc.code == "cyber_policy":
                        confirmed[helper]["policy_error"] = str(exc)
                    if exc.code == "input_upload_failed":
                        confirmed[helper]["staging_error"] = error_message(exc, exc.code)
                    update("failed", error_code=exc.code, **_routing(one, evidence))
                    if keep:
                        for remaining in helpers[helpers.index(helper) + 1 :]:
                            parts[remaining] = ""
                            failed[remaining] = "not_submitted"
                            confirmed[remaining] = dict(
                                status="failed",
                                error_code="not_submitted",
                                diagnostics=dict(submission="rejected", remote_turn_created=False),
                            )
                    break
                finally:
                    observations[helper] = one.pop("_observed_usage", None)
                    row["_member_usage"] = observations
                    usage = _batch_usage(observations.values()) if batch else observations[helper]
                    row["_observed_usage"] = usage
                    if batch and keep and getattr(files, "outputs", ()):
                        # The final commit repeats this write.
                        row["_held_workspace"] = dict(name=helper, turn=str(row["turn"]))
                        with beside_answer("Held workspace"), self.lock:
                            current = self._reload(self._path(row["name"]), row["id"])
                            if current["owner"] != self.session:
                                raise CancelledError
                            current["held_workspace"] = row["_held_workspace"]
                            self._save(current)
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
            if batch and keep:
                break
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
        from .slot_holders import profile_holder, unknown_holder, reservation_facts

        lock = self._container_lock()
        held = lock.holder()
        wait = lock.cooldown_left()
        detail = {}
        if held:
            detail = {
                "state": held["state"],
                "reason": "profile_slot",
                "holder": profile_holder(self.root.parent.parent, held),
            }
            if held["state"] == "stopping":
                detail.update(
                    recovery="Poll bridge_capabilities with slot_only=true after retry_after_s.",
                    next_call=dict(tool="bridge_capabilities", arguments=dict(slot_only=True)),
                )
                if not self.http:
                    detail["operator_only"] = "dot_bridge env gc"
            if not self.http:
                detail.update(reservation_facts(self.root.parent.parent, lock, held, detail["holder"]))
            retry = lock._busy(held).retry_after
        elif wait > 0:
            return {"free": False, "state": "cooldown", "retry_after_s": math.ceil(wait)}
        elif self._managed_agent_busy():
            detail = {"state": "held", "reason": "managed_agent", "holder": unknown_holder()}
            retry = CLOUD_ENV_BUSY_RETRY_S
        elif self._managed_queue():
            detail = {"state": "queued", "reason": "managed_fifo"}
            retry = CLOUD_ENV_BUSY_RETRY_S
        else:
            busy = pool.managed_slot_busy() if hasattr(pool, "managed_slot_busy") else None
            if not busy:
                return {"free": True}
            if "state" in busy:
                fields = ("state", "reason", "phase", "held_s", "owner_liveness", "holder")
                if not self.http:
                    fields += ("acquired_at", "inspect_command")
                detail = {k: busy[k] for k in fields if k in busy}
            retry = busy["retry_after_s"]
        if holder := self._slot_holder(detail):
            detail["queue_holder"] = holder
        return {"free": False, "error_code": "cloud_env_busy", "retry_after_s": int(retry), **detail}

    def _show_phase(self, row, phase):
        with beside_answer("Worker phase"), self.lock:
            current = self._reload(self._path(row["name"]), row["id"])
            current["phase"] = phase
            self._save(current)

    def _post_provision(self, bundle, row):
        """After a managed worker's first turn: the cloud worker config's bootstrap and start hook (a
        safety net; the snapshot normally has both). Recorded, never fatal."""
        pool = self._worker_pool(bundle)
        if not hasattr(pool, "post_provision"):
            return None
        self._show_phase(row, "checking container setup")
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

        self._show_phase(row, "joining tailnet")
        try:
            return join_agent_worker(self._worker_pool(bundle), worker_key(row, row["helpers"][0]))
        except Exception as exc:  # The turn already has its answer.
            details = getattr(exc, "details", None) or {}
            reason = details.get("reason") or details.get("step")
            code = getattr(exc, "code", type(exc).__name__)
            return {"status": "failed", "error_code": code, **({"reason": reason} if reason else {})}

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
            if outcome.get("error_code") == "cyber_policy" and outcome.get("exc"):
                info["policy_error"] = str(outcome["exc"])
            if outcome.get("artifacts"):
                info["artifacts"] = outcome["artifacts"]
            if mapping := helper_settings(row, helper).get("model_alias"):
                info["model_alias"] = mapping
            window = (outcome.get("usage") or {}).get("model_context_window")
            if window:
                info["context_window"] = window
            return info

        batch_files = files

        def one(helper: str) -> None:
            files = member_files(batch_files, helper)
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
                ephemeral=helper in row.get("ephemeral_helpers", helpers),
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
        row["_member_usage"] = dict(zip(helpers, samples, strict=True))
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
            current = self._reload(self._path(name), row["id"])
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
            published = partial.setdefault("event_status", {})
            outcome = _member_status(info)
            changed = published.get(helper) != outcome
            published[helper] = outcome
            partial["parts"][helper] = text
            partial["settings"]["confirmed"][helper] = dict(info, member_ready_ms=_since_queue(row))
            partial["settings"]["requested"][helper] = helper_settings(row, helper)
            current["route"] = route
            if ref:
                current.setdefault("workers", {})[helper] = ref
            self.jobs[job][2].discard(helper)
            current["inflight"][str(row["turn"])] = sorted(self.jobs[job][2])
            self.job_workers[job] = len(self.jobs[job][2])
            self._save(current)
            if changed:
                from .event_sources import worker_outcome

                worker_outcome(self.root.parent.parent, helper, outcome, row["turn"])

            if helper in self.pending.get(name, {}):
                self._resume_pending(current, bundle)
        self._finish_closes(current, [helper])

    @classmethod
    def _member_sequence(cls, row, helper):
        numbers = set(cls._member_numbers(row, helper))
        for field in ("inflight", "pending_turns"):
            numbers.update(int(n) for n, members in row.get(field, {}).items() if helper in members)
        return sorted(numbers)

    @classmethod
    def _send_identity(cls, row, helper, number=None):
        identity = {"name": helper, "batch": row["name"]} if helper else {"name": row["name"]}
        if row["helpers"] != [row["name"]]:
            identity.update(turn_scope="batch", batch_turn=number or row["turn"])
            if helper:
                identity["member_turn"] = 1 + sum(
                    n < (number or row["turn"]) for n in cls._member_sequence(row, helper)
                )
        return identity

    def _spawn_effort(self, backend):
        return (self.codex_default_effort if backend == "codex" else None) or self.default_effort

    def _request_hash(self, action, args, files, current):
        """Hash caller intent and the same bytes we will deliver. Never persist the file bodies."""
        payload = dict(args)
        request = payload.pop("request_key")
        # A retry template may add a verified generation pin to a previously unpinned send.
        stored_hash = (current or {}).get("request_hashes", {}).get(request)
        legacy = re.fullmatch(r"[0-9a-f]{64}", stored_hash or "") is not None
        previous = (current or {}).get("request_fields", {}).get(request)
        if previous and "expected_generation_id" not in previous:
            payload.pop("expected_generation_id", None)
        payload["files"] = [item.summary() for item in files]
        payload.setdefault("root_index", 0)
        if action == "spawn":
            payload.setdefault("backend", spec_mod.DEFAULT_BACKEND)
            payload.setdefault("workspace", "off")
            payload.setdefault("environment", "none")
            payload.setdefault("allow_writes", False)
            payload.setdefault("tailnet", False)
            # Released legacy records normalized omission to the configured default.
            # Some unversioned development records already preserved the omission.
            if legacy and payload["backend"] == "dots" and (not previous or "model" in previous):
                payload.setdefault("model", spec_mod.FORMER_DEFAULT_MODEL)
            default = (current or {}).get("spawn_defaults", {}).get("effort", self._spawn_effort(payload["backend"]))
            if default:
                payload.setdefault("effort", default)
            if payload["environment"] == "managed":
                payload.setdefault("network", True)
                timeout = spec_mod.MANAGED_TIMEOUT_DEFAULT_S
            else:
                timeout = spec_mod.SPAWN_TIMEOUT_DEFAULT_S
            payload["assignments"] = [dict(a) for a in args.get("assignments", [])]
            old_default = current is not None and "ephemeral_helpers" not in current
            default = payload["backend"] != "codex" or old_default
            for settings in [payload, *payload["assignments"]]:
                settings.setdefault("ephemeral", payload.get("ephemeral", default))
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
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        return (digest if legacy else "v2:" + digest), fields

    @staticmethod
    def _ambiguous_steer(receipt):
        return receipt and (
            receipt.get("delivery") == "check_delivery" or receipt.get("mode") in ("unconfirmed", "mixed")
        )

    def _check_history(self, row, helper):
        try:
            refuse_missing_history(row, helper)
        except BridgeError as exc:
            exc.details.update(self._guidance(row))
            raise

    @staticmethod
    def _recovery_controls(row):
        return dict(
            status="recovering",
            generation_state="recovering",
            permitted_actions=["observe"],
            retryable=True,
            retry_safe=False,
            retry_after_s=2,
            next_call=dict(
                tool="worker_wait", arguments=dict(names=[row["name"]], expected_generation_id=row["id"], timeout=2)
            ),
            suggested_action="Observe this generation with worker_wait while recovery finishes.",
        )

    def _recovering_for_session(self, row):
        return (self._path(row["name"]) in self._rescues and self._adoption_pending(row)) or (
            row["owner"] == self.session and row.get("recovering")
        )

    def _check_send(self, row, args):
        self._check_generation(row, args)
        key = args.get("request_key")
        if row["owner"] == self.session and key and key in row["requests"]:
            # The owner's replay reads the original submission, also while recovery runs and after its
            # container has closed. The caller still checks the request fingerprint.
            return
        if self._recovering_for_session(row):
            controls = self._recovery_controls(row)
            raise BridgeError(controls["suggested_action"], code="recovering", details=controls)
        if row["owner"] != self.session:
            if row.get("released") and row["status"] not in ACTIVE:
                raise BridgeError(
                    "The managed container was released.", code="worker_lost", details=self._guidance(row)
                )
            raise self._not_owner(row)
        unavailable = set(row.get("released_names", ())) | set(row.get("closing_members", ()))
        if unavailable and args["name"] in {row["name"], *unavailable}:
            raise ValidationError("A member closed.", details=self._guidance(row))
        if any(turn.get("unresolved") for turn in row["turns"]):
            raise BridgeError(
                "Remote completion remains unknown. Do not resend.", code="interrupted", details=self._guidance(row)
            )
        if row.get("released") and row["status"] not in ACTIVE:
            raise BridgeError("The managed container was released.", code="worker_lost", details=self._guidance(row))
        if row.get("captures") and row["status"] not in ACTIVE:
            capture = self._capture_view(row)
            if capture.get("outputs_incomplete") and args["name"] not in rescue.questions(row):
                raise BridgeError(capture["error"], code="result_file_refused", details=capture)
            if capture.get("phase") == "capture":
                raise BridgeError("A transfer is running. " + capture["suggested_action"], code="busy", details=capture)
        if row.get("closing"):
            raise BridgeError(spec_mod.error_text("worker_closing"), code="worker_closing", details=self._guidance(row))

    def _checked_replay(self, row, key, fingerprint, fields):
        if row.get("request_hashes", {}).get(key) != fingerprint:
            _key_conflict(row.get("request_fields", {}).get(key), fields)
        replay = self._replay(row, key)
        self._project(row, replay, replay["name"] if replay.get("batch") else None)
        if replay.get("retry_safe") and not replay.get("request_key_reusable"):
            # The new template has its own key. Replaying this key never reruns a member.
            replay.update(retry_safe=False, retryable=False)
        if paths := row.get("request_origins", {}).get(key, {}).get("assignment_files"):
            replay["assignment_files"] = paths
        if row.get("owner") and self._absent(row):
            replay.update(self._guidance(row), status="orphaned", phase="orphaned", request_key_reusable=False)
            replay.setdefault("error", "The worker owner exited.")
        return {
            **replay,
            **(
                {"model_refusals": refusals}
                if (refusals := row.get("original_calls", {}).get(str(replay.get("turn")), {}).get("model_refusals"))
                else {}
            ),
            **_window_view(row, replay["name"] if replay.get("batch") else None),
            "generation_id": row["id"],
            "replayed": True,
        }

    def _replay(self, row, key):
        """Describe the original turn after the key has been verified."""
        receipt = row.get("send_receipts", {}).get(key)
        if not receipt and (origin := row.get("request_origins", {}).get(key)) and origin["action"] == "send":
            receipt = dict(origin, batch=origin["name"] != row["name"])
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
            assignments = self._assignment_rows(row, completed)
            return {
                **({"assignments": assignments} if assignments else {}),
                **receipt,
                "status": status,
                "phase": status,
                **(evidence if evidence["route"] else routing),
                **advice,
                **_failure_fields(completed),
                **({"confirmed": summary} if summary else {}),
                **{k: completed[k] for k in ("error_code", "retry_after_s", "follow_up") if completed.get(k)},
                **({"error": _turn_error(completed, advice)} if completed.get("error_code") else {}),
                **self._capture_view(row, number, completed.get("assignment")),
                **delivery_files.incomplete(self.artifacts, row, completed),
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

    def _expire_pending(self, name, target, number, generation):
        with self.lock.acquire(timeout=-1):
            pending = self.pending.get(name, {})
            item = pending.get(target)
            if not item or item[3] != number or item[-1] is not threading.current_thread():
                return
            current = self._load(self._path(name))
            if current["id"] == generation and current["owner"] == self.session:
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
            retry = {}
            if not requested and not row.get("closing"):
                row["dropped_turns"] = sorted(set(row.get("dropped_turns", [])) | {number})
                retry.update(
                    retry_target=row.get("original_calls", {}).get(str(number), {}).get("arguments", {}).get("name")
                    or (helpers[0] if len(helpers) == 1 else row["name"]),
                    retry_arguments=(info or {}).get("arguments", {}),
                    retry_required=(info or {}).get("required", []),
                )
                # Only a local, undispatched reservation can be released. Keep its
                # fingerprint so a changed message still conflicts with the key.
                for key, receipt in row.get("send_receipts", {}).items():
                    if receipt["turn"] != number or receipt.get("delivery") or key not in row["requests"]:
                        continue
                    row["requests"].remove(key)
                    del row["send_receipts"][key]
                    retry.update(
                        request_key_reusable=True,
                        retry_target=receipt["name"],
                        submission_evidence={h: {"request_key": key, "state": "prepared"} for h in helpers},
                    )
                    break
            row["turns"].append(
                {
                    **retry,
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
        if pending and self._capture_view(current).get("outputs_incomplete"):
            self._drop_pending(current, "Required outputs remain in the workspace. Call worker_result to collect them.")
            return running
        for target in list(pending):
            if running and (
                target is None
                or current.get("route") == ROUTE_COORDINATOR
                or any(target in active for _, _, active in running)
            ):
                continue
            try:
                self._check_history(current, target)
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
            current = self._reload(self._path(name), current["id"])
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
        row["_force_limit"] = dot_limits.forced() and not recover
        row["turn_queue_timeout_s"] = queue_timeout_s or row.get("queue_timeout_s", QUEUE_TIMEOUT_S)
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
            if kind in ("send", "interrupt") and (source := row.get("retry_inputs")):
                remaining = [task for task in source.get("assignments", ()) if task["name"] not in targets]
                row["retry_inputs"] = dict(source, assignments=remaining) if remaining else {"assignments": []}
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
        identity = self._send_identity(row, only[0] if only and len(only) == 1 else None)
        if request_key:
            row.setdefault("send_receipts", {})[request_key] = {**identity, "turn": row["turn"]}
        # This reservation reaches disk before dispatch, even for a queued send.
        number_key = str(row["turn"])
        submission = secrets.token_hex(16)
        if not recover:
            if "generation_substitutions" in row:
                row.setdefault("substitutions", {})[number_key] = row["generation_substitutions"].copy()
            if outputs := getattr(files, "outputs", ()):
                for h, asking in rescue.questions(row).items():
                    if h in targets:
                        source = row.get("captures", {}).get(str(asking["turn"]), {}).get(h, {})
                        for path in rescue.remaining(row, source, h):
                            if path in outputs:
                                source.setdefault("continued_by", {})[path] = row["turn"]
                row.setdefault("captures", {})[number_key] = {
                    h: {
                        "paths": list(outputs),
                        "started_s": row["turn_started_s"],
                        "attempts": {p: dict(cause="not_tried", tries=0, last_try=None) for p in outputs},
                    }
                    for h in targets
                }
            if required := getattr(files, "text_outputs", ()):
                row.setdefault("text_outputs", {})[number_key] = {h: list(required) for h in targets}
                prompt += "\n\nReturn complete FILE blocks for " + json.dumps(required, ensure_ascii=False)
            reserved = request_key or next(
                (k for k, r in row.get("send_receipts", {}).items() if r["turn"] == row["turn"]), None
            )
            if row["turn"] == 1 and row["requests"]:
                reserved = row["requests"][0]
            if (
                reserved
                and (queued_receipt := row.get("send_receipts", {}).get(reserved))
                and "settings" in queued_receipt
            ):
                member = only[0] if only and len(only) == 1 else None
                queued_receipt.update(self._queued_selection(row, row["turn"], member))
            if assignments and files:
                paths = {h: [f.path for f in member_files(files, h)] for h in sorted(targets)}
                identity["assignment_files"] = paths
                if reserved:
                    origin = row.setdefault("request_origins", {}).setdefault(
                        reserved, dict(action="spawn", turn=row["turn"], name=name)
                    )
                    origin["assignment_files"] = paths
            row.setdefault("submissions", {})[number_key] = {
                h: {
                    "state": "prepared",
                    "submission_id": submission,
                    "request_key": reserved,
                    "timeout_s": timeout_s or row["timeout"],
                    **({"queue_timeout_s": queue_timeout_s} if queue_timeout_s is not None else {}),
                }
                for h in targets
            }
        # A queued assignment may start after a later, independent turn.
        with retained_inputs.save(self.artifacts, row, targets, () if recover else files, self._path(name)):
            self._save({**row, "turn": max(latest, row["turn"])})
        row["_queue_deadline"] = queued_at + row["turn_queue_timeout_s"]
        row["_fork_queue_budget"] = max(0, row["_queue_deadline"] - time.monotonic())
        self._controls[job] = row["_controls"] = {h: Steering() for h in targets}
        row["_artifacts"] = self.artifacts
        row["_capture"] = self._capture_outputs
        row["recaps"] = recaps
        row["prompt"] = kept_prompt[:PROMPT_KEEP_CHARS]
        if assignments:
            row["assignment_prompts"] = {a["name"]: a["prompt"][:PROMPT_KEEP_CHARS] for a in assignments}

        def checkpoint(helper, state, thread_id, turn_id):
            message_id = str(uuid.uuid4()) if state == "dispatching" else None
            guard_args = None
            # Every user turn kind (a queued interrupt included) goes through the same refusal guard.
            if (
                message_id
                and row.get("_kind") in ADMITTED_KINDS
                and (helper in row.get("omitted_models", {}) or helper in row.get("configured_default_helpers", ()))
            ):
                guard_args = self.root.parent.parent, helper_settings(row, helper)["model"], self._catalog(bundle)

            elif message_id and dots and row.get("_kind") in ADMITTED_KINDS:
                model = helper_settings(row, helper)["model"]
                _check_named_model_refusals(model_health.explicit_refusals(self.root.parent.parent, [model], []))

            def publish():
                current = self._load(self._path(name))
                if current["id"] != row["id"] or current["owner"] != self.session:
                    raise BridgeError("Worker ownership changed. Call worker_list.", code="not_owner")
                evidence = current.get("submissions", {}).get(number_key, {}).get(helper)
                if guard_args and evidence is None:
                    raise BridgeError("Missing submission reservation at dispatch.", code="invalid_registry")
                if evidence is not None:
                    evidence.update(state=state, thread_id=thread_id, turn_id=turn_id)
                    # After an owner exit during staging, allow the whole handoff budget.
                    # Replace this recovery bound with the model deadline at the marker.
                    budget = evidence["timeout_s"]
                    if managed and files and not (row.get("workers") or {}).get(helper) and member_files(files, helper):
                        from .input_staging import TOTAL_S

                        budget += TOTAL_S
                    if message_id:
                        evidence.update(client_message_id=message_id, deadline_s=time.time() + budget)
                    if turn_id and not evidence.get("admitted_at"):
                        evidence.update(admitted_at=_utc_now_iso(), deadline_s=time.time() + budget)
                    if plan := current.get("captures", {}).get(number_key, {}).get(helper):
                        if state == "dispatching" and not recover:
                            plan["started_s"] = time.time()
                        plan.update(last_remote_observation=_utc_now_iso(), remote_status=state)
                    if guard_args:
                        current["_dispatch_guard"] = model_health.dispatch_guard(*guard_args)
                    # After a power cut the state before a submission would allow the same one again.
                    with settled() if message_id else nullcontext():
                        self._save(current)

            self._persist(job, publish)
            return message_id

        def substitute(helper, selected, refusal, *, ended=False, catalog=None):
            """Settings of the next model, or None. `ended` marks a turn that the service closed without output."""
            options = row.get("omitted_models", {}).get(helper)
            if row.get("_kind") not in ADMITTED_KINDS or options is None:
                return None

            home = self.root.parent.parent
            catalog = catalog or self._catalog(bundle)
            built_in = selected in (spec_mod.DEFAULT_MODEL, spec_mod.FORMER_DEFAULT_MODEL)
            health = model_health.default_health(home, selected, catalog, on_refusal=True)
            if (
                refusal is None
                and health["effective_reason"] != "model_unavailable"
                and health["model_status"] != "refused"
            ):
                return None
            with self.lock:
                current = self._reload(self._path(name), row["id"])
                evidence = current["submissions"][number_key][helper]
                attempts = evidence.setdefault("rejected_models", {})
                refused_turn = getattr(refusal, "refused_turn_id", None)
                settled = refused_turn and refused_turn == evidence.get("turn_id")
                if ended and not settled:
                    # The service ended this turn for its model, so no work can still run. Only the
                    # built-in default may move on, and only once for each member turn.
                    if not built_in or attempts or not evidence.get("turn_id"):
                        return None
                    attempts[selected] = {
                        "reason": "refused by the service before any output.",
                        **{k: evidence[k] for k in ("client_message_id", "turn_id") if evidence.get(k)},
                    }
                elif refusal is not None:
                    if (
                        "refused_attempt" in evidence
                        or selected in attempts
                        or not settled
                        and (
                            evidence.get("state") not in ("prepared", "rejected")
                            or any(evidence.get(k) for k in ("admitted_at", "turn_id", "confirmed"))
                        )
                    ):
                        return None
                    attempts[selected] = {"reason": model_health.rejection_reason(refusal)}
                    if settled:
                        attempts[selected]["turn_id"] = refused_turn
                    if message_id := evidence.get("client_message_id"):
                        attempts[selected]["client_message_id"] = message_id
                candidates, reasons = model_health.alternatives(
                    health, {m: a["reason"] for m, a in attempts.items()}, spec_mod.DEFAULT_MODEL
                )
                try:
                    model, effort, window, _ = validate_dots(
                        options,
                        home,
                        lambda: catalog,
                        alternatives=candidates,
                        refused_model=selected,
                        rejection_reasons=reasons,
                    )
                except ValidationError as exc:
                    if ended:
                        return None  # Keep the refusal of the turn that ran.
                    if refusal is not None:
                        self._save(current)
                    raise ValidationError(str(exc), code="model_unavailable", details=exc.details) from exc
                settings = dict(model=model, effort=effort, context_window=window)
                observed = getattr(refusal, "observed_at", None)
                earlier = (current.get("generation_substitutions") or {}).get(helper) or {}
                origin = earlier.get("default_substituted_from") or (selected if built_in else spec_mod.DEFAULT_MODEL)
                receipt = dict(
                    default_substituted_from=origin,
                    default_substituted_to=model,
                    reason="model_unavailable",
                    refused_model=selected,
                    refused_at=observed or (_utc_now_iso() if refusal is not None else health["selection_observed_at"]),
                )
                per_member = current.setdefault("substitutions", {}).setdefault(number_key, {})
                generation = current.setdefault("generation_substitutions", per_member.copy())
                generation[helper] = per_member[helper] = receipt
                if ended:
                    if fresh_fork(row, helper):
                        # The next submission gets its own fork. The refused one is archived before it.
                        (current.get("workers") or {}).pop(helper, None)
                    for key in ("turn_id", "admitted_at", "confirmed"):
                        evidence.pop(key, None)
                    current.get("settings_warnings", {}).pop(helper, None)
                if refusal is not None:
                    for field in ("client_message_id", "turn_id", "admitted_at", "confirmed"):
                        evidence.pop(field, None)
                    evidence["state"] = "prepared"
                current.setdefault("helper_settings", {})[helper] = settings
                current.setdefault("windows", {}).update(_window_receipts(current, dict(options, name=helper), catalog))
                self._save(current)
            row.setdefault("helper_settings", {})[helper] = settings
            return settings

        row["_substitute"] = substitute
        row["_checkpoint"] = checkpoint
        if dots and row["turn"] > 1 and not recover and row.get("omitted_models"):
            # The receipt names the model that this turn runs on, so choose it now and not at dispatch.
            row["_kind"] = kind or "send"
            home = self.root.parent.parent
            refused = model_health.refused_models(home)
            # The team lock is held here. Use only a catalog that is present, and never wait for the service.
            rows = next(iter(self._models.live_rows(home)), None) or cached_models(home)
            chosen = []
            try:
                for helper in sorted(targets) if rows else ():
                    if (selected := helper_settings(row, helper)["model"]) in refused:
                        chosen.append(substitute(helper, selected, None, catalog=rows))
            except (BridgeError, OSError):
                pass  # The turn meets the same refusal, and its result reports it.
            if any(chosen):
                saved = self._load(self._path(name))
                row.update({k: saved[k] for k in ("substitutions", "generation_substitutions", "windows")})
                receipt = saved.get("send_receipts", {}).get(reserved)
                if receipt and "settings" in receipt:
                    member = only[0] if only and len(only) == 1 else None
                    receipt.update(self._queued_selection(saved, row["turn"], member))
                    self._save(saved)

        def remember(tid, helper=None):
            with self.lock:
                current = self._reload(self._path(name), row["id"])
                current["phase"] = "working"
                current["route"] = "codex_subagent"
                current["submissions"][number_key][helper or name].update(
                    state="dispatching", thread_id=tid, turn_id=None
                )
                if helper is None or helper == name:
                    current["thread_id"] = tid
                if helper is not None:
                    current["threads"] = {**(current.get("threads") or {}), helper: tid}
                # The submission follows at once. After a power cut the state before would allow it again.
                with settled():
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
            model_clock=None,
            helper_phase=None,
            settings_warning=None,
            confirmed_update=None,
        ):
            with self.lock:
                current = self._reload(self._path(name), row["id"])
                if model_clock:
                    helper, end, elapsed = model_clock
                    evidence = current["submissions"][number_key][helper]
                    evidence.update(deadline_s=end, staging_ms=elapsed)
                    self._save(current)
                    return
                if confirmed_update:
                    helper, event, signal = confirmed_update
                    evidence = current.get("submissions", {}).get(number_key, {}).get(helper)
                    if evidence and evidence.get("state") not in ("prepared", "rejected"):
                        confirmed = evidence.setdefault("confirmed", {})
                        if event == "modelContextWindow" and type(signal.get("model_context_window")) is int:
                            confirmed["context_window"] = signal["model_context_window"]
                        if event == "usage":
                            meter = signal.get("turn_usage") or signal
                            confirmed["observed_usage"] = dict(meter, usage_partial=True)
                        if event == "model_finished":
                            evidence["model_finished"] = True
                            context = signal.get("context") or {}
                            if context.get("cumulative"):
                                confirmed["usage"] = dict(
                                    context["cumulative"],
                                    model_calls=context.get("requests"),
                                    usage_partial=context.get("usage_partial", True),
                                )
                                confirmed["meter_complete"] = True
                            elif signal.get("usage"):
                                confirmed["observed_usage"] = dict(signal["usage"], usage_partial=True)
                            for field in (
                                "model",
                                "effort",
                                "effort_evidence",
                                "context_window",
                                "run_ms",
                                "instructions",
                                "instruction_tokens_estimate",
                            ):
                                if signal.get(field) is not None:
                                    confirmed[field] = signal[field]
                        if plan := current.get("captures", {}).get(number_key, {}).get(helper):
                            plan.update(last_remote_observation=_utc_now_iso(), remote_status=event)
                        if event == "modelRerouted" and signal.get("to_model"):
                            confirmed["model"] = signal["to_model"]
                        elif event == "configurationUpdate":
                            for key in ("model", "effort"):
                                if signal.get(key):
                                    confirmed[key] = signal[key]
                            if signal.get("effort"):
                                confirmed["effort_evidence"] = "configuration_update"
                        self._save(current)
                    return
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
                    self._activity[name].add(helper, "phase", "finalizing result" if stage == "completed" else stage)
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
            # The saved thread and dispatching state still identify the turn after an owner exit.
            with beside_answer("Turn identity"), self.lock:
                current = self._reload(self._path(name), row["id"])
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
                    self._save(self._reload(self._path(name), row["id"]))

        admission_error = None

        def work():
            start = time.monotonic()
            row.update(
                _kind=kind or ("spawn" if row["turn"] == 1 else "send"),
                _queued_at=queued_at,
                _diagnostics={},
                _acquisition=threading.Event(),
            )
            failure = None
            started_at = _utc_now_iso()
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
                text, settings, parts = exc.partial, exc.settings, exc.parts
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
                error_code = exc.code if isinstance(exc, BridgeError) else "worker_failed"
                status = "cancelled" if stop.is_set() and error_code != "cyber_policy" else "failed"
                settings = getattr(exc, "settings", None)
                text = getattr(exc, "partial", "") or ""
                if status == "failed" and not getattr(exc, "limit_fields", None):
                    # Usage limits carry their own absolute time.
                    retry_after = retry_seconds(exc)
                if error_code == "dots_incomplete":
                    parts = getattr(exc, "parts", None)
                if error_code in ("cloud_env_offline", "cloud_env_connecting"):
                    error_code, retry_after = "cloud_env_connecting", retry_seconds(exc, 5)
                error = error_message(exc, error_code, row.get("backend", "codex"))
                sent = any(
                    receipt.get("error_code") and receipt.get("submission") in ("admitted", "unknown")
                    for receipt in row["_diagnostics"].values()
                )
                if error_code == "cloud_env_connecting":
                    error = SENT_REFUSED if sent else error.replace("retry_after_s seconds", f"{retry_after} seconds")
                if error_code == "cloud_env_busy":
                    value = getattr(exc, "retry_after", None)
                    retry_after = math.ceil(value) if isinstance(value, (int, float)) and value > 0 else 120
                    if getattr(exc, "platform_refusal", False):
                        # The platform still held the slot: learn from it, and say how long to wait.
                        retry_after = max(retry_after, self._container_lock().note_refused())
                    error = spec_mod.error_text(error_code).replace("retry_after_s seconds", f"{retry_after} seconds")
                    if managed:
                        error += " " + spec_mod.DRAFT_HINT
                    if sent:
                        error = SENT_REFUSED
            members = row.get("turn_helpers") or row.get("helpers") or [name]
            if (
                status == "failed"
                and failure is not None
                and dots
                and not recover
                and row.get("route") != ROUTE_COORDINATOR
                and not row["_acquisition"].is_set()
                and not row["_diagnostics"]
            ):
                # Refused before any fork. Record that nothing remote exists, or close reports an unknown archive.
                for helper in members:
                    record_preparation_failure(row, helper, failure, stop, error_code)
            if status == "cancelled":
                error_code = "cancelled"
                error = spec_mod.error_text(error_code)
                settings = settings or {"route": row.get("route")}
                for helper in members:
                    info = settings.setdefault("confirmed", {}).setdefault(helper, {})
                    if info.get("status") in ("completed", "needs_input"):
                        continue
                    info.update(status="cancelled", error_code="cancelled")
                    info.pop("diagnostics", None)
                    if (row["_diagnostics"].get(helper) or {}).get("error_code") != "cancelled":
                        row["_diagnostics"].pop(helper, None)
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
                        info["status"] = "needs_input"
            status = _batch_status(status, parts or members, settings)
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
                    retryable=True,
                    suggested_action=f"{QUEUE_ERROR} {spec_mod.MACHINE_HINT}" if managed else QUEUE_ERROR,
                )
            if error_code == dot_limits.WORKER and diagnostics.get("retry_after"):
                if row["_force_limit"]:
                    diagnostics["forced"] = True
                error = dot_limits.refusal_text(diagnostics)
            if cancel_archive == "not_needed" and isinstance(admission_error, CancelledError):
                diagnostics.update(remote_turn_created=False, remote_archive="not_needed")
            # Validate remote values before accounting. A malformed report must
            # still settle its receipt and preserve any measured counters.
            try:
                json.dumps(
                    [text, parts, settings, error, usage, diagnostics, setup, tailnet, refs, row.get("_partial_batch")],
                    ensure_ascii=False,
                ).encode()
            except (TypeError, ValueError):
                status, error_code = "failed", "worker_failed"
                outcome_failure = {}
                error = "Worker output could not be encoded as UTF-8 JSON."
                text, parts, settings, setup, tailnet, refs = "", None, None, None, None, None
                usage = _batch_usage([usage])
                row["_diagnostics"] = {}
                row.pop("_partial_batch", None)
                diagnostics = {"error_code": error_code}
            try:
                bundle.ledger.record_turn(
                    client_home=self.root.parent.parent,
                    diagnostics=diagnostics,
                    environment="managed" if managed else "none" if dots and not coordinator else None,
                    route=(settings or {}).get("route") or row.get("route"),
                    model_calls=usage.get("model_calls", _reported_calls(settings)),
                    member_usage=_member_usage(row, members, settings, status)
                    if len(members) > 1 and not coordinator
                    else None,
                    **self._ledger_ids(row),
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
                current = self._reload(self._path(name), row["id"])
                reported = (settings or {}).get("dot_reported")
                if held := row.get("_held_workspace"):
                    current["held_workspace"] = held
                partial = row.get("_partial_batch") or current.get("partial_batch")
                if partial and partial["turn"] == row["turn"]:
                    current.pop("partial_batch", None)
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
                        if error_code in ("turn_timeout", "cancelled"):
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
                batch_times = {}
                if settings and isinstance(settings.get("confirmed"), dict):
                    if row["helpers"] != [name] and not recover:
                        batch_times["batch_collection_ms"] = _since_queue(row)
                    for helper, info in settings["confirmed"].items():
                        if batch_times and isinstance(info, dict):
                            early = partial if partial and partial["turn"] == row["turn"] else {}
                            published = (early.get("settings") or {}).get("confirmed", {}).get(helper, {})
                            info.update(batch_times)
                            info["member_ready_ms"] = published.get(
                                "member_ready_ms", batch_times["batch_collection_ms"]
                            )
                        if helper in row["_diagnostics"] and isinstance(info, dict):
                            info["diagnostics"] = row["_diagnostics"][helper]
                            if batch_times:
                                info["diagnostics"].update(batch_times, member_ready_ms=info["member_ready_ms"])
                members_failed = outcome_failure
                if not members_failed and status == "failed" and parts and row.get("helpers") != [name]:
                    # A batch that failed as a whole still names each failed member.
                    members_failed = _batch_failure(row, row["turn"], parts, settings)
                if error_code == "queue_timeout":
                    view = self._queue_view(current)
                    for key in ("queue_reason", "queued_s", "queue_position", "queue_scope", "queue_timeout_s"):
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
                for plan in current.get("captures", {}).get(number_key, {}).values():
                    plan.pop("answer", None)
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
                        queued_ms=max(0, round((start - queued_at) * 1000)),
                        **batch_times,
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
                delivery_files.inspect_completed(current["turns"][-1], name)
                # A reservation covers the whole submission. Never unlock a mixed or uncertain broadcast.
                if status == "failed" and error_code == "not_submitted" and len(members) == 1:
                    self._release_unsent(current, current["turns"][-1])
                elif (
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
                if status in ("completed", "needs_input"):
                    current.get("original_calls", {}).get(str(row["turn"]), {}).pop("arguments", None)
                if retry_source := current.get("retry_inputs"):
                    record = current["turns"][-1]
                    succeeded = {
                        h for h in members if self._assignment_status(record, h) in ("completed", "needs_input")
                    }
                    retry_source["assignments"] = [a for a in retry_source["assignments"] if a["name"] not in succeeded]
                    if not retry_source["assignments"]:
                        current["retry_inputs"] = {"assignments": []}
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
                from .event_sources import worker_outcome

                for member in members:
                    info = ((settings or {}).get("confirmed") or {}).get(member) or {}
                    member_status = _member_status(info) if info else status
                    if member_status != ((partial or {}).get("event_status") or {}).get(member):
                        worker_outcome(self.root.parent.parent, member, member_status, row["turn"])
                if status == "completed" and dots:
                    if managed:
                        self._queue_samples[True].append(duration_ms / max(1, len(row["assignment_status"])))
                    else:
                        for receipt in diagnostics.get("helper_diagnostics", [diagnostics]):
                            if (fork := receipt.get("fork_ms")) is not None:
                                self._queue_samples[False].append(fork)
                if current.get("closing_members") or current["id"] in self._discard_closes:
                    self._finishing_closes.add(threading.current_thread())
                self.jobs.pop(job)
                self.job_workers.pop(name if managed else job, None)
                self._member_stops.pop(job, None)
                self._controls.pop(job, None)
                return current

            def finalize():
                current = commit() if job in self.jobs else self._reload(self._path(name), row["id"])
                running = self._resume_pending(current, bundle)
                if managed and current.get("released", {}).get("remote_archive") == "pending":
                    retire = threading.Thread(target=self._retire_upload, args=(current,), daemon=False)
                    self._retirements[current["id"]] = retire
                    if self.gateway_activity:
                        self.gateway_activity.background(1)
                    retire.start()
                if not running and current["status"] not in ACTIVE:
                    self._keep_slot(current)
                if self.gateway_activity:
                    self.gateway_activity.background(-1)
                return current

            final = self._persist(job, finalize)
            self._finish_closes(final, row["helpers"])

        next_probe = 0.0

        def dispatch():
            nonlocal admission_error, next_probe
            if not stop.is_set() and time.monotonic() < min(next_probe, row["_queue_deadline"]):
                return False
            try:
                if kind == "spawn" and (held := row.pop("held_workspace", None)):
                    previous = dict(row, helpers=[held["name"]])
                    if not self._finish_managed_attempt(
                        self._worker_pool(bundle), previous, held["name"], False, stop, []
                    ):
                        raise BridgeError("Previous assignment cleanup is pending.", code="cleanup_pending")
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
            nonlocal admission_error
            try:
                with client_context(client), ExitStack() as uses:
                    if self.gateway_use and not recover and admission_error is None:
                        try:
                            uses.enter_context(self.gateway_use("dot" if dots else "codex"))
                        except BridgeError as exc:
                            admission_error = exc
                    work()
            except BridgeError as exc:
                if exc.code != "registry_unavailable":
                    raise
            finally:
                # Even a failure preparing diagnostics must not leak a heartbeat or
                # strand shutdown waiting for a dead thread.
                self._finishing_closes.discard(threading.current_thread())
                for ticket in row.get("_fork_tickets", {}).values():
                    ticket.finish()
                if self.jobs.get(job, (None,))[0] is stop:
                    finished.set()
                    # This thread owns these entries. A failed file lock must not strand a dead job.
                    self.jobs.pop(job, None)
                    self.job_workers.pop(name if managed else job, None)
                    self._controls.pop(job, None)
                    self._member_stops.pop(job, None)
                    if self.gateway_activity:
                        self.gateway_activity.background(-1)

        if dots and not managed and not recover:
            row["_fork_tickets"] = self._fork_queue.reserve(h for h in row["helpers"] if h in targets)
        thread = threading.Thread(target=run, name="bridge-agent-" + name, daemon=False)
        thread.generation_id = row["id"]
        self._activity.setdefault(name, LiveActivity(self._changes))
        self.jobs[job] = (stop, thread, targets)
        # Reserve before dispatch so even an immediate member close cannot stop a sibling.
        if len(targets) > 1 and not managed and not recover and row.get("route") != ROUTE_COORDINATOR:
            self._member_stops[job] = row["_member_stops"] = {h: threading.Event() for h in targets}
        if self.gateway_activity:
            self.gateway_activity.background(1)
        self.job_workers[name if managed else job] = 0 if managed else len(targets)
        if managed:
            _schedule_managed(self.root, row["queue_order"], stop, dispatch, row["_queue_deadline"])
        else:
            thread.start()
        member = only[0] if only and len(only) == 1 else None
        view = self._view(row, member=member)
        for field in ("unread_turn_count", "unread_turns", "first_read"):
            view.pop(field, None)
        if managed and kind == "spawn":
            view.setdefault("capacity_hint", spec_mod.MACHINE_HINT)
        if dots and not managed and (row["turn"] == 1 or kind == "spawn"):
            view["fork_capacity"] = self._fork_capacity(self._rows(), {row["id"]: targets})
        if assignments and len(assignments) > 1 and dots:
            if managed:
                view["cancellation"] = "Whole batch only."
            elif not getattr(files, "by_member", None):
                view["cancellation"] = "Room fallback stops the whole batch."
        if only and len(only) > 1:
            view["helpers"] = list(only)
        if member:
            view["helpers"] = [member]
            for key in ("assignments", "helper_settings", "assignment_status", "settings_warning", "settings_mismatch"):
                entries = view.pop(key, {})
                if member in entries:
                    view[key] = {member: entries[member]}
            own = helper_settings(row, member)
            view.update(
                model=own["model"],
                effort=own["effort"],
            )
            if member in row.get("explicit_efforts", ()):
                view["effort_source"] = "requested"
            elif view.get("effort_source") == "mixed":
                view.pop("effort_source")
            for field in (
                "task_preview",
                "preview",
                "silent_s",
                "last_event_at",
                "silence_check",
                "stream_status",
            ):
                view.pop(field, None)
            if own.get("context_window") is not None:
                view["context_window"] = own["context_window"]
            if phase := view.get("assignment_status", {}).get(member, {}).get("phase"):
                view["phase"] = phase
        return {
            **view,
            **(
                {"model_refusals": refusals}
                if (refusals := row.get("original_calls", {}).get(str(row["turn"]), {}).get("model_refusals"))
                else {}
            ),
            **(
                {"release_warning": {"message": RELEASE_WARNING, "worker": holder["worker"]}}
                if managed
                and holder
                and holder["worker"] != name
                and any(r["owner"] == holder["session"] and r["name"] == holder["worker"] for r in self._rows())
                else {}
            ),
            **(
                {"creates_configuration": row["creates_configuration"]}
                if row["turn"] == 1 and row.get("creates_configuration")
                else {}
            ),
            **identity,
            **_window_view(row, identity["name"] if identity.get("batch") else None),
            "generation_id": row["id"],
        }

    def _open_setup_leases(self):
        """The leases of this profile that nobody has settled yet, from the local journal."""
        from .env_access import Environments

        try:
            rows = Environments(self.root.parent.parent, None, None).records()
        except (BridgeError, OSError):
            return None
        return {worker for worker, lease in rows.items() if not lease.get("reservation_released")}

    def _setup_container(self, row):
        """What a failed container setup left behind, or nothing once every lease is settled."""
        found = {}
        for t in row.get("turns") or ():
            members = ((t.get("settings") or {}).get("confirmed") or {}).values()
            for data in (t.get("diagnostics") or {}, *(m.get("diagnostics") or {} for m in members)):
                for item in (data, *(data.get("helper_diagnostics") or ())):
                    if lease := item.get("container_lease"):
                        found[lease["id"]] = {k: item[k] for k in ("container", "container_lease")}
        if not found:
            return {}
        leases = self._open_setup_leases()
        return next((view for ident, view in found.items() if leases is None or ident in leases), {})

    def _turn_advice(self, row, t, *, verbose=False, compact=False, waited=False):
        data = result_diagnostics(t, verbose=verbose, compact=compact)
        if lease := data.get("container_lease"):
            leases = self._open_setup_leases()
            if leases is not None and lease["id"] not in leases:
                data.update(container="settled", container_lease=dict(id=lease["id"], state="settled"))
        for field in ("timing", "requested_timeout_ms", "timeout_overrun_ms", "outcome"):
            if field in t:
                data[field] = t[field]
        if t.get("recovered"):
            data["recovered"] = True
            confirmed = (t.get("settings") or {}).get("confirmed") or {}
            data["missing_evidence"] = {
                h: info["missing_evidence"] for h, info in confirmed.items() if info.get("missing_evidence")
            }
            own = confirmed.get(t.get("assignment")) or {}
            usage = own.get("usage") if t.get("assignment") else t.get("usage")
            if not usage or usage.get("usage_unknown"):
                data.update(usage_unknown=True, measurement_note=RECOVERY_NOTE)
        member = t.get("assignment") or row["name"]
        if (t.get("usage") or {}).get("usage_partial"):
            data["usage_partial"] = True
        info = ((t.get("settings") or {}).get("confirmed") or {}).get(member) or {}
        code = t.get("error_code") or info.get("error_code")
        if code == "cyber_policy":
            return {**data, **decisions.policy_guidance()}
        state = _terminal_state(row, t, member, dict(info, diagnostics=data), waited, code, admission_action(data))
        if state:
            data["terminal_state"] = state
        if state in ("dropped", "not_submitted", "queue_expired"):
            data.update(submission="rejected", remote_turn_created=False)
        if state == "superseded":
            data.update(
                historical=True,
                superseded_by=rescue.replacement_turn(row, t, member),
                retryable=False,
                retry_safe=False,
                request_key_reusable=False,
            )
        if t.get("unresolved") or info.get("unresolved"):
            data["terminal_state"] = "unresolved"
        if later := _later_turns(row, t, member):
            data["later_turns"] = later
        facts = self._facts(row, t.get("assignment"))
        facts["cancelled_turn"] = t["status"] == "cancelled"
        self._apply_rescue(data, decisions.guidance(facts), number=t["turn"], member=t.get("assignment"))
        return data

    @staticmethod
    def _validate_page(text, offset, limit):
        size = len(text)
        if not 0 <= offset <= size or (limit is not None and limit < 1):
            field = f"offset {offset}" if not 0 <= offset <= size else f"limit {limit}"
            valid = f"0 to {size - 1}" if size else "0"
            raise ValidationError(
                f"Invalid {field}. The result has {size} characters. "
                f"Call worker_result with offset {valid} and limit 1 or greater.",
                details={"total_chars": size, "total_bytes": len(text.encode("utf-8"))},
            )

    def _delivery_outputs(self, row, t, assignments):
        """Verify each selected member's own turn before counting or exporting its output."""
        confirmed = (t.get("settings") or {}).get("confirmed") or {}
        members = {
            part["name"]: part for part in assignments if part["status"] not in ("not_in_this_turn", "no_success")
        }
        if not assignments:
            members[t.get("assignment") or row["name"]] = None
        artifacts, captures = [], []
        for member, part in members.items():
            number = t.get("member_turns", {}).get(member, t["turn"])
            info = confirmed.get(member) or {}
            if (info or t).get("error_code") == "not_submitted" or rescue.rejected(t, member):
                # The worker never ran, so no file is lost. The page already names the call to repeat.
                continue
            view = self._capture_state(row, number, member)
            plan = row.get("captures", {}).get(str(number), {}).get(member)
            if plan and plan["paths"]:
                info = dict(info)
                self._sync_outputs(info, plan)
            missing = list(info.get("missing_outputs") or [])
            available, unavailable = [], []
            for item in info.get("artifacts", []):
                if self.artifacts.available(row["id"], number, item):
                    available.append(item)
                else:
                    missing.append(item["path"])
                    if not item.get("durable") and row.get("owner", self.session) != self.session:
                        unavailable.append(dict(item, unavailable=True, available=False))
            artifacts.extend(available + unavailable)
            if missing and not view.get("status"):
                view = self._unavailable_artifacts(
                    missing, len(available), peer=bool(unavailable) and not self._absent(row)
                )
            if (part or t)["status"] == "completed":
                view.update(delivery_files.evidence(self.artifacts, row, t, member))
            if part is not None and view:
                part.update(view)
            if view:
                captures.append(view)
        # One actionable failure leads the page. Each assignment keeps its own missing paths.
        capture = next((c for c in captures if c.get("status")), captures[0] if captures else {})
        if capture:
            capture.update(answer_status=t["status"])
            if capture.get("answer_error_code") != "model_unavailable":
                capture["answer_error_code"] = t.get("error_code")
        return artifacts, capture

    def _page(self, row, t, offset=0, limit=None, *, full_settings=None, verbose=False, waited=False, ack=False):
        """One page of a turn, `text` first. Compact by default: the full `settings` block goes out once,
        with the worker's first turn that has settings, or with verbose=true; every page carries the
        one-line `confirmed` summary, `completed_at` and `duration_ms`."""
        if not t.get("parts") and t["status"] in ("completed", "needs_input"):
            member = t.get("assignment") or row["name"]
            info = ((t.get("settings") or {}).get("confirmed") or {}).get(member) or {}
            if code := _member_error(info) or _member_error(t):
                t = dict(t, status="cancelled" if code == "cancelled" else "failed", error_code=code)
        incomplete = t.get("error_code") in ("turn_timeout", "stream_lost", "cancelled")
        advice = self._turn_advice(row, t, verbose=verbose, waited=waited or ack, compact=full_settings is False)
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
        if full_settings and settings and row.get("backend") == "dots" and settings.get("requested"):
            settings = dict(settings, **self._request_evidence(row, t, settings["requested"]))
        summary = compact_settings(settings)
        if verbose and settings and settings.get("confirmed"):
            confirmed = {}
            for name, info in settings["confirmed"].items():
                if isinstance(info, dict) and info.get("diagnostics"):
                    evidence = receipt_evidence(info["diagnostics"])
                    actions = advice.get("member_actions", ())
                    current = next((a for a in actions if a["name"] == name), advice if not actions else {})
                    if t.get("parts") and not actions:
                        current = self._guidance(row, name)
                    admission = evidence.get("submission") in ("unknown", "rejected")
                    for flag in ("retry_safe", "retryable", "request_key_reusable"):
                        if current.get(flag) or flag in evidence or admission:
                            evidence[flag] = bool(current.get(flag))
                    info = dict(info, diagnostics=evidence)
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
        compact_wait = waited and full_settings is False and not verbose
        remaining = end - offset
        for part in assignments:
            if "question" in part:
                part["question"] = part["question"][: 501 if compact_wait else remaining]
                remaining -= len(part["question"])
        if "id" in row:
            turn_id = f"{row['id']}:{t['turn']}"
            identity = {"generation_id": row["id"], "turn_id": turn_id}
            if helper := t.get("assignment"):
                identity.update(self._send_identity(row, helper, t["turn"]))
            for part in assignments:
                if part["status"] in ("no_success", "not_in_this_turn") or part["status"] in ACTIVE:
                    continue
                part["turn"] = t.get("member_turns", {}).get(part["name"], t["turn"])
                part["batch_turn"] = part["turn"]
                part["member_turn"] = self._send_identity(row, part["name"], part["turn"])["member_turn"]
                part["completion_id"] = self._completion_id(row, part, part["name"])
                part["generation_id"] = row["id"]
                if window := row.get("windows", {}).get(part["name"]):
                    part.update(window_policy=window["policy"], resolved_context_window=window["resolved"])
            identity["completion_id"] = self._completion_id(row, t)
        artifacts, capture = self._delivery_outputs(row, t, assignments)
        if capture.get("outputs_incomplete") and full_settings and (settings or {}).get("confirmed"):
            checked = {}
            for member, info in settings["confirmed"].items():
                items = [
                    item if item in artifacts else dict(item, available=False) for item in info.get("artifacts", [])
                ]
                checked[member] = dict(info, artifacts=items) if items else info
            settings = dict(settings, confirmed=checked)
        page = {
            "text": text[offset:end],
            **({"artifacts": artifacts} if artifacts else {}),
            **(
                {"question": (_question(text, {}) or text)[offset : 501 if compact_wait else end]}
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
            **_window_view(row, t.get("assignment"), estimates=False),
            **_failure_fields(t),
            "name": row["name"],
            "turn": t["turn"],
            "status": _batch_status(t["status"], t.get("parts"), settings),
            **({"has_answer_text": _has_answer_text(t)} if incomplete or t.get("failed_members") else {}),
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
                    "retry_advice": f"Retry worker_close in {t.get('retry_after_s') or 2} seconds.",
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
            **({k: t[k] for k in ("duration_ms", "queued_ms", "completed_at") if t.get(k) is not None}),
            **{k: t[k] for k in ("member_ready_ms", "batch_collection_ms") if k in t},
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
            **capture,
            **({"marker_warning": note} if (note := delivery_files.marker_warning(row, t)) else {}),
        }
        modes = []
        if self._artifact_validation(row, t, {"extract_files": True, "turn": t["turn"]}, page=page) in (
            "block_format",
            "signatures_only",
        ):
            modes.append("extract_files")
        roots = self.result_root if self.http or self.client_roots is None else self.client_roots
        if artifacts and roots and page.get("phase") != "capture":
            try:
                self._export_plan(row, t, {"export_artifacts": True, "turn": t["turn"]}, page)
            except BridgeError:
                pass
            else:
                modes.append("export_artifacts")
        page["delivery_modes"] = modes
        return self._project(row, page, t.get("assignment"))

    @classmethod
    def _request_evidence(cls, row, turn, requested):
        members = [turn["assignment"]] if turn.get("assignment") else list(turn.get("parts") or row["helpers"])
        result = {}
        for member in members:
            n = turn.get("member_turns", {}).get(member, turn["turn"])
            origin = row.get("original_calls", {}).get(str(n), {})
            spawn = n == 1 or origin.get("tool") == "spawn"
            fields = ("model", "effort", "context_window")
            supplied = set(origin.get("required", ())) | set(origin.get("members", {}).get(member, ()))
            unknown = []
            raw = {}
            if spawn:
                if "model_inputs" in origin:
                    raw = origin["model_inputs"].get(member, {})
                else:
                    # Old receipts preserved field names and the window policy, but not every literal.
                    unknown = [field for field in fields if field in supplied]
                    if (
                        "context_window" in unknown
                        and row.get("windows", {}).get(member, {}).get("policy") == "standard"
                    ):
                        raw["context_window"] = "default"
                        unknown.remove("context_window")
            selected = requested.get(member)
            if not isinstance(selected, dict):
                selected = requested
            reason = cls._substitution_receipt(row, n, member).get("reason")
            if not reason:
                if not spawn:
                    reason = "inherited"
                elif "model" in raw or "model" in unknown:
                    reason = "explicit"
                else:
                    reason = "configured_default" if origin else "unknown"
            window = selected.get("context_window")
            if window is None:
                window = row.get("windows", {}).get(member, {}).get("resolved")
            result[member] = dict(
                raw=dict(raw),
                **({"raw_unavailable": unknown} if unknown else {}),
                selected_model=selected.get("model"),
                selected_effort=selected.get("effort"),
                selection_reason=reason,
                resolved_window=window,
            )
        if len(members) == 1:
            return result[members[0]]
        fields = {}
        for member, evidence in result.items():
            for key, value in evidence.items():
                fields.setdefault(key, {})[member] = value
        return fields

    @staticmethod
    def _requested_line(row, t):
        """What was asked for this turn (an assignment's own model and effort when it set them)."""
        req = (t.get("settings") or {}).get("requested")
        if isinstance(req, dict) and len(req) == 1 and isinstance(next(iter(req.values())), dict):
            req = next(iter(req.values()))
        if t.get("parts") and row.get("helper_settings"):
            helpers = list(t["parts"])
            lines = {
                AgentTeam._requested_line(
                    row,
                    {"assignment": h, "settings": {"requested": (req or {}).get(h, req) or helper_settings(row, h)}},
                )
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
            return _member_status(info)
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
                    # Each member's own one-line confirmation (bridge_capabilities.settings_paths.wait).
                    info = ((turn.get("settings") or {}).get("confirmed") or {}).get(name)
                    if info and (line := _compact_one(info)):
                        states[name]["confirmed"] = line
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
            if state["status"] in ACTIVE or (member["status"] == "no_success" and state.get("turn", number) != number):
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
                if status == "no_success" and t.get("turn") and not t.get("member_turns"):
                    available = cls._member_numbers(row, n)
                    if available and t["turn"] not in available:
                        rows.append(
                            dict(
                                name=n,
                                status="not_in_this_turn",
                                turn=available[-1],
                                note=f"Not in this turn. Call worker_result for {n!r} on turn {available[-1]}.",
                            )
                        )
                        continue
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
                    **(
                        {"error": _member_error_text(c)} if code in ("input_upload_failed", "model_unavailable") else {}
                    ),
                    **({"confirmed": _compact_one(c)} if c else {}),
                    **{
                        k: c[k]
                        for k in (
                            "duration_ms",
                            "queued_ms",
                            "member_ready_ms",
                            "batch_collection_ms",
                            "completed_at",
                            "timing",
                            "recovered",
                            "usage_unknown",
                            "measurement_note",
                        )
                        if k in c
                    },
                    **{
                        k: c["diagnostics"][k]
                        for k in (
                            "requested_timeout_ms",
                            "timeout_overrun_ms",
                            "staging_ms",
                            "turn_deadline",
                            "inputs_used",
                            "input_note",
                            "input_commit",
                        )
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
        if "expected_sha256" in args:
            checks = args["expected_sha256"]
            if (
                not extract
                or not checks
                or any(
                    not path or not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{64}", value)
                    for path, value in checks.items()
                )
            ):
                raise ValidationError("Use extract_files=true and map each expected_sha256 path to 64 hex digits.")
        if args.get("require_fresh") and not (extract or args.get("export_artifacts")):
            raise ValidationError("Use require_fresh with extract_files or export_artifacts.")
        if args.get("require_fresh") and save:
            raise ValidationError("Raw save_to has no file freshness evidence. Use a separate call.")
        if (
            "inline_artifacts" in args
            and not args.get("export_artifacts")
            and not (extract and args["inline_artifacts"] is False)
        ):
            raise ValidationError("inline_artifacts needs an export. Call worker_result with export_artifacts=true.")
        if args.get("export_artifacts"):
            conflicts = [k for k in ("save_to", "extract_files", "offset", "limit") if args.get(k)]
            if conflicts:
                raise ValidationError(
                    f"export_artifacts conflicts with {', '.join(conflicts)}. "
                    "Call worker_result again without those options."
                )
            if dest and dest != ".":
                check_relative(dest)
            roots = self._file_roots(args, ctx)
            if not roots:
                raise BridgeError("Artifact export requires a result root.", code="file_output_disabled")
            return roots
        if args.get("strip_prefix") is not None:
            if not extract:
                raise ValidationError("Call worker_result with extract_files or export_artifacts to strip a prefix.")
            check_relative(args["strip_prefix"].rstrip("/"))
        if args.get("expected_files") is not None and not extract:
            raise ValidationError(
                "expected_files needs a file operation. Call worker_result with extract_files or export_artifacts."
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
                    "overwrite needs a target. Call worker_result with save_to, extract_files or export_artifacts."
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

    def _reload(self, path, generation):
        if not path.exists():
            raise ValidationError(
                "The requested generation ended.",
                code="closed_generation",
                details=decisions.guidance(dict(name="", ended=True)),
            )
        current = self._load(path)
        self._check_generation(current, {"expected_generation_id": generation})
        return current

    @staticmethod
    def _check_generation(row, args):
        if args.get("expected_generation_id", row["id"]) != row["id"]:
            raise ValidationError(
                spec_mod.error_text("generation_mismatch"),
                code="generation_mismatch",
                details=decisions.guidance(dict(name="", ended=True)),
            )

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
        if "member_turn" in args:
            index = args["member_turn"]
            if not helper or number is not None or args.get("snapshot"):
                raise ValidationError("Use member_turn with one assignment name instead of turn or snapshot.")
            sequence = AgentTeam._member_sequence(row, helper)
            if type(index) is not int or not 1 <= index <= len(sequence):
                raise ValidationError(
                    "Choose a member_turn within this assignment's history.", details={"available_turns": sequence}
                )
            number = sequence[index - 1]
        expected = args.get("expected_completion_id")
        if "expected_completion_id" in args and not expected:
            raise ValidationError(spec_mod.error_text("completion_mismatch"), code="completion_mismatch")
        if args.get("last_successful") and (number or expected or args.get("last_completed")):
            raise ValidationError("Conflicting selectors. Call worker_result with last_successful alone.")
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

    def _capture_outputs(self, row, helper, session, outcome):
        self._transfer(row, row["turn"], helper, lambda: session, outcome)

    def _capture_after_failure(self, row, member, exc, batch):
        """Check admission before releasing the workspace, even if the answer reader failed."""
        number = row["turn"]
        with self.lock:
            current = self._load(self._path(row["name"]))
            if current["id"] != row["id"] or current["owner"] != self.session:
                return True
            evidence = current.get("submissions", {}).get(str(number), {}).get(member, {})
        if not evidence or evidence.get("state") in ("prepared", "rejected"):
            return False
        settings = getattr(exc, "settings", None) or {}
        info = settings.setdefault("confirmed", {}).setdefault(member, {})
        info.setdefault("status", "failed")
        turn = dict(turn=number, status="failed", settings=settings, submission_evidence={member: evidence})
        if rescue.model_never_ran(turn, member):
            with self.lock:
                current = self._reload(self._path(row["name"]), row["id"])
                plan = current.get("captures", {}).get(str(number), {}).get(member)
                if plan and not plan.get("items") and not self._collecting(current, plan):
                    # Preserve the declaration and refusal receipt, but no output came due.
                    evidence = current["submissions"][str(number)][member]
                    evidence["outputs_not_due"] = list(plan["paths"])
                    del current["captures"][str(number)][member]
                    self._save(current)
                    return False
            return True
        self._repair_outputs(current, turn, member)
        return not batch or not info.get("artifacts") or bool(info.get("missing_outputs"))

    def _collecting(self, row, state):
        return state.get("active") and not self._absent({"owner": state.get("collector", row["owner"])})

    def _has_collectors(self, row):
        return any(key[0] == row["id"] for key in self._capturing.copy()) or any(
            self._collecting(row, state) for plans in row.get("captures", {}).values() for state in plans.values()
        )

    def _transfer(self, row, number, helper, session, outcome, *, terminal="completed"):
        """Serialize checkpoints across same-principal readers. Never hold team.lock over a remote read."""
        name, key = row["name"], str(number)
        job = (row["id"], number, helper)
        binding = (row.get("workers") or {}).get(helper)

        def owned():
            path = self._path(name)
            if not path.exists():
                raise CancelledError
            current = self._load(path)
            if current["id"] != row["id"] or current["status"] == "archiving":
                raise CancelledError
            if (
                current["owner"] != row["owner"]
                or current.get("yielding")
                or current.get("discard_outputs")
                or current.get("abandoned_outputs")
                or (binding and (current.get("workers") or {}).get(helper) != binding)
            ):
                raise BridgeError("The worker changed during capture. Call worker_list.", code="not_owner")
            return current

        def save_checkpoint(current):
            if current["owner"] == self.session:
                self._save(current)
            else:
                # A peer can checkpoint bytes, but cannot renew the owner's heartbeat.
                _atomic_write_json(self._path(name), current)
                self._changes.wake()

        def publish(state):
            if not state["active"] and "text" not in outcome:
                fingerprint = _digest([state["paths"], sorted(state.get("items", {}))])
                repeats = state.get("stalled_attempts", 0) if state.get("last_attempt") == fingerprint else 0
                state.update(last_attempt=fingerprint, stalled_attempts=repeats + 1)

            def commit():
                current = owned()
                current["captures"][key][helper] = state
                if state["active"]:
                    live = current.get("assignment_status", {}).get(helper)
                    if live and live["status"] in ACTIVE:
                        live.update(phase="capture", stage="capture")
                    stream = self._activity.setdefault(name, LiveActivity(self._changes))
                    stream.add(helper, "phase", f"capture {state['files_done']}/{len(state['paths'])}")
                save_checkpoint(current)

            self._persist((name, number), commit)
            if state["active"] and state["workspace_reachable"] is not None and stop.is_set():
                raise CancelledError

        with self.lock:
            if self.closed:
                raise CancelledError
            current = owned()
            state = current["captures"][key][helper]
            if current["id"] in self._discard_closes:
                return
            if job in self._capturing or self._collecting(current, state):
                return
            if "text" not in outcome and len(self.artifacts.verified(row["id"], number, state)) == len(state["paths"]):
                self._sync_outputs(outcome, state)
                return
            if not self.lease.is_locked:
                self.lease.acquire(timeout=0)
            state.pop("finished_at", None)
            state.update(
                active=True,
                collector=self.session,
                recollecting="text" not in outcome or row["owner"] != self.session,
                remote_status=terminal,
                files_terminal=terminal,
                last_remote_observation=_utc_now_iso(),
            )
            save_checkpoint(current)
            with self._drained:
                self._capturing[job] = stop = threading.Event()
        try:
            if "text" in outcome:
                state["answer"] = outcome["text"]
                state["images"] = [item for item in outcome.get("artifacts", []) if item.get("generated")]

            def protected_session():
                if stop.is_set():
                    raise CancelledError
                worker = session()
                worker.pool.pending_outputs.add(worker.key)
                return worker

            saved, missing = self.artifacts.capture(
                dict(current, turn=number), helper, protected_session, state, publish
            )
            if not missing and self._pool:
                self._pool.pending_outputs.discard(worker_key(row, helper))
            extra = [item for item in outcome.get("artifacts", []) if item["path"] not in state["paths"]]
            outcome["artifacts"] = saved + extra
            outcome.pop("missing_outputs", None)
            if missing:
                outcome["missing_outputs"] = missing
        finally:
            with self._drained:
                self._capturing.pop(job, None)
                self._drained.notify_all()

    def _repair_outputs(self, row, turn, helper=None, *, recheck=True):
        if row.get("yielding") or row.get("discard_outputs") or row.get("abandoned_outputs"):
            # _transfer refuses these workers. What was saved stays readable.
            return
        number = turn["turn"]
        states = row.get("captures", {}).get(str(number), {})
        for member, state in states.items():
            if state.get("retired") or member in row.get("released_names", ()):
                continue
            if row.get("held_workspace", {}).get("name") == member and row.get("inflight"):
                continue
            if helper and helper != member:
                continue
            info = ((turn.get("settings") or {}).get("confirmed") or {}).get(member) or {}
            if not self._declared_turn(turn, member, info) or self._collecting(row, state):
                continue
            saved = self.artifacts.verified(row["id"], number, state)
            missing = [p for p in state["paths"] if p not in saved]
            if (
                saved
                and missing
                and not recheck
                and all(state.get("attempts", {}).get(p, {}).get("cause") == "missing_in_workspace" for p in missing)
            ):
                continue
            if not missing or len(self.artifacts.unpinned_history(row, number, member, state, missing)) == len(missing):
                continue
            binding = (row.get("workers") or {}).get(member)
            if binding is None:
                continue
            terminal = self._file_terminal(turn, member, info, state)
            if not terminal:
                continue

            def session(member=member, binding=binding):
                thread = turn.get("submission_evidence", {}).get(member, {}).get("thread_id")
                if thread and binding.get("thread_hash", short_hash(thread, 32)) != short_hash(thread, 32):
                    raise BridgeError("The worker changed after admission. Call worker_list.", code="worker_lost")
                pool = self._worker_pool(self.clients())
                return pool.capture_session(worker_key(row, member), binding)

            self._transfer(row, number, member, session, info, terminal=terminal)

    @staticmethod
    def _declared_turn(turn, member, info):
        evidence = turn.get("submission_evidence", {}).get(member, {})
        return (
            info.get("status", turn["status"]) not in ACTIVE
            and (info.get("error_code") or turn.get("error_code")) != "not_submitted"
            and not rescue.rejected(turn, member)
            and not rescue.model_never_ran(turn, member)
            and evidence.get("state") not in ("prepared", "rejected")
            and turn.get("follow_up") != "dropped"
        )

    def _file_terminal(self, turn, member, info, state):
        """Answer verification can fail after a terminal event. Inspect only the pinned status."""
        if state.get("files_terminal"):
            return state["files_terminal"]
        status = info.get("status", turn["status"])
        if status in ("completed", "needs_input") or info.get("remote_status") == "completed":
            return "completed"
        if info.get("recovered") and status in ("failed", "cancelled"):
            return status
        evidence = turn.get("submission_evidence", {}).get(member, {})
        thread = evidence.get("thread_id")
        if thread and (evidence.get("turn_id") or evidence.get("client_message_id")):
            from .replay import lookup

            try:
                observed = lookup(self.clients().asb, thread, dict(evidence, thread_hash=short_hash(thread, 32)))
            except (BridgeError, OSError):
                return None
            if observed.outcome == "admitted" and observed.status in ("completed", "interrupted", "failed"):
                return observed.status
        return None

    def _restore_manifest(self, row, number, helper, expected):
        """Accept a lost manifest only when the caller proves the complete original declaration."""
        from .input_files import prepare_inputs

        states = row.get("captures", {}).get(str(number), {})
        for member, plan in states.items():
            if (helper and helper != member) or plan["paths"] or plan.get("manifest_hash") != _digest(expected):
                continue
            paths = list(prepare_inputs([], True, expected).outputs)
            with self.lock:
                current = self._reload(self._path(row["name"]), row["id"])
                current_plan = current["captures"][str(number)][member]
                if current["owner"] != row["owner"] or current_plan != plan:
                    raise BridgeError("The manifest changed. Call worker_result again.", code="busy")
                current_plan["paths"] = paths
                if current["owner"] == self.session:
                    self._save(current)
                else:
                    _atomic_write_json(self._path(current["name"]), current)
                    self._changes.wake()
                plan["paths"] = paths

    def _recollect(self, row, number=None, helper=None, *, recheck=True):
        if not row.get("captures"):
            return row
        for turn in row["turns"]:
            if number is not None and turn["turn"] != number:
                continue
            self._repair_outputs(row, turn, helper, recheck=recheck)
        with self.lock:
            current = self._reload(self._path(row["name"]), row["id"])
            if recheck and number is not None and current["owner"] == self.session:
                # Missing bindings may prevent even starting a transfer. A consumed strict
                # recheck is not evidence that a path was probed or found absent.
                changed = False
                original = next((t for t in current["turns"] if t["turn"] == number), {})
                for h, plan in current.get("captures", {}).get(str(number), {}).items():
                    if rescue.rejected(original, h) or (helper and h != helper) or self._collecting(current, plan):
                        continue
                    saved = self.artifacts.verified(current["id"], number, plan)
                    if any(p not in saved for p in plan["paths"]) and not plan.get("rechecked"):
                        plan["rechecked"] = changed = True
                if changed:
                    self._save(current)
            return current

    @staticmethod
    def _release_unsent(row, record):
        number = record["turn"]
        record["retry_spawn"] = number == 1 and row["helpers"] != [row["name"]]
        origin = row.get("original_calls", {}).get(str(number), {})
        if origin.get("tool") == "send" and (target := origin.get("arguments", {}).get("name")):
            record["retry_target"] = target
        evidence = next(iter(record["submission_evidence"].values()))
        reserved = evidence.get("request_key")
        if reserved and reserved in row["requests"]:
            receipt = row.get("send_receipts", {}).pop(reserved, {})
            row["requests"].remove(reserved)
            record.update(request_key_reusable=True, retry_target=receipt.get("name", row["name"]))
            if number == 1 or receipt.get("retry_spawn"):
                row["retry_spawn"] = reserved
                record["retry_spawn"] = True

    def _recover_member(self, row, number, member, evidence):
        """Read only the pinned turn. A missing history entry never proves non-submission."""
        thread, remote = evidence.get("thread_id"), evidence.get("turn_id")
        state = row.get("captures", {}).get(str(number), {}).get(member, {})
        # Legacy answer checkpoints preceded image discovery. Replay only the pinned history.
        if (
            "answer" in state
            and "images" in state
            and all(self.artifacts.available(row["id"], number, item) for item in state["images"])
        ):
            return state["answer"], dict(
                status="needs_input" if _expects_question(dict(row, turn=number), member, {}) else "completed",
                recovered=True,
                artifacts=[*state.get("items", {}).values(), *state["images"]],
                diagnostics=dict(submission="admitted", remote_turn_created=True),
            )
        if (
            thread
            and not remote
            and evidence.get("client_message_id")
            and evidence.get("state") not in ("prepared", "rejected")
        ):
            from .replay import lookup

            match = lookup(
                self.clients().asb, thread, dict(evidence, phase="dispatching", thread_hash=short_hash(thread, 32))
            )
            if match.outcome == "admitted" and match.turn_id:
                remote = match.turn_id
                evidence.update(state="admitted", turn_id=remote)
            elif match.outcome == "not_admitted":
                evidence["state"] = "rejected"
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
        deadline = evidence.setdefault(
            "deadline_s",
            row.get("turn_started_s", time.time()) + (evidence.get("timeout_s") or row.get("timeout") or 60),
        )
        if thread and remote:
            from .result_recovery import GeneratedImages

            images = GeneratedImages(self.artifacts.scope(row["id"], number, member))
            try:
                found = self.clients().asb._try_recover_completed_turn(
                    thread, remote, images=images, propagate_error=True, verify_history=True
                )
                if found:
                    status, text, duration, error = found
                    if status == "failed":
                        from .asb import _policy_refusal

                        if refusal := _policy_refusal(error):
                            raise refusal
                    info = {"status": status, "diagnostics": {"submission": "admitted", "remote_turn_created": True}}
                    if status == "running":
                        if time.time() < deadline:
                            return "", info
                        return "", dict(info, status="interrupted", error_code="interrupted", unresolved=True)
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
            except PolicyRefusal:
                raise
            except Exception as exc:
                if not evidence.get("state") and isinstance(exc, BridgeError) and exc.code == "stream_lost":
                    # Preserve the 0.1.4 failure contract for legacy Codex records.
                    return "", dict(status="failed", error_code="stream_lost", diagnostics={"submission": "unknown"})
                # Allow two pinned rechecks after a transient history failure.
        evidence["lookup_failures"] = evidence.get("lookup_failures", 0) + 1
        return "", dict(
            unresolved=(
                not (thread and (remote or evidence.get("client_message_id")))
                or time.time() >= deadline
                or evidence["lookup_failures"] >= 3
            ),
            status="interrupted",
            error_code="interrupted",
            diagnostics=dict(submission="unknown", remote_turn_created=None, retry_safe=False),
        )

    def _recover_turn(self, row, number, previous, targets):
        """Merge independently verified members with durable partial answers in original roster order."""
        key = str(number)
        evidence = {h: dict(entry) for h, entry in row.get("submissions", {}).get(key, {}).items()}
        for h, entry in previous.get("submission_evidence", {}).items():
            stored = evidence.get(h, {})
            if any(stored.get(k) and entry.get(k) and stored[k] != entry[k] for k in ("thread_id", "turn_id")):
                stored = {}
            evidence[h] = {**stored, **{k: v for k, v in entry.items() if v is not None or k not in stored}}
            if stored.get("confirmed"):
                evidence[h]["confirmed"] = {**stored["confirmed"], **entry.get("confirmed", {})}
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
                try:
                    parts[h], confirmed[h] = self._recover_member(row, number, h, evidence.get(h, {}))
                except PolicyRefusal as exc:
                    parts[h] = ""
                    confirmed[h] = dict(
                        status="failed",
                        error_code=exc.code,
                        policy_error=str(exc),
                        recovered=True,
                        diagnostics=dict(retry_safe=False, retryable=False),
                    )
                if confirmed[h].get("recovered") or evidence.get(h, {}).get("confirmed"):
                    for field in (
                        "model",
                        "effort",
                        "effort_evidence",
                        "context_window",
                        "usage",
                        "observed_usage",
                        "run_ms",
                    ):
                        if known.get(h, {}).get(field) is not None:
                            confirmed[h][field] = known[h][field]
                    confirmed[h].update(evidence.get(h, {}).get("confirmed", {}))
                    info = confirmed[h]
                    info.setdefault("instructions", "unverified")
                    if info["status"] == "cancelled" and evidence.get(h, {}).get("cancel_requested"):
                        info["outcome"] = spec_mod.CANCELLED_BY_REQUEST
                    if not info.pop("meter_complete", False) and (
                        sample := info.get("observed_usage") or info.get("usage")
                    ):
                        info["usage"] = dict(sample, usage_partial=True)
                    if not info.get("usage"):
                        info.update(usage_unknown=True, measurement_note=RECOVERY_NOTE)
                    if evidence.get(h, {}).get("admitted_at"):
                        info["admitted_at"] = evidence[h]["admitted_at"]
                    info["missing_evidence"] = [
                        field
                        for field in ("model", "effort", "context_window", "usage", "admitted_at", "run_ms")
                        if info.get(field) is None
                    ]
            if clock := _model_clock(evidence.get(h, {})):
                confirmed[h].setdefault("diagnostics", {}).update(clock)
            if confirmed[h].get("recovered") or evidence.get(h, {}).get("confirmed"):
                from .worker_plane import settings_mismatch

                requested = old.get("requested") or {}
                requested = requested.get(h) or (requested if "model" in requested else None)
                if not requested:
                    requested = helper_settings({"model": None, "effort": None, **row}, h)
                if mismatch := settings_mismatch(requested, confirmed[h]):
                    confirmed[h]["settings_mismatch"] = mismatch
                    if "context_window" in mismatch:
                        confirmed[h]["context_window_mismatch"] = True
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
        if record.get("recovered") or any(i.get("usage") for i in confirmed.values()):
            record["usage"] = _batch_usage([info.get("usage") for info in confirmed.values()])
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
            if info.get("policy_error"):
                record["error"] = info["policy_error"]
            if info.get("duration_ms") is not None:
                record["duration_ms"] = info["duration_ms"]
        else:
            record.update(_batch_view(row, number, parts, settings))
        if all(i.get("outcome") == spec_mod.CANCELLED_BY_REQUEST for i in confirmed.values()):
            record["outcome"] = spec_mod.CANCELLED_BY_REQUEST
        if "running" in statuses:
            record.update(status="running", error=None, error_code=None)
        elif "interrupted" in statuses:
            safe = all(info.get("error_code") == "not_submitted" for info in confirmed.values())
            record["unresolved"] = any(info.get("unresolved") for info in confirmed.values())
            record.update(
                status="interrupted",
                error_code="not_submitted" if safe else "interrupted",
                error="The owner exited before submission. Repeat the original call."
                if safe
                else "The owner exited. Remote progress is unknown. Call worker_result with the pinned turn.",
            )
        elif record.get("error_code") and not record.get("error"):
            record["error"] = spec_mod.error_text(record["error_code"])
        return record

    def _recover_snapshot(self, row):
        from copy import deepcopy

        row = dict(row, submissions=deepcopy(row.get("submissions", {})))
        partial = row.get("partial_batch") or {}
        records = {}
        if row["status"] in ACTIVE:
            for key, targets in (row.get("inflight") or {str(row["turn"]): row.get("turn_helpers")}).items():
                number = int(key)
                # Earlier owners saved intent only on the queued replacement.
                for pending, meta in row.get("pending_queue", {}).items():
                    if int(pending) > number and meta.get("arguments", {}).get("interrupt"):
                        for member in row.get("pending_turns", {}).get(pending, []):
                            if entry := row.get("submissions", {}).get(key, {}).get(member):
                                entry["cancel_requested"] = True
                previous = row.get("recovering", {}).get(key) or (partial if partial.get("turn") == number else {})
                records[number] = self._recover_turn(row, number, previous, targets)
        for old in row["turns"]:
            if (
                old["status"] == "interrupted"
                and old.get("error_code") != "not_submitted"
                and not old.get("unresolved")
            ):
                records[old["turn"]] = self._recover_turn(row, old["turn"], old, old.get("helpers"))
        return records

    def _store_recovery(self, row, record, *, poll_in=1):
        number = record["turn"]
        key = str(number)
        if record["status"] != "running" and key in row.get("captures", {}):
            record.setdefault("capture_committed_at", _utc_now_iso())
        prior = next((t for t in row["turns"] if t["turn"] == number), None)
        if prior:
            row["turns"].remove(prior)
        if record.get("recovered") and record["status"] not in ("running", "interrupted"):
            entry = next(iter(record.get("submission_evidence", {}).values()), {})
            if submission := entry.get("submission_id"):
                try:
                    bundle = self.clients()
                    usage = record.get("usage") or {}
                    bundle.ledger.record_turn(
                        client_home=self.root.parent.parent,
                        profile=bundle.profile_name,
                        plane="dot_worker" if row.get("backend") == "dots" else "subagent",
                        submission_id=submission,
                        model=row.get("model"),
                        status=record["status"],
                        error_code=record.get("error_code"),
                        member_usage=list(((record.get("settings") or {}).get("confirmed") or {}).values()),
                        usage=usage,
                        model_calls=usage.get("model_calls"),
                    )
                except Exception:
                    record["measurement_note"] = "The bridge could not reconcile the recovered usage ledger."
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
            delivery_files.inspect_completed(record, row["name"])
            row["turns"].append(record)
            row["turns"].sort(key=lambda t: t["turn"])
            if record.get("error_code") == "not_submitted":
                self._release_unsent(row, record)
        for h, info in record["settings"]["confirmed"].items():
            if plan := row.get("captures", {}).get(key, {}).get(h):
                if info.get("status") == "running":
                    plan.update(
                        remote_status="running",
                        last_remote_observation=_utc_now_iso(),
                        next_poll_at=datetime.fromtimestamp(time.time() + poll_in, UTC).isoformat(),
                        workspace_reachable=None,
                    )
                elif info.get("status") in ("completed", "needs_input"):
                    plan.pop("answer", None)
                    self._sync_outputs(info, plan)
            state = row.get("assignment_status", {}).get(h)
            if state and (state["status"] in ACTIVE or state.get("turn", number) == number):
                state.pop("stage", None)
                state.update(
                    status=info["status"],
                    phase="recovering" if info["status"] == "running" else info["status"],
                )
        if row.get("inflight"):
            row["exec_ready"] = False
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

        if self.closed:
            return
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
                if stop.is_set() or self.closed or not self._path(name).exists():
                    return
                current = self._load(self._path(name))
                if current["id"] == row["id"] and current["owner"] == self.session:
                    self._store_recovery(current, latest, poll_in=min(5, interval * 2))
                    self._save(current)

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
                        if stop.is_set() or self.closed:
                            break
                        if updated["status"] != "running":
                            self._repair_outputs(row, updated)
                        if updated != latest or row.get("captures", {}).get(str(number)):
                            latest = updated
                            self._persist(job, commit)
                            if latest["status"] != "running":
                                break
                        interval = min(5, interval * 2)
            except CancelledError:
                pass
            except BridgeError as exc:
                if exc.code != "registry_unavailable":
                    raise
            finally:
                if self.jobs.get(job, (None,))[0] is stop:
                    self.jobs.pop(job, None)
                    self.job_workers.pop(job, None)

        thread = threading.Thread(target=observe, name="recover-" + name, daemon=True)
        thread.generation_id = row["id"]
        self.jobs[job] = (stop, thread, targets)
        self.job_workers[job] = len(targets)
        thread.start()

    def _result_snapshot(self, name, helper, args):
        """Recheck a pinned interrupted result outside the team lock, then merge into the same generation."""
        path = self._path(name)
        with self.lock:
            if not path.exists():
                raise self._unknown(name, pinned="expected_generation_id" in args)
            row = self._load(path)
            self._check_generation(row, args)
            if self._adoption_pending(row) or self._has_collectors(row):
                return row, self._queued_targets(row)
            requested = self._result_number(row, helper, args)
            if args.get("save_to") or args.get("extract_files") or args.get("export_artifacts"):
                self._check_publication(row, helper, args)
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
            if (
                not old
                or old["status"] != "interrupted"
                or old.get("error_code") == "not_submitted"
                or old.get("unresolved")
            ):
                return row, self._queued_targets(row)
        record = self._recover_turn(row, old["turn"], old, old.get("helpers"))
        with self.lock:
            current = self._reload(path, row["id"])
            if (
                not self.closed
                and current["owner"] == row["owner"]
                and old in current["turns"]
                and record != old
                and (record["status"] != "running" or current["owner"] == self.session)
            ):
                self._store_recovery(current, record)
                self._save(current)
                if record["status"] == "running":
                    self._follow_recovery(current, record)
            return current, self._queued_targets(current)

    def _live_snapshot(self, name, helper, args):
        """Read only declared paths. An observation never substitutes for a terminal checkpoint."""
        from .result_files import capture_outputs, client_files

        if not args.get("turn") or set(args) - {"name", "turn", "snapshot", "expected_generation_id"}:
            raise ValidationError("Call worker_result with name, turn and snapshot=true only.")
        number = args["turn"]
        key = str(number)
        member = helper or name
        with self.lock:
            if not self._path(name).exists():
                raise self._unknown(name, pinned="expected_generation_id" in args)
            row = self._load(self._path(name))
            self._check_generation(row, args)
            if self._path(name) in self._rescues and self._adoption_pending(row):
                return dict(
                    self._recovery_controls(row),
                    generation_id=row["id"],
                    name=member,
                    turn=number,
                    available=False,
                    error_code="recovering",
                )
            if row["owner"] != self.session:
                raise self._not_owner(row)
            paths = row.get("captures", {}).get(key, {}).get(member, {}).get("paths")
            if member not in row.get("inflight", {}).get(key, []):
                ended = self._member_answer if helper else lambda t, _: t
                for t in row["turns"]:
                    if t["turn"] == number and (not helper or self._includes(row, t, helper)):
                        # A poller that watched the running turn gets its end, not an argument error.
                        page = self._page(row, ended(t, helper), full_settings=False)
                        return dict(page, name=member, snapshot=False)
            if not paths or member not in row.get("inflight", {}).get(key, []):
                raise ValidationError(
                    "No active output declaration matches. Call worker_result for the assignment and its running turn."
                )
            binding = row.get("workers", {}).get(member)
            evidence = row.get("submissions", {}).get(key) or (
                row.get("recovering", {}).get(key, {}).get("submission_evidence", {})
            )
            if not binding or not evidence.get(member, {}).get("turn_id") or row.get("inputs_ready") is False:
                # The previous turn may still own the paths while this one queues or stages inputs.
                return dict(
                    name=member,
                    turn=number,
                    generation_id=row["id"],
                    status="queued" if row["status"] == "queued" else "running",
                    phase=row["phase"],
                    available=False,
                    snapshot=False,
                    **self._guidance(row, helper),
                )
        try:
            session = self._worker_pool(self.clients()).capture_session(worker_key(row, member), binding)
            missing = []
            captured = capture_outputs(session, paths, missing=missing)
            files = client_files(captured)
        except (BridgeError, OSError) as exc:
            raise BridgeError(
                "The bridge could not verify a live snapshot within the inline limit. Call worker_wait for collection.",
                code="result_file_refused",
                details=self._guidance(row, helper),
            ) from exc
        with self.lock:
            current = self._reload(self._path(name), row["id"])
            if (
                member not in current.get("inflight", {}).get(key, [])
                or current.get("workers", {}).get(member) != binding
                or current["owner"] != self.session
            ):
                raise BridgeError(
                    "The turn changed during the snapshot. Call worker_result with the pinned turn.",
                    code="busy",
                    details=self._guidance(current, helper),
                )
        return dict(
            name=member,
            turn=number,
            generation_id=row["id"],
            status="running",
            phase="snapshot",
            snapshot=True,
            available=not missing,
            consistency="per_file",
            observed_at=_utc_now_iso(),
            files=files,
            missing_outputs=missing,
            partial=bool(missing),
            **self._guidance(row, helper),
        )

    def _check_publication(self, row, helper, args, out=None):
        """Only pins or explicit history can bypass a pending or dropped follow-up.

        Unverified outputs require partial consent and cannot satisfy a strict manifest.
        Apply the same rule before selection and again inside the destination lock.
        """
        from .result_files import ResultFileError

        if not any(args.get(k) for k in ("turn", "expected_completion_id", "last_completed", "last_successful")):
            if drop := _dropped_advice(row, helper):
                raise ResultFileError(
                    drop["error"],
                    details=dict(drop, written=[], dropped_turns=row.get("dropped_turns", []), **self._guidance(row)),
                )
            if out is not None and self._active_turns(row, helper, self._queued_targets(row)):
                hint = "Call worker_wait before publishing this result."
                raise ResultFileError(
                    "Newer work is pending. " + hint,
                    details=dict(
                        status="running",
                        written=[],
                        **self._guidance(row),
                    ),
                )
        if out is None:
            return
        if (
            args.get("export_artifacts")
            and not out.get("outputs_incomplete")
            and out["status"] not in ("completed", "needs_input")
            and not (
                args.get("allow_partial")
                and out.get("terminal_state") != "not_submitted"
                and ("failed_members" in out or out.get("files_status") == "complete")
            )
        ):
            guidance = self._guidance(row)
            reason = (
                "This turn was never submitted."
                if out.get("terminal_state") == "not_submitted"
                else "The worker did not complete the selected answer."
            )
            raise ResultFileError(
                reason + " " + guidance["suggested_action"],
                details=dict(
                    status=out["status"],
                    written=[],
                    answer_status=out.get("answer_status"),
                    files_status=out.get("files_status"),
                    answer_error_code=out.get("answer_error_code"),
                    **guidance,
                ),
            )
        if out.get("outputs_incomplete") and (
            not args.get("allow_partial")
            or (args.get("expected_files") and not (out.get("files_incomplete") and args.get("extract_files")))
            or (args.get("export_artifacts") and not out.get("artifacts"))
        ):
            fields = (
                "status",
                "phase",
                "outputs_incomplete",
                "files_incomplete",
                "repair_call",
                "available",
                "missing_outputs",
                "capture",
                "next_call",
                "suggested_action",
                "retryable",
                "retry_safe",
                "error_code",
            )
            fields += ("answer_status", "answer_error_code", "files_status", "never_captured", "damaged_outputs")
            fields += ("owner_lost",)
            details = {k: out[k] for k in fields if k in out}
            message = out["error"]
            if out.get("repair_call"):
                details.update(
                    next_call=out["repair_call"], suggested_action="Request complete blocks with repair_call."
                )
            if out.get("recovered_paths"):
                details["recovered_paths"] = out["recovered_paths"]
            if args.get("expected_files"):
                message = "The export cannot satisfy expected_files. " + message
            raise ResultFileError(message, details=dict(details, written=[]))

    def _export_plan(self, row, turn, args, page):
        from .result_files import TurnArtifacts

        delivery_files.check_fresh(page, args, row=row, turn=turn)
        self._check_publication(row, turn.get("assignment"), args, page)
        for item in page.get("artifacts", ()):
            if delivery_files.strict(row, turn, item["assignment"], args):
                delivery_files.check_source(row, turn, item["assignment"], item["path"], item["sha256"], artifact=True)
        return TurnArtifacts.export_plan(
            page,
            strip_prefix=(args.get("strip_prefix") or "").rstrip("/") or None,
            expected_files=args.get("expected_files"),
        )

    @classmethod
    def _active_turns(cls, row, helper, queued):
        active = [
            int(n)
            for n, targets in row.get("inflight", {}).items()
            if (waiting := cls._waiting(row, n, targets)) and (not helper or helper in waiting)
        ]
        active.extend(n for n, targets in queued.items() if not helper or helper in targets)
        return active

    @classmethod
    def _publication_evidence(cls, row, helper, number):
        """Compare only records that can affect this selector while it waits for the lock."""
        turns = {}
        for item in [*row["turns"], row.get("partial_batch")]:
            if not item or (number and number != item["turn"]):
                continue
            if helper and not cls._includes(row, item, helper):
                continue
            states = row.get("captures", {}).get(str(item["turn"]), {})
            turns[item["turn"]] = (item, states.get(helper) if helper else states)
        return turns

    @contextmanager
    def _publication(self, row, t, args, ctx, root, page):
        """Serialize publication by root. Release team.lock before staging file contents."""
        from .result_files import ResultFileError, ResultWriter

        destination = hashlib.sha256(os.fsencode(os.path.normcase(root))).hexdigest()
        if ctx.progress_token is not None:
            ctx.emit_progress(0, 1, f"Writing under {root}")
        try:
            with FileLock(str(self.root / f"export-{destination}.lock"), timeout=5):
                with self.lock:
                    path = self._path(row["name"])
                    current = self._reload(path, row["id"])
                    helper = t.get("assignment")
                    self._check_publication(current, helper, args, page)
                    number = self._result_number(current, helper, args)
                    before = self._publication_evidence(row, helper, number)
                    if before != self._publication_evidence(current, helper, number):
                        hint = "Call worker_result again to check the selected turns."
                        raise ResultFileError(
                            "The result changed before publication. " + hint,
                            details=dict(
                                status="failed",
                                written=[],
                                **self._guidance(current),
                            ),
                        )
                if ctx.cancel_event.is_set():
                    raise CancelledError
                yield ResultWriter(root)
        except Timeout:
            hint = "Retry worker_result after the other publication finishes."
            raise BridgeError(
                "The result destination is busy. " + hint,
                code="busy",
                details=dict(
                    status="failed",
                    error_code="busy",
                    written=[],
                    suggested_action=hint,
                    next_call=None,
                    retry_safe=True,
                    retryable=True,
                ),
            ) from None
        except ResultFileError as exc:
            if exc.details.get("written"):
                hint = "Check the written paths before selecting a new destination."
                exc.details.update(result_root=str(root), suggested_action=hint, retry_safe=False, retryable=False)
                if t.get("member_turns"):
                    exc.details["member_turns"] = t["member_turns"]
                raise ResultFileError(f"The bridge could not finish publication. {hint}", details=exc.details) from exc
            raise
        except OSError as exc:
            raise ResultFileError(
                f"Write failed ({type(exc).__name__}). Check the destination before repeating worker_result."
            ) from exc

    def _result(self, name, helper, args, ctx):
        # Keep the same selection evidence when validation or publication refuses a write.
        selection = {}
        try:
            page = self._read_result(name, helper, args, ctx, selection)
        except BridgeError as exc:
            if "dropped_turns" in exc.details or (exc.code == "busy" and "written" in exc.details):
                return dict(exc.details, name=helper or name, code=exc.code, error=str(exc), **selection)
            if selection:
                exc.details.update(selection)
            raise
        page.update(selection)
        return page

    def _record_rescue(self, row, t, page):
        """Only a successful disk publication can authorize a subsequent named close."""
        with self.lock:
            current = self._reload(self._path(row["name"]), row["id"])
            if page.get("outputs_incomplete"):
                current["rescuing"] = True
            for item, receipt in zip(page["artifacts"], page["written"], strict=True):
                member = item["assignment"]
                number = t.get("member_turns", {}).get(member, t["turn"])
                records = current.setdefault("publication_paths", {}).setdefault(str(number), {}).setdefault(member, {})
                history = records.setdefault(item["path"], [])
                history[:] = [
                    entry
                    for entry in history
                    if (entry["root"], entry["path"]) != (page["result_root"], receipt["path"])
                ]
                history.append(dict(receipt, root=page["result_root"]))
                state = current.get("captures", {}).get(str(number), {}).get(member)
                if item.get("generated") or not state:
                    # Legacy artifact receipts can survive without a workspace capture plan.
                    turn = next(
                        (record for record in current["turns"] if record["turn"] == number),
                        current.get("partial_batch"),
                    )
                    if not turn or turn["turn"] != number:
                        raise BridgeError("The selected turn changed during publication.", code="busy")
                    field = "published_images" if item.get("generated") else "published_artifacts"
                    published = turn.setdefault(field, {}).setdefault(member, {})
                    published[item["path"]] = item["sha256"]
                elif item["path"] in state["paths"]:
                    state.setdefault("exported", {})[item["path"]] = item["sha256"]
            if current["owner"] == self.session:
                self._save(current)
            else:
                _atomic_write_json(self._path(row["name"]), current)
                self._changes.wake()
        return current

    def _read_result(self, name, helper, args, ctx, selection):
        if args.get("snapshot"):
            if "member_turn" in args:
                raise ValidationError("Use member_turn on a saved answer, without snapshot.")
            return self._live_snapshot(name, helper, args)
        roots = self._result_destinations(args, ctx)
        path = self._path(name)
        if args.get("all") and helper:
            raise ValidationError("Use the batch name for all=true.")
        row, queued = self._result_snapshot(name, helper, args)
        selection["generation_id"] = row["id"]
        if row.get("recovering") or self._adoption_pending(row):
            selection.update(generation_state="recovering", recovery_wait=self._recovery_controls(row)["next_call"])
        pinned = self._result_number(row, helper, args)
        if self._adoption_pending(row):
            progress = self._adoption_poll(row, member=helper, number=pinned)
            if self._path(name) in self._rescues:
                return dict(progress, written=[])
            if progress.get("transfer_state"):
                return progress
            if pinned:
                return dict(
                    name=helper or name,
                    turn=pinned,
                    status="recovering",
                    available=False,
                    error_code="history_temporarily_unavailable",
                    error=f"History for turn {pinned} is temporarily unavailable.",
                    written=[],
                    retry_after_s=2,
                ) | {k: v for k, v in progress.items() if k not in ("status", "available", "turn", "name")}
            return progress
        before = row
        if self._has_collectors(row):
            progress = self._capture_view(row, pinned, helper)
            if progress.get("phase") == "capture":
                if roots is not None:
                    progress.update(written=[], retry_advice="Collection is running. No files written.")
                return dict(progress, name=helper or name, generation_id=row["id"], turn=progress["capture"]["turn"])
        if (
            row.get("captures")
            and (not args.get("ack") or args.get("export_artifacts"))
            and not args.get("unpublished_only")
        ):
            selected = self._result_number(row, helper, args)
            if not selected and not args.get("last_successful") and (helper or row["helpers"] == [name]):
                selected = next(
                    (
                        turn["turn"]
                        for turn in reversed(row["turns"])
                        if turn.get("follow_up") != "dropped" and (not helper or self._includes(row, turn, helper))
                    ),
                    None,
                )
            if selected and args.get("export_artifacts") and args.get("expected_files"):
                self._restore_manifest(row, selected, helper, args["expected_files"])
            row = self._recollect(
                row, selected, helper, recheck=bool(args.get("export_artifacts") and not args.get("allow_partial"))
            )
            queued = self._queued_targets(row)
        successful = args.get("last_successful")
        historical = successful or args.get("last_completed")
        requested = self._result_number(row, helper, args)
        drop = _dropped_advice(row, helper) if not requested else {}
        default_summary = not requested and not historical and roots is None
        batch = helper is None and row["helpers"] != [name]
        sources = {}
        skipped = []
        if not requested and (batch or successful):
            sources = self._selected_turns(row, helper, args, skipped)
            if successful and sources and not batch:
                requested = next(iter(sources.values()))["turn"]
        with self.lock:
            active = self._active_turns(row, helper, queued)
            if (
                default_summary
                and active
                and (
                    str(max(active)) in row.get("captures", {})
                    or row.get("original_calls", {}).get(str(max(active)), {}).get("retry")
                    or any(
                        t["turn"] < max(active)
                        and (
                            t.get("error_code")
                            or any(
                                _member_error(c)
                                for h, c in ((t.get("settings") or {}).get("confirmed") or {}).items()
                                if not helper or h == helper
                            )
                        )
                        for t in row["turns"]
                    )
                )
            ):
                # An older completed file cannot stand in for a pending version at the same path.
                requested = max(active)
            exporting = roots is not None
            if successful:
                for number in sorted(set(active), reverse=True):
                    targets = queued.get(number, row.get("inflight", {}).get(str(number), ()))
                    for member in targets:
                        if helper and member != helper:
                            continue
                        if number > sources.get(member, {}).get("turn", 0):
                            entry = {"turn": number, "reason": "queued" if number in queued else "running"}
                            if batch:
                                entry["name"] = member
                            skipped.append(entry)
                skipped.sort(key=lambda item: item["turn"], reverse=True)
                numbers = {member: source["turn"] for member, source in sources.items()}
                selected = numbers if len(set(numbers.values())) > 1 else next(iter(numbers.values()), None)
                selection.update(selected_turn=selected, skipped_turns=skipped)
            if successful and not sources and not active:
                details = self._guidance(row)
                hint = details.get("suggested_action", "Review the selected turns.")
                if exporting:
                    raise BridgeError(
                        "No matching exportable answer. " + hint,
                        code="result_file_refused",
                        details=dict(details, status="failed", written=[]),
                    )
                return dict(
                    name=helper or name,
                    generation_id=row["id"],
                    status="failed",
                    error_code="worker_failed",
                    error="No matching completed answer. " + hint,
                    **({"batch": name} if helper else {}),
                    **({"assignments": [{"name": h, "status": "no_success"} for h in row["helpers"]]} if batch else {}),
                    **details,
                )
            finished = list(row["turns"])
            if helper and row.get("partial_batch"):
                finished.append(row["partial_batch"])
            if not requested and row.get("dropped_turns") and not sources:
                visible = [
                    item["turn"]
                    for item in finished
                    if item.get("follow_up") != "dropped" and (not helper or self._includes(row, item, helper))
                ]
                requested = max(visible if historical and visible else [*visible, *active], default=None)
            if active and (
                requested in active
                or (successful and not sources)
                or (exporting and not requested and not historical)
                or (
                    requested is None
                    and not (historical and sources)
                    and not any(not helper or self._includes(row, item, helper) for item in finished)
                )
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
                return {
                    "name": target,
                    **({"assignments": assignments} if assignments else {}),
                    **(self._send_identity(row, helper, number) if helper else {}),
                    "turn": number,
                    "generation_id": row["id"],
                    **(
                        {
                            "pending_turns": sorted(active),
                            "written": [],
                            "suggested_action": "No files written. Call worker_wait or pin a completed turn.",
                        }
                        if exporting
                        else {}
                    ),
                    **({"dropped_turns": row["dropped_turns"]} if row.get("dropped_turns") else {}),
                    "status": "queued"
                    if number in queued or (row["status"] == "queued" and row["turn"] == number)
                    else "running",
                    "phase": row["phase"],
                    **self._capture_view(row, number, helper),
                    **({"settings": subst} if (subst := self._substitution_receipt(row, number, helper)) else {}),
                    "retry_after_s": row.get("retry_after_s") or 2,
                    **self._guidance(row),
                    **_routing(row),
                    **(self._recovery_controls(row) if row.get("recovering") else {}),
                }
            if helper is not None:
                t = self._helper_turn(row, helper, requested)
            elif batch and sources:
                t = self._compose_batch(row, sources)
            elif batch and requested and (row.get("partial_batch") or {}).get("turn") == requested:
                published = row["partial_batch"]
                t = self._compose_batch(row, {h: published for h in published["parts"]})
            else:
                t = next(
                    (item for item in reversed(row["turns"]) if requested is None or item["turn"] == requested), None
                )
                if t is None:
                    known = [item["turn"] for item in row["turns"]]
                    raise ValidationError(
                        f"{name!r} has no turn {requested}. Its latest turn is {row['turn']}. "
                        f"Call worker_result with one of its turns {known}.",
                        details={"available_turns": known},
                    )
        if args.get("export_artifacts"):
            out = self._page(row, t, full_settings=False, verbose=args.get("verbose", False), ack=args.get("ack"))
            if out.get("phase") == "capture":
                return dict(out, written=[])
            ended = (
                t["status"] not in ("completed", "needs_input")
                and not out.get("outputs_incomplete")
                and out.get("terminal_state") != "not_submitted"
            )
            if (
                not out.get("assignments")
                and not out.get("artifacts")
                and (ended or rescue.rejected(t, helper or name))
            ):
                return dict(out, written=[], available=False)
            if out.get("outputs_incomplete") and (snapshot := out.get("capture")) and "assignment" in snapshot:
                old = before["captures"][str(snapshot["turn"])][snapshot["assignment"]]
                remaining = out["missing_outputs"] or ()
                recovered = [p for p in old["paths"] if p not in old.get("items", {}) and p not in remaining]
                if recovered:
                    out["recovered_paths"] = recovered
            if out.get("artifacts"):
                out["artifacts"] = [item for item in out["artifacts"] if not item.get("unavailable")]
                if args.get("unpublished_only") and t.get("member_turns"):
                    raise ValidationError("Select one member and turn for unpublished_only.")
            plan = self._export_plan(row, t, args, out)
            dest = args.get("dest")
            out["result_root"] = str(roots[0])
            if t.get("member_turns"):
                out["member_turns"] = t["member_turns"]
            with self._publication(row, t, args, ctx, roots[0], out) as writer:
                from .input_files import _read_local
                from .result_files import ResultFileError, check_relative

                remaining = []
                with self.lock:
                    publications = self._reload(path, row["id"]).get("publication_paths", {})
                records = {r["turn"]: r for r in row["turns"]}
                for rel, item in plan:
                    member = item["assignment"]
                    number = t.get("member_turns", {}).get(member, t["turn"])
                    source = records.get(number, t)
                    history = publications.get(str(number), {}).get(member, {}).get(item["path"], [])
                    requested_path = "/".join([dest, rel]) if dest and dest != "." else rel
                    candidates = [
                        entry
                        for entry in reversed(history)
                        if entry["root"] == str(roots[0]) and entry["sha256"] == item["sha256"]
                    ]
                    receipt = next(
                        (entry for entry in candidates if entry["path"] == requested_path),
                        candidates[0] if candidates and args.get("unpublished_only") else {},
                    )
                    if not history:
                        # Released records identify the bytes but do not store the destination.
                        state = row.get("captures", {}).get(str(source.get("turn")), {}).get(member, {})
                        if rescue.published(source, state, member, item):
                            receipt = dict(
                                root=str(roots[0]), path=requested_path, sha256=item["sha256"], bytes=item["bytes"]
                            )
                    if (
                        not args.get("overwrite")
                        and receipt.get("root") == str(roots[0])
                        and receipt.get("sha256") == item["sha256"]
                        and (args.get("unpublished_only") or requested_path == receipt["path"])
                    ):
                        try:
                            data = _read_local(writer.root, check_relative(receipt["path"]), writer.root.lstat())
                        except BridgeError:
                            data = None
                        if data is not None and hashlib.sha256(data).hexdigest() == item["sha256"]:
                            field = "already_published" if history else "verified_existing"
                            if not history:
                                out["original_destination"] = "unknown"
                            out.setdefault(field, []).append({k: receipt[k] for k in ("path", "bytes", "sha256")})
                            continue
                        if args.get("unpublished_only"):
                            raise ResultFileError(
                                "The earlier publication could not be verified.",
                                details=dict(previous_path=receipt["path"], written=[]),
                            )
                    remaining.append((rel, item))
                out["artifacts"] = [item for _, item in remaining]
                out["written"] = (
                    self.artifacts.export(
                        out,
                        writer,
                        None if dest == "." else dest,
                        args.get("overwrite", False),
                        plan=remaining,
                    )
                    if remaining
                    else []
                )
                if out["written"]:
                    row = self._record_rescue(row, t, out)
            if not args.get("verbose") and not args.get("ack"):
                out.pop("text")
                out.pop("capped_at", None)
                out.update(text_omitted=True, eof=True, next_offset=None)
        elif roots is not None:
            self._validate_page(t.get("text") or "", args.get("offset", 0), args.get("limit"))
            out = self._save_result(row, t, args, ctx, roots)
        else:
            out = self._page(
                row,
                t,
                args.get("offset", 0),
                args.get("limit"),
                verbose=args.get("verbose") is True,
                ack=args.get("ack"),
            )
        if default_summary:
            if active and out.get("assignments"):
                self._current_assignments(row, t["turn"], out["assignments"])
                out["status"] = "running"
            newer = any(n > t["turn"] for n in active)
            if newer or (active and out.get("assignments")):
                if out["status"] == "completed":
                    out["status"] = "queued" if max(active) in queued else "running"
                out.update(
                    pending_turns=sorted(active),
                    suggested_action="Call worker_wait for newer work. Use last_completed=true to read this turn."
                    if newer
                    else "A sibling turn is still running. Call worker_wait.",
                )
                if newer:
                    out["newer_pending"] = True
            elif out["status"] == "completed":
                out.update(drop)
        if helper is not None:
            out.update(name=helper, batch=row["name"], available_turns=self._member_numbers(row, helper))
        if successful:
            self._history_details(row, sources, out, args, skipped)
            if out.get("artifact_validation") in ("block_format", "signatures_only"):
                out.setdefault("manifest_checked", bool(args.get("expected_files")))
        if historical and drop and out["status"] in ("completed", "historical"):
            out.update(drop, status="historical")
        if historical and active and out["status"] in ("completed", "historical"):
            out.update(
                status="historical",
                pending_turns=sorted(set(active)),
                retry_safe=False,
                retryable=False,
                suggested_action="This result predates pending work. Call worker_wait before using it.",
            )
        multi = t.get("member_turns")
        if multi:
            out.pop("completion_id", None)
            out.pop("turn_id", None)
            out["member_turns"] = multi
        missing = [m for m in out.get("assignments", ()) if m["status"] in ("not_in_this_turn", "no_success")]
        if missing and out["status"] != "outputs_incomplete" and t.get("follow_up") != "dropped":
            out.update(
                status="partial_failure",
                error_code="partial_failure",
                partial=True,
                error="Some assignments are absent from this result.",
            )
        if multi:
            pages_by_member = {item["name"]: item for item in out["assignments"] if item.get("completion_id")}
            deliveries = [(source, [member], pages_by_member.get(member, {})) for member, source in sources.items()]
        else:
            deliveries = [(t, self._completion_targets(row, t), out)]
        collected = set()
        if args.get("ack"):
            # Rendering and exports run outside team.lock. Recheck the generation and
            # use the latest receipts before the conditional write.
            with self.lock:
                current = self._reload(path, row["id"])
                claim = "expected_completion_id" in args or bool(args.get("all"))
                pages = [(current, source, targets, page) for source, targets, page in deliveries]
                blockers = delivery_ledger.blockers(pages) if claim and args.get("all") else []
                if blockers:
                    out.update(claimed=False, blocking_member=blockers[0]["name"], claimed_by=blockers[0]["claimed_by"])
                    if len(blockers) == sum(len(targets) for _, _, targets, _ in pages):
                        collected = self._collect(pages, ctx, [], offset=args.get("offset", 0))
                else:
                    collected = self._collect(pages, ctx, [], claim=claim, offset=args.get("offset", 0))
                    if claim and multi:
                        out["claimed"] = bool(collected)
                out["acknowledged"] = bool(collected)
                row = current
                if out["acknowledged"]:
                    reads = rescue.file_reads(t, deliveries, out, args)
                    inspected = []
                    if args.get("verbose"):
                        inspected = [(source["turn"], h) for source, targets, _ in deliveries for h in targets]
                    if reads or inspected:
                        self._mark_answers(row, reads, ctx, inspected=inspected)
        else:
            for source, targets, page in deliveries:
                delivery_ledger.describe(row, source["turn"], targets, page, short_hash(self.session))
                if (args.get("offset") or page.get("next_offset")) and (
                    reads := rescue.displayed(row, source, targets, page, args.get("offset", 0))
                ):
                    self._mark_answers(row, reads, ctx, acknowledge=False)
        if multi and (states := [item["delivery"] for _, _, item in deliveries if "delivery" in item]):
            delivery_ledger.summarize(out, states)
        # A managed batch owns one workspace. Its read/export sequence must
        # continue through outstanding siblings before release or retry.
        replacement = self._completed_replacement(row, t) if requested and t.get("follow_up") == "dropped" else None
        if replacement:
            out.update(follow_up="superseded", terminal_state="superseded", superseded_by=replacement)
            out.pop("dropped_turns", None)
        shared_workspace = len(row["helpers"]) > 1 and (row.get("environment") or {}).get("mode") == "managed"
        self._project(row, out, None if shared_workspace else helper, collected=collected)
        if shared_workspace and helper and out.get("unsent_members"):
            # A shared workspace couples file recovery; an admission proof is per member.
            self._project(row, out, helper, collected=collected)
        if (
            out.get("eof") is False
            and (requested or args.get("last_completed") or (args.get("limit") and not multi))
            and out.get("next_offset") is not None
        ):
            continuation = dict(
                name=helper or name,
                turn=t["turn"],
                expected_generation_id=row["id"],
                offset=out["next_offset"],
                ack=args.get("ack", False),
            )
            for field in ("limit", "all", "allow_partial"):
                if field in args:
                    continuation[field] = args[field]
            if out.get("next_call") and any(
                out["next_call"].get("arguments", {}).get(k) != continuation.get(k) for k in ("name", "turn", "offset")
            ):
                out["background_call"] = out["next_call"]
                if out.get("retry_safe"):
                    out.update(retry_safe=False, retryable=False, request_key_reusable=False)
            out.update(
                next_call=dict(tool="worker_result", arguments=continuation),
                suggested_action=f"Read turn {t['turn']} from offset {out['next_offset']}.",
            )
        if requested and not replacement and t["status"] in ("failed", "cancelled", "interrupted", "partial_failure"):
            step = out.get("next_call")
            options = (step or {}).get("arguments", {})
            selected = helper or t.get("assignment") or name
            unrelated = False
            if step and step["tool"] in ("worker_spawn", "worker_send"):
                unrelated = not any(
                    i["turn"] == t["turn"]
                    and (selected == name or i["name"] == selected)
                    and (retry := i.get("unsent"))
                    and retry["tool"] == step["tool"]
                    and retry["arguments"].get("request_key") == options.get("request_key")
                    and retry["arguments"]["name"] == options.get("name")
                    for i in rescue.observations(row, self.artifacts)
                )
            elif step and step["tool"] == "worker_result":
                unrelated = options.get("turn") != t["turn"] or (selected != name and options.get("name") != selected)
            elif step and t["turn"] < row["turn"] and step["tool"] in ("worker_wait", "worker_close"):
                unrelated = True
            if unrelated and not (out.get("pending_operations") and step["tool"] in ("worker_spawn", "worker_send")):
                out.update(
                    background_call=step, next_call=None, retryable=False, retry_safe=False, request_key_reusable=False
                )
                code = t.get("error_code") or out.get("error_code") or t["status"]
                explanation = f"Turn {t['turn']} ended with {code}."
                if replacement := out.get("superseded_by"):
                    explanation += f" It was superseded by turn {replacement}."
                out["suggested_action"] = explanation + " Review this turn before retrying."
            elif (
                t["turn"] < row["turn"]
                and (code := t.get("error_code"))
                and code not in out.get("suggested_action", "")
            ):
                out["suggested_action"] = f"Turn {t['turn']} ended with {code}. " + out.get("suggested_action", "")
        published = (
            out.get("written") or out.get("files") or out.get("already_published") or out.get("verified_existing")
        )
        if published and not args.get("ack") and not out.get("outputs_incomplete"):
            step = out.get("next_call") or {}
            target = step.get("arguments", {})
            if step.get("tool") == "worker_result" and target.get("ack") and not out.get("ack_gap"):
                saved = rescue.file_reads(t, deliveries, out, args)
                for source, members, _ in deliveries:
                    if target.get("turn") != source["turn"] or target.get("name") not in members:
                        continue
                    if args.get("export_artifacts") or any(
                        n == source["turn"]
                        and h == target["name"]
                        and start == 0
                        and end == len(rescue.answer(source, h))
                        for n, h, end, _, start in saved
                    ):
                        out["suggested_action"] = (
                            f"Export complete. Acknowledge {target['name']!r} turn {source['turn']} with worker_result."
                        )
                    break
        if not args.get("save_to") and (out.get("written") or out.get("files")):
            # File receipts already report what was delivered and the next outstanding action.
            for field in ("unread", "undelivered", "unread_turns", "unread_turn_count", "first_read", "delivery_modes"):
                out.pop(field, None)
        return out

    def _parse_files(self, row, t, args, *, page=None):
        from .result_files import MAX_PARSE_CHARS, ResultFileError, check_extraction_paths

        if page is not None:
            delivery_files.check_fresh(page, args, row=row, turn=t)
            if page.get("outputs_incomplete"):
                self._check_publication(row, t.get("assignment"), args, page)
        parsed, spans = [], []
        omitted_paths = []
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
            incomplete = [] if args.get("allow_partial") else None
            try:
                blocks = delivery_files.blocks(
                    self.artifacts,
                    row,
                    helper,
                    t.get("member_turns", {}).get(helper, t["turn"]),
                    body,
                    incomplete=incomplete,
                )
            except ResultFileError as exc:
                raise ResultFileError(f"Assignment {helper!r}: {exc}", code=exc.code) from exc
            if incomplete:
                omitted_paths.extend(path for path in incomplete if path is not None)
            if not blocks and len(answers) > 1 and not incomplete:
                raise ResultFileError(
                    f"Assignment {helper!r} supplied no files in a supported block. "
                    "Read that answer with worker_result by member name. "
                    "Call worker_send to request '=== FILE: path ===' blocks, or extract the other members by name."
                )
            if delivery_files.strict(row, t, helper, args):
                delivery_files.check_blocks(row, t, helper, blocks)
            for block in blocks:
                parsed.append((block.path, block.content))
                span = {"name": helper, "start": block.start, "end": block.end}
                if block.source_turn is not None:
                    span["source_turn"] = block.source_turn
                if t.get("parts"):
                    span["turn"] = t.get("member_turns", {}).get(helper, t["turn"])
                spans.append(span)
        if omitted_paths and page is not None:
            page.update(partial=True, files_incomplete=list(dict.fromkeys(omitted_paths)))
        if not parsed:
            return parsed, spans
        if args.get("strip_prefix") is not None:
            from .result_files import check_relative

            prefix = "/".join(check_relative(args["strip_prefix"].rstrip("/"))) + "/"
            paths = ["/".join(check_relative(path)) for path, _ in parsed]
            if not any(path.startswith(prefix) for path in paths):
                raise ResultFileError("No file uses that folder. Call worker_result with a matching strip_prefix.")
            parsed = [(path.removeprefix(prefix), body) for path, (_, body) in zip(paths, parsed, strict=True)]
        expected = args.get("expected_files")
        check_extraction_paths(parsed, spans, args)
        if expected is not None and sorted(expected) != sorted(path for path, _ in parsed):
            found = {path for path, _ in parsed}
            missing = sorted(set(expected) - found)[:20]
            extra = sorted(found - set(expected))[:20]
            hint = "Check expected_files and repeat worker_result."
            if args.get("strip_prefix") is None and (folder := _strip_hint(found, expected)):
                hint = f'Every path starts with {folder + "/"!r}. Repeat worker_result with strip_prefix="{folder}".'
            raise ResultFileError(
                f"Extracted paths do not match expected_files (missing: {missing}, extra: {extra}). No files written. "
                + hint
            )
        if args.get("unpublished_only") and args.get("extract_files"):
            # The full manifest above must still match. Select only earlier blocks
            # that no later answer from this member supplied.
            if not t.get("assignment") or not expected:
                raise ResultFileError("Select an earlier assignment with its complete manifest.")
            prefix = (args.get("strip_prefix") or "").rstrip("/") + "/"
            newer = set()
            for number, files in delivery_files.earlier(self.artifacts, row, t["assignment"], row["turn"] + 1):
                if number <= t["turn"]:
                    break
                newer.update(p.removeprefix(prefix) for p in files)
            pairs = [(f, s) for f, s in zip(parsed, spans, strict=True) if f[0] not in newer]
            parsed = [f for f, _ in pairs]
            spans = [s for _, s in pairs]
        return parsed, spans

    def _artifact_validation(self, row, answer, args, *, page=None):
        from .result_files import ResultFileError, check_inline_size, validation_scope

        if page is not None and (
            not answer.get("text")
            or page.get("phase") == "capture"
            or _failure_fields(answer)
            or not _complete_answer(answer)
        ):
            return "no_files"
        try:
            parsed, _ = self._parse_files(row, answer, args, page=page)
            if page is not None and self.http and not self.result_root:
                check_inline_size(parsed)
        except ResultFileError:
            # Quoted markers alone are text, not a damaged delivery.
            quoted = not answer.get("parts") and delivery_files.marker_warning(row, answer)
            return "no_files" if quoted else "invalid"
        return validation_scope(parsed) if parsed else "no_files"

    def _skip_reason(self, row, member, answer, args, batch):
        """Check only stored evidence. Never recollect a mutable workspace during a history search."""
        from .result_files import ResultFileError, TurnArtifacts

        if answer.get("follow_up") == "dropped":
            return "dropped"
        if answer["status"] != "completed":
            return answer["status"]
        info = ((answer.get("settings") or {}).get("confirmed") or {}).get(member) or {}
        if _member_error(info) or _member_error(answer):
            return "incomplete_answer"
        number = answer["turn"]
        capture = self._capture_view(row, number, member)
        if capture.get("status") or info.get("missing_outputs"):
            return "outputs_incomplete"
        manifest = delivery_files.incomplete(self.artifacts, row, answer)
        if manifest.get("outputs_incomplete"):
            if "files_incomplete" not in manifest:
                return "outputs_incomplete"
            if args.get("extract_files") and not args.get("allow_partial"):
                return "invalid_files"
        artifacts = info.get("artifacts") or []
        if any(not self.artifacts.available(row["id"], number, item) for item in artifacts):
            return "artifact_unavailable"
        if args.get("export_artifacts"):
            if not artifacts:
                return "no_artifacts"
            expected = args.get("expected_files")
            if batch and expected:
                expected = [path for path in expected if path.startswith(member + "/")]
            try:
                TurnArtifacts.export_plan(
                    {"artifacts": artifacts, "assignments": batch},
                    strip_prefix=(args.get("strip_prefix") or "").rstrip("/") or None,
                    expected_files=expected,
                    require_match=not batch,
                )
            except ResultFileError:
                return "manifest_mismatch"
        elif args.get("extract_files") and not batch:
            # Batch FILE paths share one namespace. Validate the manifest once after assembly.
            validation = self._artifact_validation(row, answer, {"allow_partial": args.get("allow_partial")})
            if validation == "invalid":
                return "invalid_files"
            if validation == "no_files":
                return "no_files"
            # A local path conflict must fail the write, never switch to different content.
            manifest = {k: args[k] for k in ("expected_files", "strip_prefix", "allow_partial") if k in args}
            if manifest and self._artifact_validation(row, answer, manifest) == "invalid":
                return "manifest_mismatch"
        return None

    def _selected_turns(self, row, helper, args, skipped=None):
        """Select independently in submission order, even if completions arrived out of order."""
        sources = {}
        turns = list(row["turns"])
        if row.get("partial_batch"):
            turns.append(row["partial_batch"])
        turns.sort(key=lambda item: item["turn"], reverse=True)
        single = row["helpers"] == [row["name"]]
        batch = not helper and not single
        for member in [helper] if helper else row["helpers"]:
            for turn in turns:
                if not single and not self._includes(row, turn, member):
                    continue
                if args.get("last_successful"):
                    answer = turn if single else self._member_answer(turn, member)
                    if reason := self._skip_reason(row, member, answer, args, batch):
                        if skipped is not None:
                            entry = {"turn": turn["turn"], "reason": reason}
                            if batch:
                                entry["name"] = member
                            skipped.append(entry)
                        continue
                elif turn.get("follow_up") == "dropped":
                    continue
                sources[member] = turn
                break
        return sources

    def _compose_batch(self, row, sources):
        """Build a view only. The original records remain the delivery and claim boundaries."""
        numbers = {h: t["turn"] for h, t in sources.items()}
        if len(set(numbers.values())) == 1 and len(sources) == len(row["helpers"]):
            source = next(iter(sources.values()))
            if not source.get("partial"):
                status = _batch_status(source["status"], source.get("parts"), source.get("settings"))
                return dict(source, status=status)
        parts, confirmed = {}, {}
        for member, source in sources.items():
            own = self._member_answer(source, member)
            parts[member] = own["text"]
            info = ((own.get("settings") or {}).get("confirmed") or {}).get(member) or {}
            confirmed[member] = dict(info, status=own["status"], error_code=own.get("error_code"))
        number = max(numbers.values())
        settings = {"confirmed": confirmed}
        result = _batch_view(row, number, parts, settings)
        result.update(turn=number, member_turns=numbers, helpers=list(parts), settings=settings)
        for failure in result.get("failed_members", []):
            member = failure["name"]
            failure["completion_id"] = self._completion_id(row, sources[member], member)
        if len(sources) < len(row["helpers"]):
            result.setdefault("failed_members", [])
            result.setdefault("failed_count", 0)
            result.update(
                generation_id=row["id"],
                omitted_members=[h for h in row["helpers"] if h not in sources],
                status="partial_failure",
                error_code="partial_failure",
                error=(
                    "Some members have no completed answer. Call worker_result with allow_partial=true to save the "
                    "rest."
                ),
            )
        return result

    def _history_details(self, row, sources, out, args, skipped):
        """Keep member reads flat. Only batch selectors need a roster of independent answers."""
        items = out.get("assignments", [])
        left = self.max_chars
        invalid = False
        for index, (member, source) in enumerate(sources.items()):
            answer = source if row["helpers"] == [row["name"]] else self._member_answer(source, member)
            if args.get("export_artifacts"):
                validation = "digest_verified"
                out["artifact_validation"] = validation
            else:
                validation = self._artifact_validation(row, answer, {})
            invalid |= validation == "invalid"
            if not items:
                out.setdefault("artifact_validation", validation)
                if out.get("batch"):
                    continue
                # Preserve the legacy standalone success preview while exposing the flat fields.
                items = [
                    dict(
                        name=member,
                        turn=out["turn"],
                        status="completed",
                        completion_id=out["completion_id"],
                        total_chars=out["total_chars"],
                        total_bytes=out["total_bytes"],
                    )
                ]
                out["assignments"] = items
            item = next(part for part in items if part["name"] == member)
            item["artifact_validation"] = validation
            if validation == "invalid":
                item["status"] = "invalid_files"
            if out.get("text_omitted") or "offset" in args or "limit" in args:
                continue
            text = answer.get("text") or ""
            end = min(len(text), left // (len(sources) - index))
            item.update(text=text[:end], eof=end == len(text), next_offset=end if end < len(text) else None)
            left -= end
        if out["status"] != "completed":
            return
        if invalid:
            hint = "Review the malformed FILE blocks before using this answer."
            out.update(
                status="invalid_files",
                artifact_validation="invalid",
                error_code="result_file_refused",
                error="The answer contains invalid files. " + hint,
                suggested_action=hint,
                next_call=None,
                retryable=False,
                retry_safe=False,
            )
        elif skipped:
            out.update(
                status="historical",
                suggested_action=(
                    "The bridge skipped newer turns. Check selected_turn and skipped_turns before using this result."
                ),
                next_call=None,
                retryable=False,
                retry_safe=False,
            )

    def _save_result(self, row, t, args, ctx, roots=None):
        """Extract for a remote client or write under an explicitly available root."""
        from .result_files import ResultFileError, client_files, validation_scope

        if roots is None:
            roots = self._result_destinations(args, ctx)
        if not roots:
            if ctx.http_client is None:
                raise ValidationError("Saving results is disabled on this server (no result root).")
            if args.get("save_to"):
                raise BridgeError(spec_mod.ERROR_CODES["file_output_disabled"], code="file_output_disabled")
        partial_save = False
        failure = _failure_fields(t)
        if not t.get("text") or (failure and not _has_answer_text(t)):
            # The request is valid and the turn is over. Answer with its state, as a plain read does.
            page = self._page(row, t, full_settings=False, verbose=args.get("verbose") is True, ack=args.get("ack"))
            page["error"] = " ".join(filter(None, [page.get("error"), _no_export_reason(t, page)]))
            return dict(page, written=[], available=False, has_answer_text=False)
        if failure:
            if not args.get("allow_partial"):
                failure.update(self._guidance(row))
                raise ValidationError(failure["error"], code=failure["error_code"], details=failure)
            partial_save = True
            if args.get("extract_files") and failure["status"] == "failed":
                raise ResultFileError(
                    f"Every assignment of turn {t['turn']} failed. There is nothing to extract. "
                    "Call worker_result without export options to inspect member_actions."
                )
        terminal = _complete_answer(t)
        if not failure and not terminal:
            partial_save = args.get("save_to") and args.get("allow_partial") and not args.get("extract_files")
        if not terminal and not partial_save:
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
            if advice.get("terminal_state") not in ("timeout_draft", "stream_draft"):
                # The draft is the only text this turn will ever have. Name the call that saves it.
                save = dict(save_to=args["save_to"]) if args.get("save_to") else {}
                call = read_call(row, t.get("assignment") or row["name"], t["turn"], allow_partial=True, **save)
                details = dict(next_call=call, suggested_action="Accept the partial draft with allow_partial=true.")
            details.update(status=t["status"], turn=t["turn"], generation_id=row["id"], written=[], retryable=False)
            raise ValidationError(_unaccepted_draft(t, args), code=t.get("error_code") or t["status"], details=details)
        sliced = args.get("save_to") and ("limit" in args or args.get("offset", 0) > 0)
        offset = args.get("offset", 0) if sliced else 0
        page = self._page(
            row,
            t,
            offset,
            args.get("limit") if sliced else None,
            full_settings=False,
            verbose=args.get("verbose") is True,
            ack=args.get("ack"),
        )
        if page.get("phase") == "capture":
            raise ResultFileError(
                "The bridge is collecting outputs. " + page["suggested_action"],
                details=dict(
                    status=page["status"],
                    written=[],
                    next_call=page["next_call"],
                    suggested_action=page["suggested_action"],
                    retryable=False,
                    retry_safe=False,
                ),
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
                f"Call worker_result with offset 0 to {offset - 1} to save text.",
                details={"total_chars": offset, "total_bytes": page["total_bytes"]},
            )
        if partial_save and not terminal:
            page["partial"] = True
        if args.get("extract_files"):
            parsed, spans = self._parse_files(row, t, args, page=page)
            if not parsed:
                if page.get("repair_call"):
                    raise ResultFileError(
                        page["error"],
                        details={
                            "files_incomplete": page["files_incomplete"],
                            "repair_call": page["repair_call"],
                            "written": [],
                        },
                    )
                raise ResultFileError("No files found in the answer. Ask the worker to emit FILE blocks.")
            page["artifact_validation"] = validation_scope(parsed)
            if checks := args.get("expected_sha256"):
                delivery_files.verify_bytes(parsed, checks)
                page["sha256_checked"] = sorted(checks)
                if len(checks) == len(parsed):
                    page["artifact_validation"] = "digest_verified"
            page["manifest_checked"] = args.get("expected_files") is not None or all(
                part.get("manifest_checked", False) for part in page.get("assignments") or [page]
            )
            if t.get("parts"):
                omitted = []
                prefix = (args.get("strip_prefix") or "").rstrip("/") + "/"
                written = {path for path, _ in parsed}
                for member in t["parts"]:
                    number = t.get("member_turns", {}).get(member, t["turn"])
                    for old, files in delivery_files.earlier(self.artifacts, row, member, number):
                        paths = sorted(p for p in files if p.removeprefix(prefix) not in written)
                        if paths:
                            item = None
                            if not args.get("expected_files") and not args.get("require_fresh"):
                                item = dict(
                                    name=member,
                                    turn=old,
                                    unpublished=paths,
                                    dest=f"rescue-{row['id'][:12]}/{old}/{member}-text",
                                    text_files=sorted(p.removeprefix(prefix) for p in files),
                                    selection={k: args[k] for k in ("strip_prefix", "root_index") if k in args},
                                )
                            facts = self._facts(row, member, omitted=item)
                            omitted.append(dict(name=member, turn=old, paths=paths, **decisions.guidance(facts)))
                if omitted:
                    page["omitted_from_earlier_turns"] = omitted
        if args.get("save_to"):
            content = chunk if sliced else t["text"]
            spans.append({"name": t.get("assignment") or row["name"], "start": offset, "end": offset + len(content)})
        if not roots:
            self._check_publication(row, t.get("assignment"), args, page)
            files = client_files(parsed, base=args.get("dest"))
            for item, span in zip(files, spans, strict=True):
                item["source_span"] = span
                if "source_turn" in span:
                    item["source_turn"] = span["source_turn"]
            return {**page, "text_omitted": True, "files": files}
        if args.get("dest") not in (None, "."):
            parsed = [(f"{args['dest']}/{path}", body) for path, body in parsed]
        if args.get("save_to"):
            parsed.append((args["save_to"], content))
        with self._publication(row, t, args, ctx, roots[0], page) as writer:
            written = writer.write_many(parsed, overwrite=args.get("overwrite") is True)
        for item, span in zip(written, spans, strict=True):
            item["source_span"] = span
            if "source_turn" in span:
                item["source_turn"] = span["source_turn"]
        return {**page, "text_omitted": True, "written": written}

    @staticmethod
    def version_info(*, check_skill=True):
        """This server's version and spec hash, and the checkout skill's stamp when it differs."""
        from . import __version__

        mine = spec_hash()
        out = {"server_version": f"{__version__}+{mine}"}
        if not check_skill:
            return out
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

    def _mark_answers(self, row, reads, ctx, *, inspected=(), acknowledge=True):
        """Preview this reply for advice, but only persist the read after successful delivery."""

        def flushed(success):
            if not success or ctx.cancel_event.is_set():
                return
            try:
                with self.lock:
                    path = self._path(row["name"])
                    if path.exists():
                        stored = self._load(path)
                        if stored["id"] == row["id"]:
                            rescue.record(stored, reads, inspected, acknowledge=acknowledge)
                            _atomic_write_json(path, stored)
            except (BridgeError, OSError, Timeout):
                # The reply has flushed. Close will require another read without durable proof.
                return

        if _delivery.get() is None:
            flushed(True)
        else:
            on_delivery(flushed)
        rescue.record(row, reads, inspected, acknowledge=acknowledge)

    def _collect(self, pages, ctx, updates, *, claim=False, offset=0, metadata_only=False):
        """Reserve first deliveries and commit pinned claims under the profile file lock."""
        if ctx.cancel_event.is_set():
            raise CancelledError
        consumed = []
        collected = set()
        pending = {}
        dirty = {}
        label = short_hash(self.session)
        for row, turn, targets, page in pages:
            positions = [delivery_ledger.cursor(row, turn, member) for member in targets]
            if metadata_only:
                previews = {p for p in positions if rescue.answer(turn, p.member)}
                consumed.extend(previews)
                if previews:
                    page["delivery"] = "preview"
                    for part in page.get("assignments", ()):
                        if any(p.member == part["name"] for p in previews):
                            part["delivery"] = "preview"
                    positions = [p for p in positions if p not in previews]
                    if not positions:
                        continue
            reservations = delivery_ledger.reserve(row, positions, page, label, claim=claim)
            if reservations is None:
                return set()
            consumed.extend(positions)
            collected.update(positions)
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
                "Cannot save delivery receipts. Check local storage before retrying worker_wait or worker_result.",
                code="registry_unavailable",
            ) from exc
        delivery = _delivery.get()
        if delivery is None:
            self._settle_delivery(consumed, pending, updates, True)
        elif consumed or updates:
            self._reserved.update(consumed)
            delivery.append((self, consumed, pending, ctx.cancel_event, updates))
        for row, turn, targets, page in pages:
            if reads := rescue.displayed(row, turn, targets, page, offset):
                self._mark_answers(row, reads, ctx)
        return collected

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

    def _delivery_state(self, row, member=None, *, items=None, collected=()):
        """Combine terminal receipts, acknowledged answer ranges and outstanding exports."""
        # The items are walked twice (receipts, then member order).
        items = list(rescue.observations(row, self.artifacts) if items is None else items)
        pending = set()
        reads = {}
        for item in items:
            name, number = item["name"], item["turn"]
            if member is not None and member != name:
                continue
            if "offset" in item or item.get("unpublished"):
                pending.add(number)
            if "offset" in item:
                reads[number, name] = item["offset"]
        for turn in [*row["turns"], row.get("partial_batch")]:
            if not turn:
                continue
            for name in self._completion_targets(row, turn):
                if name in row.get("released_names", ()) or (member is not None and member != name):
                    continue
                position = delivery_ledger.cursor(row, turn, name)
                if position in collected:
                    continue
                if not delivery_ledger.confirmed(row, turn, name):
                    pending.add(turn["turn"])
                    reads.setdefault((turn["turn"], name), 0)
        state = dict(
            unread=bool(pending),
            undelivered=bool(pending),
            unread_turns=sorted(pending),
            unread_turn_count=len(pending),
        )
        if reads:
            # Earliest turn first, then member order, matching the read that next_call advises.
            rank = {}
            for name in [i["name"] for i in items] + list(row.get("helpers") or ()):
                rank.setdefault(name, len(rank))
            number, name = min(reads, key=lambda key: (key[0], rank.get(key[1], len(rank)), key[1]))
            state["first_read"] = dict(name=name, turn=number, offset=reads[number, name])
        return state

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
                and h not in row.get("released_names", ())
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
        if row.get("owner") == self.session:
            for helper, item in self.pending.get(row["name"], {}).items():
                queued.setdefault(item[3], [helper] if helper else row["helpers"])
        return queued

    def check_wait_timeout(self, value):
        if isinstance(value, (int, float)) and not 0 <= value <= self.max_wait:
            raise ValidationError(
                f"Wait timeout must be between 0 and {self.max_wait} seconds. Call worker_wait again to keep waiting."
            )

    def _peek(self, action, args, ctx):
        """Records are replaced atomically, so they can be read without the lock. Only a delivery needs it."""
        for _ in range(3):
            try:
                out = self._observe(action, args, ctx, peek=True)
                break
            except RuntimeError:
                # Another thread of this server changed its own bookkeeping during the read.
                continue
        else:
            out = dict(agents=[], next_wait_hint_seconds=2)
            if action == "wait":
                out.update(pending=[], ready=[], unknown=[], closed=[])
        return dict(out, registry_busy=True, registry_note=REGISTRY_BUSY_NOTE)

    def _registry_stamp(self):
        """A cheap sign of any registry change, so an idle wait leaves the lock to the writers."""
        try:
            with os.scandir(self.root) as entries:
                return {e.name: e.stat().st_mtime_ns for e in entries if e.name.endswith(".json")}
        except OSError:
            return None

    def _observe(self, action, args, ctx, *, peek=False):
        asked = args.get("timeout_s", args.get("timeout", self.max_wait))
        self.check_wait_timeout(asked)
        started = getattr(ctx, "received_at", None)
        end = (started if isinstance(started, float) else time.monotonic()) + (0 if peek else asked)
        verbose = args.get("verbose") is True
        previous = {}
        next_progress = 0.0
        coalesce_until = None
        pinned = {}
        names = args.get("names")
        watch = args.get("activity") or "cursor" in args
        # Zero-time polls and long lock holders both get a bounded turn at the lock.
        lock_until = max(end, time.monotonic()) + REGISTRY_GRACE_S
        quiet = None
        rescan = 0.0
        while True:
            observed = self._changes.sequence
            if ctx.cancel_event.is_set():
                raise CancelledError
            stamp = None if peek or action != "wait" else self._registry_stamp()
            if quiet and quiet == (observed, stamp) and time.monotonic() < min(end, rescan):
                self._changes.wait(observed, max(0, min(0.1, end - time.monotonic())))
                continue
            if peek:
                guard = nullcontext()
            else:
                try:
                    guard = self.lock.acquire(timeout=0)
                except Timeout:
                    if time.monotonic() >= lock_until:
                        return self._peek(action, args, ctx)
                    ctx.cancel_event.wait(0.01)
                    continue
            with guard:
                if ctx.cancel_event.is_set():
                    raise CancelledError
                rows, incomplete = self._scan_rows()
                for (batch, _), failure in self._storage_failures.copy().items():
                    if not names or batch in names or set(self.batch_members.get(batch, ())).intersection(names):
                        raise failure
                disclosure = (
                    {
                        "registry_incomplete": True,
                        "registry_note": f"{incomplete} unreadable worker record(s) skipped; kept for recovery.",
                    }
                    if incomplete
                    else {}
                )
                rows.sort(key=lambda r: r["created_at"])
                profile_rows = rows
                queue = self._queue_from_rows(rows)
                if args.get("mine"):
                    rows = [r for r in rows if r["owner"] == self.session]
                if "expected_generation_id" in args:
                    rows = [r for r in rows if r["id"] == args["expected_generation_id"]]
                    if not rows:
                        raise ValidationError(
                            spec_mod.error_text("generation_mismatch"),
                            code="generation_mismatch",
                            details=decisions.guidance(dict(name="", ended=True)),
                        )
                if action == "list":
                    from .env_access import AuditLog, agent_lifecycle

                    if target := args.get("name"):
                        rows = [
                            r
                            for r in rows
                            if target == r["name"]
                            or (target in r.get("helpers", ()) and target not in r.get("released_names", ()))
                        ]
                    if "generation_id" in args:
                        rows = [r for r in rows if r["id"] == args["generation_id"]]
                    if not rows and "expected_generation_id" in args:
                        raise self._unknown(target or "", pinned=True)
                    if args.get("current"):
                        rows = [
                            r
                            for r in rows
                            if r["owner"] == self.session or (r["status"] != "cleanup_pending" and self._absent(r))
                        ]
                    history = (
                        AuditLog(self.root.parent.parent).tail(4096)
                        if any(r.get("container_started_s") for r in rows)
                        else []
                    )
                    roster = [
                        {
                            **self._view(r, queue=queue, member=target if target != r["name"] else None),
                            **agent_lifecycle(self.root.parent.parent, r, history),
                        }
                        for r in rows
                    ]
                    out = {
                        **disclosure,
                        "agents": roster,
                        "next_wait_hint_seconds": 2 if any(r["status"] in ACTIVE for r in rows) else 0,
                    }
                    if args.get("compact") or args.get("current"):
                        fields = (
                            "name",
                            "turn",
                            "batch_turn",
                            "status",
                            "phase",
                            "inputs_ready",
                            "exec_ready",
                            "queue_reason",
                            "queue_holder",
                            "queued_s",
                            "queue_timeout_s",
                            "queued_follow_ups",
                            "staging",
                            "staging_ms",
                            "turn_deadline",
                            "time_left_s",
                            "capture",
                            "available",
                            "outputs_incomplete",
                            "missing_outputs",
                            "queue_position",
                            "queue_scope",
                            "queue_ahead",
                            "queue_estimate_s",
                            "retry_after_s",
                            "unread",
                            "undelivered",
                            "unread_turn_count",
                            "first_read",
                            "helpers",
                            "window_policy",
                            "resolved_context_window",
                            "windows",
                            "mine",
                            "owner_host",
                            "age_s",
                            "cleanup_age_s",
                            "recovery",
                            "next_call",
                            "next_call_template",
                            "suggested_action",
                            "terminal_state",
                            "retry_safe",
                            "retryable",
                            "request_key_reusable",
                            "dropped_turns",
                            "unsent_members",
                            "batch_counts",
                            "files_to_rescue",
                            "transfer_state",
                            "transfer_call",
                            "collector",
                            "active_turn",
                            "latest_submission",
                            "retry_call",
                            "owner_lost",
                            "question",
                            "released",
                            "release_warning",
                            *delivery_files.FRESHNESS_FIELDS,
                            "lifecycle",
                            "assignment_status",
                            "generation_id",
                            "closing",
                            "error",
                            "error_code",
                            "failed_members",
                            "failed_count",
                            "partial",
                            "silent_s",
                            "last_event_at",
                            "silence_check",
                            "stream_status",
                            "settings_warning",
                            "settings_mismatch",
                        )
                        out["agents"] = []
                        for row, view in zip(rows, roster, strict=True):
                            short = {k: view[k] for k in (*fields, *spec_mod.COMPACT_DECISION_FIELDS) if k in view}
                            if view.get("settings") and (row.get("substitutions") or row.get("default_substitution")):
                                short["settings"] = view["settings"]
                            if args.get("compact") and not target and short.get("status") == "completed":
                                if (
                                    short.get("first_read")
                                    and (short.get("next_call") or {}).get("tool") == "worker_result"
                                ):
                                    short.pop("suggested_action", None)
                                if short.get("window_policy") != "mixed":
                                    short.pop("windows", None)
                            if row["status"] in ACTIVE and row.get("turn_started_s"):
                                short["elapsed_s"] = max(0, int(time.time() - row["turn_started_s"]))
                            elif row.get("turns") and not view.get("member_turns"):
                                short["duration_ms"] = row["turns"][-1].get("duration_ms")
                            if args.get("compact") and not target:
                                if short.get("lifecycle") and "detail_call" not in short:
                                    short["detail_call"] = dict(
                                        tool="worker_list",
                                        arguments=dict(name=row["name"], expected_generation_id=row["id"]),
                                    )
                                _compact_receipt(short)
                            out["agents"].append(short)
                    # Recovery actions belong on targeted reads, including compact ones.
                    targeted = target or any(
                        args.get(k) for k in ("generation_id", "expected_generation_id", "current")
                    )
                    for index, row in enumerate(rows):
                        if row["owner"] != self.session:
                            peer = roster[index]
                            if not targeted:
                                fields = ("owner_host", "name", "status", "age_s", "cleanup_age_s")
                                out["agents"][index] = {k: peer[k] for k in fields if k in peer}
                            elif peer.get("owner_lost") or peer.get("phase") == "capture":
                                fields = ("owner_lost", "phase", "available", "next_call")
                                out["agents"][index].update({k: peer[k] for k in fields if k in peer})
                    return out
                by_name = {r["name"]: r for r in rows}
                # An assignment name selects its own answers from its batch (worker_result/send accept it too).
                wanted_helpers: dict[str, set] = {}
                for n in names or ():
                    if n in by_name:
                        continue
                    for r in rows:
                        helpers = r.get("helpers") or []
                        if n in helpers and helpers != [r["name"]] and n not in r.get("released_names", ()):
                            wanted_helpers.setdefault(r["name"], set()).add(n)
                selected = [
                    r
                    for r in rows
                    if (r["name"] in names or r["name"] in wanted_helpers if names else r["owner"] == self.session)
                ]
                for worker in selected:
                    for target in [worker["name"], *wanted_helpers.get(worker["name"], ())]:
                        if names and target not in names:
                            continue
                        generation = pinned.setdefault(target, worker["id"])
                        self._check_generation(worker, {"expected_generation_id": generation})
                known = {r["name"] for r in selected if r["name"] in (names or ())}
                known |= {h for hs in wanted_helpers.values() for h in hs}
                missing = set(names or ()) - known
                if missing.intersection(pinned) or (missing and "expected_generation_id" in args):
                    raise ValidationError(
                        "The requested generation ended.",
                        code="closed_generation",
                        details=decisions.guidance(dict(name="", ended=True)),
                    )
                closed = sorted(n for n in missing if n in self.closed_names or self._tombstone(n))
                unknown = sorted(missing.difference(closed))
                if unknown:
                    valid = [n for n in names if n in known or n in closed]
                    if not valid:
                        raise self._unknown(unknown[0])
                    raise BridgeError(
                        f"Unknown workers: {', '.join(unknown)}. Check worker_list for spellings. "
                        f"Call worker_wait with names={json.dumps(valid, separators=(',', ':'))}.",
                        code="unknown_id",
                        details={"valid_names": valid, "unknown": unknown},
                    )
                unread = []
                active = []
                work = {}
                for r in selected:
                    targets = None if not names or r["name"] in names else wanted_helpers[r["name"]]
                    pending = work[r["name"]] = self._pending_work(r)
                    # The page of the last member carries the outcome of the batch. Without this short wait the
                    # interim record gave the page away, and the outcome never reached the caller.
                    if (closing := self._closing(r)) and closing[1]:
                        pending.setdefault(*closing)
                    if not self._adoption_pending(r) and r["id"] not in self._discard_closes:
                        for entry in self._unread(r, targets):
                            _, turn, _, helpers = entry
                            if not set(helpers).intersection(pending.get(turn["turn"], ())):
                                unread.append(entry)
                    if (not self._absent(r) or self._adoption_pending(r)) and (
                        any(not targets or targets.intersection(group) for group in pending.values())
                        or (not pending and r["status"] in ACTIVE)
                    ):
                        active.append(r)
                # Allow one normal poll for simultaneous completions to become a single
                # aggregate. Never wait for a slow sibling or extend the caller's deadline.
                # Redelivery can include a question and the turn that answered it.
                asking = {}
                for r, _, _, _ in unread:
                    if r["name"] not in asking:
                        partial = r.get("partial_batch")
                        source = dict(r, turns=[*r["turns"], partial]) if partial else r
                        asking[r["name"]] = rescue.questions(source)
                questions = any(asking[r["name"]].get(h) is t for r, t, _, targets in unread for h in targets)
                if peek:
                    # Leave the inbox alone. The roster still shows which answers are ready to read.
                    unread = []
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
                if watch and not peek:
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
                        if not verbose and (settings := page.get("settings")):
                            page["settings"] = {
                                k: v for k, v in settings.items() if k not in ("confirmed", "requested", "environment")
                            }
                        if h is not None:
                            page.update(name=h, batch=row["name"])
                            if failure := _failure_fields(t):
                                page["batch_outcome"] = failure
                        for part in page.get("assignments") or [page]:
                            if part["status"] == "needs_input" and asking[row["name"]].get(part["name"]) is not t:
                                part["question_current"] = False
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
                    collected = self._collect(pages, ctx, updates, metadata_only=not args.get("include_text", True))
                    roster = [
                        self._view(
                            r,
                            queue=queue,
                            collected=collected,
                            member=next(iter(wanted_helpers[r["name"]]))
                            if len(wanted_helpers.get(r["name"], ())) == 1 and r["name"] not in names
                            else None,
                        )
                        for r in selected
                    ]
                    delivered = {item.get("batch") or item["name"] for item in ready}
                    pending = []
                    for r in active:
                        batch = r["name"]
                        delivered.discard(batch)
                        targets = None if not names or batch in names else wanted_helpers[batch]
                        for number, helpers in work[batch].items():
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
                                "settings",
                                "phase",
                                "turn",
                                "batch_turn",
                                "mine",
                                "helpers",
                                "window_policy",
                                "resolved_context_window",
                                "windows",
                                "unread",
                                "undelivered",
                                "unread_turn_count",
                                "first_read",
                                "queue_position",
                                "queue_scope",
                                "queue_ahead",
                                "queue_estimate_s",
                                "assignment_status",
                                "dropped_turns",
                                "unsent_members",
                                "batch_counts",
                                "active_turn",
                                "latest_submission",
                                "retry_call",
                                "owner_lost",
                                "question",
                                "inputs_ready",
                                "exec_ready",
                                "queue_reason",
                                "queue_holder",
                                "queued_s",
                                "queue_timeout_s",
                                "queued_follow_ups",
                                "staging",
                                "staging_ms",
                                "turn_deadline",
                                "time_left_s",
                                "capture",
                                "available",
                                "outputs_incomplete",
                                *delivery_files.FRESHNESS_FIELDS,
                                "missing_outputs",
                                "transfer_call",
                                "next_call",
                                "next_call_template",
                                "terminal_state",
                                "suggested_action",
                                "retry_safe",
                                "retryable",
                                "request_key_reusable",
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
                                "silent_s",
                                "last_event_at",
                                "silence_check",
                                "stream_status",
                                "settings_warning",
                                "settings_mismatch",
                            )
                            if k in r
                        }
                        for r in roster
                        if (r["name"] not in delivered or r.get("retry_call"))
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
                                agent["batch_status"] = agent["status"]
                                if agent["status"] in ("running", "queued"):
                                    agent["status"] = own[0]["status"]
                                agent["phase"] = own[0]["phase"]
                                live = ("silent_s", "last_event_at", "silence_check", "stream_status")
                                for field in live:
                                    agent.pop(field, None)
                                    if field in own[0]:
                                        agent[field] = own[0][field]
                    if ctx.cancel_event.is_set():
                        raise CancelledError
                    if watch:
                        out["activity"] = [
                            e
                            if args.get("include_text", True) or e["kind"] in ("phase", "gap", "status", "usage")
                            else {k: v for k, v in e.items() if k != "message"}
                            for _, e in updates
                        ]
                        out["next_cursor"] = updates[-1][1]["cursor"] if updates else args.get("cursor", observed)
                    for row, source, _, page in pages:
                        self._project(row, page, page["name"] if page.get("batch") else None, collected=collected)
                        if successor := self._completed_replacement(row, source):
                            page.update(historical=True, superseded_by=successor)
                    if len(selected) == 1:
                        row = selected[0]
                        targets = wanted_helpers.get(row["name"], ())
                        member = next(iter(targets)) if len(targets) == 1 and row["name"] not in names else None
                        out.update(self._guidance(row, member, collected=collected))
                        if len(ready) == 1 and ready[0].get("turn") == row["turn"] and not out.get("unsent_members"):
                            page = ready[0]
                            if page.get("error_code") == "model_unavailable":
                                out.update(
                                    error_code=page["error_code"],
                                    error=page["error"],
                                    suggested_action=page["suggested_action"],
                                )
                            elif page.get("status") in ("failed", "interrupted", "cancelled") and not out.get(
                                "next_call"
                            ):
                                out["suggested_action"] = page["suggested_action"]
                    if any(r.get("backend") == "dots" for r in selected):
                        out["fork_capacity"] = self._fork_capacity(
                            profile_rows,
                            {
                                r["id"]: r["helpers"] if not names or r["name"] in names else wanted_helpers[r["name"]]
                                for r in selected
                            },
                        )
                    if not args.get("include_text", True) and not verbose:
                        for page in out["agents"]:
                            _compact_receipt(page)
                        for page in ready:
                            if page.get("status") == "completed" and not page.get("partial"):
                                _compact_receipt(page)
                    if ready:
                        # Keep the legacy envelope for fresh waits. Each page has its own receipt.
                        delivery_ledger.summarize(out, [page["delivery"] for page in ready], fresh="collected")
                    elif len(out["agents"]) == 1 and out["agents"][0].get("outputs_incomplete"):
                        out["status"] = out["agents"][0]["status"]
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
                        if row.get("captures"):
                            progress = self._capture_view(row, row["turn"])
                            if progress.get("phase") == "capture":
                                stats = progress["capture"]
                                current_phase = (
                                    f"capture {stats['files_done']}/{stats['files_total']} files, "
                                    f"{stats['bytes']} bytes verified"
                                )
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
            # An unread answer still waits for its siblings. Otherwise nothing happens until a record changes.
            quiet = None if unread or stamp is None else (observed, stamp)
            rescan = time.monotonic() + 0.5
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

    def _signal_stop(self, row, helper=None):
        for key, active in row.get("inflight", {}).items():
            for member in active:
                entry = row.get("submissions", {}).get(key, {}).get(member)
                if entry and (helper is None or member == helper):
                    entry["cancel_requested"] = True
        self._save(row)
        for job, (stop, _, active) in self.jobs.items():
            if job[0] != row["name"] or (helper is not None and helper not in active):
                continue
            members = self._member_stops.get(job, {})
            if helper in members:
                members[helper].set()
            else:
                stop.set()
                for event in members.values():
                    event.set()

    def _release_name(self, row, name, status, archive="not_needed", **warning):
        """Keep the batch history, but never target a later owner of this name."""
        receipt = dict(name=name, batch=row["name"], status=status, generation_id=row["id"], name_free=True, **warning)
        if status == "closed":
            receipt["remote_archive"] = archive
        self._bury(dict(name=name, id=row["id"]), receipt)
        plan = retained_inputs.plan_prune(self.root, row, release=name)
        row.setdefault("released_names", []).append(name)
        row.get("threads", {}).pop(name, None)
        row.get("closing_members", {}).pop(name, None)
        row.get("member_cleanup", {}).pop(name, None)
        self._save(row)
        retained_inputs.reclaim(self.root, plan.obsolete)
        self.close_receipts[name] = dict(receipt, status="closed", remote_archive=archive)
        return receipt

    @staticmethod
    def _name_taken(row):
        return (
            f"Name in use by {row['owner_host']} since {row['created_at']} ({row['status']}). "
            "Send it more work with worker_send, close it with worker_close, or choose another name."
        )

    def _close_member(self, batch, name, args, *, exited=None):
        """`exited` names an owner whose requested close this session finishes after it is gone."""
        path = self._path(batch)
        with self.lock:
            row = self._load(path)
            self._check_generation(row, args)
            if row["owner"] != self.session and not (row["owner"] == exited and self._absent(row)):
                raise self._not_owner(row)
            if row.get("closing") or name not in row["helpers"] or name in row.get("released_names", ()):
                raise BridgeError("Batch changed. Check worker_list.", code="worker_closing")
            if (
                args.get("abandon")
                or row.get("recovering")
                or row.get("route") == ROUTE_COORDINATOR
                or (row.get("environment") or {}).get("mode") == "managed"
            ):
                raise ValidationError(f"Call worker_close on batch {batch!r} for this route.")
            pending = self.pending.get(batch, {})
            if None in pending:
                raise BridgeError("A broadcast is queued. Wait for it before closing one member.", code="busy")
            active = [j for j, (_, _, targets) in self.jobs.items() if j[0] == batch and name in targets]
            if any(len(self.jobs[j][2]) > 1 and j not in self._member_stops for j in active):
                raise BridgeError("Waiting for separate workers. Retry worker_close shortly.", code="busy")
            if not active and any(name in targets for targets in row.get("inflight", {}).values()):
                raise BridgeError("Member still in flight. Retry worker_close after recovery.", code="busy")
            if not args.get("discard_unread") and (state := self._delivery_state(row, name))["unread"]:
                return dict(
                    name=name,
                    batch=batch,
                    **state,
                    status="unread_results",
                    name_free=False,
                    **self._guidance(row, name),
                    retry_advice="Follow next_call, then repeat worker_close.",
                )
            if name in pending:
                self._record_dropped(row, [pending[name][3]], "Member closed.", requested=True)
                pending.pop(name)[-1].cancel()
            receipt = dict(name=name, batch=batch, generation_id=row["id"], name_free=False)
            if (row["id"], name) in self._archiving_members:
                return dict(
                    receipt, status="stopping", remote_archive="pending", retry_advice="Name free after archive."
                )
            row.setdefault("closing_members", {})[name] = bool(args.get("discard_unread"))
            if active:
                self._signal_stop(row, name)
                return dict(
                    receipt,
                    status="stopping",
                    remote_archive="pending",
                    remote_cancel="requested",
                    retry_advice=(
                        "The name is free after archive. Repeat worker_close to verify."
                        if args.get("discard_unread")
                        else "Read remaining results, then repeat worker_close to free the name."
                    ),
                )
            row.setdefault("member_cleanup", {}).setdefault(name, {"since": time.time()})
            self._save(row)
            self._archiving_members.add((row["id"], name))
        archive, settled = "failed", False
        try:
            bundle = None if (local := rescue.never_remote(row, [name])) else self.clients()
            if local:
                archive = "not_needed"
            elif row.get("backend") == "dots":
                result = release_dot_workers(self._worker_pool(bundle), {**row, "helpers": [name]})
                archive = result["remote_archive"]
            else:
                thread = row.get("threads", {}).get(name)
                if thread:
                    bundle.asb.archive_thread(thread)
                archive = "confirmed" if thread else "not_needed"
            if archive not in ("confirmed", "not_needed"):
                return dict(
                    receipt,
                    status="cleanup_pending",
                    remote_archive=archive,
                    error_code="cleanup_pending",
                    retry_advice="Name held. The bridge retries. Repeat worker_close to verify the archive.",
                )
            with self.lock:
                current = self._reload(path, row["id"])
                if name in current.get("released_names", ()):
                    # Another session finished the same close of an exited owner.
                    receipt.update(status="closed", name_free=True, remote_archive=archive)
                elif current["owner"] != row["owner"]:
                    raise self._not_owner(current)
                else:
                    receipt = self._release_name(current, name, "closed", archive)
                settled = True
                return receipt
        finally:
            self._archiving_members.discard((row["id"], name))
            if not settled:
                self._start_cleaner()
                self._cleanup_due.set()
                with beside_answer("Member cleanup"), self.lock:
                    current = self._load(path) if path.exists() else {}
                    if current.get("id") == row["id"] and (state := current.get("member_cleanup", {}).get(name)):
                        state["remote_archive"] = archive
                        self._save(current)

    def _finish_closes(self, row, members):
        """Terminal publication can precede batch completion by minutes."""
        for member, discard in row.get("closing_members", {}).items():
            if member in members and not row.get("closing"):
                args = dict(expected_generation_id=row["id"], discard_unread=discard)
                try:
                    self._close_member(row["name"], member, args, exited=row["owner"])
                except (BridgeError, OSError, CancelledError):
                    # The closing reservation survives failures so a repeated close can retry safely.
                    continue
        try:
            if not row.get("inflight") and (ctx := self._discard_closes.pop(row["id"], None)):
                self._dispatch(
                    "close", dict(name=row["name"], expected_generation_id=row["id"], discard_unread=True), ctx
                )
        except (BridgeError, OSError, CancelledError):
            return

    def _release_rejected(self, name, args):
        with self.lock:
            batch = self._batch_of(name)
            if not batch or self._path(name).exists() or args.get("discard_unread") or args.get("abandon"):
                raise ValidationError("Choose one rejected assignment to release.")
            row = self._load(self._path(batch))
            self._check_generation(row, args)
            if row["owner"] != self.session:
                raise self._not_owner(row)
            if (
                row.get("closing")
                or row.get("workers", {}).get(name)
                or self._member_sequence(row, name) != [1]
                or any(
                    name in group for field in ("inflight", "pending_turns") for group in row.get(field, {}).values()
                )
            ):
                raise ValidationError("Only a never-admitted assignment can release its name.")
            turn = self._helper_turn(row, name, 1)
            own = ((turn.get("settings") or {}).get("confirmed") or {}).get(name) or {}
            evidence = own.get("diagnostics") or {}
            if not (
                turn.get("status") == "failed"
                and evidence.get("submission") == "rejected"
                and evidence.get("remote_turn_created") is False
                and evidence.get("remote_thread_created") is False
                and evidence.get("retry_safe") is True
                and not turn.get("unresolved")
            ):
                raise ValidationError("Cannot verify rejection before admission. Keep this name.")
            return self._release_name(row, name, "released")

    def _batch_of(self, name):
        """The spawn name whose batch has an assignment called `name`, or None."""
        for r in self._rows():
            helpers = r.get("helpers") or []
            if name in helpers and helpers != [r["name"]] and name not in r.get("released_names", ()):
                return r["name"]
        return None

    def _check_names(self, name, assignments):
        """Spawn and assignment names are one namespace: each must address exactly one thing."""
        check_assignment_names(name, assignments)
        rows = self._rows(scheduling=True)
        taken = {r["name"] for r in rows}
        helpers = {
            h: r["name"]
            for r in rows
            for h in (r.get("helpers") or [])
            if (r.get("helpers") or []) != [r["name"]] and h not in r.get("released_names", ())
        }
        if name in helpers:
            raise BridgeError(
                "Name in use as an assignment. Choose another name or use worker_close "
                "with release_rejected=true for a never-admitted member.",
                code="name_in_use",
            )
        for index, a in enumerate(assignments):
            if a in taken or a in helpers or self._path(a).exists():
                raise BridgeError(
                    f"Assignment name {a!r} is already in use. Call worker_spawn with a new assignments[{index}].name.",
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
            raise AdmissionLimit(
                f"This session has {counts['running_now']} running, {counts['acquiring_now']} acquiring, "
                f"{counts['queued_now']} queued. It has reserved {committed} of {MAX_RUNNING_WORKERS} slots. "
                f"This request needs {workers} more. Call worker_wait before retrying.",
                code="busy",
                details=dict(retryable=True, retry_safe=True, request_key_reusable=True),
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

    @classmethod
    def _member_numbers(cls, row, helper):
        return sorted(
            {
                t["turn"]
                for t in [*row["turns"], row.get("partial_batch")]
                if t and cls._includes(row, t, helper) and t.get("follow_up") != "dropped"
            }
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
            available = self._member_numbers(row, helper)
            hint = (
                f"Call worker_result with one of its turns {available}."
                if available
                else "Call worker_list to check worker status."
            )
            raise ValidationError(
                f"Assignment {helper!r} has no result for turn {turn}. " + hint, details={"available_turns": available}
            )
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
        timing = {k: own[k] for k in ("worker_started_at", "timing") if k in own}
        # Never substitute the batch's wall time for missing member measurements.
        for key in ("duration_ms", "queued_ms", "completed_at", "member_ready_ms", "batch_collection_ms"):
            timing[key] = own.get(key)
        status = _member_status(own, t["status"])
        if code := _member_error(own):
            own = {**own, "error_code": code}
        return {
            **t,
            **timing,
            "recovered": own.get("recovered", False),
            **({"outcome": own["outcome"]} if own.get("outcome") else {}),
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

    def _unknown(self, name, *, request_key=None, pinned=False):
        tomb = self._tombstone(name)
        if pinned or tomb or name in self.closed_names:
            mark = tomb or self.close_receipts.get(name, {})
            expiry = mark.get("key_expires_at")
            if not expiry and mark.get("closed_at"):
                expiry = _key_expiry(datetime.fromisoformat(mark["closed_at"]).timestamp() + CLOSED_NAME_TTL_S)
            retired = mark.get("retired_keys", {}).get(_digest(request_key)) if request_key else None
            keyed = retired and retired.get("generation") == mark.get("generation_id")
            details = decisions.guidance(dict(name=name, ended=True))
            reason = details["suggested_action"] + " Its results are closed."
            if keyed:
                details["key_expires_at"] = expiry
                reason += f" {spec_mod.KEY_RULE} This key expires at {expiry}."
            reason += (
                " When worker_close reports name_free=true, call worker_spawn with the same name and a new prompt."
            )
            details["suggested_action"] = reason
            return BridgeError(reason, code="closed_generation", details=details)
        return BridgeError(f"Unknown worker {name!r}. Check worker_list.", code="unknown_id")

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
            if name in row.get("released_names", ()):
                continue
            retired = {
                k: v for k, v in (self._tombstone(name) or {}).get("retired_keys", {}).items() if v["expires"] > now
            }
            if name == row["name"]:
                if (row.get("environment") or {}).get("mode") == "managed" and row.get("slot_id"):
                    mark.update(
                        slot_owner=row["slot_owner"], slot_id=row["slot_id"], container=receipt.get("container")
                    )
                for key in row.get("request_hashes", {}):
                    retired[_digest(key)] = {
                        "generation": row["id"],
                        "expires": now + CLOSED_NAME_TTL_S,
                        "fields": row.get("request_fields", {}).get(key),
                    }
            try:
                followups = self._closed_followups(row) if name == row["name"] else {}
                _atomic_write_json(self._tomb_path(name), {**mark, **followups, "retired_keys": retired, "name": name})
                mark.pop("slot_id", None)
                mark.pop("slot_owner", None)
                mark.pop("container", None)
            except OSError as exc:
                if retired:
                    raise BridgeError(
                        "Could not retain closed request keys. Check storage and retry worker_close.",
                        code="cleanup_pending",
                    ) from exc

    def _tombstone(self, name):
        """This principal's close record for `name`, or None (never closed, expired, or someone else's)."""
        path = self._tomb_path(name)
        if not path.exists():
            # Legacy close receipts used a name-only filename. Still verify custody below.
            path = self.root / (hashlib.sha256(name.encode()).hexdigest() + ".closed")
        try:
            mark = json.loads(read_shared(path))
            if (
                mark["name"] == name
                and (mark["owner_transport"], mark["owner_principal"]) == self._custody()
                and time.time() - path.stat().st_mtime < CLOSED_NAME_TTL_S
            ):
                return mark
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def _check_abandon(self, row, args):
        # Authorization is independent of presentation. Rechecked after probing under the same pin.
        items = list(rescue.observations(row, self.artifacts))
        missing = [p for item in items for p in item.get("absent", ())]
        if (
            not missing
            or args.get("abandon") not in (missing, list(dict.fromkeys(missing)))
            or args.get("discard_unread")
            or args.get("expected_generation_id") != row["id"]
            or self._pending_work(row)
            or any(
                "offset" in item
                or any(
                    item.get(k)
                    for k in ("unpublished", "unverified", "question", "text_missing", "uncertain", "unsent")
                )
                for item in items
            )
        ):
            raise ValidationError("Use the generation and exact missing paths after delivery.")

    def _not_owner(self, row):
        facts = self._facts(row)
        guidance = decisions.guidance(dict(facts, peer=not facts["lost"]))
        return BridgeError(guidance["suggested_action"], code="not_owner", details=guidance)

    def _catalog(self, bundle):
        """Share a live catalog across spawns. ModelCatalog falls back to the profile cache."""
        home = self.root.parent.parent
        if not hasattr(bundle.backend, "get_wham_models"):
            return cached_models(home)
        rows, _ = self._models.rows(bundle.backend, home, None)
        return rows

    def capabilities(self, args, ctx):
        """bridge_capabilities: backends and credits, models, limits and the managed slot."""
        refresh = args.get("refresh") is True
        bundle = self.clients()
        client, home, local = getattr(bundle, "backend", None), self.root.parent.parent, not self.http
        sign_in = {}
        try:
            require_sign_in(client, home, local=local)
        except SignInMissing as exc:
            if refresh and not self.allow_codex_credits:
                raise
            sign_in = {"sign_in": "missing", **exc.details}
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
        if args.get("slot_only"):
            slot = {"scope": "account_fork", **self._managed_slot(pool)}
            return {"managed_slot": slot, "machine_workers": spec_mod.MACHINE_RULE}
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
        # Preserve the catalog source. A failed refresh may still return usable local rows.
        if refresh and hasattr(bundle.backend, "get_wham_models"):
            rows, model_source = self._models.rows(bundle.backend, home, None)
        else:
            live = self._models.live_rows(home)
            rows, model_source = (live[0], "memory") if live else (cached_models(home), "local_cache")
        model_age = self._models.cache_age(home)
        checked = None
        if refresh and model_health.due_check(home) is not None:
            from .worker_plane import recheck_model

            checked = recheck_model(self._worker_pool(bundle))
        models, patterns, health, refused = model_health.worker_catalog(home, rows, default=self.default_model)
        returned = model_health.returned_models(home)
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
        scan = snapshot.get("fork_source_scan", {})
        stale_sources = scan.get("sources_stale") and not scan.get("parentless_seed")
        seed["state"] = (
            "stale"
            if stale_sources
            else "degraded"
            if scan.get("degraded")
            else "unknown"
            if source_count is None
            else "ready"
            if source_count
            else "off"
            if self.fork_seed == "off"
            else ((seed.get("last") or {}).get("outcome") or "not_started")
        )
        report = {
            **sign_in,
            "credits": (
                "Dot credits are the default. Codex credits require explicit server opt-in and backend=codex, "
                "never a fallback."
            ),
            "quota": dot_limits.quota(home),
            "backends": {"dots": {"enabled": True, "credits": "dot", "default": True}, "codex": codex},
            "defaults": {
                "backend": spec_mod.DEFAULT_BACKEND,
                "model": self.default_model or spec_mod.DEFAULT_MODEL,
                **health,
                "effort": effort,
                "context_window": dict(spec_mod.WINDOW_DEFAULTS),
            },
            "settings_paths": {
                "spawn": {
                    "requested": ["model", "effort", "resolved_context_window"],
                    "batch_requested": "helper_settings[<name>]",
                    "confirmed": None,
                },
                "wait": {
                    "requested": "ready[].requested",
                    "verbose_requested": "ready[].settings.requested",
                    "compact_confirmed": "ready[].confirmed",
                    "batch_confirmed": "ready[].assignments[].confirmed",
                    "verbose_confirmed": "ready[].settings.confirmed[<name>]",
                },
                "member_result": {
                    "requested": "settings.requested",
                    "compact_confirmed": "confirmed",
                    "verbose_confirmed": "settings.confirmed[<name>]",
                },
            },
            "confirmation_fields": {
                "compact": "confirmed",
                "batch": "assignments[].confirmed",
                "verbose": "settings.confirmed[<name>]",
            },
            "models": models,
            # Offered by the catalog (dot_models) but not run by a Dot worker; worker_spawn refuses them.
            "worker_unsupported_efforts": dict(spec_mod.WORKER_UNSUPPORTED_EFFORTS),
            **({"alias_patterns": patterns} if patterns else {}),
            **(
                {"refused_models": refused, "model_advice": "Choose another catalog model for a refused model."}
                if refused
                else {}
            ),
            **({"returned_models": returned} if returned else {}),
            **({"model_check": checked} if checked else {}),
            "models_source": model_source if models else "none",
            "models_age_s": model_age,
            "limits": {
                **spec_mod.limits(
                    max_wait=self.max_wait,
                    page_chars=self.max_chars,
                    max_window=max((m["max_context_window"] for m in models), default=spec_mod.CONTEXT_WINDOW_FALLBACK),
                ),
                **counts,
                "queue_timeout_s": {"default": QUEUE_TIMEOUT_S, "min": 1, "max": spec_mod.SPAWN_TIMEOUT_MAX_S},
                "fork_concurrency": self._fork_limit(),
                "fork_scope": "profile across processes",
                "queue_estimate": (
                    "Session order only. Other processes share slots. ETA uses median fork time and slot count "
                    "(one for managed). Null means no samples yet."
                ),
            },
            "delivery_state": (
                "unread_turn_count includes earlier turns and outstanding exports. Resume first_read with ack=true."
            ),
            "capability_cache": snapshot["cache"],
            "fork_sources": source_count,
            **({"fork_source_scan": scan} if scan else {}),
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
        if observed := spec_mod.fork_observations(getattr(bundle, "ledger", None)):
            report["limits"]["overhead_input_tokens"]["observed"] = observed
        if samples := self._queue_samples[False].copy():
            report["limits"]["fork_ms"] = dict(min=min(samples), max=max(samples), samples=len(samples))
        missing = []
        if not models:
            missing.append("models")
        elif refresh and model_source == "local_cache":
            missing.append("live_catalog")
        if models and model_age is None:
            missing.append("models_age_s")
        if source_count is None or (scan.get("degraded") and not stale_sources):
            missing.append("fork_sources")
        if not isinstance(quota, dict) or quota.get("error_code") or quota.get("allowed") is None:
            missing.append("codex_quota")
        from .cloud_worker_env import creation_notice

        cloud_state = {}
        for name in ("managed", "offline"):
            value = snapshot["cloud_configs"].get(name)
            cloud_state[name] = "ready" if value is True else "unavailable" if value is False else "unknown"
        if "unknown" in cloud_state.values():
            missing.append("cloud_configs")
        if model_source == "live_stale" or (model_age is not None and model_age >= self._models.ttl_s):
            report["stale"] = ["models"]
        if stale_sources:
            report.setdefault("stale", []).append("fork_sources")
        from .capability_cache import section_freshness

        report["freshness"] = section_freshness(
            snapshot,
            model_age=model_age,
            catalog_ok=bool(models)
            and model_age is not None
            and model_age < self._models.ttl_s
            and model_source not in ("live_stale", "none")
            and not (refresh and model_source == "local_cache"),
            sources_ok=source_count is not None and not stale_sources and not scan.get("degraded"),
        )
        from .analytics import start_failure_advisory

        if failure := start_failure_advisory(home):
            report["start_failures"] = failure
        if not refresh and models and not (source_count == 0 and seed["state"] in ("off", "failed")):
            # Optional checks continue independently. Keep their age and missing evidence visible.
            report["status"] = "ready"
            if missing:
                report["unknown"] = missing
            return spec_mod.capability_summary(report)
        if snapshot["cache"].get("refreshing"):
            report.update(status="pending", pending=True)
        elif missing:
            report["status"] = "partial"
        elif report.get("stale"):
            report["status"] = "stale"
        if missing:
            report["unknown"] = missing
        if report.get("status"):
            report.update(retry_safe=True, retryable=not refresh)
            if refresh:
                report["next_call"] = None
                report["suggested_action"] = "Checks lack current data. Run dot_bridge doctor before retrying."
            else:
                report["suggested_action"] = "Checks lack current data. Call bridge_capabilities with refresh=true."
                report["next_call"] = {"tool": "bridge_capabilities", "arguments": {"refresh": True}}
        if not refresh:
            return spec_mod.capability_summary({**report, **sign_in})

        spec_mod.catalog_views(report)
        return {
            **report,
            "managed_slot": {
                "scope": "account_fork",
                "drafts": "one per owned configuration",
                **self._managed_slot(pool),
            },
            "machine_workers": spec_mod.MACHINE_RULE,
            "gpu": {"selection": "unsupported", "measured_base": "none", "current": "unknown"},
            "cloud_configs": snapshot["cloud_configs"],
            "cloud_config_last_known": snapshot.get("cloud_config_last_known", {}),
            "cloud_config_help": {
                "null": "No current check.",
                "unknown": "Incomplete data. Run dot_bridge doctor.",
                "unavailable": "Check setup before worker_spawn.",
                "ready": "Checks passed. Check managed_slot for capacity.",
            },
            "managed_guidance": spec_mod.READINESS_RULE
            + (
                " Check env_status before env_exec." if self.tool_set == "full" else " Call worker_wait for the answer."
            ),
            "cloud_config_state": cloud_state,
            **(
                {"creates_configuration": creation_notice(name, when="The next managed spawn creates")}
                if (name := snapshot["cloud_configs"].get("creates"))
                else {}
            ),
            "result_options": {
                "last_successful": spec_mod.LAST_SUCCESSFUL_RULE
                + " Check selected_turn and skipped_turns. Use extract_files=true or export_artifacts=true.",
                "ack": (
                    "ack=true collects. Add expected_completion_id to claim once. Act only on claimed=true. "
                    "After a lost reply check claimed_by and claimed_at."
                ),
                "delivery": (
                    "A text-free wait consumes this session's notification. If the turn has answer text, "
                    "worker_result can still claim its first delivery. "
                    "unread and undelivered cover all outstanding answer pages, exports and terminal receipts."
                ),
            },
            "return_formats": {
                "image_copy": "Use the exact attached path alone, e.g. @input fixtures/p.png in either FILE block.",
                "text_copy": "Use @input fixtures/a.txt alone in a text or base64 block.",
                "follow_up": "In one batch, worker_send to a then b returns turns 2 and 3. "
                "Read worker_result(name='a',turn=2) and worker_result(name='b',turn=3). Both have member_turn=2.",
                "direct": ["text", "base64"],
                "managed": ["export_artifacts"],
                "base64": [
                    "=== FILE: hello.txt (base64) ===\nSGk=\n=== END FILE ===",
                    '```base64 filename="hello.txt"\nSGk=\n```',
                    "```base64 path=hello.txt\nSGk=\n```",
                    "```base64 file=hello.txt\nSGk=\n```",
                ],
            },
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

    def _fork_journal(self):
        from .fork_ledger import ForkLedger

        return ForkLedger(self.root.parent / "workers", time.time)

    def call(self, action, args, ctx):
        if action == "close" and args.get("clear_fork_cleanup"):
            if not args.get("expected_generation_id") or set(args) - {
                "name",
                "expected_generation_id",
                "clear_fork_cleanup",
            }:
                raise ValidationError("Clear only a closed fork lookup with name and expected_generation_id.")
            ledger = self._fork_journal()
            count = ledger.clear_cleanup(_digest(self._custody()), args["name"], args["expected_generation_id"])
            return dict(name=args["name"], generation_id=args["expected_generation_id"], fork_lookups_cleared=count)
        if not ctx.http_client and getattr(self, "recovery_identity", None) and action not in ("adopt", "close"):
            from .stdio_recovery import recover

            recover(self, ctx)
        if (
            action == "send"
            and args.get("steer")
            and (args.get("interrupt") or args.get("files") or args.get("outputs") or args.get("timeout_s"))
        ):
            raise ValidationError("Use steer with a message only. Omit interrupt, files, outputs and timeout_s.")
        force = args.get("force") is True and action in ("spawn", "send")
        if force:
            args = dict(args)
            args.pop("force")
        with dot_limits.request(force=force):
            try:
                result = self._call(action, args, ctx)
            except Timeout as exc:
                if action not in ("result", "capabilities") or exc.lock_file != self.lock.lock_file:
                    raise
                raise BridgeError(
                    "Other sessions hold the worker registry. Repeat this call.",
                    code="busy",
                    details=dict(
                        retryable=True,
                        retry_safe=True,
                        retry_after_s=2,
                        next_call=dict(tool=spec_mod.worker_tool(action), arguments=dict(args)),
                    ),
                ) from exc
        if callable(result):
            # Native steering does network I/O. Never hold team.lock across it.
            result = result()
        if action == "send" and args.get("steer"):
            result.setdefault("mode", "follow_up")
        if action == "list":
            result.update(self.version_info())
            try:
                cleanup = self._fork_journal().cleanup_view(
                    _digest(self._custody()),
                    args.get("name"),
                    args.get("generation_id") or args.get("expected_generation_id"),
                )
            except OSError:
                result["fork_warning"] = "Fork journal unreadable. Check dot_bridge doctor."
            else:
                if cleanup:
                    result["fork_cleanup"] = cleanup
                    if self._pool is None and not ctx.http_client:
                        self._worker_pool(self.clients())
            if any(a.get("status") == "cleanup_pending" or "cleanup_age_s" in a for a in result.get("agents", ())):
                self._start_cleaner()
        if action == "spawn":
            if (
                args.get("backend", spec_mod.DEFAULT_BACKEND) == "dots"
                and "model" not in args
                and any("model" not in task for task in args.get("assignments") or [args])
                and result.get("model")
                and not (result.get("settings") or {}).get("substitutions")
            ):
                settings = result.get("settings") or {}
                if settings.get("default_substituted_from"):
                    result["requested_model"] = settings["default_substituted_from"]
                result["effective_model"] = settings.get("default_substituted_to", result["model"])
                result["effective_reason"] = settings.get("reason", "configured_default")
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
                    "retry_advice": "The fork reservation remains held. Retry worker_close.",
                }
        return result

    @staticmethod
    def _completed_replacement(row, turn):
        target = turn.get("retry_target") or row["name"]
        replacement = rescue.replacement_turn(row, turn, target)
        successor = next((record for record in row["turns"] if record["turn"] == replacement), None)
        if not successor or successor.get("status") in ACTIVE:
            return None
        confirmed = (successor.get("settings") or {}).get("confirmed") or {}
        completed = {
            h for h, info in confirmed.items() if info.get("status") == "completed" and not _member_error(info)
        }
        if successor.get("status") == "completed" and not _member_error(successor):
            reported = (
                successor.get("parts")
                or successor.get("helpers")
                or (row["helpers"] if len(row["helpers"]) == 1 else ())
            )
            completed.update(h for h in reported if not _member_error(confirmed.get(h, {})))
        affected = [target] if target != row["name"] else turn.get("helpers") or row["helpers"]
        return replacement if set(affected) <= completed else None

    @classmethod
    def _closed_followups(cls, row):
        if "closed_followups" in row:
            return row["closed_followups"]
        dropped = set(row.get("dropped_turns", ()))
        superseded = []
        for turn in row.get("turns", ()):
            if turn["turn"] in dropped and (replacement := cls._completed_replacement(row, turn)):
                dropped.remove(turn["turn"])
                superseded.append(dict(turn=turn["turn"], replaced_by=replacement))
        fields = dict(follow_up="superseded", superseded=superseded) if superseded else {}
        if dropped:
            fields.update(follow_up="dropped", dropped_turns=sorted(dropped))
        return fields

    def _recovery_summary(self, row):
        pending = self._pending_work(row)
        summary = {
            "safe_completions": [],
            "pending": sorted(pending),
            "pending_members": [
                dict(name=h, turn=n) for n in sorted(pending) for h in row["helpers"] if h in pending[n]
            ],
            "dropped": sorted(row.get("dropped_turns", [])),
            "superseded": [],
            "files_to_rescue": [],
            "unresolved": [],
        }
        # A completed sibling can already be read while the original turn is still in flight.
        records = {t["turn"]: t for t in row["turns"]}
        if partial := row.get("partial_batch"):
            records[partial["turn"]] = partial
        records.update({int(key): t for key, t in row.get("recovering", {}).items()})
        for turn in records.values():
            number = turn["turn"]
            if turn.get("follow_up") == "dropped":
                if not rescue.members(row, turn):
                    if number in summary["dropped"]:
                        summary["dropped"].remove(number)
                    continue
                if turn.get("outcome") == spec_mod.CANCELLED_BY_REQUEST:
                    if number in summary["dropped"]:
                        summary["dropped"].remove(number)
                    continue
                if replacement := self._completed_replacement(row, turn):
                    if number in summary["dropped"]:
                        summary["dropped"].remove(number)
                    summary["superseded"].append(
                        dict(name=turn.get("retry_target", row["name"]), turn=number, replaced_by=replacement)
                    )
                    continue
                if number not in summary["dropped"]:
                    summary["dropped"].append(number)
                continue
            for member in rescue.members(row, turn):
                if member in pending.get(number, ()) or not self._includes(row, turn, member):
                    continue
                entry = dict(name=member, turn=number)
                if replacement := rescue.replacement_turn(row, turn, member):
                    summary["superseded"].append(dict(entry, replaced_by=replacement))
                    continue
                answer = turn if row["helpers"] == [row["name"]] else self._member_answer(turn, member)
                check = self._capture_view(row, number, member)
                if row.get("text_outputs"):
                    check.update(delivery_files.incomplete(self.artifacts, row, answer))
                    if check.get("outputs_incomplete") and (repair := delivery_files.repair_turn(row, member, number)):
                        summary["superseded"].append(dict(entry, replaced_by=repair))
                        continue
                if check.get("phase") in ("capture", "recovering"):
                    summary["pending_members"].append(entry)
                    if number not in summary["pending"]:
                        summary["pending"].append(number)
                elif check.get("outputs_incomplete"):
                    summary["files_to_rescue"].append(
                        dict(
                            entry,
                            available=False,
                            paths=check["missing_outputs"],
                            **self._guidance(row, member),
                        )
                    )
                elif answer["status"] == "needs_input" and rescue.questions(row).get(member) is not turn:
                    continue
                elif answer["status"] == "completed":
                    flags = delivery_files.freshness(self.artifacts, row, turn, member)
                    if delivery_files.risky(flags):
                        summary.setdefault("freshness_warnings", []).append(dict(entry, **flags))
                    if flags.get("stale_outputs") or (flags.get("require_fresh") and delivery_files.risky(flags)):
                        continue
                    summary["safe_completions"].append(entry)
                else:
                    summary["unresolved"].append(entry)
        if progress := self._transfer_progress(row):
            summary["files_to_rescue"].extend(progress)
        summary.update(self._guidance(row))
        return summary

    def _call(self, action, args, ctx, *, recovery=None, queued_steer=False):
        if action != "adopt":
            return self._dispatch(action, args, ctx, recovery=recovery, queued_steer=queued_steer)
        # A slow history read or fork reconciliation must not tie up the caller either.
        from concurrent.futures import Future

        _ensure_private_dir(self.root)
        path = self._path(validate_project_id(args["name"]))
        receipt = Future()

        def collect():
            try:
                receipt.set_result(self._adopt(args, ctx, recovery))
            except Exception as exc:
                receipt.set_exception(exc)
            finally:
                # A separate lease makes the durable reservation stale even when team.lock
                # remains unavailable. Never drop the session lease of unrelated workers.
                try:
                    if lease := self._admission_leases.pop(path, None):
                        lease.release()
                        try:
                            Path(lease.lock_file).unlink(missing_ok=True)
                        except OSError:
                            pass
                finally:
                    self._rescues.pop(path, None)
                    self._changes.wake()

        with self.lock:
            if self.closed:
                raise BridgeError("Session closed.", code="closed")
            if not path.exists():
                raise self._unknown(args["name"], pinned="expected_generation_id" in args)
            row = self._load(path)
            self._check_generation(row, args)
            args = dict(args, expected_generation_id=row["id"])
            thread = self._rescues.get(path)
            if thread is None:
                thread = threading.Thread(target=copy_context().run, args=(collect,), daemon=True)
                self._rescues[path] = thread
                thread.start()
            elif recovery:
                return None
            else:
                receipt = None  # Another call of this session asked first, and its answer is for that one.
        began = time.monotonic()
        if receipt is not None:
            thread.join(ADOPT_ANSWER_S)
        while True:
            over = not thread.is_alive()
            if receipt is not None and receipt.done():
                return receipt.result()
            with self.lock:
                row = self._reload(path, args["expected_generation_id"])
                ours = row["owner"] == self.session or self._adopting_here(row)
                if over and not ours:
                    raise self._not_owner(row)
                view = self._view(row)
            if ours or time.monotonic() - began >= ADOPT_DECIDE_S:
                break
            # Nobody knows yet whose worker it is. A plain view would tell a loser that it has adopted.
            thread.join(0.1)
        if not ours:
            step = dict(name=row["name"], expected_generation_id=row["id"])
            view.update(
                mine=False,
                next_call=dict(tool="worker_adopt", arguments=step),
                suggested_action="The worker is not adopted yet. Call worker_adopt again.",
            )
        view["recovery_summary"] = self._recovery_summary(row)
        return view

    def _adopt(self, args, ctx, recovery):
        result = self._dispatch("adopt", args, ctx, recovery=recovery)
        if result:
            with self.lock:
                row = self._reload(self._path(args["name"]), result["generation_id"])
            if result.get("outputs_incomplete") and row["owner"] == self.session:
                row = self._recollect(row)
                with self.lock:
                    result = self._view(row)
            result["recovery_summary"] = self._recovery_summary(row)
            if row["id"] in self._discard_closes:
                self._finish_closes(row, [])
        return result

    def _dispatch(self, action, args, ctx, *, recovery=None, queued_steer=False):
        _ensure_private_dir(self.root)
        if action in ("wait", "list"):
            return self._observe(action, args, ctx)
        if action == "capabilities":
            return self.capabilities(args, ctx)
        if action in ("spawn", "send"):
            # Preserve caller options before defaults. Private attachment bodies never enter retry guidance.
            replay_args = {k: v for k, v in args.items() if k != "files"}
            if dot_limits.forced():
                replay_args["force"] = True
            if any("files" in task for task in args.get("assignments", ())):
                replay_args.pop("assignments", None)
            original_call = dict(tool=action, required=sorted(args), arguments=decisions.bounded_arguments(replay_args))
            raw_settings = {}
            if action == "spawn":
                for item in args.get("assignments") or [args]:
                    raw_settings[item.get("name", args.get("name"))] = {
                        k: item.get(k, args.get(k))
                        for k in ("model", "effort", "context_window")
                        if k in item or k in args
                    }
            if action == "spawn":
                original_call["model_inputs"] = raw_settings
            if "require_fresh" in args:
                original_call["require_fresh"] = args["require_fresh"]
            if action == "send" and args.get("interrupt"):
                original_call["interrupt"] = True
            retry_inputs = {k: v for k, v in args.items() if k not in ("assignments", "files")}
            if tasks := args.get("assignments"):
                original_call["members"] = {task["name"]: sorted(task) for task in tasks}
            if action == "spawn" and "name" not in args:
                args = {**args, "name": batch_name(args)}
        name = validate_project_id(args["name"])
        path = self._path(name)
        helper = None
        if action == "close" and args.get("release_rejected"):
            return self._release_rejected(name, args)
        if action in ("result", "send", "close") and not path.exists():
            with self.lock:
                batch = self._batch_of(name)
            if batch is not None:
                if action == "close":
                    return self._close_member(batch, name, args)
                # One assignment of a batch spawn: its own result, or a follow-up to its worker only.
                helper, name, path = name, batch, self._path(batch)
        for (batch, _), failure in self._storage_failures.copy().items():
            if batch == name:
                raise failure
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
                if "expected_generation_id" in args:
                    if not current:
                        raise self._unknown(name, pinned=True)
                    self._check_generation(current, args)
                if (
                    action == "spawn"
                    and current
                    and not replay
                    and not args.get("expected_generation_id")
                    and not (key and current.get("retry_spawn") == key)
                ):
                    raise BridgeError(
                        self._name_taken(current),
                        code="name_in_use",
                    )
                if action == "spawn" and current and key and args.get("expected_generation_id"):
                    plan = next(
                        (
                            i
                            for i in rescue.observations(current, self.artifacts)
                            if i.get("unsent", {}).get("member") and i["unsent"]["arguments"]["request_key"] == key
                        ),
                        None,
                    )
                    replay_turn = current.get("send_receipts", {}).get(key, {}).get("turn")
                    saved_call = current.get("original_calls", {}).get(str(replay_turn), {})
                    target = plan["name"] if plan else None
                    if (
                        replay
                        and saved_call.get("retry_of")
                        and saved_call.get("member")
                        and key == rescue.retry_key(current, saved_call["member"], saved_call["retry_of"], "member")
                    ):
                        target = saved_call["member"]
                    if target:
                        tasks = args.get("assignments") or []
                        if len(tasks) != 1 or tasks[0]["name"] != target:
                            raise ValidationError("Supply only the named assignment for this member retry.")
                        attachments = (
                            plan["unsent"].get("attachments", {}) if plan else saved_call.get("retry_attachments", {})
                        )
                        source = plan["turn"] if plan else replay_turn
                        task = dict(tasks[0])
                        args = dict(args, assignments=[task])
                        for group, value in (("files", args), ("assignments[].files", task)):
                            if group in attachments and "files" not in value:
                                if current["owner"] != self.session:
                                    raise self._not_owner(current)
                                value["files"] = retained_inputs.restore_retry_files(
                                    self.artifacts, current, target, source, attachments[group]
                                )
                        if attachments:
                            original_call["retry_attachments"] = attachments
                if action == "spawn" and not current:
                    self._check_names(name, [a["name"] for a in args.get("assignments") or []])
                if action == "send":
                    if not current:
                        raise self._unknown(name, request_key=args.get("request_key"))
                    self._check_send(current, args)
                    if queued_steer and current["id"] != queued_steer:
                        raise BridgeError("Worker changed during steering.", code="worker_closing")
                    if not replay:
                        self._check_history(current, helper)
                        if asking := rescue.questions(current).get(args["name"]):
                            declaration = current.get("captures", {}).get(str(asking["turn"]), {}).get(args["name"], {})
                            carry = rescue.remaining(current, declaration, args["name"])
                            if carry:
                                args = dict(args, outputs=list(dict.fromkeys([*args.get("outputs", ()), *carry])))
            # Rows written before backend=dots became the default carry no backend: they were Codex workers.
            backend = current.get("backend", "codex") if current else args.get("backend", spec_mod.DEFAULT_BACKEND)
            if action == "spawn" and not replay:
                # Backend rules first: the refusal names the real blocker, not a generic field rule.
                refuse_backend_fields(args, backend)
            tasks = args.get("assignments") or []
            private = {}
            if args.get("files") is not None or any(t.get("files") for t in tasks):
                from .input_files import InputFileError, read_assignments, read_inputs
                from .result_files import ResultFileError

                items = args.get("files") or []
                groups = [items, *(t["files"] for t in tasks if t.get("files"))]
                try:
                    paths = any(isinstance(item, str) for group in groups for item in group)
                    roots = self._file_roots(args, ctx) if paths else ()
                except ResultFileError as exc:
                    # The root is checked for an input here, never for a result file.
                    raise InputFileError(f"Input files: {exc}") from exc
                files = read_inputs(roots, items)
                if len(groups) > 1:
                    tasks = [dict(t) for t in tasks]
                    private = read_assignments(roots, tasks, files)
                    args = {**args, "assignments": tasks}
            if "files" in args:
                retry_inputs["files"] = [i.summary() for i in files]
            if "assignments" in args:
                retry_inputs["assignments"] = tasks
            # A caller can omit request_key on independent submissions. Each acceptance
            # still needs its own key and original argument proof for crash recovery.
            replay_key = key or secrets.token_hex(16)
            fingerprint, fields = self._request_hash(action, dict(args, request_key=replay_key), files, current)
            if not key:
                original_call["replay_key"] = replay_key
            if key and not replay:
                self._check_retired_key(name, key, fields)
            if replay:
                with self.lock:
                    row = self._reload(path, current["id"])
                    if action == "send":
                        self._check_send(row, args)
                    if key in row["requests"]:
                        return self._checked_replay(row, key, fingerprint, fields)
            if backend == "codex":
                require_codex_credits(self.allow_codex_credits, "backend=codex", opt_in=spec_mod.CODEX_OPT_IN_HOW)
            if files or private or args.get("outputs"):
                from .input_files import prepare_batch

                env_mode = (
                    ((current or {}).get("environment") or {}).get("mode")
                    if current
                    else args.get("environment", "none")
                ) or "none"
                files = prepare_batch(
                    files,
                    private,
                    backend == "dots" and env_mode == "managed",
                    args.get("outputs", ()),
                    common_only=len(private) < len(tasks),
                )
            bundle = self.clients()
            check_steer_limit = False
            if backend == "dots":
                # The program of a Codex worker has its own ways to sign in, such as an API key.
                require_sign_in(getattr(bundle, "backend", None), self.root.parent.parent, local=not self.http)
                # A worker with a container keeps the refusal in its record: its slot and its container follow from it.
                place = args.get("environment", "none") if action == "spawn" else None
                if current:
                    place = (current.get("environment") or {}).get("mode")
                coordinator = (current or {}).get("route") == ROUTE_COORDINATOR
                if place != "managed" and not coordinator and not dot_limits.forced():
                    # Native steering shares an admitted turn. Check only if it needs a new turn.
                    check_steer_limit = action == "send" and args.get("steer") and not queued_steer
                    if not check_steer_limit:
                        dot_limits.admit(self.root.parent.parent)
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
                        "Managed batches release workers after each turn. Call worker_spawn separately per question."
                    )
                if args.get("tailnet") is True:
                    if environment["mode"] != "managed":
                        raise ValidationError("tailnet=true requires backend=dots and environment=managed.")
                    from .tailnet_worker import TailnetConfig

                    # Fail fast on configuration; the join itself runs after the first turn.
                    TailnetConfig.from_env().credentials()
                configured_default_helpers = []
                selection = creates_configuration = None
                substitution = {}
                per_helper = {}
                effort_source = "requested" if args.get("effort") else None
                default_effort = self._spawn_effort(backend)
                if default_effort and "effort" not in args:
                    args = {**args, "effort": default_effort}
                    effort_source = "server default"
                if backend == "dots" and any(a.get("ephemeral") is False for a in (args, *tasks)):
                    raise ValidationError(EPHEMERAL_REFUSAL)
                if self.default_model and "model" not in args:
                    if backend == "dots":
                        configured_default_helpers = [task["name"] for task in tasks or [args] if "model" not in task]
                    args = {**args, "model": self.default_model}
                if backend == "dots":
                    home = self.root.parent.parent

                    rows = self._catalog(bundle)

                    def catalog():
                        return rows

                    alternatives = None
                    rejection_reasons = {}
                    if "model" not in args and (not tasks or any("model" not in task for task in tasks)):
                        health = model_health.default_health(home, spec_mod.DEFAULT_MODEL, rows, on_refusal=True)
                        if health["effective_reason"] == "model_unavailable" or health["model_status"] == "refused":
                            alternatives, rejection_reasons = model_health.alternatives(
                                health, {}, spec_mod.DEFAULT_MODEL
                            )
                    model, effort, window, per_helper = validate_dots(
                        args, home, catalog, alternatives=alternatives, rejection_reasons=rejection_reasons
                    )
                    if alternatives:
                        substitution = {
                            item["name"]: dict(
                                default_substituted_from=spec_mod.DEFAULT_MODEL,
                                default_substituted_to=per_helper.get(item["name"], {}).get("model", model),
                                reason="model_unavailable",
                                refused_at=health["selection_observed_at"],
                            )
                            for item in tasks or [args]
                            if "model" not in item
                        }
                    from .model_health import explicit_refusals

                    named_models = [
                        per_helper.get(task.get("name"), {}).get("model", model)
                        for task in tasks or [args]
                        if task.get("model", args.get("model")) is not None
                    ]
                    if named_models and (refusals := explicit_refusals(home, named_models, rows)):
                        _check_named_model_refusals(refusals)
                        original_call["model_refusals"] = refusals
                    if environment["mode"] == "managed":
                        # A stale snapshot cannot be fixed by waiting for the slot. Verify outside
                        # the registry lock. First-use provisioning still runs at the queue head.
                        pool = self._worker_pool(bundle)
                        if hasattr(pool, "_managed_resolution"):
                            from .cloud_worker_env import preflight, spawn_notice

                            offline = bool(environment.get("offline"))
                            selection = None if offline else preflight(pool, builds=True)
                            creates_configuration = spawn_notice(pool, selection, offline=offline)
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
        checked = None
        if (
            action == "spawn"
            and current
            and current.get("held_workspace")
            and current["owner"] == self.session
            and args.get("expected_generation_id")
            and current["status"] not in ACTIVE
        ):
            # A batch advances one workspace at a time. Verify the previous assignment
            # again before reserving a retry, exactly as before a named close.
            checked = rescue.outstanding(current)
            current = self._recollect(current)
        observers = []
        recovered = {}
        if action in ("adopt", "close"):
            with self.lock:
                if action == "adopt":
                    original = self._reload(path, args["expected_generation_id"])
                else:
                    original = self._load(path) if path.exists() else None
                if self.closed:
                    raise BridgeError("Session closed.", code="closed")
                if original:
                    self._check_generation(original, args)
                if (
                    original
                    and self.http_peer
                    and original["owner"] != self.session
                    and original["status"] in ("completed", "failed", "cancelled")
                    and not any(
                        original.get(k) for k in ("closing", "yielding", "recovering", "pending_turns", "adopting")
                    )
                ):
                    peer = self.http_peer(self, original["owner"])
                    if peer and not peer._has_collectors(original) and not peer._transfer_progress(original):
                        # Both sessions use this registry lock. Detach only this generation's
                        # idle bindings before the new owner can send or archive a worker.
                        if peer._pool and original["backend"] == "dots":
                            for helper in original["helpers"]:
                                peer._pool.release(
                                    worker_key(original, helper),
                                    archive=False,
                                    binding=original.get("workers", {}).get(helper),
                                )
                        self._own(original, ctx.http_client)
                        self._save(original)
                        self._keep_slot(original)
                orphan = original is not None and self._absent(original, OWNER_LOOK_S)
                if recovery and (not orphan or original.get("owner_recovery") != recovery):
                    return None
                if original and self._adoption_pending(original):
                    if action == "adopt" and self._has_collectors(original):
                        return self._adoption_poll(original)
                    raise BridgeError("Adoption is in progress.", code="busy", details=self._adoption_poll(original))
                if (orphan and self._has_collectors(original)) or (
                    action == "adopt"
                    and original
                    and original["owner"] != self.session
                    and self._transfer_progress(original, recovery_only=True)
                ):
                    # The dead owner and a live peer checkpointing its files have separate leases.
                    return self._adoption_poll(original)
                if orphan and action == "adopt":
                    token = secrets.token_hex(16)
                    lease = FileLock(str(self.root / (token + ".owner")), timeout=0)
                    lease.acquire()
                    self._admission_leases[path] = lease
                    original["adopting"] = token
                    _atomic_write_json(path, original)
                    self._changes.wake()
                retirement = self._retirements.get(original["id"]) if original else None
                if original and action == "close" and original["owner"] == self.session:
                    if "abandon" in args:
                        self._check_abandon(original, args)
                        checked = rescue.outstanding(original)
                    elif args.get("discard_unread"):
                        for number in original.get("recovering", {}):
                            if observer := self.jobs.get((name, int(number))):
                                observer[0].set()
                                observers.append(observer[1])
            for observer in observers:
                observer.join(timeout=1)
            if checked is not None:
                # Outside team.lock. Only the same generation, owner and fresh probes can authorize close.
                original = self._recollect(original)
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
            initial = original if action in ("adopt", "close") else current
            if action == "close" and initial and not path.exists():
                # Cleanup finished while admission was outside the lock. Replay only the sampled generation.
                args = dict(args, expected_generation_id=initial["id"])
                row = None
            else:
                row = self._reload(path, initial["id"]) if initial else self._load(path) if path.exists() else None
            if action == "send":
                if not row:
                    raise BridgeError(spec_mod.error_text("worker_closing"), code="worker_closing")
                self._check_send(row, args)
            if row and key and key in row["requests"] and (action == "spawn" or row["owner"] == self.session):
                return self._checked_replay(row, key, fingerprint, fields)
            if key:
                self._check_retired_key(name, key, fields)
                if row and key in row.get("request_hashes", {}) and row["request_hashes"][key] != fingerprint:
                    _key_conflict(row.get("request_fields", {}).get(key), fields)
            if files and row and action in ("spawn", "send"):
                retained_inputs.check_names(
                    row, [helper] if helper else row["helpers"], files, self.pending.get(name, {})
                )
            if any(batch == name for batch, _ in self._persisting.copy()):
                raise BridgeError("Retrying terminal persistence. Retry shortly.", code="busy")
            retry = None
            if row and key and args.get("expected_generation_id") and action in ("send", "spawn"):
                retry = next(
                    (
                        item
                        for item in rescue.observations(row, self.artifacts)
                        if item.get("unsent")
                        and not item["unsent"]["repeated"]
                        and item["unsent"]["tool"] == spec_mod.worker_tool(action)
                        and item["unsent"]["arguments"]["name"] == args["name"]
                        and item["unsent"]["arguments"].get("request_key") == key
                    ),
                    None,
                )
                if retry:
                    original_call.update(retry=True, retry_of=retry["turn"], member=retry["name"])
                    if action == "send" and not helper:
                        original_call["retry_members"] = list(row["helpers"])
            if action == "send":
                next_number = max(row["turn"], row.get("last_issued_turn", 0)) + 1
                row.setdefault("original_calls", {})[str(next_number)] = original_call
            if action == "spawn":
                if row and key and (retry or row.get("retry_spawn") == key):
                    next_number = max(row["turn"], row.get("last_issued_turn", 0)) + 1
                    if row["owner"] != self.session:
                        raise self._not_owner(row)
                    if row["status"] in ACTIVE or row.get("closing"):
                        raise BridgeError(
                            "A batch operation is still in progress.", code="busy", details=self._guidance(row)
                        )
                    only = None
                    if row.get("held_workspace"):
                        if checked is None or row != current or self._pending_work(row):
                            raise BridgeError(
                                "Workspace changed during retry.", code="busy", details=self._guidance(row)
                            )
                        if any(
                            "offset" in i
                            or any(i.get(k) for k in ("question", "uncertain", "unpublished", "unverified"))
                            for i in rescue.observations(row, self.artifacts)
                        ):
                            return self._view(row)
                        fresh = rescue.outstanding(row)
                        if any(fresh.get(k, 0) <= count for k, count in checked.items()):
                            raise ValidationError("Final workspace probe did not confirm absence.")
                        held = row["held_workspace"]
                        held["handoff"] = str(next_number)
                        held["absence"] = {
                            p: count for (n, h, p), count in fresh.items() if n == held["turn"] and h == held["name"]
                        }
                    if retry:
                        origin = row["original_calls"].get(str(retry["turn"]), {})
                        members = original_call.get("members", {})
                        target = retry["unsent"].get("member")
                        if target:
                            if len(tasks) != 1 or tasks[0]["name"] != target:
                                raise ValidationError("Supply only the named assignment for this member retry.")
                            expected = dict(retry["unsent"]["arguments"])
                            if expected.get("assignments"):
                                expected_task = dict(expected["assignments"][0])
                                expected["assignments"] = [expected_task]
                                for group, descriptors in retry["unsent"].get("attachments", {}).items():
                                    shared = group == "files"
                                    supplied = retry_inputs if shared else tasks[0]
                                    (expected if shared else expected_task)["files"] = (
                                        retained_inputs.verified_descriptors(
                                            row,
                                            retry["turn"],
                                            target,
                                            descriptors,
                                            supplied.get("files", ()),
                                            shared_digest=fields["files"] if shared else None,
                                        )
                                    )
                                shared_hashes, task_hashes = retry["unsent"].get("omitted_hashes", ({}, {}))
                                for digests, supplied, values in (
                                    (shared_hashes, retry_inputs, expected),
                                    (task_hashes, tasks[0], expected_task),
                                ):
                                    for field, digest in digests.items():
                                        if field not in supplied or _digest(supplied[field]) != digest:
                                            raise ValidationError("Supply the original member retry arguments.")
                                        values[field] = supplied[field]
                                if retry_inputs != expected:
                                    raise ValidationError(
                                        "Supply the member retry arguments and the original attachment digests."
                                    )
                            elif (
                                files
                                or "files" in origin.get("required", ())
                                or "files" in origin.get("members", {}).get(target, ())
                            ):
                                retained_inputs.verify_legacy_retry(
                                    row,
                                    retry["turn"],
                                    target,
                                    files,
                                    fields["files"],
                                    {item["path"] for item in retry_inputs.get("files", ())},
                                    "files" in origin.get("members", {}).get(target, ()),
                                )
                            members = {target: tasks[0].keys()}
                        if set(origin.get("required", ())) - args.keys() or any(
                            set(fields) - set(members.get(h, ()))
                            for h, fields in origin.get("members", {}).items()
                            if not target or h == target
                        ):
                            raise ValidationError("Supply all the original arguments, including assignment files.")
                        if row["helpers"] != [name]:
                            only = (
                                [target]
                                if target
                                else [
                                    item["name"]
                                    for item in rescue.observations(row, self.artifacts)
                                    if item["turn"] == retry["turn"]
                                    and (plan := item.get("unsent"))
                                    and plan["tool"] == "worker_spawn"
                                    and not plan["repeated"]
                                    and plan["arguments"].get("request_key")
                                    == retry["unsent"]["arguments"].get("request_key")
                                ]
                            )
                            if not target:
                                row["retry_inputs"] = dict(
                                    retry_inputs,
                                    assignments=[a for a in retry_inputs["assignments"] if a["name"] in only],
                                )
                            if not only:
                                raise ValidationError("No unsent assignments match this retry.")
                            original_call["retry_members"] = only
                            if set(only) == set(row["helpers"]):
                                only = None
                        row.setdefault("request_hashes", {})[key] = fingerprint
                        row.setdefault("request_fields", {})[key] = fields
                    self._room_for(len(only or row["helpers"]))
                    row.setdefault("original_calls", {})[str(next_number)] = dict(original_call, retry=True)
                    row.pop("retry_spawn", None)
                    row["requests"].append(key)
                    row.setdefault("send_receipts", {})[key] = {
                        **self._send_identity(row, only[0] if only and len(only) == 1 else None, next_number),
                        "turn": next_number,
                        "retry_spawn": True,
                    }
                    return self._start(
                        row,
                        args.get("prompt") or "",
                        bundle,
                        args.get("assignments"),
                        kind="spawn",
                        only=only,
                        files=files,
                        selection=selection,
                        queue_timeout_s=args.get("queue_timeout_s"),
                    )
                if row:
                    raise BridgeError(
                        self._name_taken(row),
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
                    request_hashes={replay_key: fingerprint},
                    request_fields={replay_key: fields},
                    original_calls={"1": original_call},
                    request_origins={key: dict(action="spawn", turn=1, name=name)} if key else {},
                    spawn_defaults={"effort": default_effort},
                    model=model,
                    effort=effort,
                    context_window=window if backend == "dots" else window or "default",
                    service_tier=args.get("service_tier"),
                )
                if backend == "dots" and configured_default_helpers:
                    row["configured_default_helpers"] = configured_default_helpers
                if backend == "dots" and "model" not in args:
                    row["omitted_models"] = {
                        task["name"]: {k: task.get(k, args.get(k)) for k in ("effort", "context_window")}
                        for task in args.get("assignments") or [args]
                        if "model" not in task
                    }
                if backend == "codex":
                    row["ephemeral_helpers"] = [
                        item["name"]
                        for item in args.get("assignments") or [args]
                        if item.get("ephemeral", args.get("ephemeral", False))
                    ]
                if substitution:
                    row["substitutions"] = {"1": substitution}
                    row["generation_substitutions"] = substitution.copy()
                    if len({receipt["default_substituted_to"] for receipt in substitution.values()}) == 1:
                        row["default_substitution"] = next(iter(substitution.values()))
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
                if creates_configuration:
                    row["creates_configuration"] = creates_configuration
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
                    # never existed is refused like worker_send's unknown name.
                    tomb = self._tombstone(name)
                    if tomb is None:
                        raise self._unknown(name, pinned="expected_generation_id" in args)
                    self._check_generation({"id": tomb["generation_id"]}, args)
                    return {
                        "name": name,
                        "status": "closed",
                        "already_closed": True,
                        "name_free": True,
                        "closed_at": tomb["closed_at"],
                        "generation_id": tomb["generation_id"],
                        "remote_archive": tomb.get("remote_archive") or "unknown",
                        **{
                            k: tomb[k]
                            for k in ("fork_warning", "fork_final", "follow_up", "dropped_turns", "superseded")
                            if k in tomb
                        },
                        **_routing({}),
                    }
                raise self._unknown(name)
            # worker_close adopts a worker whose owner process is gone (a fresh server of the same client).
            # An owner that was gone above does not come back, so its lock needs no second look.
            absent_before = action in ("adopt", "close") and (
                (orphan and row["owner"] == original["owner"]) or self._absent(row)
            )
            if action in ("adopt", "close") and (
                original is None or original["id"] != row["id"] or (absent_before and (not orphan or row != original))
            ):
                raise BridgeError("Worker changed during admission. Check worker_list.", code="busy")
            if recovered and not absent_before and row != original:
                raise BridgeError("Worker changed during recovery. Call worker_list.", code="busy")
            if absent_before:
                row.pop("adopting", None)
                orphaned = [int(n) for n in row.get("pending_turns", {})]
                if orphaned:
                    self._record_dropped(row, orphaned, "The owner exited before delivery.")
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
                for states in row.get("captures", {}).values():
                    for state in states.values():
                        state["active"] = False
                        state["workspace_reachable"] = None
                self._own(row, ctx.http_client)
                if row.get("captures"):
                    row["rescuing"] = True
            if row["owner"] != self.session:
                raise self._not_owner(row)
            if absent_before or recovered:
                for record in recovered.values():
                    self._store_recovery(row, record)
                self._save(row)
                for record in recovered.values():
                    if record["status"] == "running":
                        self._follow_recovery(row, record)
                self._keep_slot(row)
            if action == "adopt":
                view = self._view(row)
                if not absent_before and not recovered:
                    view["note"] = "Already yours: this session owns it; nothing changed."
                return view
            if action == "close" and not args.get("discard_unread"):
                for turn in row["turns"]:
                    if turn.get("unresolved"):
                        advice = self._turn_advice(row, turn, verbose=True)
                        advice.update(decisions.guidance(dict(self._facts(row), close_unresolved=True)))
                        return dict(
                            advice,
                            name=name,
                            generation_id=row["id"],
                            status="interrupted",
                            error_code="interrupted",
                            error="The interrupted submission remains unresolved.",
                        )
            if (
                action == "close"
                and args.get("discard_unread")
                and (
                    self._rescues.get(path) not in (None, threading.current_thread())
                    or self._has_collectors(row)
                    or any(thread.is_alive() for thread in observers)
                )
            ):
                if path in self._rescues and not row.get("inflight"):
                    self._discard_closes[row["id"]] = ctx
                for key, stop in self._capturing.copy().items():
                    if key[0] == row["id"]:
                        stop.set()
                return dict(
                    self._adoption_poll(row, discard=True),
                    retry_advice="Collection is draining. Repeat this generation's close to verify discard.",
                )
            if action == "close" and "abandon" in args:
                decision = self._capture_view(row)
                fresh = rescue.outstanding(row)
                if checked and (not fresh or fresh.keys() != checked.keys()):
                    return self._project(row, dict(name=name, generation_id=row["id"], status=row["status"]) | decision)
                if checked is None or any(fresh[k] <= count for k, count in checked.items()) or row != original:
                    raise ValidationError("The worker changed or the final probe failed. Keep this generation open.")
                self._check_abandon(row, args)
            elif action == "close" and not args.get("discard_unread"):
                capture = self._capture_state(row)
                if capture.get("phase") == "capture" or (row.get("captures") and self._pending_work(row)):
                    return dict(
                        name=name,
                        generation_id=row["id"],
                        status="running",
                        available=False,
                        retry_after_s=2,
                        capture=capture.get("capture"),
                        **self._guidance(row),
                    )
                items = list(rescue.observations(row, self.artifacts))
                state = self._delivery_state(row, items=items)
                if state["unread"] and any("offset" in i or i.get("unpublished") for i in items):
                    # Preserve a close request while ordinary final results drain.
                    # A pending task, question or repair may still require a send.
                    if not self._pending_work(row) and not any(
                        i.get("question") or i.get("text_missing") or i.get("unsent") for i in items
                    ):
                        row["closing"] = True
                        self._save(row)
                    return dict(
                        capture,
                        name=name,
                        generation_id=row["id"],
                        status="unread_results",
                        name_free=False,
                        **state,
                        **self._guidance(row),
                    )
                if capture.get("outputs_incomplete"):
                    return dict(capture, name=name, generation_id=row["id"], **self._guidance(row))
            if action == "close" and row.get("recovering"):
                if not args.get("discard_unread"):
                    return dict(
                        name=name,
                        generation_id=row["id"],
                        status="running",
                        remote_cancel="unavailable",
                        **self._guidance(row),
                        retry_advice="Recovery still tracks remote work. Call worker_wait before closing.",
                    )
                if any((name, int(n)) in self.jobs for n in row["recovering"]):
                    return self._adoption_poll(row, discard=True)
                for number in row.pop("recovering"):
                    job = (name, int(number))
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
                        **self._guidance(row),
                        retry_advice="Some members have uncertain outcomes while work remains. "
                        "Call worker_wait before closing. Use discard_unread=true to stop now.",
                    )
            if action == "close":
                if any(generation == row["id"] for generation, _ in self._archiving_members):
                    raise BridgeError("Member archive in progress. Retry worker_close.", code="busy")
                row["closing"] = True
            if action == "close" and row["id"] in self._retirements:
                self._save(row)
                return {
                    "name": name,
                    "status": "cleanup_pending",
                    "remote_archive": "pending",
                    "error_code": "cleanup_pending",
                    "retry_after_s": 2,
                    "retry_advice": "The cancelled input request is finishing. Retry worker_close in 2 seconds.",
                    **self._guidance(row, discard=bool(args.get("discard_unread"))),
                    **_routing(row),
                }
            if row.get("yielding"):
                raise BridgeError("Releasing the managed container. Retry shortly.", code="busy")
            if action == "send":
                if row.get("recovering"):
                    raise BridgeError("Recovery is in progress.", code="busy", details=self._guidance(row))
                self._check_history(row, helper)
                row.setdefault("request_hashes", {})[replay_key] = fingerprint
                row.setdefault("request_fields", {})[replay_key] = fields
                if key:
                    row["requests"].append(key)
            if row["status"] in ACTIVE:
                if action == "close":
                    dropped = self._drop_pending(row, "The worker is closing.", requested=True)
                    if dropped:
                        row["dropped_turns"] = dropped
                else:
                    if row.get("assignment_status") and len(row["helpers"]) > 1:
                        raise BridgeError(
                            "The managed batch is active.",
                            code="worker_lost",
                            details=self._guidance(row),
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
                            **self._send_identity(row, helper, max(n for n, _ in controls.values())),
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
                                    latest = self._reload(path, row["id"])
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
                            with self.lock:
                                latest = self._reload(path, row["id"])
                                if key:
                                    latest["send_receipts"][key] = receipt
                                    self._save(latest)
                            return {
                                **receipt,
                                **_routing(row),
                                **self._guidance(latest),
                                "status": "running" if modes == {"steered"} else "check_delivery",
                            }

                        return dispatch
                    if check_steer_limit:
                        dot_limits.admit(self.root.parent.parent)
                    if (
                        helper
                        and args.get("interrupt")
                        and any(
                            job[0] == name and helper in active and len(active) > 1 and job not in self._member_stops
                            for job, (_, _, active) in self.jobs.items()
                        )
                    ):
                        raise BridgeError(
                            "This backend shares cancellation across assignments.",
                            code="busy",
                            details=self._guidance(row),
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
                            "One follow-up is already queued. interrupt=true would replace it and stop active work.",
                            code="busy",
                            details=dict(
                                self._guidance(row),
                                retryable=True,
                                retry_safe=True,
                                request_key_reusable=True,
                            ),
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
                    timer = threading.Timer(limit, self._expire_pending, (name, helper, number, row["id"]))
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
                    info["arguments"] = {
                        k: args[k]
                        for k in ("queue_timeout_s", "timeout_s", "interrupt", "steer", "root_index")
                        if k in args
                    }
                    info["required"] = [k for k in ("files", "outputs", "expected_generation_id") if k in args]
                    row.setdefault("pending_queue", {})[str(number)] = info
                    # Retain the queue receipt separately from the sanitized original call.
                    row.setdefault("pending_turns", {})[str(number)] = [helper] if helper else row["helpers"]
                    receipt = {**self._send_identity(row, helper, number), "turn": number, "generation_id": row["id"]}
                    receipt.update(self._queued_selection(row, number, helper))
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
                        return {
                            **receipt,
                            **_routing(row),
                            "status": "queued",
                            **self._followup_view(info),
                            **self._guidance(row),
                        }
                if helper is None:
                    row.update(status="stopping", phase="interrupt requested")
                self._signal_stop(row, helper)
                if action == "send":
                    self.pending[name] = pending
                    timer.start()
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
                        name_free=False,
                        retry_advice="Names free after archive. Repeat worker_close to verify.",
                    )
                    if args.get("discard_unread"):
                        self._discard_closes[row["id"]] = ctx
                    else:
                        out["retry_advice"] = "Read remaining results, then repeat worker_close to free names."
                    if row.get("dropped_turns"):
                        out.update(self._closed_followups(row))
                else:
                    # An interrupt stops the running turn; the worker stays open and the message runs next.
                    out.update(receipt)
                    out.update(self._followup_view(info))
                    out.update(follow_up="queued", retry_advice="worker_wait for the follow-up's answer.")
                    if replaced:
                        out["replaced_queued_follow_up"] = True
                out.update(self._guidance(row))
                return out
            if action == "send":
                if check_steer_limit:
                    dot_limits.admit(self.root.parent.parent)
                if row["status"] == "cleanup_pending":
                    raise BridgeError("Archive unconfirmed.", code="cleanup_pending", details=self._guidance(row))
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
            state = self._delivery_state(row)
            if state["unread"] and not args.get("discard_unread"):
                self._save(row)
                return dict(
                    name=name,
                    generation_id=row["id"],
                    status="unread_results",
                    name_free=False,
                    **state,
                    **self._guidance(row),
                    remote_archive=row.get("cancel_archive")
                    or row.get("released", {}).get("remote_archive", "pending"),
                    **({"container": row["released"]["container"]} if row.get("released", {}).get("container") else {}),
                    retry_advice=(
                        "These turns await delivery. Call worker_wait or worker_result with ack=true. "
                        "Then repeat worker_close."
                    ),
                    **_routing(row),
                )
            if args.get("abandon"):
                row["abandoned_outputs"] = args["abandon"]
                for plans in row["captures"].values():
                    for plan in plans.values():
                        paths = [p for p in plan["paths"] if p in args["abandon"] and p not in plan.get("items", {})]
                        if paths:
                            plan["abandoned"] = paths
            if args.get("discard_unread"):
                row["discard_outputs"] = True
            row.update(status="archiving", phase="archiving")
            self._save(row)

        # One slow remote archive must not block the profile's entire inbox.
        threads = sorted({t for t in [row.get("thread_id"), *(row.get("threads") or {}).values()] if t})
        archive = "confirmed" if threads else "not_needed"
        container = tailnet = None
        missing_target = False
        settled = {}
        try:
            # Without a sign-in a worker of a failed first turn must still close.
            bundle = None if (local := rescue.never_remote(row, row["helpers"])) else self.clients()
            # Forks may exist even when the first turn failed, so release by key whenever workers were tried.
            if local:
                archive = "not_needed"
            elif row.get("backend") == "dots" and row.get("route") != ROUTE_COORDINATOR and not row.get("dot_receipt"):
                managed = (row.get("environment") or {}).get("mode") == "managed"
                released = release_dot_workers(
                    self._worker_pool(bundle),
                    row,
                    verify_container_s=CONTAINER_STOP_WAIT_S if managed else 0.0,
                    **({"slot_passed_on": True} if managed and self._slot_passed_on(row) else {}),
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
                    pool = self._worker_pool(bundle)
                    if (
                        managed
                        and earlier == "confirmed"
                        and not released.get("reservation")
                        and hasattr(pool, "_row")
                        and not any(pool._row(key_hash(worker_key(row, helper))) for helper in row["helpers"])
                    ):
                        # The pool forgets an archived container worker only after it verified the stop and
                        # returned the account reservation. The state saved here predates that.
                        container = "stopped"
                if (
                    managed
                    and not container
                    and archive in ("not_needed", "confirmed")
                    and not released.get("reservation")
                ):
                    # release_dot_workers checked the account reservation by worker key.
                    # A confirmed archive of an unregistered fork needs no stop receipt.
                    pool = self._worker_pool(bundle)
                    if (
                        not row.get("workers")
                        and not row.get("container_started_s")
                        and not row.get("inflight")
                        and row["helpers"] == [name]
                        and row.get("turns")
                        and all(rescue.rejected(t, name) for t in row["turns"])
                        and hasattr(pool, "_row")
                        and not pool._row(key_hash(worker_key(row, name)))
                    ):
                        container = "not_provisioned"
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
                    raise BridgeError("Dot worker archive unconfirmed. Retry worker_close.", code="cleanup_pending")
                if archive == "not_needed" and row.get("cancel_archive") in ("confirmed", "failed", "unknown"):
                    # The forks were archived when the first turn was cancelled during their creation.
                    archive = row["cancel_archive"]
            else:
                for tid in threads:
                    if tid in row.get("archived_threads", ()):
                        continue
                    bundle.asb.archive_thread(tid)
                    # Close can be retried after a later member fails to archive.
                    with self.lock:
                        current = self._reload(path, row["id"])
                        current.setdefault("archived_threads", []).append(tid)
                        self._save(current)
        except Exception:
            with self.lock:
                current = self._reload(path, row["id"])
                if current["owner"] != self.session:
                    raise self._not_owner(current) from None
                current.update(status="cleanup_pending", phase="retry archive")
                self._save(current)
            raise
        # A later lookup of known bindings cannot settle a lost creation reply.
        previous = row.get("released") or {}
        if (previous.get("remote_archive") == "unknown" and not settled.get("settled_forks")) or row.get(
            "cancel_archive"
        ) == "unknown":
            archive = "unknown"
        # A lost direct Fork reply needs no worker slot. The durable janitor
        # queue outlives this generation and is independent of name reuse.
        deferred = False
        if archive in ("pending", "ambiguous") and settled.get("cleanup_refs") and not container:
            deferred = self._fork_journal().defer(settled["cleanup_refs"], _digest(self._custody()), name, row["id"])
        fork_final = bool(settled.get("fork_final")) and archive == settled.get("remote_archive")
        pending_archive = archive not in ("confirmed", "not_needed") and not (fork_final or deferred)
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
            current = self._reload(path, row["id"])
            if current["owner"] != self.session:
                raise self._not_owner(current)
            pending_stop = (
                pending_archive
                or pending_slot
                or container
                and any(state in ("stopping", "still_running", "unverified") for state in container.split(","))
            )
            receipt = {
                "name": name,
                "generation_id": row["id"],
                **({"abandoned_outputs": row["abandoned_outputs"]} if row.get("abandoned_outputs") else {}),
                **self._closed_followups(row),
                "status": "cleanup_pending" if pending_stop else "closed",
                "name_free": not pending_stop,
                **(
                    {
                        "error_code": "cleanup_pending",
                        "retry_after_s": int(FORK_SETTLE_S),
                        "retry_advice": "The bridge cannot confirm fork or slot cleanup yet. "
                        f"Retry worker_close in {int(FORK_SETTLE_S)} seconds.",
                        **decisions.guidance(dict(name=name, id=row["id"], retire=True)),
                    }
                    if archive == "pending" and not deferred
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
                    if fork_final and not deferred
                    else {
                        "fork_final": False,
                        "fork_warning": "The bridge will recheck the fork. See worker_list fork_cleanup.",
                    }
                    if deferred
                    else {}
                ),
                **({"container": container} if container else {}),
                **(self._setup_container(row) if container in (None, "not_provisioned") else {}),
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
                # A later close may settle the account reservation. Preserve the
                # negative admission evidence required to verify that close.
                rejected_job = (
                    row["helpers"] == [name]
                    and row.get("turns")
                    and all(rescue.rejected(t, name) for t in row["turns"])
                )
                if pending_archive and not rejected_job:
                    current["closed_followups"] = self._closed_followups(row)
                    keep = {
                        "closed_followups",
                        "v",
                        "id",
                        "name",
                        "created_at",
                        "turn",
                        "helpers",
                        "released_names",
                        "backend",
                        "route",
                        "workers",
                        "environment",
                        "slot_owner",
                        "slot_id",
                        "discard_outputs",
                        "abandoned_outputs",
                        "captures",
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
                        "cleanup_since",
                        "request_hashes",
                        "request_fields",
                    }
                    retained_inputs.drop(self.root, current)
                    current = {k: v for k, v in current.items() if k in keep}
                    current.update(turns=[], requests=[], workspace="off")
                    self.artifacts.drop(row["id"])
                    self._activity.pop(name, None)
                self._save(current)
            else:
                try:
                    retained_inputs.drop(self.root, current)
                    self._bury(row, receipt)
                except BridgeError:
                    current.update(
                        status="cleanup_pending",
                        phase="retry close receipt",
                        released={"remote_archive": archive, "container": container},
                    )
                    self._save(current)
                    raise
                self._forget(row, receipt)
            return dict(receipt)

    def _forget(self, row, receipt):
        """Drop a buried record. Its tombstone and this receipt answer a repeated close."""
        name = row["name"]
        self._path(name).unlink()
        self._activity.pop(name, None)
        self.artifacts.drop(row["id"])
        self._changes.wake()
        self.batch_members.pop(name, None)
        self.closed_names.update([name, *(row.get("helpers") or [])])
        self.close_receipts[name] = receipt

    # --- pending cleanup ---

    def _start_cleaner(self):
        with self._cleaner_lock:
            if self._cleaner is None and self.pool_factory is None and not self._shutdown.is_set():
                self._cleaner = threading.Thread(target=self._cleanup_loop, name="worker-cleanup", daemon=True)
                self._cleaner.start()

    def _cleanup_loop(self):
        while not self._shutdown.is_set():
            self._cleanup_due.clear()
            try:
                wait = self._reconcile_cleanup()
            except Exception as exc:  # noqa: BLE001 - one failed pass must not end the checks
                _log.warning("Worker cleanup pass failed (%s).", getattr(exc, "code", type(exc).__name__))
                wait = CLEANUP_RETRY_S[-1]
            if not self._shutdown.is_set():
                self._cleanup_due.wait(wait)

    def _reconcile_cleanup(self):
        """Repeat due cleanups of this session and of exited owners. Returns the wait until the next one."""
        now = time.monotonic()
        retries, self._cleanup_retries = self._cleanup_retries, {}
        for row in self._rows():
            if row["owner"] == self.session:
                if row["status"] != "cleanup_pending" and not row.get("closing_members"):
                    continue
            elif (
                (row["status"] not in ("cleanup_pending", "archiving") and not row.get("closing_members"))
                or not self._absent(row)
                or self._adoption_pending(row)
            ):
                continue
            due, attempt = retries.get(row["id"], (now + CLEANUP_RETRY_S[0], 0))
            if now >= due and not self._shutdown.is_set():
                attempt += 1
                # A process that starts after a long pause first gives the service its chance.
                last = attempt >= len(CLEANUP_RETRY_S)
                due = time.monotonic() + CLEANUP_RETRY_S[min(attempt, len(CLEANUP_RETRY_S) - 1)]
                try:
                    self._retry_cleanup(row, last)
                except (BridgeError, OSError, CancelledError) as exc:
                    _log.info("Worker cleanup pending (%s).", getattr(exc, "code", type(exc).__name__))
            self._cleanup_retries[row["id"]] = due, attempt
        waits = [due - time.monotonic() for due, _ in self._cleanup_retries.values()]
        return max(0.05, min([*waits, CLEANUP_RETRY_S[-1]]))

    def _retry_cleanup(self, row, last):
        name = row["name"]
        if row["status"] not in ("cleanup_pending", "archiving"):
            # Members of an open batch that a caller asked to close.
            if not row.get("inflight"):
                self._finish_closes(row, list(row["closing_members"]))
                if last:
                    self._give_up_members(row)
            return
        if self._running(name) or row["id"] in self._retirements:
            return
        since = row.get("cleanup_since")
        if since is None:
            # Saved by an earlier release. Its time to give up starts now.
            with self.lock:
                current = self._reload(self._path(name), row["id"])
                if current == row:
                    current["cleanup_since"] = time.time()
                    _atomic_write_json(self._path(name), current)
            return
        expired = last and time.time() - since >= CLEANUP_GIVE_UP_S
        # Only a caller's close may end a record, and never one with an answer nobody read.
        if row.get("closing") and (row.get("discard_outputs") or not self._delivery_state(row)["unread"]):
            ctx = SimpleNamespace(
                http_client=(self.host, self.version) if self.http else None,
                cancel_event=self._shutdown,
                progress_token=None,
            )
            args = dict(name=name, expected_generation_id=row["id"])
            if row.get("discard_outputs"):
                args["discard_unread"] = True
            try:
                self._dispatch("close", args, ctx)
            except (BridgeError, OSError):
                if not expired:
                    raise
            if expired and self._path(name).exists():
                self._give_up_close(row)
        elif row["owner"] == self.session or expired:
            self._settle_release(row, expired)

    def _give_up_members(self, row):
        with self.lock:
            current = self._reload(self._path(row["name"]), row["id"])
            if current["owner"] != row["owner"] or current.get("closing") or current.get("inflight"):
                return
            for name, state in list(current.get("member_cleanup", {}).items()):
                if (
                    time.time() - state["since"] < CLEANUP_GIVE_UP_S
                    or name not in current.get("closing_members", {})
                    or (row["id"], name) in self._archiving_members
                    or (not current["closing_members"][name] and self._delivery_state(current, name)["unread"])
                ):
                    continue
                archive = state.get("remote_archive", "unknown")
                self._release_name(current, name, "closed", archive, fork_final=True, fork_warning=CLEANUP_GIVEN_UP)
                _log.warning("Member cleanup ended without proof after %s s.", CLEANUP_GIVE_UP_S)

    def _give_up_close(self, row):
        with self.lock:
            current = self._reload(self._path(row["name"]), row["id"])
            if current["status"] != "cleanup_pending" or current["owner"] not in (row["owner"], self.session):
                return
            released = current.get("released") or {}
            receipt = {
                "name": row["name"],
                "generation_id": row["id"],
                **self._closed_followups(current),
                "status": "closed",
                "name_free": True,
                **_routing(current),
                "remote_archive": released.get("remote_archive") or "unknown",
                **({"container": released["container"]} if released.get("container") else {}),
                "fork_final": True,
                "fork_warning": CLEANUP_GIVEN_UP,
            }
            retained_inputs.drop(self.root, current)
            self._bury(current, receipt)
            self._forget(current, receipt)
        _log.warning("Worker cleanup ended without proof after %s s.", CLEANUP_GIVE_UP_S)

    def _settle_release(self, row, expired):
        """Finish the release of a worker that nobody asked to close. Its answers stay readable."""
        released = row.get("released") or {}
        if row["owner"] == self.session:
            try:
                released = self._release_managed(self._worker_pool(self.clients()), row)
            except BridgeError as exc:
                if exc.code != "cleanup_pending":
                    raise
                released = {**exc.details, "slot": "cleanup_pending"}
        if released.get("slot") != "released" and not expired:
            return
        with self.lock:
            current = self._reload(self._path(row["name"]), row["id"])
            if any(current.get(k) != row.get(k) for k in ("owner", "turn", "workers", "status")):
                return
            status = current["turns"][-1]["status"] if current["turns"] else "interrupted"
            current.update(status=status, phase=status, released=released, released_s=time.time())
            if released.get("slot") != "released":
                current["note"] = CLEANUP_GIVEN_UP
            self._save(current)

    @staticmethod
    def _stop_advice(container, missing_target=False):
        if missing_target:
            return {
                "error_code": "cleanup_pending",
                "reconciliation_required": True,
                "retry_advice": (
                    "The archived worker has no verified container attachment. Retry worker_close once. "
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
            "retry_advice": f"{reason} Retry worker_close in 30 seconds. If it persists beyond 5 minutes, "
            "check the cloud environment service or contact support with the worker name and close time.",
        }

    def close(self):
        try:
            try:
                with self.lock.acquire(timeout=PERSIST_TIMEOUT_S):
                    self.closed = True
                    self._shutdown.set()
            except (OSError, Timeout):
                # Registry outages must not prevent the local shutdown fence.
                self.closed = True
                self._shutdown.set()
            rescues = list(self._rescues.copy().values())
            for stop in self._capturing.copy().values():
                stop.set()
            self._close_jobs()
            for thread in rescues:
                thread.join()
            with self._drained:
                self._drained.wait_for(lambda: not self._capturing)
            if self._idle_thread:
                self._idle_thread.join()
            self._cleanup_due.set()
            if self._cleaner:
                # A late attempt finds the session closed. The next session repeats it.
                self._cleaner.join(CONTAINER_STOP_WAIT_S + 5)
            for transfer in self._transfers.values():
                transfer.join()
            with self._pool_lock:
                pool, self._pool = self._pool, None
            if pool is not None:
                # A blob can disappear after collection. Recheck before releasing a managed slot.
                if self.lease.is_locked and hasattr(pool, "pending_outputs"):
                    try:
                        with self.lock.acquire(timeout=PERSIST_TIMEOUT_S):
                            for row in self._rows():
                                if row["owner"] == self.session and row.get("captures"):
                                    for helper in row["helpers"]:
                                        if self._capture_view(row, helper=helper).get("outputs_incomplete"):
                                            pool.pending_outputs.add(worker_key(row, helper))
                    except (Timeout, OSError, BridgeError):
                        # Without proof of delivery, detach every managed session.
                        pool.pending_outputs.update(getattr(pool, "_sessions", {}))
                pool.close(keep_adoptable=True)
        finally:
            self.artifacts.drop()
            # An adopter must see the detached pool bindings before the lease becomes free.
            if self.lease.is_locked:
                try:
                    with self.lock.acquire(timeout=PERSIST_TIMEOUT_S):
                        self.lease.release()
                        (self.root / (self.session + ".owner")).unlink(missing_ok=True)
                except (Timeout, OSError):
                    self.lease.release()

    def stop_queued(self):
        """Under team.lock, cancel unstarted tickets while active workers drain."""
        for (name, number), (stop, thread, _) in self.jobs.copy().items():
            row = self._reload(self._path(name), thread.generation_id)
            if str(number) in row.get("recovering", {}):
                stop.set()
            if row["status"] == "queued":
                stop.set()
                self._drop_pending(row, "The MCP server is closing.")

    def _close_jobs(self):
        while True:
            try:
                with self.lock.acquire(timeout=PERSIST_TIMEOUT_S):
                    self.stop_queued()
            except (Timeout, OSError, BridgeError):
                for stop, _, _ in self.jobs.copy().values():
                    stop.set()
            threads = [t for _, t, _ in self.jobs.copy().values() if t.is_alive()]
            threads.extend(self._retirements.copy().values())
            threads.extend(self._finishing_closes.copy())
            if not self.jobs and not self._persisting and not self._retirements and not self._finishing_closes:
                self.closed = True
                break
            if not threads:
                # The scheduler still owns cancelled tickets awaiting terminal persistence.
                time.sleep(0.05)
            for thread in threads:
                thread.join(timeout=1)
