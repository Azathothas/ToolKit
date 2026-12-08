from dataclasses import dataclass, field
import hashlib
import json
import re
import secrets
from struct import Struct
from uuid import UUID

from . import _dpapi_native
from .jsonio import decode_object
from .oauth_loopback import _CLIENT_ID
from .oauth_wire import _ALLOWED, _REQUIRED, _bearer, _valid_client_secret
from .oidc import ISSUER
from .rest_reads import ORIGIN, PROJECT, ROUTE_ELIGIBILITY, ROUTE_RUNTIMES, ROUTE_SUBSCRIPTION


MAX_SEALED_BYTES = 65_536
_MAX_PAYLOAD_BYTES = 12_288
_SHA256 = re.compile(r'[0-9a-f]{64}', re.ASCII)
_SUBJECT = re.compile(r'[\x21-\x7e]{1,255}', re.ASCII)
_MAGIC = b'GCPFCRD1'
_HEADER = Struct('>8sI32s32s')
_MAX_FRAME_BYTES = _HEADER.size + _MAX_PAYLOAD_BYTES
_DOMAIN = b'gc_profile/first-party-refresh/v1\x00'
_MESSAGES = {
    'credential_context_invalid': 'The credential context is incomplete or unsupported.',
    'credential_payload_invalid': 'The credential payload is incomplete or unsupported.',
    'credential_protection_unavailable': 'Windows current-user credential protection is unavailable.',
    'credential_open_refused': 'The protected credential did not match its recorded context or digest.',
}


class CredentialFailure(Exception):
    def __init__(self, code):
        super().__init__(_MESSAGES[code])
        self.code = code


def _uuid4(value):
    if type(value) is not str or len(value) != 36:
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


@dataclass(frozen=True)
class CredentialContext:
    profile_instance: str
    generation: str
    issuer: str
    subject: str = field(repr=False)
    client_id: str = field(repr=False)
    adapter_sha256: str
    quota_project: str | None = field(repr=False)

    def __post_init__(self):
        if (not _uuid4(self.profile_instance) or not _uuid4(self.generation)
                or type(self.issuer) is not str or self.issuer != ISSUER
                or not _matches(_SUBJECT, self.subject) or not _matches(_CLIENT_ID, self.client_id)
                or not _matches(_SHA256, self.adapter_sha256)
                or self.quota_project is not None and not _matches(PROJECT, self.quota_project)):
            raise CredentialFailure('credential_context_invalid')


@dataclass(frozen=True)
class RefreshCredential:
    refresh_token: str = field(repr=False)
    scopes: frozenset[str]
    refresh_not_after_utc: int | None
    client_secret: str | None = field(repr=False)

    def __post_init__(self):
        expiry = self.refresh_not_after_utc
        if (not _bearer(self.refresh_token) or type(self.scopes) is not frozenset
                or not _REQUIRED <= self.scopes <= _ALLOWED or any(type(scope) is not str for scope in self.scopes)
                or expiry is not None and (type(expiry) is not int or not 0 < expiry < 10**12)
                or not _valid_client_secret(self.client_secret)):
            raise CredentialFailure('credential_payload_invalid')


@dataclass(frozen=True)
class SealedCredential:
    blob: bytes = field(repr=False)
    sha256: str


def _canonical(document):
    return json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')


def _entropy(context):
    if type(context) is not CredentialContext:
        raise CredentialFailure('credential_context_invalid')
    authority = {'adapter_sha256': context.adapter_sha256, 'client_id': context.client_id,
                 'generation': context.generation, 'issuer': context.issuer, 'origin': ORIGIN,
                 'profile_instance': context.profile_instance, 'quota_project': context.quota_project,
                 'routes': [['GET', ROUTE_SUBSCRIPTION], ['GET', ROUTE_ELIGIBILITY], ['GET', ROUTE_RUNTIMES],
                            ['GET', ROUTE_RUNTIMES + '/{runtimeId}']], 'subject': context.subject}
    return hashlib.sha256(_DOMAIN + _canonical(authority)).digest()


def _frame(context, value):
    authority = _entropy(context)
    if type(value) is not RefreshCredential:
        raise CredentialFailure('credential_payload_invalid')
    data = _canonical({'client_secret': value.client_secret, 'refresh_not_after_utc': value.refresh_not_after_utc,
                       'refresh_token': value.refresh_token, 'scopes': sorted(value.scopes)})
    if len(data) > _MAX_PAYLOAD_BYTES:
        raise CredentialFailure('credential_payload_invalid')
    frame = bytearray(_HEADER.pack(_MAGIC, len(data), authority, hashlib.sha256(data).digest()))
    frame.extend(data)
    return frame


def _parse_frame(frame, expected_context):
    if not _HEADER.size < len(frame) <= _MAX_FRAME_BYTES:
        raise CredentialFailure('credential_open_refused')
    magic, size, authority, integrity = _HEADER.unpack_from(frame)
    data = memoryview(frame)[_HEADER.size:]
    if (magic != _MAGIC or size != len(data) or not secrets.compare_digest(authority, expected_context)
            or not secrets.compare_digest(integrity, hashlib.sha256(data).digest())):
        raise CredentialFailure('credential_open_refused')
    payload = bytearray(data)
    try:
        document = decode_object(payload, _MAX_PAYLOAD_BYTES)
        if document.keys() != {'client_secret', 'refresh_not_after_utc', 'refresh_token', 'scopes'}:
            raise ValueError
        scopes = document['scopes']
        if type(scopes) is not list or any(type(scope) is not str for scope in scopes):
            raise ValueError
        distinct = frozenset(scopes)
        if len(distinct) != len(scopes):
            raise ValueError
        return RefreshCredential(document['refresh_token'], distinct, document['refresh_not_after_utc'],
                                 document['client_secret'])
    except (ValueError, CredentialFailure):
        raise CredentialFailure('credential_open_refused') from None
    finally:
        _wipe(payload)


def _wipe(data):
    data[:] = b'\0' * len(data)


def seal_refresh(context: CredentialContext, value: RefreshCredential) -> SealedCredential:
    frame = _frame(context, value)
    try:
        blob = bytes(_dpapi_native.transform(frame, _entropy(context), decrypt=False, output_limit=MAX_SEALED_BYTES))
    except (_dpapi_native.DpapiUnavailable, _dpapi_native.DpapiRejected):
        raise CredentialFailure('credential_protection_unavailable') from None
    finally:
        _wipe(frame)
    return SealedCredential(blob, hashlib.sha256(blob).hexdigest())


def open_refresh(context: CredentialContext, blob: bytes, *, expected_sha256: str) -> RefreshCredential:
    authority = _entropy(context)
    if (type(blob) is not bytes or not 0 < len(blob) <= MAX_SEALED_BYTES or not _matches(_SHA256, expected_sha256)
            or not secrets.compare_digest(hashlib.sha256(blob).hexdigest(), expected_sha256)):
        raise CredentialFailure('credential_open_refused')
    try:
        frame = _dpapi_native.transform(bytearray(blob), authority, decrypt=True, output_limit=_MAX_FRAME_BYTES)
    except _dpapi_native.DpapiRejected:
        raise CredentialFailure('credential_open_refused') from None
    except _dpapi_native.DpapiUnavailable:
        raise CredentialFailure('credential_protection_unavailable') from None
    try:
        return _parse_frame(frame, authority)
    finally:
        _wipe(frame)
