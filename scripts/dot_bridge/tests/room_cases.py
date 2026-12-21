# SPDX-License-Identifier: 0BSD
"""Seeded room-turn cases and an oracle written from REFUSAL-DESIGN.md (not a test module).

`generate(seed, n)` yields deterministic cases: the room rows after our post (GET order, pages, tied
and contradictory copies, edits, deletions, system and message_error rows, linkage present, absent or
null), WebSocket frames (typed notices in one or two envelopes, rooms, event types), a read failure on
any page, a cancellation, and keyed retries across managers with room changes and an unreadable
receipt between them. `expect(case, consumer)` applies the design's rules to the same input and
returns one outcome per run: ("completed", text), ("daily",), ("uncertain",), ("cancelled",) or
("failed",) for every other typed failure.

The oracle imports nothing from dot_bridge. It follows the design's wording: references (section 2),
membership and the reply-text boundary (section 3), typed notices and envelope ownership (section 4),
event validation (section 5), receipts, replays and caches (section 6) and precedence (section 7).
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import random
from typing import Any

DAILY = "orbit_daily_limit"
THRU = "orbit_subagent_throughput_limit"
INFO = "orbit_informational_notice"
ROOM = "room-1"
FOREIGN_ROOM = "room-9"
POST = "post-1"
OTHER = "post-0"
DOT_NAME = "Intern"
REPORT = "$REPORT"
SYSTEM_TEXT = "System notice text."
PAGE_TOKEN = "pg:"

MESSAGE_ADD = "calpico-message-add"
MESSAGE_UPDATE = "calpico-message-update"
HEARTBEAT = "calpico-is-responding-heartbeat"
LIVE_ERROR = "calpico-room-live-error"
LIVE_STATE = "calpico-room-live-state"
# The watcher's subscription and the last live-state revision it has applied before our post.
OUR_SUB, LAST_REVISION = "sub-1", 1
OTHER_EVENT = "calpico-room-presence"
MESSAGE_EVENTS = (MESSAGE_ADD, MESSAGE_UPDATE)

# The delegation manager, project sessions, HTTP Messages and Responses on the manager, project
# Responses on project sessions, and the dots coordinator.
CONSUMERS = ("delegate", "project", "messages", "responses", "project-http", "dots")
# Consumers that share a completed in-memory result for a repeated key (the delegation manager).
CACHING = ("delegate", "messages", "responses")

# --- Generation -------------------------------------------------------------------------------------------


def _stamp(minute: int, second: int) -> str:
    return f"2026-01-01T00:{minute:02d}:{second:02d}Z"


_CODES = [
    (None, 50),
    (("meta", DAILY), 20),
    (("meta", THRU), 9),
    (("meta", INFO), 5),
    (("top", DAILY), 3),
    (("top", THRU), 2),
    (("meta", " " + DAILY + " "), 3),
    (("meta", "\t" + INFO), 1),
    (("meta", "   "), 2),
    (("meta", 7), 1),
    (("both", (None, THRU)), 1),
    (("both", ("", DAILY)), 1),
    (("both", (THRU, DAILY)), 1),
    (("both", ("  ", INFO)), 1),
]


def _pick(rng: random.Random, weighted: list[tuple[Any, int]]) -> Any:
    total = sum(w for _, w in weighted)
    x = rng.uniform(0, total)
    for value, weight in weighted:
        x -= weight
        if x <= 0:
            return value
    return weighted[-1][0]


def _set_code(msg: dict[str, Any], spec: Any) -> None:
    meta = msg.setdefault("message_metadata", {})
    meta.pop("server_notice", None)
    msg.pop("server_notice", None)
    if spec is None:
        return
    where, value = spec
    if where == "meta":
        meta["server_notice"] = value
    elif where == "top":
        msg["server_notice"] = value
    else:
        meta["server_notice"], msg["server_notice"] = value


_ABSENT = ["omit", None, "", "  ", "empty"]


def _set_refs(rng: random.Random, msg: dict[str, Any], targets: list[str]) -> None:
    """Parent and root references in any spelling, including absent, null and contradictory forms."""
    parent_kind = _pick(
        rng, [("post", 34), ("absent", 30), ("other", 9), ("row", 20), ("number", 2), ("contradiction", 3), ("list", 2)]
    )
    root_kind = _pick(
        rng, [("absent", 58), ("post", 26), ("other", 1), ("list", 2), ("object", 2), ("row", 5), ("null", 6)]
    )
    values = {"post": POST, "other": OTHER, "number": 5, "list": ["x"], "object": {"target": OTHER}}

    def target(kind: str) -> Any:
        if kind == "row":
            return rng.choice(targets) if targets else POST
        return values.get(kind)

    parent: Any
    reply_to: dict[str, Any] | None = None
    if parent_kind == "absent":
        form = rng.choice(_ABSENT)
        key = rng.choice(["reply_to", "reply_to_message_id"])
        if form == "empty":
            msg["reply_to"] = rng.choice([{}, []])
        elif form != "omit":
            msg[key] = form
    elif parent_kind == "contradiction":
        msg["reply_to_message_id"] = POST
        msg["reply_to"] = rng.choice([OTHER, {"message_id": OTHER}, *([rng.choice(targets)] if targets else [])])
    else:
        parent = target(parent_kind)
        spelling = rng.choice(["reply_to", "reply_to_message_id", "reply_to.message_id", "reply_to.id", "both"])
        if spelling == "reply_to":
            msg["reply_to"] = parent
        elif spelling == "reply_to_message_id":
            msg["reply_to_message_id"] = parent
        elif spelling == "both":
            msg["reply_to_message_id"] = parent
            reply_to = msg["reply_to"] = {"message_id": parent}
        else:
            reply_to = msg["reply_to"] = {spelling.split(".")[1]: parent}
    if root_kind == "absent":
        return
    root = None if root_kind == "null" else target(root_kind)
    spellings = ["reply_root_message_id", "root_message_id"]
    if reply_to is not None:
        spellings.append("reply_to.root_message_id")
    spelling = rng.choice(spellings)
    if spelling.startswith("reply_to."):
        reply_to["root_message_id"] = root
    else:
        msg[spelling] = root


def _row(rng: random.Random, rid: Any, slot: int, targets: list[str], *, answer: bool = False) -> dict[str, Any]:
    kind = "dot" if answer else _pick(rng, [("dot", 62), ("user", 9), ("system", 14), ("error", 6), ("sysdot", 5)])
    row: dict[str, Any] = {"created_at": _stamp(1, slot)}
    if rid != "omit":
        row["id"] = rid
    if kind == "dot":
        if rng.random() < 0.25:
            row["role"] = "assistant"
        else:
            row.update(role="user", account_user_id="u-dot")
        row["content"] = {"text": REPORT if rng.random() < 0.35 else f"text {slot}"}
        row["message_metadata"] = {"turn_trigger": "chatgpt_messaging"}
    elif kind == "user":
        row.update(role="user", account_user_id="u-me", content={"text": "a user message"})
    elif kind == "error":
        row.update(role="system", content={"type": "message_error"})
    else:
        row.update(role="system", content={"type": "notice", "text": SYSTEM_TEXT})
        if kind == "sysdot":
            if rng.random() < 0.5:
                row["raw_messages"] = []
            else:
                row["account_user_id"] = "u-dot"
    if answer:
        if rng.random() < 0.8:
            row["reply_to_message_id"] = POST
    else:
        _set_refs(rng, row, targets)
    if rng.random() < 0.35:
        row["updated_at"] = _stamp(2, rng.randint(0, 3))
    _set_code(row, None if answer and rng.random() < 0.7 else _pick(rng, _CODES))
    return row


def _rows(rng: random.Random) -> list[dict[str, Any]]:
    count = _pick(rng, [(1, 14), (2, 26), (3, 26), (4, 18), (5, 10), (6, 6)])
    rows: list[dict[str, Any]] = []
    slot = 0
    ids: list[str] = []
    for n in range(count):
        if not (rows and rng.random() < 0.15):
            slot += 1
        rid = _pick(rng, [(f"r{n + 1}", 93), (None, 3), ("", 2), ("omit", 2)])
        row = _row(rng, rid, slot, ids, answer=n == 0 and rng.random() < 0.7)
        rows.append(row)
        if isinstance(rid, str) and rid and rid != "omit":
            ids.append(rid)
    # Copies of one message ID: tied (same stamp) or edited (another stamp), contradictory or not, deleted.
    for _ in range(_pick(rng, [(0, 70), (1, 22), (2, 8)])):
        source = rng.choice(rows)
        if not isinstance(source.get("id"), str) or not source["id"]:
            continue
        dup = copy.deepcopy(source)
        change = _pick(rng, [("code", 45), ("refs", 20), ("stamp", 20), ("delete", 8), ("error", 4), ("same", 3)])
        if change == "code":
            _set_code(dup, _pick(rng, _CODES))
        elif change == "refs":
            for key in ("reply_to", "reply_to_message_id", "reply_root_message_id", "root_message_id"):
                dup.pop(key, None)
            _set_refs(rng, dup, ids)
        elif change == "stamp":
            dup["updated_at"] = _stamp(2, rng.randint(0, 5))
            if rng.random() < 0.7:
                _set_code(dup, _pick(rng, _CODES))
        elif change == "delete":
            dup["deleted_at"] = _stamp(3, 0)
        elif change == "error":
            dup.update(role="system", content={"type": "message_error"}, message_metadata={})
            dup.pop("account_user_id", None)
        rows.insert(rng.randint(0, len(rows)), dup)
    # GET order need not be creation order: a child may come before its parent.
    if len(rows) > 1 and rng.random() < 0.2:
        i, j = rng.sample(range(len(rows)), 2)
        rows[i], rows[j] = rows[j], rows[i]
    if len(rows) > 1 and rng.random() < 0.08:
        a, b = rng.sample(range(len(rows)), 2)
        rows[a]["created_at"], rows[b]["created_at"] = rows[b]["created_at"], rows[a]["created_at"]
    return rows


def _push_message(rng: random.Random, ids: list[str]) -> dict[str, Any]:
    msg: dict[str, Any] = {}
    rid = _pick(rng, [("n", 30), ("row", 30), (None, 15), ("omit", 25)])
    if rid == "n":
        msg["id"] = f"n{rng.randint(1, 3)}"
    elif rid == "row" and ids:
        msg["id"] = rng.choice(ids)
    elif rid is None:
        msg["id"] = None
    _set_refs(rng, msg, ids)
    _set_code(msg, _pick(rng, [(("meta", DAILY), 40), (("meta", THRU), 20), (("meta", INFO), 10)] + _CODES[4:]))
    if rng.random() < 0.08:
        msg.update(role="system", content={"type": "message_error"})
    if rng.random() < 0.15:
        msg["room_id"] = rng.choice([ROOM, FOREIGN_ROOM])
    return msg


def _envelope(rng: random.Random, ids: list[str], event_type: str) -> dict[str, Any]:
    env: dict[str, Any] = {"type": event_type}
    room = _pick(rng, [(ROOM, 55), (None, 30), (FOREIGN_ROOM, 15)])
    if room is not None:
        env[rng.choice(["room_id", "messaging_room_id"]) if rng.random() < 0.2 else "room_id"] = room
    shape = _pick(rng, [("message", 75), ("bare", 15), ("beside", 10)])
    if shape == "message":
        env["message"] = _push_message(rng, ids)
    elif shape == "bare":
        # The envelope is its own message.
        inner = _push_message(rng, ids)
        inner.pop("room_id", None)
        env.update({k: v for k, v in inner.items() if k != "type"})
    else:
        env["message"] = _push_message(rng, ids)
        _set_code(env["message"], None)
        env["server_notice"] = rng.choice([DAILY, THRU, INFO, " " + THRU])
    return env


def _frames(rng: random.Random, rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    if rng.random() < 0.5:
        return []
    ids = [r["id"] for r in rows if isinstance(r.get("id"), str) and r["id"]]
    frames = []
    for _ in range(rng.randint(1, 2)):
        frame = []
        for _ in range(rng.randint(1, 3)):
            event_type = _pick(
                rng,
                [
                    (MESSAGE_ADD, 42),
                    (MESSAGE_UPDATE, 14),
                    (HEARTBEAT, 18),
                    (LIVE_ERROR, 9),
                    (OTHER_EVENT, 9),
                    (LIVE_STATE, 8),
                ],
            )
            body = _envelope(rng, ids, event_type)
            if event_type == LIVE_STATE:
                # Our subscription with a stale revision, another subscription, or none (a fresh revision).
                sub = _pick(rng, [(OUR_SUB, 35), ("sub-2", 30), (None, 35)])
                if sub is not None:
                    body["subscription_id"] = sub
                body["revision"] = rng.choice([0, LAST_REVISION]) if sub == OUR_SUB else rng.randint(0, 9)
            if rng.random() < 0.2:
                outer = _envelope(rng, ids, event_type)
                outer["payload"] = body
                body = outer
            topic = _pick(
                rng,
                [
                    ("calpico-messaging", 70),
                    ("calpico-room-live:" + ROOM, 20),
                    ("calpico-room-live:" + FOREIGN_ROOM, 10),
                ],
            )
            frame.append({"topic": topic, "payload": body})
        frames.append(frame)
    return frames


def _failure(rng: random.Random, rows: list[dict[str, Any]], page: int | None) -> list[int] | None:
    if rng.random() >= 0.12:
        return None
    pages = max(1, -(-len(rows) // page)) if page else 1
    return [rng.randrange(pages), rng.choice([504, 502])]


def _mutations(
    rng: random.Random, rows: list[dict[str, Any]], original: list[dict[str, Any]]
) -> tuple[list[list[Any]], list[dict[str, Any]]]:
    """One mutation step between runs, and the rows after it."""
    ops: list[list[Any]] = []
    for _ in range(rng.randint(1, 2)):
        before = len(ops)
        op = _pick(rng, [("code", 30), ("delete", 10), ("remove", 12), ("append", 22), ("restore", 10), ("corrupt", 6)])
        if op in ("code", "delete", "remove") and rows:
            i = rng.randrange(len(rows))
            if op == "code":
                spec = _pick(rng, [(("meta", DAILY), 50), (None, 25), (("meta", THRU), 15), (("meta", INFO), 10)])
                ops.append(["code", i, spec, rng.random() < 0.5])
            else:
                ops.append([op, i])
        elif op == "append":
            ids = [r["id"] for r in rows if isinstance(r.get("id"), str) and r["id"]]
            ops.append(["append", _row(rng, f"a{rng.randint(1, 99)}", 40 + len(ops), ids)])
        elif op in ("restore", "corrupt"):
            ops.append([op])
        if len(ops) > before:
            rows = apply_mutations(rows, [o for o in ops[-1:] if o[0] != "corrupt"], original)
    return ops, rows


def generate(seed: int, count: int) -> list[dict[str, Any]]:
    """`count` deterministic cases for `seed`."""
    rng = random.Random(seed)
    # Preserve the seeded histories while drawing the new failed-retry cancellation dimension.
    retry_cancel = random.Random(f"{seed}:retry-cancel")
    cases = []
    for index in range(count):
        rows = _rows(rng)
        page = None if rng.random() < 0.6 else rng.randint(1, 3)
        steps: list[dict[str, Any]] = [{"run": 0, "fail": _failure(rng, rows, page), "cancel": rng.random() < 0.05}]
        keyed = rng.random() < 0.6
        if keyed and rng.random() < 0.55:
            current = copy.deepcopy(rows)
            for _ in range(rng.randint(1, 3)):
                if rng.random() < 0.8:
                    ops, current = _mutations(rng, current, rows)
                    steps.append({"mutate": ops})
                fail = _failure(rng, current, page)
                retry = {
                    "run": rng.randint(0, 1),
                    "fail": fail,
                    "cancel": (retry_cancel if fail else rng).random() < 0.04,
                }
                if rng.random() < 0.25:
                    retry["frames"] = _frames(rng, current)
                steps.append(retry)
        cases.append(
            {
                "id": f"{seed}-{index}",
                "rows": rows,
                "frames": _frames(rng, rows),
                "page": page,
                "overlap": bool(page) and rng.random() < 0.3,
                "keyed": keyed,
                "steps": steps,
            }
        )
    return cases


def apply_mutations(
    rows: list[dict[str, Any]], ops: list[list[Any]], original: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The room rows after one mutation step (shared by the drivers and the oracle)."""
    rows = copy.deepcopy(rows)
    for op in ops:
        if op[0] == "code":
            _set_code(rows[op[1]], op[2])
            if op[3]:
                rows[op[1]]["updated_at"] = _stamp(4, 0)
        elif op[0] == "delete":
            rows[op[1]]["deleted_at"] = _stamp(3, 1)
        elif op[0] == "remove":
            rows.pop(op[1])
        elif op[0] == "append":
            rows.append(copy.deepcopy(op[1]))
        elif op[0] == "restore":
            rows = copy.deepcopy(original)
    return rows


def pages(rows: list[dict[str, Any]], page: int | None, overlap: bool) -> list[list[dict[str, Any]]]:
    """The GET pages of one read of `rows` (shared by the drivers and the oracle)."""
    if not page or not rows:
        return [rows]
    out, start = [], 0
    while start < len(rows):
        begin = max(0, start - 1) if overlap and start else start
        out.append(rows[begin : start + page])
        start += page
    return out


def render(rows: list[dict[str, Any]], report: str) -> list[dict[str, Any]]:
    out = copy.deepcopy(rows)
    for row in out:
        content = row.get("content")
        if isinstance(content, dict) and content.get("text") == REPORT:
            content["text"] = report
    return out


# --- Oracle: the design's rules -----------------------------------------------------------------------------


def notice_code(message: dict[str, Any]) -> str | None:
    """Section 4: message_metadata.server_notice, else a top-level server_notice that is not the daily
    refusal. Whitespace is stripped; a blank or non-string value is absent."""
    meta = message.get("message_metadata") if isinstance(message.get("message_metadata"), dict) else {}

    def clean(value: Any) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    if clean(meta.get("server_notice")):
        return clean(meta.get("server_notice"))
    top = clean(message.get("server_notice"))
    return None if top == DAILY else top


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple)):
        return bool(value)
    return True


def _target(value: Any) -> Any:
    return value if isinstance(value, str) else "\0" + json.dumps(value, sort_keys=True, default=str)


def references(message: dict[str, Any]) -> tuple[Any, Any, bool]:
    """Section 2: (parent, root, consistent). Absent spellings are skipped; present ones must agree."""
    reply_to = message.get("reply_to")
    parents = [message.get("reply_to_message_id")]
    roots = [message.get("reply_root_message_id"), message.get("root_message_id")]
    if isinstance(reply_to, dict):
        parents += [reply_to.get("message_id"), reply_to.get("id")]
        roots += [reply_to.get("reply_root_message_id"), reply_to.get("root_message_id")]
    else:
        parents.append(reply_to)
    parents = [_target(p) for p in parents if _present(p)]
    roots = [_target(r) for r in roots if _present(r)]
    consistent = len(set(parents)) <= 1 and len(set(roots)) <= 1
    return (parents[0] if parents else None), (roots[0] if roots else None), consistent


def linked(message: dict[str, Any], parents: set[str]) -> bool:
    """Section 3: replies to the post; or no parent and the post as root; or replies to a linked row of this
    turn (a Dot reply or system row) with the post, a linked row or no root."""
    parent, root, consistent = references(message)
    if not consistent:
        return False
    return (
        parent == POST
        or (parent is None and (root == POST or root in parents))
        or (parent in parents and (root in (None, POST) or root in parents))
    )


def unreferenced(message: dict[str, Any]) -> bool:
    parent, root, consistent = references(message)
    return consistent and parent is None and root is None


def _time(value: Any) -> float:
    raw = str(value or "")
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _is_error(row: dict[str, Any]) -> bool:
    content = row.get("content")
    return row.get("role") == "system" and isinstance(content, dict) and content.get("type") == "message_error"


def from_dot(row: dict[str, Any]) -> bool:
    if _is_error(row) or row.get("deleted_at"):
        return False
    return (
        row.get("role") == "assistant"
        or isinstance(row.get("raw_messages"), list)
        or row.get("account_user_id") == "u-dot"
    )


def answer_row(row: dict[str, Any]) -> bool:
    """Section 3: a system row never supplies reply text or a report."""
    return row.get("role") != "system" and from_dot(row)


def evidence_row(row: dict[str, Any]) -> bool:
    return row.get("role") == "system" or from_dot(row)


def row_text(row: dict[str, Any]) -> str:
    content = row.get("content") if isinstance(row.get("content"), dict) else {}
    return str(content.get("text") or "")


class Group:
    """The copies of one message in one read at its newest edit stamp (section 1)."""

    def __init__(self, copies: list[dict[str, Any]], mid: str | None) -> None:
        stamp = max(_time(c.get("updated_at")) for c in copies)
        self.tied = [c for c in copies if _time(c.get("updated_at")) == stamp]
        self.rep = self.tied[0]
        self.stamp = stamp
        self.codes = frozenset(notice_code(c) for c in self.tied)
        self.mid = mid

    def linked(self, parents: set[str]) -> bool:
        return any(evidence_row(c) and linked(c, parents) for c in self.tied)


def read_groups(raw: list[dict[str, Any]]) -> list[Group]:
    """Section 1, one read: a filtered message_error copy is no observation (its deletion counts); a
    deleted copy removes the message; creation order with parents first at an equal time."""
    by_id: dict[str, list[dict[str, Any]]] = {}
    order: list[tuple[str | None, list[dict[str, Any]]]] = []
    for row in raw:
        if not isinstance(row, dict) or (_is_error(row) and not row.get("deleted_at")):
            continue
        mid = row.get("id")
        if isinstance(mid, str) and mid.strip():
            if mid not in by_id:
                by_id[mid] = []
                order.append((mid, by_id[mid]))
            by_id[mid].append(row)
        else:
            order.append((None, [row]))
    groups = [Group(copies, mid) for mid, copies in order if not any(c.get("deleted_at") for c in copies)]
    groups.sort(key=lambda g: _time(g.rep.get("created_at")))
    out: list[Group] = []
    i = 0
    while i < len(groups):
        j = i
        when = _time(groups[i].rep.get("created_at"))
        while j < len(groups) and _time(groups[j].rep.get("created_at")) == when:
            j += 1
        run, placed = groups[i:j], set()
        ids = {g.mid for g in run if g.mid}
        while run:
            for k, g in enumerate(run):
                parents = {references(c)[0] for c in g.tied}
                if not parents & (ids - placed - {g.mid}):
                    out.append(g)
                    placed.add(g.mid)
                    run.pop(k)
                    break
            else:
                out.extend(run)
                break
        i = j
    return out


def push_notices(
    frame_objs: list[dict[str, Any]], consumer: str, revisions: dict[str, int] | None = None
) -> list[dict[str, Any]]:
    """Sections 4 and 5: every envelope owns its message (else itself), its code and its room. The live
    watcher also validates a live-state event (this room, our subscription, a newer revision); the
    coordinator's wait tracks no subscription and applies only the room check."""
    out: list[dict[str, Any]] = []
    revisions = {OUR_SUB: LAST_REVISION} if revisions is None else revisions
    for obj in frame_objs:
        topic = obj.get("topic") or ""
        outer = obj.get("payload")
        if not isinstance(outer, dict):
            continue
        inner = outer.get("payload") if isinstance(outer.get("payload"), dict) else outer
        envelopes = [outer, inner] if inner is not outer else [outer]

        def room_of(o: Any) -> str | None:
            if not isinstance(o, dict):
                return None
            room = o.get("room_id") or o.get("messaging_room_id")
            return str(room) if room not in (None, "") else None

        event_room = (
            room_of(inner)
            or (room_of(inner.get("message")) if isinstance(inner.get("message"), dict) else None)
            or room_of(outer)
            or (topic.split(":", 1)[1] if topic.startswith("calpico-room-live:") else None)
        )
        event_type = inner.get("type") or inner.get("event_type") or outer.get("type")
        if event_type == LIVE_STATE and consumer == "watcher":
            if event_room not in (None, ROOM):
                continue
            sub = inner.get("subscription_id") if isinstance(inner.get("subscription_id"), str) else ""
            if sub and sub != OUR_SUB:
                continue
            revision = inner.get("revision")
            if isinstance(revision, int) and not isinstance(revision, bool):
                if revision <= revisions.get(sub, -1):
                    continue
                revisions[sub] = revision
        for env in envelopes:
            owner = env.get("message") if isinstance(env.get("message"), dict) else env
            if _is_error(owner):
                continue
            code = notice_code(owner)
            if code is None and owner is not env:
                code = notice_code({"server_notice": env.get("server_notice")})
            if not code:
                continue
            room = room_of(owner) or (room_of(env) if owner is not env else None) or event_room
            if room not in (None, ROOM):
                continue
            mid = owner.get("id")
            parent, root, consistent = references(owner)
            notice = {
                "code": code,
                "id": mid if isinstance(mid, str) and mid.strip() else None,
                "parent": parent,
                "root": root,
                "consistent": consistent,
            }
            if notice not in out:
                out.append(notice)
    return out


def _key(mid: str | None, *rest: Any) -> str:
    return "m:" + mid if mid else "x:" + json.dumps(rest, sort_keys=True, default=str)


class Evidence:
    """Everything observed for our post (sections 1, 3, 6 and 7)."""

    def __init__(self, prior: dict[str, Any] | None = None) -> None:
        prior = prior or {}
        self.items: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        self.accepted: set[str] = set()
        self.parents: set[str] = set()
        self.pushes: list[dict[str, Any]] = []
        self.prior_refused = bool(prior.get("refused"))
        self.pending: list[Group] = []
        self.pending_parents: set[str] = set()
        for key, code in (prior.get("notices") or {}).items():
            self._item(key)["prior"] = code

    def _item(self, key: str) -> dict[str, Any]:
        if key not in self.items:
            self.items[key] = {"reads": [], "pushed": [], "prior": None}
            self.order.append(key)
        return self.items[key]

    def observe(self, g: Group) -> None:
        key = _key(g.mid, g.rep.get("created_at"), g.rep.get("content"), sorted(g.codes, key=str), references(g.rep))
        if key not in self.items and g.codes == {None}:
            return
        self._item(key)["reads"].append((g.stamp, g.codes))

    def push(self, notice: dict[str, Any]) -> None:
        if notice not in self.pushes:
            self.pushes.append(notice)

    def _closure(self, groups: list[Group], seeds: set[str]) -> set[str]:
        parents = set(seeds)
        changed = True
        while changed:
            changed = False
            for g in groups:
                if g.mid and g.mid not in parents and g.linked(parents):
                    parents.add(g.mid)
                    changed = True
        return parents

    def read(
        self, raw: list[dict[str, Any]], *, waiting: bool = False, limit: int | None = None, cursor: str | None = None
    ) -> list[Group]:
        """One read: the reply text by the boundary rule, then every linked evidence row (section 3)."""
        groups = read_groups(raw)
        present = {g.mid for g in groups if g.mid}
        carried = self.accepted - present
        accepted = set(carried)
        started = bool(accepted) and not waiting
        direct_to = cursor if waiting and cursor and cursor != POST and cursor in self.accepted else None
        text: list[tuple[Group, bool]] = []
        window: list[tuple[Group, bool]] = []
        fresh: set[str] = set()
        for g in groups:
            row = g.rep
            dot, system = answer_row(row), row.get("role") == "system"
            if not dot and not system:
                break
            if system and not waiting:
                # Section 3: a system row inside the reply window is notice evidence, never text.
                if _text_match(row, accepted, False, None):
                    window.append((g, limit is None or len(text) < limit))
                    if window[-1][1] and g.mid:
                        fresh.add(g.mid)
                continue
            legacy = waiting and not started
            if _text_match(row, accepted, legacy, direct_to):
                in_range = limit is None or len(text) < limit
                text.append((g, in_range))
                if dot:
                    started = True
                    if in_range and g.mid:
                        accepted.add(g.mid)
                if in_range and g.mid:
                    fresh.add(g.mid)
                continue
            if dot and not (waiting and not started):
                break
        provisional = limit is not None
        firm = self._closure(groups, carried | (self.parents - present) | (set() if provisional else fresh))
        everything = self._closure(groups, firm | fresh) if provisional else firm
        in_text = {id(g): r for g, r in text + window}
        pending = []
        for g in groups:
            in_range = in_text.get(id(g), False)
            if g.linked(firm) or (in_range and not provisional):
                self.observe(g)
            elif in_range or g.linked(everything):
                pending.append(g)
        self.accepted, self.parents = accepted, firm
        self.pending, self.pending_parents = pending, everything
        return [g for g, _ in text]

    def confirm(self) -> None:
        for g in self.pending:
            self.observe(g)
        self.parents |= self.pending_parents
        self.pending = []

    def _merged(self) -> list[tuple[str, dict[str, Any]]]:
        merged = {k: copy.deepcopy(v) for k, v in self.items.items()}
        order = list(self.order)
        for p in self.pushes:
            counts = p["consistent"] and (
                (p["parent"] is None and p["root"] is None)
                or p["parent"] == POST
                or (p["parent"] is None and (p["root"] == POST or p["root"] in self.parents))
                or (p["parent"] in self.parents and (p["root"] in (None, POST) or p["root"] in self.parents))
            )
            if counts:
                key = _key(p["id"], p["code"], p["parent"], p["root"], p["consistent"])
                if key not in merged:
                    merged[key] = {"reads": [], "pushed": [], "prior": None}
                    order.append(key)
                merged[key]["pushed"].append(p["code"])
        return [(k, merged[k]) for k in order]

    @staticmethod
    def verdict(item: dict[str, Any]) -> tuple[str | None, bool, bool]:
        """Section 1: (code, refused, conflict)."""
        reads = item["reads"]
        newest = None
        for r in reads:
            if newest is None or r[0] >= newest[0]:
                newest = r
        daily_at = [s for s, codes in reads if codes == {DAILY}]
        removed = bool(daily_at) and any(
            s > max(daily_at) and len(codes) == 1 and next(iter(codes)) not in (None, DAILY) for s, codes in reads
        )
        if DAILY in item["pushed"] or item["prior"] == DAILY or (daily_at and not removed):
            return DAILY, True, False
        if newest is not None and len(newest[1]) > 1:
            return None, False, True
        current = next(iter(newest[1])) if newest else None
        return current or next((c for c in item["pushed"] if c), None) or item["prior"], False, False

    def outcome(self) -> tuple[str, list[str], dict[str, str]]:
        """Section 7: ("refused" | "uncertain" | "answer", notices, receipt notices)."""
        notices, receipt, refused, conflict = [], {}, self.prior_refused, False
        for key, item in self._merged():
            code, daily, contradicted = self.verdict(item)
            refused |= daily
            conflict |= contradicted
            if code and not contradicted:
                notices.append(code)
                receipt[key] = code
        if refused and DAILY not in notices:
            notices.append(DAILY)
        return ("refused" if refused else "uncertain" if conflict else "answer"), notices, receipt


def _text_match(row: dict[str, Any], accepted: set[str], legacy: bool, direct_to: str | None) -> bool:
    """The reply-text rule (section 3, unchanged from 0.1.16), for an unscoped read."""
    parent, root, consistent = references(row)
    if not consistent:
        return False
    if parent is None:
        return root in (None, POST)
    if parent == POST:
        return root in (None, POST) or legacy
    if direct_to is not None and parent == direct_to and root in (None, direct_to):
        return True
    return parent in accepted and root == POST


def _signature(groups: list[Group]) -> str:
    """What the receipt's range digest covers (section 6): each normalized reply's identity, creation
    time, author, text, typed code and its `reply_to` object, when it has one."""
    rows = [
        [
            g.rep.get("id"),
            g.rep.get("created_at"),
            g.rep.get("role"),
            answer_row(g.rep),
            row_text(g.rep),
            notice_code(g.rep),
            g.rep.get("reply_to") if isinstance(g.rep.get("reply_to"), dict) and g.rep["reply_to"] else None,
        ]
        for g in groups
    ]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()


def _text(groups: list[Group]) -> str:
    parts = [row_text(g.rep) for g in groups if row_text(g.rep)]
    return "\n\n".join("report" if p == REPORT else p for p in parts)


def _ids_ok(groups: list[Group]) -> bool:
    ids = [g.rep.get("id") for g in groups]
    return all(isinstance(i, str) and i.strip() for i in ids) and len(set(ids)) == len(ids)


class Room:
    """The oracle's view of the room for one case: rows per run, reads with pages and failures."""

    def __init__(self, case: dict[str, Any]) -> None:
        self.case = case
        self.original = copy.deepcopy(case["rows"])
        self.rows = copy.deepcopy(case["rows"])

    def after(self, cursor: str) -> list[dict[str, Any]]:
        if cursor == POST:
            return self.rows
        ids = [r.get("id") for r in self.rows]
        return self.rows[ids.index(cursor) + 1 :] if cursor in ids else []

    def read(self, cursor: str, fail: list[int] | None) -> tuple[list[dict[str, Any]], int | None]:
        """(the raw rows delivered, the failing status or None)."""
        rows = self.after(cursor)
        if not fail or not rows:
            return [r for page in pages(rows, self.case["page"], self.case["overlap"]) for r in page], None
        got = pages(rows, self.case["page"], self.case["overlap"])
        if fail[0] >= len(got):
            return [r for page in got for r in page], None
        return [r for page in got[: fail[0]] for r in page], fail[1]


def _fresh(
    room: Room, ev: Evidence, frames: list[list[dict[str, Any]]], fail: list[int] | None, cancel: bool
) -> dict[str, Any]:
    """One wait for our post (delegation manager and project sessions): pushes, then the read."""
    revisions = {OUR_SUB: LAST_REVISION}
    for frame in frames:
        for notice in push_notices(frame, "watcher", revisions):
            ev.push(notice)
    raw, failed = room.read(POST, fail)
    cancelled = cancel and bool(room.after(POST))
    if failed:
        if raw:
            ev.read(raw)
        kind, _notices, receipt = ev.outcome()
        if cancelled:
            return {"result": ("cancelled",), "refused": kind == "refused", "receipt": receipt}
        if kind == "refused":
            return {"result": ("daily",), "refused": True, "receipt": receipt}
        return {"result": ("failed",), "error": "timeout" if failed == 504 else "backend"}
    text = ev.read(raw)
    kind, notices, receipt = ev.outcome()
    complete = bool(text) and kind == "answer" and _ids_ok(text)
    if cancelled:
        # Section 7: a cancelled request reports cancelled, whatever else failed after the cancellation.
        return {
            "result": ("cancelled",),
            "refused": kind == "refused",
            "complete": complete,
            "text": text,
            "receipt": receipt,
        }
    if kind == "refused":
        return {"result": ("daily",), "refused": True, "receipt": receipt, "notices": notices}
    if kind == "uncertain" and text:
        # Section 7: only a result that would have completed becomes uncertain; a failed one keeps its code.
        return {"result": ("uncertain",)}
    if not text or not _ids_ok(text):
        return {"result": ("failed",)}
    return {
        "result": ("completed", _text(text)),
        "complete": True,
        "text": text,
        "receipt": receipt,
        "notices": notices,
    }


def _keyed_run(
    room: Room, step: dict[str, Any], receipt: dict[str, Any] | None, first: bool
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Section 6 for one keyed run on the receipt path. Returns (outcome, the receipt afterwards)."""
    if receipt is not None and receipt.get("corrupt"):
        if receipt.get("refused"):
            return {"result": ("daily",)}, receipt
        return {"result": ("failed",)}, receipt
    if receipt is not None and receipt.get("refused"):
        return {"result": ("daily",)}, receipt
    if receipt is None or receipt["count"] == 0:
        prior = {"notices": receipt.get("notices", {})} if receipt else None
        out = _fresh(room, Evidence(prior), _frames_of(room, step, first), step["fail"], step["cancel"])
        replaying = receipt is not None
        receipt = receipt or {"count": 0}
        if out.get("refused"):
            return out, {"count": receipt["count"], "refused": True, "notices": out.get("receipt", {})}
        if out.get("complete"):
            new = {"count": len(out["text"]), "sig": _signature(out["text"]), "notices": out["receipt"]}
            return out, new
        if replaying and out["result"][0] not in ("uncertain", "completed", "cancelled"):
            # A replay without a refusal must verify a complete reply; a 502 stays the read's own error.
            return {"result": ("failed",)}, receipt
        return out, receipt
    # A saved range: replay it, bounded to its count.
    ev = Evidence({"notices": receipt.get("notices", {})})
    raw, failed = room.read(POST, step["fail"])
    cancelled = step["cancel"] and bool(room.after(POST))
    if failed:
        if raw:
            ev.read(raw, limit=receipt["count"])
        kind, _n, notices = ev.outcome()
        if kind == "refused":
            receipt = {**receipt, "refused": True, "notices": {**receipt["notices"], **notices}}
        result = "cancelled" if cancelled else "daily" if kind == "refused" else "failed"
        return {"result": (result,)}, receipt
    text = ev.read(raw, limit=receipt["count"])[: receipt["count"]]
    if len(text) == receipt["count"] and _signature(text) == receipt["sig"]:
        ev.confirm()
    kind, _n, notices = ev.outcome()
    if kind == "refused":
        receipt = {**receipt, "refused": True, "notices": {**receipt["notices"], **notices}}
    if cancelled:
        return {"result": ("cancelled",)}, receipt
    if kind == "refused":
        return {"result": ("daily",)}, receipt
    if len(text) != receipt["count"]:
        return {"result": ("failed",)}, receipt
    if kind == "uncertain":
        return {"result": ("uncertain",)}, receipt
    if not _ids_ok(text) or _signature(text) != receipt["sig"]:
        return {"result": ("failed",)}, receipt
    return {"result": ("completed", _text(text))}, receipt


def _frames_of(room: Room, step: dict[str, Any], first: bool) -> list[list[dict[str, Any]]]:
    """The pushes a run receives: the case's frames at its post, a retry's own frames at its lookup. A
    replay of a saved range never reads live state (section 3, historical replay)."""
    return room.case["frames"] if first else step.get("frames", [])


def _coordinator(room: Room, step: dict[str, Any]) -> tuple[str, ...]:
    """The dots coordinator (section 3, former coordinator rule): waits from a moving cursor, one evidence
    object, the verdict before any report, the first report wins, else the deadline."""
    ev = Evidence()
    for frame in room.case["frames"]:
        for notice in push_notices(frame, "coordinator"):
            ev.push(notice)
    cursor = POST
    fail = step["fail"]
    if step["cancel"] and room.after(POST):
        return ("cancelled",)
    seen: set[tuple[str, int]] = set()
    while True:
        raw, failed = room.read(cursor, fail)
        if failed:
            # The read fails over to polling: the delivered pages count, then the read is repeated.
            if raw:
                ev.read(raw, waiting=True, cursor=cursor)
            raw, _ = room.read(cursor, None)
        fail = None
        text = ev.read(raw, waiting=True, cursor=cursor)
        kind, _notices, _receipt = ev.outcome()
        if kind == "refused":
            return ("daily",)
        if kind == "uncertain":
            return ("uncertain",)
        for g in text:
            if g.rep.get("id"):
                cursor = g.rep["id"]
            if answer_row(g.rep) and row_text(g.rep) == REPORT:
                return ("completed", "a\nok")
        state = (cursor, len(ev.items))
        if state in seen:
            return ("failed",)
        seen.add(state)


def expect(case: dict[str, Any], consumer: str) -> list[tuple[str, ...]]:
    """The design's outcome of each run of `case` through `consumer`."""
    room = Room(case)
    if consumer == "dots":
        return [_coordinator(room, case["steps"][0])]
    results: list[tuple[str, ...]] = []
    receipt: dict[str, Any] | None = None
    memory: dict[int, tuple[str, ...]] = {}
    first = True
    for step in case["steps"]:
        if "mutate" in step:
            ops = step["mutate"]
            room.rows = apply_mutations(room.rows, [op for op in ops if op[0] != "corrupt"], room.original)
            if any(op[0] == "corrupt" for op in ops) and receipt is not None:
                receipt = {**receipt, "corrupt": True}
            continue
        if not case["keyed"]:
            out = _fresh(room, Evidence(), _frames_of(room, step, first), step["fail"], step["cancel"])
            results.append(out["result"])
            first = False
            continue
        cached = memory.get(step["run"]) if consumer in CACHING else None
        if (
            cached
            and cached[0] == "completed"
            and receipt is not None
            and not receipt.get("refused")
            and not receipt.get("corrupt")
        ):
            results.append(cached)
            continue
        out, receipt = _keyed_run(room, step, receipt, first)
        first = False
        results.append(out["result"])
        memory[step["run"]] = out["result"]
    return results


def notices_of(case: dict[str, Any]) -> list[str] | None:
    """The delegation manager's notice codes for a single unkeyed run (first-observed order is timing
    dependent across transports, so callers compare them as a set)."""
    if case["keyed"] or len(case["steps"]) != 1:
        return None
    room = Room(case)
    step = case["steps"][0]
    if step["fail"] or step["cancel"]:
        return None
    ev = Evidence()
    out = _fresh(room, ev, case["frames"], None, False)
    return out.get("notices") if out["result"][0] in ("completed", "daily") else None


def coverage(cases: list[dict[str, Any]]) -> dict[str, int]:
    """How often each dimension of the input space occurs in `cases`."""
    out: dict[str, int] = {}

    def add(name: str, hit: Any = True) -> None:
        if hit:
            out[name] = out.get(name, 0) + 1

    for case in cases:
        rows, steps = case["rows"], case["steps"]
        runs = [s for s in steps if "run" in s]
        ids = [r.get("id") for r in rows]
        add("cases")
        add("paginated", case["page"])
        add("overlapping pages", case["overlap"])
        add("read failure 504", any(s.get("fail") and s["fail"][1] == 504 for s in runs))
        add("read failure 502", any(s.get("fail") and s["fail"][1] == 502 for s in runs))
        add("read failure after page one", any(s.get("fail") and s["fail"][0] > 0 for s in runs))
        add("cancelled failed read", any(s.get("cancel") and s.get("fail") for s in runs))
        roots = [
            obj.get(k)
            for r in rows
            for obj in (r, r.get("reply_to"))
            if isinstance(obj, dict)
            for k in ("root_message_id", "reply_root_message_id")
        ]
        for typ in (list, dict):
            add(f"{typ.__name__} root", any(isinstance(root, typ) and root for root in roots))
        add("cancellation", any(s.get("cancel") for s in runs))
        add("keyed", case["keyed"])
        add("keyed retries", len(runs) > 1)
        add("retry on another manager", len({s["run"] for s in runs}) > 1)
        add("retry pushes", any(s.get("frames") for s in runs[1:]))
        ops = [op[0] for s in steps if "mutate" in s for op in s["mutate"]]
        for op in ("code", "delete", "remove", "append", "restore", "corrupt"):
            add("mutation " + op, op in ops)
        add("stamped edit", any(op[0] == "code" and op[3] for s in steps if "mutate" in s for op in s["mutate"]))
        add("id-less row", any(not (isinstance(i, str) and i.strip()) for i in ids))
        add("blank id", any(i == "" for i in ids))
        valid = [i for i in ids if isinstance(i, str) and i.strip()]
        add("copies of one id", len(valid) != len(set(valid)))
        add("deleted copy", any(r.get("deleted_at") for r in rows))
        add("system row", any(r.get("role") == "system" and not _is_error(r) for r in rows))
        add("message_error row", any(_is_error(r) for r in rows))
        add("user row", any(r.get("account_user_id") == "u-me" for r in rows))
        add(
            "rows out of creation order",
            [_time(r.get("created_at")) for r in rows] != sorted(_time(r.get("created_at")) for r in rows),
        )
        add("equal creation times", len({r.get("created_at") for r in rows}) < len(rows))
        refs = [references(r) for r in rows]
        add("reply to post", any(p == POST for p, _, _ in refs))
        add("unreferenced", any(unreferenced(r) for r in rows))
        add(
            "null or blank reference",
            any(r.get(k, 0) in (None, "", "  ") for r in rows for k in ("reply_to", "reply_to_message_id")),
        )
        add("chained reply", any(isinstance(p, str) and p.startswith("r") for p, _, _ in refs))
        add("contradictory references", any(not c for _, _, c in refs))
        add("foreign reference", any(p == OTHER for p, _, _ in refs))
        codes = [notice_code(r) for r in rows]
        add("daily row", DAILY in codes)
        add("throughput row", THRU in codes)
        add("informational row", INFO in codes)
        add("top-level daily (ignored)", any(r.get("server_notice") == DAILY and notice_code(r) != DAILY for r in rows))
        add(
            "padded code",
            any(
                isinstance(r.get("message_metadata", {}).get("server_notice"), str)
                and r["message_metadata"]["server_notice"] != r["message_metadata"]["server_notice"].strip()
                for r in rows
            ),
        )
        frames = case["frames"] + [f for s in runs for f in s.get("frames", [])]
        objs = [o for f in frames for o in f]
        add("pushes", objs)
        add("multi-frame pushes", len(case["frames"]) > 1)
        add("nested envelopes", any(isinstance(o["payload"].get("payload"), dict) for o in objs))
        types = {(o["payload"].get("payload") or o["payload"]).get("type") for o in objs}
        for t in (MESSAGE_ADD, MESSAGE_UPDATE, HEARTBEAT, LIVE_ERROR, OTHER_EVENT, LIVE_STATE):
            add("push " + t, t in types)
        flat = json.dumps(objs)
        add("push in a foreign room", FOREIGN_ROOM in flat)
        add("pushed message_error", "message_error" in flat)
        add("pushed daily", DAILY in flat)
    return out
