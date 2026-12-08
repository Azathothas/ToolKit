import base64
from dataclasses import dataclass, field
import hashlib
import math
import re
import secrets
import socket
from threading import Lock
import time
from urllib.parse import parse_qsl, urlencode


_ISSUER = 'https://accounts.google.com'
_AUTHORIZATION_ENDPOINT = _ISSUER + '/o/oauth2/v2/auth'
_SCOPES = 'openid email https://www.googleapis.com/auth/colaboratory.readonly'
_CLIENT_ID = re.compile(r'[A-Za-z0-9_-]{1,180}\.apps\.googleusercontent\.com', re.ASCII)
_VERIFIER = re.compile(r'[A-Za-z0-9._~-]{43,128}', re.ASCII)
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~A-Za-z0-9-]+", re.ASCII)
_VISIBLE = re.compile(r'[\x21-\x7e]+', re.ASCII)
_BAD_PERCENT = re.compile(r'%(?![0-9A-Fa-f]{2})', re.ASCII)
_CALLBACK_PATH = '/oauth2/callback'
_MAX_HEADER_BYTES = 8192
_MESSAGES = {
    'oauth_attempt_closed': 'The OAuth attempt is not available.',
    'oauth_callback_busy': 'The OAuth attempt already has a callback receiver.',
    'oauth_callback_deadline': 'No verified OAuth callback arrived within the deadline.',
    'oauth_loopback_unavailable': 'The private loopback OAuth listener is unavailable.',
    'oauth_consent_denied': 'Google consent was not granted.',
    'oauth_callback_rejected': 'Google did not return an authorization code.',
}


class CallbackFailure(Exception):
    def __init__(self, code):
        super().__init__(_MESSAGES[code])
        self.code = code


def pkce_challenge(verifier: str) -> str:
    if not isinstance(verifier, str) or not _VERIFIER.fullmatch(verifier):
        raise ValueError('Invalid PKCE verifier.')
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')


@dataclass(frozen=True)
class CallbackGrant:
    client_id: str
    redirect_uri: str = field(repr=False)
    code: str = field(repr=False)
    verifier: str = field(repr=False)
    nonce: str = field(repr=False)
    _exchange_lock: Lock = field(init=False, repr=False, compare=False, default_factory=Lock)
    _exchange_claimed: bool = field(init=False, repr=False, compare=False, default=False)

    def _claim_exchange(self):
        with self._exchange_lock:
            if self._exchange_claimed:
                return False
            object.__setattr__(self, '_exchange_claimed', True)
            return True


def _read_head(peer, deadline):
    buffer = bytearray()
    while len(buffer) < _MAX_HEADER_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            peer.settimeout(remaining)
            chunk = peer.recv(min(2048, _MAX_HEADER_BYTES - len(buffer)))
        except OSError:
            return None
        if not chunk:
            return None
        buffer.extend(chunk)
        marker = buffer.find(b'\r\n\r\n')
        if marker >= 0:
            if marker + 4 != len(buffer):
                return None
            try:
                return buffer[:marker].decode('ascii')
            except UnicodeError:
                return None
    return None


def _query(head, host):
    if head is None:
        return None
    first, *headers = head.split('\r\n')
    parts = first.split(' ')
    if len(parts) != 3 or parts[0] != 'GET' or parts[2] not in ('HTTP/1.1', 'HTTP/1.0'):
        return None
    path, _, query = parts[1].partition('?')
    if path != _CALLBACK_PATH or not _VISIBLE.fullmatch(query) or '#' in query or _BAD_PERCENT.search(query):
        return None
    attributes = {}
    for header in headers:
        name, separator, value = header.partition(':')
        if not separator or not _HEADER_NAME.fullmatch(name) or any(
                ord(char) < 32 and char != '\t' or ord(char) == 127 for char in value):
            return None
        name = name.lower()
        if name in ('host', 'content-length', 'transfer-encoding'):
            if name in attributes:
                return None
            attributes[name] = value.strip(' \t')
    if (attributes.get('host') != host or 'transfer-encoding' in attributes
            or attributes.get('content-length', '0') != '0'):
        return None
    try:
        items = parse_qsl(query, keep_blank_values=True, strict_parsing=True, encoding='utf-8', errors='strict',
                          max_num_fields=32)
    except ValueError:
        return None
    result = dict(items)
    return result if len(items) == len(result) else None


def _reply(peer, *, accepted, deadline):
    if accepted:
        status = '200 OK'
        body = b'Callback received. Return to gc_profile to finish verification.\n'
    else:
        status = '400 Bad Request'
        body = b'Callback not accepted. Return to gc_profile for the result.\n'
    packet = (f'HTTP/1.1 {status}\r\nConnection: close\r\nContent-Type: text/plain; charset=utf-8\r\n'
              f'Content-Length: {len(body)}\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n'
              'Content-Security-Policy: default-src \'none\'; frame-ancestors \'none\'\r\n'
              'X-Content-Type-Options: nosniff\r\n\r\n').encode('ascii') + body
    remaining = deadline - time.monotonic()
    if remaining > 0:
        try:
            peer.settimeout(min(.25, remaining))
            peer.sendall(packet)
        except OSError:
            pass


class LoginAttempt:
    def __init__(self, client_id: str, *, timeout: float = 120.):
        if type(client_id) is not str or not _CLIENT_ID.fullmatch(client_id):
            raise ValueError('Expected a Google OAuth client identifier.')
        if type(timeout) not in (int, float) or not 0 < timeout <= 120 or not math.isfinite(timeout):
            raise ValueError('OAuth callback timeout must be positive and at most 120 seconds.')
        self._client_id = client_id
        self._timeout = timeout
        self._lock = Lock()
        self._server = None
        self._started = self._waiting = False
        self._state = self._nonce = self._verifier = None

    def __enter__(self):
        with self._lock:
            if self._started:
                raise CallbackFailure('oauth_attempt_closed')
            self._started = True
            server = None
            try:
                server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                    server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                server.bind(('127.0.0.1', 0))
                server.listen(4)
                self._host = f'127.0.0.1:{server.getsockname()[1]}'
                self._redirect_uri = f'http://{self._host}{_CALLBACK_PATH}'
                self._state = secrets.token_urlsafe(32)
                self._nonce = secrets.token_urlsafe(32)
                self._verifier = secrets.token_urlsafe(32)
                self._deadline = time.monotonic() + self._timeout
                self._server = server
            except BaseException as error:
                if server is not None:
                    server.close()
                self._state = self._nonce = self._verifier = None
                if isinstance(error, OSError):
                    raise CallbackFailure('oauth_loopback_unavailable') from None
                raise
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._close()

    def _close_locked(self):
        if self._server is not None:
            self._server.close()
            self._server = None
        self._state = self._nonce = self._verifier = None

    def _close(self):
        with self._lock:
            self._close_locked()

    def _check_open_locked(self):
        if self._server is None:
            raise CallbackFailure('oauth_attempt_closed')
        if time.monotonic() >= self._deadline:
            self._close_locked()
            raise CallbackFailure('oauth_callback_deadline')

    def _consume(self):
        with self._lock:
            self._check_open_locked()
            self._close_locked()

    def authorization_url(self) -> str:
        with self._lock:
            self._check_open_locked()
            return _AUTHORIZATION_ENDPOINT + '?' + urlencode({
                'client_id': self._client_id, 'redirect_uri': self._redirect_uri, 'response_type': 'code',
                'scope': _SCOPES, 'state': self._state, 'nonce': self._nonce,
                'code_challenge': pkce_challenge(self._verifier), 'code_challenge_method': 'S256',
                'access_type': 'offline', 'prompt': 'select_account consent',
            })

    def _wait(self, server, state, nonce, verifier):
        while True:
            with self._lock:
                self._check_open_locked()
                remaining = max(0., self._deadline - time.monotonic())
            if remaining == 0.:
                raise CallbackFailure('oauth_callback_deadline')
            try:
                server.settimeout(remaining)
                peer, address = server.accept()
            except TimeoutError:
                raise CallbackFailure('oauth_callback_deadline') from None
            except OSError:
                raise CallbackFailure('oauth_loopback_unavailable') from None
            with peer:
                if address[0] != '127.0.0.1':
                    continue
                fields = _query(_read_head(peer, min(self._deadline, time.monotonic() + 1.)), self._host)
                if time.monotonic() >= self._deadline:
                    raise CallbackFailure('oauth_callback_deadline')
                if fields is not None and fields.get('iss', _ISSUER) == _ISSUER:
                    supplied_state = fields.get('state', '')
                    if supplied_state.isascii() and secrets.compare_digest(state, supplied_state):
                        code = fields.get('code')
                        error = fields.get('error')
                        if code is not None and error is None and len(code) <= 4096 and _VISIBLE.fullmatch(code):
                            self._consume()
                            _reply(peer, accepted=True, deadline=self._deadline)
                            return CallbackGrant(self._client_id, self._redirect_uri, code, verifier, nonce)
                        if code is None and error and _VISIBLE.fullmatch(error):
                            self._consume()
                            _reply(peer, accepted=False, deadline=self._deadline)
                            reason = 'oauth_consent_denied' if error == 'access_denied' else 'oauth_callback_rejected'
                            raise CallbackFailure(reason)
                _reply(peer, accepted=False, deadline=self._deadline)

    def wait(self) -> CallbackGrant:
        with self._lock:
            if self._waiting and self._server is not None:
                raise CallbackFailure('oauth_callback_busy')
            self._check_open_locked()
            self._waiting = True
            server, state, nonce, verifier = self._server, self._state, self._nonce, self._verifier
        try:
            return self._wait(server, state, nonce, verifier)
        finally:
            self._close()
