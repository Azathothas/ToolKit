from contextlib import ExitStack
import os
from pathlib import Path
from queue import Queue
import socket
import ssl
import sys
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gcprofile.oauth_loopback import CallbackGrant
from gcprofile.oauth_wire import GoogleOAuthWire, LoginVerifier, OAuthFailure
from gcprofile import rest_tls
import test_oidc as signed_fixtures
from test_oidc import ACCESS, CLAIMS, CLIENT, NONCE, NOW, SUBJECT, obj


READONLY = 'https://www.googleapis.com/auth/colaboratory.readonly'
CODE = 'fixture-private/one+time='
VERIFIER = 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'
REDIRECT_URI = 'http://127.0.0.1:54212/oauth2/callback'
REFRESH = 'fixture-refresh/never-print'
TOKEN_HOST = 'oauth2.googleapis.com'
JWKS_HOST = 'www.googleapis.com'
USERINFO_HOST = 'openidconnect.googleapis.com'


def grant(**updates):
    values = dict(client_id=CLIENT, redirect_uri=REDIRECT_URI, code=CODE, verifier=VERIFIER, nonce=NONCE)
    return CallbackGrant(**(values | updates))


def response(status, body, headers=b''):
    return (f'HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n'.encode('ascii')
            + headers + b'\r\n' + body)


@unittest.skipUnless(os.name == 'nt', 'The signed login fixture uses Windows CNG')
class OAuthWire(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        signed_fixtures.GoogleOIDC.setUpClass.__func__(cls)
        config = cls.scratch / 'tls.cnf'
        config.write_text('[req]\ndistinguished_name=subject\n[subject]\nCN=oauth2.googleapis.com\n', encoding='ascii')
        cls.cert = cls.scratch / 'fixture-tls.crt'
        cls.run_openssl('req', '-config', str(config), '-x509', '-key', str(cls.primary_key), '-days', '1',
                        '-subj', '/CN=oauth2.googleapis.com', '-addext',
                        'subjectAltName=DNS:oauth2.googleapis.com,DNS:www.googleapis.com,DNS:openidconnect.googleapis.com',
                        '-out', str(cls.cert))
        cls.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.tls.load_cert_chain(str(cls.cert), str(cls.primary_key))

    run_openssl = signed_fixtures.GoogleOIDC.__dict__['run_openssl']
    public_jwk = signed_fixtures.GoogleOIDC.__dict__['public_jwk']
    signed = signed_fixtures.GoogleOIDC.signed

    def token_response(self, **changes):
        values = {'access_token': ACCESS, 'id_token': self.signed(), 'refresh_token': REFRESH,
                  'expires_in': 3600, 'token_type': 'Bearer', 'scope': f'openid {READONLY}',
                  'refresh_token_expires_in': 86400}
        return response('200 OK', obj(values | changes))

    def fixture(self, replies, *, trust=True):
        seen = Queue()
        peer_failure = Queue()
        sni = Queue()
        self.tls.set_servername_callback(lambda _, host, __: sni.put(host) and None)
        with ExitStack() as stack:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            listener.bind(('127.0.0.1', 0))
            listener.listen(3)
            listener.settimeout(2)
            target = listener.getsockname()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            if trust:
                context.load_verify_locations(cafile=str(self.cert))
            with patch.object(rest_tls, '_windows_roots', return_value=context):
                wire = GoogleOAuthWire()

            def serve():
                handshaking = False
                try:
                    for reply in replies:
                        peer, _ = listener.accept()
                        with peer:
                            peer.settimeout(2)
                            handshaking = True
                            with self.tls.wrap_socket(peer, server_side=True) as conn, conn.makefile('rb') as reader:
                                handshaking = False
                                request_line = reader.readline(8192).decode('ascii').strip()
                                fields = {}
                                while (line := reader.readline(8192)) != b'\r\n':
                                    if not line:
                                        return
                                    key, value = line.decode('ascii').split(':', 1)
                                    fields[key.lower()] = value.strip()
                                body = reader.read(int(fields.get('content-length', '0')))
                                seen.put((sni.get_nowait(), request_line, fields, body))
                                if reply is not None:
                                    conn.sendall(reply)
                except (ssl.SSLError, ConnectionResetError) as error:
                    if trust or not handshaking:
                        peer_failure.put(type(error).__name__)
                except (OSError, ValueError) as error:
                    peer_failure.put(type(error).__name__)

            worker = Thread(target=serve, daemon=True)
            worker.start()

            def cleanup():
                worker.join(3)
                listener.close()
                if worker.is_alive():
                    self.fail('Disposable OAuth TLS peer still running.')
                if not peer_failure.empty():
                    self.fail(f'Disposable OAuth TLS peer failed with {peer_failure.get_nowait()}.')

            resolver = patch.object(rest_tls, '_addresses', return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', target)])
            resolver.start()
            self.addCleanup(resolver.stop)
            self.addCleanup(cleanup)
            stack.pop_all()
        return wire, seen, resolver

    def test_complete_login_uses_exact_fixed_tls_authority_and_same_bearer(self):
        keys = response('200 OK', obj({'keys': [self.jwk]}))
        userinfo = response('200 OK', obj({'sub': SUBJECT, 'email': 'private-synthetic@example.invalid'}))
        wire, seen, _ = self.fixture([self.token_response(), keys, userinfo])
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://127.0.0.1:1'}):
            verified = LoginVerifier(wire, wall=lambda: NOW).verify(grant())
        self.assertEqual(verified.identity.subject, SUBJECT)
        self.assertEqual(verified.refresh_token, REFRESH)
        self.assertEqual(verified.scopes, frozenset({'openid', READONLY}))
        for value in (ACCESS, REFRESH, SUBJECT, CODE, NONCE):
            self.assertNotIn(value, repr(verified))
        token, keys, userinfo = [seen.get_nowait() for _ in range(3)]
        self.assertEqual([(record[0], record[1], record[2]['host']) for record in (token, keys, userinfo)], [
            (TOKEN_HOST, 'POST /token HTTP/1.1', TOKEN_HOST),
            (JWKS_HOST, 'GET /oauth2/v3/certs HTTP/1.1', JWKS_HOST),
            (USERINFO_HOST, 'GET /v1/userinfo HTTP/1.1', USERINFO_HOST),
        ])
        self.assertEqual(parse_qs(token[3].decode('ascii'), strict_parsing=True), {
            'client_id': [CLIENT], 'code': [CODE], 'code_verifier': [VERIFIER],
            'grant_type': ['authorization_code'], 'redirect_uri': [REDIRECT_URI],
        })
        self.assertEqual(token[2]['content-type'], 'application/x-www-form-urlencoded')
        self.assertNotIn('authorization', token[2])
        self.assertNotIn('authorization', keys[2])
        self.assertEqual(userinfo[2]['authorization'], f'Bearer {ACCESS}')
        for record in (token, keys, userinfo):
            self.assertNotIn('proxy-authorization', record[2])
            self.assertNotIn('x-goog-user-project', record[2])
        self.assertEqual(userinfo[3], b'')
        self.assertEqual(keys[3], b'')

    def test_subject_swap_never_returns_verified_login(self):
        keys = response('200 OK', obj({'keys': [self.jwk]}))
        userinfo = response('200 OK', obj({'sub': 'different-subject', 'email': CLAIMS['email']}))
        wire, seen, _ = self.fixture([self.token_response(), keys, userinfo])
        self.assert_refusal(wire, grant(), 'oauth_subject_mismatch')
        self.assertEqual(seen.qsize(), 3)

    def test_redirect_and_lost_token_response_are_not_replayed(self):
        body = b'fixture-private-response'
        redirect = response('302 Found', body, b'Location: https://example.invalid/collect\r\n')
        for reply, reason in [(redirect, 'oauth_redirect'), (None, 'oauth_transport_unavailable')]:
            with self.subTest(reason=reason):
                wire, seen, probe = self.fixture([reply])
                intent = grant()
                dns = probe.mock if hasattr(probe, 'mock') else rest_tls._addresses
                prior = dns.call_count
                self.assert_refusal(wire, intent, reason)
                self.assert_refusal(wire, intent, 'oauth_grant_consumed')
                self.assertEqual(seen.qsize(), 1)
                self.assertEqual(dns.call_count, prior + 1)
                probe.stop()

    def test_scope_missing_or_broader_than_approved_never_fetches_keys(self):
        for scope in ('openid', 'openid https://www.googleapis.com/auth/colaboratory',
                      f'openid {READONLY} https://www.googleapis.com/auth/drive'):
            with self.subTest(scope=scope):
                wire = FakeTokenWire(self.token_response(scope=scope))
                self.assert_refusal(wire, grant(), 'oauth_scope_not_authorized')
                self.assertEqual(wire.calls, ['token'])

    def test_untrusted_tls_peer_never_receives_grant(self):
        wire, seen, _ = self.fixture([None], trust=False)
        self.assert_refusal(wire, grant(), 'oauth_tls_unverified')
        self.assertTrue(seen.empty())

    def test_invalid_grant_metadata_is_rejected_before_any_dns(self):
        from time import monotonic
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with patch.object(rest_tls, '_windows_roots', return_value=context), patch.object(rest_tls, '_addresses') as dns:
            wire = GoogleOAuthWire()
            for changes in ({'redirect_uri': 'https://example.invalid/redirect'}, {'code': 'line\nfeed'},
                            {'client_id': 'overridden.invalid'}, {'verifier': 'short'}):
                with self.subTest(changes=changes), self.assertRaises(OAuthFailure) as invalid:
                    wire.exchange_code(grant(**changes), monotonic() + 1.)
                self.assertEqual(invalid.exception.code, 'oauth_grant_invalid')
            dns.assert_not_called()

    def test_expired_transport_budget_cannot_start_dns(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with patch.object(rest_tls, '_windows_roots', return_value=context), patch.object(rest_tls, '_addresses') as dns:
            with self.assertRaises(OAuthFailure) as expired:
                GoogleOAuthWire().exchange_code(grant(), time.monotonic() - 1.)
            self.assertEqual(expired.exception.code, 'oauth_deadline')
            dns.assert_not_called()

    def test_late_token_result_is_refused_before_interpreting_body(self):
        clock = [0.]

        class LateTokenWire(FakeTokenWire):
            def exchange_code(self, intent, deadline):
                clock[0] = deadline
                return super().exchange_code(intent, deadline)

        wire = LateTokenWire(response('200 OK', b'provider-private-invalid-data'))
        with self.assertRaises(OAuthFailure) as expired:
            LoginVerifier(wire, wall=lambda: NOW, clock=lambda: clock[0], timeout=1.).verify(grant())
        self.assertEqual(expired.exception.code, 'oauth_deadline')
        self.assertEqual(wire.calls, ['token'])

    def assert_refusal(self, wire, intent, code):
        with self.assertRaises(OAuthFailure) as refused:
            LoginVerifier(wire, wall=lambda: NOW).verify(intent)
        self.assertEqual(refused.exception.code, code)
        for value in (ACCESS, REFRESH, SUBJECT, CODE, NONCE, 'fixture-private-response'):
            self.assertNotIn(value, str(refused.exception))


class FakeTokenWire:
    def __init__(self, raw):
        self.calls = []
        self.body = raw.partition(b'\r\n\r\n')[2]

    def exchange_code(self, _grant, _deadline):
        self.calls.append('token')
        return self.body

    def get_keys(self, _deadline):
        raise AssertionError('Verified key request would exceed the approved test scope.')


if __name__ == '__main__':
    unittest.main(verbosity=2)
