from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import math
import os
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gcprofile import rest_tls
from gcprofile.credentials import CredentialContext, CredentialFailure, RefreshCredential, seal_refresh
from gcprofile.oauth_wire import GoogleOAuthWire, OAuthFailure
from gcprofile.oidc import ISSUER
from gcprofile.refresh import RefreshAttempt, RefreshVerifier
from gcprofile.rest_reads import Response
import test_oauth_wire as oauth_fixtures
from test_oidc import ACCESS, CLIENT, NOW, SUBJECT, obj


SCOPE = frozenset({'openid', 'https://www.googleapis.com/auth/colaboratory.readonly'})
REFRESH = 'synthetic.persisted-refresh/+123'
REPLACEMENT = 'synthetic.rotated-refresh/-345'
SECRET = 'synthetic.desktop-client-secret+&1'
PROFILE = 'fb7c0bc9-425a-4201-b82d-c6deeb570dad'
GENERATION = '20919bdc-fd78-4762-9de1-9d1e3c6891c8'
REPLY = {'access_token': ACCESS, 'expires_in': 3600, 'token_type': 'Bearer'}


class FakeWire:
    def __init__(self, claim=None, *, response=None, late=None):
        self.claim = obj({'sub': SUBJECT}) if claim is None else claim
        self.response = obj(REPLY) if response is None else response
        self.late = late
        self.calls = []

    def _exchange_refresh(self, client_id, refresh_token, client_secret, deadline):
        self.calls.append(('refresh', client_id, refresh_token, client_secret, deadline))
        if self.late == 'refresh':
            self.clock[0] = deadline
        return self.response

    def get_userinfo(self, access_token, deadline):
        self.calls.append(('userinfo', access_token, deadline))
        if self.late == 'userinfo':
            self.clock[0] = deadline
        return self.claim


class _Controls:
    def setUp(self):
        self.context = CredentialContext(PROFILE, GENERATION, ISSUER, SUBJECT, CLIENT, '7' * 64, 'fixture-quota-project')
        self.value = RefreshCredential(REFRESH, SCOPE, NOW + 1800, SECRET)
        self.clock = [10.]

    def capture(self, value=None):
        blob = seal_refresh(self.context, self.value if value is None else value)
        return RefreshAttempt(self.context, blob.blob, expected_sha256=blob.sha256)

    def verifier(self, wire, **options):
        return RefreshVerifier(wire, **({'wall': lambda: NOW} | options))

    def refuses(self, verifier, attempt, code):
        with self.assertRaises(OAuthFailure) as error:
            verifier.verify(attempt)
        self.assertEqual(error.exception.code, code)
        for marker in (REFRESH, REPLACEMENT, SUBJECT, ACCESS, SECRET, CLIENT):
            self.assertNotIn(marker, str(error.exception))


@unittest.skipUnless(os.name == 'nt', 'The refresh fixture uses Windows DPAPI')
class RefreshPolicy(_Controls, unittest.TestCase):
    def test_absent_scope_reuses_only_the_exact_protected_allowlist(self):
        wire = FakeWire()
        staged = self.verifier(wire, clock=lambda: self.clock[0]).verify(self.capture())
        self.assertEqual(staged._refresh, self.value)
        self.assertEqual(staged._access_token, ACCESS)
        self.assertEqual(staged.context, self.context)
        self.assertEqual(staged.access_expires_monotonic, 1810.)
        self.assertFalse(staged.requires_publish)
        self.assertEqual(wire.calls, [('refresh', CLIENT, REFRESH, SECRET, 18.), ('userinfo', ACCESS, 18.)])
        for marker in (REFRESH, REPLACEMENT, SUBJECT, ACCESS, SECRET, CLIENT):
            self.assertNotIn(marker, repr(staged))

    def test_direct_verifier_keeps_fixed_requests_and_overall_wire_deadline(self):
        reply = obj(REPLY | {'expires_in': 2})
        tls_context = object()
        with patch.object(rest_tls, '_windows_roots', return_value=tls_context):
            wire = GoogleOAuthWire()
        with patch.object(rest_tls, '_send', side_effect=(Response(200, {}, reply),
                          Response(200, {}, obj({'sub': SUBJECT})))) as send:
            staged = self.verifier(wire, clock=lambda: 10.).verify(self.capture())
        token, info = [call.args for call in send.call_args_list]
        self.assertEqual([(call[0], call[1], call[2], call[4]) for call in (token, info)], [
            (tls_context, 'oauth2.googleapis.com', 'POST', 18.),
            (tls_context, 'openidconnect.googleapis.com', 'GET', 18.),
        ])
        token_head, form = token[3].split(b'\r\n\r\n', 1)
        self.assertEqual(token_head.split(b'\r\n')[:2], [b'POST /token HTTP/1.1', b'Host: oauth2.googleapis.com'])
        self.assertEqual(parse_qs(form.decode('ascii'), strict_parsing=True), {
            'client_id': [CLIENT], 'refresh_token': [REFRESH], 'client_secret': [SECRET], 'grant_type': ['refresh_token'],
        })
        info_head, info_body = info[3].split(b'\r\n\r\n', 1)
        self.assertEqual(info_head.split(b'\r\n')[:2],
                         [b'GET /v1/userinfo HTTP/1.1', b'Host: openidconnect.googleapis.com'])
        self.assertIn(f'Authorization: Bearer {ACCESS}'.encode('ascii'), info_head.split(b'\r\n'))
        self.assertNotIn(b'Authorization:', token_head)
        self.assertEqual(info_body, b'')
        self.assertEqual(staged.access_expires_monotonic, 12.)

    def test_direct_verifier_refuses_userinfo_success_at_access_or_grant_cutoff(self):
        wall = [NOW]
        for label, reading, cutoff, reply in (
                ('access', self.clock, 12., {'expires_in': 2}),
                ('grant', wall, NOW + 2, {'refresh_token_expires_in': 2})):
            with self.subTest(cutoff=label):
                self.clock[0], wall[0] = 10., NOW

                class LateUserInfo(FakeWire):
                    def get_userinfo(self, token, deadline):
                        raw = super().get_userinfo(token, deadline)
                        reading[0] = cutoff
                        return raw

                wire = LateUserInfo(response=obj(REPLY | reply))
                verifier = self.verifier(wire, clock=lambda: self.clock[0], wall=lambda: wall[0])
                self.refuses(verifier, self.capture(), 'oauth_token_expired')
                self.assertEqual(wire.calls, [('refresh', CLIENT, REFRESH, SECRET, 18.), ('userinfo', ACCESS, 18.)])

    def test_explicit_matching_scopes_can_be_reordered_but_not_aliased(self):
        prior = replace(self.value, scopes=SCOPE | {'email'})
        bound = seal_refresh(self.context, prior)
        wire = FakeWire(response=obj(REPLY | {'scope': ' '.join(sorted(prior.scopes, reverse=True))}))
        verified = self.verifier(wire).verify(RefreshAttempt(self.context, bound.blob, expected_sha256=bound.sha256))
        self.assertEqual(verified._refresh.scopes, prior.scopes)
        self.assertEqual(verified.source_sha256, bound.sha256)
        alias = SCOPE | {'https://www.googleapis.com/auth/userinfo.email'}
        wire = FakeWire(response=obj(REPLY | {'scope': ' '.join(sorted(alias))}))
        self.refuses(self.verifier(wire), self.capture(prior), 'oauth_scope_not_authorized')
        self.assertEqual(len(wire.calls), 1)

    def test_only_one_thread_can_consume_the_same_attempt(self):
        entered, release = Event(), Event()

        class PausedWire(FakeWire):
            def _exchange_refresh(self, *args):
                response = super()._exchange_refresh(*args)
                entered.set()
                if not release.wait(3):
                    raise RuntimeError('Refresh fixture was not released.')
                return response

        wire = PausedWire()
        attempt = self.capture()
        verifier = self.verifier(wire)
        with ThreadPoolExecutor(max_workers=1) as worker:
            first = worker.submit(verifier.verify, attempt)
            try:
                self.assertTrue(entered.wait(3))
                self.refuses(verifier, attempt, 'oauth_refresh_consumed')
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).context, self.context)
        self.assertEqual([call[0] for call in wire.calls], ['refresh', 'userinfo'])

    def test_broader_narrower_duplicate_and_nonstring_scope_are_refused(self):
        allowed = ' '.join(sorted(SCOPE))
        for scope in (None, '', 'openid', f'{allowed} email', f'{allowed} openid', f'{allowed} ',
                      'openid https://www.googleapis.com/auth/colaboratory'):
            with self.subTest(scope=scope):
                wire = FakeWire(response=obj(REPLY | {'scope': scope}))
                self.refuses(self.verifier(wire), self.capture(), 'oauth_scope_not_authorized')
                self.assertEqual([call[0] for call in wire.calls], ['refresh'])

    def test_credential_context_and_refresh_expiry_block_before_any_wire_call(self):
        sealed = seal_refresh(self.context, self.value)
        for context in (replace(self.context, quota_project=None),
                        replace(self.context, client_id='other-client.apps.googleusercontent.com')):
            with self.assertRaises(CredentialFailure):
                RefreshAttempt(context, sealed.blob, expected_sha256=sealed.sha256)
        for clock in (lambda: NOW + 1800, lambda: math.nan):
            wire = FakeWire()
            code = 'oauth_token_expired' if math.isfinite(clock()) else 'oauth_deadline'
            self.refuses(self.verifier(wire, wall=clock), self.capture(), code)
            self.assertEqual(wire.calls, [])

    def test_rotated_token_and_new_expiry_are_staged_without_extending_grant(self):
        for seconds, expected in ((120, NOW + 120), (7200, NOW + 1800)):
            with self.subTest(seconds=seconds):
                wire = FakeWire(response=obj(REPLY | {'refresh_token': REPLACEMENT, 'refresh_token_expires_in': seconds}))
                verified = self.verifier(wire).verify(self.capture())
                self.assertTrue(verified.requires_publish)
                self.assertEqual(verified._refresh, replace(self.value, refresh_token=REPLACEMENT,
                                                           refresh_not_after_utc=expected))
                self.assertEqual(wire.calls[0][2], REFRESH)
        unbounded = replace(self.value, refresh_not_after_utc=None)
        wire = FakeWire(response=obj(REPLY | {'refresh_token_expires_in': 300}))
        verified = self.verifier(wire).verify(self.capture(unbounded))
        self.assertTrue(verified.requires_publish)
        self.assertEqual(verified._refresh, replace(unbounded, refresh_not_after_utc=NOW + 300))

    def test_invalid_tokens_and_late_responses_never_dispatch_another_call(self):
        for modifiers in ({'refresh_token': None}, {'access_token': ACCESS + '\n'}, {'expires_in': True},
                          {'token_type': 'DPoP'}, {'error': 'do-not-echo'}, {'refresh_token_expires_in': 0}):
            with self.subTest(fields=list(modifiers)):
                wire = FakeWire(response=obj(REPLY | modifiers))
                self.refuses(self.verifier(wire), self.capture(), 'oauth_response_invalid')
                self.assertEqual(len(wire.calls), 1)
        for stage, calls in (('refresh', 1), ('userinfo', 2)):
            with self.subTest(stage=stage):
                wire = FakeWire(late=stage)
                wire.clock = [10.]
                intent = self.capture()
                verifier = self.verifier(wire, clock=lambda: wire.clock[0])
                self.refuses(verifier, intent, 'oauth_deadline')
                self.refuses(verifier, intent, 'oauth_refresh_consumed')
                self.assertEqual(len(wire.calls), calls)

    def test_subject_must_match_even_if_untrusted_optional_id_token_or_email_claim_agrees(self):
        wire = FakeWire(claim=obj({'sub': 'other-subject', 'email': 'same@example.invalid'}),
                        response=obj(REPLY | {'id_token': SUBJECT, 'refresh_token': REPLACEMENT}))
        attempt = self.capture()
        verifier = self.verifier(wire)
        self.refuses(verifier, attempt, 'oauth_subject_mismatch')
        self.refuses(verifier, attempt, 'oauth_refresh_consumed')
        self.assertEqual([call[0] for call in wire.calls], ['refresh', 'userinfo'])


@unittest.skipUnless(os.name == 'nt', 'The refresh fixture uses Windows DPAPI')
class RefreshTLS(_Controls, unittest.TestCase):
    setUpClass = classmethod(oauth_fixtures.OAuthWire.setUpClass.__func__)
    run_openssl = oauth_fixtures.OAuthWire.__dict__['run_openssl']
    public_jwk = oauth_fixtures.OAuthWire.__dict__['public_jwk']
    fixture = oauth_fixtures.OAuthWire.fixture

    def test_real_tls_uses_exact_token_form_and_same_access_token_userinfo(self):
        reply = oauth_fixtures.response
        wire, seen, _ = self.fixture([reply('200 OK', obj(REPLY)), reply('200 OK', obj({'sub': SUBJECT}))])
        self.verifier(wire).verify(self.capture())
        token, info = (seen.get_nowait() for _ in range(2))
        self.assertEqual((token[0], token[1], token[2]['host']),
                         ('oauth2.googleapis.com', 'POST /token HTTP/1.1', 'oauth2.googleapis.com'))
        self.assertEqual(token[2]['content-type'], 'application/x-www-form-urlencoded')
        self.assertEqual(parse_qs(token[3].decode('ascii'), strict_parsing=True), {
            'client_id': [CLIENT], 'refresh_token': [REFRESH], 'client_secret': [SECRET], 'grant_type': ['refresh_token'],
        })
        self.assertNotIn('authorization', token[2])
        self.assertEqual((info[0], info[1], info[2]['host'], info[2]['authorization'], info[3]),
                         ('openidconnect.googleapis.com', 'GET /v1/userinfo HTTP/1.1',
                          'openidconnect.googleapis.com', f'Bearer {ACCESS}', b''))
        for record in (token, info):
            self.assertNotIn('proxy-authorization', record[2])
            self.assertNotIn('x-goog-user-project', record[2])
        self.assertTrue(seen.empty())

    def test_refresh_token_is_not_sent_to_an_untrusted_tls_peer(self):
        wire, seen, _ = self.fixture([None], trust=False)
        self.refuses(self.verifier(wire), self.capture(), 'oauth_tls_unverified')
        self.assertTrue(seen.empty())

    def test_redirect_and_lost_reply_send_once_and_omit_unconfigured_secret(self):
        redirect = oauth_fixtures.response('302 Found', b'', b'Location: https://other.invalid/token\r\n')
        for reply, reason in ((redirect, 'oauth_redirect'), (None, 'oauth_transport_unavailable')):
            with self.subTest(reason=reason):
                wire, seen, resolver = self.fixture([reply])
                attempt = self.capture(replace(self.value, client_secret=None))
                verifier = self.verifier(wire)
                self.refuses(verifier, attempt, reason)
                self.refuses(verifier, attempt, 'oauth_refresh_consumed')
                _, _, _, body = seen.get_nowait()
                self.assertNotIn('client_secret', parse_qs(body.decode('ascii'), strict_parsing=True))
                self.assertTrue(seen.empty())
                resolver.stop()


if __name__ == '__main__':
    unittest.main(verbosity=2)
