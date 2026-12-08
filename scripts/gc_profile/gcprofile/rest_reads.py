from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
import math
import re
import time
from typing import Mapping, Protocol

from . import consumer


ORIGIN = 'https://colaboratory.googleapis.com'
READ_SCOPES = frozenset({'https://www.googleapis.com/auth/colaboratory.readonly',
                         'https://www.googleapis.com/auth/colaboratory'})
BEARER = re.compile(r'[A-Za-z0-9._~+/-]+=*', re.ASCII)
PROJECT = re.compile(r'[a-z][a-z0-9-]{4,28}[a-z0-9]', re.ASCII)
ROUTE_SUBSCRIPTION = '/v1beta/subscription'
ROUTE_ELIGIBILITY = '/v1beta/runtimespecs'
ROUTE_RUNTIMES = '/v1beta/runtimes'
MESSAGES = {
    'invalid_runtime_name': 'Expected a consumer runtime resource name.',
    'read_not_authorized': 'The credential does not authorize this consumer read.',
    'provider_redirect': 'The first-party read returned a redirect. It was not followed.',
    'read_tls_unverified': 'The connection could not verify the first-party service with TLS.',
    'runtime_not_observed': 'No runtime observation was obtained. This is not proof of release.',
    'read_deadline': 'The consumer read did not complete within its deadline.',
    'read_unavailable': 'The consumer read did not return a successful response.',
    'invalid_provider_response': 'The provider observation did not match the supported schema.',
}


class ReadFailure(Exception):
    def __init__(self, code, exit_code):
        super().__init__(MESSAGES[code])
        self.code = code
        self.exit_code = exit_code


class TransportFault(Exception):
    """Transient transport failure; exception contents are not emitted."""


@dataclass(frozen=True)
class ReadAuthorization:
    token: str = field(repr=False)
    scopes: frozenset[str]
    quota_project: str | None = None

    def _headers(self):
        if (not isinstance(self.token, str) or len(self.token) > 8192 or not BEARER.fullmatch(self.token)
                or not READ_SCOPES.intersection(self.scopes)):
            raise ReadFailure('read_not_authorized', 3)
        headers = {'Authorization': f'Bearer {self.token}', 'Accept': 'application/json'}
        if self.quota_project is not None:
            if not isinstance(self.quota_project, str) or not PROJECT.fullmatch(self.quota_project):
                raise ReadFailure('read_not_authorized', 3)
            headers['X-Goog-User-Project'] = self.quota_project
        return headers


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)


class GetTransport(Protocol):
    def get(self, path: str, headers: Mapping[str, str], deadline: float) -> Response:
        """GET only at ORIGIN, no redirects, honoring the monotonic deadline."""


def _retry_after(headers: Mapping[str, str], wall) -> float | None:
    values = [value.strip() for name, value in headers.items() if name.lower() == 'retry-after']
    if len(values) != 1 or not values[0]:
        return None
    value = values[0]
    if value.isascii() and value.isdecimal():
        seconds = value.lstrip('0') or '0'
        return math.inf if len(seconds) > 9 else float(seconds)
    try:
        date = parsedate_to_datetime(value)
        if date is not None and date.tzinfo is not None:
            return max(0.0, date.timestamp() - wall())
    except (ValueError, OverflowError, OSError):
        pass
    return None


class Reader:
    def __init__(self, auth: ReadAuthorization, transport: GetTransport, *, clock=time.monotonic,
                 sleep=time.sleep, wall=time.time, timeout: float = 8):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('The read budget must be finite and positive.')
        self._auth = auth
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._wall = wall
        self._timeout = timeout

    def _check_deadline(self, deadline):
        if self._clock() >= deadline:
            raise ReadFailure('read_deadline', 7)

    def _read(self, path, project, *, exact_runtime=False):
        deadline = self._clock() + self._timeout
        headers = self._auth._headers()
        for attempt in range(3):
            self._check_deadline(deadline)
            response = None
            try:
                response = self._transport.get(path, headers.copy(), deadline)
            except TransportFault:
                pass
            self._check_deadline(deadline)
            if response is not None:
                status = response.status
                if status == 200:
                    try:
                        result = project(response.body)
                    except ValueError:
                        raise ReadFailure('invalid_provider_response', 6) from None
                    self._check_deadline(deadline)
                    return result
                if 300 <= status < 400:
                    raise ReadFailure('provider_redirect', 6)
                if status in (401, 403):
                    raise ReadFailure('read_not_authorized', 3)
                if status == 404 and exact_runtime:
                    raise ReadFailure('runtime_not_observed', 6)
                if status != 429 and not 500 <= status <= 599:
                    raise ReadFailure('read_unavailable', 6)
            if attempt == 2:
                break
            delay = _retry_after(response.headers, self._wall) if response is not None else None
            if delay is None:
                delay = 0.25 * (2 ** attempt)
            if delay >= deadline - self._clock():
                raise ReadFailure('read_deadline', 7)
            if delay:
                self._sleep(delay)
        raise ReadFailure('read_unavailable', 6)

    def subscription(self):
        return self._read(ROUTE_SUBSCRIPTION, consumer.subscription)

    def cpu_specs(self):
        return self._read(ROUTE_ELIGIBILITY, consumer.cpu_specs)

    def runtimes(self):
        return self._read(ROUTE_RUNTIMES, consumer.runtime_list)

    def runtime(self, name: str):
        if not isinstance(name, str) or not consumer.RUNTIME_NAME.fullmatch(name):
            raise ReadFailure('invalid_runtime_name', 2)
        return self._read(f'/v1beta/{name}', lambda raw: consumer.runtime_status(raw, name),
                          exact_runtime=True)
