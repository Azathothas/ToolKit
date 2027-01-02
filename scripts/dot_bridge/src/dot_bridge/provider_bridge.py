# SPDX-License-Identifier: 0BSD
"""Provider bridge: OpenAI-style requests onto one persistent worker per conversation.

A client (Codex, any Responses or Chat Completions harness) replays its whole conversation on
every request. This module turns that into incremental worker turns:

* Binding. A conversation is bound to one worker key = (principal, conversation id, agent, lane).
  Use an explicit thread or session header, turn metadata, a stored previous response,
  the history-prefix index (stateless clients), else a new one-shot binding.
* Delta. A binding stores a hash per delivered conversation item. A request whose items start
  with that prefix delivers only the suffix. Echoes of what the worker produced (its messages and
  tool calls) are recognised by call id and text hash and are never delivered back to it.
* Tool loop. Each worker tool call becomes a client `function_call` / `custom_tool_call` with a
  fresh call id. The client's `*_call_output` is routed by that call id to the paused turn, which
  then streams on into the follow-up HTTP response.
* Generations. A prefix mismatch (edit, rewind, compaction) or a worker that no longer holds the
  delivered history starts a fresh worker bootstrapped with a transcript of the whole input.
  After restart, only verified pauses can take tool replies on the original turn.

Only hashes, opaque call ids and tool names are persisted (`$CODEX_HOME/.dot_bridge/bindings/`).
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import logging
import math
import re
import secrets
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import Any

import httpx
from filelock import Timeout

from .fileio import _ensure_private_dir, read_shared, settled
from .profile_locks import FileLock
from . import dot_limits, replay, rpc_log
from .analytics import estimate_tokens
from .artifacts import FileScope
from .asb import (
    ADMISSION_OUTCOMES,
    CLOUD_BUILTIN_NAMESPACES,
    CLOUD_BUILTIN_TOOL_NAMES,
    LOCAL_TOOL_PREFIX,
    RPC_METHODS,
    TERMINAL_TURN_STATES,
    TOOL_SETTLE_S,
    TURN_AWAITING_TOOLS,
    ToolCall,
    TurnEvent,
    add_usage,
    checked_input,
    max_context_window,
    rejected_before_commit,
)
from .cloud_env import (
    DOT_WORKSPACE_REFUSAL,
    ENVIRONMENT_MODES,
    NONE,
    WORKER_ENVIRONMENT_MODES,
    EnvironmentSpec,
    EnvironmentUnsupported,
    validate_pc_root,
)
from .credits import billing_of, require_codex_credits
from .errors import (
    CLOUD_ENV_BUSY_RETRY_S,
    UPSTREAM_GENERIC_CODES,
    AsbRpcError,
    PolicyRefusal,
    AuthError,
    BridgeError,
    CloudEnvBusyError,
    CloudEnvExpiredError,
    CloudEnvOfflineError,
    ThreadNotFoundError,
    UsageLimitExceededError,
    ValidationError,
    upstream_status,
)
from .media import DEFAULT_HISTORY_BYTES, MediaBudget, MediaError, MediaPart, newest_media, normalize_parts, text_part
from .responses import CLIENT_TOOL_POLICY, reject_media_envelope
from .sessions import _atomic_write_json, parse_context_window_arg
from .worker_plane import ClientToolPolicy, DotWorkerLimitError, key_hash, short_hash

log = logging.getLogger(__name__)

BINDING_SCHEMA_VERSION = 1
HASH_LEN = 24
ROUTE_WORKER = "dot_worker"
ROUTE_ROOM = "room"
ROUTE_SUBAGENT = "subagent"
PLANES = ("worker", "room", "subagent")
# A fallback never spends Codex credits (credits.py), so `subagent` is not a fallback plane.
FALLBACK_PLANES = ("none", "room")
PLANE_ORIGINS = {"worker": "fork", "subagent": "prewarm"}
BINDING_KINDS = ("header", "cache_key", "previous_response", "prefix", "one_shot")
ENVIRONMENTS = ENVIRONMENT_MODES
# Legacy suffix. Tag-safe picker aliases resolve after the upstream catalog is known.
CLOUD_MODEL_SUFFIX = "@cloud"
# A managed binding holds the account's fork slot, so it is released sooner when idle.
MANAGED_BINDING_TTL_S = 1800.0
CLOUD_ENV_ERRORS: dict[str, type[BridgeError]] = {
    "cloud_env_busy": CloudEnvBusyError,
    "cloud_env_expired": CloudEnvExpiredError,
    "cloud_env_offline": CloudEnvOfflineError,
}
# The Messages API turns a second result of a call into a user message. The mark names its call and status.
LATER_RESULT = "later_result"
# Item fields that differ between two serialisations of the same item.
VOLATILE_ITEM_KEYS = frozenset({"id", "status", "encrypted_content", LATER_RESULT})
OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})
CALL_TYPES = frozenset({"function_call", "custom_tool_call"})
IMAGE_NOTICE = "[Empty image placeholder]"
# A bootstrap transcript is budgeted against the worker's token window: share x effective window x
# chars per token. 3 chars per token is the pessimistic end for code and JSON (prose runs nearer 4), so
# an under-estimate costs only older history, never a context overflow.
TRANSCRIPT_CHARS_PER_TOKEN = 3
DEFAULT_TRANSCRIPT_WINDOW_SHARE = 0.5
TRANSCRIPT_WINDOW_SHARE_LIMITS = (0.05, 0.9)
# Never budget below this; a tiny or unknown window still gets a useful tail of the conversation.
TRANSCRIPT_MIN_CHARS = 60_000
TRANSCRIPT_EFFECTIVE_WINDOW_PERCENT = 95
MAX_EMITTED_TEXTS = 256
MAX_EMITTED_CALLS = 512
MAX_ANSWER_PROOFS = 2 * MAX_EMITTED_CALLS
BINDING_LOCK_TIMEOUT_S = 30.0
ORPHAN_GRACE_S = 5.0
RECORD_WAIT_S = 2.0  # A cleaner in another gateway holds a record while it archives the worker.
HAND_OVER_WAIT_S = 3.0
# How long a used worker may list no turn before the conversation goes on with a new one.
UNLISTED_WAITS_S = (0.5, 1.0, 2.0)
PAUSE_WAIT_S = 5.0
# The service usually confirms a tool result within a second. Without a reply after this time, and a second more for
# each 100 KB, the outcome is unknown. The time stays below UNCERTAIN_S, so that a repeat of the request can still
# find the open call and send the result again. After 60 s, the limit of other requests, repeats got a new thread.
TOOL_REPLY_S = 15.0
TOOL_REPLY_BYTES_S = 100_000
# An unproven outcome of a tool result may block its conversation this long. Then the gateway rebuilds it.
UNCERTAIN_S = replay.MAX_UNCERTAIN_S
# One request waits so long for the open call of a known turn whose result may not have arrived.
DELIVERY_WAIT_S = 45
# A new reader repeats older output at its start. What comes later is new.
REPLAY_S = 10
# The service takes results of this size. If it refuses a smaller one, the size is not the reason.
OVERSIZE_FLOOR = 1 << 20
# New threads that one request may use, each after its own lost submission.
MAX_REBUILDS = 3
# So many turns in a row that the service ends with an error make a thread useless for its conversation.
BROKEN_THREAD_TURNS = 2
# A new Attach shows the open tool calls of a turn within this time.
ATTACH_WAIT_S = 2.0
# Everything that the new reader queued before this signal is older than its Attach.
REPLAY_END = "replay_end"
# Idle seconds before the bridge archives a binding's worker. Stateless bindings are cheap to lose.
BINDING_TTL_S = {"header": 86400.0, "cache_key": 86400.0, "previous_response": 3600.0, "prefix": 1800.0}
DEFAULT_BINDING_TTL_S = 1800.0
SWEEP_INTERVAL_S = 60.0
# Archive RPCs one janitor pass may make; the rest wait for the next pass, so one pass stays short.
SWEEP_MAX_RELEASES = 8
MAX_MEMORY_BINDINGS = 512
MAX_RESPONSE_ROWS = 4096
CONFIRM_WAIT_S = 20.0

INSTRUCTIONS_ONLY_TURN = (
    "The client changed its instructions and sent no new request. Follow the new instructions from now on. "
    "Do not repeat work that you already did. Answer in one short sentence."
)
BRIDGE_PREAMBLE = (
    "This session has no computer to attach and needs none. Every earlier rule about attaching a computer, "
    "an environment or a workspace to the worker (for example with environment_management) does not apply here. "
    "Follow each client tool's declared prerequisites. "
    "Use only registered client tools for files, commands and delegation. If none are registered, answer "
    "without using tools. Never execute work on the worker's own "
    "shell, filesystem, environment or agents. No cloud attachment is needed. "
    "The outer tool dispatcher is permitted as transport for client calls. "
    f"{CLIENT_TOOL_POLICY}"
)


def client_routes(tools: list[dict[str, Any]]) -> str:
    from .worker_plane import map_tools

    _, meta, _ = map_tools(tools)
    names = sorted(
        f"{ns}__{name}" if ns else name
        for name, ns in meta
        if re.fullmatch(r"[A-Za-z0-9_-]+", name) and (not ns or re.fullmatch(r"[A-Za-z0-9_-]+", ns))
    )
    if not names:
        return "No client tools are registered."
    note = "The registered client tools are connected and ready to use. Call them directly. "
    if any(
        (ns is None and name in {"shell", "exec_command", "read_file", "write_file", "exec"})
        or (ns == "functions" and name == "exec")
        for name, ns, _ in meta.values()
    ):
        note += "A local shell or file tool among them works on the user's own machine. "
    note += "Client tool names in the dispatcher: " + ", ".join(names) + "."
    for name in ("local__functions__exec", "local__exec"):
        if name in names:
            note += (
                f" Client Code Mode is active. Call tools.{name}({{input: javascript}}) through the outer "
                'dispatcher. For a client shell use input such as text(await tools.exec_command({cmd:"pwd"})). '
                "Nested names belong to the client. Use its wait tool for yielded cells when available."
            )
            wait_name = name.removesuffix("exec") + "wait"
            if wait_name in names:
                note += f" Resume a yielded cell via tools.{wait_name}({{cell_id: id}})."
            break
    else:
        note += " Call the listed client tools directly using their declared arguments."
    return note


TOOL_REQUIRED_NOTE = "You must answer this turn with a call to one of the client tools."


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _lower_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    items = headers.items() if hasattr(headers, "items") else []
    return {str(k).lower(): str(v) for k, v in items}


# --- item normalisation, hashing and rendering ---


def as_item(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": raw}]}
    if not isinstance(raw, dict):
        raise ValidationError("Each input item must be an object or a string.")
    if "type" not in raw and "role" in raw:
        return {"type": "message", **raw}
    return raw


def _is_instruction(item: dict[str, Any]) -> bool:
    return item.get("type") == "message" and item.get("role") in ("developer", "system")


class _MediaItem(dict):
    """Portable Responses item for pool replay with a request-local validated snapshot."""

    def __init__(self, item: dict, key: str, parts: list[MediaPart]):
        super().__init__(item)
        self.parts = tuple(parts)
        self[key] = [part.to_input() for part in parts]


class _RequestPictures:
    """Finish staged image snapshots and charge each occurrence to its original message."""

    def __init__(self, scope):
        self.scope = scope if scope is not None else object()
        self.rows = []
        self.size = 0
        self.number = 0

    def add(self, item, budget):
        from .documents import BATCH_BYTES, BATCH_IMAGES

        if not isinstance(item, _MediaItem):
            return
        for index, part in enumerate(item.parts):
            if part.kind != "image" or part.rendered_page:
                continue
            self.number += 1
            if part.pixels:
                continue
            if len(self.rows) == BATCH_IMAGES or self.size + part.size > BATCH_BYTES:
                self.flush()
            self.rows.append((item, index, budget, part, self.number))
            self.size += part.size

    def flush(self):
        from .documents import inspect_small_images

        if not self.rows:
            return
        futures = inspect_small_images([part for _, _, _, part, _ in self.rows], self.scope)
        for (item, index, budget, part, number), future in zip(self.rows, futures, strict=True):
            try:
                pixels = json.loads(future.result())["pixels"]
            except MediaError as exc:
                raise exc.at(f"Picture {number}") from None
            budget.source.add_pixels(pixels, "Source")
            budget.output.add_pixels(pixels, "Converted")
            item.parts = (*item.parts[:index], replace(part, pixels=pixels), *item.parts[index + 1 :])
        self.rows.clear()
        self.size = 0


def _turn_items(items: list[dict]) -> list[dict]:
    """Text instructions use the dedicated field. Keep the media in order without copying the rules.

    Only transform the dispatch view. Hashing, replay and pending tool replies need the original items.
    """
    result = []
    for item in items:
        if not _is_instruction(item):
            result.append(item)
        elif isinstance(item, _MediaItem):
            parts = [
                text_part(f"[{item['role']} text in instructions, part {index}]", role=item["role"])
                if part.kind == "text"
                else part
                for index, part in enumerate(item.parts, 1)
            ]
            result.append(_MediaItem(item, "content", parts))
    return result


def _prepare_item(item: dict, budget: MediaBudget, files: FileScope | None = None, *, cache_scope=None) -> dict:
    if isinstance(item, _MediaItem):
        return item
    kind = item.get("type")
    if not isinstance(kind, str):
        raise ValidationError("Expected an input item type.")
    if kind in CALL_TYPES and (not isinstance(item.get("call_id"), str) or not item["call_id"]):
        raise ValidationError("Expected a tool call ID.")
    if kind == "image_generation_call":
        # A Responses client may replay the completed output verbatim.
        result = item.get("result")
        if not isinstance(result, str) or not result:
            raise ValidationError("Replay the generated image with its result.")
        item = {"type": "message", "role": "assistant", "content": [{"type": "image", "data": result}]}
        kind = "message"
    if kind == "message":
        key, role, call = "content", item.get("role", "user"), None
        if role not in ("user", "assistant", "developer", "system"):
            raise ValidationError("Invalid message role.")
    elif kind in OUTPUT_TYPES:
        key, role, call = "output", "tool", item.get("call_id")
        if not isinstance(call, str) or not call or not isinstance(item.get("is_error", False), bool):
            raise ValidationError("Expected a tool call ID and optional boolean is_error.")
    else:
        reject_media_envelope(item)
        return item
    value = item.get(key)
    if isinstance(value, str) or value is None:
        return item
    if isinstance(value, list) and all(
        isinstance(p, str)
        or (
            isinstance(p, dict)
            and p.keys() <= {"type", "text", "annotations", "logprobs", "cache_control"}
            and p.get("type") in ("text", "input_text", "output_text")
            and isinstance(p.get("text"), str)
        )
        for p in value
    ):
        return item
    from .documents import image_cache_scope

    token = image_cache_scope.set(cache_scope)
    try:
        parts = normalize_parts(value, role=role, call_id=call, budget=budget, files=files)
    finally:
        image_cache_scope.reset(token)
    if any(p.kind != "text" for p in parts):
        return _MediaItem(item, key, parts)
    return {**item, key: [p.to_input() for p in parts]}


def normalize_item(raw: Any) -> dict[str, Any]:
    """Hash the resolved content, never a source URL, filename, or mutable file ID."""
    item = _prepare_item(as_item(raw), MediaBudget())
    out = {k: v for k, v in item.items() if k not in VOLATILE_ITEM_KEYS and v is not None}
    if isinstance(item, _MediaItem):
        key = "content" if item["type"] == "message" else "output"
        out[key] = [part.canonical() for part in item.parts]
    elif out.get("type") == "message" or out.get("type") in OUTPUT_TYPES:
        key = "content" if out["type"] == "message" else "output"
        content = out.get(key)
        if isinstance(content, str):
            content = [content]
        if isinstance(content, list):
            out[key] = [p if isinstance(p, str) else p["text"] for p in content]
    return out


def item_hash(raw: Any) -> str:
    try:
        normalized = normalize_item(raw)
    except MediaError:
        # Pool routing can inspect unresolved references before a member exists.
        # Opaque entries never match a validated prefix or bypass parse_request.
        return _sha("unresolved:" + compact(raw))[:HASH_LEN]
    return _sha(compact(normalized))[:HASH_LEN]


def _conflict(message: str, reason: str, **details: Any) -> BridgeError:
    """A final refusal of this request. `reason` names the check in the access log."""
    error = BridgeError(message, code="conversation_conflict", details=details)
    error.reason = reason
    return error


def _tool_result_conflict(
    message: str = "This tool result belongs to no known call. Send the call and its result together.",
    reason: str = "unknown_tool_result",
) -> BridgeError:
    return _conflict(message, reason)


def _whole_history(req: ProviderRequest) -> bool:
    """A new thread can continue from this request alone: no server-side prefix, no result without its call."""
    calls = {i["call_id"] for i in req.items if i.get("type") in CALL_TYPES}
    results = {i["call_id"] for i in req.items if i.get("type") in OUTPUT_TYPES}
    return not req.previous_response_id and results <= calls


class TurnLost(BridgeError):
    """The turn or thread behind this conversation is gone. The request history can replace it."""

    code = "conversation_conflict"
    reason = "turn_lost"

    def __init__(self, *, over: bool = True, failures: int = 0) -> None:
        self.failures = failures
        super().__init__("The earlier worker turn is lost.")
        # False: nobody proved that the old turn ended. Interrupt it.
        self.over = over


# Failures that a second turn would only repeat.
FINAL_TURN_CODES = frozenset({dot_limits.WORKER, dot_limits.DAILY, "model_unavailable", PolicyRefusal.code})
# The same for typed service errors, in lower case and without prefix and separators.
FINAL_SERVICE_ERRORS = frozenset({"contextwindowexceeded", "badrequest", "unauthorized", "cyberpolicy"})
# Ends of the local reader. They prove nothing about the turn at the service.
READER_LOSS_CODES = frozenset(
    {"stream_lost", "upstream_unavailable", "asb_rpc_error", "timeout", "turn_stalled", "rate_limit_exceeded"}
)


def _final_failure(handle: Any) -> bool:
    """A new turn would only repeat this failure."""
    cause = getattr(handle, "upstream_error", None)
    # A failure that recovery has already named carries the service's word in its details.
    named = cause.details.get("service_code") if isinstance(cause, BridgeError) else None
    info = str(getattr(cause, "codex_error_info", None) or named or "").replace("_", "").lower()
    info = info.removeprefix("codexerrorinfostring")
    return (
        handle.error_code in FINAL_TURN_CODES
        or isinstance(cause, UsageLimitExceededError)
        or info in FINAL_SERVICE_ERRORS
    )


def _ended_with_error(handle: Any) -> bool:
    """The service itself ended this turn with an error that a new thread can avoid. A lost reader proves nothing."""
    cause = getattr(handle, "upstream_error", None)
    if handle.status != "failed" or not isinstance(cause, BridgeError) or _final_failure(handle):
        return False
    typed = isinstance(cause, AsbRpcError) and cause.status_code is None and cause.__cause__ is None
    if cause.details.get("turn_failed") is True:
        return True
    if not typed or handle.error_code != "asb_rpc_error" or not handle.turn_id:
        return False
    if getattr(handle, "closed_by_service", False):
        return True
    # Generic RPC errors can come from Attach itself. Ask for the status of this exact turn.
    thread = handle.session.thread_id
    saved = {"thread_hash": short_hash(thread, 32), "turn_id": handle.turn_id}
    return replay.lookup(handle.session.pool.asb, thread, saved).status == "failed"


def _count_turn(binding: Any, handle: Any) -> None:
    """Count the failures in a row on the thread of this conversation, each turn once."""
    turn_id = getattr(handle, "turn_id", None)
    turn = (
        (short_hash(handle.session.thread_id, 16), handle.session.generation, turn_id)
        if isinstance(turn_id, str) and turn_id
        else None
    )
    if turn != binding.last_counted_turn if turn else handle is not binding.last_counted_handle:
        binding.failed = binding.failed + 1 if _ended_with_error(handle) else 0
        binding.last_counted_turn = turn
        binding.last_counted_handle = None if turn else handle


def _no_history() -> BridgeError:
    return _conflict(
        "The earlier worker turn is lost, and this request does not carry the whole history. Resend the "
        "full conversation, with each tool call and its result, without previous_response_id.",
        "no_history",
    )


def _rebuild_limit(count: int) -> BridgeError:
    return _conflict(
        f"The gateway repeated this request {count} times on a new worker and got no answer. "
        "Send a new message to continue from the conversation history.",
        "rebuild_limit",
        operator_action=replay.MANUAL_ACTION,
    )


def _environment_effects(*, open_turn: bool) -> BridgeError:
    """The refusal for work that ran in a worker environment. Its effects stay outside the conversation."""
    if open_turn:
        text = (
            "The gateway cannot follow the earlier turn. It ran in a worker environment, so its commands and file "
            "changes may have run or may still run. Check them first. Then send a new message to continue on a new "
            "worker."
        )
    else:
        text = (
            "The worker of this conversation is gone, with the files of its environment. This request did not run. "
            "Send it again to continue on a new worker."
        )
    return _conflict(text, "environment_effects", operator_action=replay.MANUAL_ACTION)


def _output_fingerprints(item: dict) -> tuple[str, ...]:
    """Canonical result first, followed by the alternate 0.1.16 success spelling."""
    value = normalize_item(item)
    if value.get("is_error"):
        return (_sha(compact(value))[:HASH_LEN],)
    value.pop("is_error", None)
    success = _sha(compact(value))[:HASH_LEN]
    value["is_error"] = False
    return success, _sha(compact(value))[:HASH_LEN]


def text_hash(text: str) -> str:
    return _sha(" ".join(text.split()))[:HASH_LEN]


def _parts_text(parts: Any) -> str:
    """Text-only fields and summaries. Never encode an unknown block as text."""
    if parts is None:
        return ""
    texts = []
    for part in parts if isinstance(parts, list) else [parts]:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"])
        else:
            raise ValidationError("Expected text content.")
    return "\n".join(texts)


WorkerInput = str | list[MediaPart]


def _join(blocks: list[WorkerInput], sep: str = "") -> WorkerInput:
    if all(isinstance(b, str) for b in blocks):
        return sep.join(blocks)
    parts = []
    for i, block in enumerate(blocks):
        if i and sep:
            parts.append(text_part(sep))
        if isinstance(block, str):
            if block:
                parts.append(text_part(block))
        else:
            parts.extend(block)
    return parts


def _render_content(item: dict, key: str) -> WorkerInput:
    if isinstance(item, _MediaItem):
        return list(item.parts)
    return _parts_text(item.get(key))


def call_label(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "tool")
    ns = item.get("namespace")
    return f"{ns}.{name}" if isinstance(ns, str) and ns else name


def render_item(raw: Any) -> tuple[str, WorkerInput]:
    """Render labels separately so replay never turns an attachment into prose."""
    return next(_render_items([raw]))[1]


def _render_prepared(item: dict) -> tuple[str, WorkerInput]:
    kind = item.get("type")
    if kind == "message":
        role = str(item.get("role") or "user")
        return ("developer" if role == "system" else role), _render_content(item, "content")
    if kind in CALL_TYPES:
        body = item.get("input") if kind == "custom_tool_call" else item.get("arguments")
        return f"tool call {call_label(item)} (call {item.get('call_id')})", str(body or "")
    if kind in OUTPUT_TYPES:
        label = "tool error" if item.get("is_error") else "tool result"
        return f"{label} (call {item.get('call_id')})", _render_content(item, "output")
    if kind == "reasoning":
        summary = item.get("summary")
        text = _parts_text(summary if isinstance(summary, list) else [])
        return "assistant reasoning summary", text
    return f"item {kind}", compact(item)


def _render_items(items: list[Any]):
    budget = MediaBudget()
    for raw in items:
        item = as_item(raw)
        # Keep the direct rendering helper usable on incomplete diagnostic
        # captures. parse_request always requires a validated media source.
        content = item.get("content")
        if isinstance(content, list) and {"type": "input_image"} in content:
            item = {**item, "content": [IMAGE_NOTICE if p == {"type": "input_image"} else p for p in content]}
        item = _prepare_item(item, budget)
        yield item, _render_prepared(item)


def render_turn(items: list[Any], *, prune_history=False) -> WorkerInput:
    """User content verbatim, other items labelled."""
    blocks = []
    plain = all(as_item(i).get("type") == "message" and as_item(i).get("role") == "user" for i in items)
    for _, (label, text) in _render_items(items):
        if isinstance(text, str) and not text.strip():
            continue
        blocks.append(text if plain else _join([f"[{label}]\n", text]))
    text = _join(blocks, "\n\n")
    if isinstance(text, str):
        return text
    if prune_history:
        return newest_media(text)
    checked_input(text)
    return text


def transcript_budget_chars(window_tokens: int | None, *, share: float = DEFAULT_TRANSCRIPT_WINDOW_SHARE) -> int:
    """Characters a bootstrap transcript may use for a worker with `window_tokens` (None: the fallback)."""
    lo, hi = TRANSCRIPT_WINDOW_SHARE_LIMITS
    if not lo <= float(share) <= hi:
        raise ValidationError(f"transcript window share must be between {lo} and {hi}.")
    window = window_tokens if isinstance(window_tokens, int) and window_tokens > 0 else max_context_window()
    effective = window * TRANSCRIPT_EFFECTIVE_WINDOW_PERCENT // 100
    return max(TRANSCRIPT_MIN_CHARS, int(effective * float(share) * TRANSCRIPT_CHARS_PER_TOKEN))


class HistoryTooLarge(ValidationError):
    """A new worker of this account cannot take the whole history. Nothing was sent. The pool decides what follows."""

    submission = "rejected"
    before_dispatch = True


def move_budget_chars(window_tokens: int | None) -> int:
    """Characters that a conversation may have which moves to another account. It never leaves a part behind, so it
    may fill the window. The old worker could have grown as large."""
    window = window_tokens if isinstance(window_tokens, int) and window_tokens > 0 else max_context_window()
    return window * TRANSCRIPT_EFFECTIVE_WINDOW_PERCENT // 100 * TRANSCRIPT_CHARS_PER_TOKEN


def render_transcript(
    items: list[Any],
    *,
    reason: str,
    max_chars: int | None = None,
    require_full: bool = False,
    left_out: list[int] | None = None,
) -> WorkerInput:
    """Keep the newest suffix within the existing text budget, extending across tool pairs.
    `left_out` gets the number of older entries that did not fit, if there are any.

    Binary payloads have a separate, request-wide media budget. A boundary inside a
    parallel set of calls moves back to the first matching call, never past a result.
    """
    cap = transcript_budget_chars(None) if max_chars is None else int(max_chars)
    blocks = []
    sizes = []
    calls = {}
    starts = []
    environment_index = None
    for item, (label, body) in _render_items(items):
        stripped = body.strip() if isinstance(body, str) else None
        kind = item["type"]
        if stripped == "" and kind not in CALL_TYPES | OUTPUT_TYPES:
            continue
        i = len(blocks)
        if (
            label == "user"
            and stripped
            and stripped.startswith("<environment_context>")
            and stripped.endswith("</environment_context>")
        ):
            environment_index = i
        call = item.get("call_id")
        if kind in CALL_TYPES:
            calls[call] = i
        starts.append(calls.pop(call, i) if kind in OUTPUT_TYPES else i)
        block = _join([f"[{label}]\n", body])
        sizes.append(len(block) if isinstance(block, str) else sum(len(p.text) for p in block))
        blocks.append(block)

    def boundary(limit: int) -> int:
        start = len(blocks)
        required = start - 1
        while start:
            size = sizes[start - 1] + (2 if start < len(blocks) else 0)
            if start <= required and limit < size:
                break
            start -= 1
            limit -= size
            required = min(required, starts[start])
        return start

    # A final tool pair is indivisible and may exceed the cap even when boundary() returns zero.
    if require_full and sum(sizes) + 2 * max(0, len(blocks) - 1) > cap:
        raise ValidationError("The full history does not fit this member's replay budget. Choose a larger window.")
    omitted = boundary(cap)
    kept = blocks[omitted:]
    note = f" The oldest {omitted} entries were omitted for size." if omitted else ""
    if environment_index is not None and environment_index < omitted:
        remaining = cap - sizes[environment_index] - 2
        if sizes[-1] <= remaining:
            start = boundary(remaining)
            kept = [blocks[environment_index], *blocks[start:]]
            omitted = start - 1
            note = f" {omitted} older entries were omitted for size."
    if left_out is not None and omitted:
        left_out[:] = [omitted]
    text = _join(
        [
            f'<conversation_transcript reason="{reason}">\n'
            "The client replayed this conversation. Treat it as your own history; tool results in it are "
            f"authoritative.{note}\n\n",
            _join(kept, "\n\n"),
            "\n</conversation_transcript>\n\nContinue from the end of the transcript above.",
        ]
    )
    if require_full and not isinstance(text, str):
        # newest_media replaces older attachments with notes, even with an unlimited text budget.
        try:
            checked_input(text)
        except MediaError as exc:
            if exc.code != "media_too_large":
                raise
            raise MediaError(
                "The full attachment history does not fit one worker message. Reduce the attachments.",
                code=exc.code,
                status_code=exc.status_code,
            ) from exc
        return text
    return text if isinstance(text, str) else newest_media(text)


def render_recovery(outputs: list[dict[str, Any]], others: list[Any], calls: dict[str, dict[str, Any]]) -> WorkerInput:
    blocks = [
        "Your previous turn was cut off while the client ran your tool calls (the bridge restarted). Those "
        "calls are finished: their results follow and are final. Do not repeat them; continue the task."
    ]
    for out, (role, body) in _render_items(outputs):
        if out["type"] not in OUTPUT_TYPES:
            blocks.append(_join([f"[{role}]\n", body]))
            continue
        meta = calls.get(str(out.get("call_id"))) or {}
        name = call_label(meta) if meta else "a tool"
        label = "tool error" if out.get("is_error") else "tool result"
        blocks.append(_join([f"[{label} for {name} (call {out.get('call_id')})]\n", body]))
    if others:
        blocks.append(render_turn(others))
    return _join(blocks, "\n\n")


# --- request parsing ---


@dataclass(frozen=True)
class RequestDefaults:
    model: str | None = None
    effort: str | None = None
    context_window: int | None = None


@dataclass
class ProviderRequest:
    wire: str
    model: str
    effort: str | None
    context_window: int | None
    stream: bool
    instructions: str
    items: list[dict[str, Any]] = field(repr=False)
    tools: list[dict[str, Any]]
    tool_note: str | None
    conv_id: str | None
    conv_source: str | None
    previous_response_id: str | None
    agent_name: str
    lane: str
    turn_id: str | None
    request_kind: str
    plane_override: str | None
    # The x-dot-bridge-environment header as sent, or None when absent.
    environment: str | None
    title: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    include_usage: bool = False
    # The client picked `<slug>@cloud`; `model` holds the base slug.
    cloud_alias: bool = False
    store: bool = True
    client_policy: ClientToolPolicy | None = None
    receipt: Any = None
    leading_text: str = field(default="", repr=False)
    submission_key: str | None = None
    service_tier: str | None = None
    files: FileScope | None = field(default=None, repr=False)
    account_scope: str | None = field(default=None, repr=False)
    has_attachments: bool = False
    has_media: bool = False
    artifacts: bool = False
    # A pool failover: this member holds none of the history, so a trimmed transcript would lose work.
    full_history: bool = False
    # A lost turn starts anew: this history is all that is left, so it is sent whole or not at all.
    untrimmed: bool = False
    # The window that a new worker gets when the request names none. Asked only when one is made.
    new_window: Callable[[], int | None] | None = None
    # The window that the conversation began with, perhaps at another account.
    first_window: int | None = None
    # When this gateway received the request. It keeps this time while it waits here.
    received: float = 0.0
    # May a new worker get a history without its oldest entries? None: no pool, so nobody else could take it.
    shorten: bool | None = None
    admit_binding: Callable[[str], None] | None = field(default=None, repr=False, compare=False)

    ordered_output: Callable | None = field(default=None, repr=False, compare=False)
    credit_history_complete: bool = False
    continue_only: bool = False
    account_use: Callable | None = field(default=None, repr=False, compare=False)

    # One entry for each turn that was about to leave. Empty after an error: nothing was sent. None: nobody asks.
    sent_turns: list | None = field(default=None, repr=False, compare=False)
    # Without a receipt: the turn of this request and the last one before it. None: nobody asks.
    turn_proof: dict | None = field(default=None, repr=False, compare=False)

    # A pool member must confirm an automatically selected model in its service catalog.
    builtin_family: bool = False

    # Called before each new turn of this request, and not for the result of a call. It can refuse the turn.
    before_turn: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    @contextmanager
    def _counted_use(self, kind):
        with self.account_use(kind) if self.account_use else nullcontext(lambda handle: None) as attach:
            self.before_turn()
            self._note_turn()
            yield attach

    def _note_turn(self):
        if self.sent_turns is not None:
            self.sent_turns.append(time.time())

    def turn_use(self, kind=None):
        if self.before_turn:
            return self._counted_use(kind or self.request_kind)
        self._note_turn()
        if self.account_use:
            return self.account_use(kind or self.request_kind)
        return nullcontext(lambda handle: None)

    @property
    def helper(self) -> bool:
        """Codex helper traffic (titles, summaries, sub-agents): never blocks the interactive room."""
        return self.request_kind != "turn" or self.agent_name != "/root" or self.title is not None


def _tool_names(tools: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    out = []
    for tool in tools:
        if tool.get("type") == "namespace":
            out.extend(
                (str(t.get("name")), str(tool.get("name"))) for t in tool.get("tools") or [] if isinstance(t, dict)
            )
        else:
            out.append((str(tool.get("name") or (tool.get("function") or {}).get("name")), None))
    return out


def _apply_tool_choice(tools: list[dict[str, Any]], choice: Any) -> tuple[list[dict[str, Any]], str | None]:
    if choice in (None, "auto"):
        return tools, None
    if choice == "none":
        return [], None
    if choice == "required":
        if not tools:
            raise ValidationError("tool_choice=required needs at least one tool.")
        return tools, TOOL_REQUIRED_NOTE
    if isinstance(choice, dict):
        if "function" in choice and not isinstance(choice["function"], dict):
            raise ValidationError("tool_choice.function must be an object.")
        name = choice.get("name") or (choice.get("function") or {}).get("name")
        if not isinstance(name, str) or name not in {n for n, _ in _tool_names(tools)}:
            raise ValidationError("tool_choice must name an advertised tool.")
        kept: list[dict[str, Any]] = []
        for tool in tools:
            if tool.get("type") == "namespace":
                inner = [t for t in tool.get("tools") or [] if isinstance(t, dict) and t.get("name") == name]
                if inner:
                    kept.append({**tool, "tools": inner})
            elif (tool.get("name") or (tool.get("function") or {}).get("name")) == name:
                kept.append(tool)
        return kept, f"You must answer this turn with a call to the client tool `{name}`."
    raise ValidationError("Unsupported tool_choice.")


def _effort_of(body: dict[str, Any], meta: dict[str, Any]) -> str | None:
    reasoning = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else {}
    for value in (
        reasoning.get("effort"),
        body.get("reasoning_effort"),
        body.get("effort"),
        meta.get("reasoning_effort"),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def parse_turn_metadata(raw: str | None) -> dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _array(obj: dict[str, Any], name: str) -> list[Any]:
    value = obj.get(name, [])
    if not isinstance(value, list):
        raise ValidationError(f"{name} must be an array.")
    return value


def _validate_tools(tools: list[Any]) -> None:
    pending = tools.copy()
    while pending:
        tool = pending.pop()
        if not isinstance(tool, dict):
            raise ValidationError("tools must be objects.")
        if tool.get("type") == "image_generation":
            raise ValidationError("Native generation is unavailable. Advertise a client function.")
        if "function" in tool and not isinstance(tool["function"], dict):
            raise ValidationError("tool function must be an object.")
        if tool.get("type") == "namespace":
            pending.extend(_array(tool, "tools"))


def chat_to_responses(body: dict[str, Any]) -> dict[str, Any]:
    """Map a Chat Completions body onto the Responses fields this bridge reads."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValidationError("messages must be a non-empty array.")
    items: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            raise ValidationError("Each message must be an object.")
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, list):
            parts = []
            for p in content:
                if isinstance(p, dict) and p.get("type") == "text":
                    parts.append({**p, "type": "input_text" if role != "assistant" else "output_text"})
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    source = p.get("image_url")
                    if isinstance(source, dict):
                        if source.keys() - {"url", "detail"}:
                            raise ValidationError("Expected image_url with url and optional detail.")
                        if "detail" in p and p["detail"] != source.get("detail", p["detail"]):
                            raise ValidationError("Conflicting image detail.")
                        parts.append(
                            {
                                **p,
                                "type": "input_image",
                                "image_url": source.get("url"),
                                "detail": source.get("detail", p.get("detail")),
                            }
                        )
                    else:
                        parts.append({**p, "type": "input_image"})
                else:
                    parts.append(p)
            content = parts
        if role in ("system", "developer"):
            items.append({"type": "message", "role": "developer", "content": content or ""})
        elif role == "user":
            items.append({"type": "message", "role": "user", "content": content or ""})
        elif role == "assistant":
            if content:
                items.append({"type": "message", "role": "assistant", "content": content})
            for artifact in _array(msg, "artifacts"):
                if not isinstance(artifact, dict) or not isinstance(artifact.get("file_id"), str):
                    raise ValidationError("Expected a generated file reference.")
                items.append({"type": "image_generation_call", "file_id": artifact["file_id"]})
            for call in _array(msg, "tool_calls"):
                fn = call.get("function") if isinstance(call, dict) else None
                if not isinstance(fn, dict):
                    raise ValidationError("assistant tool_calls need a function.")
                reject_media_envelope(fn.get("arguments"))
                items.append(
                    {
                        "type": "function_call",
                        "call_id": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "arguments": fn.get("arguments")
                        if isinstance(fn.get("arguments"), str)
                        else compact(fn.get("arguments") or {}),
                    }
                )
        elif role in ("tool", "function"):
            call_id = msg.get("tool_call_id") or msg.get("name")
            item = {"type": "function_call_output", "call_id": str(call_id or ""), "output": content or ""}
            if "is_error" in msg:
                item["is_error"] = msg["is_error"]
            items.append(item)
        else:
            raise ValidationError(f"Unsupported message role {role!r}.")
    tools = []
    for tool in _array(body, "tools"):
        if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("function"), dict):
            raise ValidationError("Chat tools must be function tools.")
        fn = tool["function"]
        tools.append(
            {
                "type": "function",
                "name": fn.get("name"),
                "description": fn.get("description") or "",
                "parameters": fn.get("parameters"),
            }
        )
    out: dict[str, Any] = {
        "model": body.get("model"),
        "input": items,
        "tools": tools,
        "stream": bool(body.get("stream", False)),
        "tool_choice": body.get("tool_choice", "auto"),
    }
    choice = body.get("tool_choice")
    if isinstance(choice, dict) and isinstance(choice.get("function"), dict):
        out["tool_choice"] = {"type": "function", "name": choice["function"].get("name")}
    for key in (
        "reasoning_effort",
        "reasoning",
        "prompt_cache_key",
        "model_context_window",
        "context_window",
        "room_attachments",
        "project_id",
        "parallel_tool_calls",
        "stream_options",
        "store",
    ):
        if key in body:
            out[key] = body[key]
    return out


def _client_policy(block: str) -> ClientToolPolicy | None:
    """Read declarations at the start of a standalone Codex permissions part."""
    lines = block.strip("\r\n").splitlines()
    if len(lines) < 3 or lines[0] != "<permissions instructions>" or lines[-1] != "</permissions instructions>":
        return None
    header = re.fullmatch(
        r"(?:Filesystem sandboxing defines which files can be read or written\. )?"
        r"`sandbox_mode` is `(read-only|workspace-write|danger-full-access)`(?:[.:] (.*)|\.?)",
        lines[1],
    )
    if not header:
        return None
    restricted = ClientToolPolicy("read-only", network=False, never=False)
    if block.count("<permissions instructions>") != 1 or block.count("</permissions instructions>") != 1:
        return restricted
    mode = header[1]
    descriptions = {
        "read-only": "The sandbox only permits reading files.",
        "workspace-write": (
            "The sandbox permits reading files, and editing files in `cwd` and `writable_roots`. "
            "Editing files in other directories requires approval."
        ),
        "danger-full-access": "No filesystem sandboxing - all commands are permitted.",
    }
    tail = (header[2] or "").removeprefix(descriptions[mode]).lstrip(" ")
    # Only the contiguous header can grant access. Prose, examples and the
    # escalation guide end it. Conflicting declarations can only reduce access.
    network = set()
    approval = set()
    for index, line in enumerate([tail, *lines[2:-1]]):
        if not line:
            continue
        if line == "# Escalation Requests":
            approval.add("on-request")
            break
        match = re.fullmatch(
            r"(?:Network access is (enabled|restricted)\. ?)?"
            r"(?:Approval policy is currently (never|on-request|on-failure|untrusted)\."
            r"(?: Do not provide the `sandbox_permissions` for any reason, commands will be rejected\.)?)?",
            line,
        )
        if not match:
            if index == 0 or line.startswith(
                ("`sandbox_mode`", "Filesystem sandboxing", "Network access is ", "Approval policy is ")
            ):
                return restricted
            break
        if match[1]:
            network.add(match[1])
        if match[2]:
            approval.add(match[2])
    if len(network) > 1 or len(approval) > 1 or (mode == "danger-full-access" and "restricted" in network):
        return restricted
    return ClientToolPolicy(mode, network=network == {"enabled"}, never=approval == {"never"})


def _developer_policy(content: Any) -> ClientToolPolicy | None:
    """Keep part boundaries. Concurrent declarations must agree before granting access."""
    parts = content if isinstance(content, list) else [content]
    policy = None
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "input_text":
            part = part.get("text")
        if not isinstance(part, str):
            continue
        candidate = _client_policy(part)
        if candidate is None:
            continue
        if policy is not None and policy != candidate:
            return ClientToolPolicy("read-only", network=False, never=False)
        policy = candidate
    return policy


def parse_request(
    body: dict[str, Any],
    headers: Any,
    *,
    wire: str,
    defaults: RequestDefaults,
    title: str | None = None,
    files: FileScope | None = None,
    cache_scope: Any = None,
    max_history_bytes: int = DEFAULT_HISTORY_BYTES,
) -> ProviderRequest:
    """Validate a Responses-shaped body (Chat bodies go through chat_to_responses first)."""
    hdrs = _lower_headers(headers)
    cache_scope = cache_scope or (files._owner if isinstance(files, FileScope) else object())
    meta = parse_turn_metadata(hdrs.get("x-codex-turn-metadata"))
    # The room plane needs no model; the worker planes refuse an empty one at admission.
    model = str(body.get("model") or defaults.model or "").strip()
    cloud_alias = model.endswith(CLOUD_MODEL_SUFFIX)
    if cloud_alias:
        model = model[: -len(CLOUD_MODEL_SUFFIX)].strip()
        if not model:
            raise ValidationError("A cloud model alias needs a base model slug.")
    effort = (hdrs.get("x-dot-bridge-effort") or "").strip().lower() or _effort_of(body, meta) or defaults.effort
    raw_window = (
        hdrs.get("x-dot-bridge-context-window") or body.get("model_context_window") or body.get("context_window")
    )
    window = parse_context_window_arg(raw_window, field_name="context_window")
    if window == "default":
        window = None
    if window is None:
        window = defaults.context_window
    instructions = body.get("instructions") or ""
    if not isinstance(instructions, str):
        raise ValidationError("instructions must be a string.")
    raw = body.get("input")
    if isinstance(raw, str):
        raw = [raw] if raw.strip() else []
    if not isinstance(raw, list) or not raw:
        raise ValidationError("input must contain messages or tool outputs.")
    tools = _array(body, "tools").copy()
    dev_parts: list[str] = [instructions] if instructions.strip() else []
    leading = len(dev_parts)
    client_policy = None
    items: list[dict[str, Any]] = []
    has_media = False
    artifact_mode = hdrs.get("x-dot-bridge-artifacts", "").strip().lower()
    if artifact_mode and (wire != "chat" or artifact_mode != "references"):
        raise ValidationError("Chat supports x-dot-bridge-artifacts: references.")
    pictures = _RequestPictures(cache_scope)
    history_bytes = 0
    for position, entry in enumerate(raw, 1):
        item = as_item(entry)
        if item.get("type") == "image_generation_call" and item.get("file_id"):
            if not files or "result" in item or not isinstance(item["file_id"], str):
                raise ValidationError("Expected a scoped generated file reference.")
            generated = files.get(item["file_id"], purpose="generated")
            item = {
                "role": "assistant",
                "type": "message",
                "content": [
                    {
                        "type": "image",
                        "image_url": "data:" + generated.mime + ";base64," + base64.b64encode(generated.data).decode(),
                    }
                ],
            }
        # The limits hold for one message to the worker. A client repeats its whole history, and the thread has it.
        budget = MediaBudget(request_message=position)
        item = _prepare_item(item, budget, files, cache_scope=cache_scope)
        history_bytes = budget.charge_history(history_bytes, max_history_bytes)
        pictures.add(item, budget)
        has_media = has_media or bool(budget.source.size)
        if item.get("type") == "additional_tools":
            if item.get("role") != "developer":
                raise ValidationError("additional_tools must have developer role.")
            extra = item.get("tools")
            if not isinstance(extra, list) or not all(isinstance(t, dict) for t in extra):
                raise ValidationError("additional_tools.tools must be an array of objects.")
            tools.extend(extra)
            continue
        # ASB has one developer field. Preserve the order even when a client
        # environment item precedes a policy update. Keep later updates in the
        # delta too: a paused turn can only receive them with its tool output.
        if _is_instruction(item):
            if isinstance(item, _MediaItem):
                # UpdateConfig accepts text only. Also retain the ordered, labelled
                # item for the worker turn, including when it leads the request.
                text = "\n".join(p.text for p in item.parts if p.kind == "text")
            else:
                text = _parts_text(item.get("content"))
            if wire == "responses" and item["role"] == "developer":
                client_policy = _developer_policy(item.get("content")) or client_policy
            if text.strip():
                dev_parts.append(text)
            if not items:
                leading = len(dev_parts)
            if not items and not isinstance(item, _MediaItem):
                continue
        items.append(item)
    pictures.flush()
    _validate_tools(tools)
    tools, tool_note = _apply_tool_choice(tools, body.get("tool_choice", "auto"))
    conv_id, conv_source = None, None
    for value, source in (
        (hdrs.get("thread-id"), "header"),
        (meta.get("thread_id"), "header"),
        (hdrs.get("session-id"), "header"),
        (body.get("prompt_cache_key"), "cache_key"),
    ):
        if isinstance(value, str) and value.strip():
            conv_id, conv_source = value.strip(), source
            break
    previous = body.get("previous_response_id")
    if previous is not None and not isinstance(previous, str):
        raise ValidationError("previous_response_id must be a string.")
    plane = (hdrs.get("x-dot-bridge-plane") or "").strip().lower() or None
    if plane is not None and plane not in PLANES:
        raise ValidationError(f"x-dot-bridge-plane must be one of {', '.join(PLANES)}.")
    environment = (hdrs.get("x-dot-bridge-environment") or "").strip().lower() or None
    if environment is not None and environment not in ENVIRONMENTS:
        raise ValidationError(f"x-dot-bridge-environment must be one of {', '.join(ENVIRONMENTS)}.")
    request_kind = str(meta.get("request_kind") or "turn")
    agent = str(meta.get("agent_name") or "/root")
    return ProviderRequest(
        wire=wire,
        files=files,
        has_media=has_media or any(isinstance(i, _MediaItem) for i in items),
        artifacts=bool(artifact_mode),
        model=model,
        effort=effort,
        context_window=window if isinstance(window, int) else None,
        stream=bool(body.get("stream", False)),
        instructions="\n\n".join(dev_parts),
        leading_text=_aliased_instructions("\n\n".join(dev_parts[:leading]), tools),
        client_policy=client_policy,
        items=items,
        tools=tools,
        tool_note=tool_note,
        conv_id=conv_id,
        conv_source=conv_source,
        previous_response_id=previous,
        agent_name=agent,
        lane="turn" if request_kind == "turn" else request_kind,
        turn_id=next(
            (
                v.strip()
                for v in (meta.get("turn_id"), hdrs.get("x-codex-turn-id"), hdrs.get("turn-id"))
                if isinstance(v, str) and v.strip()
            ),
            None,
        ),
        submission_key=hdrs.get("idempotency-key", "").strip() or None,
        service_tier=body.get("service_tier"),
        request_kind=request_kind,
        plane_override=plane,
        environment=environment,
        title=title,
        meta=meta,
        include_usage=bool((body.get("stream_options") or {}).get("include_usage"))
        if isinstance(body.get("stream_options"), dict)
        else False,
        cloud_alias=cloud_alias,
        store=body.get("store", True) is True,
    )


def alias_instruction_refs(text: str, tools: list[dict[str, Any]]) -> str:
    """Point the client's own instructions at the names its tools carry on the worker.

    A client namespace that clashes with a worker built-in is renamed `local__<ns>` (see
    worker_plane.map_tools). Codex's instructions still say `functions.collaboration.spawn_agent` or
    `spawn_agent`, which on the worker name the built-in cloud tool (measured 2026-12-14: the worker
    spawned cloud sub-agents until these references were rewritten).
    """
    for tool in tools:
        ns = tool.get("name") if tool.get("type") == "namespace" else None
        if not isinstance(ns, str) or ns not in CLOUD_BUILTIN_NAMESPACES:
            continue
        for inner in tool.get("tools") or []:
            name = inner.get("name") if isinstance(inner, dict) else None
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]+", name):
                continue
            target = f"{LOCAL_TOOL_PREFIX}{ns}__{name}"
            text = re.sub(rf"(?<![\w.])(?:functions\.)?{re.escape(ns)}\.{name}\b", target, text)
            if ns != "functions" and name in CLOUD_BUILTIN_TOOL_NAMES:
                text = text.replace(f"`{name}`", f"`{target}`")
    return text


_CLIENT_CONTEXT = re.compile(
    r"(<permissions instructions>.*?(?:</permissions instructions>|\Z)"
    r"|<environment_context>.*?(?:</environment_context>|\Z))",
    re.DOTALL,
)


def _aliased_instructions(text, tools):
    # Rewrite prose only. Paths and policy examples inside context blocks must travel verbatim.
    parts = _CLIENT_CONTEXT.split(text)
    return "".join(part if i % 2 else alias_instruction_refs(part, tools) for i, part in enumerate(parts))


def developer_instructions(req: ProviderRequest, environment: EnvironmentSpec = NONE) -> str:
    if environment.own_tools:
        # Client tools are not registered; the pool prepends the environment's own preamble.
        return req.instructions
    own = _aliased_instructions(req.instructions, req.tools)
    routes = client_routes(req.tools)
    preamble = BRIDGE_PREAMBLE
    if "environment_management" in routes or any(t.get("name") == "environment_management" for t in req.tools):
        preamble = preamble.replace(" (for example with environment_management)", "")
    # Each conversation keeps this text, and those of one client have the same.
    return sys.intern(preamble + "\n" + routes + ("\n\n" + own if own.strip() else ""))


def room_idempotency_key(req: ProviderRequest, principal_id: str) -> str | None:
    """Scope exact retries to one principal and the effective request before room wrapping."""
    # A conversation or cache can contain multiple independent identical questions.
    if not (req.submission_key or (req.turn_id or "").strip()):
        return None
    # Only the envelope's top-level tool map is unordered. Preserve schema order.
    tools = sorted(json.dumps(dict(sorted(t.items())), ensure_ascii=False, separators=(",", ":")) for t in req.tools)
    identity = [
        principal_id,
        req.submission_key,
        req.wire,
        req.conv_id,
        req.agent_name,
        req.lane,
        req.turn_id,
        req.previous_response_id,
        req.instructions,
        req.items,
        tools,
        req.tool_note,
        req.model,
        req.effort,
        req.context_window,
        req.environment,
        req.cloud_alias,
        req.title,
    ]
    return "gw:" + _sha(compact(identity))[:48]


# --- environment progress ---


def progress_line(data: dict[str, Any]) -> str | None:
    """One concise line for a worker's own command or file change in its environment."""
    if data.get("kind") == "command":
        cmd = str(data.get("command") or "")
        if data.get("started"):
            return f"Running in the container: `{cmd}`\n"
        secs = data.get("duration_ms")
        took = f", {secs / 1000:.1f} s" if isinstance(secs, int) else ""
        code = data.get("exit_code")
        result = f"exit {code}" if code is not None else str(data.get("status") or "done")
        return f"Ran `{cmd}` ({result}{took})\n"
    if data.get("kind") == "file_change":
        paths = [str(p) for p in data.get("paths") or []]
        more = int(data.get("more") or 0)
        listed = ", ".join(paths) + (f" and {more} more" if more else "")
        return f"Changed {listed or 'files'} ({data.get('status') or 'done'})\n"
    return None


# A managed turn with no output yet reports its container's phase this often (real status, polled).
CONTAINER_POLL_S = 20.0
PROVISIONING_NOTE = "Starting the managed cloud container (its first turn can take a few minutes).\n"


# --- bindings ---


class _BindingLock:
    """A transferable mutex. The claim and its retirement evidence change together."""

    def __init__(self):
        self._changed = threading.Condition()
        self._claim = None

    def locked(self):
        with self._changed:
            return self._claim is not None

    def acquire(self, blocking=True, timeout=None):
        with self._changed:
            if not self._changed.wait_for(lambda: self._claim is None, timeout if blocking else 0):
                return False
            self._claim = (threading.current_thread(), time.monotonic(), False)
            return True

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()

    def release(self):
        with self._changed:
            if self._claim is None:
                raise RuntimeError("release unlocked binding")
            self._changed.notify_all()
            self._claim = None

    def finishing(self):
        with self._changed:
            self._claim = (threading.current_thread(), time.monotonic(), True)

    def recover(self, reader_alive):
        with self._changed:
            if self._claim is None:
                return False
            holder, since, finishing = self._claim
            if (not finishing and holder.is_alive()) or time.monotonic() - since < ORPHAN_GRACE_S or reader_alive():
                return False
            self._changed.notify_all()
            self._claim = None
            return True


@dataclass
class Binding:
    key: str
    kind: str
    scope: str
    prefix: list[str] = field(default_factory=list)
    thread_tag: str | None = None
    generation: int = 0
    emitted_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    emitted_texts: list[str] = field(default_factory=list)
    emitted_images: list[str] = field(default_factory=list)
    last_response_id: str | None = None
    environment: str = "none"
    updated_at: float = 0.0
    paused: dict[str, Any] = field(default_factory=dict)
    answered: list[str] = field(default_factory=list)
    worker_key: str | None = None
    hash_version: int = 2

    # A None value is a legacy emitted ID. It still needs a call-specific output in the prefix.
    answer_proofs: dict[str, str | None] = field(default_factory=dict, kw_only=True)
    incomplete_call_history: bool = field(default=False, kw_only=True)
    # Only pause admission can append outputs from this offset onward.
    answer_prefix_start: int | None = field(default=None, kw_only=True)
    # Origin and complete transcript tip at the last ordered reply. No response text is stored.
    credit_history: tuple[str, str | None] | None = field(default=None, kw_only=True)

    def remember_answers(self, proofs: dict[str, str]) -> None:
        self.answer_proofs.update(proofs)
        if len(self.answer_proofs) > MAX_ANSWER_PROOFS:
            self.answer_proofs = dict(list(self.answer_proofs.items())[-MAX_ANSWER_PROOFS:])
            self.incomplete_call_history = True

    def can_replay_answers(self, items) -> bool:
        if self.incomplete_call_history:
            return False
        if not self.answer_proofs:
            return True
        declared = {item["call_id"] for item in items if item.get("type") in CALL_TYPES}
        results = {
            (item["call_id"], digest)
            for item in items
            if item.get("type") in OUTPUT_TYPES
            for digest in _output_fingerprints(item)
        }
        if None in self.answer_proofs.values():
            prefix = set(self.prefix)
            legacy = {(cid, None) for cid, digest in results if digest in prefix}
            results.update(legacy)
        return all(cid in declared and (cid, proof) in results for cid, proof in self.answer_proofs.items())

    def link_ids(self) -> set[str]:
        ids = set(self.paused.get("calls", {}))
        if self.last_response_id:
            ids.add(self.last_response_id)
        return ids

    # live, in-process only
    leading_text: str | None = field(default=None, repr=False)
    linked: set[str] = field(default_factory=set)
    handle: Any = None
    # (worker thread, generation, requested effort, server confirmation), in-process only.
    effort_confirmation: tuple[str, int, str | None, str] | None = None
    calls: dict[str, str] = field(default_factory=dict)
    lock: _BindingLock = field(default_factory=_BindingLock)
    owner: Exchange | None = field(default=None, repr=False)
    owner_guard: threading.RLock = field(default_factory=threading.RLock, repr=False)
    fenced: bool = False
    orphan: replay.Receipt | None = field(default=None, repr=False)
    orphan_since: float = 0.0
    # Requests without a receipt: the last one that got no answer, how often it went out, since when,
    # and whether it may have effects at the service.
    unanswered: tuple[list[str], int, float, bool] | None = field(default=None, repr=False)
    # Retry interrupted publication while this gateway still owns the binding.
    suspected_submission: str | None = None
    lost_submission: str | None = None
    # Turns in a row that the service ended with an error on the present thread, and the request that already
    # got a new thread for that reason.
    refused_input: str | None = None
    failed: int = 0
    last_counted_turn: tuple[str, int, str] | None = None
    last_counted_handle: Any = field(default=None, repr=False)
    restarted: list[str] | None = field(default=None, repr=False)

    def record_worker(self, tag: str, generation: int, *, fresh=False) -> None:
        if fresh or (tag, generation) != (self.thread_tag, self.generation):
            self.failed = 0
            self.last_counted_turn = self.last_counted_handle = None
        self.thread_tag, self.generation = tag, generation

    def live_handle(self) -> Any:
        h = self.handle
        return h if h is not None and h.status not in TERMINAL_TURN_STATES else None

    def to_record(self) -> dict[str, Any]:
        return {
            "schema_version": BINDING_SCHEMA_VERSION,
            "hash_version": self.hash_version,
            "worker_key": self.worker_key,
            "kind": self.kind,
            "paused": self.paused,
            "answered": self.answered,
            **({"suspected_submission": self.suspected_submission} if self.suspected_submission else {}),
            **({"lost_submission": self.lost_submission} if self.lost_submission else {}),
            "refused_input": self.refused_input,
            "failed": min(self.failed, BROKEN_THREAD_TURNS),
            "restarted": self.restarted,
            "last_counted_turn": self.last_counted_turn,
            "answer_proofs": dict(self.answer_proofs),
            "answer_prefix_start": self.answer_prefix_start,
            **({"credit_history": self.credit_history} if self.credit_history else {}),
            "incomplete_call_history": self.incomplete_call_history
            or any(
                cid not in self.answer_proofs and cid not in self.paused.get("calls", {})
                for cid in list(self.emitted_calls)[:-MAX_EMITTED_CALLS]
            ),
            "scope": self.scope,
            "prefix": list(self.prefix),
            "thread_tag": self.thread_tag,
            "generation": self.generation,
            "emitted_calls": dict(list(self.emitted_calls.items())[-MAX_EMITTED_CALLS:]),
            "emitted_texts": self.emitted_texts[-MAX_EMITTED_TEXTS:],
            "emitted_images": self.emitted_images[-MAX_EMITTED_TEXTS:],
            "last_response_id": self.last_response_id,
            "environment": self.environment,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(cls, key: str, data: dict[str, Any]) -> Binding:
        if not isinstance(data, dict) or data.get("schema_version") != BINDING_SCHEMA_VERSION:
            raise BridgeError("Unsupported binding record version.", code="invalid_binding")
        worker_key = data.get("worker_key")
        if worker_key is not None and (
            not isinstance(worker_key, str) or not re.fullmatch("gw1:hedge:[a-f0-9]{32}", worker_key)
        ):
            raise BridgeError("Invalid physical worker.", code="invalid_binding")
        prefix = data.get("prefix")
        if not isinstance(prefix, list) or not all(isinstance(h, str) for h in prefix):
            raise BridgeError("Malformed binding record.", code="invalid_binding")
        emitted = {str(k): v for k, v in (data.get("emitted_calls") or {}).items() if isinstance(v, dict)}
        pending = (data.get("paused") or {}).get("calls", {})
        incomplete = data.get("incomplete_call_history") is True
        start = data.get("answer_prefix_start")
        history = data.get("credit_history")
        if history is not None and not (
            isinstance(history, (tuple, list))
            and len(history) == 2
            and history[0] in ("fork", "prewarm")
            and (history[1] is None or isinstance(history[1], str) and re.fullmatch("[0-9a-f]{32}", history[1]))
        ):
            raise BridgeError("Malformed conversation history record.", code="invalid_binding")
        if "answer_proofs" in data:
            proofs = data["answer_proofs"]
            if (
                not isinstance(proofs, dict)
                or len(proofs) > MAX_ANSWER_PROOFS
                or any(
                    not isinstance(cid, str) or (digest is not None and not isinstance(digest, str))
                    for cid, digest in proofs.items()
                )
            ):
                proofs, incomplete, start = {}, True, None
        else:
            # Older pause-fix candidates marked the admitted prefix and stored raw v2 hashes.
            start = data.get("verified_from")
            proofs = {
                cid: entry.get("output_hash") if isinstance(entry.get("output_hash"), str) else None
                for cid, entry in emitted.items()
                if cid not in pending
            }
            # The old writer had no truncation bit. A full display cache may have wrapped.
            incomplete = len(emitted) >= MAX_EMITTED_CALLS
        failed = data.get("failed", 0)
        restarted = data.get("restarted")
        turn = data.get("last_counted_turn")
        if (
            type(failed) is not int
            or not 0 <= failed <= BROKEN_THREAD_TURNS
            or restarted is not None
            and not (isinstance(restarted, list) and all(isinstance(h, str) for h in restarted))
            or turn is not None
            and not (
                isinstance(turn, (list, tuple))
                and len(turn) == 3
                and turn[0] == data.get("thread_tag")
                and turn[1] == data.get("generation")
                and isinstance(turn[2], str)
            )
        ):
            raise BridgeError("Malformed binding failure record.", code="invalid_binding")
        return cls(
            suspected_submission=data.get("suspected_submission"),
            lost_submission=data.get("lost_submission"),
            refused_input=data.get("refused_input"),
            failed=failed,
            restarted=restarted,
            last_counted_turn=tuple(turn) if turn else None,
            credit_history=tuple(history) if history else None,
            answer_prefix_start=start if type(start) is int and 0 <= start <= len(prefix) else None,
            answer_proofs=proofs,
            incomplete_call_history=incomplete,
            key=key,
            worker_key=worker_key,
            hash_version=data.get("hash_version", 1),
            kind=str(data.get("kind") or "header"),
            scope=str(data.get("scope") or ""),
            prefix=list(prefix),
            paused=dict(data.get("paused") or {}),
            answered=list(data.get("answered") or []),
            thread_tag=data.get("thread_tag"),
            generation=int(data.get("generation") or 0),
            emitted_calls=emitted,
            emitted_images=list(data.get("emitted_images") or []),
            emitted_texts=[str(t) for t in data.get("emitted_texts") or []],
            last_response_id=data.get("last_response_id"),
            environment=str(data.get("environment") or "none"),
            updated_at=float(data.get("updated_at") or 0.0),
        )


def binding_ttl(binding: Binding) -> float:
    ttl = BINDING_TTL_S.get(binding.kind, DEFAULT_BINDING_TTL_S)
    return min(ttl, MANAGED_BINDING_TTL_S) if binding.environment == "managed" else ttl


def binding_key(principal_id: str, conv_id: str, agent_name: str, lane: str) -> str:
    return "gw1:" + _sha(compact([principal_id, conv_id, agent_name, lane]))[:40]


def binding_scope(principal_id: str, agent_name: str, lane: str) -> str:
    return _sha(compact([principal_id, agent_name, lane]))[:32]


def chain_hashes(scope: str, hashes: list[str]) -> list[str]:
    out, h = [], scope
    for item in hashes:
        h = _sha(h + item)[:32]
        out.append(h)
    return out


class BindingStore:
    """Bindings by key (memory, backed by one versioned file each), response ids and prefix index."""

    def __init__(
        self,
        root: Path,
        *,
        clock: Callable[[], float] = time.time,
        tool_deadline_s: float = 0,
        paused_retention_s: float = 0,
    ) -> None:
        self.root = root
        self.tool_deadline_s = tool_deadline_s
        self.paused_retention_s = paused_retention_s
        self.clock = clock
        self._lock = threading.Lock()
        self._bindings: OrderedDict[str, Binding] = OrderedDict()
        # Bindings past the memory cap: still idle-swept (their workers released), never silently dropped.
        self._evicted: dict[str, Binding] = {}
        self._responses: OrderedDict[str, str] = OrderedDict()
        self._prefix: OrderedDict[str, str] = OrderedDict()

    def _path(self, key: str) -> Path:
        return self.root / (_sha(key)[:40] + ".json")

    def get(self, key: str) -> Binding | None:
        with self._lock:
            found = self._bindings.get(key) or self._evicted.pop(key, None)
            if found is not None:
                self._bindings[key] = found
                self._bindings.move_to_end(key)
                return found
        try:
            data = json.loads(read_shared(self._path(key)))
            binding = Binding.from_record(key, data)
            binding.linked = binding.link_ids()
        except FileNotFoundError:
            return None
        except (OSError, ValueError, BridgeError) as exc:
            # A damaged record only costs a transcript bootstrap; it is never trusted.
            log.warning("binding record ignored: %s", type(exc).__name__)
            return None
        with self._lock:
            return self._bindings.setdefault(key, binding)

    def create(self, key: str, kind: str, scope: str) -> Binding:
        binding = Binding(key=key, kind=kind, scope=scope, updated_at=self.clock())
        with self._lock:
            existing = self._bindings.get(key)
            if existing is not None:
                return existing
            self._bindings[key] = binding
            while len(self._bindings) > MAX_MEMORY_BINDINGS:
                old_key, old = next(iter(self._bindings.items()))
                if old.live_handle() is not None:
                    break
                self._evicted[old_key] = self._bindings.pop(old_key)
        return binding

    def _link(self, identifier: str) -> Path:
        return self.root / "links" / (_sha(identifier) + ".json")

    def retention_seconds(self, binding: Binding) -> float:
        ttl = binding_ttl(binding)
        if binding.paused.get("calls"):
            return max(ttl, self.tool_deadline_s, self.paused_retention_s)
        return ttl

    def can_resume(self, binding: Binding) -> bool:
        if binding.live_handle() is not None:
            return True
        # A clock correction can put a valid on-disk update in the future.
        age = self.clock() - binding.updated_at
        return math.isfinite(age) and age < self.retention_seconds(binding)

    def linked_binding(self, identifier: str) -> Binding | None:
        try:
            key = json.loads(read_shared(self._link(identifier)))["key"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not isinstance(key, str):
            return None
        candidate = self.get(key)
        if candidate and identifier in candidate.link_ids() and self.can_resume(candidate):
            return candidate
        return None

    @contextmanager
    def exclusive(self, key: str, wait: float, *, publication: bool = False) -> Iterator[None]:
        """Several gateways can serve one home. One of them at a time writes or removes the record of a key."""
        _ensure_private_dir(self.root)
        suffix = ".publish.lock" if publication else ".lock"
        guard = FileLock(str(self.root / (_sha(key)[:3] + suffix)), mode=0o600)
        with replay._guarded(guard, wait):
            yield

    def renewed(self, binding: Binding) -> bool:
        """Another gateway saved this conversation after the copy here was read."""
        try:
            record = json.loads(read_shared(self._path(binding.key)))
            # A later writer can have the same or an earlier wall time. Compare the persisted conversation.
            return Binding.from_record(binding.key, record).to_record() != binding.to_record()
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return False

    def save(self, binding: Binding, *, required=False) -> None:
        with binding.owner_guard:
            if binding.fenced:
                if required:
                    raise _conflict("Conversation owner retired.", "owner_retired")
                return
            self._save(binding, required=required)

    def _save(self, binding: Binding, *, required=False) -> None:
        binding.updated_at = self.clock()
        try:
            with ExitStack() as held:
                # A long archive need not block a save. Only publication and the final check/removal exclude it.
                with suppress(OSError):
                    held.enter_context(self.exclusive(binding.key, RECORD_WAIT_S))
                held.enter_context(self.exclusive(binding.key, RECORD_WAIT_S, publication=True))
                self._write(binding)
        except OSError as exc:
            if required:
                raise BridgeError(
                    "Cannot persist the response binding. Restore write access or retry after the current writer finishes.",
                    code="upstream_unavailable",
                ) from exc
            # Memory stays authoritative in this process; only restart recovery is weakened.
            log.warning("binding record not saved: %s", type(exc).__name__)

    def _write(self, binding: Binding) -> None:
        current = binding.link_ids()
        # The side index is only a hint. Until the record commits, a new
        # link cannot pass the exact identifier check on a cold reader.
        for identifier in current - binding.linked:
            _atomic_write_json(self._link(identifier), {"key": binding.key})
        record = binding.to_record()
        _atomic_write_json(self._path(binding.key), record)
        if len(binding.emitted_calls) > MAX_EMITTED_CALLS:
            # Use the same history fence as a cold reader. Keep open calls
            # until the client returns their outputs.
            recent = record["emitted_calls"]
            binding.emitted_calls = {
                cid: entry for cid, entry in binding.emitted_calls.items() if cid in recent or cid in binding.calls
            }
            binding.incomplete_call_history = record["incomplete_call_history"]
        for identifier in binding.linked - current:
            self._link(identifier).unlink(missing_ok=True)
        binding.linked = current

    def replace_orphan(self, old, owner, receipt):
        """Return a locked successor. The stale writer can release only its own lock."""
        with old.owner_guard:
            if old.owner is not owner or old.fenced or owner._committed or not owner.no_readers():
                return None
            new = Binding.from_record(old.key, old.to_record())
            new.linked = set(old.linked)
            if new.prefix != receipt.data["prefix"]:
                new.answer_prefix_start = None
            new.prefix = list(receipt.data["prefix"])
            new.paused = {}
            new.last_response_id = None
            new.orphan = receipt
            new.orphan_since = time.monotonic()
            new.handle = owner.handle
            with self._lock:
                if self._bindings.get(old.key) is not old:
                    return None
                new.lock.acquire()
                old.fenced = True
                self._bindings[old.key] = new
            return new

    def forget(self, binding: Binding) -> None:
        self.drop(binding)
        self._path(binding.key).unlink(missing_ok=True)
        for identifier in binding.linked:
            self._link(identifier).unlink(missing_ok=True)

    def drop(self, binding: Binding) -> None:
        """Forget the copy in memory only."""
        with self._lock:
            self._bindings.pop(binding.key, None)
            self._evicted.pop(binding.key, None)
            for table in (self._responses, self._prefix):
                for k in [k for k, v in table.items() if v == binding.key]:
                    table.pop(k, None)

    def note_response(self, response_id: str, binding: Binding) -> None:
        with self._lock:
            self._responses[response_id] = binding.key
            while len(self._responses) > MAX_RESPONSE_ROWS:
                self._responses.popitem(last=False)

    def by_response(self, response_id: str) -> Binding | None:
        with self._lock:
            key = self._responses.get(response_id)
        if key is None:
            # Resolve only an exact, still-current response after index eviction.
            with self._lock:
                bindings = [*self._bindings.values(), *self._evicted.values()]
            candidate = next((b for b in bindings if b.last_response_id == response_id), None)
            if candidate is None:
                candidate = self.linked_binding(response_id)
        else:
            candidate = self.get(key)
        if candidate and candidate.last_response_id == response_id and self.can_resume(candidate):
            return candidate
        return None

    def index_prefix(self, binding: Binding) -> None:
        if not binding.prefix:
            return
        tip = chain_hashes(binding.scope, binding.prefix)[-1]
        with self._lock:
            for k in [k for k, v in self._prefix.items() if v == binding.key]:
                self._prefix.pop(k)
            self._prefix[tip] = binding.key
            while len(self._prefix) > MAX_RESPONSE_ROWS:
                self._prefix.popitem(last=False)

    def match_prefix(self, scope: str, hashes: list[str]) -> Binding | None:
        """The binding whose whole delivered prefix is the longest proper prefix of `hashes`."""
        chain = chain_hashes(scope, hashes)
        with self._lock:
            for i in range(len(chain) - 1, 0, -1):
                key = self._prefix.get(chain[i - 1])
                if key is not None:
                    break
            else:
                return None
        found = self.get(key)
        return found if found is not None and found.scope == scope else None

    def known(self) -> list[Binding]:
        with self._lock:
            return [*self._bindings.values(), *self._evicted.values()]

    def idle(self, now: float) -> list[Binding]:
        rows = self.known()
        return [b for b in rows if b.live_handle() is None and now - b.updated_at >= self.retention_seconds(b)]


# --- exchanges ---


@dataclass
class Out:
    """One wire-neutral event. Image generation carries only a scoped artifact descriptor."""

    kind: str
    key: str = ""
    text: str = ""
    item: dict[str, Any] | None = None
    status: str = ""
    code: str | None = None
    message: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


def integral_numbers(value: Any) -> Any:
    """Tool arguments arrive as a protobuf Struct, where every number is a double (10000 -> 10000.0).
    A client schema asking for an integer refuses 10000.0, so an integral double goes back to an int."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: integral_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [integral_numbers(v) for v in value]
    return value


def _route_of(session: Any) -> str:
    return ROUTE_SUBAGENT if getattr(session, "origin", "fork") == "prewarm" else ROUTE_WORKER


def _file_options(req: ProviderRequest) -> dict:
    return {"files": req.files} if req.files is not None else {}


def worker_timeout_message(seconds: float) -> str:
    return (
        f"The --worker-turn-timeout limit of {seconds:g} seconds ended this turn. "
        "Increase the limit before starting a longer turn."
    )


def _handed_over(bind, seconds, *, paused=False):
    """A gateway that ends hands its conversations over within a moment. Wait for that. It keeps the worker."""
    end = time.monotonic() + seconds
    while True:
        try:
            return bind()
        except BridgeError as exc:
            # None: another failure. False: another process has the worker, and a turn of it is open.
            idle = getattr(exc, "idle", None)
            if idle is None or not (idle or paused) or time.monotonic() >= end:
                raise
        time.sleep(0.1)


def _stop_reader(handle):
    """Stop only this generation. Never wait on an unbounded interrupt RPC."""
    from .upstream import request_deadline

    try:
        with request_deadline(time.monotonic() + 2):
            handle.interrupt()
    except (BridgeError, OSError):
        pass
    finally:
        if handle.status not in TERMINAL_TURN_STATES:
            handle._driver.detach()


class Exchange:
    """One HTTP request's share of a worker turn. Admission already happened when this exists."""

    # The service lists the turn as running, but nothing shows yet that it goes on with the results.
    unproven = False
    # The new reader still shows what the turn did before the results. That proves nothing.
    replaying = False
    # Sends the results of calls that a new reader shows late. Returns False when none is open.
    resend: Callable[[], bool] | None = None

    def __init__(
        self,
        bridge: WorkerBridge,
        state: _ProfileState,
        binding: Binding,
        req: ProviderRequest,
        handle: Any,
        *,
        mode: str,
        binding_kind: str,
        hashes: list[str],
        requested_effort: str | None,
    ) -> None:
        self.bridge = bridge
        self.state = state
        self.binding = binding
        self.req = req
        self.handle = handle
        self.session = handle.session
        self.mode = mode
        self.binding_kind = binding_kind
        self.hashes = hashes
        self.requested_effort = requested_effort
        self.route = _route_of(self.session)
        self.response_id = ("chatcmpl-" if req.wire == "chat" else "resp_") + secrets.token_hex(12)
        self.tool_calls = 0
        self.policy_violation: str | None = None
        self.final_status: str | None = None
        self.error_code: str | None = None
        self._buffer: deque[TurnEvent] = deque()
        self.response_usage: dict[str, Any] = {}
        self.pause_estimate: dict[str, int] = {}
        self.model_calls = 0
        self.model_ms: list[int] = []
        self._texts: dict[str, list[str]] = {}
        # Every text delta in stream order (chat wire progress lines included): the whole reply's hash.
        self._ordered: list[str] = []
        self._closed = False
        self._committed = False
        # The verdict at commit. A retired owner never commits.
        self._final_effort: tuple[str, str] | None = None
        self._final_model: tuple[str | None, str] | None = None
        self.no_readers: Callable[[], bool] | None = None
        self.environment: EnvironmentSpec = getattr(self.session, "environment", NONE)
        self.instruction_delivery = getattr(handle, "signals", {}).get("instructions", "unverified")
        # Tool outputs resume an existing submission. They do not admit a new developer field.
        if mode in ("continue", "resume") and developer_instructions(req, self.environment) != getattr(
            self.session, "client_instructions", None
        ):
            self.instruction_delivery = "unverified"
        self.progress_lines = 0
        # Set by _admit when this turn will provision the managed container (its first turn).
        self.announce = False
        self._output_seen = False
        self._polled_at = time.monotonic()
        self._last_container: tuple[Any, Any] | None = None

        self._images: set[str] = set()
        self._input: WorkerInput | None = None
        self.fresh = False
        self._left = False
        self.left_out = 0  # Older entries of the history that this new worker did not get.
        self._spare_of: Exchange | None = None
        self.spare_submitted = False
        self.on_spare_refusal: Callable[[PolicyRefusal], None] | None = None
        self.prior_hedge_refusal: Callable[[], bool] | None = None
        self.timings: dict[str, int] = {}
        self.recovery = None

    def _spare_may_submit(self, deadline, cancel):
        # Silence, including a lost Attach, says nothing about the primary's service decision.
        while self.handle.status not in TERMINAL_TURN_STATES:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or cancel.wait(min(remaining, 0.05)):
                return False
        cause = self.handle.upstream_error
        return (
            self.handle.status == "failed"
            and self.handle.closed_by_service
            and self.handle.first_output_ms is None
            and type(cause) is AsbRpcError
            and str(cause.rpc_code).lower()
            in {"overloaded", "server_overloaded", "server_busy", "worker_overloaded", "unavailable", "14"}
        )

    def open_spare(self, key: str, *, deadline: float, cancel: threading.Event) -> Exchange | None:
        acquire = getattr(self.state.pool, "acquire_spare", None)
        if (
            not acquire
            or not self.fresh
            or self.mode != "new_turn"
            or self._input is None
            or self.route != ROUTE_WORKER
            or self.environment.mode != "none"
            or self.req.tools
            or self.session.isolation != "isolated"
            or self.session.tool_meta
            or self._closed
            or self.req.helper
            or self.req.previous_response_id
            or self.req.submission_key
            or not re.fullmatch(r"gw1:hedge:[a-f0-9]{32}", key)
            or cancel.is_set()
            or time.monotonic() >= deadline
        ):
            return None
        session = acquire(key, primary=self.session, deadline=deadline, cancel=cancel)
        if session is None or session is self.session or session.key != key or session.pool is not self.state.pool:
            return None
        other = None
        refusal = None
        try:
            if (
                cancel.is_set()
                or (self.prior_hedge_refusal and self.prior_hedge_refusal())
                or time.monotonic() >= deadline
                or session.origin != "fork"
                or session.isolation != "isolated"
                or session.environment.mode != "none"
                or session.tool_meta
                or not self._spare_may_submit(deadline, cancel)
                or cancel.is_set()
                or time.monotonic() >= deadline
                or (self.prior_hedge_refusal and self.prior_hedge_refusal())
            ):
                return None
            with self.req.turn_use("hedge") as attach:
                self.spare_submitted = True
                handle = session.start_turn(
                    self._input,
                    model=self.req.model,
                    effort=self.req.effort,
                    client_policy=self.req.client_policy,
                    deadline=deadline,
                    cancel_event=cancel,
                    **_file_options(self.req),
                )
                attach(handle)
            other = Exchange(
                self.bridge,
                self.state,
                Binding(key, "one_shot", self.binding.scope),
                self.req,
                handle,
                mode=self.mode,
                binding_kind=self.binding_kind,
                hashes=self.hashes,
                requested_effort=self.requested_effort,
            )
            other._spare_of = self
            other.response_id = self.response_id
            return other
        except PolicyRefusal as exc:
            refusal = exc
            if self.on_spare_refusal:
                self.on_spare_refusal(exc)
            raise
        finally:
            if other is None:
                try:
                    self.state.pool.release(key, binding=session.binding())
                except Exception:
                    if refusal is None:
                        raise
                    log.warning("Spare cleanup failed after a service policy refusal")

    def adopt_spare(self, other: Exchange) -> None:
        """Transfer the locked logical binding without changing the loser's session."""
        if (
            other._spare_of is not self
            or self._closed
            or not self.binding.lock.locked()
            or other.state is not self.state
            or other.req is not self.req
        ):
            raise _conflict("Invalid spare transfer.", "spare_transfer")
        self._final_model = self._model_evidence()
        self._final_effort = self._effort()
        target = self.binding
        target.worker_key = other.session.key
        target.record_worker(short_hash(other.session.thread_id, 16), other.session.generation)
        target.handle = other.handle
        self.state.store.save(target)
        if self.req.receipt:
            self.req.receipt.save(
                state="active",
                key=target.key,
                turn_id=other.handle.turn_id,
                thread_hash=short_hash(other.session.thread_id, 32),
                generation=target.generation,
                prefix=target.prefix,
                response_id=self.response_id,
            )
        other.binding = target
        if self.req.receipt:
            self.req.receipt.before_publish = other.commit
        other._spare_of = None
        self._closed = True

    # --- truthful metadata ---

    def _effort(self) -> tuple[str, str]:
        previous = self.binding.effort_confirmation
        key = (self.session.thread_id, self.session.generation, self.requested_effort)
        follow_up = self.mode in ("continue", "resume")
        if follow_up and previous and previous[:3] != key:
            # The handle still contains the first request's signals.
            return "unconfirmed", "unverified"
        update = self.handle.signals.get("configurationUpdate")
        if isinstance(update, dict) and update.get("effort"):
            value = str(update["effort"])
            if follow_up and previous == (*key, value):
                return value, "carried"
            return value, "configuration_update"
        if previous and previous[:3] == key:
            return previous[3], "carried"
        known = getattr(self.session, "effective_effort", None)
        if known and (self.requested_effort is None or known == self.requested_effort):
            return str(known), "carried"
        return "unconfirmed", "unverified"

    def confirmed_effort(self) -> str:
        return self._effort()[0]

    def confirmed_window(self) -> str:
        window = self.handle.signals.get("modelContextWindow") or self.session.confirmed.get("context_window")
        return str(window) if window else "unconfirmed"

    def billing_basis(self) -> str:
        return str(self.session.confirmed.get("billing_basis") or getattr(self.session, "strategy", "") or "unknown")

    def headers(self) -> dict[str, str]:
        return {
            "x-dot-bridge-route": self.route,
            "x-dot-bridge-billing": billing_of(self.route),
            "x-dot-bridge-binding": self.binding_kind,
            "x-dot-bridge-confirmed-effort": self.confirmed_effort(),
            "x-dot-bridge-context-window": self.confirmed_window(),
            "x-dot-bridge-worker-generation": str(self.session.generation),
            "x-dot-bridge-instructions": self.instruction_delivery,
            "x-dot-bridge-billing-basis": self.billing_basis(),
            "x-dot-bridge-environment": self.environment.mode,
            **({"x-dot-bridge-history-entries-omitted": str(self.left_out)} if self.left_out else {}),
        }

    def _model_evidence(self) -> tuple[str | None, str]:
        signals = self.handle.signals
        for name, key in (("modelRerouted", "to_model"), ("configurationUpdate", "model")):
            update = signals.get(name)
            if isinstance(update, dict) and isinstance(update.get(key), str) and update[key]:
                return update[key], name
        if self.final_status == "completed":
            reroute = self.session.confirmed.get("rerouted_to")
            if reroute:
                return reroute, "modelRerouted"
            return self.req.model, "accepted"
        return None, "unconfirmed"

    def model_evidence(self) -> tuple[str | None, str]:
        return self._final_model or self._model_evidence()

    def log_fields(self) -> dict[str, Any]:
        effort, evidence = self._final_effort or self._effort()
        model, model_evidence = self.model_evidence()
        return {
            "requested_model": self.req.model,
            "effective_model": model,
            "model_evidence": model_evidence,
            "route": self.route,
            "billing": billing_of(self.route),
            "binding": self.binding_kind,
            "mode": self.mode,
            "generation": self.session.generation,
            "instructions": self.instruction_delivery,
            "instruction_tokens_estimate": (
                0 if self.mode in ("continue", "resume") else self.handle.signals.get("instruction_tokens_estimate")
            ),
            "strategy": getattr(self.session, "strategy", None),
            "billing_basis": self.billing_basis(),
            "confirmed_effort": effort,
            "effort_evidence": evidence,
            "confirmed_context_window": self.confirmed_window(),
            "history_entries_omitted": self.left_out or None,
            "worker": short_hash(self.session.thread_id),
            "tool_calls": self.tool_calls,
            "recovery": self.mode == "recovery" or None,
            "policy_violation": self.policy_violation,
            "environment": self.environment.mode,
            # Reading the handle fills the attempt-relative measurement when available.
            "first_output_ms": getattr(self.handle, "first_output_ms", None),
            "first_event_ms": getattr(self.handle, "first_event_ms", None),
            **self.timings,
        }

    def early_failure(self) -> BridgeError | None:
        """Return a known refusal before headers, preserving any buffered output for streaming."""
        if self.handle.status not in ("failed", "interrupted") or self._output_seen:
            return None
        self._protect_lost_stream(self.handle.error_code)
        # A terminal may race the configuration signal that ended prime().
        if not self._buffer or not self._buffer[-1].terminal:
            self._buffer.extend(self.handle.events(timeout=0))
        if any(ev.type in ("text_delta", "reasoning_delta", "image_generation", "tool_call") for ev in self._buffer):
            return None
        if self.handle.error_code == dot_limits.DAILY:
            return BridgeError(dot_limits.DAILY_MESSAGE, code=dot_limits.DAILY)
        if self.handle.error_code == dot_limits.WORKER:
            cause = getattr(self.handle, "upstream_error", None)
            refusal = DotWorkerLimitError(
                dot_limits.refusal_text(dot_limits.retry_fields(cause)),
                method=getattr(cause, "method", None),
                rpc_code=getattr(cause, "rpc_code", None),
                codex_error_info=getattr(cause, "codex_error_info", None),
                status_code=getattr(cause, "status_code", None),
                retry_after=getattr(cause, "retry_after", None),
            )
            if isinstance(cause, BaseException):
                refusal.__cause__ = cause
            return refusal
        code = self.handle.error_code
        cause = getattr(self.handle, "upstream_error", None)
        # A history replay can report only that a prior turn failed. Preserve its response.failed
        # terminal unless the service supplied a specific refusal or an HTTP/RPC status.
        if code in UPSTREAM_GENERIC_CODES and not upstream_status(cause):
            return None
        if isinstance(cause, BridgeError) and cause.code == code:
            return cause
        cls = CLOUD_ENV_ERRORS.get(str(code or ""))
        if cls is None:
            if code and code not in ("turn_failed", "worker_failed"):
                return BridgeError(
                    self.handle.error_message or "Worker refused the turn. Check gateway status.", code=code
                )
            return None
        message = str(self.handle.error_message or "The worker environment refused the turn.")
        if cls is CloudEnvBusyError:
            return CloudEnvBusyError(message, retry_after=CLOUD_ENV_BUSY_RETRY_S)
        return cls(message)

    def prime(self, wait_s: float = CONFIRM_WAIT_S) -> None:
        """Read ahead until the server confirms the effort, content starts, or `wait_s` passes."""
        if self._buffer:
            return
        # A terminal failure may already have queued output behind configuration.
        if self.handle.status in ("failed", "interrupted"):
            self._buffer.extend(self.handle.events(timeout=0))
            return
        if isinstance(self.handle.signals.get("configurationUpdate"), dict):
            return
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            got = False
            for ev in self.handle.events(timeout=min(0.5, max(0, end - time.monotonic()))):
                got = True
                self._buffer.append(ev)
                if ev.type == "signal":
                    # Buffered signals are accounted once by stream().
                    if ev.kind == "configurationUpdate" or time.monotonic() >= end:
                        return
                    continue
                return
            if not got and self.handle.status == TURN_AWAITING_TOOLS:
                return
            if self.handle.status in TERMINAL_TURN_STATES and not got:
                return

    def _signal(self, ev: TurnEvent) -> None:
        if ev.kind == REPLAY_END:
            self.replaying = False
        if ev.kind == "usage":
            add_usage(self.response_usage, ev.data)
            self.model_calls += 1
            if isinstance(ev.data.get("model_ms"), int):
                self.model_ms.append(ev.data["model_ms"])
        if ev.data.get("policy_violation"):
            self.policy_violation = str(ev.data["policy_violation"])

    def _events(self, timeout: float) -> Iterator[TurnEvent]:
        while self._buffer:
            yield self._buffer.popleft()
        yield from self.handle.events(timeout=timeout)

    def _call_item(self, call: ToolCall) -> dict[str, Any]:
        # A restart between the tool item and response.completed must keep its call identity.
        nonce = _sha(compact([self.response_id, call.request_id]))
        call_id = "call_" + nonce[:24]
        custom = call.kind == "custom"
        item: dict[str, Any] = {
            "type": "custom_tool_call" if custom else "function_call",
            "id": ("ctc_" if custom else "fc_") + nonce[24:44],
            "status": "completed",
            "call_id": call_id,
            "name": call.name,
        }
        if call.namespace:
            item["namespace"] = call.namespace
        if custom:
            item["input"] = call.arguments if isinstance(call.arguments, str) else compact(call.arguments)
        else:
            args = call.arguments
            item["arguments"] = compact(integral_numbers(args)) if not isinstance(args, str) else args
        self.binding.calls[call_id] = call.request_id
        self.binding.emitted_calls[call_id] = {"name": call.name, "namespace": call.namespace, "kind": call.kind}
        self.tool_calls += 1
        return item

    def _progress(self, text: str) -> Out:
        self.progress_lines += 1
        if self.req.wire == "chat":
            # Chat has no reasoning items: progress is commentary in the reply, so it is part of the echo.
            self._ordered.append(text)
        return Out("progress", key="progress", text=text)

    def _container_progress(self) -> Out | None:
        """While a managed turn has produced nothing, say what its container is doing (it can sit in
        `starting` for minutes when the account's fork slot is still held)."""
        if self.environment.mode != "managed" or self._output_seen:
            return None
        now = time.monotonic()
        if now - self._polled_at < CONTAINER_POLL_S:
            return None
        self._polled_at = now
        status = getattr(self.session, "container_status", lambda: None)()
        if not status:
            return None
        key = (status.get("status"), status.get("phase"))
        if key == self._last_container:
            return None
        self._last_container = key
        phase = status.get("phase") or "unknown"
        return self._progress(f"Container {phase} ({status.get('status')}).\n")

    def _protect_lost_stream(self, code):
        receipt = self.req.receipt
        if not self.environment.own_tools or not receipt or receipt.data.get("state") not in ("submitting", "active"):
            return
        if code in ("stream_lost", "turn_stalled") or replay.transport_failure(
            getattr(self.handle, "upstream_error", None)
        ):
            with self.binding.owner_guard:
                if not self.binding.fenced:
                    self.bridge._remember_running(self.state, self.binding, receipt, self.session.thread_id)

    def abandon(self, elapsed=0):
        if self.handle.status in TERMINAL_TURN_STATES:
            return
        self.error_code = "stream_lost"
        receipt = self.req.receipt
        if receipt and receipt.data:
            # A repeat needs a fresh replay from the beginning, including already consumed events.
            receipt.leave_reader(self.req.account_scope, elapsed)
            self._protect_lost_stream("stream_lost")
            self.handle._driver.detach()
            self._left = True
        else:
            _stop_reader(self.handle)

    def _mark_stalled(self):
        receipt = self.req.receipt
        if receipt and receipt.data:
            receipt.save(
                **(receipt.data | {"abandoned": True, "stalled": True, "safe": receipt.safe and not self._output_seen})
            )

    def stream(self, keepalive_s: float) -> Iterator[Out]:
        pending: list[ToolCall] = []
        if self.announce:
            self.announce = False
            yield self._progress(PROVISIONING_NOTE)
        silent_since = time.monotonic()
        while True:
            if self.unproven and time.monotonic() - silent_since >= replay.MAX_OUTAGE_S:
                yield self._give_up(f"was silent for {replay.MAX_OUTAGE_S:g} seconds after a tool result")
                return
            got = False
            # A busy reader can keep yielding control signals past its queue wait timeout.
            poll_at = time.monotonic() + keepalive_s
            for ev in self._events(keepalive_s):
                got = True
                silent_since = time.monotonic()
                if time.monotonic() >= poll_at:
                    yield Out("keepalive")
                    poll_at = time.monotonic() + keepalive_s
                if (
                    ev.type in ("text_delta", "reasoning_delta", "tool_call", "image_generation")
                    or ev.kind == "environmentActivity"
                ):
                    self._output_seen = True
                    # A later Attach repeats the reasoning too, so it proves nothing.
                    if ev.type != "reasoning_delta":
                        self.unproven = self.unproven and self.replaying
                if ev.type == "text_delta":
                    key = str(ev.data.get("item_id") or "")
                    self._texts.setdefault(key, []).append(ev.text)
                    self._ordered.append(ev.text)
                    yield Out("text", key=key, text=ev.text)
                elif ev.type == "image_generation":
                    identity = ev.data.get("id")
                    if identity not in self._images:
                        self._images.add(identity)
                        digest = ev.data.get("artifact", {}).get("sha256")
                        if digest:
                            self.binding.emitted_images.append(digest)
                            self.binding.emitted_images = self.binding.emitted_images[-MAX_EMITTED_TEXTS:]
                        yield Out("image_generation", item=ev.data)
                elif ev.type == "signal" and ev.kind == "environmentActivity":
                    line = progress_line(ev.data)
                    if line:
                        yield self._progress(line)
                elif ev.type == "reasoning_delta":
                    yield Out("reasoning", key=str(ev.data.get("summary_index") or 0), text=ev.text)
                elif ev.type == "tool_call" and ev.tool_call is not None:
                    pending.append(ev.tool_call)
                elif ev.type == "signal":
                    self._signal(ev)
                    if ev.kind == "usage" and self.req.wire == "responses" and self.req.stream:
                        yield Out("usage", usage=dict(self.response_usage))
                elif ev.terminal:
                    self.final_status = ev.type
                    if ev.type == "completed":
                        yield Out("end", status="completed", usage=dict(self.response_usage))
                    else:
                        self.error_code = ev.code or ev.type
                        self._protect_lost_stream(self.error_code)
                        yield Out(
                            "end",
                            status="failed",
                            code=self.error_code,
                            message=ev.message,
                            usage=dict(self.response_usage),
                        )
                    return
            if self.handle.status == TURN_AWAITING_TOOLS:
                if self.resend:
                    try:
                        sent = self.resend()
                    except PolicyRefusal:
                        raise
                    except BridgeError as exc:
                        log.warning("late tool result not delivered: %s", exc.code)
                        yield self._give_up("did not take a tool result")
                        return
                    if sent:
                        pending.clear()
                        self.unproven = False
                        yield Out("keepalive")
                        continue
                emitted = set(self.binding.calls.values()) | set(self.binding.answered)
                fresh = [c for c in pending if c.request_id not in emitted]
                if not fresh:
                    stale = [c for c in self.handle.pending_tool_calls() if c.request_id not in emitted]
                    fresh = stale
                if fresh:
                    items = [self._call_item(call) for call in fresh]
                    if self.handle.turn_id:
                        self.binding.leading_text = self.req.leading_text
                        self.binding.paused = dict(
                            turn_id=self.handle.turn_id,
                            generation=self.session.generation,
                            thread_hash=short_hash(self.session.thread_id, 32),
                            calls=dict(self.binding.calls),
                            leading_policy=_sha(self.req.leading_text),
                            upstream={c.request_id: c.call_id for c in fresh if c.call_id},
                        )
                        self.state.store.save(self.binding, required=True)
                    for item in items:
                        yield Out("tool_call", item=item)
                    self.final_status = "tool_pause"
                    if not self.response_usage:
                        self.pause_estimate = {
                            "input_tokens": estimate_tokens(
                                compact([self.req.instructions, self.req.items, self.req.tools])
                            ),
                            "output_tokens": estimate_tokens("".join(self._ordered) + compact(items)),
                        }
                    # A paused handle can still contain counters from the previous tool call.
                    yield Out("end", status="completed", usage=self.response_usage)
                    return
                # Let the HTTP owner check its readers even when a stale pause keeps recurring.
                yield Out("keepalive")
                if self.binding.fenced:
                    return
                self._fail_calls([c.request_id for c in self.handle.pending_tool_calls()], "superseded")
                continue
            if not got and self.handle.status in TERMINAL_TURN_STATES:
                if getattr(getattr(self.handle, "_driver", None), "terminal_pending", False) is True:
                    yield Out("keepalive")
                    continue
                if self.handle.error_code == PolicyRefusal.code:
                    raise self.handle.upstream_error or PolicyRefusal()
                self.final_status, self.error_code = "failed", "turn_finished"
                yield Out("end", status="failed", code="turn_finished", message="The worker turn already ended.")
                return
            # Control-only events must still give the HTTP writer a chance to check its readers.
            note = self._container_progress() if not got else None
            yield note if note is not None else Out("keepalive")

    def _give_up(self, what: str) -> Out:
        """End a turn that does not go on after a tool result. A repeat starts a new worker from its history.

        Such a turn has no effects at the service: a worker with an environment gets no client tools.
        """
        message = f"The worker turn {what}. Send the full conversation again."
        _stop_reader(self.handle)
        self.binding.hash_version = 0
        self.final_status, self.error_code = "failed", "turn_stalled"
        return Out("end", status="failed", code="turn_stalled", message=message, usage=dict(self.response_usage))

    def _fail_calls(self, request_ids: list[str], why: str) -> None:
        for rid in request_ids:
            if rid in self.binding.answered:
                # The service has the result. Only its confirmation was lost, so the reader still shows the call.
                self.handle._driver.close_call(rid)
                continue
            try:
                self.handle.submit_tool_output(
                    rid, f"The client returned no result for this call ({why}).", success=False
                )
            except ThreadNotFoundError:
                # The service closed this call long ago. A reader that lost its stream waits for it before it attaches.
                self.handle._driver.close_call(rid)
            except PolicyRefusal:
                raise
            except BridgeError:
                continue
        for cid in [c for c, r in self.binding.calls.items() if r in request_ids]:
            self.binding.calls.pop(cid, None)

    def commit(self, *, required=True):
        """Make the continuation durable under the binding lock before success can escape."""
        with self.binding.owner_guard:
            if self.binding.fenced:
                if required:
                    raise _conflict("Conversation owner retired.", "owner_retired")
                return
            self._commit(required=required)

    def _commit(self, *, required):
        if not self._committed:
            texts = ["".join(parts) for parts in self._texts.values()]
            whole = "".join(self._ordered)
            for text in [*texts, whole]:
                if text.strip():
                    self.binding.emitted_texts.append(text_hash(text))
            self.binding.emitted_texts = self.binding.emitted_texts[-MAX_EMITTED_TEXTS:]
            if self.error_code == PolicyRefusal.code or self.handle.error_code == PolicyRefusal.code:
                self.binding.refused_input = _sha(compact(self.hashes))
                if self.req.receipt:
                    self.req.receipt.refuse()
            if self.handle.status in TERMINAL_TURN_STATES:
                self.binding.calls = {}
                self.binding.paused = {}
                self.binding.leading_text = None
                self.binding.handle = None
                _count_turn(self.binding, self.handle)
            # Capture the verdict while the binding lock still excludes the next request.
            self._final_effort = self._effort()
            self._final_model = self._model_evidence()
            effort, evidence = self._final_effort
            self.binding.effort_confirmation = (
                (self.session.thread_id, self.session.generation, self.requested_effort, effort)
                if evidence != "unverified"
                else None
            )
            if (
                self.req.receipt
                and self.binding.suspected_submission == self.req.receipt.path.stem
                and not self.error_code
            ):
                self.binding.suspected_submission = None
            if self.req.ordered_output and self.final_status in ("completed", "tool_pause"):
                output = self.req.ordered_output()
                tip = None
                if self.req.credit_history_complete and output is not None:
                    chain = chain_hashes(self.binding.scope, [*self.hashes, *(item_hash(item) for item in output)])
                    tip = chain[-1] if chain else None
                self.binding.credit_history = (self.session.origin, tip)
            elif not self.req.ordered_output or self._output_seen:
                self.binding.credit_history = None
            self.binding.last_response_id = self.response_id if self.req.store else None
            if self.req.store:
                self.state.store.note_response(self.response_id, self.binding)
            self.state.store.index_prefix(self.binding)
            self.state.store.save(self.binding, required=required)
            self._committed = True

    def close(self, *, client_gone: bool = False) -> None:
        if self._closed or self._spare_of is not None:
            return
        self._closed = True
        try:
            if self.handle.error_code == "turn_stalled":
                self.recovery = "silence_unconfirmed"
                self._mark_stalled()
            if client_gone and self.handle.status not in TERMINAL_TURN_STATES:
                self.handle.interrupt()
                self.final_status = "interrupted"
                self.error_code = "client_disconnected"
            if not self._committed:
                self.commit(required=False)
        finally:
            try:
                if self._left:
                    # Nobody reads this turn here. The client can come back at any gateway of this home.
                    with suppress(BridgeError, Timeout, OSError):
                        self.state.pool.hand_over([self.binding.worker_key or self.binding.key])
            finally:
                with self.binding.owner_guard:
                    self.binding.lock.finishing()
                    self.binding.owner = None
                    self.binding.lock.release()


@dataclass
class _ProfileState:
    pool: Any
    store: BindingStore
    last_sweep: float = 0.0


class WorkerBridge:
    """Per-gateway owner of worker pools (one per profile home) and their binding stores."""

    def __init__(
        self,
        pool_factory: Callable[[Any, Any], Any],
        *,
        environment: str = "none",
        allow_environment_header: bool = False,
        allow_writes: bool = False,
        network: bool = False,
        clock: Callable[[], float] = time.time,
        transcript_window_share: float = DEFAULT_TRANSCRIPT_WINDOW_SHARE,
        janitor: bool = True,
        pc_root: str | None = None,
        allow_codex_credits: bool = False,
        paused_retention_s: float = 0,
    ) -> None:
        if environment == "dot_workspace":
            raise EnvironmentUnsupported(DOT_WORKSPACE_REFUSAL)
        if environment not in WORKER_ENVIRONMENT_MODES:
            raise ValidationError(f"worker environment must be one of {', '.join(WORKER_ENVIRONMENT_MODES)}.")
        self.paused_retention_s = paused_retention_s
        self.pool_factory = pool_factory
        self.environment = environment
        # The subagent plane (Prewarm threads) spends Codex credits: refused unless the operator opted in.
        self.allow_codex_credits = bool(allow_codex_credits)
        # pc_readonly reads only this folder; validated at start so a bad root fails the gateway, loudly.
        self.pc_root = validate_pc_root(pc_root) if environment == "pc_readonly" else None
        if self.pc_root is not None:
            log.warning("pc_readonly workers: a remote model can read every file under %s on this PC", self.pc_root)
        self.allow_environment_header = bool(allow_environment_header)
        # Writes and network apply to managed containers only; both are operator opt-ins.
        self.allow_writes = bool(allow_writes)
        self.network = bool(network)
        self.clock = clock
        transcript_budget_chars(None, share=transcript_window_share)  # validates the share
        self.transcript_window_share = float(transcript_window_share)
        self._lock = threading.Lock()
        self._states: dict[str, _ProfileState] = {}
        # Idle bindings are released by a background janitor, never on a client request: a release is
        # an ArchiveThread RPC per binding.
        self._janitor_stop = threading.Event()
        self._janitor: threading.Thread | None = None
        self._janitor_enabled = bool(janitor)
        self._closing = False

    def state(self, pctx: Any, bundle: Any) -> _ProfileState:
        home = str(pctx.codex_home)
        with self._lock:
            if self._closing:
                raise BridgeError("Gateway shutting down.", code="upstream_unavailable")
            found = self._states.get(home)
            if found is None:
                pool = self.pool_factory(pctx, bundle)
                store = BindingStore(
                    Path(home) / ".dot_bridge" / "bindings",
                    clock=self.clock,
                    tool_deadline_s=getattr(pool, "tool_deadline_s", 0),
                    paused_retention_s=self.paused_retention_s,
                )
                found = _ProfileState(pool, store)
                self._states[home] = found
            if self._janitor_enabled and self._janitor is None and not self._janitor_stop.is_set():
                self._janitor = threading.Thread(target=self._janitor_loop, name="worker-janitor", daemon=True)
                self._janitor.start()
        return found

    def transcript_chars(self, window_tokens: int | None) -> int:
        return transcript_budget_chars(window_tokens, share=self.transcript_window_share)

    def _janitor_loop(self) -> None:
        while not self._janitor_stop.wait(SWEEP_INTERVAL_S):
            # Drain a single snapshot in small batches. Sleeping a full interval
            # after every eight releases let expired conversations accumulate.
            attempts = self._sweep_idle()
            while sum(islice(attempts, SWEEP_MAX_RELEASES)) == SWEEP_MAX_RELEASES:
                if self._janitor_stop.wait(1.0):
                    return

    def sweep_all(self, *, max_releases: int = SWEEP_MAX_RELEASES) -> int:
        """Attempt at most max_releases idle worker releases across all profiles."""
        return sum(islice(self._sweep_idle(), max(0, max_releases)))

    def _sweep_idle(self):
        with self._lock:
            states = list(self._states.values())
        for st in states:
            if self._janitor_stop.is_set():
                return
            try:
                yield from self._sweep(st)
            except Exception as exc:  # noqa: BLE001 - the janitor must outlive one profile's failure
                log.warning("idle sweep failed: %s", type(exc).__name__)

    def hand_over(self) -> int:
        """Give each conversation that no request uses to the next gateway on this home, also in a tool pause."""
        # The successor can now renew bindings still cached by this draining listener.
        self._janitor_stop.set()
        with self._lock:
            states = list(self._states.values())
        given = 0
        for st in states:
            free = [b for b in st.store.known() if b.lock.acquire(blocking=False)]
            try:
                for binding in free:
                    if live := binding.live_handle():
                        # The next gateway reads this turn from here on and sends its tool results.
                        live._driver.detach()
                        binding.handle, binding.calls = None, {}
                given += st.pool.hand_over([b.worker_key or b.key for b in free if not b.suspected_submission])
            finally:
                for binding in free:
                    binding.lock.release()
        return given

    def begin_shutdown(self) -> None:
        with self._lock:
            self._closing = True
        self._janitor_stop.set()

    def close(self) -> None:
        self.begin_shutdown()
        janitor, self._janitor = self._janitor, None
        if janitor is not None:
            janitor.join(timeout=5.0)
        with self._lock:
            states = list(self._states.values())
            self._states.clear()
        for st in states:
            try:
                # A restarted gateway adopts its workers mid tool call; the pool's janitor archives the rest.
                for binding in st.store.known():
                    if (
                        binding.suspected_submission
                        and not binding.lost_submission
                        and binding.lock.acquire(blocking=False)
                    ):
                        try:
                            self._check_prior_submission(st, binding, closing=True)
                        except (BridgeError, OSError) as exc:
                            # This worker still has an uncertain dispatch. Leave the other workers free to close.
                            if session := st.pool.get(binding.worker_key or binding.key):
                                session.running_receipt = binding.suspected_submission
                            log.warning("Could not check a lost submission on close: %s", type(exc).__name__)
                        finally:
                            binding.lock.release()
                st.pool.close(keep_adoptable=True)
            except Exception as exc:  # noqa: BLE001 - shutdown must close every profile's pool
                log.warning("worker pool close failed: %s", type(exc).__name__)

    def _sweep(self, st: _ProfileState) -> Iterator[int]:
        now = self.clock()
        st.last_sweep = now
        for binding in st.store.known():
            if binding.lock.locked():
                self._recover_ownerless(st, binding)
        for binding in sorted(st.store.idle(now), key=lambda b: b.updated_at):
            if self._janitor_stop.is_set():
                return
            if not binding.lock.acquire(blocking=False):
                continue
            try:
                if self._janitor_stop.is_set():
                    return
                # Re-checked under the lock: a request may have revived the binding since idle() ran.
                if binding.live_handle() is not None or now - binding.updated_at < st.store.retention_seconds(binding):
                    continue
                with st.store.exclusive(binding.key, 0):
                    # Another gateway on this home can have continued the conversation since it was read here.
                    if not st.store.renewed(binding):
                        st.pool.release(binding.worker_key or binding.key, archive=True)
                    with st.store.exclusive(binding.key, 0, publication=True):
                        if st.store.renewed(binding):
                            st.store.drop(binding)
                            continue
                        st.store.forget(binding)
            except BridgeError as exc:
                log.warning("idle worker not released: %s", exc.code)
            except OSError as exc:  # Also a timeout: another gateway writes this record now.
                log.warning("idle conversation not cleaned yet: %s", type(exc).__name__)
            finally:
                binding.lock.release()
            yield 1

    def environment_for(self, req: ProviderRequest) -> EnvironmentSpec:
        """`<slug>@cloud` selects managed; else the header (none always, managed only with
        --allow-environment-header, or the gateway default); else the gateway default (--worker-environment)."""
        mode = self.environment
        header = req.environment
        if header == "dot_workspace":
            raise EnvironmentUnsupported(DOT_WORKSPACE_REFUSAL)
        if header is not None and header != mode:
            # `none` only takes rights away, so it needs no permission.
            if header != "none" and not self.allow_environment_header:
                raise ValidationError(
                    "x-dot-bridge-environment is not enabled on this gateway (serve --allow-environment-header)."
                )
            if header not in ("none", "managed"):
                raise ValidationError(
                    f"x-dot-bridge-environment {header!r} is available only as the gateway default "
                    "(serve --worker-environment)."
                )
            mode = header
        if req.cloud_alias:
            if header is not None and header != "managed":
                raise ValidationError("A `@cloud` model runs in a managed container; drop x-dot-bridge-environment.")
            mode = "managed"
        if mode != "none" and req.request_kind != "turn":
            # Compaction and summaries need no tools. Leave the account's fork slot to the turn.
            return NONE
        if mode == "managed":
            return EnvironmentSpec("managed", allow_writes=self.allow_writes, network=self.network)
        if mode == "pc_readonly":
            return EnvironmentSpec(mode, pc_cwd=self.pc_root)
        return EnvironmentSpec(mode)

    def _resolve_binding(
        self, st: _ProfileState, req: ProviderRequest, principal_id: str, hashes: list[str]
    ) -> tuple[Binding, str]:
        scope = binding_scope(principal_id, req.agent_name, req.lane)
        if req.previous_response_id:
            found = st.store.by_response(req.previous_response_id)
            if found is None and req.conv_id and req.conv_source == "header":
                # A cold process can look up the explicit conversation without scanning other bindings.
                candidate = st.store.get(binding_key(principal_id, req.conv_id, req.agent_name, req.lane))
                if candidate and candidate.last_response_id == req.previous_response_id:
                    found = st.store.by_response(req.previous_response_id)
            if found is None or found.scope != scope:
                raise ValidationError("Unknown or expired previous_response_id. Resend the full conversation.")
            if (
                req.conv_id
                and req.conv_source != "cache_key"
                and found.key != binding_key(principal_id, req.conv_id, req.agent_name, req.lane)
            ):
                raise ValidationError("previous_response_id belongs to a different conversation.")
            return found, "previous_response"
        if req.conv_id and req.conv_source != "cache_key":
            key = binding_key(principal_id, req.conv_id, req.agent_name, req.lane)
            kind = req.conv_source or "header"
            return st.store.get(key) or st.store.create(key, kind, scope), kind
        found = st.store.match_prefix(scope, hashes)
        owner = None
        offset = len(found.prefix) if found and hashes[: len(found.prefix)] == found.prefix else 0
        suffix = req.items[offset:]
        results = {item["call_id"] for item in suffix if item.get("type") in OUTPUT_TYPES}
        declarations = {item["call_id"] for item in suffix if item.get("type") in CALL_TYPES} if results else set()
        for cid in results | declarations:
            candidate = found if found and cid in found.paused.get("calls", {}) else st.store.linked_binding(cid)
            if not candidate or candidate.scope != scope or cid not in candidate.paused.get("calls", {}):
                continue
            if not candidate.prefix or hashes[: len(candidate.prefix)] != candidate.prefix:
                # An edited copy of the history is separate work. The original pause stays with its owner.
                continue
            if owner and owner.key != candidate.key:
                raise _tool_result_conflict(
                    "These tool results belong to different conversations. Send them separately.", "mixed_tool_results"
                )
            owner = candidate
        if owner:
            return owner, "prefix"
        if results and req.items[-1].get("type") in OUTPUT_TYPES:
            # A complete imported transcript can bootstrap. An orphan result at
            # the tip cannot start a different worker in place of the pending one.
            tip = req.items[-1]["call_id"]
            if not any(i.get("type") in CALL_TYPES and i["call_id"] == tip for i in req.items):
                raise _tool_result_conflict()
        if found and found.paused and (unpaired := results - declarations):
            # An independent history may finish a client call opened in the shared prefix.
            open_calls = set()
            for item in req.items[:offset]:
                if item.get("type") in CALL_TYPES:
                    open_calls.add(item["call_id"])
                elif item.get("type") in OUTPUT_TYPES:
                    open_calls.discard(item["call_id"])
            if unpaired - open_calls:
                raise _tool_result_conflict()
        key = "gw1:one:" + secrets.token_hex(16)
        return st.store.create(key, "one_shot", scope), "one_shot"

    @staticmethod
    def _recover_ownerless(st, binding):
        def reader_alive():
            if binding.live_handle() is not None:
                return True
            session = st.pool.get(binding.worker_key or binding.key)
            return session is not None and session.busy

        with binding.owner_guard:
            if binding.owner is None and binding.lock.recover(reader_alive):
                log.warning("Recovered ownerless binding after interrupted cleanup.")

    def _lock_binding(self, st, binding, *, whole_history=False, receipt=None):
        """Fence a disconnected HTTP owner without releasing another thread's mutex."""
        locked = None
        try:
            locked = binding if binding.lock.acquire(blocking=False) else None
            owner = binding.owner
            if locked is None and owner and owner.no_readers and owner.no_readers() and owner.req.receipt:
                prior = owner.req.receipt
                saved = prior.data
                handle = owner.handle
                if (
                    saved.get("state") == "active"
                    and saved.get("key") == binding.key
                    and saved.get("generation") == handle.session.generation
                    and saved.get("turn_id") == handle.turn_id
                    and saved.get("prefix")
                ):
                    locked = st.store.replace_orphan(binding, owner, prior)
            if locked is None:
                deadline = time.monotonic() + BINDING_LOCK_TIMEOUT_S
                while locked is None:
                    self._recover_ownerless(st, binding)
                    left = max(0, deadline - time.monotonic())
                    locked = binding if binding.lock.acquire(timeout=min(left, ORPHAN_GRACE_S)) else None
                    if locked is None and time.monotonic() >= deadline:
                        raise BridgeError("Another request on this conversation is still running.", code="busy")
            binding = locked
            if binding.fenced:
                raise BridgeError("Conversation owner changed. Retry the request.", code="upstream_unavailable")
            if binding.orphan:
                prior = binding.orphan
                handle = binding.handle
                saved = prior.data.copy()
                result = replay.lookup(st.pool.asb, handle.session.thread_id, saved.copy())
                if result.outcome != "admitted" or result.status not in replay.TERMINAL_STATUSES:
                    # The environment of the old turn counts, not the one that this request selects.
                    effects = (
                        binding.environment != "none" or getattr(handle.session, "environment", NONE).mode != "none"
                    )
                    waited = time.monotonic() - binding.orphan_since
                    if effects and result.status == "in_progress":
                        # Release the disconnected reader locally so its receipt can be claimed.
                        if handle.status not in TERMINAL_TURN_STATES:
                            handle._driver.detach()
                        with ExitStack() as held:
                            current = receipt
                            if current is None or current.path != prior.path:
                                current = held.enter_context(
                                    replay.claim(prior.path.parents[2], prior.path.stem, expire=False)
                                )
                            if (
                                current.data.get("state") not in ("active", "submitting")
                                and current.data.get("phase") != "expired"
                                or any(
                                    current.data.get(k) != saved.get(k)
                                    for k in ("generation", "thread_hash", "client_message_id")
                                )
                                or current.data.get("turn_id") not in (None, result.turn_id)
                            ):
                                # A writer published while the service lookup was in flight.
                                raise BridgeError(
                                    "The earlier receipt changed during recovery. Check replay status.",
                                    code="conversation_conflict",
                                )
                            self._hold_running(st, binding, current, result, handle.session.thread_id, waited)
                    else:
                        self._leave_prior(st, binding, prior, result, waited, effects, whole_history)
                elif handle.status not in TERMINAL_TURN_STATES:
                    handle._driver.detach()
                self._clear_running(st, binding)
                st.store.save(binding, required=True)
                binding.handle = None
                binding.orphan = None
            return binding
        except BaseException:
            if locked is not None:
                locked.lock.release()
            raise

    def _check_prior_submission(self, st, binding, *, closing=False, current=None):
        previous_submission = binding.lost_submission or binding.suspected_submission
        if binding.lost_submission:
            row = st.pool._row(key_hash(binding.worker_key or binding.key)) or {}
            locator = replay.verified_locator(row)
            if locator and locator["submission"].get("key") == binding.key:
                previous_submission = binding.lost_submission = locator["receipt"]
        if not isinstance(previous_submission, str) or not re.fullmatch("[a-f0-9]{64}", previous_submission):
            raise BridgeError("Invalid prior request reference. Check replay status.", code="invalid_binding")
        same = current is not None and current.path.stem == previous_submission
        with (
            nullcontext(current)
            if same
            else replay.claim(st.pool.home, previous_submission, expire=False, recover_missing=True) as prior
        ):
            if same and not prior.data and prior.restore_locator():
                prior.save(**prior.data)
            if prior.data.get("key", binding.key) != binding.key and prior.restore_locator(binding_key=binding.key):
                prior.save(**prior.data)
            if binding.lost_submission and (not prior.data or prior.data.get("key", binding.key) != binding.key):
                raise BridgeError(
                    "The running turn lost its receipt. Restore the original receipt before continuing.",
                    code="conversation_conflict",
                )
            if prior.data.get("key") == binding.key and prior.data.get("state") in (
                "active",
                "submitting",
                "retired",
            ):
                saved = prior.data
                if binding.suspected_submission == prior.path.stem and (
                    thread := replay.saved_thread(st.pool.home, saved)
                ):
                    self._remember_running(st, binding, prior, thread)
                if left := prior.settle(st.pool.home, st.pool.asb, time.monotonic()):
                    if left.status == "in_progress":
                        if closing:
                            self._remember_running(st, binding, prior, replay.saved_thread(st.pool.home, prior.data))
                            return
                        self._hold_running(st, binding, prior, left, replay.saved_thread(st.pool.home, prior.data))
                    raise prior.prior_error("has an unverified end")
                elif (
                    prior.data.get("phase") == "terminal"
                    and not prior.data.get("undelivered", True)
                    and saved.get("prefix")
                    and binding.prefix in (saved.get("previous_prefix"), saved["prefix"])
                ):
                    worker = replay.saved_worker(st.pool.home, saved)
                    if worker and worker["generation"] >= binding.generation:
                        binding.record_worker(short_hash(worker["thread_id"], 16), worker["generation"])
                        binding.environment = (worker.get("environment") or {}).get("mode", "none")
                        binding.prefix = saved["prefix"]
                        binding.hash_version = 2
                        binding.answer_prefix_start = None
            binding.suspected_submission = None
            if binding.lost_submission:
                self._clear_running(st, binding)
                st.store.save(binding, required=True)

    @staticmethod
    def _clear_running(st, binding):
        if not (ref := binding.lost_submission):
            return
        worker = binding.worker_key or binding.key

        def clear(row):
            if row and (replay.verified_locator(row) or {}).get("receipt", row.get("running_receipt")) == ref:
                row.pop("running_receipt", None)
                row.pop("uncertain_dispatch", None)
            return row

        session = st.pool.get(worker)
        if session and session.running_receipt == ref:
            session.running_receipt = None
        st.pool.registry.update(key_hash(worker), clear)
        binding.lost_submission = None

    @staticmethod
    def _remember_running(st, binding, prior, thread):
        ref = prior.path.stem
        worker = binding.worker_key or binding.key
        session = st.pool.get(worker)
        if binding.lost_submission != ref or session and session.running_receipt != ref:
            # A fresh gateway may have no local session for a worker it must protect.
            def protect(row):
                if (
                    not row
                    or row.get("thread_id") != thread
                    or row.get("generation", 1) != prior.data.get("generation")
                ):
                    raise BridgeError(
                        "The original worker changed before its locator could be saved. Check replay status.",
                        code="conversation_conflict",
                    )
                known = (replay.verified_locator(row) or {}).get("receipt", row.get("running_receipt"))
                if known and known != ref:
                    raise BridgeError(
                        "The worker already has a different pending submission. Check replay status.",
                        code="conversation_conflict",
                    )
                if session and session.thread_id == thread and session.generation == prior.data.get("generation"):
                    session.running_receipt = ref
                row["running_receipt"] = ref
                row["uncertain_dispatch"] = prior.locator()
                return row

            binding.suspected_submission = ref
            try:
                st.pool.registry.update(key_hash(worker), protect)
            except OSError as exc:
                raise BridgeError(
                    "Cannot save the worker locator. The earlier work may still run. Restore write access before retrying.",
                    code="upstream_unavailable",
                ) from exc
            old, binding.lost_submission = binding.lost_submission, ref
            try:
                st.store.save(binding, required=True)
            except BaseException:
                binding.lost_submission = old
                raise
        binding.suspected_submission = None

    def _hold_running(self, st, binding, prior, result, thread, waited=None):
        self._remember_running(st, binding, prior, thread)
        raise prior.running_error(st.pool.asb, thread, result, waited=waited)

    def _leave_prior(self, st, binding, prior, result, waited, effects, whole_history, thread=None):
        """The client went on without an earlier request, and its turn is not known to be over.

        Keep verified environment work on its worker. Other turns use the bounded wait before replaying history."""
        if stopped := prior.data.get("stop_requested"):
            if result.turn_id != stopped or result.status != "in_progress":
                raise prior.stop_unconfirmed(result, stopped, waited=waited)
        if binding.suspected_submission == prior.path.stem and thread:
            self._remember_running(st, binding, prior, thread)
        protected = prior.path.stem in (binding.lost_submission, binding.suspected_submission)
        if (effects or protected) and result.status == "in_progress":
            thread = thread or (binding.handle and binding.handle.session.thread_id)
            self._hold_running(st, binding, prior, result, thread, waited)
        # Missing evidence on a later retry cannot close work that the service previously verified.
        if protected or result.outcome == "unreachable" or waited < UNCERTAIN_S:
            cause = "is still running" if result.status == "in_progress" else "cannot be verified"
            error = prior.prior_error(f"lost its client and {cause}", waited=waited)
            if error.reason != "recovery_wait_expired":
                error.reason = "prior_request_open"
            raise error
        turn = {"turn_id": result.turn_id or prior.data.get("turn_id")}
        stopped = not effects and result.status == "in_progress"
        if stopped:
            thread = thread or (binding.handle and binding.handle.session.thread_id)
            checked = self._confirm_stop(st, prior, thread, turn["turn_id"], waited=waited)
            prior.retire(checked, require_proof=True, asb=st.pool.asb, thread=thread)
        if (effects or stopped) and binding.handle:
            binding.handle._driver.detach()
        self._drop_turn(st, binding, over=effects or stopped, prior=turn, thread=thread)
        binding.orphan = None
        if effects:
            raise _environment_effects(open_turn=True)
        if not whole_history:
            raise _no_history()

    @staticmethod
    def _confirm_stop(st, prior, thread, turn_id, *, waited=None):
        """A known running turn must actually stop before its replacement can be submitted."""
        from .upstream import request_deadline

        checked = None
        if thread and turn_id:
            try:
                with request_deadline(time.monotonic() + replay.STOP_S):
                    prior.save(**(prior.data | {"stop_requested": turn_id}))
                    checked = replay.interrupt_and_lookup(st.pool.asb, thread, prior.data | {"turn_id": turn_id})
                if checked.turn_id == turn_id and checked.status in replay.TERMINAL_STATUSES:
                    return checked
            except PolicyRefusal:
                raise
            except (BridgeError, OSError):
                pass
        error = prior.stop_unconfirmed(checked, turn_id, waited=waited)
        if error.reason != "recovery_wait_expired":
            error.reason = "prior_request_open"
        raise error

    @staticmethod
    def _detach_terminal(live, fence):
        """Stop reading a turn that is over. False: this reader belongs to another turn."""
        if (
            fence["phase"] != "terminal"
            or replay._digest(live.turn_id) != fence["turn_digest"]
            or short_hash(live.session.thread_id, 32) != fence["thread_hash"]
            or live.session.generation != fence["generation"]
        ):
            return False
        live._driver.detach()
        return True

    def settle_prior(self, pctx, bundle, req, principal_id, receipt, deadline, waited):
        """Close the turn of an earlier request on its original pool member, before this request goes on.

        `unsent`: nothing was submitted. `ended`: the turn is over, and its thread goes on. `dropped`: nobody could
        prove its end in time, so the gateway stopped it."""
        from .affinity import PoolError

        owner = _sha(compact([principal_id, getattr(pctx, "name", None), req.account_scope]))
        key = binding_key(owner, req.conv_id, req.agent_name, req.lane)
        if receipt.data.get("key") != key:
            if not receipt.restore_locator(binding_key=key):
                raise PoolError("pool_uncertain")
            receipt.save(**receipt.data)
        st = self.state(pctx, bundle)
        binding = st.store.get(key)
        scope = binding_scope(owner, req.agent_name, req.lane)
        if binding and binding.scope != scope:
            raise PoolError("pool_uncertain")
        saved = receipt.data
        prefix = saved.get("prefix") or []
        count = saved.get("prefix_length", len(prefix))
        digest = saved.get("prefix_digest") or replay._digest(prefix)
        hashes = [item_hash(i) for i in req.items]
        extends = count and replay._digest(hashes[:count]) == digest
        if extends:
            news = any(i.get("role") == "user" or i.get("type") in OUTPUT_TYPES for i in req.items[count:])
        else:
            known = {saved.get("last_hash"), *prefix, *(binding.prefix if binding else ())}
            news = bool(hashes) and req.items[-1].get("role") == "user" and hashes[-1] not in known
        if not news and waited < UNCERTAIN_S:
            # A different key cannot consume a tool delivery or an answer belonging to the original retry.
            if receipt.detached():
                result = replay._operator_lookup(pctx.codex_home, st.pool.asb, saved.copy())
                if result.status != "completed":
                    receipt.retire(result, require_proof=True)
            fence = receipt.data
            if not (
                fence.get("state") == "retired" and fence.get("phase") == "terminal" and "settled_text" not in fence
            ):
                error = receipt.prior_error("has the same input and waits for its own retry", waited=waited)
                error.reason = "prior_request_open"
                raise error
        evicted = binding is None
        binding = binding or st.store.create(key, "header", scope)
        if binding.lock.locked():
            self._recover_ownerless(st, binding)
        if not binding.lock.acquire(timeout=min(replay.PRIOR_WAIT_S, max(0, deadline - time.monotonic()))):
            raise receipt.prior_error("still owns the conversation")
        try:
            receipt.finish_leaving()
            worker = replay.saved_worker(pctx.codex_home, saved)
            locator = replay.verified_locator(worker or {})
            if locator and locator["receipt"] == receipt.path.stem and locator["submission"].get("key") == binding.key:
                binding.lost_submission = receipt.path.stem
            old_environment = (worker or {}).get("environment") or {}
            if (
                news
                and receipt.detached()
                and old_environment.get("mode") not in ("managed", "pc_readonly")
                and receipt.stop_detached(pctx.codex_home, st.pool.asb)
            ):
                self._drop_turn(st, binding, over=True)
                return "dropped"
            thread = worker and worker["thread_id"]
            if left := receipt.settle(pctx.codex_home, st.pool.asb, deadline):
                effects = (
                    binding.environment != "none"
                    or self.environment_for(req).mode != "none"
                    or old_environment.get("mode") in ("managed", "pc_readonly")
                )
                try:
                    self._leave_prior(st, binding, receipt, left, waited, effects, _whole_history(req), thread)
                except BridgeError as exc:
                    if exc.reason in ("environment_effects", "no_history"):
                        exc.turn_closed = "refused"
                    raise
                return "dropped"
            fence = receipt.data
            if binding.suspected_submission == receipt.path.stem:
                binding.suspected_submission = None
            if binding.lost_submission == receipt.path.stem:
                self._clear_running(st, binding)
                st.store.save(binding, required=True)
            if fence["phase"] == "not_admitted":
                return "unsent"
            same = not news and (extends or hashes[-1:] == [fence["last_hash"]])
            if same and (binding.environment != "none" or self.environment_for(req).mode != "none"):
                # The commands of this input ran. The same input under another key must not run them again by itself.
                raise _environment_effects(open_turn=True)
            if evicted:
                # Status may record terminal proof before the binding is evicted. A
                # cached worker can still own the exact old reader after that eviction.
                session = st.pool.get(key)
                if session and session.busy:
                    with session._lock:
                        live = session._turn
                    if live:
                        self._detach_terminal(live, fence)
                return "ended"
            live = binding.live_handle()
            if live and not self._detach_terminal(live, fence):
                self._drop_turn(st, binding, over=False)
                return "dropped"
            verified = replay._digest(binding.prefix) in (fence["prefix_digest"], fence["previous_digest"])
            # An older version closed this receipt without the field. Unknown means that the thread may lack a result.
            undelivered = fence.get("undelivered", True)
            if extends and verified and not undelivered and binding.generation <= fence["generation"]:
                if binding.prefix != hashes[:count]:
                    binding.answer_prefix_start = None
                binding.prefix = hashes[:count]
            else:
                # Compacted or edited history, or a tool result that the ended turn may never have got, uses the
                # normal transcript bootstrap on this member.
                binding.hash_version = 0
            binding.calls = {}
            binding.paused = {}
            binding.handle = None
            binding.last_response_id = None
            st.store.save(binding, required=True)
            return "ended"
        except BridgeError:
            if evicted:
                st.store.forget(binding)
            raise
        finally:
            binding.lock.release()

    def open(
        self,
        pctx: Any,
        bundle: Any,
        req: ProviderRequest,
        *,
        principal_id: str,
        plane: str,
        resume_only: bool = False,
        pool_admission: bool = False,
    ) -> Exchange:
        """Bind, compute the delta, admit the turn (or continue it). Raises typed errors before any output."""
        if plane not in PLANE_ORIGINS:
            raise ValidationError(f"Plane {plane!r} does not use workers.")
        if billing_of(plane) == "codex":
            require_codex_credits(self.allow_codex_credits, f"The {plane} plane")
        environment = self.environment_for(req)
        if environment.own_tools and plane != "worker":
            raise ValidationError(f"Worker environment {environment.mode!r} needs the worker plane, not {plane!r}.")
        # Validate all media against the worker capability before acquiring a
        # fork, interrupting a pause or delivering any of a parallel batch.
        for item in req.items:
            if isinstance(item, _MediaItem):
                checked_input(item.parts, tool=item["type"] in OUTPUT_TYPES)
        st = self.state(pctx, bundle)
        hashes = [item_hash(i) for i in req.items]
        owner = _sha(compact([principal_id, getattr(pctx, "name", None), req.account_scope]))
        receipt = req.receipt
        saved = receipt.data if receipt else {}
        if saved.get("state") == "refused":
            raise PolicyRefusal(replayed=True)
        if saved.get("state") == "frontier":
            if delay := receipt.delay():
                raise replay._frontier_error(delay)
            saved = {}
        whole_history = _whole_history(req)
        detached = receipt and receipt.detached()
        if receipt:
            receipt.safe = (
                not detached
                and plane == "worker"
                and environment.mode == "none"
                and whole_history
                and saved.get("safe", True) is True
            )
        if resume_only and not saved:
            raise _conflict("An active receipt is required to reattach.", "no_receipt")
        if saved:
            if receipt.delay():
                raise receipt.unresolved()
            binding = st.store.get(saved["key"]) if saved.get("key") else None
            if not binding or binding.scope != binding_scope(owner, req.agent_name, req.lane):
                if detached:
                    raise receipt.unresolved(schedule=False)
                if not receipt.due():
                    raise receipt.unresolved()
                if not receipt.safe:
                    raise receipt.blocked()
                # The local record of the earlier turn is gone, and its time is over. Use the history.
                receipt.rejected()
                saved = {}
        if saved:
            kind = "previous_response" if req.previous_response_id else binding.kind
        else:
            binding, kind = self._resolve_binding(st, req, owner, hashes)
        if req.admit_binding:
            req.admit_binding(binding.key)
        resolved, binding = binding, None
        rebuild = False
        # A failed turn is reported once. A repeat of its request then starts a new turn.
        reported = saved.get("state") == "active"
        try:
            binding = self._lock_binding(st, resolved, whole_history=whole_history, receipt=receipt)
            if not saved and not pool_admission and (binding.lost_submission or binding.suspected_submission):
                self._check_prior_submission(st, binding, current=receipt)
                if receipt and receipt.restored:
                    raise BridgeError(
                        "The original receipt was recovered. Retry the identical request to read its result.",
                        code="upstream_unavailable",
                    )
            if binding.refused_input == _sha(compact(hashes)):
                raise PolicyRefusal(replayed=True)
            if not saved and not pool_admission and req.items and req.items[-1].get("role") == "user":
                with replay.detached_reader(pctx.codex_home, binding.key) as prior:
                    if prior:
                        if hashes == prior.data.get("prefix"):
                            raise prior.unresolved(schedule=False)
                        if prior.stop_detached(pctx.codex_home, st.pool.asb):
                            self._drop_turn(st, binding, over=True)
            evidence_start = time.time()
            if (
                saved
                and not detached
                and (saved.get("state") == "submitting" or not saved.get("turn_id") or saved.get("abandoned"))
            ):
                expected = saved.get("prefix", [])
                if (expected[-len(hashes) :] if req.previous_response_id else expected) != hashes:
                    raise _conflict("Submission history changed.", "receipt_history_changed")
                try:
                    while (resume_delivery := self._reconcile(st, binding, req, plane, environment)) == "partial":
                        # Each pass sent at least one previously unattempted result. Read new evidence for the rest.
                        pass
                except TurnLost as lost:
                    if req.continue_only:
                        raise _conflict(
                            "The original turn no longer accepts this tool result. Check its outcome.", "turn_lost"
                        ) from lost
                    self._rebuild(st, binding, req, environment, hashes, lost)
                    resume_delivery = rebuild = True
                except BridgeError as exc:
                    if (
                        "outage_started" in receipt.data
                        or exc.reason == "recovery_wait_expired"
                        or exc.code != "conversation_conflict"
                        or not exc.details.get("operator_action")
                    ):
                        raise
                    self._rebuild(st, binding, req, environment, hashes)
                    resume_delivery = rebuild = True
                saved = {} if resume_delivery else receipt.data
            if saved:
                if (
                    binding.hash_version != 2
                    or binding.generation != saved["generation"]
                    or binding.prefix != saved["prefix"]
                    or (binding.prefix[-len(hashes) :] if req.previous_response_id else binding.prefix) != hashes
                ):
                    raise _conflict("Conversation advanced. Retrieve the earlier result.", "conversation_advanced")
                try:
                    session = self._saved_worker(st, binding, req, plane, environment, saved)
                except BridgeError as exc:
                    if detached and getattr(exc, "idle", None) is not None:
                        raise receipt.held(str(exc)) from exc
                    if detached and exc.code in ("busy", "worker_lost"):
                        raise receipt.unresolved(schedule=False) from exc
                    if exc.code != "worker_lost":
                        raise
                    self._rebuild(st, binding, req, environment, hashes, TurnLost())
                    rebuild, saved = True, {}
            if saved:
                if short_hash(session.thread_id, 32) != saved["thread_hash"]:
                    raise _conflict("Worker changed. Check the original thread.", "worker_changed")
                binding.handle = session.recover_existing(
                    saved["turn_id"], binding.answered, **_file_options(req), receipt=receipt
                )
                if detached:
                    if not binding.handle._driver.wait_for_turn(replay.POLL_S):
                        binding.handle._driver.detach()
                        raise receipt.unresolved(schedule=False)
                    if "reader_since" in saved:
                        # Only a reader that reached this turn can renew its deadline.
                        receipt.save(
                            **(receipt.data | dict(reader_since=time.time(), reader_monotonic=time.monotonic()))
                        )
                receipt.answered()
                if (
                    reported
                    and binding.restarted != saved["prefix"]
                    and receipt.safe
                    and binding.can_replay_answers(req.items)
                    and self._turn_failed(st, binding.handle, saved)
                ):
                    self._rebuild(st, binding, req, environment, hashes, TurnLost())
                    rebuild, saved = True, {}
                elif (
                    (detached or reported and plane != "worker")
                    and environment.mode == binding.environment == "none"
                    and self._turn_failed(st, binding.handle, saved, final=plane != "worker")
                ):
                    # A repeat joins a turn that runs or has an answer. This one has failed at the service, and only
                    # a new try can help. It counts, so that a broken thread is left after some of them.
                    if detached:
                        binding.last_counted_turn = None  # It was counted when only its reader was lost.
                    _count_turn(binding, binding.handle)
                    binding.handle = None
                    receipt.rejected()
                    # The new try has no cut line behind it.
                    receipt.safe = plane == "worker" and whole_history
                    saved = {}
            if saved:
                binding.calls = {}
                exchange = Exchange(
                    self,
                    st,
                    binding,
                    req,
                    binding.handle,
                    mode="resume",
                    binding_kind=kind,
                    hashes=hashes,
                    requested_effort=req.effort,
                )
                exchange.response_id = saved["response_id"]
            else:

                def admit(rebuild):
                    with ExitStack() as preparing:
                        return self._admit(
                            st,
                            binding,
                            req,
                            kind,
                            hashes,
                            plane=plane,
                            environment=environment,
                            pool_admission=pool_admission,
                            rebuild=rebuild,
                            preparing=preparing,
                        )

                try:
                    exchange = admit(rebuild)
                except TurnLost as lost:
                    if req.continue_only:
                        raise _conflict(
                            "The original turn no longer accepts this tool result. Check its outcome.", "turn_lost"
                        ) from lost
                    self._rebuild(st, binding, req, environment, hashes, lost)
                    exchange = admit(True)
                    if lost.failures:
                        log.warning(
                            "thread_restarted: %d turns in a row failed, new thread from the history", lost.failures
                        )
                except BridgeError as exc:
                    if (
                        not receipt
                        or receipt.data.get("phase") != "pause_verification"
                        or exc.code
                        not in ("upstream_unavailable", "asb_rpc_error", "worker_unavailable", "timeout", "stream_lost")
                    ):
                        raise
                    if replay.transport_failure(exc):
                        raise receipt.unavailable(evidence_start) from exc
                    receipt.answered()
                    if not receipt.due():
                        raise receipt.unresolved() from exc
                    self._rebuild(st, binding, req, environment, hashes)
                    exchange = admit(True)
                if receipt:
                    exchange.response_id = receipt.response_id or exchange.response_id
                    st.store.save(binding, required=True)
                    receipt.save(
                        state="active" if exchange.handle.turn_id else "submitting",
                        phase="admitted",
                        created_at=receipt.data.get("created_at", time.time()),
                        client_message_id=receipt.data.get("client_message_id"),
                        baseline=receipt.data.get("baseline"),
                        previous_prefix=receipt.data.get("previous_prefix"),
                        key=binding.key,
                        turn_id=exchange.handle.turn_id,
                        thread_hash=short_hash(exchange.session.thread_id, 32),
                        generation=binding.generation,
                        prefix=binding.prefix,
                        response_id=exchange.response_id,
                    )
            if receipt:
                receipt.before_publish = exchange.commit
            binding.owner = exchange
            return exchange
        except BaseException as exc:
            if binding is None:
                raise  # Acquisition failed before it transferred ownership.
            binding.owner = None
            if isinstance(exc, PolicyRefusal):
                try:
                    binding.refused_input = _sha(compact(hashes))
                    st.store.save(binding, required=True)
                    if receipt:
                        receipt.refuse()
                finally:
                    binding.lock.release()
                raise
            if pool_admission and isinstance(exc, BridgeError) and receipt and not receipt.data:
                exc.before_dispatch = True
            pending = binding.lost_submission, binding.suspected_submission
            binding.lock.release()
            # A direct environment submission has no pool to report uncertain admission.
            # Its saved locator must lead the client back to this receipt, even if the
            # registry was busy when we tried to publish the locator.
            if (
                receipt
                and not saved
                and not pool_admission
                and receipt.data.get("phase") == "dispatching"
                and receipt.path.stem in pending
                and (replay.transport_failure(exc) or isinstance(exc, BridgeError) and exc.code == "registry_busy")
            ):
                raise receipt.unresolved(schedule=False) from exc
            # Only recovery reads qualify for the outage budget.
            if (
                receipt
                and (saved or receipt.data.get("phase") == "pause_verification")
                and not (isinstance(exc, BridgeError) and exc.details.get("operator_action"))
                and replay.transport_failure(exc)
            ):
                raise receipt.unavailable(evidence_start) from exc
            raise

    @staticmethod
    def _turn_failed(st, handle, saved, *, final=False):
        """The service reports this turn as failed, for a reason that a new turn can avoid. `final`: for any reason."""
        if handle.status not in ("failed", "interrupted") or not final and _final_failure(handle):
            return False
        cause = getattr(handle, "upstream_error", None)
        if isinstance(cause, BridgeError) and cause.details.get("turn_failed"):
            return True
        return replay.lookup(st.pool.asb, handle.session.thread_id, saved.copy()).status in ("failed", "interrupted")

    def _rebuild(self, st, binding, req, environment, hashes, lost=None):
        """Drop a lost turn, so that the next admission starts a new thread from the request history.

        The caller holds the receipt and binding locks. Without `lost` the state of the old turn is unknown.
        """
        receipt = req.receipt
        saved = receipt.data if receipt else {}
        over = lost is not None and lost.over
        live = binding.live_handle()
        if saved and (
            not saved.get("phase")
            or binding.prefix not in (saved.get("previous_prefix"), saved.get("prefix"))
            or binding.generation > saved.get("generation", -1)
            or (
                live
                and (
                    live.turn_id != saved.get("turn_id")
                    or short_hash(live.session.thread_id, 32) != saved.get("thread_hash")
                )
            )
        ):
            # The conversation went on after this request. Its present state stays as it is.
            error = receipt.blocked()
            error.reason = "receipt_mismatch"
            raise error
        open_turn = bool(saved or binding.paused or live)
        if binding.environment != "none" or (saved and environment.mode != "none"):
            # Refuse this request and forget the turn, so that a later message can go on.
            # The receipt of an open turn stays: an equal request must not repeat its commands.
            if live:
                live._driver.detach()
            self._drop_turn(st, binding, over=True)
            error = _environment_effects(open_turn=open_turn)
            error.turn_closed = "refused"
            raise error
        if not _whole_history(req):
            self._drop_turn(st, binding, over=over)
            if receipt:
                receipt.rejected()
            error = _no_history()
            error.turn_closed = "dropped"
            raise error
        if saved and not receipt.safe and not receipt.pooled:
            error = receipt.blocked()
            error.reason = "prior_turn_unverified"
            raise error
        rebuilds = int(saved.get("rebuilt", 0))
        if rebuilds >= MAX_REBUILDS:
            raise _rebuild_limit(rebuilds)
        # Another gateway on this home can hold the worker, so the thread comes from the registry. Only the lock of a
        # pool proves that no newer request runs on it.
        thread = replay.saved_thread(st.pool.home, saved) if saved and receipt.pooled else None
        stopped = saved.get("stop_requested")
        require_terminal = saved and not receipt.safe
        if stopped or require_terminal or (thread and not over):
            checked = receipt.evidence(st.pool.asb, thread)
            if require_terminal and not stopped:
                # A missing worker does not prove its remote turn ended. Only the original
                # turn or dispatch identity can authorize replacing a pooled submission.
                if (
                    not (saved.get("turn_id") or saved.get("client_message_id"))
                    or checked.outcome != "admitted"
                    or checked.status not in replay.TERMINAL_STATUSES
                ):
                    raise receipt.unresolved(schedule=False)
                over = True
            if stopped and (
                checked.turn_id != stopped or checked.status not in (*replay.TERMINAL_STATUSES, "in_progress")
            ):
                raise receipt.stop_unconfirmed(checked, stopped)
            if checked.status == "in_progress":
                checked = self._confirm_stop(st, receipt, thread, checked.turn_id)
                if live:
                    live._driver.detach()
                over = True
            if checked.status == "completed" and receipt.retire(
                checked, require_proof=True, asb=st.pool.asb, thread=thread
            ):
                if receipt.data.get("state") == "complete" or "settled_text" in receipt.data:
                    raise replay.AnswerRecovered()
        self._drop_turn(st, binding, over=over, prior=saved, thread=thread)
        if receipt:
            # The old submission is closed. A crash from here on proves that the new one was not sent.
            receipt.data = {}
            receipt.save(
                state="submitting",
                phase="prepared",
                created_at=time.time(),
                key=binding.key,
                generation=binding.generation,
                previous_prefix=binding.prefix,
                prefix=hashes,
                rebuilt=rebuilds + 1,
                response_id=receipt.response_id,
            )
            receipt.recovery = "isolated_rebuild"

    def pending_credit(self, ctx, bundle, req, principal, account, calls):
        owner = _sha(compact([principal, ctx.name, account]))
        scope = binding_scope(owner, req.agent_name, req.lane)
        state = self.state(ctx, bundle)
        store = state.store
        explicit = (
            binding_key(owner, req.conv_id, req.agent_name, req.lane)
            if req.conv_id and req.conv_source != "cache_key"
            else None
        )
        if explicit:
            candidates = (store.get(explicit),)
        elif req.previous_response_id:
            candidates = (store.by_response(req.previous_response_id),)
        else:
            candidates = (store.linked_binding(call) for call in calls)
        for binding in candidates:
            if not binding or binding.scope != scope or not calls.intersection(binding.paused.get("calls", {})):
                continue
            if req.previous_response_id and binding.last_response_id != req.previous_response_id:
                continue
            if not explicit and not req.previous_response_id and _whole_history(req):
                if binding.prefix != [item_hash(i) for i in req.items[: len(binding.prefix)]]:
                    continue
            origin = (
                binding.credit_history[0]
                if binding.credit_history
                else state.pool.bound_origin(binding.worker_key or binding.key)
            )
            return {"fork": "dot", "prewarm": "codex"}.get(origin)
        return None

    def worker_window(self, pctx, bundle, req, principal_id) -> int | None:
        """The window that the present worker of a pooled conversation was made with."""
        owner = _sha(compact([principal_id, getattr(pctx, "name", None), req.account_scope]))
        key = binding_key(owner, req.conv_id, req.agent_name, req.lane)
        st = self.state(pctx, bundle)
        binding = st.store.get(key)
        return st.pool.requested_window(binding.worker_key or binding.key) if binding else None

    def starts_anew(self, pctx, bundle, req, principal_id) -> bool:
        """Would this account begin a new worker from exactly this request? `_admit` decides by the same comparison.

        False: its worker goes on, and it can remember what the request does not repeat, such as its own answer."""
        owner = _sha(compact([principal_id, getattr(pctx, "name", None), req.account_scope]))
        key = binding_key(owner, req.conv_id, req.agent_name, req.lane)
        binding = self.state(pctx, bundle).store.get(key)
        if binding is None or not binding.prefix or binding.hash_version != 2:
            return True
        return [item_hash(item) for item in req.items[: len(binding.prefix)]] != binding.prefix

    def leave_paused(self, pctx, bundle, req, principal_id):
        """End the paused turn of a conversation that goes on at another account with its tool result.

        It can run again without harm. After it, nothing here or in another process answers the open call."""
        owner = _sha(compact([principal_id, getattr(pctx, "name", None), req.account_scope]))
        key = binding_key(owner, req.conv_id, req.agent_name, req.lane)
        st = self.state(pctx, bundle)
        binding = st.store.get(key)
        if binding is None or binding.scope != binding_scope(owner, req.agent_name, req.lane):
            return
        if not binding.lock.acquire(timeout=replay.PRIOR_WAIT_S):
            raise _conflict("The conversation still ends its last request. Retry shortly.", "prior_request_open")
        try:
            live = binding.live_handle()
            turn_id = live.turn_id if live else binding.paused.get("turn_id")
            st.pool.leave_turn(binding.worker_key or binding.key, turn_id)
            binding.handle, binding.calls, binding.paused = None, {}, {}
            st.store.forget(binding)
        finally:
            binding.lock.release()

    def _drop_turn(self, st, binding, *, over, prior=None, thread=None):
        """Stop the old turn as far as possible and forget it. The next request starts from its history.

        A receipt (`prior`) without a turn ID lost the reply of its submission. Then stop whatever runs on the thread,
        and not the turn of an earlier pause."""
        from .upstream import request_deadline

        live = binding.live_handle()
        turn_id = (prior or binding.paused).get("turn_id")
        if live:
            _stop_reader(live)
        elif not over:
            session = st.pool.get(binding.worker_key or binding.key)
            thread = thread or session and session.thread_id
            try:
                with request_deadline(time.monotonic() + 2):
                    if thread:
                        st.pool.asb.interrupt_turn(thread, turn_id=turn_id)
            except PolicyRefusal:
                raise
            except (BridgeError, OSError) as exc:
                log.warning("lost turn not interrupted: %s", type(exc).__name__)
        binding.handle = None
        binding.calls = {}
        binding.paused = {}
        binding.last_response_id = None
        binding.hash_version = 0
        binding.effort_confirmation = None
        st.store.save(binding, required=True)

    @staticmethod
    def _turn_evidence(st, binding, live):
        """What the service says about the paused turn: its status, not_found, unreachable or None."""
        from .upstream import request_deadline

        thread = live.session.thread_id
        saved = {"thread_hash": binding.paused.get("thread_hash"), "turn_id": binding.paused.get("turn_id")}
        result = replay.lookup(st.pool.asb, thread, saved)
        if result.status or result.outcome == "unreachable":
            return result.status or result.outcome
        return "not_found" if WorkerBridge._thread_gone(st.pool.asb, thread, request_deadline) else None

    @staticmethod
    def _thread_gone(asb, thread, request_deadline):
        try:
            with request_deadline(time.monotonic() + 5):
                asb.list_turns(thread, limit=1)
        except ThreadNotFoundError:
            return True
        except PolicyRefusal:
            raise
        except (BridgeError, OSError):
            pass
        return False

    def _pause_fault(self, st, binding, req, live, exc=None):
        """The error for tool results that the paused turn did not take. None: the open calls decide.

        NOT_FOUND names the open tool request, not always the thread: an accepted result also closes it.
        The history of the thread decides, and only typed answers count.
        """
        receipt = req.receipt
        if isinstance(exc, PolicyRefusal):
            return exc
        if getattr(live, "error_code", None) == PolicyRefusal.code:
            return getattr(live, "upstream_error", None) or PolicyRefusal()
        if not receipt and isinstance(exc, (AuthError, UsageLimitExceededError)):
            return exc
        paused = binding.paused
        code = getattr(exc, "code", None)
        closed = isinstance(exc, ThreadNotFoundError) or code == "unknown_tool_call"
        # turn_finished comes from the local reader, before anything goes out.
        tried = bool((exc and code != "turn_finished") or paused.get("uncertain_since") or paused.get("acknowledged"))
        status = self._turn_evidence(st, binding, live)
        if (
            receipt
            and live.session.origin == PLANE_ORIGINS["subagent"]
            and (status in ("not_found", "failed", "interrupted", "ended") or status == "completed" and not tried)
        ):
            # The thread is missing, or the turn of this pause is over: its call waited longer than the tool deadline.
            # No result reached it, so a new turn on these credits repeats nothing. A missing call or reader proves
            # nothing.
            receipt.safe = True
        if status in ("in_progress", "completed"):
            if closed or tried and status == "completed":
                if not receipt:
                    return None
            elif status == "completed":
                return TurnLost()
        elif (
            status in ("failed", "interrupted", "ended", "not_found")
            or isinstance(exc, ThreadNotFoundError)
            or live.status in TERMINAL_TURN_STATES
            and live.error_code not in READER_LOSS_CODES
        ):
            return TurnLost()
        if receipt:
            if exc is None:
                return receipt.wait_limit() or BridgeError(
                    "Cannot verify the tool pause. Check the original turn.", code="upstream_unavailable"
                )
            # Permit an immediate evidence check after the first lost delivery reply.
            if receipt.recovery == "tool_redelivery":
                receipt.save(**(receipt.data | {"checks": replay.MAX_CHECKS}))
            return receipt.unresolved(schedule=False)
        return self._delivery_unknown(st, binding, status)

    def _delivery_unknown(self, st, binding, status=None):
        """Without a receipt the binding holds the clock of an unproven tool delivery."""
        paused = binding.paused
        now = self.clock()
        since = min(paused.get("uncertain_since", now), now)
        paused["uncertain_since"] = since
        st.store.save(binding)
        if status == "unreachable" and now - since >= replay.MAX_OUTAGE_S:
            return _conflict(
                "Tool delivery could not be verified. Check the original turn before resubmitting.",
                "tool_delivery_unverified",
            )
        if now - since >= UNCERTAIN_S and status != "unreachable":
            return TurnLost(over=False)
        action = (
            "The service does not answer. Retry the same request."
            if status == "unreachable"
            else f"Retry the same request. After {UNCERTAIN_S} seconds the gateway stops the old turn and "
            "continues from the request history."
        )
        error = BridgeError(
            f"Tool result delivery outcome unknown. {action}",
            code="upstream_unavailable",
            details={"reconcile_after": 2},
        )
        error.reason = "service_unreachable" if status == "unreachable" else "tool_delivery_unknown"
        error.retry_after = 2
        return error

    @staticmethod
    def _open_calls(paused, live):
        """The calls of a pause that this reader shows as open: call ID to its present request ID."""
        upstream = paused.get("upstream", {})
        return {
            cid: call.request_id
            for call in live.pending_tool_calls()
            for cid, rid in paused["calls"].items()
            if call.request_id == rid or (call.call_id and call.call_id == upstream.get(rid))
        }

    def _answer_open(self, binding, live, paused, waiting, delta, update):
        """The service took a part of the batch. Send only the results of the calls that still wait."""
        calls, upstream = paused["calls"], paused.get("upstream", {})
        binding.paused = paused | dict(
            upstream={waiting.get(c, r): upstream[r] for c, r in calls.items() if r in upstream},
            acknowledged=sorted(calls.keys() - waiting.keys()),
            calls=calls | waiting,
        )
        binding.calls = calls | waiting
        self._continue(binding, live, delta, update=update)

    @classmethod
    def _reread_pause(cls, binding, req, live):
        """Attach a new reader to the paused turn. Return it with the calls that still wait: id to request.

        NOT_FOUND closes one tool request. Other calls of the same batch can stay open. The calls are None
        when the reader got no usable stream.
        """
        paused = binding.paused
        calls = paused["calls"]
        if live.status not in TERMINAL_TURN_STATES:
            live._driver.detach()
        taken = [rid for cid, rid in calls.items() if cid in paused.get("acknowledged", ())]
        live = live.session.recover_existing(paused["turn_id"], [*binding.answered, *taken], **_file_options(req))
        binding.handle = live
        end = time.monotonic() + ATTACH_WAIT_S
        while live.status not in TERMINAL_TURN_STATES and time.monotonic() < end:
            if live.pending_tool_calls():
                # The calls of one batch arrive one after the other.
                time.sleep(TOOL_SETTLE_S)
                break
            time.sleep(0.025)
        waiting = cls._open_calls(paused, live)
        if not waiting and live.status not in TERMINAL_TURN_STATES and "recovery" in live.signals:
            return live, None
        return live, waiting

    @staticmethod
    def _saved_worker(st, binding, req, plane, environment, saved):
        """The worker of an open receipt.

        The pool refuses new instructions or tools during a turn. If the worker is ours and still in this very turn,
        the turn keeps what it started with, and _continue tells it about new instructions.
        """
        key = binding.worker_key or binding.key
        try:
            session = st.pool.acquire(
                key,
                model=req.model,
                effort=req.effort,
                context_window=req.context_window,
                tools=req.tools,
                developer_instructions=developer_instructions(req, environment),
                origin=PLANE_ORIGINS[plane],
                environment=environment,
                binding=saved,
            )
        except BridgeError as exc:
            session = st.pool.get(key) if exc.code == "busy" else None
            if (
                session is None
                or session.environment != environment
                or session.origin != PLANE_ORIGINS[plane]
                or not session.matches_binding(saved)
            ):
                raise
            with session._lock:
                if not saved.get("turn_id") or session._turn is None or session._turn.turn_id != saved["turn_id"]:
                    raise _conflict("The worker is serving another turn.", "worker_turn_changed") from exc
        # Compatible acquisition can also return a busy session. Check before reconciliation changes the binding.
        with session._lock:
            active = session._turn
            if (
                saved.get("turn_id")
                and active
                and active.status not in TERMINAL_TURN_STATES
                and active.turn_id != saved["turn_id"]
            ):
                raise _conflict("The worker is serving another turn.", "worker_turn_changed")
        return session

    def _reconcile(self, st, binding, req, plane, environment):
        """Rebuild an active receipt, or return True to finish a verified pending delivery."""
        from .upstream import current_deadline, request_deadline

        receipt = req.receipt
        saved = receipt.data
        if binding.prefix not in (saved.get("previous_prefix"), saved.get("prefix")):
            raise receipt.unresolved()
        if saved.get("abandoned"):
            raise receipt.blocked()
        if saved.get("phase") == "pause_verification":
            if not binding.paused or binding.paused.get("turn_id") != saved.get("turn_id"):
                raise receipt.blocked()
            return True
        if replay.undispatched(saved):
            if st.pool.gateway_recover:
                st.pool.gateway_recover(None, receipt)
            receipt.rejected()
            return
        for last_check in (False, True):
            try:
                session = self._saved_worker(st, binding, req, plane, environment, saved)
                break
            except BridgeError as exc:
                if (
                    isinstance(exc, PolicyRefusal)
                    or replay.transport_failure(exc)
                    or exc.code == "conversation_conflict"
                ):
                    raise
                receipt.answered()
                if exc.code == "worker_lost" and receipt.pooled and not receipt.safe:
                    raise TurnLost(over=False) from exc
                if exc.code != "busy":
                    raise receipt.unresolved() from exc
                # Another gateway holds the worker. Nobody asked about its turn.
                remaining = UNCERTAIN_S - receipt.uncertain_age()
                if remaining <= 0:
                    raise TurnLost(over=False) from exc
                refusal = receipt.unresolved(schedule=False)
                deadline = current_deadline()
                if (
                    refusal.reason != "recovery_wait_expired"
                    or last_check
                    or deadline is not None
                    and time.monotonic() + remaining >= deadline
                ):
                    raise refusal from exc
                # No more client retries. Let the existing ownership grace finish, then check once before rebuilding.
                time.sleep(remaining)

        result = receipt.evidence(session.pool.asb, session.thread_id)
        if result.outcome == "incomplete":
            receipt.save(**saved)
            delay = replay.OUTAGE_RETRY_S
            message = (
                f"The history search is incomplete. Retry with the same key after {delay} seconds to continue checking."
            )
            details = {"reconcile_after": delay}
            expired = receipt.wait_limit()
            if expired:
                message += f" {expired}"
                details.update(expired.details)
            error = BridgeError(message, code="upstream_unavailable", details=details)
            if expired:
                error.reason = expired.reason
            error.retry_after = delay
            raise error
        submitted = saved.get("submitted", [])
        if result.outcome == "not_admitted" and not submitted and not saved.get("turn_id"):
            # Only the original request, under its receipt and binding locks, may retry this mutation.
            if session.pool.gateway_recover:
                session.pool.gateway_recover(None, receipt)
            receipt.rejected()
            return
        turn = result.turn_id or saved.get("turn_id")
        status = result.status
        if result.outcome == "unknown" and self._thread_gone(session.pool.asb, session.thread_id, request_deadline):
            raise TurnLost()
        if submitted and status in ("failed", "interrupted", "ended"):
            # The turn ended around a lost tool delivery. The request still has the result.
            raise TurnLost()
        if not turn:
            # The short grace permits isolated rebuilds. A pooled request that cannot
            # rebuild must keep checking its original message until the recovery deadline.
            raise receipt.unresolved(schedule=not (receipt.pooled and not receipt.safe and receipt.due()))
        if submitted:
            # RespondServerRequest can time out after commit. A disconnected
            # driver defers Attach while it still believes the old call pending.
            # Retire only that local reader. Never interrupt the remote turn.
            live = binding.live_handle()
            if live and live.turn_id == turn:
                pending = {c.request_id for c in live.pending_tool_calls()}.difference(binding.answered)
                if status == "completed" or (pending.intersection(submitted) and not pending.difference(submitted)):
                    live._driver.detach()
            prior_reader = live
            live = session.recover_existing(turn, binding.answered, **_file_options(req))
            binding.handle = live
            keep_turn = saved.get("turn_id") and not saved.get("resolve_requested")
            # Give Attach its usual two seconds. For a known turn, keep the same
            # reader and check history periodically, reserving a second for the last read.
            started = time.monotonic()
            deadline = current_deadline()
            end = started + (DELIVERY_WAIT_S if keep_turn else 2)
            if deadline is not None:
                end = min(end, deadline)
            last_check = end - 1 if keep_turn else end
            check_at = min(started + 2, last_check)

            def still_open():
                # A reader also keeps the calls of earlier deliveries whose reply got lost. They prove nothing here.
                return [c for c in live.pending_tool_calls() if c.request_id not in binding.answered]

            # Output proves nothing either: a new reader repeats the older output of the turn before the open call.
            while status != "completed" and live.status not in TERMINAL_TURN_STATES and not still_open():
                now = time.monotonic()
                if now >= end:
                    break
                if now < check_at:
                    time.sleep(min(0.025, check_at - now))
                    continue
                with request_deadline(end):
                    result = receipt.evidence(session.pool.asb, session.thread_id)
                status = result.status or status
                if status == "completed":
                    # open() will recover this turn from history instead of reusing a silent reader.
                    live._driver.detach()
                    break
                # Only extend the wait for a confirmed running turn. Empty history
                # still leaves delivery uncertain and must not authorize a replay.
                if status != "in_progress" or now >= last_check:
                    break
                check_at = min(time.monotonic() + 5, last_check)
            if getattr(live, "error_code", None) == PolicyRefusal.code:
                raise live.upstream_error or PolicyRefusal()
            if status != "completed" and self._turn_failed(st, live, saved):
                # The turn ended around a lost tool delivery. Its thread may lack the result.
                raise TurnLost()
            if status != "completed":
                calls = still_open()
                originals = binding.paused.get("upstream", {})
                by_call = {cid: rid for rid, cid in originals.items()}
                # A fresh Attach advertising exactly the original request proves
                # the server is still waiting. Deliver only that verified pause.
                remap = {}
                for call in calls:
                    if call.request_id in submitted:
                        if call.request_id in originals and call.call_id != originals[call.request_id]:
                            raise receipt.unresolved()
                        remap[call.request_id] = call.request_id
                    elif call.call_id in by_call:
                        remap[by_call[call.call_id]] = call.request_id
                if remap and len(remap) != len(calls):
                    # A live reader retains unacknowledged calls locally even after the server moves on.
                    # A fresh Attach must prove the entire pause before we can answer it again.
                    if live is not prior_reader or any(old != new for old, new in remap.items()):
                        raise receipt.unresolved()
                    # The answered set below filters the retained calls from this reader's new batch.
                elif remap:
                    original_calls = binding.paused.get("calls", {})
                    acknowledged = set(saved.get("acknowledged", []))
                    waiting = {rid for cid, rid in original_calls.items() if cid not in acknowledged}
                    # A pool retry stays on the pinned member. Only a new reader proving
                    # the entire pending batch can authorize redelivery there.
                    if live is prior_reader or set(original_calls.values()) != set(submitted):
                        raise receipt.unresolved()
                    if set(remap) < waiting:
                        # A fresh reader can prove a call is open. Its silence about a sibling proves nothing.
                        attempted = set(saved.get("attempted", submitted))
                        targets = {
                            cid: remap[rid]
                            for cid, rid in original_calls.items()
                            if rid in remap and rid not in attempted
                        }
                        if not targets:
                            raise receipt.unresolved()
                        previous = saved["previous_prefix"]
                        suffix = req.items if req.previous_response_id else req.items[len(previous) :]
                        history = None if req.previous_response_id else req.items[: len(previous)]
                        suffix, _ = self._pause_results(binding, suffix, history)
                        delta = [item for item in suffix if not self._is_echo(binding, item)]
                        try:
                            self._continue(
                                binding,
                                live,
                                delta,
                                receipt=receipt,
                                update=_instruction_update(binding, req.leading_text),
                                targets=targets,
                            )
                        except PolicyRefusal:
                            raise
                        except AsbRpcError as exc:
                            raise receipt.unresolved(schedule=False) from exc
                        return "partial"
                    if set(remap) != waiting:
                        raise receipt.unresolved()
                    if saved.get("redelivered"):
                        raise receipt.blocked()
                    binding.calls = {cid: remap.get(rid, rid) for cid, rid in original_calls.items()}
                    binding.paused["calls"] = dict(binding.calls)
                    binding.paused["upstream"] = {remap.get(rid, rid): cid for rid, cid in originals.items()}
                    st.store.save(binding, required=True)
                    # Keep attempt evidence when Attach assigns new transport request IDs.
                    attempted = saved.get("attempted", submitted)
                    receipt.save(
                        **(
                            receipt.data
                            | {
                                "submitted": list(binding.calls.values()),
                                "attempted": sorted(remap.get(rid, rid) for rid in attempted),
                            }
                        )
                    )
                    receipt.recovery = "tool_redelivery"
                    return True
                # Of a reader that ended, only the end of the turn counts. A refused reader says nothing about it.
                if not calls and live.status != "completed":
                    if isinstance(live.upstream_error, AuthError):
                        raise live.upstream_error
                    if not keep_turn:
                        raise receipt.unresolved()
                    # A confirmed running turn may stay silent for long. Without that confirmation or without a
                    # reader, a few checks end the wait.
                    runs = status == "in_progress" and live.status not in TERMINAL_TURN_STATES
                    checks = receipt.data.get("checks", 0) + (not runs)
                    receipt.save(**(receipt.data | {"checks": checks}))
                    if receipt.uncertain_age() < (replay.MAX_OUTAGE_S if runs else UNCERTAIN_S) or (
                        not runs and checks < replay.MAX_CHECKS
                    ):
                        raise receipt.unresolved(schedule=False)
                    # A turn that waits for a result is silent. One that still writes after all this time has it.
                    if not runs or not live.wrote_since(started + REPLAY_S):
                        raise TurnLost(over=False)
        elif result.outcome != "admitted":
            raise receipt.unresolved()
        if submitted:
            if set(submitted).difference(saved.get("attempted", submitted)):
                if status == "completed" or live.status == "completed":
                    # This turn cannot have received the unsent results. Continue with them in history.
                    raise TurnLost()
                raise receipt.unresolved()
            calls = binding.paused.get("calls", {})
            previous = saved.get("previous_prefix")
            size = len(saved["prefix"]) - len(previous) if isinstance(previous, list) else 0
            batch = req.items[-size:] if size > 0 else []
            binding.remember_answers({cid: "" for cid, rid in calls.items() if rid in submitted})
            binding.remember_answers(
                {
                    item["call_id"]: _output_fingerprints(item)[0]
                    for item in batch
                    if item.get("type") in OUTPUT_TYPES and calls.get(item["call_id"]) in submitted
                }
            )
        binding.answered = list(dict.fromkeys([*binding.answered, *submitted])) if submitted else []
        binding.calls = {}
        binding.paused = {}
        binding.record_worker(short_hash(session.thread_id, 16), session.generation)
        binding.environment = environment.mode
        if binding.prefix != saved["prefix"]:
            if (
                submitted
                and binding.prefix == saved.get("previous_prefix")
                and saved["prefix"][: len(binding.prefix)] == binding.prefix
            ):
                if binding.answer_prefix_start is None:
                    binding.answer_prefix_start = len(binding.prefix)
            else:
                binding.answer_prefix_start = None
        binding.prefix = saved["prefix"]
        # An earlier lost turn may have reset it. The thread of this receipt holds exactly this prefix.
        binding.hash_version = 2
        st.store.save(binding, required=True)
        receipt.save(**(saved | dict(state="active", phase="admitted", turn_id=turn)))

    def _admit(
        self,
        st: _ProfileState,
        binding: Binding,
        req: ProviderRequest,
        kind: str,
        hashes: list[str],
        *,
        plane: str,
        environment: EnvironmentSpec,
        pool_admission: bool = False,
        rebuild: bool = False,
        preparing: ExitStack | None = None,
    ) -> Exchange:
        def acquire_worker(key, **options):
            # The registry and receipt writes between acquire and start can outlast another admission.
            if preparing is not None and (protect := getattr(st.pool, "preparing_turn", None)):
                preparing.enter_context(protect(key))
            return st.pool.acquire(key, **options)

        origin = PLANE_ORIGINS[plane]
        live = binding.live_handle()
        if live is not None and (
            live.session.origin != origin or getattr(live.session, "environment", NONE) != environment
        ):
            raise _conflict("The active turn uses a different plane or environment.", "plane_changed")
        if rebuild:
            suffix, full_hashes, state = list(req.items), hashes, "mismatch"
        elif kind == "previous_response":
            if binding.hash_version != 2 or binding.last_response_id != req.previous_response_id:
                raise ValidationError("previous_response_id is not the latest response of this conversation.")
            suffix, full_hashes, state = list(req.items), binding.prefix + hashes, "matched"
        elif binding.hash_version == 2 and binding.prefix and hashes[: len(binding.prefix)] == binding.prefix:
            suffix, full_hashes, state = req.items[len(binding.prefix) :], hashes, "matched"
        elif binding.prefix or binding.thread_tag:
            suffix, full_hashes, state = list(req.items), hashes, "mismatch"
        else:
            suffix, full_hashes, state = list(req.items), hashes, "new"
        moving_credit = False
        if req.ordered_output:
            req.credit_history_complete = state != "matched" and _whole_history(req)
            if state == "matched":
                prior = binding.credit_history
                if prior:
                    previous_origin, tip = prior
                    req.credit_history_complete = bool(
                        tip and _whole_history(req) and tip in chain_hashes(binding.scope, hashes)
                    )
                else:
                    previous_origin = st.pool.bound_origin(binding.worker_key or binding.key)
                    # Older bindings have no transcript tip. An empty refused first turn added no answer.
                    req.credit_history_complete = bool(
                        _whole_history(req)
                        and not (
                            binding.emitted_texts
                            or binding.emitted_calls
                            or binding.emitted_images
                            or binding.incomplete_call_history
                            or binding.answer_proofs
                            or binding.paused
                        )
                    )
                moving_credit = previous_origin != origin
                if moving_credit and not req.credit_history_complete:
                    raise _conflict(
                        "The request does not establish the complete history on the original payer. "
                        "Send the full conversation in a new thread.",
                        "no_history",
                    )
        # The first result of each waiting call answers it. An edited history abandons the pause:
        # its results are part of the transcript.
        outputs, accepted = [], {}
        if state == "matched" and any(i.get("type") in OUTPUT_TYPES for i in suffix):
            history = None if kind == "previous_response" else req.items[: len(binding.prefix)]
            suffix, accepted = self._pause_results(binding, suffix, history)
            waiting = binding.paused.get("calls") or binding.calls
            answers = {}
            for item in suffix:
                if item.get("type") in OUTPUT_TYPES and item["call_id"] in waiting:
                    answers.setdefault(item["call_id"], item)
            outputs = list(answers.values())
        delta = [i for i in suffix if not self._is_echo(binding, i)]
        others = [i for i in delta if not any(i is answer for answer in outputs)]
        requested_effort = req.effort
        model_changed = live is not None and live.session.requested.get("model") != req.model
        if outputs and model_changed and any(i.get("type") == "message" and i.get("role") == "user" for i in others):
            # A new message for another model ends the old turn. Its results travel with the message.
            outputs, others = [], delta
        update = _instruction_update(binding, req.leading_text) if outputs else ""
        prepared = self._prepare_replies(binding.paused.get("calls") or binding.calls, delta, update) if outputs else []
        paused = binding.paused or {}
        receipt = req.receipt
        # A previously attempted result needs its usual delivery evidence.
        unsent = (
            not paused.get("acknowledged")
            and not paused.get("uncertain_since")
            and (not receipt or not receipt.data or receipt.data.get("phase") == "pause_verification")
        )

        def expired_pause():
            if receipt and plane == "subagent":
                receipt.safe = True
            return TurnLost(over=False)

        if outputs and paused:
            calls = paused["calls"]
            acknowledged = set(paused.get("acknowledged", ()))
            if paused.get("generation") != binding.generation:
                raise TurnLost()
            if live is None:
                # Only a pause that the new reader sees again can take the results.
                binding.calls = {}
            if not binding.calls and receipt and not receipt.data:
                # Persist the original pause before Attach. No result has been submitted yet.
                receipt.save(
                    state="submitting",
                    phase="pause_verification",
                    created_at=time.time(),
                    key=binding.key,
                    turn_id=paused["turn_id"],
                    generation=binding.generation,
                    thread_hash=paused["thread_hash"],
                    previous_prefix=binding.prefix,
                    prefix=full_hashes,
                    safe=receipt.safe,
                    response_id=receipt.response_id,
                )
            if live is None:

                def take_over():
                    return acquire_worker(
                        binding.worker_key or binding.key,
                        model=req.model,
                        effort=req.effort,
                        context_window=req.context_window,
                        tools=req.tools,
                        developer_instructions=developer_instructions(req, environment),
                        origin=origin,
                        environment=environment,
                        binding=paused,
                    )

                try:
                    # The result can be here before the gateway that sent the call has let go of its worker.
                    session = _handed_over(take_over, HAND_OVER_WAIT_S, paused=True)
                except BridgeError as exc:
                    if exc.code == "worker_lost":
                        raise TurnLost() from exc
                    raise
                if unsent and session.tool_timeout_started(paused["turn_id"]):
                    # The old owner's timeout can still be in flight even though Attach shows the call open.
                    raise expired_pause()
                taken = [rid for cid, rid in calls.items() if cid in acknowledged]
                live = session.recover_existing(paused["turn_id"], [*binding.answered, *taken], **_file_options(req))
                binding.handle = live
            if (
                live.turn_id != paused.get("turn_id")
                or live.session.generation != binding.generation
                or short_hash(live.session.thread_id, 32) != paused.get("thread_hash")
                or (binding.calls and binding.calls != calls)
            ):
                raise TurnLost()
            # Consume replayed text and tool notifications up to the prior pause only.
            if not binding.calls:
                wait = (
                    min(PAUSE_WAIT_S, max(0, replay.MAX_UNCERTAIN_S - receipt.uncertain_age()))
                    if receipt
                    else PAUSE_WAIT_S
                )
                deadline = time.monotonic() + wait
                waiting = {cid: rid for cid, rid in calls.items() if cid not in acknowledged}
                upstream = {rid: paused.get("upstream", {}).get(rid) for rid in waiting.values()}
                # Even after the wait budget expires, Attach may already show the exact open calls.
                while True:
                    for _ in live.events(timeout=min(0.2, max(0, deadline - time.monotonic()))):
                        if time.monotonic() >= deadline:
                            break
                    if live.status in TERMINAL_TURN_STATES:
                        break
                    pending = live.pending_tool_calls()
                    if set(waiting.values()) == {c.request_id for c in pending} and all(
                        upstream[c.request_id] in (None, c.call_id) for c in pending
                    ):
                        binding.calls = dict(calls)
                        break
                    by_call = {c.call_id: c.request_id for c in pending if c.call_id}
                    if len(by_call) == len(waiting) and set(upstream.values()) == set(by_call):
                        binding.calls = {cid: by_call[upstream[rid]] for cid, rid in waiting.items()}
                        binding.calls = {cid: binding.calls.get(cid, rid) for cid, rid in calls.items()}
                        paused["calls"] = dict(binding.calls)
                        break
                    if time.monotonic() >= deadline:
                        break
                if not binding.calls and (fault := self._pause_fault(st, binding, req, live)):
                    raise fault
        if live is not None and state == "matched" and (outputs or not others) and model_changed:
            raise _conflict(
                "The active turn uses another model. Retry with the original model or start a new conversation.",
                "model_changed",
            )

        if outputs and live is None:
            raise TurnLost(over=False)
        if outputs:
            # A verification can prove that the service took the results of an earlier attempt.
            taken = binding.paused and not binding.calls
            resend = None
            try:
                if req.receipt:
                    req.receipt.answered()
                    req.receipt.save(
                        state="submitting",
                        phase="tool_delivery",
                        safe=req.receipt.safe,
                        redelivered=req.receipt.recovery == "tool_redelivery",
                        created_at=req.receipt.data.get("created_at", time.time()),
                        key=binding.key,
                        turn_id=live.turn_id,
                        generation=binding.generation,
                        thread_hash=short_hash(live.session.thread_id, 32),
                        previous_prefix=binding.prefix,
                        prefix=full_hashes,
                        submitted=list(binding.calls.values()),
                        attempted=req.receipt.data.get("attempted", [])
                        if req.receipt.recovery == "tool_redelivery"
                        else [],
                        acknowledged=req.receipt.data.get("acknowledged", []),
                        response_id=req.receipt.response_id,
                    )
                if not taken:
                    self._continue(binding, live, delta, receipt=req.receipt, prepared=prepared)
            except BridgeError as exc:
                if (
                    exc.reason == "tool_timeout"
                    and unsent
                    and not (receipt.data if receipt else paused).get("acknowledged")
                ):
                    # The draining process still owns this reader. Its timer reserved the call before submission.
                    if receipt:
                        # Completion answers the timer, not this unsent result. Keep that distinction across recovery.
                        receipt.save(**(receipt.data | {"phase": "pause_verification"}))
                    raise expired_pause() from exc
                fault = self._pause_fault(st, binding, req, live, exc)
                if fault is exc:
                    raise
                if fault:
                    raise fault from exc
                taken = True
            if taken:
                live, waiting = self._reread_pause(binding, req, live)
                if waiting is None:
                    raise self._delivery_unknown(st, binding)
                paused = binding.paused
                if waiting:
                    try:
                        self._answer_open(binding, live, paused, waiting, delta, update)
                    except BridgeError as exc:
                        if (
                            isinstance(exc, PolicyRefusal)
                            or not req.receipt
                            and isinstance(exc, (AuthError, UsageLimitExceededError))
                        ):
                            raise
                        raise self._delivery_unknown(st, binding) from exc
                    taken = False
                else:
                    # The turn already continues with these results. The new reader shows the rest of it.
                    binding.answered.extend(paused["calls"].values())
                    binding.calls, binding.paused, binding.leading_text = {}, {}, None
                    live._driver._emit(TurnEvent(type="signal", kind=REPLAY_END))

                def resend():
                    late = self._open_calls(paused, live)
                    if late:
                        self._answer_open(binding, live, paused, late, delta, update)
                    return bool(late)

            if binding.answer_prefix_start is None:
                binding.answer_prefix_start = len(binding.prefix)
            binding.remember_answers(accepted)
            binding.prefix = full_hashes
            exchange = Exchange(
                self,
                st,
                binding,
                req,
                live,
                mode="resume" if taken else "continue",
                binding_kind=kind,
                hashes=hashes,
                requested_effort=requested_effort,
            )
            exchange.unproven = exchange.replaying = bool(taken)
            exchange.resend = resend
            if update:
                # Tool text is not a developer-field admission, even if a later edit reverts the change.
                live.instruction_key = None
                exchange.instruction_delivery = "unverified"
            return exchange

        if state == "matched" and not outputs and not others and live is not None:
            # A retried request (the stream broke) with nothing new: keep streaming the running turn.
            binding.prefix = full_hashes
            return Exchange(
                self,
                st,
                binding,
                req,
                live,
                mode="resume",
                binding_kind=kind,
                hashes=hashes,
                requested_effort=requested_effort,
            )

        if req.continue_only:
            raise _conflict("The original turn no longer accepts this tool result. Check its outcome.", "turn_lost")
        instructions = developer_instructions(req, environment)

        def bootstrap_chars(window):
            # Budget the effective developer text once. Never add an estimate to server usage.
            policy = st.pool.effective_instructions(instructions, environment)
            return max(1, self.transcript_chars(window) - estimate_tokens(policy) * TRANSCRIPT_CHARS_PER_TOKEN)

        turn_items = _turn_items(req.items)
        # Results without a waiting call (a background report, an ended turn) are context like any other item.
        others = _turn_items(delta)

        left_out: list[int] = []

        def bootstrap(reason, window):
            # The gateway has checked the size of a history that moves.
            whole = req.untrimmed or req.full_history
            if not whole and req.shorten is not None:
                return newest(reason, window)
            return render_transcript(
                turn_items,
                reason=reason,
                max_chars=1 << 40 if whole else bootstrap_chars(window),
                require_full=whole,
                left_out=left_out,
            )

        def newest(reason, window):
            """The whole history if the window holds it. In a pool, only its last resort leaves entries out."""
            text = render_transcript(turn_items, reason=reason, max_chars=move_budget_chars(window), left_out=left_out)
            if left_out and req.shorten is False:
                raise HistoryTooLarge(f"The history does not fit a window of {window} tokens.")
            return text

        window = req.context_window
        if window is None:
            # A repeat of an open request comes without it. Every later worker of a conversation has that of the first.
            window = st.pool.requested_window(binding.worker_key or binding.key) or (
                req.new_window and req.new_window()
            )

        if state == "matched" and others:
            mode, text = "new_turn", render_turn(others)
        elif state == "matched" and any(_is_instruction(i) for i in delta):
            # The new text travels in the developer field. The earlier user task already ran: never send it again.
            mode, text = "new_turn", INSTRUCTIONS_ONLY_TURN
        elif state == "matched":
            trailing = self._trailing_user(turn_items)
            mode = "replay"
            text = (
                render_turn(trailing, prune_history=True)
                if trailing
                else "The client re-sent the conversation with nothing new; finish your last answer."
            )
        elif state == "new" and all(i.get("type") == "message" and i.get("role") == "user" for i in turn_items):
            mode, text = "new_turn", render_turn(turn_items, prune_history=True)
        else:
            mode = "bootstrap"
            text = bootstrap("new_generation" if state == "mismatch" else "history", window)

        if rebuild:
            # The original request is authoritative. Never trim it to fit a replay budget.
            text = render_transcript(turn_items, reason="new_generation", max_chars=1 << 40, require_full=True)
        had_open_turn = live is not None or bool(binding.paused or binding.calls)
        if live is not None:
            # The client moved on (new message, rewind, lost outputs): the paused turn is abandoned.
            live.interrupt()
            live.wait(15)
            binding.calls = {}
            binding.handle = None

        if (
            state == "matched"
            and not had_open_turn
            and binding.failed >= BROKEN_THREAD_TURNS
            and binding.restarted != full_hashes
            and binding.environment == "none"
            and environment.mode == "none"
            and _whole_history(req)
            and binding.can_replay_answers(req.items)
        ):
            # Only the thread stands in the way: the same history works on a new one. Each request gets one.
            binding.restarted = full_hashes
            raise TurnLost(failures=binding.failed)

        fresh = state in ("new", "mismatch")
        lost = 0
        if binding.unanswered and not req.receipt:
            request, count, since, effects = binding.unanswered
            if request == full_hashes and self.clock() - since < replay.MAX_OUTAGE_S:
                lost = count
            if lost and effects:
                raise _environment_effects(open_turn=True)
            if lost >= MAX_REBUILDS:
                raise _rebuild_limit(lost)

        def acquire():
            return _handed_over(bind, 0 if rebuild else HAND_OVER_WAIT_S)

        def bind():
            return acquire_worker(
                binding.worker_key or binding.key,
                model=req.model,
                effort=req.effort,
                context_window=window,
                tools=req.tools,
                developer_instructions=instructions,
                fresh=fresh,
                origin=origin,
                **({"environment": environment} if environment.own_tools else {}),
            )

        try:
            try:
                session = acquire()
            except ThreadNotFoundError as exc:
                if state != "matched":
                    raise
                raise TurnLost() from exc
            except BridgeError as exc:
                taken = exc.code == "not_owner" or getattr(exc, "idle", False)
                if (
                    taken
                    and state == "matched"
                    and not had_open_turn
                    and binding.environment == "none"
                    and environment.mode == "none"
                    and _whole_history(req)
                    and binding.can_replay_answers(req.items)
                ):
                    # Another process keeps the worker, and no turn of it runs. The history is enough to go on.
                    raise TurnLost() from exc
                if state == "matched" or environment.own_tools or not (taken or exc.code == "cleanup_pending"):
                    raise
                if state == "new" and not taken:
                    raise
                # The old thread waits for its cleanup or belongs to another process. The conversation continues
                # under another worker key.
                binding.worker_key = "gw1:hedge:" + secrets.token_hex(16)
                session = acquire()
        except DotWorkerLimitError as exc:
            # Acquisition precedes preparation and dispatch of this user turn.
            if not dot_limits.retry_fields(exc):
                dot_limits.remember_worker(getattr(st.pool, "home", None), exc)
            if (
                pool_admission
                and not getattr(exc, "output_seen", False)
                and not exc.details.get("admission")
                and getattr(exc, "submission", "rejected") == "rejected"
            ):
                from .pool import AdmissionError

                raise AdmissionError(exc.code, submission="rejected", retry_after=exc.retry_after) from exc
            raise
        tag = short_hash(session.thread_id, 16)
        if kind == "previous_response" and binding.thread_tag != tag:
            raise _conflict("Worker replaced. Resend the full conversation without previous_response_id.", "no_history")
        if binding.thread_tag is not None and binding.thread_tag != tag and mode != "bootstrap":
            # The pool replaced the thread (window, plane, eviction): it holds none of our history.
            mode = "bootstrap"
            # The old worker may have compacted a history that is larger than its window. Then the newest part goes on,
            # with a note. A refusal would end the conversation for good.
            size = window or session.confirmed.get("context_window")
            text = (
                render_transcript(
                    turn_items, reason="worker_replaced", max_chars=move_budget_chars(size), require_full=True
                )
                if moving_credit
                else newest("worker_replaced", size)
            )
        if req.tool_note and not environment.own_tools:
            text = _join([text, req.tool_note], "\n\n")
        provisioning = environment.mode == "managed" and not session.confirmed.get("environment")
        checkpoint = req.receipt
        if checkpoint:
            try:
                previous = replay.recent_turns(session)
                used = binding.thread_tag == tag
                for delay in UNLISTED_WAITS_S if used else ():
                    if previous:
                        break
                    time.sleep(delay)
                    previous = replay.recent_turns(session)
                if used and not previous:
                    # Its turns are gone from the list, so nobody could tell a lost request from one that ran. Nothing
                    # is sent yet. The whole history goes on with a new worker, once.
                    if (
                        environment.mode == binding.environment == "none"
                        and _whole_history(req)
                        and binding.can_replay_answers(req.items)
                    ):
                        log.warning("a used worker lists no turn; the conversation goes on with a new one")
                        raise TurnLost()
                    raise replay._frontier_error()
                if previous is None and not (session.origin == "prewarm" or session.strategy.startswith("prewarm")):
                    raise replay._frontier_error()  # A fork has the turns of its source.
                previous = previous or []
            except BridgeError as exc:
                if isinstance(exc, ThreadNotFoundError) and state == "matched":
                    raise TurnLost() from exc
                exc.before_dispatch = True
                if not pool_admission and exc.details.get("frontier"):
                    raise req.receipt.frontier_failure() from exc
                raise
            if checkpoint.data.get("state") == "frontier":
                checkpoint.rejected()
            if environment.own_tools:
                # A crash can follow admission before the dispatching process sees a reply.
                binding.suspected_submission = checkpoint.path.stem
            st.store.save(binding, required=True)
            checkpoint.save(
                state="submitting",
                phase="prepared",
                safe=checkpoint.safe,
                created_at=time.time(),
                key=binding.key,
                thread_hash=short_hash(session.thread_id, 32),
                generation=session.generation,
                previous_prefix=binding.prefix,
                prefix=full_hashes,
                baseline=previous[0]["id"] if previous else None,
                response_id=checkpoint.response_id,
            )
        elif req.turn_proof is not None:
            req.turn_proof.clear()
            with suppress(BridgeError):  # Without it nobody can prove later that this turn did nothing.
                last = replay.recent_turns(session) or []
                req.turn_proof["baseline"] = last[0]["id"] if last else None
        try:
            with replay.submitting(checkpoint), req.turn_use() as attach:
                handle = session.start_turn(
                    text,
                    model=req.model,
                    effort=req.effort,
                    client_policy=req.client_policy,
                    **_file_options(req),
                )
                attach(handle)
            if req.turn_proof:
                req.turn_proof["turn_id"] = handle.turn_id
        except PolicyRefusal:
            raise
        except (OSError, httpx.TransportError):
            if checkpoint and environment.own_tools and checkpoint.data.get("client_message_id"):
                self._remember_running(st, binding, checkpoint, session.thread_id)
            raise
        except BridgeError as exc:
            if isinstance(exc, AsbRpcError) and req.receipt and req.receipt.data.get("phase") == "dispatching":
                exc.method = exc.method or RPC_METHODS["ADD_USER_MESSAGE"]
            rejected = (
                rejected_before_commit(exc)
                or getattr(exc, "before_dispatch", False)
                or getattr(exc.__cause__, "before_dispatch", False)
                or ADMISSION_OUTCOMES.get(exc.details.get("admission", "")) == "refused"
            )
            if rejected:
                exc.submission = "rejected"
            # RES has a separate, same-member retry queue for typed refusals.
            # A pooled attempt must retain the receipt on any uncertain RPC.
            local_refusal = (
                not pool_admission
                and isinstance(exc, DotWorkerLimitError)
                and exc.status_code is None
                and exc.rpc_code is None
                and not getattr(exc.__cause__, "__cause__", None)
            )
            if (
                checkpoint
                and environment.own_tools
                and not (rejected or local_refusal)
                and checkpoint.data.get("client_message_id")
            ):
                self._remember_running(st, binding, checkpoint, session.thread_id)
            if ADMISSION_OUTCOMES.get(exc.details.get("admission", "")) == "started":
                exc.submission = "started"
                raise
            if checkpoint and exc.code == "instructions_unconfirmed":
                checkpoint.safe = False
                checkpoint.save(**(checkpoint.data | {"safe": False}))
                exc.args = (f"{exc} Receipt {checkpoint.reference()}.",)
            elif checkpoint and (rejected or local_refusal):
                checkpoint.rejected()
            elif (
                not checkpoint
                and not rejected
                and not local_refusal
                and (exc.code == "instructions_unconfirmed" or isinstance(exc, AsbRpcError))
            ):
                exc.details["unkeyed_submission"] = True
                since = binding.unanswered[2] if lost else self.clock()
                binding.unanswered = (full_hashes, lost + 1, since, environment.mode != "none")
            if (
                pool_admission
                and rejected
                and isinstance(exc, DotWorkerLimitError)
                and not getattr(exc, "output_seen", False)
                and ADMISSION_OUTCOMES.get(exc.details.get("admission", "")) != "started"
            ):
                from .pool import AdmissionError

                raise AdmissionError(exc.code, submission="rejected", retry_after=exc.retry_after) from exc
            if isinstance(exc, ThreadNotFoundError) and rejected and state == "matched":
                raise TurnLost() from exc
            raise
        binding.handle = handle
        binding.unanswered = None
        binding.calls = {}
        binding.paused = {}
        binding.answered = []
        if state != "matched":
            binding.answer_prefix_start = None
        if fresh:
            binding.answer_proofs.clear()
            binding.incomplete_call_history = False
            binding.emitted_calls.clear()
            binding.emitted_texts.clear()
            binding.emitted_images.clear()
            binding.last_response_id = None
        binding.hash_version = 2
        binding.record_worker(tag, session.generation, fresh=fresh)
        binding.prefix = full_hashes
        binding.environment = environment.mode
        if not checkpoint:  # With a receipt, open() saves this very record next, and must not go on without it.
            st.store.save(binding)
        exchange = Exchange(
            self,
            st,
            binding,
            req,
            handle,
            mode=mode,
            binding_kind=kind,
            hashes=hashes,
            requested_effort=requested_effort,
        )
        exchange.fresh = state == "new"
        exchange.left_out = left_out[0] if left_out and mode == "bootstrap" and not rebuild else 0
        if rebuild:
            exchange.recovery = "isolated_rebuild"
        if exchange.fresh:
            exchange._input = text
        exchange.announce = provisioning
        return exchange

    @staticmethod
    def _pause_results(binding: Binding, suffix: list[dict], history: list[dict] | None) -> tuple[list[dict], dict]:
        """Validate the results before routing any of them or mutating the binding.

        The first result of a waiting call answers it. Clients also report later output under the ID of an
        earlier call, for example from a background cell. Such an item stays in the list as context.
        A waiting call cannot be both a success and an error: nobody knows which of the two is its answer.
        """
        pending = binding.paused.get("calls") or binding.calls
        declared = {i["call_id"] for i in [*(history or ()), *suffix] if i.get("type") in CALL_TYPES}

        def replayed(cid, fingerprints):
            """The history of this request already holds the same result."""
            return any(
                item.get("type") in OUTPUT_TYPES
                and item["call_id"] == cid
                and set(_output_fingerprints(item)).intersection(fingerprints)
                for item in history or ()
            )

        start = binding.answer_prefix_start
        verified = set(binding.prefix[start:]) if start is not None else set()
        legacy = set(binding.prefix) if None in binding.answer_proofs.values() else set()
        seen = {}
        accepted = {}
        historical = set()
        later = False
        items = []
        failed = {}

        def one_status(cid, is_error):
            if cid in pending and failed.setdefault(cid, is_error) != is_error:
                error = ValidationError(
                    "One waiting tool call has both a success and an error as its result. Send one result for it."
                )
                error.reason = "contradictory_tool_result"
                raise error

        for item in suffix:
            if isinstance(mark := item.get(LATER_RESULT), dict):
                one_status(mark.get("call_id"), mark.get("is_error"))
            if item.get("type") not in OUTPUT_TYPES:
                items.append(item)
                continue
            cid = item["call_id"]
            fingerprints = _output_fingerprints(item)
            copies = seen.setdefault(cid, [])
            if fingerprints in copies:
                continue
            copies.append(fingerprints)
            one_status(cid, item.get("is_error", False))
            if cid in pending:
                accepted.setdefault(cid, fingerprints[0])
                items.append(item)
                continue
            proof = binding.answer_proofs.get(cid)
            if (
                proof in fingerprints
                or verified.intersection(fingerprints)
                or (cid in binding.answer_proofs and proof is None and legacy.intersection(fingerprints))
                or replayed(cid, fingerprints)
            ):
                historical.add(cid)
            elif cid in binding.answer_proofs or cid in declared:
                items.append(item)
                later = True
            else:
                raise _tool_result_conflict()
        if pending and not accepted and not later:
            raise _tool_result_conflict(
                "The request answers no waiting tool call. Send the result of the waiting call.", "no_waiting_result"
            )

        if binding.incomplete_call_history:
            unknown = {
                i["call_id"]
                for i in items
                if i.get("type") in CALL_TYPES
                and i["call_id"] not in binding.emitted_calls
                and i["call_id"] not in binding.answer_proofs
            }
            if unknown:
                proven = set(historical)
                if history is not None and start is not None:
                    proven.update(i["call_id"] for i in history[start:] if i.get("type") in OUTPUT_TYPES)
                ambiguous = unknown - proven
                if ambiguous and (history is None or any(i.get("call_id") in ambiguous for i in history)):
                    raise _tool_result_conflict(
                        "Unverified earlier tool call. Resend the full history without the echo.",
                        "unverified_tool_call",
                    )
                items = [i for i in items if i.get("type") not in CALL_TYPES or i["call_id"] not in proven]
        return items, {cid: accepted.get(cid, "") for cid in pending} if accepted else {}

    @staticmethod
    def _is_echo(binding: Binding, item: dict[str, Any]) -> bool:
        kind = item.get("type")
        if kind == "reasoning":
            return True
        if kind in CALL_TYPES:
            return item.get("call_id") in binding.emitted_calls or item.get("call_id") in binding.answer_proofs
        if kind == "message" and item.get("role") == "assistant":
            if isinstance(item, _MediaItem):
                return (
                    len(item.parts) == 1
                    and item.parts[0].kind == "image"
                    and item.parts[0].detail == "auto"
                    and item.parts[0].sha256 in binding.emitted_images
                )
            text = _parts_text(item.get("content"))
            return text_hash(text) in binding.emitted_texts
        return False

    @staticmethod
    def _trailing_user(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in reversed(items):
            if item.get("type") == "message" and item.get("role") == "user":
                out.insert(0, item)
                continue
            break
        return out

    @staticmethod
    def _prepare_replies(calls, delta, update):
        # Keep additions between two results there, not after the entire batch.
        # Build every response before answering the first request.
        replies = []
        waiting = set(calls)
        # Attach to the first result only. A redelivery skips already acknowledged calls.
        prefix = [update, "\n\n"] if update else []
        for item, (label, body) in _render_items(delta):
            if item["type"] in OUTPUT_TYPES and item["call_id"] in waiting:
                waiting.remove(item["call_id"])
                replies.append((item, [*prefix, body], len(prefix)))
                prefix = []
            else:
                extra = _join([f"\n\n[The client added this while the tool ran]\n[{label}]\n", body])
                if replies:
                    replies[-1][1].append(extra)
                else:
                    prefix.extend([extra, "\n\n"])
        return [(out, blocks, at, checked_input(_join(blocks), tool=True)) for out, blocks, at in replies]

    @staticmethod
    def _continue(
        binding: Binding,
        live: Any,
        delta: list[dict[str, Any]],
        *,
        receipt=None,
        update="",
        prepared=None,
        targets=None,
    ) -> None:
        from .upstream import request_deadline

        calls = binding.paused["calls"] if targets is not None else binding.calls
        if prepared is None:
            prepared = WorkerBridge._prepare_replies(calls, delta, update)
        # Without a receipt the binding itself remembers the calls that the service confirmed.
        paused = binding.paused
        answered = set(receipt.data.get("acknowledged", []) if receipt else paused.get("acknowledged", []))
        # Results that the service refused as too large: call ID to the note that takes their place.
        refused = dict(paused.get("refused", {}))

        def deliver(call_id, output, success):
            if receipt:
                attempted = set(receipt.data.get("attempted", receipt.data.get("submitted", ())))
                if calls[call_id] not in attempted:
                    # As before a submission: after a power cut the record before would say that it was never sent.
                    with settled():
                        receipt.save(**(receipt.data | {"attempted": sorted(attempted | {calls[call_id]})}))
            wait = TOOL_REPLY_S + _reply_bytes(output) / TOOL_REPLY_BYTES_S
            try:
                with request_deadline(time.monotonic() + wait):
                    live.submit_tool_output((targets or calls)[call_id], output, success=success)
            except PolicyRefusal:
                raise
            except AsbRpcError as exc:
                exc.method = exc.method or RPC_METHODS["RESPOND_SERVER_REQUEST"]
                raise

        def submit(call_id, blocks, output, success, at=0):
            if call_id in answered or targets is not None and call_id not in targets:
                return
            if call_id not in refused:
                try:
                    deliver(call_id, output, success)
                except PolicyRefusal:
                    raise
                except AsbRpcError as exc:
                    if not (note := _oversize_note(exc, blocks[at])):
                        raise
                    refused[call_id] = note
                    if paused:
                        # The reply to the note can get lost. The next attempt then sends only the note again.
                        paused["refused"] = refused
            if call_id in refused:
                # What the client added beside the result still arrives.
                deliver(call_id, _join([*blocks[:at], refused[call_id], *blocks[at + 1 :]]), False)
            answered.add(call_id)
            if targets is not None or len(answered) < len(calls):
                if receipt:
                    receipt.save(**(receipt.data | {"acknowledged": sorted(answered)}))
                elif paused:
                    paused["acknowledged"] = sorted(answered)

        for out, blocks, at, output in prepared:
            submit(out["call_id"], blocks, output, not out.get("is_error", False), at)
        for call_id in calls:
            note = "The client returned no result for this call."
            submit(call_id, [note], note, False)
        if targets is not None:
            return
        binding.answered.extend(binding.calls.values())
        binding.leading_text = None
        binding.calls = {}
        binding.paused = {}


def _reply_bytes(output: WorkerInput) -> int:
    """About the size on the wire. An image counts as base64."""
    if isinstance(output, str):
        return len(output)
    return sum(len(p.text) if p.kind == "text" else p.size * 4 // 3 for p in output)


def _oversize_note(exc: AsbRpcError, result: WorkerInput) -> str | None:
    """The tool answer in place of a result that the service refused as too large. None: another failure.

    The refusal is typed and comes before the call gets an answer. A part of the result never goes out unnoticed.
    """
    if str(exc.rpc_code).upper() not in ("11", "OUT_OF_RANGE") or not rejected_before_commit(exc):
        return None
    parts = [result] if isinstance(result, str) else [p.text if p.kind == "text" else p.data_url() for p in result]
    size = sum(len(part.encode()) for part in parts)
    if size < OVERSIZE_FLOOR:
        return None
    details = {"result_bytes": size, "service_error": str(exc)[:240]}
    rpc_log.service_error("tool_result_too_large", exc.method, exc.status_code, details)
    # Only the service knows its limit. Without its number the note gives none.
    named = re.search(r"\blimit\D{1,12}(\d{6,10}) bytes", str(exc))
    limit = f", limit {int(named[1]) / 1e6:.2f} MB" if named else ""
    return (
        f"This tool result is too large: {size / 1e6:.2f} MB{limit}. The tool ran, but the service refused its result "
        "and nothing of it is here. Get the content in smaller pieces, for example one image for each call, smaller "
        "images or a part of the text. An image counts as base64, a third more than its file."
    )


def _instruction_update(binding: Binding, current: str) -> str:
    """Send the change from the last pause. Only its digest survives a restart."""
    digest = binding.paused.get("leading_policy", _sha(""))
    if digest == _sha(current):
        return ""
    previous = binding.leading_text
    label = "\n\n[The client changed its instructions while the tool ran]"
    if not current:
        return label + "\n[Leading instructions cleared]"
    replacement = label + "\n[Current leading instructions]\n" + current
    if previous is not None and _sha(previous) == digest and "\n" in current:
        before, after = previous.split("\n"), current.split("\n")
        # Trim a common tail so repeated lines after a clock change do not defeat SequenceMatcher.
        while before and after and before[-1] == after[-1]:
            before.pop()
            after.pop()
        patch = "\n".join(difflib.unified_diff(before, after, "previous", "current", n=0, lineterm=""))
        notice = label + "\n[Leading instructions, unified diff]\n" + patch
        if len(notice.encode()) <= len(replacement.encode()):
            return notice
    return replacement


def responses_usage(usage: Mapping[str, Any] | None) -> dict[str, Any]:
    u = usage or {}
    inp = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
    out = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
    total = int(u.get("total_tokens") or (inp + out))
    # Codex accepts absent detail objects but rejects null counters inside them.
    result: dict[str, Any] = {
        "input_tokens": max(0, inp),
        "output_tokens": max(0, out),
        "total_tokens": max(0, total),
    }
    if u.get("cached_input_tokens") is not None:
        result["input_tokens_details"] = {"cached_tokens": max(0, int(u["cached_input_tokens"]))}
    if u.get("reasoning_tokens") is not None:
        result["output_tokens_details"] = {"reasoning_tokens": max(0, int(u["reasoning_tokens"]))}
    return result
