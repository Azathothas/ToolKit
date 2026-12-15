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

import json
from collections.abc import Iterable

_MESSAGES = ("agentMessage", "assistantMessage")
_ITEMS = ("itemCompleted", "item/completed")
_TURNS = ("turnCompleted", "turn/completed", "completed")
_DELTAS = ("itemAgentMessageDelta", "agentMessageDelta", "item/agentMessage/delta", "textDelta", "output_text_delta")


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
    lines: Iterable[str | bytes], *, thread_id: str | None = None, turn_id: str | None = None
) -> dict[str, str]:
    """Return status and final visible text, binding missing IDs on first use."""
    from .asb import _extract_event, _extract_event_scope, turn_status_class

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
            return {"status": "cancelled", "text": ""}
        if (
            (event.get("error") and kind not in _TURNS)
            or kind in ("turnFailed", "turn/failed", "failed")
            or (kind == "notificationError" and body.get("willRetry") is not True)
        ):
            return {"status": "failed", "text": ""}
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
                return {"status": "cancelled", "text": ""}
            if state == "failed" or meta.get("error") or body.get("error") or event.get("error"):
                return {"status": "failed", "text": ""}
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
    return {"status": status, "text": answer}
