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

import hashlib
import json
import re
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

from . import wire
from .artifacts import FileScope
from .errors import BridgeError
from .media import MAX_PARTS, MediaBudget, MediaError, MediaPart, binary_part, decode_base64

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


class MessageLog:
    """Completed messages on Attach. Only unkeyed drafts can replace each other."""

    def __init__(self):
        self.seen: set[str] = set()
        self.prefix = ""
        self.draft = ""

    @property
    def text(self) -> str:
        return self.prefix + self.draft

    def boundary(self):
        self.prefix = self.text
        self.draft = ""

    def accept(self, ident: str | None, text: str) -> bool:
        if ident:
            if ident in self.seen:
                return False
            self.seen.add(ident)
            self.prefix = self.text + text
            self.draft = ""
        elif self.draft == text:
            return False
        else:
            self.draft = text
        return True


class VisibleItem(NamedTuple):
    ident: str | None
    text: str = ""
    image: tuple[str, str] | None = None


def _corroborate(summary, history):
    """The earliest and latest ordered matches must agree when IDs are missing."""

    def matches(row, item):
        if row.image or item.image:
            return row == item
        if not row.ident or not item.ident:
            return row.text == item.text
        return row.ident == item.ident and (
            row.text == item.text or (row is summary[-1] and row.text and item.text.startswith(row.text))
        )

    def positions(rows, indices):
        remaining = iter(indices)
        for row in rows:
            index = next((i for i in remaining if matches(row, history[i])), None)
            if index is None:
                raise BridgeError("Incomplete item history.", code="stream_lost")
            yield index

    indices = range(len(history))
    if list(positions(summary, indices)) != list(positions(reversed(summary), reversed(indices)))[::-1]:
        raise BridgeError("Ambiguous item history.", code="stream_lost")


def partial_view(turn):
    """TurnItemsView is a oneof. Some decoders emit the enum number instead of its name."""
    items = turn.get("items")
    if isinstance(items, dict) and any(k in items and items[k] != "" for k in ("nextCursor", "next_cursor")):
        return True
    view = turn.get("itemsView", turn.get("items_view"))
    if isinstance(view, dict):
        if any(view.get(key) for key in ("string", "string2", "string_2")):
            return True
        return any(str(v).upper().endswith(("SUMMARY", "NOT_LOADED")) for v in view.values())
    return str(view).upper().endswith(("SUMMARY", "NOT_LOADED"))


def generation_names():
    fields = wire.table("asb.media_fields")
    return (fields["generation"], fields["generation_call"], "image_generation_call")


class GeneratedImages:
    """Per-turn collector shared by Attach, ListTurns, ListItems and offline replay.

    Only an inline result from a completed protocol item can publish. Neither a
    saved path nor a prompt, failure detail or arbitrary assistant text is trusted.
    """

    def __init__(self, files: FileScope | None, emit: Callable[[dict], None] | None = None):
        self.files = files
        self.emit = emit
        self.images: list[dict] = []
        self._digests: dict[tuple[str, str], str] = {}
        self._staged: dict[tuple[str, str], MediaPart] = {}
        self.pending: set[tuple[str, str]] = set()
        self._budget = MediaBudget()
        self.history: list[VisibleItem] = []
        self.incomplete = False
        self.history_verified = False
        self._previous: dict[str, str] = {}
        self._names = generation_names()

    def reuse(self, previous: GeneratedImages):
        """Re-check opaque IDs on repeated recovery of this same session turn."""
        if self.files != previous.files:
            raise GenerationError()
        self._previous = previous._previous.copy()
        self._previous.update({row["id"]: row["artifact"]["id"] for row in previous.images})

    def item(
        self, item: object, turn_id: str | None, thread_id: str | None, *, defer=False, envelope: dict | None = None
    ) -> tuple[str, str] | None:
        if not isinstance(item, dict):
            return
        for name in _MESSAGES:
            if isinstance(item.get(name), dict):
                _check_scope(item[name], turn_id, thread_id)
        if any(name in item for name in _MESSAGES) or item.get("type") in _MESSAGES or item.get("role") == "assistant":
            _check_scope(item, turn_id, thread_id)
        variants = [item[name] for name in self._names if name in item]
        if item.get("type") in self._names:
            variants.append(item)
        if not variants:
            return None
        if len(variants) != 1:
            raise GenerationError()
        value = variants[0]
        if not isinstance(value, dict) or not turn_id:
            raise GenerationError()
        for source in (item, value):
            _check_scope(source, turn_id, thread_id, generation=True)
        ident = value.get("id")
        if not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", ident):
            raise GenerationError()
        key = (turn_id, ident)
        status = value.get("status")
        if status not in ("completed", "in_progress", "generating") or any(
            source.get("failure") is not None
            or source.get("error") is not None
            or source.get("status") not in (None, status)
            for source in (envelope or {}, item, value)
        ):
            raise GenerationError()
        if key not in self._digests:
            self.pending.add(key)
        if len(self.pending) + len(self._digests) > MAX_PARTS:
            raise GenerationError()
        if status != "completed" or value.get("result") in (None, ""):
            # Progress and metadata-only copies can precede or replay a complete item.
            return key
        if self.files is None:
            raise GenerationError()
        try:
            data = decode_base64(value["result"])
            if key in self._digests:
                # Only validated image bytes enter this map. Recheck every wire
                # copy but avoid another media inspection for an exact replay.
                if hashlib.sha256(data).hexdigest() != self._digests[key]:
                    raise GenerationError()
                return key
            part = binary_part(data)
            if part.kind != "image":
                raise GenerationError()
            self._budget.output.add(part)
            if ident in self._previous:
                artifact = self.files.get(self._previous[ident], purpose="generated")
                if artifact.sha256 != part.sha256:
                    raise GenerationError()
        except MediaError:
            raise GenerationError() from None
        self.pending.remove(key)
        self._digests[key] = part.sha256
        self._staged[key] = part
        if self.emit and not defer:
            self._publish(key)
        return key

    def _publish(self, key: tuple[str, str]) -> None:
        part = self._staged.pop(key, None)
        if part is None:
            return
        assert self.files is not None
        ident = key[1]
        try:
            if ident in self._previous:
                artifact = self.files.get(self._previous[ident], purpose="generated")
            else:
                artifact = self.files.put(part.data, part.mime, purpose="generated")
        except MediaError:
            raise GenerationError() from None
        data = {"id": ident, "status": "completed", "artifact": artifact.metadata()}
        self.images.append(data)
        if self.emit:
            self.emit(data)

    def snapshot(self, turn: dict, turn_id: str | None, thread_id: str | None) -> None:
        """Validate the entire history before any recovered item is delivered."""
        _check_scope(turn, turn_id, thread_id)
        items = turn.get("items")
        if isinstance(items, dict):
            _check_scope(items, turn_id, thread_id)
        history = _visible_items(turn, self, turn_id, thread_id)
        self.history_verified = False
        if self.incomplete:
            _corroborate(self.history, history)
        self.incomplete = partial_view(turn)
        # A second lookup can supply just the bytes for a metadata-only image.
        if history and (not self.history or any(row.text for row in history)):
            self.history = history

    @property
    def text(self) -> str:
        return "".join(row.text for row in self.history)

    def publish(self, emit_text: Callable[[str, str | None], None] | None = None):
        for row in self.history:
            if row.image:
                self._publish(row.image)
            elif emit_text:
                emit_text(row.text, row.ident)
        for key in list(self._staged):
            self._publish(key)

    def finish(self, emit_text: Callable[[str, str | None], None] | None = None):
        if self.incomplete:
            raise BridgeError("Incomplete item history.", code="stream_lost")
        if self.pending:
            raise GenerationError()
        self.publish(emit_text)


def _check_scope(source: dict, turn_id: str | None, thread_id: str | None, *, generation=False):
    for name, expected in (
        ("turnId", turn_id),
        ("turn_id", turn_id),
        ("threadId", thread_id),
        ("thread_id", thread_id),
    ):
        if source.get(name) not in (None, "", expected):
            if generation:
                raise GenerationError()
            raise BridgeError("Unverified item scope.", code="stream_lost")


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
    for name in _MESSAGES:
        if name in item:
            return _message_text(item[name], direct=True)
    if not (direct or kind in _MESSAGES or item.get("role") == "assistant"):
        return ""
    phase = item.get("phase")
    if isinstance(phase, dict):
        phase = phase.get("string")
    if phase in ("commentary", "MESSAGE_PHASE_STRING_COMMENTARY"):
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


def _message_id(item: dict, envelope: dict) -> str | None:
    for source in (item.get("agentMessage"), item.get("assistantMessage"), item, envelope):
        if isinstance(source, dict):
            ident = source.get("id") or source.get("itemId") or source.get("item_id")
            if isinstance(ident, str) and ident:
                return ident
    return None


def _visible_items(turn: dict, images=None, turn_id=None, thread_id=None) -> list[VisibleItem]:
    items = turn.get("items")
    if isinstance(items, dict):
        items = items.get("values")
    if not isinstance(items, list):
        return []
    visible: list[VisibleItem] = []
    seen: dict[str, str] = {}
    seen_images = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        item = entry.get("item", entry)
        if not isinstance(item, dict):
            continue
        if images is not None:
            _check_scope(entry, turn_id, thread_id)
            key = images.item(item, turn_id, thread_id, defer=True, envelope=entry)
            if key:
                if key not in seen_images:
                    visible.append(VisibleItem(key[1], image=key))
                    seen_images.add(key)
                continue
        text = _message_text(item)
        if not text.strip():
            continue
        ident = _message_id(item, entry)
        if ident:
            if ident in seen:
                if seen[ident] != text:
                    raise BridgeError("Conflicting message history.", code="stream_lost")
                continue
            seen[ident] = text
        elif visible and not visible[-1].ident and item.get("role") == "assistant" and not item.get("type"):
            # A legacy role-only snapshot replaces an anonymous provisional message.
            visible.pop()
        visible.append(VisibleItem(ident, text))
    return visible


def _extract_text_from_turn_items(turn: dict) -> str:
    return "".join(row.text for row in _visible_items(turn))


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
    messages = MessageLog()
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
                if images.item(body.get("item", body), turn_id, thread_id, envelope=body):
                    messages.boundary()
            elif kind in _TURNS:
                meta = body.get("turn", body)
                if isinstance(meta, dict):
                    images.snapshot(meta, turn_id, thread_id)
                    if turn_status_class(meta.get("status")) == "completed" and not (
                        meta.get("error") or body.get("error") or event.get("error")
                    ):
                        images.finish()
        except BridgeError as exc:
            return {"status": "failed", "text": "", "code": exc.code}
        if kind in _DELTAS:
            # Generic text events can carry a non-visible content type.
            if _message_id(body, body) in messages.seen:
                continue
            if body.get("type") not in (None, *_DELTAS, *_MESSAGES, "text", "output_text"):
                continue
            delta = body.get("delta", body.get("text"))
            if isinstance(delta, str) and body.get("role", "assistant") == "assistant":
                fragments.append(delta)
        elif kind in (*_MESSAGES, *_ITEMS):
            text = _message_text(body.get("item", body), direct=kind in _MESSAGES)
            if text.strip():
                ident = _message_id(body.get("item", body), body)
                messages.accept(ident, text)
                answer = messages.text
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
            text = images.text
            if text:
                answer = text
                fragments.clear()
            if state != "completed":
                continue
            status = "completed"
            break
    pending = "".join(fragments)
    if pending.strip() and (status == "completed" or not answer):
        answer = messages.prefix + pending
    if status == "incomplete":
        try:
            images.publish()
        except GenerationError as exc:
            return {"status": "failed", "text": "", "code": exc.code}
    return result(status, answer)
