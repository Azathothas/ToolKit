# SPDX-License-Identifier: 0BSD
"""Offline recovery for one ASB Attach turn, one JSON event per line.

    from dot_bridge.result_recovery import recover_result
    with open("attach.jsonl", encoding="utf-8") as stream:
        result = recover_result(stream, thread_id="thread-1", turn_id="turn-1")

Only completed results are successes. An incomplete stream may have salvageable
text. Supply both IDs for broadcast captures. As in Attach, untagged events are
assumed to belong to the selected turn.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from typing import Any

from . import wire
from .artifacts import FileScope
from .errors import BridgeError
from .media import MAX_PARTS, MediaBudget, MediaError, binary_part, decode_base64

_MESSAGES = ("agentMessage", "assistantMessage")
_ITEMS = ("itemCompleted", "item/completed")
_TURNS = ("turnCompleted", "turn/completed", "completed")
_DELTAS = ("itemAgentMessageDelta", "agentMessageDelta", "item/agentMessage/delta", "textDelta", "output_text_delta")


class GenerationError(BridgeError):
    def __init__(self):
        super().__init__(
            "Image generation failed or no verified inline image was available. "
            "Use an explicit client tool or a managed render.",
            code="image_generation_failed",
        )


class GeneratedImages:
    """Per-turn collector shared by Attach, ListTurns, ListItems and offline replay.

    Only an inline result from a completed protocol item can publish. Neither a
    saved path nor a prompt, failure detail or arbitrary assistant text is trusted.
    """

    def __init__(self, files: FileScope | None, emit: Callable[[dict], None] | None = None):
        self.files = files
        self.emit = emit
        self.images: list[dict] = []
        self._seen: set[tuple[str, str]] = set()
        self.pending: set[tuple[str, str]] = set()
        self._budget = MediaBudget()
        self.snapshot_has_items = False
        self._previous: dict[str, str] = {}
        fields = wire.table("asb.media_fields")
        self._names = (fields["generation"], fields["generation_call"], "image_generation_call")

    def reuse(self, previous: GeneratedImages):
        """Re-check opaque IDs on repeated recovery of this same session turn."""
        if self.files != previous.files:
            raise GenerationError()
        self._previous = previous._previous.copy()
        self._previous.update({row["id"]: row["artifact"]["id"] for row in previous.images})

    def item(self, item: object, turn_id: str | None, thread_id: str | None) -> None:
        if not isinstance(item, dict):
            return
        if item.get("type") in self._names:
            value = item
        else:
            name = next((k for k in self._names if k in item), None)
            if name is None:
                return
            value = item[name]
        if not isinstance(value, dict) or not turn_id:
            raise GenerationError()
        for source in (item, value):
            _check_scope(source, turn_id, thread_id)
        ident = value.get("id")
        if not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", ident):
            raise GenerationError()
        key = (turn_id, ident)
        if key in self._seen:
            return
        if value.get("failure") is not None or value.get("status") not in ("completed", "in_progress", "generating"):
            raise GenerationError()
        self.pending.add(key)
        if len(self.pending) + len(self._seen) > MAX_PARTS:
            raise GenerationError()
        if value.get("status") != "completed" or not value.get("result"):
            # A partial history may have a metadata-only item before the complete copy.
            return
        if self.files is None:
            raise GenerationError()
        try:
            part = binary_part(decode_base64(value["result"]))
            if part.kind != "image":
                raise GenerationError()
            self._budget.output.add(part)
            if ident in self._previous:
                artifact = self.files.get(self._previous[ident], purpose="generated")
                if artifact.sha256 != part.sha256:
                    raise GenerationError()
            else:
                artifact = self.files.put(part.data, part.mime, purpose="generated")
        except MediaError:
            raise GenerationError() from None
        self.pending.remove(key)
        self._seen.add(key)
        data = {"id": ident, "status": "completed", "artifact": artifact.metadata()}
        self.images.append(data)
        if self.emit:
            self.emit(data)

    def snapshot(self, turn: dict, turn_id: str | None, thread_id: str | None) -> None:
        items = turn.get("items")
        if isinstance(items, dict):
            items = items.get("values")
        self.snapshot_has_items = bool(items) and isinstance(items, list)
        if not self.snapshot_has_items:
            return
        for entry in items:
            if isinstance(entry, dict):
                _check_scope(entry, turn_id, thread_id)
                self.item(entry.get("item", entry), turn_id, thread_id)

    def finish(self):
        if self.pending:
            raise GenerationError()


def _check_scope(source: dict, turn_id: str | None, thread_id: str | None):
    for name, expected in (
        ("turnId", turn_id),
        ("turn_id", turn_id),
        ("threadId", thread_id),
        ("thread_id", thread_id),
    ):
        if source.get(name) and source[name] != expected:
            raise GenerationError()


def _message_text(item: object, *, direct: bool = False) -> str:
    if not isinstance(item, dict) or item.get("role", "assistant") != "assistant":
        return ""
    kind = item.get("type")
    if (
        kind is not None
        and kind not in _MESSAGES
        and not (kind in ("message", *_ITEMS) and item.get("role") == "assistant")
    ):
        return ""
    if "agentMessage" in item:
        return _message_text(item["agentMessage"], direct=True)
    if not (direct or kind in _MESSAGES or item.get("role") == "assistant"):
        return ""
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        return text
    content = item.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        part["text"]
        for part in content
        if isinstance(part, dict)
        and part.get("type") in (None, "text", "output_text")
        and isinstance(part.get("text"), str)
    )


def _extract_text_from_turn_items(turn: dict) -> str:
    items = turn.get("items")
    if isinstance(items, dict):
        items = items.get("values")
    if isinstance(items, list):
        for item in reversed(items):
            # ListItems wraps each ThreadItem as {"item": {...}} (measured 2026-12-14); turn payloads do not.
            if isinstance(item, dict) and isinstance(item.get("item"), dict):
                item = item["item"]
            text = _message_text(item)
            if text.strip():
                return text
    return ""


def recover_result(
    lines: Iterable[str | bytes],
    *,
    thread_id: str | None = None,
    turn_id: str | None = None,
    files: FileScope | None = None,
) -> dict[str, Any]:
    """Return status and final visible text, binding missing IDs on first use."""
    from .asb import _extract_event, _extract_event_scope, turn_status_class

    images = GeneratedImages(files)

    def result(status, text=""):
        out = {"status": status, "text": text}
        if images.images:
            out["images"] = images.images
        return out

    fragments: list[str] = []
    answer = ""
    status = "incomplete"
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        kind, body = _extract_event(event)
        thread, turn = _extract_event_scope(event, body)
        if (thread_id and thread and thread != thread_id) or (turn_id and turn and turn != turn_id):
            continue
        thread_id = thread_id or thread
        turn_id = turn_id or turn
        if kind in ("turnInterrupted", "turn/interrupted", "cancelled"):
            return result("cancelled")
        if (
            (event.get("error") and kind not in _TURNS)
            or kind in ("turnFailed", "turn/failed", "failed")
            or (kind == "notificationError" and body.get("willRetry") is not True)
        ):
            return result("failed")
        try:
            if kind in (*_ITEMS, "rawResponseItemCompleted"):
                images.item(body.get("item", body), turn_id, thread_id)
            elif kind in _TURNS:
                meta = body.get("turn", body)
                if isinstance(meta, dict):
                    images.snapshot(meta, turn_id, thread_id)
                    if turn_status_class(meta.get("status")) == "completed":
                        images.finish()
        except GenerationError as exc:
            return {**result("failed"), "code": exc.code}
        if kind in _DELTAS:
            # Generic text events can carry a non-visible content type.
            if body.get("type") not in (None, *_DELTAS, *_MESSAGES, "text", "output_text"):
                continue
            delta = body.get("delta", body.get("text"))
            if isinstance(delta, str) and body.get("role", "assistant") == "assistant":
                fragments.append(delta)
        elif kind in (*_MESSAGES, *_ITEMS):
            text = _message_text(body.get("item", body), direct=kind in _MESSAGES)
            if text.strip():
                # A completed message replaces its deltas and earlier messages.
                answer = text
                fragments.clear()
        elif kind in _TURNS:
            meta = body.get("turn", body)
            if not isinstance(meta, dict):
                continue
            state = turn_status_class(meta.get("status"))
            if state == "interrupted":
                return result("cancelled")
            if state == "failed" or meta.get("error") or body.get("error") or event.get("error"):
                return result("failed")
            # A terminal envelope can carry the latest visible snapshot even
            # when its outcome is unknown. Keep it pending explicit confirmation.
            text = _extract_text_from_turn_items(meta)
            if text:
                answer = text
                fragments.clear()
            if state != "completed":
                continue
            status = "completed"
            break
    pending = "".join(fragments)
    if pending.strip() and (status == "completed" or not answer):
        answer = pending
    return result(status, answer)
