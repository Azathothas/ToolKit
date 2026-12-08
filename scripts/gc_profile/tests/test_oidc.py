import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile.oidc import IdentityFailure, verify_google_id_token


NOW = 1_800_000_000
ISSUER = 'https://accounts.google.com'
CLIENT = '1234567890-gc-fixture.apps.googleusercontent.com'
OTHER_CLIENT = '1234567890-other-fixture.apps.googleusercontent.com'
SUBJECT = '1000001234-fixture-private-subject'
ACCESS = 'fake/fixture-bearer-value'
KEY_ID = 'fixture-current-key-1'


def b64(value):
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')


def obj(value):
    return json.dumps(value, separators=(',', ':')).encode('utf-8')


NONCE = b64(b'o' * 32)
HEADER = {'alg': 'RS256', 'kid': KEY_ID, 'typ': 'JWT'}
CLAIMS = {'iss': ISSUER, 'aud': CLIENT, 'azp': CLIENT, 'sub': SUBJECT, 'iat': NOW - 2, 'exp': NOW + 3600,
          'nonce': NONCE, 'email': 'private-synthetic@example.invalid',
          'at_hash': b64(hashlib.sha256(ACCESS.encode('ascii')).digest()[:16])}


@unittest.skipUnless(os.name == 'nt', 'CNG verification requires native Windows')
class GoogleOIDC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        executable = shutil.which('openssl')
        if not executable:
            raise RuntimeError('OpenSSL is required for the independent fixture signer.')
        cls.openssl = str(Path(executable).resolve())
        work = tempfile.TemporaryDirectory(prefix='gc-cng-test-', dir=Path(__file__).resolve().parent)
        cls.addClassCleanup(work.cleanup)
        cls.scratch = Path(work.name)
        config = cls.scratch / 'openssl.cnf'
        config.write_text('# Disposable signing fixture.\n', encoding='ascii')
        cls.env = {'SystemRoot': os.environ['SystemRoot'], 'OPENSSL_CONF': str(config)}
        cls.primary_key = cls.scratch / 'one.pem'
        cls.other_key = cls.scratch / 'two.pem'
        cls.primary_public = cls.scratch / 'one-public.pem'
        cls.other_public = cls.scratch / 'two-public.pem'
        for key, public in [(cls.primary_key, cls.primary_public), (cls.other_key, cls.other_public)]:
            cls.run_openssl('genpkey', '-quiet', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048',
                            '-pkeyopt', 'rsa_keygen_pubexp:65537', '-out', str(key), '-outpubkey', str(public))
        cls.jwk = cls.public_jwk(cls.primary_public, KEY_ID)
        cls.other_jwk = cls.public_jwk(cls.other_public, 'fixture-old-key-2')

    @classmethod
    def run_openssl(cls, *args, data=None):
        options = {'stdin': subprocess.DEVNULL} if data is None else {'input': data}
        result = subprocess.run([cls.openssl, *args], cwd=cls.scratch, env=cls.env, check=False,
                                capture_output=True, timeout=10., **options)
        if result.returncode != 0:
            raise AssertionError(f'Fixture OpenSSL {args[0]} exited {result.returncode}.')
        return result.stdout

    @classmethod
    def public_jwk(cls, public, key_id):
        output = cls.run_openssl('rsa', '-pubin', '-in', str(public), '-noout', '-modulus')
        match = re.fullmatch(rb'Modulus=([0-9A-F]{512})\r?\n', output)
        if match is None:
            raise AssertionError('Fixture OpenSSL did not produce a 2048-bit public modulus.')
        return {'kty': 'RSA', 'use': 'sig', 'alg': 'RS256', 'kid': key_id, 'e': 'AQAB',
                'n': b64(bytes.fromhex(match[1].decode('ascii')))}

    def signed(self, claims=None, header=None, *, signer=None, padding='pkcs1'):
        claims = CLAIMS if claims is None else claims
        header = HEADER if header is None else header
        header = obj(header) if isinstance(header, dict) else header
        claims = obj(claims) if isinstance(claims, dict) else claims
        data = (b64(header) + '.' + b64(claims)).encode('ascii')
        signature = self.run_openssl('dgst', '-sha256', '-sign', str(signer or self.primary_key),
                                     '-sigopt', f'rsa_padding_mode:{padding}', data=data)
        return data.decode('ascii') + '.' + b64(signature)

    def verify(self, token, jwks=None, **overrides):
        if jwks is None:
            jwks = obj({'keys': [self.other_jwk, self.jwk]})
        return verify_google_id_token(token, jwks, **({'client_id': CLIENT, 'nonce': NONCE,
                                                          'access_token': ACCESS, 'now': NOW} | overrides))

    def refuses(self, token, code, jwks=None, **overrides):
        with self.assertRaises(IdentityFailure) as error:
            self.verify(token, jwks, **overrides)
        self.assertEqual(error.exception.code, code)
        for private in (SUBJECT, ACCESS, NONCE, 'private-synthetic@example.invalid'):
            self.assertNotIn(private, str(error.exception))

    def test_valid_signed_token_verifies_in_cng_and_exposes_only_private_subject(self):
        token = self.signed()
        identity = self.verify(token)
        self.assertEqual((identity.issuer, identity.subject, identity.client_id, identity.expires_at),
                         (ISSUER, SUBJECT, CLIENT, NOW + 3600))
        self.assertNotIn(SUBJECT, repr(identity))
        self.assertNotIn('private-synthetic@example.invalid', repr(identity))
        self.assertFalse(hasattr(identity, 'email'))
        variants = CLAIMS | {'iss': 'accounts.google.com', 'aud': [CLIENT]}
        variants.pop('at_hash')
        self.assertEqual(self.verify(self.signed(variants)), identity)

    def test_tampering_wrong_key_and_pss_do_not_verify_as_rs256(self):
        head, _, sig = self.signed().split('.')
        tampered_payload = b64(obj(CLAIMS | {'sub': 'different-fixture-subject'}))
        self.refuses('.'.join((head, tampered_payload, sig)), 'oidc_signature_invalid')
        self.refuses(self.signed(signer=self.other_key), 'oidc_signature_invalid')
        self.refuses(self.signed(padding='pss'), 'oidc_signature_invalid')
        self.refuses('.'.join((head, b64(obj(CLAIMS)), b64(bytes(256)))), 'oidc_signature_invalid')

    def test_jose_rejects_header_pointers_algorithm_switch_and_noncanonical_encoding(self):
        for header in [HEADER | {'alg': 'none'}, HEADER | {'alg': 'HS256'}, HEADER | {'jku': 'https://x.invalid'},
                       HEADER | {'crit': ['b64'], 'b64': False}, HEADER | {'typ': None},
                       b'{"alg":"RS256","alg":"RS256","kid":"fixture-current-key-1"}']:
            with self.subTest(header=header):
                self.refuses(self.signed(header=header), 'oidc_token_invalid')
        valid = self.signed()
        head, claims, sig = valid.split('.')
        for token in (valid + '=', valid + '.', valid[:-1], valid + '\n', head + '=.' + claims + '.' + sig,
                      valid + 'x' * 20_000):
            with self.subTest(length=len(token)):
                self.refuses(token, 'oidc_token_invalid')
        self.refuses(self.signed(header=HEADER | {'kid': 'not-advertised'}), 'oidc_key_not_found')

    def test_ambiguous_or_incompatible_key_sets_do_not_authorize_signatures(self):
        valid = self.signed()
        for keys in [[], [self.jwk, self.jwk], [self.jwk | {'kty': 'EC'}], [self.jwk | {'n': 'AQAB'}],
                     [self.jwk | {'e': 'Aw'}], [self.jwk | {'use': 'enc'}], [self.jwk | {'alg': None}],
                     [self.jwk | {'key_ops': ['sign']}], [self.jwk] * 33, [None]]:
            with self.subTest(count=len(keys)):
                self.refuses(valid, 'oidc_jwks_invalid', obj({'keys': keys}))
        self.refuses(valid, 'oidc_jwks_invalid', b'{"keys":[],"keys":[]}')

    def test_cryptographically_valid_wrong_claims_do_not_bind(self):
        for key, value in [('iss', ISSUER + '/'), ('iss', None), ('aud', OTHER_CLIENT),
                           ('aud', [CLIENT, OTHER_CLIENT]), ('azp', OTHER_CLIENT), ('azp', None),
                           ('exp', NOW), ('iat', NOW + 61), ('exp', float(NOW + 3600)), ('iat', True),
                           ('nbf', NOW + 1), ('sub', ''), ('sub', 'unsafe\nvalue'), ('nonce', 'different'),
                           ('at_hash', None), ('at_hash', b64(bytes(16)))]:
            with self.subTest(claim=key):
                self.refuses(self.signed(CLAIMS | {key: value}), 'oidc_claims_invalid')
        no_nonce = {key: value for key, value in CLAIMS.items() if key != 'nonce'}
        self.refuses(self.signed(no_nonce), 'oidc_claims_invalid')
        self.refuses(self.signed(), 'oidc_claims_invalid', access_token='another-fixture-token')
        self.refuses(self.signed(), 'oidc_claims_invalid', now=NOW + 3600)
        raw = b'{"sub":"another-subject",' + obj(CLAIMS)[1:]
        self.refuses(self.signed(raw), 'oidc_claims_invalid')


if __name__ == '__main__':
    unittest.main(verbosity=2)
