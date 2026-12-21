# SPDX-License-Identifier: 0BSD
"""One verdict for a Dot room turn, shared by every path that reports one.

The delegation manager, project sessions, the HTTP routes that use them, the dots coordinator, keyed
replay and the read-only waits all collect evidence for a post in a `TurnEvidence` and take the
outcome from `TurnEvidence.outcome()`. No path picks "the first reply" or "the first notice" itself.
The input shapes and their verdicts are listed in the design checklist (REFUSAL-DESIGN.md).

References. JSON null, an empty or blank string and an empty object are absent. Every present spelling
of the parent (`reply_to`, `reply_to_message_id`) and of the root (`reply_root_message_id`,
`root_message_id`, inside `reply_to` too) must agree; a disagreement makes the message unlinked.

Membership. The post identity is our post's message ID, never a pagination cursor. A message is linked
when it replies to the post, names no parent and has the post as its root, or replies to one of this
turn's accepted Dot replies with the post or no root as its root. Reply text keeps the established
boundary rule. Notice evidence also counts every linked Dot or system row anywhere in the read,
resolved against the final accepted set, and every pushed notice that is linked or names no reference.

Precedence. A verified daily refusal beats any answer for the same post. Contradictory copies of one
message never certify success: without a verified refusal they give the typed uncertain result.
Otherwise the turn's own completion rule stands.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from . import dot_limits
from .backend import ROOM_MESSAGE_FIELDS, room_message_time
from .errors import BridgeError
from .messages import NOTICE_COPIES, TIED_COPIES, is_from_dot, is_message_error, notice_code

DAILY = dot_limits.DAILY
UNCERTAIN = "room_outcome_uncertain"
UNCERTAIN_MESSAGE = "The room returned contradictory notices for this turn. Read the room before retrying."
# Results whose reply text is never published.
WITHHELD = frozenset({DAILY, UNCERTAIN})
ANSWER, REFUSED, UNSURE = "answer", "refused", "uncertain"
LINKED, UNREFERENCED, FOREIGN = "linked", "unreferenced", "foreign"
REFERENCE_KEYS = ("reply_to", "reply_to_message_id", "reply_root_message_id", "root_message_id")
# One process-wide observation order for REST reads and pushes: notices are listed first-observed first.
_SEQ = itertools.count(1)


def next_seq() -> int:
    return next(_SEQ)


# --- References and linkage ----------------------------------------------------------------------------------


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple)):
        return bool(value)
    return True


def references(message: dict[str, Any]) -> tuple[Any, Any, bool]:
    """(parent, root, consistent). Absent spellings are skipped; present ones must agree."""
    target = message.get("reply_to")
    parents = [message.get("reply_to_message_id")]
    roots = [message.get("reply_root_message_id"), message.get("root_message_id")]
    if isinstance(target, dict):
        parents.extend((target.get("message_id"), target.get("id")))
        roots.extend((target.get("reply_root_message_id"), target.get("root_message_id")))
    else:
        parents.append(target)
    parents = [p for p in parents if _present(p)]
    roots = [r for r in roots if _present(r)]
    consistent = all(p == parents[0] for p in parents) and all(r == roots[0] for r in roots)
    return (parents[0] if parents else None), (roots[0] if roots else None), consistent


def _chained(parent: Any, root: Any, post: str, accepted: set[str]) -> bool:
    # A reply to one of this turn's linked rows, rooted at the post, at one of those rows, or naming no root.
    return (
        isinstance(parent, str)
        and parent in accepted
        and (root is None or root == post or (isinstance(root, str) and root in accepted))
    )


def linkage(message: dict[str, Any], post: str, accepted: set[str]) -> str:
    """LINKED, UNREFERENCED (no parent and no root) or FOREIGN (another target, or contradictory)."""
    parent, root, consistent = references(message)
    if not consistent:
        return FOREIGN
    if parent is None and root is None:
        return UNREFERENCED
    rooted = parent is None and (root == post or (isinstance(root, str) and root in accepted))
    if post and (parent == post or rooted or _chained(parent, root, post, accepted)):
        return LINKED
    return FOREIGN


def explicitly_linked(message: dict[str, Any], post: str, accepted: set[str]) -> bool:
    return linkage(message, post, accepted) == LINKED


def matches(
    message: dict[str, Any],
    root: str,
    accepted: set[str],
    *,
    scoped: bool,
    legacy_direct: bool,
    direct_to: str | None = None,
) -> bool:
    """The reply-text rule: explicit linkage, or no references at all when the search is not scoped.

    A chained reply names the post as its root, as in 0.1.16. `direct_to` is a waiting reader's cursor when
    it is an accepted reply of this turn: a direct reply to it with no root also matches (the former
    coordinator rule, which read from its last accepted message).
    """
    parent, named_root, consistent = references(message)
    if not consistent:
        return False
    if parent is None:
        return named_root == root or (not scoped and named_root is None)
    if parent == root:
        # Legacy callers may send a direct reply inside an older thread.
        return named_root is None or named_root == root or legacy_direct
    if direct_to is not None and parent == direct_to and named_root in (None, direct_to):
        return True
    return isinstance(parent, str) and parent in accepted and named_root == root


def answer_row(
    row: dict[str, Any],
    author_map: dict[str, str],
    dot_name: str,
    from_dot: Callable[[dict[str, Any], dict[str, str], str], bool] = is_from_dot,
) -> bool:
    """A row that may supply the Dot's answer. A system row is evidence only, whatever its author fields."""
    return row.get("role") != "system" and from_dot(row, author_map, dot_name)


# --- Typed notices -------------------------------------------------------------------------------------------


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _message_key(mid: str) -> str:
    return _hash("m:" + mid)


def _ref(value: Any) -> str | None:
    # A non-string target is foreign: keep it, in a form that never equals a message ID.
    if value is None or isinstance(value, str):
        return value
    return "\0" + json.dumps(value, sort_keys=True, default=str)


@dataclass(frozen=True)
class PushNotice:
    """A typed notice received over the WebSocket. Equal values are one retransmitted event."""

    code: str
    message_id: str | None = None
    parent: str | None = None
    root: str | None = None
    consistent: bool = True
    # The room of the envelope that owns this notice (its message's room, else the envelope's, else the event's).
    room: str | None = None
    # When the notice was first observed (next_seq); not part of its identity.
    seq: int = field(default=0, compare=False)

    @property
    def key(self) -> str:
        if self.message_id:
            return _message_key(self.message_id)
        return _hash("p:" + json.dumps([self.code, self.parent, self.root, self.consistent]))

    def linked(self, post: str, accepted: set[str]) -> bool:
        if not self.consistent:
            return False
        if self.parent is None and self.root is None:
            # A push naming no target arrived while our turn held the room: it is ours, as in 0.1.16.
            return True
        return bool(post) and (
            self.parent == post
            or (self.parent is None and (self.root == post or (isinstance(self.root, str) and self.root in accepted)))
            or _chained(self.parent, self.root, post, accepted)
        )


def push_notice(code: str, payload: dict[str, Any], room: str | None = None) -> PushNotice:
    """The notice of one pushed message. `payload` is the message object, or an envelope holding it."""
    message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    return _owner_notice(code, message, room)


def _owner_notice(code: str, message: dict[str, Any], room: str | None) -> PushNotice:
    mid = message.get("id")
    parent, root, consistent = references(message)
    mid = mid if isinstance(mid, str) and mid.strip() else None
    return PushNotice(code, mid, _ref(parent), _ref(root), consistent, room)


def _room_of(obj: dict[str, Any]) -> str | None:
    room = obj.get("room_id") or obj.get("messaging_room_id")
    return str(room) if room is not None and room != "" else None


def envelope_notices(*envelopes: Any, room: str | None = None) -> tuple[PushNotice, ...]:
    """Typed notices of one decoded WebSocket event, given its envelopes outermost first.

    Each envelope owns its `message` object when it has one, else itself, and the notice keeps that
    owner's ID, references and room (the message's room, else the envelope's, else `room`, the event's).
    The code comes from `messages.notice_code`, the rule REST rows use. An envelope-level `server_notice`
    beside a nested message counts only for codes other than the daily refusal, as in 0.1.16. A filtered
    `message_error` owner carries no notice, as its REST row does not. Every envelope is read: an inner
    notice never hides an outer one.
    """
    out: list[PushNotice] = []
    for envelope in envelopes:
        if not isinstance(envelope, dict):
            continue
        message = envelope.get("message") if isinstance(envelope.get("message"), dict) else envelope
        if is_message_error(message):
            continue
        code = notice_code(message)
        if code is None and message is not envelope:
            code = notice_code({"server_notice": envelope.get("server_notice")})
        if code:
            owner_room = _room_of(message) or (_room_of(envelope) if message is not envelope else None) or room
            notice = _owner_notice(code, message, owner_room)
            if notice not in out:
                out.append(notice)
    return tuple(out)


def stamped(notice: PushNotice) -> PushNotice:
    """The notice with its first-observed order, for a reader that records it now."""
    return notice if notice.seq else replace(notice, seq=next_seq())


def primary_code(codes: Any) -> str | None:
    codes = [c for c in codes if c]
    return DAILY if DAILY in codes else next(iter(codes), None)


# --- Evidence ------------------------------------------------------------------------------------------------


@dataclass
class _Item:
    """Everything observed for one notice message."""

    # REST reads in order: (edit stamp, the typed codes of the tied copies at that stamp).
    reads: list[tuple[float, frozenset[str | None]]] = field(default_factory=list)
    pushed: list[str] = field(default_factory=list)
    prior: str | None = None
    # First-observed order (next_seq; -1 for a receipt item, 0 for none yet).
    seq: int = 0

    def copy(self) -> _Item:
        return _Item(list(self.reads), list(self.pushed), self.prior, self.seq)

    def verdict(self) -> tuple[str | None, bool, bool]:
        """(code, daily, conflict).

        A refusal is verified by a push, by the saved receipt, or by a REST read whose tied copies all say
        daily. Only a strictly newer REST edit carrying another typed code removes a REST-verified refusal;
        dropped metadata, an equal stamp or a deletion never does. Copies at the newest stamp that disagree
        are a conflict.
        """
        newest: tuple[float, frozenset[str | None]] | None = None
        for read in self.reads:
            if newest is None or read[0] >= newest[0]:
                newest = read
        daily_at = max((s for s, codes in self.reads if codes == {DAILY}), default=None)
        removed = daily_at is not None and any(
            s > daily_at and len(codes) == 1 and next(iter(codes)) not in (None, DAILY) for s, codes in self.reads
        )
        if DAILY in self.pushed or self.prior == DAILY or (daily_at is not None and not removed):
            return DAILY, True, False
        if newest is not None and len(newest[1]) > 1:
            return None, False, True
        current = next(iter(newest[1])) if newest is not None else None
        return current or next((c for c in self.pushed if c), None) or self.prior, False, False


@dataclass(frozen=True)
class Outcome:
    kind: str
    notices: tuple[str, ...] = ()

    @property
    def primary(self) -> str | None:
        return primary_code(self.notices)


@dataclass(frozen=True)
class _Group:
    """The copies of one message in one read, at its newest edit stamp."""

    rep: dict[str, Any]
    copies: tuple[dict[str, Any], ...]
    stamp: float
    codes: frozenset[str | None]
    mid: str | None
    # Every raw row of this ID the caller passed. More than one stays visible to the reply-ID check.
    raws: tuple[dict[str, Any], ...] = ()


def _groups(rows: list[Any]) -> tuple[list[_Group], set[str]]:
    """One group per message ID in creation order, parents before children at an equal creation time.

    A deleted copy removes the message from the read. Returns the groups and every ID present.
    """
    updated, created = ROOM_MESSAGE_FIELDS["updated_at"], ROOM_MESSAGE_FIELDS["created_at"]
    by_id: dict[str, list[dict[str, Any]]] = {}
    order: list[list[dict[str, Any]]] = []
    present: set[str] = set()
    for row in rows:
        # A filtered message_error copy is no observation of the message; only its deletion counts.
        if not isinstance(row, dict) or (is_message_error(row) and not row.get("deleted_at")):
            continue
        mid = row.get("id")
        if isinstance(mid, str) and mid.strip():
            present.add(mid)
            if mid in by_id:
                by_id[mid].append(row)
                continue
            by_id[mid] = [row]
            order.append(by_id[mid])
        else:
            order.append([row])
    groups: list[_Group] = []
    for copies in order:
        expanded: list[dict[str, Any]] = []
        for row in copies:
            expanded.append(row)
            expanded.extend(c for c in row.get(TIED_COPIES) or () if isinstance(c, dict))
        if any(c.get("deleted_at") for c in expanded):
            continue
        stamp = max(room_message_time(c.get(updated)) for c in expanded)
        tied = [c for c in expanded if room_message_time(c.get(updated)) == stamp]
        codes: set[str | None] = set()
        for c in tied:
            marked = c.get(NOTICE_COPIES)
            codes |= set(marked) if isinstance(marked, list) else {notice_code(c)}
        mid = tied[0].get("id")
        known = isinstance(mid, str) and mid in present
        groups.append(_Group(tied[0], tuple(tied), stamp, frozenset(codes), mid if known else None, tuple(copies)))
    groups.sort(key=lambda g: room_message_time(g.rep.get(created)))
    out: list[_Group] = []
    i = 0
    while i < len(groups):
        j = i + 1
        when = room_message_time(groups[i].rep.get(created))
        while j < len(groups) and room_message_time(groups[j].rep.get(created)) == when:
            j += 1
        out.extend(_parents_first(groups[i:j]) if j - i > 1 else groups[i:j])
        i = j
    return out, present


def _parents_first(run: list[_Group]) -> list[_Group]:
    ids = {g.mid for g in run if g.mid}
    placed: set[str] = set()
    out: list[_Group] = []
    pending = list(run)
    while pending:
        for k, group in enumerate(pending):
            parents = {p for p in (references(c)[0] for c in group.copies) if isinstance(p, str)}
            if not parents & (ids - placed - {group.mid}):
                out.append(group)
                if group.mid:
                    placed.add(group.mid)
                pending.pop(k)
                break
        else:
            # A reference cycle: keep the remaining creation order.
            out.extend(pending)
            break
    return out


class TurnEvidence:
    """Everything observed for one post: REST reads, pushes and the saved receipt."""

    def __init__(self, post_id: str, prior: dict[str, Any] | None = None) -> None:
        self.post = post_id
        # Reply text accepted for this turn (the boundary rule) ...
        self.accepted: set[str] = set()
        # ... and every Dot reply linked to the post, the parents a chained notice may name.
        self.linked: set[str] = set()
        self._items: dict[str, _Item] = {}
        self._seen: set[str] = set()
        self._pushes: list[PushNotice] = []
        # A replayed range's rows that only its unchanged identity can make ours (confirm_range).
        self._pending: list[_Group] = []
        self._pending_linked: set[str] = set()
        prior = prior or {}
        self._prior_refused = prior.get("refused") is True
        for key, code in prior.get("notices") or ():
            # Receipt items are the earliest observations.
            self._items.setdefault(key, _Item(seq=-1)).prior = code

    def _linked(self, copies: tuple[dict[str, Any], ...], parents: set[str]) -> bool:
        # Every tied copy is judged: one linked copy makes the message ours.
        return any(explicitly_linked(c, self.post, parents) for c in copies)

    def _closure(self, groups: list[_Group], seeds: set[str], eligible: list[tuple[dict[str, Any], ...]]) -> set[str]:
        """Every Dot reply or system row linked to the post through explicit references, from `seeds`, in any
        order. Reply text keeps its own, narrower rule (`matches`)."""
        parents = set(seeds)
        changed = True
        while changed:
            changed = False
            for index, group in enumerate(groups):
                if group.mid and group.mid not in parents and self._linked(eligible[index], parents):
                    parents.add(group.mid)
                    changed = True
        return parents

    def select(
        self,
        rows: list[dict[str, Any]],
        author_map: dict[str, str],
        dot_name: str,
        *,
        waiting: bool = False,
        scoped: bool = False,
        limit: int | None = None,
        cursor: str | None = None,
        from_dot: Callable[[dict[str, Any], dict[str, str], str], bool] = is_from_dot,
    ) -> list[dict[str, Any]]:
        """Return this read's reply rows in creation order and record its notice evidence.

        `limit` is a saved reply range: rows after it are still returned (the caller truncates), but an
        unreferenced row after it is not evidence, and an unreferenced row inside it is evidence only once
        the caller proves the range unchanged (confirm_range). Explicit links count anywhere in the read.
        `cursor` is a waiting reader's pagination cursor; it only matters when it is an accepted reply.
        """
        groups, present = _groups(rows)
        # Re-reading a range repeats its own decisions. Replies before the cursor carry over.
        carried = self.accepted - present
        accepted = set(carried)
        # A waiting reader searches past other threads until its first reply of this wait (0.1.16).
        started = bool(accepted) and not waiting
        # The read position is an accepted reply of this turn even when an overlapping page delivers it again.
        direct_to = cursor if waiting and cursor and cursor != self.post and cursor in self.accepted else None
        dot_rows = [answer_row(g.rep, author_map, dot_name, from_dot) for g in groups]
        kept: list[dict[str, Any]] = []
        text: dict[int, bool] = {}
        fresh: set[str] = set()

        for index, group in enumerate(groups):
            row, dot_row = group.rep, dot_rows[index]
            system = row.get("role") == "system"
            if not dot_row and not system:
                break
            if system and not waiting:
                # A system row inside the reply window is this turn's notice evidence, never its text, as an
                # unreferenced Dot reply or push is (0.1.16 counted it).
                if matches(row, self.post, accepted, scoped=scoped, legacy_direct=False, direct_to=None):
                    text[index] = limit is None or len(kept) < limit
                    if text[index] and group.mid:
                        # Like an unreferenced reply in the window, it is a row a chained notice may name.
                        fresh.add(group.mid)
                continue
            legacy = waiting and not scoped and not started
            if matches(row, self.post, accepted, scoped=scoped, legacy_direct=legacy, direct_to=direct_to):
                in_range = limit is None or len(kept) < limit
                # Raw duplicates of one ID stay in the text rows: the caller rejects them as ambiguous.
                kept.extend(group.raws if len(group.raws) > 1 else (row,))
                text[index] = in_range
                if dot_row:
                    started = True
                    if in_range and group.mid:
                        accepted.add(group.mid)
                if in_range and group.mid:
                    fresh.add(group.mid)
                continue
            # A waiting reader can encounter another thread before its first reply.
            if dot_row and not (waiting and not started):
                break

        provisional = limit is not None
        prior_linked = self.linked - present
        evidence = [
            tuple(c for c in g.copies if c.get("role") == "system" or from_dot(c, author_map, dot_name)) for g in groups
        ]
        firm = self._closure(groups, carried | prior_linked | (set() if provisional else fresh), evidence)
        everything = self._closure(groups, firm | fresh, evidence) if provisional else firm
        pending: list[_Group] = []
        for index, group in enumerate(groups):
            in_range = text.get(index, False)
            if self._linked(evidence[index], firm) or (in_range and not provisional):
                self._observe(group)
            elif in_range or self._linked(evidence[index], everything):
                pending.append(group)
        self.accepted = accepted
        self.linked = firm
        self._pending, self._pending_linked = pending, everything
        return kept

    def confirm_range(self) -> None:
        """The replayed range is unchanged: its unreferenced rows are this turn's, as when it was saved."""
        for group in self._pending:
            self._observe(group)
        self.linked |= self._pending_linked
        self._pending, self._pending_linked = [], set()

    def _observe(self, group: _Group) -> None:
        if group.mid:
            key = _message_key(group.mid)
        else:
            created = str(group.rep.get(ROOM_MESSAGE_FIELDS["created_at"]))
            content = group.rep.get("content") or group.rep.get("text")
            # Equal-time notices can name different parents or roots. Normalize the
            # reference spellings so rereading the same row still counts it once.
            identity = [created, sorted(group.codes, key=str), content]
            parent, root, _ = references(group.rep)
            if parent is not None or root is not None:
                identity.extend((parent, root))
            key = _hash("r:" + json.dumps(identity, sort_keys=True))
        self._seen.add(key)
        if key not in self._items and group.codes == {None}:
            return
        item = self._items.setdefault(key, _Item())
        item.seq = item.seq or next_seq()
        item.reads.append((group.stamp, group.codes))

    def add_messages(self, messages: list[dict[str, Any]]) -> None:
        """Record normalized messages a wait returned. A message already read raw keeps that verdict."""
        for message in messages:
            mid, code = message.get("id"), message.get("server_notice")
            if not (isinstance(code, str) and code):
                continue
            if isinstance(mid, str) and mid.strip() and _message_key(mid) in self._seen:
                continue
            group = _Group(message, (message,), -1.0, frozenset({code}), mid if isinstance(mid, str) else None)
            self._observe(group)

    def add_push(self, notice: PushNotice) -> None:
        if notice.code and notice not in self._pushes:
            self._pushes.append(stamped(notice))

    def _merged(self) -> dict[str, _Item]:
        merged = {key: item.copy() for key, item in self._items.items()}
        for push in self._pushes:
            # Linkage is judged at verdict time: a push may reply to a reply linked later.
            if push.linked(self.post, self.linked):
                item = merged.setdefault(push.key, _Item())
                item.pushed.append(push.code)
                item.seq = min(item.seq, push.seq) if item.seq else push.seq
        # Receipt items first, then first-observed order.
        return dict(sorted(merged.items(), key=lambda kv: kv[1].seq))

    def _verdicts(self) -> list[tuple[str, str | None, bool, bool]]:
        return [(key, *item.verdict()) for key, item in self._merged().items()]

    def outcome(self) -> Outcome:
        verdicts = self._verdicts()
        notices = [code for _key, code, daily, conflict in verdicts if code and not conflict]
        refused = self._prior_refused or any(daily for _key, _code, daily, _conflict in verdicts)
        if refused and DAILY not in notices:
            notices.append(DAILY)
        if refused:
            return Outcome(REFUSED, tuple(notices))
        if any(conflict for *_rest, conflict in verdicts):
            return Outcome(UNSURE, tuple(notices))
        return Outcome(ANSWER, tuple(notices))

    def receipt(self) -> dict[str, Any]:
        """What a keyed receipt saves so that recovery reaches the same verdict. Hashes, never raw IDs."""
        verdicts = self._verdicts()
        notices = [[key, code] for key, code, _daily, conflict in verdicts if code and not conflict]
        out: dict[str, Any] = {"notices": notices} if notices else {}
        if self._prior_refused or any(daily for _key, _code, daily, _conflict in verdicts):
            out["refused"] = True
        return out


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
        and isinstance(prior.get("refused", False), bool)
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
