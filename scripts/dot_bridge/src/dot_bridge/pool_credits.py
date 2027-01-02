# SPDX-License-Identifier: 0BSD
"""Per-member billing for a model explicitly assigned both types of credits."""

import logging
import secrets
import sqlite3
import time
from contextlib import suppress
from datetime import datetime, timezone

from . import codex_limits, dot_limits
from .errors import (
    AsbRpcError,
    BridgeError,
    PolicyRefusal,
    UsageLimitExceededError,
    ValidationError,
    WorkspaceCreditsExhaustedError,
)

log = logging.getLogger(__name__)
# So long the same message of one conversation keeps the payer that may have run it.
MARK_S = 7 * 86400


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


def daily_limit(text):
    """The argument of --codex-daily-limit: a number, or `none` to take a number away again."""
    return NO_LIMIT if text.strip().lower() == NO_LIMIT else int(text)


NO_LIMIT = "none"


class StartsUsed(BridgeError):
    """No message on Codex credits is left today, or nobody can count them. Nothing was sent."""

    before_dispatch = True

    def __init__(self):
        super().__init__("No message on Codex credits is left today.", code="pool_limited")


def codex_account(member):
    """A member in a consent: the account itself, not its profile, which can sign in with another one."""
    return member.account[:16]


def switched_off(exc):
    """The service named the account itself as deactivated or without credits. A model or a sign-in is no such reason."""
    return isinstance(exc, WorkspaceCreditsExhaustedError) or getattr(exc, "account_off", False) is True


def service_limit(exc):
    """The service itself named the usage limit. The record of an earlier one, or a test that runs, does not."""
    while exc is not None:
        if isinstance(exc, UsageLimitExceededError) and (exc.status_code is not None or exc.rpc_code is not None):
            return True
        exc = exc.__cause__
    return False


def nothing_began(exc):
    """This refusal proves that the submission started no turn. In doubt it does not."""
    chain = []
    while exc is not None and exc not in chain:
        chain.append(exc)
        exc = exc.__cause__
    exc = chain[0]
    if any(getattr(e, "names_a_turn", False) is True for e in chain):
        return False
    # A conflict or an aborted call can follow a turn that runs. Only a plain refusal says that none does.
    sent = next((e for e in chain if isinstance(e, AsbRpcError) and str(e.method).endswith("AddUserMessage")), None)
    if sent and (sent.status_code is not None or sent.rpc_code is not None) and not switched_off(exc):
        if sent.status_code not in (400, 403, 429) and not (
            str(sent.rpc_code).upper() in ("8", "RESOURCE_EXHAUSTED") and sent.status_code in (None, 200)
        ):
            return False
    if how := getattr(exc, "how", None) or getattr(exc, "turn_closed", None):
        return how == "unsent"
    if exc.code == "cyber_policy" or getattr(exc, "output_seen", False) is not False:
        return False
    if str(getattr(exc, "details", {}).get("admission", "")).endswith("_STARTED"):
        return False
    if getattr(exc, "before_dispatch", False) is True:
        return True
    return getattr(exc, "submission", None) == "rejected"


def missing_proof(exchange, receipt):
    """What is missing to prove that the service ended this turn with its usage limit and that the turn did nothing.

    None: nothing, so another payer may take the message. What cannot be read counts as missing."""
    from . import replay
    from .asb import scoped_items, turn_status_class
    from .upstream import request_deadline

    handle, binding = exchange.handle, exchange.binding
    turn, session = getattr(handle, "turn_id", None), getattr(handle, "session", None)
    cause = getattr(handle, "upstream_error", None)
    if not turn or not session or getattr(handle, "status", None) != "failed":
        return "the turn did not end"
    daily = getattr(handle, "error_code", None) == dot_limits.DAILY
    if not daily and (
        not isinstance(cause, UsageLimitExceededError)
        or "USAGE_LIMIT_EXCEEDED" not in str(cause.codex_error_info).upper()
    ):
        return "no typed limit"
    if (
        exchange._output_seen
        or getattr(handle, "first_output_ms", -1) is not None
        or getattr(handle, "partial_text", None) != ""
        or binding.calls
        or binding.paused
        or any(v for k, v in (handle.usage or {}).items() if k.endswith("_tokens"))
    ):
        return "the turn did something"
    # Without the receipt nobody knows the turn that was the last one before.
    saved = receipt.data if receipt else {}
    if saved.get("turn_id") != turn:
        return "the receipt is of another turn"
    if saved.get("attempted") or any(kind not in OPENING for kind, *_ in receipt.events):
        return "the turn did something"
    if saved.get("rebuilt"):
        return "an earlier turn of this message was given up"
    if getattr(exchange, "_spare_of", None) is not None or getattr(exchange, "raced", False):
        return "a second turn raced this one"
    try:
        with request_deadline(time.monotonic() + PROOF_S):
            turns = replay.recent_turns(session) or []
            # The notice of the daily limit ends a turn as completed, without an answer.
            ends = ("failed", "completed") if daily else ("failed",)
            if not turns or turns[0]["id"] != turn or turn_status_class(turns[0].get("status")) not in ends:
                return "the list does not show the end of this turn"
            # The one before it was there already, so this submission made no other turn.
            if (turns[1]["id"] if len(turns) > 1 else None) != saved.get("baseline"):
                return "the list shows another turn"
            items = [entry.get("item", entry) for entry in scoped_items(session.pool.asb, session.thread_id, turn)]
    except PolicyRefusal:
        raise
    except (BridgeError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"the list cannot be read ({type(exc).__name__})"
    # An empty list does not even show the message, so it can be too early to show the rest.
    if items and all(isinstance(item.get("userMessage"), dict) and not item.keys() - MESSAGE_KEYS for item in items):
        return None
    return "the turn has items" if items else "the list does not show the message"


PROOF_S = 10.0
# All that the service lists for the message itself. Seen on 1 January 2027: `userMessage` with both times.
MESSAGE_KEYS = {"userMessage", "id", "turnId", "threadId", "startedAtMs", "completedAtMs"}
# Signs of life that a stream sends before the turn did anything.
OPENING = ("response.created", "response.in_progress")


class PayerKept(BridgeError):
    """The other credits may have worked for this message, and nobody can tell. So these ones do not pay as well."""

    before_dispatch = True
    code = "conversation_conflict"

    def __init__(self, payer=""):
        name = {"dot": "Dot", "codex": "Codex credits"}.get(payer, "The other credits")
        super().__init__(
            f"{name} may have worked on this message already, and the answer was lost. So no other credits take it, or "
            "it could be paid twice. Send the same request again for the original answer. To start over, check what was "
            "done and send the task in other words."
        )


class Submissions:
    """Which credits may have worked for a message. Every way to pay asks here before other credits take it.

    The line of a submission is written before it leaves, so it survives a lost answer and the end of the gateway."""

    def bind(self, store, key, hold, slow=0):
        """The message that this request sends: the same input is the same message, whatever else a repeat changes."""
        self.store, self.key = store, key
        self.written = set()  # The submissions of this try. An older one of the same name can have begun.
        self.calls = ()  # The calls whose results it brings. Their turn has a payer already.
        # A lost turn of Dot can still run as long as a turn may, and Codex must not do its work again. A lost turn of
        # Codex binds the words only for the usual time: Dot may take them, and holding them longer spends credits.
        self.hold = {"dot": hold + slow, "codex": hold}

    def payer(self):
        """Who may have run this message: `dot`, `codex` or None. Each submission that may have done something counts."""
        try:
            with self.store.transaction() as db:
                self._submissions(db)
                found = self._found(db)
        except BridgeError:
            return "dot"  # Nobody can read it, so nobody else may run it.
        return "dot" if "dot" in found else "codex" if found else None

    def _found(self, db):
        keys = (self.key, *self.calls)
        rows = db.execute(f"SELECT payer FROM pool_submissions WHERE id IN ({','.join('?' * len(keys))})", keys)
        return {row[0] for row in rows}

    def submit(self, attempt, payer):
        """Written before the submission. Only `forget` of the same submission takes it away."""
        with self.store.transaction() as db:
            self._submissions(db)
            if self._found(db) - {payer}:
                raise PayerKept()  # Another request or gateway was faster.
            if not db.execute(
                "SELECT 1 FROM pool_submissions WHERE id=? AND attempt=?", (self.key, attempt)
            ).fetchone():
                self.written.add(attempt)
            db.execute(
                "INSERT OR REPLACE INTO pool_submissions VALUES (?,?,?,?)",
                (self.key, attempt, time.time() + self.hold[payer], payer),
            )

    def forget(self, attempt):
        """This submission provably ran nothing, or its finished answer went to the client."""
        with self.store.transaction() as db:
            self._submissions(db)
            db.execute("DELETE FROM pool_submissions WHERE attempt=?", (attempt,))

    def refused(self, attempt):
        """This try sent nothing. Lines from before it stay, also the ones of an open turn that waits for this result."""
        if attempt not in self.written:
            return
        try:
            with self.store.transaction() as db:
                self._submissions(db)
                db.execute("DELETE FROM pool_submissions WHERE id=? AND attempt=?", (self.key, attempt))
        except BridgeError:
            pass  # A line that stays keeps the message with its payer.

    def answered(self, attempt):
        with suppress(BridgeError):
            self.forget(attempt)

    @staticmethod
    def _submissions(db):
        db.execute(
            "CREATE TABLE IF NOT EXISTS pool_submissions"
            # The result of a call is another message of the same attempt. Both lines stay until its end.
            "(id TEXT, attempt TEXT, expires REAL, payer TEXT, PRIMARY KEY(id, attempt))"
        )
        db.execute("CREATE INDEX IF NOT EXISTS pool_submissions_attempt ON pool_submissions(attempt)")
        db.execute("DELETE FROM pool_submissions WHERE expires<=?", (time.time(),))


class Ordered(Submissions):
    """The same for a gateway with a credit order. `side`: the credits of this try."""

    def __init__(self, store, key, hold, calls=()):
        self.bind(store, key, hold)
        self.hold["codex"] = self.hold["dot"]  # Dot comes after Codex here, and a lost turn can still run.
        self.calls = tuple(calls)
        self.side = "dot"

    def attempt(self, name=""):
        """The one that made the call whose result this message brings, or this one. A repeat has the same name."""
        if self.calls:
            with self.store.transaction() as db:
                self._submissions(db)
                marks = ",".join("?" * len(self.calls))
                found = db.execute(f"SELECT attempt FROM pool_submissions WHERE id IN ({marks})", self.calls).fetchone()
            if found:
                return found[0]
        return name or secrets.token_hex(16)

    def paused(self, attempt, calls):
        """This turn waits for the results of its calls. Whoever brings them stays with its payer."""
        with self.store.transaction() as db:
            self._submissions(db)
            row = db.execute("SELECT payer FROM pool_submissions WHERE attempt=? LIMIT 1", (attempt,)).fetchone()
            if row:
                db.executemany(
                    "INSERT OR REPLACE INTO pool_submissions VALUES (?,?,?,?)",
                    [(call, attempt, time.time() + self.hold[row[0]], row[0]) for call in calls],
                )


class Fallback(Submissions):
    """Codex credits for one request of a Dot pool, under the lock of its Dot conversation.

    `route`: gives the Codex router (True) or the Dot router (False) to the rest of the request."""

    def __init__(self, model, route, shares, limit, *, is_open=lambda: True, turn_s=0):
        self.model = model
        self.route = route
        self.shares = shares
        self.limit = limit  # None: the user set no number, so every message may go on.
        self.is_open = is_open
        self.turn_s = turn_s  # So long a turn can go on without its gateway.
        self.fresh = True
        self.used_up = False  # All messages of today that the user allowed are gone.
        self.home = False  # No message on Codex credits is left, so a complete history goes back to Dot at once.
        self.leave()

    def leave(self):
        self.reason = self.refusal = self.day = None
        self.started = False
        return self.route(False)

    def select(self, reason, refusal=None):
        self.reason, self.refusal = reason, refusal
        return self.route(True)

    def why(self):
        """Why Codex pays, in the words of the status: limit, paused, switched_off, or `continuation` of a conversation."""
        return self.reason

    def spent(self):
        """The number that the user set is used up, or nobody can read it."""
        if self.limit is None:
            return False
        try:
            self.used_up = self.shares.fallback_usage(self.limit)["left"] <= 0
            return self.used_up
        except UNREADABLE as exc:
            log.warning("The daily messages on Codex credits cannot be read, so none is sent: %s", exc)
            return True

    def reserve(self):
        """Count a message before its submission. An uncertain one can have begun, so nothing gives it back."""
        try:
            usage = self.shares.fallback_usage(self.limit, reason=self.reason)
        except UNREADABLE as exc:
            if self.limit is None:
                log.warning("A message on Codex credits is missing in the count of today: %s", exc)
                self.started = True
                return
            log.warning("The daily messages on Codex credits cannot be counted, so none is sent: %s", exc)
            raise StartsUsed() from exc
        if not usage["reserved"]:
            raise StartsUsed()
        self.started, self.day = True, usage["day"]

    def give_back(self):
        """The service refused this message and ran nothing."""
        if self.day is not None:
            try:
                self.shares.fallback_usage(self.limit, give_back=(self.day, self.reason))
            except UNREADABLE as exc:
                log.warning("A refused message on Codex credits stays counted: %s", exc)
        self.started, self.day = False, None

    def over(self, refusal):
        """The answer when no message is left: the one of Dot, or the way back to it if Dot is open."""
        if refusal:
            return refusal
        try:
            reset = self.shares.fallback_usage(self.limit)["reset"]
            wait = datetime.fromisoformat(reset).timestamp() - time.time()
        except UNREADABLE:
            reset, wait = None, 60
        from .affinity import PoolError

        return PoolError(
            "gateway_share_limit",
            status_code=429,
            retry_after=wait,
            message=f"This conversation runs on Codex credits, and none of the {self.limit} messages for today is left"
            f"{f' until {reset}' if reset else ''}. Dot can take work again. Send the complete history with this "
            "request, or start a new conversation, and it goes on with Dot.",
        )

    def answer(self, exc):
        """The refusal of Dot, if Codex did not take over after all. None: the error is the answer."""
        if self.reason is None or isinstance(exc, PolicyRefusal):
            return None
        used = isinstance(exc, StartsUsed)
        if not used and (self.started or self.refusal is None or self.reason == "continuation"):
            return None
        refusal = self.over(self.refusal) if used else self.refusal
        if used:
            self.used_up = True
        elif getattr(exc, "kind", None) == "codex" and getattr(exc, "retry_after", None):
            # The request can wait for that place. If it does not, it gets the refusal of Dot.
            refusal.full_place, exc.instead = exc, refusal
            refusal.second_payer_note = f" Every place on Codex credits is at work (limit {exc.fields['max']})."
        elif getattr(exc, "slots", 0):
            from .gateway_share import slots_full

            refusal.full_place = slots_full(exc)
            refusal.full_place.instead = refusal
            refusal.second_payer_note = f" {refusal.full_place}"
        elif exc.code == codex_limits.WORKER:
            # Both are at their limit, and Codex often opens first. Dot's refusal alone names only its own time.
            refusal.second_payer_note = " Codex credits are at their limit too"
            if until := getattr(exc, "retry_at", None):
                when = f"{datetime.fromisoformat(until).astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC"
                named = getattr(exc, "named", False)
                refusal.second_payer_note += (
                    f" until {when}" if named else f". The service named no time. The next try is at {when}"
                )
            refusal.second_payer_note += "."
        elif not used:
            from .asb import authority_unavailable

            # A lost connection or a busy slot passes by itself. Waiting does not help if they are switched off, and
            # each try would send the message again.
            busy = exc.code in ("server_busy", "catalog_busy") or getattr(exc, "reason", "") == "pool_capacity"
            passing = exc.code == "pool_unavailable" or authority_unavailable(exc)
            refusal.second_payer_failed = "busy" if busy else "passing" if passing else "lasting"
        from .http_server import _rpc_fields

        # The client reads only the refusal of Dot, so the reason of Codex stands here.
        log.warning("The pool did not go on with Codex credits: %s %s", exc.code, _rpc_fields(exc) or "")
        self.leave()
        return refusal

    def explain(self, refusal):
        """A refusal of Dot says why Codex did not answer, if only the number of the user is in the way."""
        if self.used_up and self.limit and refusal.code in (dot_limits.WORKER, "pool_limited"):
            messages = (
                "message for today on Codex credits is"
                if self.limit == 1
                else "messages for today on Codex credits are"
            )
            refusal.second_payer_note = f" The {self.limit} {messages} used."
        return refusal


UNREADABLE = (BridgeError, sqlite3.Error, TypeError, ValueError, KeyError)
