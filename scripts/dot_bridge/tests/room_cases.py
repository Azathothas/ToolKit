# SPDX-License-Identifier: 0BSD
"""Seeded Dot room turns and an oracle for their outcome (not a test module).

`generate(seed, n)` yields deterministic cases in the message shapes the room service sends: Dot replies, user
messages and typed notices, linked to our post, to a reply of this turn, to another thread or to nothing;
pages with overlap; a notice that a later edit adds; pushed copies of the rows and pushes of other threads
and rooms; a cancellation; keyed retries on the same or another manager after the room changed.

`expect(case, consumer)` says what each run must report: ("completed", text), ("daily",), ("cancelled",) or
("failed",) for every other typed failure. It imports nothing from dot_bridge.
"""

from __future__ import annotations

import copy
import random
from typing import Any

DAILY = "orbit_daily_limit"
THRU = "orbit_subagent_throughput_limit"
ROOM, FOREIGN_ROOM = "room-1", "room-9"
POST, OTHER = "post-1", "post-0"
DOT_NAME = "Intern"
REPORT = "$REPORT"
PAGE_TOKEN = "pg:"
MESSAGE_ADD, HEARTBEAT = "calpico-message-add", "calpico-is-responding-heartbeat"

# The delegation manager, project sessions, HTTP Messages and Responses on the manager, project Responses
# on the sessions, and the room coordinator.
CONSUMERS = ("delegate", "project", "messages", "responses", "project-http", "dots")
# Consumers that share a completed answer in memory for a repeated key.
CACHING = ("delegate", "messages", "responses")


def _stamp(minute: int, second: int) -> str:
    return f"2026-01-01T00:{minute:02d}:{second:02d}Z"


def _link(rng: random.Random, msg: dict[str, Any], parent: str | None) -> dict[str, Any]:
    """Name `parent` in one of the spellings the bridge accepts. A linked message may also name its root."""
    if parent is None:
        if rng.random() < 0.3:
            msg["reply_to"] = None
        return msg
    form = rng.choice(["object", "object", "field", "plain"])
    if form == "object":
        msg["reply_to"] = {"message_id": parent}
    elif form == "field":
        msg["reply_to_message_id"] = parent
    else:
        msg["reply_to"] = parent
    if parent not in (POST, OTHER) or rng.random() < 0.3:
        msg["reply_root_message_id"] = OTHER if parent == OTHER else POST
    return msg


def _row(rng: random.Random, rid: str, slot: int, ours: list[str], *, answer: bool = False) -> dict[str, Any]:
    kind = "dot" if answer else rng.choices(["dot", "user", "system"], [80, 10, 10])[0]
    row: dict[str, Any] = {"id": rid, "created_at": _stamp(1, slot), "updated_at": _stamp(1, slot)}
    if kind == "user":
        return {**row, "role": "user", "account_user_id": "u-me", "content": {"text": "a user message"}}
    if kind == "system":
        row.update(role="system", content={"type": "notice", "text": "System notice text."})
        parent = POST
    else:
        row.update(role="user", account_user_id="u-dot")
        row["content"] = {"text": REPORT if rng.random() < 0.4 else f"text {rid}"}
        parent = POST if answer else rng.choices([POST, None, OTHER, "row"], [50, 20, 15, 15])[0]
        if parent == "row":
            parent = rng.choice(ours) if ours else POST
    _link(rng, row, parent)
    code = rng.choices([None, THRU, DAILY], [90, 7, 3] if answer else [50, 20, 30])[0]
    row["message_metadata"] = {"server_notice": code} if code else {}
    if kind == "dot" and parent != OTHER:
        ours.append(rid)
    return row


def _push(row: dict[str, Any], *, room: str = ROOM, event: str = MESSAGE_ADD) -> dict[str, Any]:
    keys = ("id", "reply_to", "reply_to_message_id", "reply_root_message_id", "message_metadata")
    body = {"type": event, "room_id": room, "message": {k: row[k] for k in keys if k in row}}
    return {"topic": "calpico-chatgpt-messaging", "payload": body}


def _frames(rng: random.Random, rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    events = [_push(r) for r in rows if rng.random() < 0.6]
    for event in events:
        if rng.random() < 0.15:
            # A push may name no target although the stored row does.
            message = event["payload"]["message"]
            event["payload"]["message"] = {k: message[k] for k in ("id", "message_metadata") if k in message}
    if rng.random() < 0.15:
        unlinked = {"id": "s3", "message_metadata": {"server_notice": DAILY}}
        events.insert(rng.randint(0, len(events)), _push(unlinked))
    if rng.random() < 0.3:
        stranger = _link(rng, {"id": "s1", "message_metadata": {"server_notice": DAILY}}, OTHER)
        events.insert(rng.randint(0, len(events)), _push(stranger, event=rng.choice([MESSAGE_ADD, HEARTBEAT])))
    if rng.random() < 0.2:
        elsewhere = {"id": "s2", "message_metadata": {"server_notice": DAILY}}
        events.insert(rng.randint(0, len(events)), _push(elsewhere, room=FOREIGN_ROOM))
    frames = []
    while events:
        size = rng.randint(1, 3)
        frames.append(events[:size])
        events = events[size:]
    return frames


CHANGES = ("none", "late-daily", "stranger-daily", "later-turn", "removed", "edited-to-daily")


def _change(rng: random.Random, rows: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    """The room before a retry."""
    rows = copy.deepcopy(rows)
    kind = rng.choice(CHANGES)
    daily = {"server_notice": DAILY}
    base = {"created_at": _stamp(5, n), "updated_at": _stamp(5, n), "role": "user", "content": {"text": "later"}}
    if kind in ("late-daily", "stranger-daily"):
        parent = POST if kind == "late-daily" else OTHER
        rows.append(_link(rng, {**base, "id": f"l{n}", "account_user_id": "u-dot", "message_metadata": daily}, parent))
    elif kind == "later-turn":
        rows.append({**base, "id": f"u{n}", "account_user_id": "u-me"})
        rows.append(
            {**base, "id": f"d{n}", "created_at": _stamp(6, n), "account_user_id": "u-dot", "message_metadata": daily}
        )
    elif rows:
        i = rng.randrange(len(rows))
        if kind == "removed":
            rows.pop(i)
        elif kind == "edited-to-daily" and rows[i].get("account_user_id") == "u-dot":
            rows[i].update(message_metadata=daily, updated_at=_stamp(7, n))
    return rows


def generate(seed: int, count: int) -> list[dict[str, Any]]:
    """`count` deterministic cases for `seed`."""
    rng = random.Random(seed)
    cases = []
    for index in range(count):
        ours: list[str] = []
        size = rng.randint(1, 5)
        rows = [_row(rng, f"r{n}", n, ours, answer=n == 1 and rng.random() < 0.8) for n in range(1, size + 1)]
        page = rng.choice([None, None, 1, 2, 3])
        overlap = bool(page) and rng.random() < 0.4
        keyed = rng.random() < 0.6
        steps: list[dict[str, Any]] = [{"run": 0, "cancel": rng.random() < 0.08, "rows": rows}]
        for n in range(rng.randint(1, 3) if keyed else 0):
            steps.append({"run": rng.randint(0, 1), "cancel": False, "rows": _change(rng, steps[-1]["rows"], n)})
        # An overlapping page can carry a newer copy of its first row: the notice arrived by an edit.
        late = overlap and rng.random() < 0.3
        frames = _frames(rng, rows) if rng.random() < 0.6 else []
        cases.append(
            dict(
                id=f"{seed}-{index}",
                frames=frames,
                page=page,
                overlap=overlap,
                keyed=keyed,
                steps=steps,
                late_edit=late,
            )
        )
    return cases


def pages(rows: list[dict[str, Any]], case: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """The GET pages of one read of `rows`."""
    size = case["page"]
    if not size or not rows:
        return [rows]
    out = []
    for start in range(0, len(rows), size):
        again = [rows[start - 1]] if case["overlap"] and start else []
        out.append(again + rows[start : start + size])
        if again and case["late_edit"]:
            # The first delivery predates the edit that added the typed code.
            stale = {**again[0], "message_metadata": {}, "updated_at": again[0]["created_at"]}
            out[-1][0] = {**again[0], "updated_at": again[0]["updated_at"].replace("T00:", "T01:")}
            out[-2][-1] = stale
    return out


def render(rows: list[dict[str, Any]], report: str) -> list[dict[str, Any]]:
    out = copy.deepcopy(rows)
    for row in out:
        if row["content"].get("text") == REPORT:
            row["content"]["text"] = report
    return out


# --- Oracle ---------------------------------------------------------------------------------------------------


def _parent(message: dict[str, Any]) -> str | None:
    target = message.get("reply_to")
    return (target.get("message_id") if isinstance(target, dict) else target) or message.get("reply_to_message_id")


def _code(message: dict[str, Any]) -> str | None:
    return (message.get("message_metadata") or {}).get("server_notice")


class Turn:
    """What one turn of our post has shown so far."""

    def __init__(self, frames: list[list[dict[str, Any]]] = ()) -> None:
        self.ours = {POST}
        self.refused = False
        # A stored row of this turn or a linked push shows the refusal. Only then is it final for the key.
        self.proven = False
        self.pushed = [
            body["message"]
            for frame in frames
            for body in (event["payload"] for event in frame)
            if body["room_id"] == ROOM and _code(body["message"]) == DAILY
        ]

    def read(self, rows: list[dict[str, Any]], *, replay: bool = False, coordinator: bool = False):
        """The reply rows. A daily refusal counts on every row of this turn, also after the reply text."""
        text: list[dict[str, Any]] = []
        window = True
        for row in rows:
            if row.get("account_user_id") == "u-me":
                window = False
                continue
            parent = _parent(row)
            linked = parent in self.ours
            if row["role"] == "system":
                self.proven |= linked and _code(row) == DAILY
                continue
            mine = linked or (window and (parent is None or any(parent == r["id"] for r in text)))
            if not mine and not (coordinator and not text):
                # The text ends at another thread. A coordinator looks past it until its first reply.
                window = False
            if mine and window:
                text.append(row)
            if linked or (mine and not replay):
                self.ours.add(row["id"])
                self.proven |= _code(row) == DAILY
        self.proven |= any(_parent(m) in self.ours for m in self.pushed)
        self.refused |= self.proven or any(_parent(m) is None for m in self.pushed)
        return text


def _text(rows: list[dict[str, Any]]) -> str:
    return "\n\n".join("report" if r["content"]["text"] == REPORT else r["content"]["text"] for r in rows)


def _coordinator(case: dict[str, Any]) -> tuple[str, ...]:
    rows, turn = case["steps"][0]["rows"], Turn(case["frames"])
    start = 0
    while True:
        text = turn.read(rows[start:], coordinator=True)
        if turn.refused:
            return ("daily",)
        for row in text:
            start = rows.index(row) + 1
            if row["content"]["text"] == REPORT:
                return ("completed", "a\nok")
        if case["steps"][0]["cancel"] and rows:
            # The stop arrives during the first read. What that read already decided stands.
            return ("cancelled",)
        if not text:
            return ("failed",)


def expect(case: dict[str, Any], consumer: str) -> list[tuple[str, ...]]:
    """The outcome of each run of `case` through `consumer`."""
    if consumer == "dots":
        return [_coordinator(case)]
    results: list[tuple[str, ...]] = []
    receipt: Any = None  # None, "refused", or the saved reply rows
    memory: dict[int, tuple[str, ...]] = {}
    for n, step in enumerate(case["steps"]):
        cached = memory.get(step["run"]) if consumer in CACHING else None
        if cached and receipt != "refused":
            results.append(cached)
            continue
        if receipt == "refused":
            results.append(("daily",))
            continue
        replay = receipt is not None
        turn = Turn([] if n else case["frames"])
        text = turn.read(step["rows"], replay=replay)
        if turn.refused:
            receipt, out = "refused" if turn.proven else receipt, ("daily",)
        elif replay:
            same = [(r["id"], r["content"], _code(r)) for r in text[: len(receipt)]]
            saved = [(r["id"], r["content"], _code(r)) for r in receipt]
            out = ("completed", _text(receipt)) if same == saved else ("failed",)
        elif text:
            receipt, out = text, ("completed", _text(text))
        else:
            out = ("failed",)
        if step["cancel"] and step["rows"]:
            out = ("cancelled",)
        results.append(out)
        if out[0] == "completed":
            memory[step["run"]] = out
    return results


def coverage(cases: list[dict[str, Any]]) -> dict[str, int]:
    """How often each outcome and shape occurs, so that the generator cannot silently lose one."""
    out: dict[str, int] = {}

    def add(name: str, hit: Any = True) -> None:
        out[name] = out.get(name, 0) + bool(hit)

    for case in cases:
        rows = case["steps"][0]["rows"]
        codes = [_code(r) for r in rows]
        for result in ("completed", "daily", "cancelled", "failed"):
            add(result, any(r[0] == result for r in expect(case, "delegate")))
            add("coordinator " + result, expect(case, "dots")[0][0] == result)
        add("another notice before the refusal", THRU in codes and DAILY in codes[codes.index(THRU) :])
        add("answer before the refusal", codes[0] is None and DAILY in codes)
        add("another thread", any(_parent(r) == OTHER for r in rows))
        add("reply to a reply", any((_parent(r) or "").startswith("r") for r in rows))
        add("notice by a later edit", case["late_edit"] and len(rows) > (case["page"] or 9))
        add("pushes", case["frames"])
        add("retry on another manager", len({s["run"] for s in case["steps"]}) > 1)
        add("answer, then a refusal on retry", _turned(expect(case, "delegate")))
        add("unproven refusal, then an answer on retry", _recovered(expect(case, "delegate")))
    return out


def _turned(results: list[tuple[str, ...]]) -> bool:
    return results[0][0] == "completed" and ("daily",) in results


def _recovered(results: list[tuple[str, ...]]) -> bool:
    return results[0] == ("daily",) and any(r[0] == "completed" for r in results)
