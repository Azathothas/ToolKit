from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile import credentials as credential
from gcprofile.oauth_wire import _REQUIRED
from gcprofile.oidc import ISSUER


PROFILE = '42a1d754-2e0e-4e57-b919-c3e2e5f0cee9'
GENERATION = '7463ba25-20f9-4c77-951d-827f1cdb98f3'
OTHER = '313f3a5f-b261-4ec6-ab32-51855cbc12ff'
SUBJECT = 'synthetic.private.subject.test-only'
CLIENT = 'synthetic-client.apps.googleusercontent.com'
TOKEN = 'SyntheticRefreshToken.test-only_1234'
SECRET = 'SyntheticClientSecret.test-only+1'
ADAPTER = '8' * 64
LIMIT = 2_001_019_277


def digest(value):
    return hashlib.sha256(value).hexdigest()


@unittest.skipUnless(os.name == 'nt', 'Windows DPAPI boundary')
class ProtectedRefreshCredentialTest(unittest.TestCase):
    def setUp(self):
        self.context = credential.CredentialContext(PROFILE, GENERATION, ISSUER, SUBJECT, CLIENT, ADAPTER, None)
        self.refresh = credential.RefreshCredential(TOKEN, _REQUIRED, LIMIT, SECRET)

    def refuses(self, context, blob, pin, code='credential_open_refused'):
        with self.assertRaises(credential.CredentialFailure) as failure:
            credential.open_refresh(context, blob, expected_sha256=pin)
        self.assertEqual(failure.exception.code, code)
        for marker in (TOKEN, SECRET, SUBJECT, CLIENT, PROFILE, GENERATION):
            self.assertNotIn(marker, str(failure.exception))

    def test_round_trip_is_bounded_and_no_plaintext_in_output_or_repr(self):
        first = credential.seal_refresh(self.context, self.refresh)
        second = credential.seal_refresh(self.context, self.refresh)
        self.assertNotEqual(first.blob, second.blob)
        self.assertEqual(first.sha256, digest(first.blob))
        for sealed in (first, second):
            restored = credential.open_refresh(self.context, sealed.blob, expected_sha256=sealed.sha256)
            self.assertEqual(restored, self.refresh)
            for marker in (TOKEN, SECRET, SUBJECT, CLIENT):
                self.assertNotIn(marker.encode('ascii'), sealed.blob)
                self.assertNotIn(marker.encode('utf-16le'), sealed.blob)
                self.assertNotIn(marker, repr(self.context) + repr(restored) + repr(sealed))
        absent = replace(self.refresh, client_secret=None, refresh_not_after_utc=None)
        sealed = credential.seal_refresh(self.context, absent)
        self.assertEqual(credential.open_refresh(self.context, sealed.blob, expected_sha256=sealed.sha256), absent)

    def test_each_context_field_is_validated_or_bound_by_native_entropy(self):
        sealed = credential.seal_refresh(self.context, self.refresh)
        for change in ({'profile_instance': OTHER}, {'generation': OTHER}, {'subject': 'another-subject'},
                       {'client_id': 'another-client.apps.googleusercontent.com'}, {'adapter_sha256': '3' * 64},
                       {'quota_project': 'authorized-project'}):
            with self.subTest(fields=list(change)):
                self.refuses(replace(self.context, **change), sealed.blob, sealed.sha256)
        for change in ({'issuer': 'accounts.google.com'}, {'issuer': 'https://example.invalid'},
                       {'profile_instance': PROFILE.upper()}, {'generation': 'x'}, {'subject': 'subject\nvalue'},
                       {'client_id': 'not-a-client'}, {'adapter_sha256': 'INVALID'}, {'quota_project': ''}):
            with self.subTest(fields=list(change)), self.assertRaises(credential.CredentialFailure):
                replace(self.context, **change)

    def test_route_contract_change_rejects_old_blob_and_native_flags_exclude_machine_scope(self):
        native = credential._dpapi_native
        protect, unprotect, free = native._apis()
        observed = []

        def observe(function):
            def invoke(source, description, entropy, reserved, prompt, flags, output):
                observed.append((description, bool(entropy), reserved, prompt, flags))
                return function(source, description, entropy, reserved, prompt, flags, output)
            return invoke

        with patch.object(native, '_apis', return_value=(observe(protect), observe(unprotect), free)):
            sealed = credential.seal_refresh(self.context, self.refresh)
            self.assertEqual(credential.open_refresh(self.context, sealed.blob, expected_sha256=sealed.sha256),
                             self.refresh)
            with patch.object(credential, 'ROUTE_ELIGIBILITY', '/v99/test-route'):
                self.refuses(self.context, sealed.blob, sealed.sha256)
        self.assertEqual(observed, [(None, True, None, None, 0x1)] * 3)

    def test_exact_blob_pin_rejects_corruption_before_calling_dpapi(self):
        sealed = credential.seal_refresh(self.context, self.refresh)
        changed = sealed.blob[:-1] + bytes([sealed.blob[-1] ^ 1])
        with patch.object(credential._dpapi_native, 'transform', side_effect=AssertionError('DPAPI was called')):
            self.refuses(self.context, changed, sealed.sha256)
            self.refuses(self.context, sealed.blob, 'f' * 64)
            self.refuses(self.context, sealed.blob, 'not-a-pin')
            self.refuses(self.context, b'', digest(b''))
            self.refuses(self.context, b'x' * (credential.MAX_SEALED_BYTES + 1), 'f' * 64)
        self.refuses(self.context, changed, digest(changed))
        self.refuses(self.context, sealed.blob[:30], digest(sealed.blob[:30]))

    def test_even_successful_native_return_must_match_exact_application_frame(self):
        sealed = credential.seal_refresh(self.context, self.refresh)
        frame = credential._frame(self.context, self.refresh)
        corrupted = bytearray(frame)
        corrupted[-1] ^= 1
        for data in (bytearray(b'malformed native output'), frame[:-1], corrupted,
                     credential._frame(replace(self.context, profile_instance=OTHER), self.refresh)):
            with self.subTest(size=len(data)):
                returned = bytearray(data)
                with patch.object(credential._dpapi_native, 'transform', return_value=returned):
                    self.refuses(self.context, sealed.blob, sealed.sha256)
                self.assertFalse(any(returned))

    def test_copies_password_data_only_for_protection_and_wipes_mutable_frame(self):
        observed = []
        transform = credential._dpapi_native.transform

        def observe(data, *args, **kwargs):
            result = transform(data, *args, **kwargs)
            observed.append(result if kwargs['decrypt'] else data)
            return result

        with patch.object(credential._dpapi_native, 'transform', observe):
            sealed = credential.seal_refresh(self.context, self.refresh)
            self.assertEqual(credential.open_refresh(self.context, sealed.blob, expected_sha256=sealed.sha256),
                             self.refresh)
        self.assertEqual(len(observed), 2)
        self.assertTrue(all(len(memory) > 0 and not any(memory) for memory in observed))

    def test_invalid_payloads_do_not_enter_native_layer(self):
        for change in ({'refresh_token': TOKEN + '\n'}, {'refresh_token': 'b' * 8193},
                       {'scopes': _REQUIRED | {'https://www.googleapis.com/auth/colaboratory'}},
                       {'scopes': frozenset({'openid'})}, {'scopes': set(_REQUIRED)},
                       {'refresh_not_after_utc': True}, {'refresh_not_after_utc': -1},
                       {'client_secret': SECRET + '\r'}, {'client_secret': ''}):
            with self.subTest(fields=list(change)), self.assertRaises(credential.CredentialFailure):
                replace(self.refresh, **change)
        with patch.object(credential._dpapi_native, 'transform', side_effect=AssertionError('DPAPI was called')):
            with self.assertRaises(credential.CredentialFailure):
                credential.seal_refresh(self.context, TOKEN)

    def test_current_user_can_open_in_a_separate_isolated_process(self):
        sealed = credential.seal_refresh(self.context, self.refresh)
        root = Path(__file__).resolve().parents[1]
        source = ('import sys; sys.path.insert(0,sys.argv[1]); '
                  'from gcprofile.credentials import CredentialContext,open_refresh; '
                  'context=CredentialContext(*sys.argv[3:9],None); '
                  'result=open_refresh(context,sys.stdin.buffer.read(),expected_sha256=sys.argv[2]); '
                  'assert result.refresh_not_after_utc==2001019277 and result.client_secret is not None; '
                  'print("ok")')
        result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', source,
                                 str(root), sealed.sha256, PROFILE, GENERATION, ISSUER, SUBJECT, CLIENT, ADAPTER],
                                input=sealed.blob, cwd=root, env={'SystemRoot': os.environ['SystemRoot']},
                                capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        self.assertEqual(result.stdout.strip(), b'ok')
        self.assertEqual(result.stderr, b'')


if __name__ == '__main__':
    unittest.main(verbosity=2)
