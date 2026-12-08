from dataclasses import dataclass, field, replace
import math
from threading import Lock
import time

from .credentials import CredentialContext, RefreshCredential, open_refresh
from .jsonio import decode_object
from .oauth_wire import OAuthFailure, _TOKEN_LIMIT, _bearer, _require_subject, _scope_set


class RefreshAttempt:
    __slots__ = ('_context', '_source_sha256', '_value', '_lock')

    def __init__(self, context: CredentialContext, blob: bytes, *, expected_sha256: str):
        self._value = open_refresh(context, blob, expected_sha256=expected_sha256)
        self._context = context
        self._source_sha256 = expected_sha256
        self._lock = Lock()

    def _take(self):
        with self._lock:
            value = self._value
            if value is None:
                raise OAuthFailure('oauth_refresh_consumed')
            self._value = None
            return self._context, self._source_sha256, value


@dataclass(frozen=True)
class StagedRefresh:
    context: CredentialContext
    source_sha256: str
    _access_token: str = field(repr=False)
    _refresh: RefreshCredential = field(repr=False)
    access_expires_monotonic: float
    requires_publish: bool


def _parse_response(raw, prior, started_wall):
    try:
        data = decode_object(raw, _TOKEN_LIMIT)
        access_token = data.get('access_token')
        replacement = data.get('refresh_token', prior.refresh_token)
        expires = data.get('expires_in')
        refresh_seconds = data.get('refresh_token_expires_in')
        if ('error' in data or data.get('token_type') != 'Bearer' or not _bearer(access_token)
                or not _bearer(replacement) or type(expires) is not int or not 0 < expires <= 7200
                or 'refresh_token_expires_in' in data and (type(refresh_seconds) is not int
                    or not 0 < refresh_seconds < 10**12 - math.floor(started_wall))):
            raise ValueError
    except ValueError:
        raise OAuthFailure('oauth_response_invalid') from None
    if 'scope' in data and _scope_set(data['scope']) != prior.scopes:
        raise OAuthFailure('oauth_scope_not_authorized')
    not_after = prior.refresh_not_after_utc
    if refresh_seconds is not None:
        observed_not_after = math.floor(started_wall) + refresh_seconds
        not_after = observed_not_after if not_after is None else min(not_after, observed_not_after)
    return access_token, expires, replace(prior, refresh_token=replacement, refresh_not_after_utc=not_after)


class RefreshVerifier:
    def __init__(self, wire, *, wall=time.time, clock=time.monotonic, timeout=8.):
        if type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise ValueError('Refresh verification timeout must be positive and at most 30 seconds.')
        self._wire = wire
        self._wall = wall
        self._clock = clock
        self._timeout = timeout

    @staticmethod
    def _now(clock):
        now = clock()
        if type(now) not in (int, float) or not 0 <= now < 10**12:
            raise OAuthFailure('oauth_deadline')
        return now

    def _check(self, deadline, access_expiry, grant_not_after):
        now = self._now(self._clock)
        if now >= deadline:
            raise OAuthFailure('oauth_deadline')
        if (access_expiry is not None and now >= access_expiry
                or grant_not_after is not None and self._now(self._wall) >= grant_not_after):
            raise OAuthFailure('oauth_token_expired')

    def verify(self, attempt: RefreshAttempt, *, admission=None) -> StagedRefresh:
        if type(attempt) is not RefreshAttempt:
            raise OAuthFailure('oauth_refresh_invalid')
        context, source_sha256, prior = attempt._take()
        started = self._now(self._clock)
        started_wall = self._now(self._wall)
        deadline = started + self._timeout
        self._check(deadline, None, prior.refresh_not_after_utc)
        if admission is not None:
            admission.before_exchange(deadline, prior.refresh_not_after_utc)
        raw = self._wire._exchange_refresh(context.client_id, prior.refresh_token, prior.client_secret, deadline)
        self._check(deadline, None, prior.refresh_not_after_utc)
        token, lifetime, candidate = _parse_response(raw, prior, started_wall)
        remaining = lifetime
        not_after = candidate.refresh_not_after_utc
        if not_after is not None:
            remaining = min(remaining, not_after - started_wall)
        access_expiry = started + remaining
        self._check(deadline, access_expiry, not_after)
        if admission is not None:
            admission.before_userinfo(min(deadline, access_expiry), not_after)
        result = self._wire.get_userinfo(token, deadline)
        self._check(deadline, access_expiry, not_after)
        _require_subject(result, context.subject)
        self._check(deadline, access_expiry, not_after)
        return StagedRefresh(context, source_sha256, token, candidate, access_expiry, candidate != prior)
