# SPDX-License-Identifier: 0BSD
"""Per-member billing for a model explicitly assigned both types of credits."""

import logging
import time
from datetime import datetime

from . import codex_limits, dot_limits
from .errors import BridgeError, PolicyRefusal, ValidationError, WorkspaceCreditsExhaustedError

log = logging.getLogger(__name__)
DAILY_STARTS = 5


class MemberCredits:
    def __init__(self, homes):
        self.dot_homes = frozenset(homes)

    def limits(self, home):
        return dot_limits if home in self.dot_homes else codex_limits

    def health(self, home):
        limits = self.limits(home)
        state = limits.health(home)
        return dict(state, credits="dot" if limits is dot_limits else "codex") if state else {}

    def member_evidence(self, home):
        return self.limits(home).member_evidence(home)

    blocked = staticmethod(dot_limits.blocked)

    @staticmethod
    def refusal(state):
        limits = dot_limits if state["credits"] == "dot" else codex_limits
        return limits.refusal(state)


def assignments(entries, models, members):
    names = {member.profile.name: member.profile.codex_home for member in members}
    result = {}
    for entry in entries:
        model, sep, name = entry.partition("=")
        if not sep or model not in models or name not in names:
            raise ValidationError("Use --dot-model-member MODEL=PROFILE with a named Codex model and a pool member.")
        result.setdefault(model, set()).add(names[name])
    return result


class StartsUsed(BridgeError):
    """No start on Codex credits is left today, or nobody can count them. Nothing was sent."""

    before_dispatch = True

    def __init__(self):
        super().__init__("No start on Codex credits is left today.", code="pool_limited")


def switched_off(exc):
    """The service named the account itself as deactivated or without credits. A model or a sign-in is no such reason."""
    return isinstance(exc, WorkspaceCreditsExhaustedError) or getattr(exc, "account_off", False) is True


def nothing_began(exc):
    """This refusal proves that the submission started no turn. In doubt it does not."""
    if how := getattr(exc, "how", None) or getattr(exc, "turn_closed", None):
        return how == "unsent"
    if exc.code == "cyber_policy" or getattr(exc, "output_seen", False) is not False:
        return False
    if str(getattr(exc, "details", {}).get("admission", "")).endswith("_STARTED"):
        return False
    return getattr(exc, "submission", None) == "rejected" or getattr(exc, "before_dispatch", False) is True


class Fallback:
    """Codex credits for one request of a Dot pool, under the lock of its Dot conversation.

    `route`: gives the Codex router (True) or the Dot router (False) to the rest of the request."""

    def __init__(self, model, route, shares, limit, *, fresh):
        self.model = model
        self.route = route
        self.shares = shares
        self.limit = limit or DAILY_STARTS
        self.fresh = fresh
        self.leave()

    def leave(self):
        self.reason = self.refusal = None
        self.started = False
        return self.route(False)

    def select(self, reason, refusal=None):
        self.reason, self.refusal = reason, refusal
        return self.route(True)

    def spent(self):
        """Nobody can prove that a start is left."""
        try:
            return self.shares.fallback_usage(self.limit)["used"] >= self.limit
        except BridgeError as exc:
            log.warning("The daily starts on Codex credits cannot be read, so none is used: %s", exc)
            return True

    def reserve(self):
        """Count a start before its submission. An uncertain one can have begun, so nothing gives it back."""
        try:
            reserved = self.shares.fallback_usage(self.limit, reason=self.reason)["reserved"]
        except BridgeError as exc:
            log.warning("The daily starts on Codex credits cannot be counted, so none is used: %s", exc)
            raise StartsUsed() from exc
        if not reserved:
            raise StartsUsed()
        self.started = True

    def over(self, refusal):
        """The answer when no start is left: the one of Dot, or the time of the next start if Dot is open."""
        from .affinity import PoolError

        if refusal:
            return refusal
        try:
            reset = self.shares.fallback_usage(self.limit)["reset"]
            wait = datetime.fromisoformat(reset).timestamp() - time.time()
        except BridgeError:
            reset, wait = None, 60
        exc = PoolError(
            "pool_limited",
            status_code=429,
            retry_after=wait,
        )
        if reset:
            exc.limit_fields = {"retry_after": reset}
        return exc

    def answer(self, exc):
        """The refusal of Dot, if Codex did not take over after all. None: the error is the answer."""
        if self.reason is None or isinstance(exc, PolicyRefusal):
            return None
        used = isinstance(exc, StartsUsed)
        if not used and (self.started or self.refusal is None or self.reason == "continuation"):
            return None
        refusal = self.over(self.refusal) if used else self.refusal
        log.warning("The pool did not go on with Codex credits: %s", exc.code)
        self.leave()
        return refusal

    @staticmethod
    def _marks(db):
        db.execute("CREATE TABLE IF NOT EXISTS dot_starts(id TEXT PRIMARY KEY, expires REAL)")
        db.execute("CREATE INDEX IF NOT EXISTS dot_expiry ON dot_starts(expires)")
        db.execute("DELETE FROM dot_starts WHERE expires<=?", (time.time(),))

    def mark(self, store, key):
        """Dot can have begun this request from now on. True if no earlier submission says so already."""
        from . import replay

        with store.transaction() as db:
            self._marks(db)
            new = not db.execute("SELECT 1 FROM dot_starts WHERE id=?", (key,)).fetchone()
            db.execute("INSERT OR REPLACE INTO dot_starts VALUES (?,?)", (key, time.time() + replay.TTL))
        return new

    def unmark(self, store, key):
        try:
            with store.transaction() as db:
                db.execute("DELETE FROM dot_starts WHERE id=?", (key,))
        except BridgeError:
            pass  # A mark that stays keeps the request on Dot.

    def began(self, store, key):
        """Dot can have begun this request. Also true if nobody can read the marks."""
        try:
            with store.transaction() as db:
                self._marks(db)
                return db.execute("SELECT 1 FROM dot_starts WHERE id=?", (key,)).fetchone() is not None
        except BridgeError:
            return True
