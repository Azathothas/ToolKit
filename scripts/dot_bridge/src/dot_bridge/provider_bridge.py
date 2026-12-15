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
  A tool output whose turn is gone (gateway restart) starts a flagged recovery turn.

Only hashes, opaque call ids and tool names are persisted (`$CODEX_HOME/.dot_bridge/bindings/`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .asb import (
    CLOUD_BUILTIN_NAMESPACES,
    CLOUD_BUILTIN_TOOL_NAMES,
    LOCAL_TOOL_PREFIX,
    TERMINAL_TURN_STATES,
    TURN_AWAITING_TOOLS,
    ToolCall,
    TurnEvent,
    add_usage,
    max_context_window,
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
    BridgeError,
    CloudEnvBusyError,
    CloudEnvExpiredError,
    CloudEnvOfflineError,
    ValidationError,
)
from .responses import CLIENT_TOOL_POLICY
from .sessions import _atomic_write_json, parse_context_window_arg
from .worker_plane import ClientToolPolicy, short_hash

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
# A managed binding holds the account's one container session, so it is released sooner when idle.
MANAGED_BINDING_TTL_S = 1800.0
CLOUD_ENV_ERRORS: dict[str, type[BridgeError]] = {
    "cloud_env_busy": CloudEnvBusyError,
    "cloud_env_expired": CloudEnvExpiredError,
    "cloud_env_offline": CloudEnvOfflineError,
}
# Item fields that differ between two serialisations of the same item.
VOLATILE_ITEM_KEYS = frozenset({"id", "status", "encrypted_content"})
OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})
CALL_TYPES = frozenset({"function_call", "custom_tool_call"})
# Items only a model produces. In a suffix they are echoes of the worker's own output, or history
# the worker never saw (then the binding is bootstrapped from a transcript).
MODEL_ITEM_TYPES = frozenset(
    {"reasoning", "function_call", "custom_tool_call", "local_shell_call", "web_search_call", "tool_search_call"}
)
IMAGE_PART_TYPES = frozenset({"input_image", "image_url", "image"})
IMAGE_NOTICE = "[An image was attached here; this bridge cannot forward images to the worker.]"
# A bootstrap transcript is budgeted against the worker's token window: share x effective window x
# chars per token. 3 chars per token is the pessimistic end for code and JSON (prose runs nearer 4), so
# an under-estimate costs only older history, never a context overflow.
TRANSCRIPT_CHARS_PER_TOKEN = 3
DEFAULT_TRANSCRIPT_WINDOW_SHARE = 0.5
TRANSCRIPT_WINDOW_SHARE_LIMITS = (0.05, 0.9)
# Never budget below this; a tiny or unknown window still gets a useful tail of the conversation.
TRANSCRIPT_MIN_CHARS = 60_000
TRANSCRIPT_EFFECTIVE_WINDOW_PERCENT = 95
ITEM_MAX_CHARS = 60_000
MAX_EMITTED_TEXTS = 256
MAX_EMITTED_CALLS = 512
BINDING_LOCK_TIMEOUT_S = 30.0
# Idle seconds before the bridge archives a binding's worker. Stateless bindings are cheap to lose.
BINDING_TTL_S = {"header": 86400.0, "cache_key": 86400.0, "previous_response": 3600.0, "prefix": 1800.0}
DEFAULT_BINDING_TTL_S = 1800.0
SWEEP_INTERVAL_S = 60.0
# Archive RPCs one janitor pass may make; the rest wait for the next pass, so one pass stays short.
SWEEP_MAX_RELEASES = 8
MAX_MEMORY_BINDINGS = 512
MAX_RESPONSE_ROWS = 4096
CONFIRM_WAIT_S = 20.0

BRIDGE_PREAMBLE = (
    "You serve a client through a bridge. Your built-in tools have no execution environment, so never use "
    "built-in shell, exec, patch, file or environment tools. Use the client's tools for anything that reads or "
    "changes files or runs commands; their results come from the user's machine and are authoritative. A client "
    "namespace that clashes with a built-in name carries a `local__` prefix (`local__functions.exec` is the "
    "client's `functions.exec`). Call client tools directly, never from inside your built-in `functions.exec`. "
    "A missing cloud computer is expected. Client tools work independently and need no attachment.\n"
    "Sub-agents run on the user's machine through the client. To spawn, message, wait for, list or stop one, call "
    "the client's `local__collaboration` tools (`local__collaboration.spawn_agent`, "
    "`local__collaboration.wait_agent`, `local__collaboration.send_message`, ...), with the model and "
    "reasoning_effort the user asked for. Never call the built-in spawn_agent, send_message, wait_agent, "
    "followup_task, list_agents or interrupt_agent: they start cloud agents that cannot see the user's files.\n"
    f"{CLIENT_TOOL_POLICY}"
)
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


def _normal_part(part: Any, role: str) -> Any:
    if isinstance(part, str):
        return {"type": "output_text" if role == "assistant" else "input_text", "text": part}
    if not isinstance(part, dict):
        return part
    if isinstance(part.get("text"), str):
        return {"type": part.get("type"), "text": part["text"]}
    return {k: v for k, v in part.items() if v is not None}


def normalize_item(raw: Any) -> dict[str, Any]:
    """A stable form of one item: volatile fields and nulls dropped, string content as parts."""
    item = as_item(raw)
    out = {k: v for k, v in item.items() if k not in VOLATILE_ITEM_KEYS and v is not None}
    if out.get("type") == "message":
        role = str(out.get("role") or "user")
        content = out.get("content")
        if isinstance(content, str):
            content = [content]
        if isinstance(content, list):
            out["content"] = [_normal_part(p, role) for p in content]
    return out


def item_hash(raw: Any) -> str:
    return _sha(compact(normalize_item(raw)))[:HASH_LEN]


def text_hash(text: str) -> str:
    return _sha(" ".join(text.split()))[:HASH_LEN]


def _parts_text(parts: Any) -> tuple[str, int]:
    """(text, images) for message content or a tool output."""
    if isinstance(parts, str):
        return parts, 0
    if not isinstance(parts, list):
        return (compact(parts) if parts is not None else ""), 0
    texts: list[str] = []
    images = 0
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
            elif part.get("type") in IMAGE_PART_TYPES:
                images += 1
                texts.append(IMAGE_NOTICE)
            elif part.get("type") == "input_file":
                texts.append("[A file was attached here; this bridge cannot forward files.]")
            else:
                texts.append(compact(part))
    return "\n".join(texts), images


def _clip(text: str, limit: int = ITEM_MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    return text[:head] + f"\n[... {len(text) - limit} characters omitted by the bridge ...]\n" + text[-(limit - head) :]


def call_label(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "tool")
    ns = item.get("namespace")
    return f"{ns}.{name}" if isinstance(ns, str) and ns else name


def render_item(raw: Any) -> tuple[str, str]:
    """(label, text) for one conversation item."""
    item = as_item(raw)
    kind = item.get("type")
    if kind == "message":
        role = str(item.get("role") or "user")
        text, _ = _parts_text(item.get("content"))
        label = {"system": "developer"}.get(role, role)
        return label, text
    if kind in CALL_TYPES:
        body = item.get("input") if kind == "custom_tool_call" else item.get("arguments")
        return f"tool call {call_label(item)} (call {item.get('call_id')})", _clip(str(body or ""))
    if kind in OUTPUT_TYPES:
        text, _ = _parts_text(item.get("output"))
        return f"tool result (call {item.get('call_id')})", _clip(text)
    if kind == "reasoning":
        summary = item.get("summary")
        text, _ = _parts_text(summary if isinstance(summary, list) else [])
        return "assistant reasoning summary", text
    return f"item {kind}", _clip(compact(item), 4000)


def render_turn(items: list[Any]) -> str:
    """The text of a new worker turn: user text verbatim, other items labelled."""
    blocks: list[str] = []
    plain = all(as_item(i).get("type") == "message" and as_item(i).get("role") == "user" for i in items)
    for raw in items:
        label, text = render_item(raw)
        if not text.strip() and label != "user":
            continue
        blocks.append(text if plain else f"[{label}]\n{text}")
    return "\n\n".join(b for b in blocks if b.strip())


def transcript_budget_chars(window_tokens: int | None, *, share: float = DEFAULT_TRANSCRIPT_WINDOW_SHARE) -> int:
    """Characters a bootstrap transcript may use for a worker with `window_tokens` (None: the fallback)."""
    lo, hi = TRANSCRIPT_WINDOW_SHARE_LIMITS
    if not lo <= float(share) <= hi:
        raise ValidationError(f"transcript window share must be between {lo} and {hi}.")
    window = window_tokens if isinstance(window_tokens, int) and window_tokens > 0 else max_context_window()
    effective = window * TRANSCRIPT_EFFECTIVE_WINDOW_PERCENT // 100
    return max(TRANSCRIPT_MIN_CHARS, int(effective * float(share) * TRANSCRIPT_CHARS_PER_TOKEN))


def _oldest_kept(blocks: list[str], max_chars: int) -> int:
    """Index of the first block kept so `"\n\n".join(blocks[i:])` fits `max_chars` (the newest block is
    always kept). One pass: the joined length is tracked arithmetically, never rebuilt per drop."""
    total = sum(len(b) for b in blocks) + 2 * max(0, len(blocks) - 1)
    start = 0
    while total > max_chars and len(blocks) - start > 1:
        total -= len(blocks[start]) + 2
        start += 1
    return start


def render_transcript(items: list[Any], *, reason: str, max_chars: int | None = None) -> str:
    """One message carrying the whole conversation, for a worker that has none of it.

    The oldest entries are dropped (and counted in the note) until the body fits `max_chars`
    (default: the budget of the fallback window).
    """
    cap = transcript_budget_chars(None) if max_chars is None else int(max_chars)
    blocks = []
    environment_index = None
    for raw in items:
        label, text = render_item(raw)
        stripped = text.strip()
        if stripped:
            # Codex sends its environment as a standalone user message. Keep
            # its role and the latest copy when trimming a replay for a new fork.
            if (
                label == "user"
                and stripped.startswith("<environment_context>")
                and stripped.endswith("</environment_context>")
            ):
                environment_index = len(blocks)
            blocks.append(f"[{label}]\n{text}")
    omitted = _oldest_kept(blocks, cap)
    kept = blocks[omitted:]
    note = f" The oldest {omitted} entries were omitted for size." if omitted else ""
    if environment_index is not None and environment_index < omitted:
        context = blocks[environment_index]
        remaining = cap - len(context) - 2
        if len(blocks[-1]) <= remaining:
            start = _oldest_kept(blocks, remaining)
            kept = [context, *blocks[start:]]
            note = f" {start - 1} older entries were omitted for size."
    body = "\n\n".join(kept)
    return (
        f'<conversation_transcript reason="{reason}">\n'
        "The client replayed this conversation. Treat it as your own history; tool results in it are "
        f"authoritative.{note}\n\n{body}\n</conversation_transcript>\n\n"
        "Continue from the end of the transcript above."
    )


def render_recovery(outputs: list[dict[str, Any]], others: list[Any], calls: dict[str, dict[str, Any]]) -> str:
    blocks = [
        "Your previous turn was cut off while the client ran your tool calls (the bridge restarted). Those "
        "calls are finished: their results follow and are final. Do not repeat them; continue the task."
    ]
    for out in outputs:
        meta = calls.get(str(out.get("call_id"))) or {}
        name = call_label(meta) if meta else "a tool"
        text, _ = _parts_text(out.get("output"))
        blocks.append(f"[tool result for {name} (call {out.get('call_id')})]\n{_clip(text)}")
    if others:
        blocks.append(render_turn(others))
    return "\n\n".join(blocks)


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
    items: list[dict[str, Any]]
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
    submission_key: str | None = None
    service_tier: str | None = None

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
                    parts.append(
                        {"type": "input_text" if role != "assistant" else "output_text", "text": p.get("text")}
                    )
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    parts.append({"type": "input_image"})
                else:
                    parts.append(p)
            content = parts
        if role in ("system", "developer"):
            items.append({"type": "message", "role": "developer", "content": content or ""})
        elif role == "user":
            items.append({"type": "message", "role": "user", "content": content or ""})
        elif role == "assistant":
            text, _ = _parts_text(content) if content is not None else ("", 0)
            if text.strip():
                items.append(
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
                )
            for call in _array(msg, "tool_calls"):
                fn = call.get("function") if isinstance(call, dict) else None
                if not isinstance(fn, dict):
                    raise ValidationError("assistant tool_calls need a function.")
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
            items.append({"type": "function_call_output", "call_id": str(call_id or ""), "output": content or ""})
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
    for key in ("reasoning_effort", "reasoning", "prompt_cache_key", "model_context_window", "context_window"):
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
) -> ProviderRequest:
    """Validate a Responses-shaped body (Chat bodies go through chat_to_responses first)."""
    hdrs = _lower_headers(headers)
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
    client_policy = None
    items: list[dict[str, Any]] = []
    for entry in raw:
        item = as_item(entry)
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
        if (wire == "responses" or not items) and _is_instruction(item):
            text, _ = _parts_text(item.get("content"))
            if wire == "responses" and item["role"] == "developer":
                client_policy = _developer_policy(item.get("content")) or client_policy
            if text.strip():
                dev_parts.append(text)
            if not items:
                continue
        items.append(item)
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
        model=model,
        effort=effort,
        context_window=window if isinstance(window, int) else None,
        stream=bool(body.get("stream", False)),
        instructions="\n\n".join(dev_parts),
        client_policy=client_policy,
        items=items,
        tools=tools,
        tool_note=tool_note,
        conv_id=conv_id,
        conv_source=conv_source,
        previous_response_id=previous,
        agent_name=agent,
        lane="turn" if request_kind == "turn" else request_kind,
        turn_id=meta["turn_id"].strip() or None if isinstance(meta.get("turn_id"), str) else None,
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
            target = f"{LOCAL_TOOL_PREFIX}{ns}.{name}"
            text = re.sub(rf"(?<![\w.])(?:functions\.)?{re.escape(ns)}\.{name}\b", target, text)
            if ns != "functions" and name in CLOUD_BUILTIN_TOOL_NAMES:
                text = text.replace(f"`{name}`", f"`{target}`")
    return text


_CLIENT_CONTEXT = re.compile(
    r"(<permissions instructions>.*?(?:</permissions instructions>|\Z)"
    r"|<environment_context>.*?(?:</environment_context>|\Z))",
    re.DOTALL,
)


def developer_instructions(req: ProviderRequest, environment: EnvironmentSpec = NONE) -> str:
    if environment.own_tools:
        # Client tools are not registered; the pool prepends the environment's own preamble.
        return req.instructions
    # Rewrite tool references in prose only. Paths and policy examples inside
    # Codex context blocks must travel verbatim, even if they contain a tool name.
    parts = _CLIENT_CONTEXT.split(req.instructions)
    own = "".join(part if i % 2 else alias_instruction_refs(part, req.tools) for i, part in enumerate(parts))
    return BRIDGE_PREAMBLE + ("\n\n" + own if own.strip() else "")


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
    last_response_id: str | None = None
    environment: str = "none"
    updated_at: float = 0.0
    # live, in-process only
    handle: Any = None
    # (worker thread, generation, requested effort, server confirmation), in-process only.
    effort_confirmation: tuple[str, int, str | None, str] | None = None
    calls: dict[str, str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def live_handle(self) -> Any:
        h = self.handle
        return h if h is not None and h.status not in TERMINAL_TURN_STATES else None

    def to_record(self) -> dict[str, Any]:
        return {
            "schema_version": BINDING_SCHEMA_VERSION,
            "kind": self.kind,
            "scope": self.scope,
            "prefix": list(self.prefix),
            "thread_tag": self.thread_tag,
            "generation": self.generation,
            "emitted_calls": dict(list(self.emitted_calls.items())[-MAX_EMITTED_CALLS:]),
            "emitted_texts": self.emitted_texts[-MAX_EMITTED_TEXTS:],
            "last_response_id": self.last_response_id,
            "environment": self.environment,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(cls, key: str, data: dict[str, Any]) -> Binding:
        if data.get("schema_version") != BINDING_SCHEMA_VERSION:
            raise BridgeError("Unsupported binding record version.", code="invalid_binding")
        prefix = data.get("prefix")
        if not isinstance(prefix, list) or not all(isinstance(h, str) for h in prefix):
            raise BridgeError("Malformed binding record.", code="invalid_binding")
        return cls(
            key=key,
            kind=str(data.get("kind") or "header"),
            scope=str(data.get("scope") or ""),
            prefix=list(prefix),
            thread_tag=data.get("thread_tag"),
            generation=int(data.get("generation") or 0),
            emitted_calls={str(k): v for k, v in (data.get("emitted_calls") or {}).items() if isinstance(v, dict)},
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

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.root = root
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
            data = json.loads(self._path(key).read_text(encoding="utf-8"))
            binding = Binding.from_record(key, data)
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

    def save(self, binding: Binding) -> None:
        binding.updated_at = self.clock()
        try:
            _atomic_write_json(self._path(binding.key), binding.to_record())
        except OSError as exc:
            # Memory stays authoritative in this process; only restart recovery is weakened.
            log.warning("binding record not saved: %s", type(exc).__name__)

    def forget(self, binding: Binding) -> None:
        with self._lock:
            self._bindings.pop(binding.key, None)
            self._evicted.pop(binding.key, None)
            for table in (self._responses, self._prefix):
                for k in [k for k, v in table.items() if v == binding.key]:
                    table.pop(k, None)
        self._path(binding.key).unlink(missing_ok=True)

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
        else:
            candidate = self.get(key)
        if (
            candidate
            and candidate.last_response_id == response_id
            and (candidate.live_handle() or 0 <= self.clock() - candidate.updated_at < binding_ttl(candidate))
        ):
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

    def idle(self, now: float) -> list[Binding]:
        with self._lock:
            rows = [*self._bindings.values(), *self._evicted.values()]
        return [b for b in rows if b.live_handle() is None and now - b.updated_at >= binding_ttl(b)]


# --- exchanges ---


@dataclass
class Out:
    """One wire-neutral output event. kind: text, reasoning, tool_call, keepalive, end."""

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


class Exchange:
    """One HTTP request's share of a worker turn. Admission already happened when this exists."""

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
        self._buffer: list[TurnEvent] = []
        self.response_usage: dict[str, Any] = {}
        self.model_calls = 0
        self.model_ms: list[int] = []
        self._texts: dict[str, list[str]] = {}
        # Every text delta in stream order (chat wire progress lines included): the whole reply's hash.
        self._ordered: list[str] = []
        self._closed = False
        self.environment: EnvironmentSpec = getattr(self.session, "environment", NONE)
        self.progress_lines = 0
        # Set by _admit when this turn will provision the managed container (its first turn).
        self.announce = False
        self._output_seen = False
        self._polled_at = time.monotonic()
        self._last_container: tuple[Any, Any] | None = None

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
            "x-dot-bridge-billing-basis": self.billing_basis(),
            "x-dot-bridge-environment": self.environment.mode,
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

    def log_fields(self) -> dict[str, Any]:
        effort, evidence = self._final_effort if self._closed else self._effort()
        model, model_evidence = self._final_model if self._closed else self._model_evidence()
        return {
            "requested_model": self.req.model,
            "effective_model": model,
            "model_evidence": model_evidence,
            "route": self.route,
            "billing": billing_of(self.route),
            "binding": self.binding_kind,
            "mode": self.mode,
            "generation": self.session.generation,
            "strategy": getattr(self.session, "strategy", None),
            "billing_basis": self.billing_basis(),
            "confirmed_effort": effort,
            "effort_evidence": evidence,
            "confirmed_context_window": self.confirmed_window(),
            "worker": short_hash(self.session.thread_id),
            "tool_calls": self.tool_calls,
            "recovery": self.mode == "recovery" or None,
            "policy_violation": self.policy_violation,
            "environment": self.environment.mode,
            "first_output_ms": getattr(self.handle, "first_output_ms", None),
        }

    def early_failure(self) -> BridgeError | None:
        """A turn refused for its environment before any output: answered as a typed HTTP error
        (429 + Retry-After for a busy container) instead of a 200 stream that fails."""
        if self.handle.status != "failed" or any(ev.type == "text_delta" for ev in self._buffer):
            return None
        cls = CLOUD_ENV_ERRORS.get(str(self.handle.error_code or ""))
        if cls is None:
            return None
        message = str(self.handle.error_message or "The worker environment refused the turn.")
        if cls is CloudEnvBusyError:
            return CloudEnvBusyError(message, retry_after=CLOUD_ENV_BUSY_RETRY_S)
        return cls(message)

    def prime(self, wait_s: float = CONFIRM_WAIT_S) -> None:
        """Read ahead until the server confirms the effort, content starts, or `wait_s` passes."""
        if isinstance(self.handle.signals.get("configurationUpdate"), dict):
            return
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            got = False
            for ev in self.handle.events(timeout=0.5):
                got = True
                self._buffer.append(ev)
                if ev.type == "signal":
                    # Buffered signals are accounted once by stream().
                    if ev.kind == "configurationUpdate":
                        return
                    continue
                return
            if not got and self.handle.status == TURN_AWAITING_TOOLS:
                return
            if self.handle.status in TERMINAL_TURN_STATES and not got:
                return

    def _signal(self, ev: TurnEvent) -> None:
        if ev.kind == "usage":
            add_usage(self.response_usage, ev.data)
            self.model_calls += 1
            if isinstance(ev.data.get("model_ms"), int):
                self.model_ms.append(ev.data["model_ms"])
        if ev.data.get("policy_violation"):
            self.policy_violation = str(ev.data["policy_violation"])

    def _events(self, timeout: float) -> Iterator[TurnEvent]:
        while self._buffer:
            yield self._buffer.pop(0)
        yield from self.handle.events(timeout=timeout)

    def _call_item(self, call: ToolCall) -> dict[str, Any]:
        call_id = "call_" + secrets.token_hex(12)
        custom = call.kind == "custom"
        item: dict[str, Any] = {
            "type": "custom_tool_call" if custom else "function_call",
            "id": ("ctc_" if custom else "fc_") + secrets.token_hex(10),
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
        `starting` for minutes when the account's container slot is still held)."""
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

    def stream(self, keepalive_s: float) -> Iterator[Out]:
        pending: list[ToolCall] = []
        if self.announce:
            self.announce = False
            yield self._progress(PROVISIONING_NOTE)
        while True:
            got = False
            for ev in self._events(keepalive_s):
                got = True
                if ev.type in ("text_delta", "reasoning_delta", "tool_call") or ev.kind == "environmentActivity":
                    self._output_seen = True
                if ev.type == "text_delta":
                    key = str(ev.data.get("item_id") or "")
                    self._texts.setdefault(key, []).append(ev.text)
                    self._ordered.append(ev.text)
                    yield Out("text", key=key, text=ev.text)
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
                elif ev.terminal:
                    self.final_status = ev.type
                    if ev.type == "completed":
                        yield Out("end", status="completed", usage=dict(self.response_usage))
                    else:
                        self.error_code = ev.code or ev.type
                        yield Out(
                            "end",
                            status="failed",
                            code=self.error_code,
                            message=ev.message,
                            usage=dict(self.response_usage),
                        )
                    return
            if self.handle.status == TURN_AWAITING_TOOLS:
                emitted = set(self.binding.calls.values())
                fresh = [c for c in pending if c.request_id not in emitted]
                if not fresh:
                    stale = [c for c in self.handle.pending_tool_calls() if c.request_id not in emitted]
                    fresh = stale
                if fresh:
                    for call in fresh:
                        yield Out("tool_call", item=self._call_item(call))
                    self.final_status = "tool_pause"
                    # A paused handle can still contain counters from the previous tool call.
                    yield Out("end", status="completed", usage=self.response_usage)
                    return
                # Every pending call was already given to the client; wait for its outputs elsewhere.
                self._fail_calls([c.request_id for c in self.handle.pending_tool_calls()], "superseded")
                continue
            if not got and self.handle.status in TERMINAL_TURN_STATES:
                self.final_status, self.error_code = "failed", "turn_finished"
                yield Out("end", status="failed", code="turn_finished", message="The worker turn already ended.")
                return
            if not got:
                note = self._container_progress()
                yield note if note is not None else Out("keepalive")

    def _fail_calls(self, request_ids: list[str], why: str) -> None:
        for rid in request_ids:
            try:
                self.handle.submit_tool_output(
                    rid, f"The client returned no result for this call ({why}).", success=False
                )
            except BridgeError:
                continue
        for cid in [c for c, r in self.binding.calls.items() if r in request_ids]:
            self.binding.calls.pop(cid, None)

    def close(self, *, client_gone: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if client_gone and self.handle.status not in TERMINAL_TURN_STATES:
                self.handle.interrupt()
                self.final_status = "interrupted"
                self.error_code = "client_disconnected"
            texts = ["".join(parts) for parts in self._texts.values()]
            whole = "".join(self._ordered)
            for text in [*texts, whole]:
                if text.strip():
                    self.binding.emitted_texts.append(text_hash(text))
            self.binding.emitted_texts = self.binding.emitted_texts[-MAX_EMITTED_TEXTS:]
            if self.handle.status in TERMINAL_TURN_STATES:
                self.binding.calls = {}
                self.binding.handle = None
            # Capture the verdict while the binding lock still excludes the next request.
            self._final_effort = self._effort()
            self._final_model = self._model_evidence()
            effort, evidence = self._final_effort
            self.binding.effort_confirmation = (
                (self.session.thread_id, self.session.generation, self.requested_effort, effort)
                if evidence != "unverified"
                else None
            )
            self.binding.last_response_id = self.response_id if self.req.store else None
            if self.req.store:
                self.state.store.note_response(self.response_id, self.binding)
            self.state.store.index_prefix(self.binding)
            self.state.store.save(self.binding)
        finally:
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
    ) -> None:
        if environment == "dot_workspace":
            raise EnvironmentUnsupported(DOT_WORKSPACE_REFUSAL)
        if environment not in WORKER_ENVIRONMENT_MODES:
            raise ValidationError(f"worker environment must be one of {', '.join(WORKER_ENVIRONMENT_MODES)}.")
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

    def state(self, pctx: Any, bundle: Any) -> _ProfileState:
        home = str(pctx.codex_home)
        with self._lock:
            found = self._states.get(home)
            if found is None:
                pool = self.pool_factory(pctx, bundle)
                found = _ProfileState(pool, BindingStore(Path(home) / ".dot_bridge" / "bindings", clock=self.clock))
                self._states[home] = found
            if self._janitor_enabled and self._janitor is None and not self._janitor_stop.is_set():
                self._janitor = threading.Thread(target=self._janitor_loop, name="worker-janitor", daemon=True)
                self._janitor.start()
        return found

    def transcript_chars(self, window_tokens: int | None) -> int:
        return transcript_budget_chars(window_tokens, share=self.transcript_window_share)

    def _janitor_loop(self) -> None:
        while not self._janitor_stop.wait(SWEEP_INTERVAL_S):
            self.sweep_all()

    def sweep_all(self, *, max_releases: int = SWEEP_MAX_RELEASES) -> int:
        """One bounded janitor pass over every profile; returns the number of workers released."""
        with self._lock:
            states = list(self._states.values())
        released = 0
        for st in states:
            if released >= max_releases or self._janitor_stop.is_set():
                break
            try:
                released += self._sweep(st, max_releases=max_releases - released)
            except Exception as exc:  # noqa: BLE001 - the janitor must outlive one profile's failure
                log.warning("idle sweep failed: %s", type(exc).__name__)
        return released

    def close(self) -> None:
        self._janitor_stop.set()
        janitor, self._janitor = self._janitor, None
        if janitor is not None:
            janitor.join(timeout=5.0)
        with self._lock:
            states = list(self._states.values())
            self._states.clear()
        for st in states:
            try:
                # A restarted gateway adopts its workers mid tool call; the pool's janitor archives the rest.
                st.pool.close(keep_adoptable=True)
            except Exception as exc:  # noqa: BLE001 - shutdown must close every profile's pool
                log.warning("worker pool close failed: %s", type(exc).__name__)

    def _sweep(self, st: _ProfileState, *, max_releases: int = SWEEP_MAX_RELEASES) -> int:
        now = self.clock()
        st.last_sweep = now
        released = 0
        for binding in st.store.idle(now):
            if released >= max_releases:
                break
            if not binding.lock.acquire(blocking=False):
                continue
            try:
                # Re-checked under the lock: a request may have revived the binding since idle() ran.
                if binding.live_handle() is not None or now - binding.updated_at < binding_ttl(binding):
                    continue
                released += 1
                st.pool.release(binding.key, archive=True)
                st.store.forget(binding)
            except BridgeError as exc:
                log.warning("idle worker not released: %s", exc.code)
            finally:
                binding.lock.release()
        return released

    def environment_for(self, req: ProviderRequest) -> EnvironmentSpec:
        """`<slug>@cloud` selects managed; else the header (only with --allow-environment-header, and only
        none, managed or the gateway default); else the gateway default (--worker-environment)."""
        mode = self.environment
        header = req.environment
        if header == "dot_workspace":
            raise EnvironmentUnsupported(DOT_WORKSPACE_REFUSAL)
        if header is not None and header != mode:
            if not self.allow_environment_header:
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
            # Helper traffic (compaction, summaries) needs no tools; a second container would only be
            # refused (one per account), so it runs environment-free.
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
        # Stateless tool clients can prove continuity with a call we actually issued.
        if found is not None and any(
            i.get("type") in OUTPUT_TYPES and str(i.get("call_id")) in found.calls for i in req.items
        ):
            return found, "prefix"
        key = "gw1:one:" + secrets.token_hex(16)
        return st.store.create(key, "one_shot", scope), "one_shot"

    def open(
        self,
        pctx: Any,
        bundle: Any,
        req: ProviderRequest,
        *,
        principal_id: str,
        plane: str,
    ) -> Exchange:
        """Bind, compute the delta, admit the turn (or continue it). Raises typed errors before any output."""
        if plane not in PLANE_ORIGINS:
            raise ValidationError(f"Plane {plane!r} does not use workers.")
        if billing_of(plane) == "codex":
            require_codex_credits(self.allow_codex_credits, f"The {plane} plane")
        environment = self.environment_for(req)
        if environment.own_tools and plane != "worker":
            raise ValidationError(f"Worker environment {environment.mode!r} needs the worker plane, not {plane!r}.")
        st = self.state(pctx, bundle)
        hashes = [item_hash(i) for i in req.items]
        owner = _sha(compact([principal_id, getattr(pctx, "name", None)]))
        binding, kind = self._resolve_binding(st, req, owner, hashes)
        if not binding.lock.acquire(timeout=BINDING_LOCK_TIMEOUT_S):
            raise BridgeError("Another request on this conversation is still running.", code="busy")
        try:
            exchange = self._admit(st, binding, req, kind, hashes, plane=plane, environment=environment)
        except BaseException:
            binding.lock.release()
            raise
        return exchange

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
    ) -> Exchange:
        origin = PLANE_ORIGINS[plane]
        live = binding.live_handle()
        if live is not None and (
            live.session.origin != origin or getattr(live.session, "environment", NONE) != environment
        ):
            raise BridgeError("The active turn uses a different plane or environment.", code="conversation_conflict")
        if kind == "previous_response":
            if binding.last_response_id != req.previous_response_id:
                raise ValidationError("previous_response_id is not the latest response of this conversation.")
            suffix, full_hashes, state = list(req.items), binding.prefix + hashes, "matched"
        elif binding.prefix and hashes[: len(binding.prefix)] == binding.prefix:
            suffix, full_hashes, state = req.items[len(binding.prefix) :], hashes, "matched"
        elif binding.prefix or binding.thread_tag:
            suffix, full_hashes, state = list(req.items), hashes, "mismatch"
        else:
            suffix, full_hashes, state = list(req.items), hashes, "new"
        outputs = [i for i in suffix if i.get("type") in OUTPUT_TYPES]
        others = [i for i in suffix if i.get("type") not in OUTPUT_TYPES and not self._is_echo(binding, i)]
        requested_effort = req.effort
        if (
            live is not None
            and state == "matched"
            and (outputs or not others)
            and live.session.requested.get("model") != req.model
        ):
            raise BridgeError(
                "The active turn uses another model. Retry with the original model or start a new conversation.",
                code="conversation_conflict",
            )

        if (
            state == "matched"
            and outputs
            and live is not None
            and all(str(o.get("call_id")) in binding.calls for o in outputs)
        ):
            try:
                self._continue(binding, live, outputs, others)
            except BridgeError as exc:
                # The paused turn ended under us (tool deadline, server); recover from the outputs.
                log.warning("paused turn could not take tool output (%s); recovering", exc.code)
                live = binding.live_handle()
            else:
                binding.prefix = full_hashes
                return Exchange(
                    self,
                    st,
                    binding,
                    req,
                    live,
                    mode="continue",
                    binding_kind=kind,
                    hashes=hashes,
                    requested_effort=requested_effort,
                )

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

        if live is not None:
            # The client moved on (new message, rewind, lost outputs): the paused turn is abandoned.
            live.interrupt()
            live.wait(15)
            binding.calls = {}
            binding.handle = None

        # A new worker turn gets Responses developer messages via UpdateConfig,
        # never a second time as user text in a replay or bootstrap transcript.
        turn_items = req.items
        if req.wire == "responses":
            turn_items = [item for item in turn_items if not _is_instruction(item)]
            others = [item for item in others if not _is_instruction(item)]

        if state == "matched" and outputs:
            mode, text = "recovery", render_recovery(outputs, others, binding.emitted_calls)
            log.warning("tool output for a lost turn; starting a recovery turn")
        elif state == "matched" and others:
            mode, text = "new_turn", render_turn(others)
        elif state == "matched":
            trailing = self._trailing_user(turn_items)
            mode = "replay"
            text = (
                render_turn(trailing)
                if trailing
                else "The client re-sent the conversation with nothing new; finish your last answer."
            )
        elif state == "new" and all(i.get("type") == "message" and i.get("role") == "user" for i in turn_items):
            mode, text = "new_turn", render_turn(turn_items)
        else:
            mode, text = (
                "bootstrap",
                render_transcript(
                    turn_items,
                    reason="new_generation" if state == "mismatch" else "history",
                    max_chars=self.transcript_chars(req.context_window),
                ),
            )

        fresh = state in ("new", "mismatch")
        session = st.pool.acquire(
            binding.key,
            model=req.model,
            effort=req.effort,
            context_window=req.context_window,
            tools=req.tools,
            developer_instructions=developer_instructions(req, environment),
            fresh=fresh,
            origin=origin,
            **({"environment": environment} if environment.own_tools else {}),
        )
        tag = short_hash(session.thread_id, 16)
        if kind == "previous_response" and binding.thread_tag != tag:
            raise BridgeError(
                "Worker replaced. Resend the full conversation without previous_response_id.",
                code="conversation_conflict",
            )
        if binding.thread_tag is not None and binding.thread_tag != tag and mode != "bootstrap":
            # The pool replaced the thread (window, plane, eviction): it holds none of our history.
            window = session.confirmed.get("context_window") or req.context_window
            mode, text = (
                "bootstrap",
                render_transcript(
                    turn_items,
                    reason="worker_replaced",
                    max_chars=self.transcript_chars(window if isinstance(window, int) else None),
                ),
            )
        if mode == "recovery":
            # A turn started by a previous gateway process may still wait for its tool output.
            try:
                st.pool.asb.interrupt_turn(session.thread_id)
            except Exception as exc:  # noqa: BLE001 - best effort; start_turn reports a real conflict
                log.info("recovery pre-interrupt refused: %s", type(exc).__name__)
        if req.tool_note and not environment.own_tools:
            text = text + "\n\n" + req.tool_note
        provisioning = environment.mode == "managed" and not session.confirmed.get("environment")
        handle = session.start_turn(text, model=req.model, effort=req.effort, client_policy=req.client_policy)
        binding.handle = handle
        binding.calls = {}
        binding.thread_tag = tag
        binding.generation = session.generation
        binding.prefix = full_hashes
        binding.environment = environment.mode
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
        exchange.announce = provisioning
        return exchange

    @staticmethod
    def _is_echo(binding: Binding, item: dict[str, Any]) -> bool:
        kind = item.get("type")
        if kind == "reasoning":
            return True
        if kind in CALL_TYPES:
            return str(item.get("call_id")) in binding.emitted_calls
        if kind == "message" and item.get("role") == "assistant":
            text, _ = _parts_text(item.get("content"))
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
    def _continue(binding: Binding, live: Any, outputs: list[dict[str, Any]], others: list[Any]) -> None:
        note = ""
        if others:
            note = "\n\n[The client added this while the tool ran]\n" + render_turn(others)
        answered = set()
        for n, out in enumerate(outputs):
            call_id = str(out.get("call_id"))
            text, _ = _parts_text(out.get("output"))
            if n == len(outputs) - 1:
                text += note
            live.submit_tool_output(binding.calls[call_id], text)
            answered.add(call_id)
        for call_id in [c for c in binding.calls if c not in answered]:
            try:
                live.submit_tool_output(
                    binding.calls[call_id], "The client returned no result for this call.", success=False
                )
            except BridgeError:
                pass
        binding.calls = {}


def responses_usage(usage: Mapping[str, Any] | None) -> dict[str, Any]:
    u = usage or {}
    inp = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
    out = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
    total = int(u.get("total_tokens") or (inp + out))
    return {
        "input_tokens": max(0, inp),
        "input_tokens_details": {
            "cached_tokens": max(0, int(u["cached_input_tokens"])) if u.get("cached_input_tokens") is not None else None
        },
        "output_tokens": max(0, out),
        "output_tokens_details": {"reasoning_tokens": max(0, int(u.get("reasoning_tokens") or 0))},
        "total_tokens": max(0, total),
    }
