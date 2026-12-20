# SPDX-License-Identifier: 0BSD
"""Message normalization across all three ChatGPT Dots room message shapes.

Handles:
1. role="user": content={text, attachments, elicitation?, email?}
2. role="assistant": raw_messages[] + top-level attachments[] (plus content fallback)
3. role="system": filters out content.type=="message_error", renders text/preview

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

from typing import Any


def visible_messages(page: dict[str, Any]) -> list[dict[str, Any]]:
    """Return non-deleted messages from a room messages response page."""
    items = page.get("items")
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for msg in items:
        if not isinstance(msg, dict):
            continue
        if msg.get("deleted_at"):
            continue
        if is_message_error(msg):
            continue
        out.append(msg)
    return out


# read_all_after marks a message whose copies in one read disagree on their typed notice (room_outcome).
NOTICE_COPIES = "_dot_bridge_notice_copies"
# ... and keeps every tied copy (same ID, same edit stamp) whose notice or references differ, so that
# room_outcome judges the linkage of each copy rather than only the first.
TIED_COPIES = "_dot_bridge_tied_copies"
_DAILY = "orbit_daily_limit"


def notice_code(message: dict[str, Any]) -> str | None:
    """The typed server notice of one message object: the single rule for REST rows and WebSocket messages.

    The daily refusal counts only in message_metadata; other codes may also sit at the top level.
    """
    meta = message.get("message_metadata") if isinstance(message.get("message_metadata"), dict) else {}
    typed = _clean(meta.get("server_notice"))
    if typed is not None:
        return typed
    # A top-level code counts only when the metadata names none, and never as the daily refusal.
    loose = _clean(message.get("server_notice"))
    return None if loose == _DAILY else loose


def _clean(code: Any) -> str | None:
    # Whitespace is stripped before any comparison; a blank or non-string value is absent.
    return code.strip() if isinstance(code, str) and code.strip() else None


def is_message_error(message: dict[str, Any]) -> bool:
    """Return True for system message_error records that should be filtered out."""
    if message.get("role") != "system":
        return False
    content = message.get("content")
    return isinstance(content, dict) and content.get("type") == "message_error"


def _extract_raw_message_text(raw_messages: list[Any]) -> str:
    chunks: list[str] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        author = item.get("author")
        author_role = author.get("role") if isinstance(author, dict) else item.get("role")
        # Skip tool and system trace entries inside assistant raw_messages.
        if author_role in ("tool", "system"):
            continue
        content = item.get("content")
        if isinstance(content, str) and content.strip():
            chunks.append(content.strip())
            continue
        if not isinstance(content, dict):
            continue
        content_type = content.get("content_type")
        if content_type in ("thoughts", "reasoning_recap", "code"):
            continue
        text_val = content.get("text")
        if isinstance(text_val, str) and text_val.strip():
            chunks.append(text_val.strip())
            continue
        parts = content.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, str) and part.strip():
                    chunks.append(part.strip())
                elif isinstance(part, dict):
                    part_text = part.get("text") or part.get("content")
                    if isinstance(part_text, str) and part_text.strip():
                        chunks.append(part_text.strip())
    return "\n\n".join(chunks)


def _normalize_attachments(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content") if isinstance(message.get("content"), dict) else {}
    combined: list[Any] = []
    top_att = message.get("attachments")
    if isinstance(top_att, list):
        combined.extend(top_att)
    content_att = content.get("attachments")
    if isinstance(content_att, list):
        combined.extend(content_att)

    seen_ids: set[tuple[str | None, str | None, str | None]] = set()
    normalized: list[dict[str, Any]] = []
    for att in combined:
        if not isinstance(att, dict):
            continue
        att_type = att.get("type") or att.get("kind") or "unknown"
        att_id = att.get("id") or att.get("attachment_id") or att.get("file_id") or att.get("thread_id")
        key = (str(att_type), str(att_id) if att_id is not None else None, str(att.get("name") or ""))
        if key in seen_ids:
            continue
        seen_ids.add(key)
        entry: dict[str, Any] = {"type": att_type}
        for field in (
            "id",
            "attachment_id",
            "file_id",
            "thread_id",
            "name",
            "filename",
            "mime_type",
            "size",
            "title",
            "url",
            "status",
        ):
            if field in att and att[field] is not None:
                entry[field] = att[field]
        normalized.append(entry)
    return normalized


def _normalize_reactions(raw_reactions: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_reactions, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_reactions:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        for field in ("reaction", "emoji", "account_user_id", "count", "attachment_id", "attachment_part_id"):
            if field in item and item[field] is not None:
                entry[field] = item[field]
        if entry:
            out.append(entry)
    return out


def _extract_elicitation(message: dict[str, Any]) -> dict[str, Any] | None:
    content = message.get("content") if isinstance(message.get("content"), dict) else {}
    elic = message.get("elicitation") or content.get("elicitation")
    if isinstance(elic, dict):
        return dict(elic)
    # Assistant raw_messages can also embed an elicitation marker.
    raw_messages = message.get("raw_messages")
    if isinstance(raw_messages, list):
        for item in raw_messages:
            if isinstance(item, dict):
                item_elic = item.get("elicitation")
                if isinstance(item_elic, dict):
                    return dict(item_elic)
                c = item.get("content")
                if isinstance(c, dict) and isinstance(c.get("elicitation"), dict):
                    return dict(c["elicitation"])
    return None


def is_from_dot(message: dict[str, Any], names: dict[str, str], dot_name: str) -> bool:
    """Return True if a message was authored by the Dot (assistant or Dot room member)."""
    if is_message_error(message) or message.get("deleted_at"):
        return False
    role = message.get("role")
    if role == "assistant" or isinstance(message.get("raw_messages"), list):
        return True
    uid = message.get("account_user_id")
    return isinstance(uid, str) and names.get(uid) == dot_name


def normalize_message(
    message: dict[str, Any],
    names: dict[str, str] | None = None,
    *,
    dot_name: str | None = None,
) -> dict[str, Any]:
    """Normalize any of the three room message shapes into a uniform dictionary."""
    author_map = names or {}
    role = str(message.get("role") or "unknown")
    content = message.get("content") if isinstance(message.get("content"), dict) else {}
    uid = message.get("account_user_id")

    if isinstance(uid, str) and uid in author_map:
        sender = author_map[uid]
    elif role == "assistant" and dot_name:
        sender = dot_name
    else:
        sender = role

    text = ""
    raw_messages = message.get("raw_messages")
    if role == "assistant" or isinstance(raw_messages, list):
        if isinstance(raw_messages, list) and raw_messages:
            text = _extract_raw_message_text(raw_messages)
        if not text:
            text = str(content.get("text") or message.get("preview") or "")
    elif role == "system":
        text = str(content.get("text") or message.get("preview") or "")
    else:
        text = str(content.get("text") or "")
        if not text and isinstance(content.get("email"), dict):
            email_obj = content["email"]
            subj = email_obj.get("subject") or ""
            body = email_obj.get("body") or email_obj.get("text") or ""
            text = f"{subj}\n{body}".strip()

    attachments = _normalize_attachments(message)
    codex_threads = [str(a["thread_id"]) for a in attachments if a.get("type") == "thread" and a.get("thread_id")]
    files = [a for a in attachments if a.get("type") == "file"]
    reactions = _normalize_reactions(message.get("reactions"))
    elicitation = _extract_elicitation(message)
    reply_to = message.get("reply_to") if isinstance(message.get("reply_to"), dict) else None

    from_dot = bool(role == "assistant" or isinstance(raw_messages, list) or (dot_name and sender == dot_name))
    out: dict[str, Any] = {
        "id": message.get("id"),
        "at": message.get("created_at"),
        "role": role,
        "from": sender,
        "is_from_dot": from_dot,
        "text": text,
    }
    if codex_threads:
        out["codex_threads"] = codex_threads
    if files:
        out["files"] = files
    if attachments:
        out["attachments"] = attachments
    if reactions:
        out["reactions"] = reactions
    if reply_to:
        out["reply_to"] = reply_to
    if elicitation:
        out["elicitation"] = elicitation
    if role == "system" and content.get("type"):
        out["system_type"] = content["type"]
    meta = message.get("message_metadata") if isinstance(message.get("message_metadata"), dict) else {}
    server_notice = notice_code(message)
    if server_notice:
        out["server_notice"] = server_notice
    if isinstance(meta.get("turn_trigger"), str) and meta["turn_trigger"].strip():
        out["turn_trigger"] = meta["turn_trigger"].strip()
    return out
