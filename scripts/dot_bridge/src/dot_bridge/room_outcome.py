# SPDX-License-Identifier: 0BSD
"""One verdict for a Dot room turn, shared by every path that reports one.

The delegation manager, project sessions, the HTTP routes that use them, the dots coordinator, keyed
replay and the read-only waits all collect evidence for a post in a `TurnEvidence` and take the
outcome from `TurnEvidence.outcome()`. No path picks "the first reply" or "the first notice" itself.

Membership. The post identity is our post's message ID, never a pagination cursor. Reply text keeps
the established boundary rule: creation order, ending at the next user message or at a Dot message
in another thread. Notice evidence also counts every Dot or system row that explicitly replies to
the post anywhere in the read, and every pushed notice that references the post or nothing at all.

Precedence. A verified daily refusal beats any answer for the same post. Contradictory copies of one
message in a single read never certify success: without a verified refusal they give the typed
uncertain result. Otherwise the turn's own completion rule stands.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import dot_limits
from .backend import ROOM_MESSAGE_FIELDS, room_message_time
from .errors import BridgeError
from .messages import NOTICE_COPIES, is_from_dot, notice_code

DAILY = dot_limits.DAILY
UNCERTAIN = "room_outcome_uncertain"
UNCERTAIN_MESSAGE = "The room returned contradictory notices for this turn. Read the room before retrying."
# Results whose reply text is never published.
WITHHELD = frozenset({DAILY, UNCERTAIN})
ANSWER, REFUSED, UNSURE = "answer", "refused", "uncertain"
REFERENCE_KEYS = ("reply_to", "reply_to_message_id", "reply_root_message_id", "root_message_id")


def _references(message: dict[str, Any]) -> tuple[Any, Any, bool]:
    """(parent, root, consistent). Never let one spelling silently override a contradictory one."""
    target = message.get("reply_to")
    parents = [message.get("reply_to_message_id")]
    roots = [message.get("reply_root_message_id"), message.get("root_message_id")]
    if isinstance(target, dict):
        parents.extend((target.get("message_id"), target.get("id")))
        roots.extend((target.get("reply_root_message_id"), target.get("root_message_id")))
    else:
        parents.append(target)
    parent = next((p for p in parents if p), None)
    root = next((r for r in roots if r), None)
    consistent = not (any(p and p != parent for p in parents) or any(r and r != root for r in roots))
    return parent, root, consistent


def matches(message: dict[str, Any], root: str, accepted: set[str], *, scoped: bool, legacy_direct: bool) -> bool:
    """The reply-text rule: explicit linkage, or no references at all when the search is not scoped."""
    parent, named_root, consistent = _references(message)
    if not consistent:
        return False
    if parent is None:
        return named_root == root or (not scoped and named_root is None)
    if parent == root:
        # Legacy callers may send a direct reply inside an older thread.
        return named_root in (None, root) or legacy_direct
    return isinstance(parent, str) and parent in accepted and named_root == root


def explicitly_linked(message: dict[str, Any], post: str, accepted: set[str]) -> bool:
    """A direct reply to the post, a reply rooted at it, or a reply to one of its accepted Dot replies."""
    parent, root, consistent = _references(message)
    if not consistent or not post:
        return False
    if parent == post:
        return True
    if parent is None:
        return root == post
    return isinstance(parent, str) and parent in accepted and root == post


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _message_key(mid: str) -> str:
    return _hash("m:" + mid)


@dataclass(frozen=True)
class PushNotice:
    """A typed notice received over the WebSocket. Equal values are one retransmitted event."""

    code: str
    message_id: str | None = None
    references: str = "{}"

    @property
    def key(self) -> str:
        if self.message_id:
            return _message_key(self.message_id)
        return _hash("p:" + self.code + ":" + self.references)

    def linked(self, post: str, accepted: set[str]) -> bool:
        refs = json.loads(self.references)
        # A push without references arrived while our turn held the room: it is ours, as in 0.1.16.
        return not refs or explicitly_linked(refs, post, accepted)


def push_notice(code: str, payload: dict[str, Any]) -> PushNotice:
    message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    mid = message.get("id")
    refs = {key: message[key] for key in REFERENCE_KEYS if key in message}
    return PushNotice(
        code,
        mid if isinstance(mid, str) and mid.strip() else None,
        json.dumps(refs, sort_keys=True, default=str),
    )


@dataclass
class _Item:
    code: str | None = None
    stamp: float = -1.0
    daily: bool = False
    conflict: bool = False


@dataclass(frozen=True)
class Outcome:
    kind: str
    notices: tuple[str, ...] = ()

    @property
    def primary(self) -> str | None:
        return DAILY if DAILY in self.notices else next(iter(self.notices), None)


class TurnEvidence:
    """Everything observed for one post: REST reads, pushes and the saved receipt."""

    def __init__(self, post_id: str, prior: dict[str, Any] | None = None) -> None:
        self.post = post_id
        self.accepted: set[str] = set()
        self._items: dict[str, _Item] = {}
        self._pushes: list[PushNotice] = []
        prior = prior or {}
        self._prior_refused = prior.get("refused") is True
        for key, code in prior.get("notices") or ():
            item = self._items.setdefault(key, _Item())
            item.code = code
            item.daily = item.daily or code == DAILY

    def select(
        self,
        rows: list[dict[str, Any]],
        author_map: dict[str, str],
        dot_name: str,
        *,
        waiting: bool = False,
        scoped: bool = False,
        from_dot: Callable[[dict[str, Any], dict[str, str], str], bool] = is_from_dot,
    ) -> list[dict[str, Any]]:
        """Return this read's reply rows in creation order and record its notice evidence."""
        created = ROOM_MESSAGE_FIELDS["created_at"]
        ordered = sorted((m for m in rows if isinstance(m, dict)), key=lambda m: room_message_time(m.get(created)))
        copies = _copies(ordered)
        present = {m.get("id") for m in ordered if isinstance(m.get("id"), str)}
        # Re-reading a range repeats its own decisions. Replies before the cursor carry over.
        accepted = self.accepted - present
        started = bool(accepted)
        noted: set[Any] = set()
        kept: list[dict[str, Any]] = []
        stopped = False

        def note(row: dict[str, Any]) -> None:
            mid = row.get("id")
            ident = mid if isinstance(mid, str) else id(row)
            if ident not in noted:
                noted.add(ident)
                self._observe(row, copies.get(mid) if isinstance(mid, str) else None)

        for row in ordered:
            if row.get("deleted_at"):
                continue
            dot_row = from_dot(row, author_map, dot_name)
            system = not dot_row and row.get("role") == "system"
            if not stopped:
                if not dot_row and not system:
                    stopped = True
                elif not (system and not waiting):
                    legacy = waiting and not scoped and not started
                    if matches(row, self.post, accepted, scoped=scoped, legacy_direct=legacy):
                        kept.append(row)
                        note(row)
                        mid = row.get("id")
                        if dot_row:
                            started = True
                            if isinstance(mid, str) and mid.strip():
                                accepted.add(mid)
                        continue
                    # A scoped search can encounter another thread before its first reply.
                    if dot_row and not (waiting and not started):
                        stopped = True
            if (dot_row or system) and explicitly_linked(row, self.post, accepted):
                note(row)
        self.accepted = accepted
        return kept

    def _observe(self, row: dict[str, Any], codes: set[str | None] | None) -> None:
        codes = codes if codes is not None else {notice_code(row)}
        mid = row.get("id")
        if isinstance(mid, str) and mid.strip():
            key = _message_key(mid)
        else:
            key = _hash("r:" + str(row.get(ROOM_MESSAGE_FIELDS["created_at"])) + ":" + str(notice_code(row)))
        item = self._items.get(key)
        if item is None:
            if codes == {None}:
                return
            item = self._items[key] = _Item()
        if len(codes) > 1:
            item.conflict = True
            return
        code = next(iter(codes))
        stamp = room_message_time(row.get(ROOM_MESSAGE_FIELDS["updated_at"]))
        if stamp >= item.stamp:
            item.code, item.stamp = code, stamp
        item.daily = item.daily or code == DAILY

    def add_messages(self, messages: list[dict[str, Any]]) -> None:
        """Record normalized messages a wait returned for this turn (their typed rule is already applied)."""
        for message in messages:
            code = message.get("server_notice")
            if isinstance(code, str) and code:
                self._observe({"id": message.get("id"), "message_metadata": {"server_notice": code}}, None)

    def add_push(self, notice: PushNotice) -> None:
        if notice.code and notice not in self._pushes:
            self._pushes.append(notice)

    def _merged(self) -> dict[str, _Item]:
        merged = {key: _Item(item.code, item.stamp, item.daily, item.conflict) for key, item in self._items.items()}
        for push in self._pushes:
            if not push.linked(self.post, self.accepted):
                continue
            if push.message_id is None and any(
                push.code in (item.code, DAILY if item.daily else None) for item in merged.values()
            ):
                # A push without a message identity repeats a notice already known for this post.
                continue
            item = merged.setdefault(push.key, _Item())
            if item.code is None:
                item.code = push.code
            item.daily = item.daily or push.code == DAILY
        return merged

    def outcome(self) -> Outcome:
        merged = self._merged()
        notices = [DAILY if item.daily else item.code for item in merged.values() if _counted(item)]
        refused = self._prior_refused or any(item.daily for item in merged.values())
        if refused and DAILY not in notices:
            notices.append(DAILY)
        if refused:
            return Outcome(REFUSED, tuple(notices))
        if any(item.conflict for item in merged.values()):
            return Outcome(UNSURE, tuple(notices))
        return Outcome(ANSWER, tuple(notices))

    def receipt(self) -> dict[str, Any]:
        """What a keyed receipt saves so that recovery reaches the same verdict. Hashes, never raw IDs."""
        merged = self._merged()
        notices = [[key, DAILY if item.daily else item.code] for key, item in merged.items() if _counted(item)]
        out: dict[str, Any] = {"notices": notices} if notices else {}
        if self._prior_refused or any(item.daily for item in merged.values()):
            out["refused"] = True
        return out


def _counted(item: _Item) -> bool:
    return item.daily or (not item.conflict and bool(item.code))


def _copies(rows: list[dict[str, Any]]) -> dict[str, set[str | None]]:
    """Typed notices of the newest copies of each message ID in one read."""
    updated = ROOM_MESSAGE_FIELDS["updated_at"]
    newest: dict[str, tuple[float, set[str | None]]] = {}
    for row in rows:
        mid = row.get("id")
        if not isinstance(mid, str) or row.get("deleted_at"):
            continue
        stamp = room_message_time(row.get(updated))
        marked = row.get(NOTICE_COPIES)
        codes = set(marked) if isinstance(marked, list) else {notice_code(row)}
        held = newest.get(mid)
        if held is None or stamp > held[0]:
            newest[mid] = (stamp, codes)
        elif stamp == held[0]:
            held[1].update(codes)
    return {mid: codes for mid, (_stamp, codes) in newest.items()}


def valid_receipt(prior: Any) -> bool:
    if not isinstance(prior, dict):
        return False
    notices = prior.get("notices", [])
    return (
        isinstance(notices, list)
        and all(
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) and v for v in pair)
            for pair in notices
        )
        and prior.get("refused", False) in (True, False)
    )


def apply(result: Any, outcome: Outcome) -> Any:
    """Set a room turn result's notices and enforce the precedence. Clocks are not touched here."""
    result.server_notices = list(outcome.notices)
    result.server_notice = outcome.primary
    if outcome.kind == REFUSED and result.status != "cancelled":
        result.status, result.complete = "failed", False
        result.error_code, result.error = DAILY, dot_limits.DAILY_MESSAGE
    elif outcome.kind == UNSURE and result.status == "completed":
        result.status, result.complete = "failed", False
        result.error_code, result.error = UNCERTAIN, UNCERTAIN_MESSAGE
    return result


def raise_for(outcome: Outcome) -> None:
    """The coordinator's verdict before it accepts any report."""
    if outcome.kind == REFUSED:
        raise BridgeError(dot_limits.DAILY_MESSAGE, code=DAILY)
    if outcome.kind == UNSURE:
        raise BridgeError(UNCERTAIN_MESSAGE, code=UNCERTAIN)
