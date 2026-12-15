# SPDX-License-Identifier: 0BSD
"""Operator-consented Dot worker routing behind the stable dot_bridge provider."""

from __future__ import annotations

import copy
import json
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

from filelock import FileLock, Timeout

from .affinity import Affinity, Conversation, Intent, PoolError, Route, digest
from .errors import BridgeError, ProfileIsolationError, ValidationError
from .profiles import Member, PoolConfig
from .provider_bridge import CALL_TYPES, OUTPUT_TYPES, ProviderRequest, item_hash

PROBE_INTERVAL = 420
FAILOVER_HEADER = "x-dot-bridge-profile-failover"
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


def _prefixes(seed: str, items: Sequence[dict]) -> list[str]:
    tips = []
    for item in items:
        seed = digest(seed, item_hash(item))
        tips.append(seed)
    return tips


def _portable(req: ProviderRequest) -> bool:
    """An exact replay must carry both halves of each tool exchange and resolved content."""
    calls: dict[str, str] = {}
    seen = set()
    # Also bound non-HTTP adapters. Never clip items, tools or context to make a move fit.
    remaining = 64 * 1024 * 1024
    for part in json.JSONEncoder(ensure_ascii=False).iterencode([req.instructions, req.tools, req.items]):
        remaining -= len(part.encode("utf-8"))
        if remaining < 0:
            return False
    for item in req.items:
        kind = item.get("type")
        call_id = item.get("call_id")
        if kind in CALL_TYPES:
            if not isinstance(call_id, str) or not call_id or call_id in seen:
                return False
            calls[call_id] = kind + "_output"
            seen.add(call_id)
        elif kind in OUTPUT_TYPES:
            if not isinstance(call_id, str) or calls.pop(call_id, None) != kind:
                return False
        elif kind not in ("message", "reasoning"):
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
    return bool(req.items) and not calls


def _attempt(member: Member, req: ProviderRequest, scope: str, intent: Intent) -> Attempt:
    # The adapter may resolve a member-specific alias in place. Never let a previous
    # member's mutations (including upstream identifiers) enter the next attempt.
    request = copy.deepcopy(req)
    request.conv_id = intent.binding
    request.conv_source = "header"
    request.meta = {k: v for k, v in request.meta.items() if k in ("agent_name", "request_kind")}
    if intent.fresh:
        request.previous_response_id = None
        request.turn_id = None
        request.submission_key = None
        for item in request.items:
            for key in ("thread_id", "request_id", "response_id", "turn_id", "id", "encrypted_content"):
                item.pop(key, None)
    return Attempt(member, request, digest(scope, member.account), intent.receipt_key, intent.fresh, intent.failover)


@dataclass
class Turn:
    exchange: Any
    attempt: Attempt
    _conversation: Conversation
    _tip: str
    _replayable: bool

    @property
    def member(self) -> Member:
        return self.attempt.member

    @property
    def headers(self) -> dict[str, str]:
        return {FAILOVER_HEADER: "1"} if self.attempt.failover else {}

    def finish(
        self,
        *,
        response_id: str | None = None,
        pending: Sequence[str] = (),
        output_items: Sequence[dict] | None = None,
        error_code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        """Publish only after member close. Omitted output cannot prove a subsequent full replay."""
        conv = self._conversation
        if not conv.route.intent:
            raise PoolError("pool_uncertain")
        tips = _prefixes(self._tip, output_items or ())
        route = replace(
            conv.route,
            intent=None,
            pending=tuple(digest(c) for c in pending),
            replayable=self._replayable and output_items is not None,
        )
        response = digest(response_id) if response_id and self.attempt.request.store else ""
        detach = conv.key == digest("one", conv.route.intent.fingerprint)
        conv.save(route, response=response, prefix=tips[-1] if tips else self._tip, detach=detach)
        if error_code in AUTH_FAILURES or error_code == "dot_worker_limit":
            conv.store.note(self.member.account, code=error_code, retry_after=retry_after or 0)
        elif error_code is None:
            conv.store.note(self.member.account, success=True)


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
        capacity: int = 8,
        queue_s: float = 1.0,
    ):
        if config.probe and probe is None:
            raise ValidationError("A Dot pool with canaries requires a worker probe adapter.")
        if capacity < 1 or queue_s < 0:
            raise ValidationError("Invalid Dot pool capacity or queue duration.")
        self.config = config
        self._store = Affinity(config.root)
        self._probe = probe if config.probe else None
        self._capacity = capacity
        self._queue_s = queue_s
        self._condition = threading.Condition()
        self._load = {m.account: _Load() for m in config.members}
        self._sequence = 0

    def _check(self, member: Member) -> bool:
        """Stale accounts get one minimal sticky canary across concurrent gateway processes."""
        health = self._store.health(member.account)
        now = time.time()
        if health.quarantined or health.until > now:
            return False
        if self._probe is None:
            return health.limits < 2
        if not health.failures and 0 <= now - health.success < PROBE_INTERVAL:
            return True
        guard = FileLock(self.config.root / (member.account + ".probe.lock"), mode=0o600)
        try:
            guard.acquire(timeout=0)
        except Timeout:
            return False
        try:
            health = self._store.health(member.account)
            now = time.time()
            if health.quarantined or health.until > now:
                return False
            if not health.failures and 0 <= now - health.success < PROBE_INTERVAL:
                return True
            request = dict(
                plane="worker",
                model="gpt-6.3-astra",
                effort="low",
                conv_id=digest("probe", self.config.id, member.account),
                input="Reply with the single word OK.",
                probe=True,
            )
            try:
                result = self._probe(member, request)
            except (BridgeError, OSError) as exc:
                result = ProbeResult("failed", getattr(exc, "code", None), getattr(exc, "retry_after", None))
            ok = isinstance(result, ProbeResult) and result.status == "completed" and result.code is None
            if not isinstance(result, ProbeResult):
                result = ProbeResult("unknown")
            self._store.note(
                member.account, success=ok, code=result.code, retry_after=result.retry_after or 0, probe=True
            )
            return ok
        finally:
            guard.release()

    @contextmanager
    def _reserve(self, candidates: list[Member], deadline: float | None, *, resume: bool) -> Iterator[Member]:
        """No network, callback or sleep while holding the load mutex."""
        end = time.monotonic() + self._queue_s
        if deadline is not None:
            end = min(end, deadline)
        delays = []
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise PoolError()
            remaining = candidates.copy()
            while remaining:
                # Choose and reserve in one critical section. Health checks can block,
                # so concurrent arrivals must already see this tentative reservation.
                with self._condition:
                    member = min(remaining, key=lambda m: (self._load[m.account].running, self._load[m.account].used))
                    load = self._load[member.account]
                    if load.running >= self._capacity:
                        break
                    load.running += 1
                remaining.remove(member)
                try:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise PoolError()
                    if not resume and not self._check(member):
                        state = self._store.health(member.account)
                        if state.limits:
                            delays.append(state.until - time.time())
                        continue
                    with self._condition:
                        self._sequence += 1
                        load.used = self._sequence
                    if deadline is not None and time.monotonic() >= deadline:
                        raise PoolError()
                    yield member
                finally:
                    with self._condition:
                        load.running -= 1
                        self._condition.notify_all()
                return
            left = end - time.monotonic()
            if left <= 0 or not candidates:
                if delays:
                    raise PoolError(status_code=429, retry_after=min(delays))
                raise PoolError()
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

    @contextmanager
    def dispatch(
        self,
        req: ProviderRequest,
        *,
        principal_id: str,
        submit: Callable[[Attempt], Any],
        compatible: Callable[[Member, ProviderRequest], bool],
        reattach: Callable[[Attempt], Any] | None = None,
        full_history: bool = False,
        artifact_account: str | None = None,
        environment: str = "none",
        pinned_profile: str | None = None,
        deadline: float | None = None,
    ) -> Iterator[Turn]:
        self._validate(req, principal_id, pinned_profile, environment)
        if deadline is not None and time.monotonic() >= deadline:
            raise PoolError()
        scope = digest(principal_id, self.config.id, req.agent_name, req.lane)
        seed = digest(scope, self.config.revision)
        previous = digest(req.previous_response_id) if req.previous_response_id else ""
        explicit = digest(req.conv_id) if req.conv_id and req.conv_source != "cache_key" else ""
        tips = _prefixes(seed, req.items)
        fingerprint = digest(
            seed,
            tips[-1:],
            previous,
            req.model,
            req.effort,
            req.context_window,
            req.instructions,
            req.tools,
            req.tool_note,
            req.submission_key,
            req.turn_id,
            req.wire,
            req.service_tier,
            req.store,
            (req.client_policy.sandbox, req.client_policy.network, req.client_policy.never)
            if req.client_policy
            else None,
            environment,
            artifact_account,
        )
        outputs = [digest(i.get("call_id")) for i in req.items if i.get("type") in OUTPUT_TYPES]
        with self._store.lock(
            scope=scope,
            revision=self.config.revision,
            explicit=explicit,
            previous=previous,
            prefixes=tips,
            outputs=outputs,
            fallback=digest("one", fingerprint),
            deadline=deadline,
        ) as conv:
            route = conv.route
            if route.intent and route.intent.fingerprint != fingerprint:
                raise PoolError("pool_uncertain")
            if route.account and route.environment != environment:
                raise ProfileIsolationError("A pooled conversation cannot change its worker environment.")
            if route.account and artifact_account is not None and route.account != artifact_account:
                raise ProfileIsolationError("A pooled conversation cannot use another account's artifacts.")
            matched = bool(conv.prefix and conv.prefix in tips)
            if not previous and not matched and set(outputs).intersection(route.pending):
                raise PoolError("pool_replay_required")
            complete = full_history is True and not previous and (not conv.prefix or (matched and route.replayable))
            if route.revision != self.config.revision:
                old_tips = _prefixes(digest(scope, route.revision), req.items)
                if (
                    full_history is not True
                    or previous
                    or not route.replayable
                    or conv.prefix not in old_tips
                    or not _portable(req)
                ):
                    raise PoolError("pool_replay_required")
                route = Route(self.config.revision)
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
            pinned = bool(route.pending or environment != "none" or artifact_account is not None)
            can_move = not pinned and complete
            if not route.account and not route.intent and outputs and (not complete or not _portable(req)):
                raise PoolError("pool_replay_required")
            if (
                route.refused
                and not route.intent
                and self._check(next(m for m in self.config.members if m.account == route.account))
            ):
                route = replace(route, refused=False)
            if route.refused and not route.intent and (not can_move or not _portable(req)):
                raise PoolError("pool_replay_required")
            owner = route.intent.account if route.intent else route.account
            failover = route.intent.failover if route.intent else route.refused
            skipped = {owner} if route.refused and not route.intent else set()
            while True:
                candidates = [
                    m
                    for m in self.config.members
                    if m.account not in skipped
                    and (not owner or owner in skipped or m.account == owner)
                    and (artifact_account is None or m.account == artifact_account)
                ]
                if not candidates and artifact_account is not None:
                    raise ProfileIsolationError("Unknown artifact owner.")
                if not route.intent:
                    candidates = [m for m in candidates if compatible(m, copy.deepcopy(req)) is True]
                with self._reserve(candidates, deadline, resume=bool(route.intent)) as member:
                    fresh = member.account != route.account
                    intent = route.intent or Intent(
                        member.account,
                        secrets.token_hex(24) if fresh else route.binding,
                        fingerprint,
                        digest(seed, member.account, explicit, fingerprint)
                        if req.submission_key or req.turn_id
                        else secrets.token_hex(32),
                        fresh,
                        failover,
                    )
                    attempt = _attempt(member, req, seed, intent)
                    if route.intent:
                        exchange = self._recover(reattach, attempt)
                    else:
                        conv.save(replace(route, intent=intent))
                        try:
                            exchange = self._submit(submit, reattach, attempt)
                        except AdmissionError as exc:
                            if exc.submission != "rejected" or exc.output_seen is not False:
                                raise
                            if exc.code != "dot_worker_limit":
                                conv.save(route)
                                raise
                            self._store.note(member.account, code=exc.code, retry_after=exc.retry_after or 0)
                            if route.account and not pinned:
                                route = replace(route, refused=True)
                            conv.save(route)
                            skipped.add(member.account)
                            if pinned or len(skipped) == len(self.config.members):
                                delay = self._store.health(member.account).until - time.time()
                                raise PoolError(status_code=429, retry_after=delay) from None
                            if not can_move or not _portable(req):
                                raise PoolError("pool_replay_required") from None
                            failover = True
                            continue
                        except (ValidationError, ProfileIsolationError):
                            conv.save(route)
                            raise
                    if exchange is None:
                        raise PoolError("pool_uncertain")
                    try:
                        conv.save(
                            replace(
                                route,
                                account=member.account,
                                binding=intent.binding,
                                environment=environment,
                                intent=intent,
                                refused=False,
                            )
                        )
                    except BaseException:
                        if hasattr(exchange, "close"):
                            exchange.close(client_gone=True)
                        raise
                    yield Turn(exchange, attempt, conv, tip, replayable)
                    return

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
            if isinstance(exc, (ValidationError, ProfileIsolationError)):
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
        except (BridgeError, OSError):
            # A refusal during lookup says nothing about the original submission.
            raise PoolError("pool_uncertain") from None

    def reauthenticated(self, member: Member, account_id: str) -> None:
        """Operator event after a successful sign-in, never a request setting."""
        if member not in self.config.members:
            raise ProfileIsolationError("Not a member of this Dot pool.")
        member.verify_account(account_id)
        self._store.clear_quarantine(member.account)
