# SPDX-License-Identifier: 0BSD
"""Which room messages belong to one Dot turn, and whether Dot refused that turn.

The delegation manager, project sessions, the HTTP routes behind them, keyed replay and the room
coordinator all collect what they see for a post in one `TurnEvidence` and ask it `refused`. No path
decides from the first notice or the first reply.

A message belongs to the turn when it replies to our post, or to a reply of this turn inside our thread.
A message that names no target belongs to it too while the turn's text window is open. A typed daily
refusal on any of these messages refuses the turn, whatever answer or notice came before or after it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .backend import ROOM_MESSAGE_FIELDS, room_message_time
from .dot_limits import DAILY
from .messages import notice_code

References = tuple[str | None, str | None]


def references(message: dict[str, Any]) -> References | None:
    """The message's (parent, root). Null and empty mean absent. None: two spellings disagree."""
    target = message.get("reply_to")
    parents = [message.get("reply_to_message_id")]
    roots = [message.get("reply_root_message_id"), message.get("root_message_id")]
    if isinstance(target, dict):
        parents.extend((target.get("message_id"), target.get("id")))
        roots.extend((target.get("reply_root_message_id"), target.get("root_message_id")))
    else:
        parents.append(target)
    parents, roots = [p for p in parents if p], [r for r in roots if r]
    # Never let one spelling silently override a contradictory reference.
    if any(p != parents[0] for p in parents) or any(r != roots[0] for r in roots):
        return None
    if not all(isinstance(value, str) for value in (*parents[:1], *roots[:1])):
        return None
    return (parents[0] if parents else None), (roots[0] if roots else None)


class TurnEvidence:
    """Everything seen for one post, over all its reads and live events. A refusal never goes away."""

    def __init__(self, post_id: str) -> None:
        self.post = post_id
        # IDs of this turn's Dot messages: a later message may reply to one of them.
        self.ours: set[str] = set()
        self._codes: list[str] = []
        self._pushed: list[tuple[str, References | None]] = []

    def linked(self, refs: References | None) -> bool:
        """An explicit link into this turn."""
        if refs is None:
            return False
        parent, root = refs
        anchors = {self.post, *self.ours}
        return parent == self.post or ((parent or root) in anchors and (root is None or root in anchors))

    def _in_window(
        self, refs: References | None, accepted: set[str], earlier: set[str], *, scoped: bool, older_thread: bool
    ) -> bool:
        """The reply-text rule, for a message before the end of this turn's text window."""
        if refs is None:
            return False
        parent, root = refs
        if parent is None:
            return root == self.post or (not scoped and root is None)
        if parent == self.post:
            # Our post may itself stand inside an older thread.
            return root in (None, self.post) or older_thread
        if parent in earlier:
            return root in (None, self.post, parent)
        return parent in accepted and root == self.post

    def select(
        self,
        rows: list[dict[str, Any]],
        from_dot: Callable[[dict[str, Any]], bool],
        *,
        waiting: bool = False,
        scoped: bool = False,
        replay: bool = False,
    ) -> list[dict[str, Any]]:
        """This read's reply rows in creation order. Records the read's typed notices.

        The chain is resolved anew on each read. A `waiting` reader pages through one turn, so it keeps the
        replies of its earlier reads. On `replay` only an explicit link proves a notice: the message that
        followed the saved range may belong to a later turn.
        """
        created = ROOM_MESSAGE_FIELDS["created_at"]
        earlier = set(self.ours) if waiting else set()
        accepted: set[str] = set()
        kept: list[dict[str, Any]] = []
        started, window = False, True
        for row in sorted((m for m in rows if isinstance(m, dict)), key=lambda m: room_message_time(m.get(created))):
            if row.get("deleted_at"):
                continue
            by_dot = from_dot(row)
            if not by_dot and row.get("role") != "system":
                window = False
                continue
            refs = references(row)
            older_thread = waiting and not scoped and not started
            text = window and self._in_window(refs, accepted, earlier, scoped=scoped, older_thread=older_thread)
            if text and (by_dot or waiting):
                kept.append(row)
            elif by_dot and not (waiting and not started):
                # A waiting reader can encounter another thread before its first reply.
                window = False
            started = started or (text and by_dot)
            counts = self.linked(refs) or (text and not replay)
            mid = row.get("id")
            if by_dot and isinstance(mid, str) and mid.strip():
                if text:
                    accepted.add(mid)
                if counts:
                    self.ours.add(mid)
            code = notice_code(row)
            if counts and code and code not in self._codes:
                self._codes.append(code)
        return kept

    def push(self, code: str, payload: dict[str, Any]) -> None:
        """A typed notice from a live event of this room. It is judged against the replies known at the end."""
        message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
        pushed = (code, references(message))
        if pushed not in self._pushed:
            self._pushed.append(pushed)

    @property
    def notice(self) -> str | None:
        """The turn's notice: the daily refusal when there is one, else the first one seen."""
        # A push that names no target arrived while our turn held the room.
        live = [code for code, refs in self._pushed if refs == (None, None) or self.linked(refs)]
        codes = [*live, *self._codes]
        return DAILY if DAILY in codes else next(iter(codes), None)

    @property
    def refused(self) -> bool:
        return self.notice == DAILY

    @property
    def proven(self) -> bool:
        """The refusal is this turn's for sure: a stored message of the turn or a linked push carries it.

        A push that names no target may belong to another turn. It refuses the turn, but it is not final.
        """
        return DAILY in self._codes or any(code == DAILY and self.linked(refs) for code, refs in self._pushed)
