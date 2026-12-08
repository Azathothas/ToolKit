from dataclasses import dataclass, field
import re
import secrets
import time
from urllib.parse import urlencode

from . import rest_tls
from .jsonio import decode_object
from .oauth_loopback import CallbackGrant, _CALLBACK_PATH, _CLIENT_ID, pkce_challenge
from .oidc import GoogleIdentity, IdentityFailure, verify_google_id_token
from .rest_reads import BEARER, ReadFailure, TransportFault


_TOKEN_HOST = 'oauth2.googleapis.com'
_JWKS_HOST = 'www.googleapis.com'
_USERINFO_HOST = 'openidconnect.googleapis.com'
_READONLY = 'https://www.googleapis.com/auth/colaboratory.readonly'
_REQUIRED = frozenset({'openid', _READONLY})
_ALLOWED = _REQUIRED | {'email', 'https://www.googleapis.com/auth/userinfo.email'}
_TOKEN_LIMIT = 65_536
_KEYS_LIMIT = 65_536
_USERINFO_LIMIT = 16_384
_REDIRECT_URI = re.compile(r'http://127\.0\.0\.1:([1-9][0-9]{0,4})' + re.escape(_CALLBACK_PATH), re.ASCII)
_CODE = re.compile(r'[\x21-\x7e]{1,4096}', re.ASCII)
_CLIENT_SECRET = re.compile(r'[\x21-\x7e]{1,512}', re.ASCII)
_MESSAGES = {
    'oauth_grant_invalid': 'The OAuth callback grant does not match the fixed desktop flow.',
    'oauth_grant_consumed': 'This callback grant has already been handed to the token transport.',
    'oauth_refresh_invalid': 'The refresh attempt does not match the fixed desktop flow.',
    'oauth_refresh_consumed': 'This refresh attempt has already been consumed. It was not retried.',
    'oauth_deadline': 'The OAuth verification did not complete in time.',
    'oauth_tls_unverified': 'The Google OAuth service could not be verified with TLS.',
    'oauth_redirect': 'A Google OAuth endpoint redirected. It was not followed.',
    'oauth_transport_unavailable': 'A Google OAuth request did not complete. It was not retried.',
    'oauth_not_authorized': 'Google did not authorize the OAuth request.',
    'oauth_response_invalid': 'A Google OAuth response did not match the supported schema.',
    'oauth_scope_not_authorized': 'This OAuth grant does not match the approved read-only scope.',
    'oauth_subject_mismatch': 'Google UserInfo did not establish the signed ID-token subject.',
    'oauth_token_expired': 'The staged identity or access token expired before verification completed.',
}
_WIRE_REASONS = {
    'read_deadline': 'oauth_deadline',
    'read_tls_unverified': 'oauth_tls_unverified',
    'invalid_provider_response': 'oauth_response_invalid',
}


class OAuthFailure(Exception):
    def __init__(self, code):
        super().__init__(_MESSAGES[code])
        self.code = code


def _bearer(value):
    return type(value) is str and len(value) <= 8192 and BEARER.fullmatch(value) is not None


def _valid_client_secret(value):
    return value is None or type(value) is str and _CLIENT_SECRET.fullmatch(value) is not None


def _scope_set(scope):
    if type(scope) is not str or not 0 < len(scope) <= 2048:
        raise OAuthFailure('oauth_scope_not_authorized')
    parts = scope.split(' ')
    scopes = frozenset(parts)
    if not _REQUIRED <= scopes <= _ALLOWED or len(scopes) != len(parts):
        raise OAuthFailure('oauth_scope_not_authorized')
    return scopes


def _require_subject(wire_value, expected):
    try:
        info = decode_object(wire_value, _USERINFO_LIMIT)
    except ValueError:
        raise OAuthFailure('oauth_response_invalid') from None
    subject = info.get('sub')
    if type(subject) is not str or not subject.isascii() or not secrets.compare_digest(expected, subject):
        raise OAuthFailure('oauth_subject_mismatch')


def _form(grant):
    if (type(grant) is not CallbackGrant or type(grant.client_id) is not str
            or not _CLIENT_ID.fullmatch(grant.client_id) or type(grant.redirect_uri) is not str
            or type(grant.code) is not str or not _CODE.fullmatch(grant.code)):
        raise OAuthFailure('oauth_grant_invalid')
    redirect = _REDIRECT_URI.fullmatch(grant.redirect_uri)
    if redirect is None or int(redirect[1]) > 65535:
        raise OAuthFailure('oauth_grant_invalid')
    try:
        pkce_challenge(grant.verifier)
    except ValueError:
        raise OAuthFailure('oauth_grant_invalid') from None
    return urlencode({'client_id': grant.client_id, 'code': grant.code, 'code_verifier': grant.verifier,
                      'grant_type': 'authorization_code', 'redirect_uri': grant.redirect_uri}).encode('ascii')


class GoogleOAuthWire:
    def __init__(self):
        try:
            self._context = rest_tls._windows_roots()
        except ReadFailure:
            raise OAuthFailure('oauth_tls_unverified') from None

    def _request(self, host, method, path, deadline, limit, *, token=None, body=None):
        lines = [f'{method} {path} HTTP/1.1', f'Host: {host}', 'Connection: close',
                 'Accept: application/json', 'Accept-Encoding: identity']
        if body is not None:
            lines.extend(('Content-Type: application/x-www-form-urlencoded', f'Content-Length: {len(body)}'))
        if token is not None:
            lines.append(f'Authorization: Bearer {token}')
        message = ('\r\n'.join(lines) + '\r\n\r\n').encode('ascii')
        if body is not None:
            message += body
        try:
            result = rest_tls._send(self._context, host, method, message, deadline, limit)
        except ReadFailure as error:
            raise OAuthFailure(_WIRE_REASONS.get(error.code, 'oauth_transport_unavailable')) from None
        except TransportFault:
            raise OAuthFailure('oauth_transport_unavailable') from None
        if result.status == 200:
            return result.body
        if 300 <= result.status < 400:
            raise OAuthFailure('oauth_redirect')
        if result.status in (400, 401, 403):
            raise OAuthFailure('oauth_not_authorized')
        raise OAuthFailure('oauth_transport_unavailable')

    def exchange_code(self, grant: CallbackGrant, deadline: float) -> bytes:
        form = _form(grant)
        if not grant._claim_exchange():
            raise OAuthFailure('oauth_grant_consumed')
        return self._request(_TOKEN_HOST, 'POST', '/token', deadline, _TOKEN_LIMIT, body=form)

    def _exchange_refresh(self, client_id, refresh_token, client_secret, deadline):
        if (type(client_id) is not str or not _CLIENT_ID.fullmatch(client_id)
                or not _bearer(refresh_token) or not _valid_client_secret(client_secret)):
            raise OAuthFailure('oauth_refresh_invalid')
        fields = {'client_id': client_id, 'grant_type': 'refresh_token', 'refresh_token': refresh_token}
        if client_secret is not None:
            fields['client_secret'] = client_secret
        form = urlencode(fields).encode('ascii')
        return self._request(_TOKEN_HOST, 'POST', '/token', deadline, _TOKEN_LIMIT, body=form)

    def get_keys(self, deadline: float) -> bytes:
        return self._request(_JWKS_HOST, 'GET', '/oauth2/v3/certs', deadline, _KEYS_LIMIT)

    def get_userinfo(self, token: str, deadline: float) -> bytes:
        if not _bearer(token):
            raise OAuthFailure('oauth_response_invalid')
        return self._request(_USERINFO_HOST, 'GET', '/v1/userinfo', deadline, _USERINFO_LIMIT, token=token)


@dataclass(frozen=True)
class _TokenEvidence:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    id_token: str = field(repr=False)
    scopes: frozenset[str]
    expires_in: int
    refresh_expires_in: int | None


def _parse_tokens(body):
    try:
        data = decode_object(body, _TOKEN_LIMIT)
        access_token = data.get('access_token')
        refresh_token = data.get('refresh_token')
        id_token = data.get('id_token')
        expires_in = data.get('expires_in')
        refresh_expiry = data.get('refresh_token_expires_in')
        if (not _bearer(access_token) or not _bearer(refresh_token) or type(id_token) is not str
                or not 0 < len(id_token) <= 16_384 or data.get('token_type') != 'Bearer'
                or type(expires_in) is not int or not 0 < expires_in <= 7200
                or 'error' in data or 'refresh_token_expires_in' in data
                and (type(refresh_expiry) is not int or not 0 < refresh_expiry < 10**12)):
            raise ValueError
    except ValueError:
        raise OAuthFailure('oauth_response_invalid') from None
    scopes = _scope_set(data.get('scope'))
    return _TokenEvidence(access_token, refresh_token, id_token, scopes, expires_in, refresh_expiry)


@dataclass(frozen=True)
class VerifiedLogin:
    identity: GoogleIdentity
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    scopes: frozenset[str]
    access_expires_monotonic: float
    refresh_expires_in: int | None


class LoginVerifier:
    def __init__(self, wire, *, wall=time.time, clock=time.monotonic, timeout=8.):
        if type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise ValueError('OAuth verification timeout must be positive and at most 30 seconds.')
        self._wire = wire
        self._clock = clock
        self._wall = wall
        self._timeout = timeout

    def _check_time(self, deadline, access_expiry=None, identity=None):
        now = self._clock()
        if now >= deadline:
            raise OAuthFailure('oauth_deadline')
        if access_expiry is not None and now >= access_expiry:
            raise OAuthFailure('oauth_token_expired')
        if identity is not None and self._wall() >= identity.expires_at:
            raise OAuthFailure('oauth_token_expired')

    def verify(self, grant: CallbackGrant) -> VerifiedLogin:
        started = self._clock()
        deadline = started + self._timeout
        raw = self._wire.exchange_code(grant, deadline)
        self._check_time(deadline)
        evidence = _parse_tokens(raw)
        access_expiry = started + evidence.expires_in
        self._check_time(deadline, access_expiry)
        jwks = self._wire.get_keys(deadline)
        self._check_time(deadline, access_expiry)
        try:
            identity = verify_google_id_token(evidence.id_token, jwks, client_id=grant.client_id, nonce=grant.nonce,
                                              access_token=evidence.access_token, now=self._wall())
        except IdentityFailure as error:
            raise OAuthFailure('oauth_not_authorized') from error
        self._check_time(deadline, access_expiry, identity)
        wire_value = self._wire.get_userinfo(evidence.access_token, deadline)
        self._check_time(deadline, access_expiry, identity)
        _require_subject(wire_value, identity.subject)
        self._check_time(deadline, access_expiry, identity)
        return VerifiedLogin(identity, evidence.access_token, evidence.refresh_token, evidence.scopes,
                             access_expiry, evidence.refresh_expires_in)
