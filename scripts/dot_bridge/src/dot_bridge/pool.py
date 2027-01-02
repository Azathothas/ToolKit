# SPDX-License-Identifier: 0BSD
"""Operator-consented Dot worker routing behind the stable dot_bridge provider."""

from __future__ import annotations

import copy
import functools
import json
import math
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import copy_context
from dataclasses import dataclass, replace
from typing import Any

from filelock import Timeout

from .profile_locks import FileLock
from . import dot_limits, model_health, placement, replay
from .pool_credits import MARK_S, MemberCredits, PayerKept, StartsUsed, nothing_began, service_limit, switched_off
from .gateway_share import RETURN, AccountPaused, ShareLimit
from .affinity import Affinity, Conversation, Intent, PoolError, Route, digest
from .agent_spec import DEFAULT_MODEL
from .errors import (
    MEMBER_SIGN_IN,
    AuthError,
    BridgeError,
    PolicyRefusal,
    ProfileIsolationError,
    ValidationError,
    refusal_reason,
)
from .profiles import Member, ModelRoute, PoolConfig
from .provider_bridge import (
    CALL_TYPES,
    OUTPUT_TYPES,
    HistoryTooLarge,
    ProviderRequest,
    _environment_effects,
    _whole_history,
    item_hash,
)

# A conversation waits this long for the limit test of its own member. Then it goes to a free one.
TEST_WAIT_S = 30
# The longest Retry-After while nobody can say how a turn stands.
MAX_RETRY_S = 45
FAILOVER_HEADER = "x-dot-bridge-profile-failover"
REDUCED_HEADER = "x-dot-bridge-context-window-reduced"
AUTH_FAILURES = {"auth_error", "reauth_required"}


def check_pool_request(headers: Mapping, body: Mapping, *, plane: str = "worker", fallback_plane: str = "none") -> None:
    """Check raw routing controls before a wire-specific parser can discard them."""
    forbidden = {
        "profile",
        "codex_home",
        "pool",
        "dot_pool",
        "backend",
        "plane",
        "project_id",
        "fallback_plane",
        "allow_cross_profile",
        "provider",
        "member",
        "account",
        "account_id",
        "profile_id",
        "pool_id",
        "provider_id",
        "member_id",
        "force_plane",
        "fallback",
        "route",
    }
    names = {str(k).casefold().replace("-", "_").removeprefix("x_dot_bridge_") for k in headers}
    metadata = body.get("metadata")
    if (
        plane != "worker"
        or fallback_plane != "none"
        or forbidden.intersection(names)
        or forbidden.intersection(body)
        or (isinstance(metadata, Mapping) and forbidden.intersection(metadata))
    ):
        raise ProfileIsolationError("Dot pools cannot override the authorized worker route.")


def _all_full(refusals: Sequence[ShareLimit], conversation: str) -> ShareLimit:
    """The refusal that ends first, with all accounts at which this conversation now waits for a place."""
    first = min(refusals, key=ShareLimit.next_opening)
    first.policies = {subject: value for exc in refusals for subject, value in exc.policies.items()}
    first.accounts = {name for kind, name in first.policies if kind == "account"}
    first.waits_for_codex = any(kind == "codex" for kind, _ in first.policies)
    first.conversation = conversation
    return first


class _Restart(PoolError):
    """Nothing of the original turn can still run. `how`: see `closed_turn`."""

    def __init__(self, cause: BridgeError | None, how: str):
        super().__init__("pool_uncertain", retry_after=1)
        self.cause, self.how = cause, how


def closed_turn(exc: BaseException) -> str | None:
    """What an error proves about the turn of an intent. None: it can still run.

    `unsent`: nothing was submitted, and the conversation is as before. `dropped`: the turn is over or was stopped,
    and only the history of the client is left. `refused`: as `dropped`, but this request must never run again."""
    return getattr(exc, "turn_closed", None)


def _uncertain(cause: BaseException | None = None) -> PoolError:
    error = PoolError("pool_uncertain", retry_after=replay.OUTAGE_RETRY_S)
    if isinstance(cause, BridgeError) and cause.code != "pool_uncertain":
        error.reason = refusal_reason(cause)
    return error


def _refused(exc: BridgeError) -> bool:
    if exc.code == "cyber_policy" or closed_turn(exc):
        return True
    if getattr(exc, "output_seen", False) is not False:
        return False
    submission = getattr(exc, "submission", None)
    if submission is not None:
        return submission == "rejected"
    return getattr(exc, "before_dispatch", False) is True or isinstance(exc, (ValidationError, ProfileIsolationError))


class AdmissionError(BridgeError):
    """A transport verdict. Default to unknown even on a typed quota error."""

    def __init__(
        self, code: str, *, submission: str = "unknown", output_seen: bool = False, retry_after: float | None = None
    ):
        super().__init__("Dot worker admission failed.", code=code)
        self.submission = submission
        self.output_seen = output_seen
        self.retry_after = retry_after


@dataclass(frozen=True)
class ProbeResult:
    status: str
    code: str | None = None
    retry_after: float | None = None


@dataclass(frozen=True)
class Attempt:
    member: Member
    request: ProviderRequest
    principal_id: str
    receipt_key: str
    fresh: bool
    failover: bool
    keyed: bool
    completed: bool = False
    retry_terminal: bool = False


def _prefixes(seed: str, items: Sequence[dict]) -> list[str]:
    tips = []
    for item in items:
        seed = digest(seed, item_hash(item))
        tips.append(seed)
    return tips


def message_key(scope, explicit, previous, req):
    """The same input is the same message, also with another request id, stream or cache key."""
    tip = _prefixes(digest(scope), req.items)[-1:]
    return digest("message", scope, explicit, previous, req.model, req.instructions, tip)


def _portable(req: ProviderRequest) -> bool:
    """An exact replay must carry the call of each tool result and resolved content."""
    # Also bound non-HTTP adapters. Never clip items, tools or context to make a move fit.
    remaining = 64 * 1024 * 1024
    for part in json.JSONEncoder(ensure_ascii=False).iterencode([req.instructions, req.tools, req.items]):
        remaining -= len(part.encode("utf-8"))
        if remaining < 0:
            return False
    if not _whole_history(req):
        return False
    for item in req.items:
        if item.get("type") not in ("message", "reasoning", *CALL_TYPES, *OUTPUT_TYPES):
            return False
        for key in ("content", "output"):
            parts = item.get(key)
            if isinstance(parts, dict):
                parts = [parts]
            if isinstance(parts, list) and any(
                isinstance(p, dict) and ("file_id" in p or "image_id" in p or p.get("type") == "item_reference")
                for p in parts
            ):
                return False
    return bool(req.items)


def _attempt(member: Member, req: ProviderRequest, scope: str, intent: Intent, *, retry_terminal=False) -> Attempt:
    # The adapter may resolve a member-specific alias in place. Never let a previous
    # member's mutations (including upstream identifiers) enter the next attempt.
    request = copy.deepcopy(req)
    if intent.substitute:
        request.model, request.effort = intent.substitute, intent.effort
    request.conv_id = intent.binding
    request.conv_source = "header"
    request.meta = {k: v for k, v in request.meta.items() if k in ("agent_name", "request_kind")}
    request.untrimmed = intent.anew
    if intent.fresh:
        request.previous_response_id = None
        request.turn_id = None
        request.submission_key = None
        for item in request.items:
            for key in ("thread_id", "request_id", "response_id", "turn_id", "id", "encrypted_content"):
                item.pop(key, None)
    return Attempt(
        member,
        request,
        digest(scope, member.account),
        intent.receipt_key,
        intent.fresh,
        intent.failover,
        intent.keyed,
        retry_terminal=retry_terminal,
    )


def _after(route: Route, environment: str) -> Route:
    """The conversation stays on the member of its closed turn."""
    prior = route.intent
    return replace(
        route,
        intent=None,
        open_since=0,
        open_clock=None,
        account=prior.account,
        binding=prior.binding,
        environment=environment,
        pending=(),
        refused=False,
        codex_at=(route.codex_at or time.time()) if prior.codex else 0,
    )


@dataclass(frozen=True)
class Windows:
    """What the gateway knows about context windows. Sizes are in tokens, and None is unknown."""

    first: Callable[[Attempt], int | None]  # What the present worker of the conversation was made with.
    largest: Callable[[Member, ProviderRequest], int | None]  # What this account can give for the model.
    fits: Callable[[ProviderRequest, int], bool]  # The whole history goes into a window of this size.


@dataclass
class Turn:
    exchange: Any
    attempt: Attempt
    _conversation: Conversation | None
    _tip: str
    _replayable: bool
    refusal: dict | None = None
    # The original turn was lost, and this one starts anew from the history.
    restarted: bool = False
    # The window that the conversation began with, and the smaller one that it has now.
    reduced: tuple[int, int] | None = None
    placement_reason: str = ""
    _track_work: bool = False
    wait_exclusions: Callable | None = None
    attempt_mark: str = ""  # The name of this submission among those that may have worked for the message.
    forget: Callable | None = None  # This submission ran nothing, or its answer went out. No payer is bound by it.

    @property
    def member(self) -> Member:
        return self.attempt.member

    @property
    def headers(self) -> dict[str, str]:
        found = {FAILOVER_HEADER: "1"} if self.attempt.failover else {}
        if self.reduced:
            found[REDUCED_HEADER] = "{}-to-{}".format(*self.reduced)
        return found

    def note_window(self, tokens: int | None, *, named: bool) -> None:
        """Remember the first window. Only a request that names another one changes it."""
        conv = self._conversation
        if conv is None or not tokens:
            return
        first = conv.window
        if not first or named and first != tokens:
            conv.keep_window(tokens)
        elif tokens < first:
            self.reduced = first, tokens

    def finish(
        self,
        *,
        response_id: str | None = None,
        pending: Sequence[str] = (),
        output_items: Sequence[dict] | None = None,
        error_code: str | None = None,
        retry_after: float | None = None,
        repeatable: bool = False,
    ) -> None:
        """Publish only after member close. Omitted output cannot prove a subsequent full replay.

        `repeatable`: the turn ended without an answer, and the same request may run again on any member.
        """
        conv = self._conversation
        if conv is None:  # Historical replay, including recovery of non-persisted media.
            return
        if not conv.route.intent or conv.route.intent.receipt_key != self.attempt.receipt_key:
            raise PoolError("pool_uncertain")
        receipt = self.attempt.request.receipt
        state = receipt.data.get("state") if receipt is not None else None
        if self.attempt.keyed and (
            state == "submitting" or (state == "active" and error_code in ("client_disconnected", "stream_lost"))
        ):
            # Preserve the previous response alias until the exact retry reconciles the turn.
            return
        tips = _prefixes(self._tip, output_items or ())
        route = replace(
            conv.route,
            codex_at=time.time() if conv.route.intent.codex else 0,
            intent=None,
            open_since=0,
            open_clock=None,
            pending=tuple(digest(c) for c in pending),
            attempt=conv.route.intent.attempt if pending else "",
            replayable=self._replayable and output_items is not None,
            placed_at=time.time()
            if (conv.route.placed_at or self.placement_reason)
            and not (error_code or repeatable)
            and output_items is not None
            else 0,
        )
        response = digest(response_id) if response_id and self.attempt.request.store else ""
        detach = conv.key == digest("one", conv.route.intent.fingerprint)
        # A write to the client may fail after durable publication. The
        # receipt, not the socket outcome, determines replay availability.
        # Generated bytes stay off disk. Retain the owner for verified recovery
        # of the original turn when only its active receipt is available.
        retained = state in ("complete", "active", "refused") if receipt is not None else not error_code
        retained = retained and not repeatable
        conv.finish(
            route,
            response=response,
            prefix=tips[-1] if tips else self._tip,
            detach=detach,
            served=error_code is None and not conv.route.intent.codex,  # It says nothing about Dot credits.
            finished_work=(not error_code and not repeatable) if self._track_work else None,
            completed=conv.route.intent if self.attempt.keyed and retained else None,
            resume_only=state == "active",
        )
        if error_code == dot_limits.WORKER and dot_limits.health(self.member.profile.codex_home).get("retry_after"):
            # The worker recorded the refusal before publication. Never add legacy jitter to a scoped deadline.
            return
        if error_code in AUTH_FAILURES or error_code == "dot_worker_limit":
            conv.store.note(self.member.account, code=error_code, retry_after=retry_after or 0)


def _restart_once(dispatch):
    """If the conversation of a request has a turn that is gone, route the request again as a new one."""

    @functools.wraps(dispatch)
    @contextmanager
    def route(self, req, **options):
        how = None
        fallback, refusal = options.get("fallback"), None
        with ExitStack() as held:
            try:
                try:
                    turn = held.enter_context(dispatch(self, req, **options))
                except _Restart as closed:
                    how = closed.how
                if how:
                    if fallback:
                        # The turn that closed can have begun. Its repeat does not change who pays.
                        fallback.fresh = False
                        fallback.leave()
                    turn = held.enter_context(dispatch(self, req, **options, dropped=how != "unsent"))
                    turn.restarted = how != "unsent"
            except BridgeError as exc:
                if not fallback:
                    raise
                back = isinstance(exc, StartsUsed) and not fallback.refusal and not fallback.home
                shown = fallback.answer(exc)
                if not (back and _portable(req) and options.get("environment", "none") == "none"):
                    fallback.explain(shown or exc)
                    if not shown:
                        raise
                    refusal = shown
                else:
                    # Dot can take it. The history is complete, so the conversation goes on there at once.
                    fallback.home = True
                    try:
                        turn = held.enter_context(dispatch(self, req, **options))
                    except StartsUsed:
                        raise shown from exc
            if refusal:
                # Out here Python notes no context. What one payer said must not stand in the answer of the other one.
                refusal.__context__ = refusal.__cause__ = None
                raise refusal
            yield turn

    return route


@contextmanager
def _entered(place, value):
    """The rest of a context whose entrance had its own handling."""
    try:
        yield value
    except BaseException as exc:
        if not place.__exit__(type(exc), exc, exc.__traceback__):
            raise
    else:
        place.__exit__(None, None, None)


@dataclass
class _Load:
    running: int = 0
    used: int = 0


class DotPool:
    def __init__(
        self,
        config: PoolConfig,
        *,
        probe: Callable[[Member, dict], ProbeResult] | None = None,
        verify_login: Callable[[Member, dict], str] | None = None,
        test_limit: Callable[[Member, float], bool] | None = None,
        closed: Callable[[Member], ShareLimit | None] | None = None,
        limits=dot_limits,
        ordered_credits=False,
        capacity: int = 8,
        prefer_expiring_windows: bool = False,
        queue_s: float = 1.0,
    ):
        if config.probe and probe is None:
            raise ValidationError("A Dot pool with canaries requires a worker probe adapter.")
        if not callable(capacity) and capacity < 1 or queue_s < 0:
            raise ValidationError("Invalid Dot pool capacity or queue duration.")
        self.config = config
        # Who pays decides which refusals of an account count: dot_limits, or codex_limits for named models.
        self._ordered_credits = ordered_credits
        self._limits = limits
        self.member_credits = limits if isinstance(limits, MemberCredits) else None
        self._store = Affinity(config.root)
        self._store.remember_members(config.members)
        self._probe = probe if config.probe else None
        self.prefer_expiring_windows = prefer_expiring_windows
        # How many requests a member serves at once. A function can follow a number that changes.
        self._slots = capacity if callable(capacity) else lambda member: capacity
        self._queue_s = queue_s
        self._condition = threading.Condition()
        self._load = {m.account: _Load() for m in config.members}
        self._sequence = 0
        self._observations = placement.Observations()
        self._forecast_since = time.time()
        if len(config.members) > 1:
            placement.prepare(self._store)
        self._verify_login = verify_login
        self._test_limit = test_limit
        self._closed_member = closed or (lambda member: None)
        self._closed = False
        self._checks: set[threading.Event] = set()
        self._login_retry: dict[str, float] = {}

    def close(self) -> None:
        """Fence admissions and wake callers even if the transport is still unwinding."""
        with self._condition:
            self._closed = True
            for cancel in self._checks:
                cancel.set()
            self._condition.notify_all()
        self._observations.close()

    def _wait_for_limit_probe(self, member, wait, deadline):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PoolError()
            wait = min(wait, remaining)
        return self._test_limit(member, wait)

    def _check(self, member: Member, deadline: float | None) -> bool:
        """Bound even an uncooperative probe. Its worker retains the single-flight lock until close."""
        health = self._store.health(member.account)
        evidence = self._limits.health(member.profile.codex_home)
        if self._limits.blocked(evidence):
            return False
        if health.quarantined:
            if self._verify_login is None or self._login_retry.get(member.account, 0) > time.monotonic():
                return False
        elif evidence and (health.limits or evidence["count"]):
            # Scoped evidence supersedes legacy canary cooldowns for quota only.
            return True
        elif health.until > time.time():
            return False
        elif self._probe is None:
            return health.limits < 2
        elif not health.failures:
            return True

        cancel = threading.Event()
        result = Future()

        def work():
            try:
                result.set_result(self._check_locked(member, deadline, cancel))
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                with self._condition:
                    self._checks.discard(cancel)
                    self._condition.notify_all()

        with self._condition:
            if self._closed:
                raise PoolError()
            self._checks.add(cancel)
            ctx = copy_context()
            try:
                threading.Thread(target=ctx.run, args=(work,), name="dot-pool-check", daemon=True).start()
            except BaseException:
                self._checks.discard(cancel)
                raise
            while not result.done():
                remaining = None if deadline is None else deadline - time.monotonic()
                if self._closed or (remaining is not None and remaining <= 0):
                    cancel.set()
                    raise PoolError()
                self._condition.wait(remaining)
            if self._closed or (deadline is not None and time.monotonic() >= deadline):
                cancel.set()
                raise PoolError()
            return result.result()

    def _check_locked(self, member: Member, deadline: float | None, cancel: threading.Event) -> bool:
        def check_budget():
            if cancel.is_set() or (deadline is not None and time.monotonic() >= deadline):
                cancel.set()
                raise PoolError()

        guard = FileLock(self.config.root / (member.account + ".probe.lock"), mode=0o600)
        try:
            guard.acquire(timeout=0)
        except Timeout:
            return False
        try:
            health = self._store.health(member.account)
            check_budget()
            settings = dict(deadline=deadline, cancel=cancel)
            if health.quarantined:
                if self._verify_login is None or self._login_retry.get(member.account, 0) > time.monotonic():
                    return False
                if isinstance(self._closed_member(member), AccountPaused):
                    return False
                try:
                    account_id = self._verify_login(member, settings)
                    check_budget()
                    self.reauthenticated(member, account_id)
                except PolicyRefusal:
                    raise
                except (BridgeError, OSError):
                    self._login_retry[member.account] = time.monotonic() + 15
                    return False
                health = self._store.health(member.account)
            now = time.time()
            if self._limits.blocked(self._limits.health(member.profile.codex_home)):
                return False
            if health.quarantined or health.until > now:
                return False
            if self._probe is None:
                return health.limits < 2
            if not health.failures:
                return True
            request = dict(
                plane="worker",
                model=DEFAULT_MODEL,
                effort="low",
                conv_id=digest("probe", self.config.id, member.account),
                input="Reply with the single word OK.",
                probe=True,
                **settings,
            )
            check_budget()
            try:
                result = self._probe(member, request)
            except AccountPaused:
                return False
            except (PolicyRefusal, ValidationError):
                raise
            except (BridgeError, OSError) as exc:
                result = ProbeResult("failed", getattr(exc, "code", None), getattr(exc, "retry_after", None))
            check_budget()
            if not isinstance(result, ProbeResult):
                result = ProbeResult("unknown")
            if result.code == PolicyRefusal.code:
                raise PolicyRefusal()
            if result.code in ("validation_error", "environment_unsupported", "cloud_env_config_error"):
                raise ValidationError("Dot canary configuration is incompatible with this worker.")
            ok = result.status == "completed" and result.code is None
            self._store.note(
                member.account, success=ok, code=result.code, retry_after=result.retry_after or 0, probe=True
            )
            return ok
        finally:
            guard.release()

    def add_members(self, members, revision, labels, *, owners=None):
        """Publish an additive grant after preparing capacity and routing storage for its members."""
        self._store.remember_members(members)
        if len(self.config.members) == 1 and len(members) > 1:
            placement.prepare(self._store)
        with self._condition:
            for member in members:
                if member.account not in self._load:
                    if owners:
                        self._load[member.account] = owners[self.limits_for(member.profile.codex_home)]._load[
                            member.account
                        ]
                    else:
                        self._load[member.account] = _Load()
            self.config = replace(self.config, members=members, revision=revision, labels=labels)
            self._condition.notify_all()

    def share_capacity(self, dot, codex):
        """A route using either payer draws from the same member slots as the single-payer routes."""
        self._condition = dot._condition
        for member in self.config.members:
            owner = dot if self.limits_for(member.profile.codex_home) is dot_limits else codex
            self._load[member.account] = owner._load[member.account]

    def free_slots(self):
        """The slots that can take a message now. One of a paused or limited account helps nobody who waits."""
        slots = {
            m.account: self._slots(m)
            for m in self.config.members
            if not self._closed_member(m)
            and not self.limits_for(m.profile.codex_home).blocked(
                self.limits_for(m.profile.codex_home).health(m.profile.codex_home)
            )
        }
        with self._condition:
            return sum(max(0, most - self._load[account].running) for account, most in slots.items())

    def limits_for(self, home):
        return self.member_credits.limits(home) if self.member_credits else self._limits

    def _refused_models(self, home):
        """Models that the service refused to Dot workers. That says nothing about the other credits."""
        return model_health.refused_models(home) if self.limits_for(home) is dot_limits else {}

    @staticmethod
    def _window_priority(member):
        # An estimate only orders eligible members. It never denies the last available route.
        usage = dot_limits.repeated_estimate(member.profile.codex_home)
        if end := usage["estimated_end_at"]:
            if usage["tokens"] < usage["estimated_limit_tokens"]:
                return (0, end)
            return (2, "")
        return (1, "")

    @contextmanager
    def _reserve(
        self, candidates: list[Member], deadline: float | None, *, resume: bool, preference=None, admit=None, plan=None
    ) -> Iterator[Member]:
        """No network, callback or sleep while holding the load mutex."""
        end = time.monotonic() + self._queue_s
        if deadline is not None:
            end = min(end, deadline)
        priority = {}
        if self.prefer_expiring_windows and len(candidates) > 1 and not plan:
            priority = {m.account: self._window_priority(m) for m in candidates}
        while True:
            delays = []
            if self._closed or (deadline is not None and time.monotonic() >= deadline):
                raise PoolError()
            share_refusals = []
            slots = {m.account: self._slots(m) for m in candidates}
            remaining = candidates.copy()
            while remaining:
                # Choose and reserve in one critical section. Health checks can block,
                # so concurrent arrivals must already see this tentative reservation.
                with self._condition:
                    available = [m for m in remaining if self._load[m.account].running < slots[m.account]]
                    if not available:
                        break

                    def order(m):
                        return (
                            (preference or {}).get(m.account, ()),
                            priority.get(m.account),
                            self._load[m.account].running,
                            self._load[m.account].used,
                        )

                    member = plan.reserve(available, order) if plan else min(available, key=order)
                    if member is None:
                        break
                    load = self._load[member.account]
                    load.running += 1
                remaining.remove(member)
                try:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise PoolError()
                    moving = plan and plan.owner and member.account != plan.owner
                    if moving:
                        if not plan.verify(member):
                            continue
                    elif plan and plan.owner:
                        remaining.clear()  # Ordinary affinity owns any subsequent refusal.
                    if not moving and not resume and not self._check(member, deadline):
                        state = self._store.health(member.account)
                        if state.limits:
                            delays.append(state.until - time.time())
                        continue
                    with self._condition:
                        self._sequence += 1
                        load.used = self._sequence
                    if self._closed or (deadline is not None and time.monotonic() >= deadline):
                        raise PoolError()
                    if admit:
                        try:
                            admit(member)
                        except ShareLimit as exc:
                            if exc.kind != "account" and not (self.member_credits and exc.kind == "codex"):
                                raise
                            if not moving:
                                share_refusals.append(exc)
                            continue
                    yield member
                finally:
                    with self._condition:
                        load.running -= 1
                        self._condition.notify_all()
                    if plan:
                        plan.release()
                return
            left = end - time.monotonic()
            if share_refusals and (not remaining or left <= 0):
                raise _all_full(share_refusals, "")
            if (
                not resume
                and candidates
                and not remaining
                and (self._ordered_credits or self._limits is not dot_limits)
            ):
                # A quota may have arrived between selection and reservation on every candidate.
                # Another gateway can consume the only early retry after candidate selection.
                states = [self._limits.health(m.profile.codex_home) for m in candidates]
                if all(map(self._limits.blocked, states)):
                    raise self._limits.refusal(min(states, key=lambda row: row["retry_after"]))
            if left <= 0 or not candidates:
                if delays and len(delays) == len(candidates):
                    raise PoolError("pool_limited", status_code=429, retry_after=min(delays))
                error = PoolError()
                if not resume and remaining and not available:
                    error.reason = "pool_capacity"
                    error.slots = sum(slots[m.account] for m in remaining)
                    error.before_dispatch = True
                raise error
            with self._condition:
                self._condition.wait(min(left, 0.1))

    def _validate(self, req: ProviderRequest, principal: str, pinned: str | None, environment: str) -> None:
        if pinned is not None or principal not in self.config.principals or principal == "loopback-anon":
            raise ProfileIsolationError("Principal is not authorized for Dot pooling.")
        check_pool_request({}, req.meta)
        if (
            req.receipt is not None
            or req.plane_override is not None
            or req.model.casefold().startswith("dot:")
            or environment not in ("none", "managed", "pc_readonly")
            or (req.cloud_alias and environment != "managed")
            or (req.environment is not None and req.environment != environment)
        ):
            raise ProfileIsolationError("Dot pools accept only pinned worker routes.")

    @staticmethod
    def _request_key(config, req, principal_id, identity, payload_digest, environment, artifact_account):
        scope = digest(principal_id, config.id, req.agent_name, req.lane)
        seed = digest(scope, config.revision)
        previous = digest(req.previous_response_id) if req.previous_response_id else ""
        explicit = digest(req.conv_id) if req.conv_id and req.conv_source != "cache_key" else ""
        tips = _prefixes(seed, req.items)
        fingerprint = digest(
            seed,
            explicit,
            identity,
            payload_digest,
            req.stream,
            req.artifacts,
            tips[-1:],
            previous,
            req.model,
            req.effort,
            req.context_window,
            req.instructions,
            req.tools,
            req.tool_note,
            req.wire,
            req.service_tier,
            req.store,
            (req.client_policy.sandbox, req.client_policy.network, req.client_policy.never)
            if req.client_policy
            else None,
            environment,
            artifact_account,
        )
        return scope, seed, previous, explicit, tips, fingerprint

    def owns_tool_result(self, req, principal, calls):
        config = self.config
        scope = digest(principal, config.id, req.agent_name, req.lane)
        explicit = digest(req.conv_id) if req.conv_id and req.conv_source != "cache_key" else ""
        if explicit:
            row = self._store.lookup(
                "SELECT json_extract(data, '$.pending') FROM routes WHERE scope=? AND conversation=?", (scope, explicit)
            )
            return bool(row and row[0] and set(json.loads(row[0])).intersection(digest(c) for c in calls))
        whole = _whole_history(req)
        prefixes = _prefixes(digest(scope, config.revision), req.items) if whole and not explicit else ()
        with self._store.transaction() as db:
            return bool(self._store.tool_conversation(db, scope, explicit, prefixes, [digest(c) for c in calls], whole))

    def requires_history(self, req, principal, starts_anew):
        """An explicit continuation on the other payer must carry the reply that only its worker remembers."""
        if not req.conv_id or req.conv_source == "cache_key" or req.previous_response_id:
            return False
        config = self.config
        scope = digest(principal, config.id, req.agent_name, req.lane)
        row = self._store.lookup(
            "SELECT prefix, data FROM routes WHERE scope=? AND conversation=? AND expires>?",
            (scope, digest(req.conv_id), time.time()),
        )
        if not row or not row[0]:
            return False
        prefix, raw = row
        route = json.loads(raw)
        seed = digest(scope, route["revision"])
        if route.get("replayable") and prefix in _prefixes(seed, req.items):
            return False
        member = next((m for m in config.members if m.account == route["account"]), None)
        if not member or route.get("intent"):
            return True
        prior = Intent(member.account, route["binding"], "", "", False, False)
        return not starts_anew(_attempt(member, req, seed, prior))

    def has_request(self, req, principal_id, identity, payload_digest, environment, artifact_account):
        scope, _, _, _, _, fingerprint = self._request_key(
            self.config, req, principal_id, identity, payload_digest, environment, artifact_account
        )
        return (
            self._store.lookup(
                "SELECT 1 FROM completed WHERE scope=? AND fingerprint=? AND expires>? UNION ALL "
                "SELECT 1 FROM routes WHERE scope=? AND json_extract(data,'$.intent.fingerprint')=? LIMIT 1",
                (scope, fingerprint, time.time(), scope, fingerprint),
            )
            is not None
        )

    @_restart_once
    @contextmanager
    def dispatch(
        self,
        req: ProviderRequest,
        *,
        principal_id: str,
        submit: Callable[[Attempt], Any],
        compatible: Callable[[Member, ProviderRequest], bool],
        move_compatible: Callable[[Member, ProviderRequest], bool] | None = None,
        reattach: Callable[[Attempt], Any] | None = None,
        settle: Callable[[Attempt, float], str] | None = None,
        full_history: bool = False,
        artifact_account: str | None = None,
        environment: str = "none",
        pinned_profile: str | None = None,
        identity: tuple[str, str] | None = None,
        payload_digest: str | None = None,
        deadline: float | None = None,
        dropped: bool = False,
        waited: bool = False,
        client_home=None,
        refusal_history=None,
        share_identity=None,
        on_portability=None,
        admit_member=None,
        admit_incoming=None,
        admit_continuation=None,
        leave: Callable[[Attempt, str], None] | None = None,
        starts_anew: Callable[[Attempt], bool] | None = None,
        signed_out: Callable[[Member], bool] | None = None,
        windows: Windows | None = None,
        fallback=None,
        marks=None,
    ) -> Iterator[Turn]:
        """`marks`: who may have worked for a message, for a gateway with a credit order. The fallback has its own."""
        marks = fallback or marks
        config = self.config  # One dispatch and its receipts use a single pool revision.
        keeper = self  # It owns the conversation, also after `self` became the Codex router.
        self._validate(req, principal_id, pinned_profile, environment)
        if self._closed or (deadline is not None and time.monotonic() >= deadline):
            raise PoolError()
        if len(config.members) > 1 and time.time() < self._forecast_since:
            # The wall clock went behind startup. Remove forecasts from the former clock
            # before allowing conversations finished on this clock to move.
            with self._store.transaction() as db:
                now = time.time()
                placement.expire_work(db, now)
            self._forecast_since = min(self._forecast_since, now)
        if identity is None and payload_digest is None:
            if req.submission_key:
                identity = ("idempotency", req.submission_key)
            elif req.turn_id:
                identity = ("turn", req.turn_id)
        scope, seed, previous, explicit, tips, fingerprint = self._request_key(
            config, req, principal_id, identity, payload_digest, environment, artifact_account
        )
        # The same input is the same message here, also with another request id, stream or cache key, or after a change
        # of the pool.
        message = message_key(scope, explicit, previous, req)
        outputs = [digest(i.get("call_id")) for i in req.items if i.get("type") in OUTPUT_TYPES]
        whole = full_history is True and _whole_history(req)
        with (
            self._store.connected() if waited and len(config.members) > 1 else nullcontext(),
            self._store.lock(
                scope=scope,
                fingerprint=fingerprint if identity else None,
                owner_receipts=lambda: (
                    (m, digest(seed, m.account, explicit, fingerprint))
                    for m in config.members
                    if artifact_account in (None, m.account)
                ),
                revision=config.revision,
                explicit=explicit,
                previous=previous,
                prefixes=tips,
                outputs=outputs,
                fallback=digest("one", fingerprint),
                whole=whole,
                deadline=deadline,
            ) as conv,
            refusal_history or nullcontext(),
        ):
            # Check and publish the decision while this request still owns the conversation.
            if isinstance(conv, Intent):
                owner = next((m for m in config.members if m.account == conv.account), None)
                if (
                    owner is None
                    or artifact_account not in (None, owner.account)
                    or conv.receipt_key != digest(seed, conv.account, explicit, fingerprint)
                ):
                    raise ProfileIsolationError("Invalid receipt owner.")
                if conv.codex:
                    if not fallback:
                        raise PoolError("pool_uncertain")
                    fallback.select("replay")
                attempt = replace(_attempt(owner, req, seed, conv), completed=not conv.resume_only)
                if conv.codex:
                    attempt.request.before_turn = fallback.reserve
                try:
                    exchange = self._recover(reattach, attempt)
                except _Restart as closed:
                    if closed.how == "refused" or not whole:
                        raise closed.cause from None
                    self._store.forget(scope, fingerprint)
                    raise
                if exchange is None:
                    raise PoolError("pool_uncertain")
                yield Turn(exchange, attempt, None, "", False)
                return
            route = conv.route
            had_intent = bool(route.intent)
            if marks:
                if fallback:
                    fallback.bind(
                        conv.store, message, MARK_S if explicit else replay.TTL, slow=0 if explicit else fallback.turn_s
                    )
                if (
                    had_intent
                    and not route.intent.codex
                    and route.intent.fingerprint == fingerprint
                    and not route.intent.attempt
                ):
                    # A submission from before the fallback was on.
                    marks.submit(route.intent.receipt_key, "dot" if fallback else marks.side)
            anew = whole and not previous and environment == "none"
            if dropped and anew and not route.intent and conv.prefix in tips:
                # Only the history is left of this request, so any member can take it.
                route, conv.response, conv.prefix = Route(config.revision), "", ""
            if route.account and route.environment != environment:
                raise ProfileIsolationError("A pooled conversation cannot change its worker environment.")
            if route.account and artifact_account is not None and route.account != artifact_account:
                raise ProfileIsolationError("A pooled conversation cannot use another account's artifacts.")
            advancing = bool(route.intent and route.intent.fingerprint != fingerprint)
            if advancing:
                prior = route.intent
                if artifact_account not in (None, prior.account):
                    raise ProfileIsolationError("A pooled conversation cannot use another account's artifacts.")
                if previous or not full_history:
                    raise PoolError("pool_replay_required")
                # Still holding the scoped conversation lock. Commit the historical pointer
                # and clear the old pause atomically, before creating a different intent.
                try:
                    waited = 0.0
                    if route.open_since:
                        waited, stamp = replay.wait_clock(route.open_since, route.open_clock, time)
                        if stamp is not route.open_clock:
                            route = replace(route, open_clock=stamp)
                            conv.save(route)
                    how = self._settle(settle, req, digest(scope, route.revision), prior, waited)
                except _Restart as closed:
                    keeper._reopen(conv, route, closed, anew, environment, advancing=True)
                except BridgeError as exc:
                    keeper._still_open(conv, route, exc, anew, environment, advancing=True)
                if how != "ended" or route.revision != config.revision:
                    keeper._reopen(conv, route, _Restart(None, how), anew, environment, advancing=True)
                route = _after(route, environment)
                conv.save(route, response="", completed=prior if prior.keyed else None)
            matched = bool(conv.prefix and conv.prefix in tips)
            if not previous and not matched and not whole and set(outputs).intersection(route.pending):
                raise PoolError("pool_replay_required")
            # The client shortened or edited its history. If its own account would start a new worker from exactly this
            # request, another account can do the same. Else its worker goes on, and it can know more than the request
            # says: a client may leave out the answers, and that history must not move.
            # A request that arrived before the latest one of the conversation is an old one that waited, and no rewrite.
            rewritten = False
            if (
                whole
                and not previous
                and conv.prefix
                and not matched
                and starts_anew
                and route.account
                and not route.intent
                and (not req.received or req.received >= conv.newest)
            ):
                holder = next(m for m in config.members if m.account == route.account)
                old = Intent(route.account, route.binding, "", "", False, False, False)
                with suppress(
                    BridgeError, OSError
                ):  # Without its sign-in nobody can ask it. The request then stays bound.
                    rewritten = starts_anew(_attempt(holder, req, seed, old))
            complete = (
                full_history is True
                and not previous
                and (not conv.prefix or rewritten or (matched and route.replayable))
            )
            revision_changed = route.revision != config.revision
            if revision_changed:
                old_tips = _prefixes(digest(scope, route.revision), req.items)
                if (
                    full_history is not True
                    or previous
                    or not route.replayable
                    or conv.prefix not in old_tips
                    or not _portable(req)
                ):
                    raise PoolError("pool_replay_required")
                route = Route(config.revision)
                # Clear obsolete aliases with the first intent in the new revision.
                conv.response = conv.prefix = ""
                complete = True
            if previous:
                delta = _prefixes(conv.prefix, req.items)
                tip = delta[-1] if delta else conv.prefix
                replayable = route.replayable
            else:
                tip = tips[-1] if tips else seed
                replayable = complete or (matched and route.replayable)
            bound = bool(route.pending or environment != "none" or artifact_account is not None)
            # Settling the previous intent is no reason to rebalance its history.
            # Release that preference only on a verified limit.
            pinned = advancing or bound
            can_move = not pinned and complete
            if on_portability is not None:
                on_portability(can_move)
            # Separate receipts for each payer, one client place across the whole request.
            visit = digest(conv.scope, conv.key)
            if share_identity:
                visit = share_identity(visit)
            continuing = bool(route.pending and set(outputs).intersection(route.pending))

            def portable_switch():
                return (
                    not had_intent
                    and not dropped
                    and can_move
                    and anew
                    and not bound
                    and (not route.account or matched and route.replayable)
                    and _portable(req)
                )

            def complete_history():
                """Nothing of the conversation is lost if another payer goes on. An edited history counts too, but not
                one that leaves out the answers."""
                answers = any(i.get("type") == "message" and i.get("role") == "assistant" for i in req.items)
                known = (
                    not conv.prefix
                    or matched
                    and route.replayable
                    or answers
                    or any(i.get("type") in CALL_TYPES for i in req.items)
                )
                return not had_intent and not dropped and artifact_account is None and anew and known and _portable(req)

            def offers(m, candidate):
                if m.account in off:
                    return False
                try:
                    return compatible(m, candidate)
                except BridgeError as exc:
                    if not fallback or not switched_off(exc):
                        raise
                    off[m.account] = exc
                    return False

            def dot_offers(m):
                """Does this member have the model on Dot credits? None: nobody knows."""
                check = compatible
                if isinstance(self._closed_member(m), AccountPaused):
                    check = move_compatible or compatible  # A paused account gets no request, also none for its models.
                try:
                    if check(m, copy.deepcopy(req)):
                        return True
                    if route_rule := config.model_routes.get(req.model):
                        if check(m, replace(copy.deepcopy(req), model=route_rule.model, effort=route_rule.effort)):
                            return True
                except (BridgeError, OSError):
                    return None
                return None if check is not compatible else False

            def codex_rule(known):
                """Another model only for one that Dot has. A misspelled name must not find a payer."""
                if req.model == fallback.model or not known:
                    return None
                return ModelRoute("", fallback.model, req.effort)

            def unrecorded():
                until = min(self._store.health(account).until for account in rejected_limits)
                return PoolError("pool_limited", status_code=429, retry_after=until - time.time())

            rejected_limits = set()
            off = {}  # Members that the service itself refused as switched off, with the refusal.
            codex_route = None
            # Keep the Dot lock, receipt indexes and history hashes across both payers.
            # A new binding ensures that no worker state crosses the change.
            # A message of no conversation that Codex may have run already stays with Codex as well.
            lone = bool(fallback and not route.codex_at and not route.intent and fallback.payer() == "codex")
            if route.codex_at or lone or (route.intent and route.intent.codex):
                rested = not 0 <= time.time() - route.codex_at < RETURN
                spent = bool(fallback and not route.intent and not continuing and fallback.spent())
                refusal = self._dot_refusal(digest(conv.scope, conv.key))
                # Dot has to be open, or a new worker there would only take the history back and forth.
                home = fallback and not lone and refusal is None and (rested or spent or not fallback.is_open())
                if complete_history() and (not fallback or fallback.home or home and not continuing):
                    route = Route(config.revision)
                    revision_changed = True
                elif not fallback:
                    raise PoolError("pool_replay_required")
                else:
                    if spent:
                        raise fallback.over(refusal)
                    known = (
                        req.model == fallback.model
                        or route.substituted_for == req.model
                        or any(dot_offers(m) for m in config.members)
                    )
                    self = fallback.select("continuation", refusal)
                    codex_route = codex_rule(known)

            def check_pause(refusal):
                # A rewritten input can be enough to start over locally but cannot prove a complete handoff.
                if route.intent or continuing:
                    return
                if environment != "none" or artifact_account is not None or route.pending:
                    refusal.args = (
                        "The paused account owns the environment, files or pending tool call. Ask the gateway operator to resume it.",
                    )
                    raise refusal
                if not (matched and can_move and _portable(req)):
                    refusal.args = (
                        "The account is paused and the full history could not be verified. Resend the complete conversation including answers and tool results.",
                    )
                    raise refusal

            if not route.account and not route.intent and outputs and (not complete or not _portable(req)):
                raise PoolError("pool_replay_required")
            if route.refused and not route.intent:
                prior = next(m for m in config.members if m.account == route.account)
                refusal = self._closed_member(prior)
                if isinstance(refusal, AccountPaused):
                    check_pause(refusal)
                elif self._check(prior, deadline):
                    route = replace(route, refused=False)
            if route.refused and not route.intent and (not can_move or not _portable(req)):
                raise PoolError("pool_replay_required")
            owner = route.intent.account if route.intent else route.account
            failover = route.intent.failover if route.intent else route.refused
            skipped = {owner} if route.refused and not route.intent else set()
            first = req.context_window or conv.window
            if windows and not first and route.account and not route.intent:
                # A conversation from before this was kept. Its worker knows, as long as its account is the owner.
                held = next(m for m in config.members if m.account == route.account)
                old = Intent(route.account, route.binding, "", "", False, False, False)
                try:
                    first = windows.first(_attempt(held, req, seed, old)) or 0
                except AuthError:
                    # An idle conversation with its whole history does not need this account.
                    if not can_move or not _portable(req):
                        raise self._owner_signed_out(held) from None
                if first:
                    conv.keep_window(first)

            def room(m, candidate):
                """The smaller window that this account would give the conversation, or 0 if it is not smaller."""
                size = windows.largest(m, candidate) if windows and first and m.account != route.account else None
                return size if size and size < first else 0

            def takes(m):
                candidate = copy.deepcopy(req)
                if not offers(m, candidate):
                    if not rule:
                        return False
                    candidate.model, candidate.effort = rule.model, rule.effort
                    if not offers(m, candidate):
                        return False
                return not (size := room(m, candidate)) or windows.fits(candidate, size)

            def leave_open_call():
                """The turn waits for this tool result at an account that does not take it now. The history holds the
                call and the result, so another account goes on with them. The old turn ends first: its timer would
                answer the same call with a failure. A repeat finds nothing left to end."""
                if (
                    not route.pending
                    or route.intent
                    or advancing
                    or dropped
                    or not anew
                    or not complete
                    or artifact_account is not None
                    or not (conv.prefix in tips or rewritten and identity)
                    or not _portable(req)
                ):
                    # Without its own name a rewritten history could be a late copy of an older request.
                    return False
                others = [m for m in config.members if m.account != owner]
                if any(self._open_now(m) and takes(m) for m in others):
                    if leave:
                        held = next(m for m in config.members if m.account == owner)
                        old = Intent(owner, route.binding, "", "", False, False, False)
                        try:
                            leave(_attempt(held, req, seed, old), visit)
                        except AuthError:
                            raise self._owner_signed_out(held) from None
                    if rewritten:
                        # Nothing of the old history is in this request, so nothing of the old route applies to it.
                        conv.save(Route(config.revision), response="", prefix="")
                    raise _Restart(None, "dropped")
                return True

            def wait_exclusions():
                from .diagnostic_state import auth_stamp

                return {m.profile.codex_home: auth_stamp(m.profile.codex_home) for m in incompatible}

            def earliest_refusal(closures):
                share = _all_full(closures, visit) if closures else None
                if limited:
                    limit = self._limits.refusal(min(limited, key=lambda row: row["retry_after"]))
                    error = limit if share is None or limit.retry_after <= share.next_opening() else share
                else:
                    error = share
                if share and error is not share:
                    error.policies = share.policies
                # A changed sign-in can make an incompatible member eligible again.
                error.incompatible_homes = wait_exclusions()
                return error

            def nowhere(refusal=None):
                """It could go to another account, but all are closed or limited. Wait for the first that opens."""
                for m in config.members:
                    if m.account == owner:
                        continue
                    if found := self._closed_member(m):
                        shut.append(found)
                    elif self._limits.blocked(evidence := self._limits.health(m.profile.codex_home)):
                        limited.append(evidence)
                return earliest_refusal([refusal, *shut] if refusal else shut)

            rule = codex_route if fallback and fallback.reason else config.model_routes.get(req.model)
            limited = []
            shut = []
            incompatible = set()
            rejected_models = set()
            crowded = set()  # Members whose new worker cannot take the whole history.
            shorten = False
            considered = False
            while True:
                if owner and owner not in skipped and not route.intent:
                    current = next(m for m in config.members if m.account == owner)
                    if can_move and req.model in self._refused_models(current.profile.codex_home) and _portable(req):
                        owner = ""
                    evidence = self._limits.health(current.profile.codex_home)
                    testable = evidence.get("probe_due") or evidence.get("probe_owner")
                    # The operator closed this account, and nobody tests whether its limit is over.
                    refusal = self._closed_member(current)
                    if isinstance(refusal, AccountPaused):
                        check_pause(refusal)
                        if continuing:
                            refusal = None
                    elif not testable:
                        refusal = None
                    waiting = False
                    if refusal or self._limits.blocked(evidence):
                        waiting = leave_open_call()
                    if refusal:
                        # A test turn would open the window of the closed account too.
                        if not can_move or not _portable(req):
                            raise nowhere(refusal) if waiting else refusal
                        shut.append(refusal)
                        skipped.add(owner)
                        failover = True
                    elif testable and self._test_limit:
                        # The small test turn of the gateway decides about this member, not the request.
                        self._wait_for_limit_probe(current, TEST_WAIT_S, deadline)
                        evidence = self._limits.health(current.profile.codex_home)
                        if self._limits.blocked(evidence):
                            waiting = leave_open_call()
                    if owner not in skipped and self._limits.blocked(evidence):
                        if advancing and not bound:
                            pinned, can_move = False, complete
                        if not can_move or not _portable(req):
                            if waiting:
                                limited.append(evidence)
                                raise nowhere()
                            error = self._limits.refusal(evidence)
                            error.pinned_home = current.profile.codex_home
                            raise error
                        limited.append(evidence)
                        skipped.add(owner)
                        failover = True
                candidates = [
                    m
                    for m in config.members
                    if m.account not in skipped
                    and (not owner or owner in skipped or m.account == owner)
                    and (artifact_account is None or m.account == artifact_account)
                ]
                if not candidates and artifact_account is not None:
                    raise ProfileIsolationError("Unknown artifact owner.")
                choices = {}
                preference = {}
                small = {}
                if not route.intent:
                    ready = []
                    due = []
                    for m in candidates:
                        if m.account != route.account and (refusal := self._closed_member(m)):
                            shut.append(refusal)
                            continue
                        evidence = self._limits.health(m.profile.codex_home)
                        if self._limits.blocked(evidence):
                            limited.append(evidence)
                            continue
                        candidate = copy.deepcopy(req)
                        continuing_substitute = bool(
                            rule and (pinned or previous) and route.substituted_for == req.model
                        )
                        if (
                            continuing_substitute
                            or (m.account, req.model) in rejected_models
                            or not offers(m, candidate)
                        ):
                            if not rule or (pinned or previous) and not continuing_substitute:
                                incompatible.add(m)
                                continue
                            candidate.model, candidate.effort = rule.model, rule.effort
                            if (m.account, candidate.model) in rejected_models or not offers(m, candidate):
                                incompatible.add(m)
                                continue
                            choices[m.account] = rule
                        if rule:
                            preference[m.account] = (m.account in choices, m.profile.name != rule.first_choice)
                        ready.append(m)
                        if size := room(m, candidate):
                            small[m.account] = size
                        if evidence.get("probe_due"):
                            due.append(m)
                    if not ready and owner and owner not in skipped and can_move and _portable(req):
                        # The bound member failed compatibility, including verification of its sign-in.
                        # A complete idle conversation can still go to another eligible member.
                        if any(m.account != owner for m in config.members):
                            skipped.add(owner)
                            failover = True
                            continue
                    if not ready and owner and owner not in skipped and signed_out:
                        held = next(m for m in config.members if m.account == owner)
                        if signed_out(held):
                            # A person has to act. "Retry shortly" would only let the client use up its tries.
                            raise self._owner_signed_out(held)
                    if self._test_limit and due:
                        spare = any(m not in due and self._signed_in(m) for m in ready)
                        for m in due:
                            finished = self._wait_for_limit_probe(m, 0 if spare else TEST_WAIT_S, deadline)
                            evidence = self._limits.health(m.profile.codex_home)
                            if self._limits.blocked(evidence):
                                limited.append(evidence)
                            if not finished or self._limits.blocked(evidence):
                                ready.remove(m)
                    tight = []
                    if ready and all(m.account in small for m in ready):
                        # Nobody has the first window now. A history that fits goes on with less, and the answer says so.
                        tight = [m for m in ready if not windows.fits(req, small[m.account])]
                        most = max((small[m.account] for m in ready if m not in tight), default=0)
                        ready = [m for m in ready if m not in tight and small[m.account] == most]
                    else:
                        ready = [m for m in ready if m.account not in small]
                    if not ready and fallback and fallback.fresh and not fallback.reason and portable_switch():
                        # Every member has to be out of Dot credits. A busy place, a missing sign-in, a model that
                        # Dot does not have or a small window is no permission to spend others.
                        def unpaid(m):
                            if m.account in off:
                                return "switched_off"
                            # A test that runs or is due proves nothing: Dot can be open and only slow to answer.
                            limit = dot_limits.health(m.profile.codex_home)
                            tested = limit.get("probe_owner") or limit.get("probe_due")
                            if m.account in rejected_limits or dot_limits.blocked(limit) and not tested:
                                return "limit"
                            return "paused" if isinstance(self._closed_member(m), AccountPaused) else None

                        reasons = {unpaid(m) for m in config.members}
                        if None not in reasons and fallback.payer() is None and not fallback.spent():
                            known = {dot_offers(m) for m in config.members}
                            if known != {False}:
                                refusal = earliest_refusal(shut) if limited or shut else next(iter(off.values()), None)
                                self = fallback.select(",".join(sorted(reasons)), refusal or unrecorded())
                                route = Route(config.revision)
                                rule = codex_rule(True in known)
                                owner = ""
                                failover = True
                                limited, shut = [], []
                                # Codex can still serve an account whose Dot credits alone are switched off.
                                for seen in (skipped, incompatible, rejected_models, crowded, off):
                                    seen.clear()
                                continue
                    if not ready and (limited or shut):
                        raise earliest_refusal(shut)
                    if not ready and off:
                        raise next(iter(off.values()))
                    if not ready and rejected_limits:
                        raise unrecorded()
                    if limited:
                        failover = True
                    if crowded and not ready and not shorten:
                        # Those with room do not offer the model now, and nobody knows until when.
                        shorten = True
                        skipped -= {m.account for m in config.members}
                        continue
                    if tight and not ready:
                        raise BridgeError(
                            f"This conversation needs its first context window of {first} tokens. "
                            f"The accounts that are free have at most {max(small.values())}.",
                            code="model_unavailable",
                        )
                    if not ready and (
                        rejected_models
                        or any(req.model in self._refused_models(m.profile.codex_home) for m in candidates)
                    ):
                        if owner and owner not in skipped:
                            leave_open_call()
                        raise BridgeError(
                            "No eligible pool member accepts the model with the requested settings. "
                            "Choose another model offered by the pool.",
                            code="model_unavailable",
                        )
                    candidates = ready

                def admit(member):
                    callback = admit_member
                    if admit_continuation and (route.intent or continuing and member.account == route.account):
                        callback = admit_continuation
                    if admit_incoming and not route.intent and member.account != route.account:
                        callback = admit_incoming
                    callback(member, conversation=visit)

                plan = None
                new_waiter = (
                    waited and len(config.members) > 1 and not (route.account or route.intent or revision_changed)
                )
                reconsider = (
                    route.placed_at
                    and route.placed_at >= self._forecast_since
                    and 0 <= time.time() - route.placed_at < placement.ACTIVE_SECONDS
                    and not considered
                    and not (
                        rule
                        or skipped
                        or rejected_models
                        or dropped
                        or route.intent
                        or req.has_attachments
                        or req.artifacts
                    )
                    and can_move
                    and anew
                    and matched
                    and route.replayable
                    and conv.prefix in tips[:-1]
                    and first
                    and windows
                    and len(candidates) == 1
                    and candidates[0].account == owner
                    and _portable(req)
                )
                if reconsider:
                    considered = True
                    candidates += [m for m in config.members if m.account != owner and self._move_ready(m)]
                if new_waiter or reconsider and len(candidates) > 1:
                    placement.discard_abandoned(conv.store)
                    readings = {
                        m.account: self._observations.read(
                            m,
                            self.limits_for(m.profile.codex_home),
                            choices[m.account].model if m.account in choices else req.model,
                            client_home,
                        )
                        for m in candidates
                    }
                    replay_tokens = placement.input_tokens(req)

                    def verify(m):
                        try:
                            candidate = copy.deepcopy(req)
                            return (
                                self._move_ready(m)
                                and req.model not in self._refused_models(m.profile.codex_home)
                                and (move_compatible or compatible)(m, candidate)
                                and (windows.largest(m, candidate) or 0) >= first
                                and replay_tokens <= first
                                and windows.fits(req, first)
                            )
                        except PolicyRefusal:
                            raise
                        except (BridgeError, OSError):
                            return False

                    plan = placement.Placement(
                        conv, readings, replay_tokens, req.model, owner=owner if reconsider else "", verify=verify
                    )
                try:
                    place = self._reserve(
                        candidates,
                        deadline,
                        resume=bool(route.intent),
                        preference=preference,
                        admit=admit if admit_member else None,
                        plan=plan,
                    )
                    member = place.__enter__()
                except ShareLimit as exc:
                    if isinstance(exc, AccountPaused) and owner and owner not in skipped:
                        check_pause(exc)
                    if exc.kind != "account" and not (self.member_credits and exc.kind == "codex"):
                        exc.conversation = visit
                        raise
                    if owner in ("", *skipped) or not can_move or not _portable(req):
                        if owner and owner not in skipped and leave_open_call():
                            raise nowhere(exc) from None
                        raise earliest_refusal([*shut, exc]) from None
                    # Its place went to another conversation, or the operator closed the account.
                    shut.append(exc)
                    skipped.add(owner)
                    failover = True
                    continue
                with _entered(place, member):
                    fresh = member.account != route.account
                    intent = route.intent or Intent(
                        member.account,
                        secrets.token_hex(24) if fresh else route.binding,
                        fingerprint,
                        digest(seed, member.account, explicit, fingerprint) if identity else secrets.token_hex(32),
                        fresh,
                        # A changed pool or a different owner also leaves the new worker without history.
                        failover or revision_changed or (fresh and bool(route.account)),
                        bool(identity),
                        codex=bool(fallback and fallback.reason),
                        anew=advancing or dropped or bool(plan and plan.owner and fresh),
                        substitute=choices[member.account].model if member.account in choices else "",
                        effort=choices[member.account].effort if member.account in choices else "",
                        attempt=(continuing and route.attempt or secrets.token_hex(16)) if marks else "",
                    )
                    attempt = _attempt(member, req, seed, intent, retry_terminal=anew)
                    attempt.request.first_window = first or None
                    if intent.codex:
                        attempt.request.before_turn = fallback.reserve  # Also for a turn that replaces a lost one.
                    if crowded and not shorten and windows:
                        # It moves because its own window is too small. There it gets all that the account has.
                        attempt.request.first_window = windows.largest(member, req)
                    attempt.request.shorten = shorten
                    if route.intent:
                        try:
                            exchange = self._recover(reattach, attempt)
                        except _Restart as closed:
                            keeper._reopen(conv, route, closed, anew, environment)
                        except PoolError as exc:
                            keeper._still_open(conv, route, exc, anew, environment)
                    else:
                        conv.save(replace(route, intent=intent, open_since=0, open_clock=None), received=req.received)
                        if self._closed or (deadline is not None and time.monotonic() >= deadline):
                            conv.save(route)
                            raise PoolError()
                        sent = None if continuing else []  # The result of a call goes to a turn that runs already.
                        attempt.request.sent_turns = sent
                        if marks:
                            # Before the submission: after a lost connection or a dead gateway the message keeps its payer.
                            try:
                                side = ("codex" if intent.codex else "dot") if fallback else marks.side
                                marks.submit(intent.attempt, side)
                            except (PoolError, PayerKept):
                                conv.save(route)
                                raise
                        try:
                            try:
                                exchange = self._submit(submit, reattach, attempt)
                            except BridgeError as exc:
                                if marks and sent == []:
                                    conv.save(route)  # No turn is open, so the next try is free to go anywhere.
                                if marks and (nothing_began(exc) or sent == []):
                                    marks.refused(intent.attempt)
                                    if fallback:
                                        fallback.give_back()
                                raise
                        except HistoryTooLarge:
                            conv.save(route)
                            if plan and plan.owner and fresh:
                                continue
                            crowded.add(member.account)
                            # A member with a larger window takes the whole history, now or after its limit.
                            holders = [
                                m
                                for m in config.members
                                if m.account not in crowded
                                and windows
                                and (size := windows.largest(m, req))
                                and windows.fits(req, size)
                            ]
                            if holders and can_move and _portable(req):
                                skipped.update(m.account for m in config.members if m not in holders)
                                failover = True
                            else:
                                shorten = True
                            continue
                        except AdmissionError as exc:
                            if (
                                exc.submission != "rejected"
                                or exc.output_seen is not False
                                or str(exc.details.get("admission", "")).endswith("_STARTED")
                            ):
                                raise
                            if exc.code != self.limits_for(member.profile.codex_home).WORKER:
                                conv.save(route)
                                raise
                            evidence = self._limits.health(member.profile.codex_home)
                            if evidence.get("retry_after"):
                                limited.append(evidence)
                            else:
                                self._store.note(member.account, code=exc.code, retry_after=exc.retry_after or 0)
                            if plan and plan.owner and fresh:
                                conv.save(route)
                                continue
                            if advancing and not bound:
                                pinned, can_move = False, complete
                            if route.account and not pinned:
                                route = replace(route, refused=True)
                            conv.save(route)
                            skipped.add(member.account)
                            if fallback and not intent.codex and service_limit(exc) and nothing_began(exc):
                                rejected_limits.add(member.account)
                                if not pinned and len(skipped) == len(config.members) and portable_switch():
                                    continue
                            if pinned or len(skipped) == len(config.members):
                                if limited:
                                    raise self._limits.refusal(min(limited, key=lambda r: r["retry_after"])) from exc
                                delay = self._store.health(member.account).until - time.time()
                                raise PoolError("pool_limited", status_code=429, retry_after=delay) from None
                            if not can_move or not _portable(req):
                                raise PoolError("pool_replay_required") from None
                            failover = True
                            continue
                        except _Restart as closed:
                            # The reply was lost, and the member then proved that nothing runs.
                            keeper._reopen(conv, replace(route, intent=intent), closed, anew, environment)
                        except BridgeError as exc:
                            if exc.code == "cyber_policy":
                                conv.save(
                                    replace(
                                        route,
                                        account=member.account,
                                        binding=intent.binding,
                                        environment=environment,
                                        codex_at=time.time() if intent.codex else 0,
                                    ),
                                    prefix=tip,
                                    completed=intent if intent.keyed else None,
                                )
                            elif _refused(exc):
                                conv.save(route)
                                if (
                                    fallback
                                    and switched_off(exc)
                                    and nothing_began(exc)
                                    and not pinned
                                    and portable_switch()
                                ):
                                    off[member.account] = exc
                                    skipped.add(member.account)
                                    failover = True
                                    continue
                                if isinstance(exc, AccountPaused) and closed_turn(exc) == "unsent":
                                    # The pause won after reservation but before the first submission.
                                    if route.account:
                                        check_pause(exc)
                                    if continuing or member.account in skipped:
                                        raise
                                    shut.append(exc)
                                    skipped.add(member.account)
                                    failover = True
                                    continue
                                if (
                                    plan
                                    and plan.owner
                                    and fresh
                                    and closed_turn(exc) == "unsent"
                                    and (exc.code in AUTH_FAILURES or exc.code == "model_unavailable")
                                ):
                                    # The optional destination sent nothing. Its owner can continue the original turn.
                                    continue
                                if (
                                    exc.code == "model_unavailable"
                                    and can_move
                                    and _portable(req)
                                    and closed_turn(exc) == "unsent"
                                ):
                                    rejected_models.add((member.account, attempt.request.model))
                                    if owner == member.account:
                                        owner = ""
                                    failover = True
                                    continue
                            raise
                    if exchange is None:
                        raise PoolError("pool_uncertain")
                    try:
                        forecast = None
                        if len(config.members) > 1 and not plan:
                            # Its owner stays bound. Count its work when another conversation needs placement.
                            forecast = digest(conv.scope, attempt.request.model), placement.input_tokens(req)
                        conv.save(
                            replace(
                                route,
                                account=member.account,
                                binding=intent.binding,
                                environment=environment,
                                intent=intent,
                                codex_at=time.time() if intent.codex else 0,
                                substituted_for=req.model if intent.substitute else "",
                                placed_at=time.time() if new_waiter else route.placed_at,
                                refused=False,
                                open_since=0,
                                open_clock=None,
                            ),
                            forecast=forecast,
                        )
                    except BaseException:
                        if hasattr(exchange, "close"):
                            exchange.close(client_gone=True)
                        raise
                    if plan:
                        plan.accepted = True
                    yield Turn(
                        exchange,
                        attempt,
                        conv,
                        tip,
                        replayable,
                        limited[0] if limited else None,
                        placement_reason=plan.reason if plan else "",
                        _track_work=len(config.members) > 1,
                        wait_exclusions=wait_exclusions if incompatible else None,
                        attempt_mark=intent.attempt or intent.receipt_key,
                        forget=functools.partial(marks.forget, intent.attempt or intent.receipt_key) if marks else None,
                    )
                    return

    def _dot_refusal(self, conversation):
        """The refusal of Dot for a new request, if each member is limited or closed. None: Dot can take one."""
        shut, limited = [], []
        for m in self.config.members:
            if found := self._closed_member(m):
                shut.append(found)
            elif self._limits.blocked(evidence := self._limits.health(m.profile.codex_home)):
                limited.append(evidence)
            else:
                return None
        if limited:
            return self._limits.refusal(min(limited, key=lambda row: row["retry_after"]))
        return _all_full(shut, conversation)

    def _owner_signed_out(self, member: Member) -> PoolError:
        position = self.config.members.index(member) + 1
        error = PoolError(message=MEMBER_SIGN_IN.format(position=position), retry_after=60)
        error.reason = "owner_signed_out"
        return error

    def _move_ready(self, member):
        """A voluntary move cannot spend a probe or try a quarantined account."""
        evidence = self._limits.member_evidence(member.profile.codex_home)
        if not evidence or evidence.get("probe_due") or self._limits.blocked(evidence) or self._closed_member(member):
            return False
        if self.limits_for(member.profile.codex_home) is dot_limits and evidence.get("state") != "served":
            return False
        state = self._store.health(member.account)
        return not (state.quarantined or state.failures or state.until > time.time())

    def _open_now(self, member: Member) -> bool:
        """This account takes new conversations, as far as anybody knows."""
        evidence = self._limits.member_evidence(member.profile.codex_home)
        return bool(evidence) and not self._limits.blocked(evidence) and not self._closed_member(member)

    def _signed_in(self, member: Member) -> bool:
        """An account without a login has no evidence. It takes no request."""
        return bool(self._limits.member_evidence(member.profile.codex_home))

    def _submit(
        self, submit: Callable[[Attempt], Any], reattach: Callable[[Attempt], Any] | None, attempt: Attempt
    ) -> Any:
        try:
            accepted = submit(attempt)
            if accepted is not None:
                return accepted
        except BridgeError as exc:
            if exc.code in AUTH_FAILURES:
                self._store.note(attempt.member.account, code=exc.code)
                raise
            if _refused(exc) or isinstance(exc, HistoryTooLarge):
                raise
            if isinstance(exc, AdmissionError) and (exc.submission != "unknown" or exc.output_seen):
                raise
            if reattach is None and not isinstance(exc, AdmissionError):
                raise
        except OSError:
            pass
        return self._recover(reattach, attempt)

    @staticmethod
    def _recover(reattach: Callable[[Attempt], Any] | None, attempt: Attempt) -> Any:
        if reattach is None:
            raise PoolError("pool_uncertain")
        try:
            return reattach(attempt)
        except (BridgeError, OSError) as exc:
            if getattr(exc, "code", None) in ("cyber_policy", "reader_timeout"):
                raise
            if how := closed_turn(exc):
                raise _Restart(exc, how) from None
            if getattr(exc, "code", None) in AUTH_FAILURES:
                raise  # Only a person can help. The intent stays, and the same request goes on after the sign-in.
            # A refusal during lookup says nothing about the original submission.
            raise _uncertain(exc) from None

    def _settle(self, settle, req: ProviderRequest, issuer: str, prior: Intent, waited: float) -> str:
        """Ask the member of an earlier request about its turn: `unsent`, `ended` or `dropped`."""
        member = next((m for m in self.config.members if m.account == prior.account), None)
        if not settle or not member:
            raise _uncertain()
        try:
            return settle(_attempt(member, req, issuer, prior), waited)
        except BridgeError as exc:
            if how := closed_turn(exc):
                # The intent ends with this refusal. The receipt stays open, so it cannot say so to the next message.
                raise _Restart(exc, how) from None
            raise
        except OSError:
            raise _uncertain() from None

    def _still_open(self, conv, route, exc, anew, environment, *, advancing=False):
        """Nobody can say how the original turn stands. Refuse, but not for ever: always raises."""
        if exc.code == "cyber_policy":
            raise exc
        cause = exc.__context__ if exc.code == "pool_uncertain" else exc
        # The bridge counts its own time for a turn that it can ask about.
        counted = isinstance(cause, BridgeError) and (
            cause.details.get("reconcile_after") or cause.details.get("operator_action") or cause.reason
        )
        # Another process owns the receipt while it works on the request. Its lock ends with it.
        owned = getattr(cause, "code", None) == "conversation_conflict"
        now = time.time()
        since = route.open_since or now
        age, stamp = replay.wait_clock(since, route.open_clock, time)
        rest = replay.MAX_OUTAGE_S - age
        if stamp is not route.open_clock:
            conv.save(replace(route, open_since=since, open_clock=stamp))
        if not counted and not owned and rest <= 0:
            closed = _Restart(None, "dropped")
            if environment != "none":
                closed = _Restart(_environment_effects(open_turn=True), "refused")
            self._reopen(conv, route, closed, anew, environment, advancing=advancing)
        if not counted and exc.code != "pool_uncertain":
            exc = _uncertain(exc)
        if not counted and not owned:
            # The client repeats about 30 times. With the true time it is still there when the wait ends.
            exc.retry_after = math.ceil(max(1, min(MAX_RETRY_S, rest)))
        raise exc from None

    def _reopen(self, conv, route, closed: _Restart, anew, environment, *, advancing=False):
        """Forget a turn that cannot run any more, and dispatch the request again if it may run: always raises."""
        prior, how = route.intent, closed.how
        if how == "unsent":
            conv.save(replace(route, intent=None, open_since=0, open_clock=None))
            raise closed
        if how == "refused" and not advancing and not prior.keyed:
            # Only the intent can recognize an equal repeat. The next message closes it.
            raise closed.cause
        # An equal repeat of a request that another one replaced, or that may have effects, must not run again.
        pointer = prior if prior.keyed and (advancing or how == "refused") else None
        fresh = anew and how != "refused"
        conv.save(
            Route(self.config.revision) if fresh else _after(route, environment),
            response="",
            prefix="" if fresh else None,
            completed=pointer,
            resume_only=how == "refused",
        )
        raise closed if fresh else closed.cause or PoolError("pool_replay_required")

    def reauthenticated(self, member: Member, account_id: str) -> None:
        """Operator event after a successful sign-in, never a request setting."""
        if member not in self.config.members:
            raise ProfileIsolationError("Not a member of this Dot pool.")
        if not isinstance(account_id, str):
            raise ProfileIsolationError("Missing verified Dot account.")
        member.verify_account(account_id)
        self._store.clear_quarantine(member.account)
        self._login_retry.pop(member.account, None)
