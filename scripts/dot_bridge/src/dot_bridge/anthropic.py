# SPDX-License-Identifier: 0BSD
"""Anthropic Messages request conversion and one ordered encoder for JSON and SSE."""

from __future__ import annotations

import base64
import hmac
import json
import re
import secrets
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import media
from .errors import BridgeError, ValidationError
from .media import MediaBudget, MediaPart, normalize_parts, text_part

if TYPE_CHECKING:
    from .artifacts import FileScope
    from .provider_bridge import Out

Obj = dict[str, Any]
_PROCESS_KEY = secrets.token_bytes(32)
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_ID = re.compile(r"[a-zA-Z0-9_-]{1,256}")
_KEEP = {"type": "clear_thinking_20251015", "keep": "all"}


def error_response(status: int, message: str) -> Obj:
    kind = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        413: "request_too_large",
        429: "rate_limit_error",
        503: "overloaded_error",
        529: "overloaded_error",
    }.get(status, "api_error")
    return {"type": "error", "error": {"type": kind, "message": message}}


def _object(value: Any) -> Obj:
    if not isinstance(value, dict):
        raise ValidationError("Expected a Messages object.")
    return value


def _list(value: Any) -> list:
    if not isinstance(value, list):
        raise ValidationError("Expected a Messages array.")
    return value


def _string(value: Any, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or (pattern and not pattern.fullmatch(value)):
        raise ValidationError("Invalid Messages string or identifier.")
    try:
        value.encode()
    except UnicodeError:
        raise ValidationError("Invalid UTF-8 in Messages string.") from None
    return value


def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValidationError("Expected a boolean.")
    return value


def _json(value: Any) -> str:
    try:
        return _string(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    except (ValueError, TypeError, RecursionError):
        raise ValidationError("Invalid Messages JSON.") from None


def _blocks(content: Any) -> Iterator[Obj]:
    if isinstance(content, str):
        yield {"type": "text", "text": content}
    else:
        for block in _list(content):
            yield _object(block)


def _attachments(content):
    for block in _blocks(content):
        children = _blocks(block.get("content", "")) if block.get("type") == "tool_result" else (block,)
        for child in children:
            kind = child.get("type")
            if kind == "document" and _object(child.get("source")).get("type") == "content":
                yield from (p for p in _blocks(child["source"].get("content")) if p.get("type") == "image")
            elif kind in ("image", "document"):
                yield child


def _system(content: Any) -> str:
    parts = []
    for block in _blocks(content):
        if block.get("type") != "text":
            raise ValidationError("System instructions must contain only text.")
        parts.append(_string(block.get("text")))
    return "\n\n".join(parts)


def _tools(body: Obj) -> tuple[list[Obj], str | Obj, bool]:
    tools = []
    names = set()
    for raw in _list(body.get("tools", [])):
        tool = _object(raw)
        name = _string(tool.get("name"), _NAME)
        schema = _object(tool.get("input_schema"))
        if name in names or schema.get("type") != "object" or tool.get("type") not in (None, "custom"):
            raise ValidationError("Expected unique client functions with object input schemas.")
        names.add(name)
        tools.append(
            {
                "type": "function",
                "name": name,
                "description": _string(tool.get("description", "")),
                "parameters": schema,
            }
        )
    choice = _object(body.get("tool_choice", {"type": "auto"}))
    kind = choice.get("type")
    parallel = not _boolean(choice.get("disable_parallel_tool_use", False))
    if kind in ("auto", "none"):
        return tools, kind, parallel
    if kind == "any" and tools:
        return tools, "required", parallel
    if kind == "tool" and _string(choice.get("name"), _NAME) in names:
        return tools, {"type": "function", "name": choice["name"]}, parallel
    raise ValidationError("tool_choice must select an advertised client function.")


def _thinking(body: Obj) -> tuple[bool, str | None]:
    config = _object(body.get("output_config", {}))
    thinking = _object(body.get("thinking", {"type": "disabled"}))
    mode = thinking.get("type")
    if mode not in ("enabled", "adaptive", "disabled"):
        raise ValidationError("Invalid thinking.type. Use enabled, adaptive or disabled.")
    # Claude Code requests updates for streamed summaries. Keep signing and replay identical.
    if thinking.get("display") not in (None, "summarized", "updates", "omitted"):
        raise ValidationError("Invalid thinking.display. Use summarized, updates or omitted.")
    if "budget_tokens" in thinking:
        raise ValidationError("Exact thinking budgets are unavailable. Use adaptive thinking and output_config.effort.")
    if config.keys() - {"effort"} or thinking.keys() - {"type", "display"}:
        raise ValidationError("Unsupported output or thinking configuration.")
    effort = config.get("effort")
    if effort is not None:
        effort = _string(effort, re.compile(r"[a-z0-9_-]{1,32}"))
    elif mode == "enabled":
        effort = "high"
    # Adaptive without an explicit effort leaves selection to the catalog/default.
    return mode != "disabled" and thinking.get("display") != "omitted", effort


def _call_id(value: Any) -> str:
    wire = _string(value, _ID)
    if wire.startswith("toolu_db_"):
        try:
            decoded = base64.urlsafe_b64decode(wire[9:] + "===").decode("ascii")
        except ValueError:
            raise ValidationError("Invalid bridge tool ID.") from None
        if _tool_id(decoded) != wire:
            raise ValidationError("Noncanonical bridge tool ID.")
        return decoded
    return wire


def _tool_id(value: str) -> str:
    encoded = base64.urlsafe_b64encode(_string(value, _ID).encode()).decode().rstrip("=")
    return _string("toolu_db_" + encoded, _ID)


@dataclass(repr=False)
class MessagesRequest:
    body: Obj
    headers: dict[str, str]
    max_tokens: int
    stops: tuple[str, ...]
    thinking: bool
    _key: bytes
    _input_tokens: int = 0
    has_attachments: bool = False

    def signature(self, summary: str) -> str:
        return "db1_" + hmac.digest(self._key, summary.encode(), "sha256").hex()

    def count_tokens(self) -> Obj:
        return {"input_tokens": self._input_tokens, "estimated": True}


def _packed(item, key, parts):
    from .provider_bridge import _MediaItem

    if any(p.kind != "text" for p in parts):
        return _MediaItem(item, key, parts)
    kind = "output_text" if item.get("role") == "assistant" else "input_text"
    return {**item, key: [{"type": kind, "text": p.text} for p in parts]}


@dataclass
class _History:
    request: MessagesRequest
    files: FileScope | None
    budget: MediaBudget = field(default_factory=MediaBudget)
    pending: set[str] = field(default_factory=set)
    seen: dict[str, str] = field(default_factory=dict)
    media_tokens: int = 0

    def _parts(self, block: Obj, role: str, call_id: str | None = None) -> list[MediaPart]:
        kind = block.get("type")
        part_role = "tool" if call_id else role
        if kind == "text":
            return [text_part(_string(block.get("text")), role=part_role, call_id=call_id)]
        if role != "user" or kind not in ("image", "document"):
            raise ValidationError("Unsupported message content or tool result.")
        # File and content documents may expand to plain text, also inside tool results.
        self.request.has_attachments = True
        source = _object(block.get("source"))
        if source.get("type") not in ("base64", "file", "url", "text", "content"):
            raise ValidationError("Unsupported image or document source.")
        if kind == "document" and source["type"] == "content":
            parts = []
            for part in _blocks(source.get("content")):
                if part.get("type") not in ("image", "text"):
                    raise ValidationError("Expected text or images in a content document.")
                parts.extend(self._parts(part, role, call_id))
            return parts
        media = normalize_parts(block, role=part_role, call_id=call_id, budget=self.budget, files=self.files)
        if not media or (kind == "image" and any(p.kind != "image" for p in media)):
            raise ValidationError("Invalid image or document.")
        self.media_tokens += sum(1600 for p in media if p.kind != "text")
        return media

    def _result(self, block: Obj) -> Obj:
        cid = _call_id(block.get("tool_use_id"))
        if block["tool_use_id"] not in self.pending:
            raise ValidationError("Orphan tool_result.")
        self.pending.remove(block["tool_use_id"])
        content = block.get("content", "")
        output = (
            _string(content)
            if isinstance(content, str)
            else [part for child in _blocks(content) for part in self._parts(child, "user", cid)]
        )
        item = {
            "type": "function_call_output",
            "call_id": cid,
            "output": output,
            "is_error": _boolean(block.get("is_error", False)),
        }
        return item if isinstance(output, str) else _packed(item, "output", output)

    def convert(self, messages: list, max_history_bytes: int = media.DEFAULT_HISTORY_BYTES) -> list[Obj]:
        from .documents import image_cache_scope
        from .provider_bridge import LATER_RESULT, _RequestPictures

        pictures = _RequestPictures(image_cache_scope.get())
        for raw in messages:
            if _object(raw).get("role") == "user":
                count = sum(1 for _ in _attachments(raw.get("content")))
                media.check_limit("Source media count", count, media.MAX_PARTS)
        items = []
        history_bytes = 0
        for position, raw in enumerate(messages, 1):
            # As in parse_request: the limits hold for one message. The thread of the worker has the earlier ones.
            first_item = len(items)
            self.budget = MediaBudget(request_message=position)
            message = _object(raw)
            role = message.get("role")
            # Claude Code can append a text system reminder after a user message.
            # Keep the same authority and validation as top-level system text.
            if role == "system" and items and not self.pending:
                extra = _system(message.get("content"))
                body = self.request.body
                body["instructions"] = "\n\n".join(filter(None, (body["instructions"], extra)))
                continue
            if role not in ("user", "assistant") or (self.pending and role != "user"):
                raise ValidationError("Expected user or assistant and immediate tool results.")
            parts = []
            for block in _blocks(message.get("content")):
                kind = block.get("type")
                if role == "assistant" and kind == "thinking":
                    summary = _string(block.get("thinking"))
                    signature = _string(block.get("signature"))
                    if not signature.isascii() or not hmac.compare_digest(self.request.signature(summary), signature):
                        raise ValidationError("Invalid bridge thinking signature.")
                    # Authenticated display data has no instruction or transcript authority.
                    continue
                if role == "user" and kind == "tool_result":
                    wire_id = block.get("tool_use_id")
                    cid = _call_id(wire_id)
                    if self.seen.get(cid) == wire_id and wire_id not in self.pending:
                        # A background tool has already answered. Keep its update in message order.
                        failed = _boolean(block.get("is_error", False))
                        label = "tool error" if failed else "tool output"
                        parts.append(text_part(f"[Later {label} for call {cid}]"))
                        for child in _blocks(block.get("content", "")):
                            parts.extend(self._parts(child, "user"))
                        # The bridge refuses the update if the call still waits and its answer has the other status.
                        mark = {LATER_RESULT: {"call_id": cid, "is_error": failed}}
                        items.append(_packed({"type": "message", "role": "user", **mark}, "content", parts))
                        parts = []
                        continue
                    if parts:
                        raise ValidationError("tool_result must precede other user content.")
                    items.append(self._result(block))
                elif role == "assistant" and kind == "tool_use":
                    if parts:
                        items.append(_packed({"type": "message", "role": role}, "content", parts))
                        parts = []
                    cid = _call_id(block.get("id"))
                    if cid in self.seen:
                        raise ValidationError("Duplicate tool_use ID.")
                    self.pending.add(block["id"])
                    self.seen[cid] = block["id"]
                    items.append(
                        {
                            "type": "function_call",
                            "name": _string(block.get("name"), _NAME),
                            "call_id": cid,
                            "arguments": _json(_object(block.get("input"))),
                        }
                    )
                else:
                    parts.extend(self._parts(block, role))
            history_bytes = self.budget.charge_history(history_bytes, max_history_bytes)
            if role == "user" and self.pending:
                raise ValidationError("Missing tool_result for a pending tool_use.")
            if parts:
                items.append(_packed({"type": "message", "role": role}, "content", parts))
            for item in items[first_item:]:
                pictures.add(item, self.budget)
        pictures.flush()
        return items


def _estimate_input(body: Obj, media_tokens: int) -> int:
    # Exclude inline bytes. Charge rendered pages like images, and count tool schemas/arguments once.
    size = len(body["instructions"]) + len(_json(body["tools"]))
    for item in body["input"]:
        parts = item.get("content", item.get("output", []))
        size += 12 + len(item.get("arguments", "")) + len(item.get("name", ""))
        size += len(parts) if isinstance(parts, str) else sum(len(p.get("text", "")) for p in parts)
    return media_tokens + (size + 3) // 4


def parse_messages(
    body: Obj,
    headers: Any,
    *,
    principal_id: str,
    count_only: bool = False,
    signing_key: bytes | None = None,
    files: FileScope | None = None,
    cache_scope: Any = None,
    max_history_bytes: int = media.DEFAULT_HISTORY_BYTES,
) -> MessagesRequest:
    """Convert after gateway authentication. Leave explicit profile aliases and effort for catalog validation."""
    _object(body)
    hdr = {k.lower(): v for k, v in headers.items() if k.lower() not in ("x-api-key", "authorization", "cookie")}
    if hdr.get("anthropic-version") not in ("2023-06-01", "2026-10-21"):
        raise ValidationError("Expected anthropic-version 2023-06-01 or 2026-10-21.")
    session = hdr.get("x-claude-code-session-id")
    if session is not None:
        hdr["thread-id"] = _string(session, _ID)
    edits = _object(body.get("context_management", {}))
    if edits.keys() - {"edits"} or any(e != _KEEP for e in _list(edits.get("edits", []))):
        raise ValidationError("Only keep-all thinking edits are supported.")
    maximum = body.get("max_tokens", 1 if count_only else None)
    if type(maximum) is not int or maximum <= 0:
        raise ValidationError("max_tokens must be a positive integer.")
    stops = _list(body.get("stop_sequences", []))
    if len(stops) > 32 or any(not _string(s) or len(s) > 1024 for s in stops):
        raise ValidationError("Expected at most 32 nonempty stop sequences of up to 1024 characters.")
    model = _string(body.get("model"))
    if not model.strip() or model.strip() != model:
        raise ValidationError("Specify a model or configured alias.")
    thinking, effort = _thinking(body)
    tools, choice, parallel = _tools(body)
    converted = {
        "model": model,
        "instructions": _system(body.get("system", "")),
        "tools": tools,
        "tool_choice": choice,
        "parallel_tool_calls": parallel,
        "stream": _boolean(body.get("stream", False)),
        "max_output_tokens": maximum,
    }
    if effort:
        converted["reasoning"] = {"effort": effort}
    if body.get("service_tier") not in (None, "auto", "standard_only"):
        raise ValidationError("Unsupported service tier.")
    scope = _json(["dot-bridge/messages/v1", principal_id, hdr.get("thread-id"), model]).encode()
    key = hmac.digest(signing_key if signing_key is not None else _PROCESS_KEY, scope, "sha256")
    request = MessagesRequest(converted, hdr, maximum, tuple(stops), thinking, key)
    from .documents import image_cache_scope

    history = _History(request, files)
    token = image_cache_scope.set(cache_scope)
    try:
        converted["input"] = history.convert(_list(body.get("messages")), max_history_bytes)
    finally:
        image_cache_scope.reset(token)
    if not converted["input"] or history.pending:
        raise ValidationError("Expected messages with all tool results.")
    request._input_tokens = _estimate_input(converted, history.media_tokens)
    return request


def _unique(pairs: list[tuple[str, Any]]) -> Obj:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _tool_block(item: Obj) -> Obj:
    if item.get("type", "function_call") != "function_call":
        raise ValidationError("Unexpected tool type.")
    args = item.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            raise ValidationError("Invalid function arguments.") from None
    return {
        "type": "tool_use",
        "id": _tool_id(item.get("call_id")),
        "name": _string(item.get("name"), _NAME),
        "input": _object(args),
    }


def _usage(usage: Obj, estimated_input: int, estimated_output: int) -> Obj:
    total = usage.get("input_tokens", usage.get("prompt_tokens"))
    output = usage.get("output_tokens", usage.get("completion_tokens"))
    cache = usage.get("cached_input_tokens")
    if cache is None and isinstance(usage.get("input_tokens_details"), dict):
        cache = usage["input_tokens_details"].get("cached_tokens")
    result = {"estimated": True} if usage.get("estimated_tokens") or usage.get("estimated") else {}
    if type(total) is not int or total < 0:
        total = estimated_input
        result["estimated"] = True
    if type(output) is not int or output < 0:
        output = estimated_output
        result["estimated"] = True
    if type(cache) is int and 0 <= cache <= total:
        result["cache_read_input_tokens"] = cache
        total -= cache
    writes = usage.get("cache_write_tokens")
    if type(writes) is int and 0 <= writes <= total:
        result["cache_creation_input_tokens"] = writes
        total -= writes
    return {**result, "input_tokens": total, "output_tokens": output}


def _file_reference(item: Obj) -> str:
    # The files route rechecks principal and account. Never echo a returned path, URL or result blob.
    artifact = item.get("artifact") or {}
    fid = item.get("file_id") or _object(artifact).get("id")
    if not isinstance(fid, str) or not re.fullmatch(r"file-[A-Za-z0-9_-]{32}", fid):
        raise ValidationError("Invalid generated file handle.")
    return f"[Generated file](/v1/files/{fid}/content)"


class MessagesEncoder:
    """Fold Exchange events once. The buffered response and stream share every acceptance decision."""

    def __init__(self, request: MessagesRequest, response_id: str, *, reasoning: bool = True):
        self.request = request
        self.thinking = request.thinking and reasoning
        self.message = {
            "type": "message",
            "id": "msg_" + response_id.removeprefix("msg_"),
            "role": "assistant",
            "model": request.body["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": _usage({}, request.count_tokens()["input_tokens"], 0),
        }
        self.error: Obj | None = None
        self.error_code: str | None = None
        self.cancel = False
        self.usage: Obj = {}
        self._calls: list[Obj] = []
        self._open: tuple[str, str] | None = None
        self._chunks: list[str] = []
        self._tail = ""
        self._hold = max(map(len, request.stops), default=1) - 1
        self._segments: deque[tuple[str, int]] = deque()
        self._remaining = request.max_tokens
        self._account_bound = False
        self._finished = False

    @property
    def output_items(self) -> list[Obj] | None:
        """Pool replay proof must hash exactly what the client will send back on the next turn."""
        if not self._finished or self._account_bound:
            return None
        return _History(self.request, None).convert([self.message])

    def _start(self, block: Obj) -> Obj:
        return {"type": "content_block_start", "index": len(self.message["content"]), "content_block": block}

    def _delta(self, kind: str, **fields: str) -> Obj:
        return {
            "type": "content_block_delta",
            "index": len(self.message["content"]),
            "delta": {"type": kind + "_delta", **fields},
        }

    def _stop(self, block: Obj) -> Obj:
        self.message["content"].append(block)
        return {"type": "content_block_stop", "index": len(self.message["content"]) - 1}

    def _close(self) -> Iterator[Obj]:
        if self._open is None:
            return
        kind, _ = self._open
        value = "".join(self._chunks)
        block = {"type": kind, kind: value}
        if kind == "thinking":
            block["signature"] = self.request.signature(value)
            yield self._delta("signature", signature=block["signature"])
        yield self._stop(block)
        self._chunks.clear()
        self._open = None

    def _write(self, kind: str, key: str, value: str) -> Iterator[Obj]:
        # ASB exposes no incremental tokenizer. One UTF-8 byte per unit bounds byte-pair token
        # counts without splitting Unicode, changing the context window or slicing tool JSON.
        data = _string(value).encode()
        if len(data) > self._remaining:
            self.message.update(stop_reason="max_tokens", stop_sequence=None)
            value = data[: self._remaining].decode(errors="ignore")
            self.cancel = True
        self._remaining -= len(value.encode())
        if not value:
            return
        if self._open != (kind, key):
            yield from self._close()
            self._open = (kind, key)
            initial = {"type": kind, kind: ""}
            if kind == "thinking":
                initial["signature"] = ""
            yield self._start(initial)
        self._chunks.append(value)
        yield self._delta(kind, **{kind: value})

    def _text(self, text: str, key: str, *, flush: bool = False) -> Iterator[Obj]:
        if not self.request.stops:
            yield from self._write("text", key, text)
            return
        data = self._tail + text
        if text:
            self._segments.append((key, len(text)))
        # Choose the first completed match, even if multiple stops overlap in one large delta.
        matches = ((i + len(s), i, s) for s in self.request.stops if (i := data.find(s)) >= 0)
        hit = min(matches, default=None)
        if hit:
            _, end, stop = hit
            self.message.update(stop_reason="stop_sequence", stop_sequence=stop)
            self.cancel = True
            self._tail = ""
        else:
            end = len(data) if flush else max(0, len(data) - self._hold)
            self._tail = data[end:]
        # A withheld stop prefix may span several distinct text blocks. Release each
        # fragment under its original key, preserving the worker's block boundaries.
        pos = 0
        while pos < end:
            original, length = self._segments.popleft()
            take = min(end - pos, length)
            if take < length:
                self._segments.appendleft((original, length - take))
            yield from self._write("text", original, data[pos : pos + take])
            if self.cancel and self.message["stop_reason"] == "max_tokens":
                break
            pos += take

    def _emit_calls(self) -> Iterator[Obj]:
        choice = self.request.body["tool_choice"]
        offered = {t["name"] for t in self.request.body["tools"]}
        if isinstance(choice, dict):
            offered &= {choice["name"]}
        if not self._calls and choice not in ("none", "auto") and self.message["stop_reason"] is None:
            raise ValidationError("Missing required tool call.")
        if not self._calls:
            return
        # Validate the entire pause before exposing even the first executable call.
        calls = [_tool_block(item) for item in self._calls]
        if (
            choice == "none"
            or any(call["name"] not in offered for call in calls)
            or len({call["id"] for call in calls}) != len(calls)
            or (len(calls) > 1 and not self.request.body["parallel_tool_calls"])
        ):
            raise ValidationError("Worker violated client tool choice.")
        args = [_json(call["input"]) for call in calls]
        cost = sum(len(arg.encode()) for arg in args)
        if cost > self._remaining:
            self.cancel = True
            self.message["stop_reason"] = "max_tokens"
            return
        self._remaining -= cost
        for block, arg in zip(calls, args, strict=True):
            yield self._start({**block, "input": {}})
            yield self._delta("input_json", partial_json=arg)
            yield self._stop(block)
        self.message["stop_reason"] = "tool_use"

    def _fail(self, code: str | None) -> Obj:
        self.error_code = code or "worker_failed"
        if code in ("dot_worker_limit", "pool_limited", "rate_limit_exceeded", "busy", "usage_limit_exceeded"):
            status = 429
        elif code in ("pool_unavailable", "overloaded"):
            status = 529
        else:
            status = 500
        self.error = error_response(status, "The worker could not complete this message.")
        return self.error

    def events(self, outputs: Iterable[Out]) -> Iterator[Obj]:
        yield {"type": "message_start", "message": {**self.message, "content": []}}
        try:
            yield from self._consume(outputs)
        except BridgeError as exc:
            if exc.reason == "gateway_closing":
                # The turn is well and goes on without this gateway: no cancel.
                raise
            self.cancel = True
            yield self._fail("worker_failed" if isinstance(exc, ValidationError) else exc.code)

    def _consume(self, outputs: Iterable[Out]) -> Iterator[Obj]:
        text_key = ""
        for out in outputs:
            if out.kind in ("keepalive", "progress"):
                yield {"type": "ping"}
                continue
            if out.kind == "reasoning" and not self.thinking:
                continue
            if out.kind == "end":
                self.usage = dict(out.usage or {})
                if out.status == "tool_pause" and not self._calls:
                    raise ValidationError("A tool pause requires a call.")
                if out.status in ("max_tokens", "truncated") or (
                    out.status == "incomplete" and out.code in ("max_tokens", "max_output_tokens")
                ):
                    self.message["stop_reason"] = "max_tokens"
                elif out.status not in ("completed", "tool_pause"):
                    yield self._fail(out.code)
                    return
                break
            if self._calls and out.kind != "tool_call":
                raise ValidationError("Expected a terminal tool pause.")
            if out.kind == "text":
                text_key = out.key
                yield from self._text(out.text, text_key)
            else:
                yield from self._text("", text_key, flush=True)
                if self.cancel:
                    break
                if out.kind == "reasoning":
                    yield from self._write("thinking", out.key, out.text)
                elif out.kind == "tool_call":
                    self._calls.append(_object(out.item))
                elif out.kind in ("artifact", "image_generation", "image_generation_call"):
                    ref = _file_reference(_object(out.item))
                    self._account_bound = True
                    if len(ref.encode()) > self._remaining:
                        self.message["stop_reason"] = "max_tokens"
                        self.cancel = True
                    else:
                        yield from self._write("text", out.key, ref)
                else:
                    raise ValidationError("Unsupported exchange event.")
            if self.cancel:
                break
        else:
            self.cancel = True
            yield self._fail("stream_lost")
            return
        if not self.cancel:
            yield from self._text("", text_key, flush=True)
        yield from self._close()
        if self.message["stop_reason"] is None:
            yield from self._emit_calls()
        elif self._calls:
            self.cancel = True
        stop = {
            "stop_reason": self.message["stop_reason"] or "end_turn",
            "stop_sequence": self.message["stop_sequence"],
        }
        estimate = (self.request.max_tokens - self._remaining + 3) // 4
        usage = _usage(self.usage, self.request.count_tokens()["input_tokens"], estimate)
        self.message.update(stop, usage=usage)
        yield {"type": "message_delta", "delta": stop, "usage": usage}
        self._finished = True
        yield {"type": "message_stop"}
