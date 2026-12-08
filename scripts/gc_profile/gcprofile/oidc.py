import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import re
import secrets

from ._oidc_cng import CngUnavailable, verify_rs256
from .jsonio import decode_object


ISSUER = 'https://accounts.google.com'
_LEGACY_ISSUER = 'accounts.google.com'
_BASE64URL = re.compile(r'[A-Za-z0-9_-]+', re.ASCII)
_KEY_ID = re.compile(r'[A-Za-z0-9._-]{1,128}', re.ASCII)
_VISIBLE = re.compile(r'[\x21-\x7e]+', re.ASCII)
_TOKEN_LIMIT = 16_384
_CLAIM_LIMIT = 8192
_JWKS_LIMIT = 65_536
_TIME_LIMIT = 10**12
_MAX_ID_LIFETIME_SECONDS = 7200
_IAT_SKEW_SECONDS = 60
_MESSAGES = {
    'oidc_token_invalid': 'The Google ID token has an unsupported format.',
    'oidc_jwks_invalid': 'The Google signing key response does not match the supported schema.',
    'oidc_key_not_found': 'The Google signing key for this ID token was not found.',
    'oidc_signature_invalid': 'The Google ID token signature did not verify.',
    'oidc_crypto_unavailable': 'The required signature verification provider is unavailable.',
    'oidc_claims_invalid': 'The Google ID token does not establish the requested identity.',
}


class IdentityFailure(Exception):
    def __init__(self, code):
        super().__init__(_MESSAGES[code])
        self.code = code


@dataclass(frozen=True)
class GoogleIdentity:
    issuer: str
    subject: str = field(repr=False)
    client_id: str
    expires_at: int


def _encode_segment(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode('ascii')


def _decode_segment(value, limit):
    if type(value) is not str or len(value) > (limit * 4 + 2) // 3 or not _BASE64URL.fullmatch(value):
        raise ValueError('Invalid base64url segment.')
    try:
        decoded = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
    except (ValueError, binascii.Error):
        raise ValueError('Invalid base64url segment.') from None
    if len(decoded) > limit or _encode_segment(decoded) != value:
        raise ValueError('Invalid base64url segment.')
    return decoded


def _valid_key_id(value):
    return type(value) is str and _KEY_ID.fullmatch(value) is not None


def _token_parts(token):
    try:
        if type(token) is not str or len(token) > _TOKEN_LIMIT:
            raise ValueError
        encoded_header, encoded_payload, encoded_signature = token.split('.')
        header = decode_object(_decode_segment(encoded_header, 1024), 1024)
        if (header.keys() - {'alg', 'typ', 'kid'} or header.get('alg') != 'RS256'
                or header.get('typ', 'JWT') != 'JWT' or not _valid_key_id(header.get('kid'))):
            raise ValueError
        signature = _decode_segment(encoded_signature, 512)
        if len(signature) not in (256, 384, 512):
            raise ValueError
        payload = _decode_segment(encoded_payload, _CLAIM_LIMIT)
        signed = (encoded_header + '.' + encoded_payload).encode('ascii')
        return header['kid'], signed, signature, payload
    except ValueError:
        raise IdentityFailure('oidc_token_invalid') from None


def _keys(jwks):
    try:
        if type(jwks) is not bytes:
            raise ValueError
        document = decode_object(jwks, _JWKS_LIMIT)
        keys = document.get('keys')
        if document.keys() != {'keys'} or type(keys) is not list or not 1 <= len(keys) <= 32:
            raise ValueError
        result = {}
        for key in keys:
            if type(key) is not dict:
                raise ValueError
            kid = key.get('kid')
            if (not _valid_key_id(kid) or kid in result or key.get('kty') != 'RSA'
                    or key.get('use', 'sig') != 'sig' or key.get('alg', 'RS256') != 'RS256'
                    or key.get('key_ops', ['verify']) != ['verify']
                    or key.keys() - {'kty', 'kid', 'n', 'e', 'alg', 'use', 'key_ops'}):
                raise ValueError
            exponent = _decode_segment(key.get('e'), 8)
            modulus = _decode_segment(key.get('n'), 512)
            if (exponent != b'\x01\x00\x01' or len(modulus) not in (256, 384, 512)
                    or modulus[0] < 128 or modulus[-1] % 2 != 1):
                raise ValueError
            result[kid] = (modulus, exponent)
        return result
    except ValueError:
        raise IdentityFailure('oidc_jwks_invalid') from None


def _numeric_date(value):
    return type(value) is int and 0 < value < _TIME_LIMIT


def _visible(value, limit):
    return type(value) is str and len(value) <= limit and _VISIBLE.fullmatch(value) is not None


def _validate_claims(payload, client_id, nonce, access_token, now):
    try:
        claims = decode_object(payload, _CLAIM_LIMIT)
        issuer = claims.get('iss')
        aud = claims.get('aud')
        azp = claims.get('azp', client_id)
        if issuer not in (ISSUER, _LEGACY_ISSUER) or not (aud == client_id or aud == [client_id]) or azp != client_id:
            raise ValueError
        iat = claims.get('iat')
        exp = claims.get('exp')
        if (not _numeric_date(iat) or not _numeric_date(exp) or iat > now + _IAT_SKEW_SECONDS
                or exp <= now or not 0 < exp - iat <= _MAX_ID_LIFETIME_SECONDS):
            raise ValueError
        if 'nbf' in claims and (not _numeric_date(claims['nbf']) or claims['nbf'] > now):
            raise ValueError
        claim_nonce = claims.get('nonce')
        if not _visible(claim_nonce, 43) or not secrets.compare_digest(claim_nonce, nonce):
            raise ValueError
        subject = claims.get('sub')
        if not _visible(subject, 255):
            raise ValueError
        if 'at_hash' in claims:
            expected_hash = _encode_segment(hashlib.sha256(access_token.encode('ascii')).digest()[:16])
            observed_hash = claims['at_hash']
            if not _visible(observed_hash, 22) or not secrets.compare_digest(observed_hash, expected_hash):
                raise ValueError
        return GoogleIdentity(ISSUER, subject, client_id, exp)
    except ValueError:
        raise IdentityFailure('oidc_claims_invalid') from None


def verify_google_id_token(token: str, jwks: bytes, *, client_id: str, nonce: str,
                           access_token: str, now: float) -> GoogleIdentity:
    """Verify a fresh login assertion with JWKS bytes from the fixed authenticated Google TLS endpoint."""
    if (not _visible(client_id, 208) or not _visible(access_token, 8192)
            or type(now) not in (int, float) or not 0 < now < _TIME_LIMIT):
        raise IdentityFailure('oidc_claims_invalid')
    try:
        if len(_decode_segment(nonce, 32)) != 32:
            raise ValueError
    except ValueError:
        raise IdentityFailure('oidc_claims_invalid') from None
    kid, signed, signature, payload = _token_parts(token)
    public_key = _keys(jwks).get(kid)
    if public_key is None:
        raise IdentityFailure('oidc_key_not_found')
    modulus, exponent = public_key
    if len(modulus) != len(signature):
        raise IdentityFailure('oidc_signature_invalid')
    try:
        verified = verify_rs256(modulus, exponent, hashlib.sha256(signed).digest(), signature)
    except CngUnavailable:
        raise IdentityFailure('oidc_crypto_unavailable') from None
    if not verified:
        raise IdentityFailure('oidc_signature_invalid')
    return _validate_claims(payload, client_id, nonce, access_token, now)
