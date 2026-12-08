from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import socket
import sys
from threading import Event
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile import oauth_loopback
from gcprofile.oauth_loopback import CallbackFailure, LoginAttempt, pkce_challenge


CLIENT = '1234567890-gc-synthetic-fixture.apps.googleusercontent.com'
CODE = 'fixture-only/one-time+code=part'
SCOPES = {'openid', 'email', 'https://www.googleapis.com/auth/colaboratory.readonly'}


def auth_parameters(attempt):
    target = urlsplit(attempt.authorization_url())
    values = {name: value[0] for name, value in parse_qs(target.query, strict_parsing=True).items()}
    return target, values, urlsplit(values['redirect_uri'])


def callback(redirect, fields, *, path=None, host=None, method='GET', headers='', raw_query=None):
    if path is None:
        path = redirect.path
    if host is None:
        host = redirect.netloc
    query = urlencode(fields) if raw_query is None else raw_query
    request = f'{method} {path}?{query} HTTP/1.1\r\nHost: {host}\r\n{headers}\r\n'.encode('ascii')
    with socket.create_connection((redirect.hostname, redirect.port), timeout=1.5) as client:
        client.sendall(request)
        with client.makefile('rb') as stream:
            return stream.read(4096)


class OAuthLoopback(unittest.TestCase):
    def test_pkce_matches_rfc7636_s256_vector(self):
        self.assertEqual(pkce_challenge('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'),
                         'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM')
        for bad in ('short', 'x' * 129, ' ' + 'x' * 43, 'ü' * 43):
            with self.subTest(length=len(bad)), self.assertRaises(ValueError):
                pkce_challenge(bad)

    def test_authorization_targets_only_google_and_prebound_loopback(self):
        attempt = LoginAttempt(CLIENT)
        with self.assertRaises(CallbackFailure):
            attempt.authorization_url()
        with attempt, LoginAttempt(CLIENT) as other:
            target, params, redirect = auth_parameters(attempt)
            _, second, other_redirect = auth_parameters(other)
            self.assertEqual((target.scheme, target.netloc, target.path),
                             ('https', 'accounts.google.com', '/o/oauth2/v2/auth'))
            self.assertEqual(set(params['scope'].split()), SCOPES)
            self.assertEqual(params['client_id'], CLIENT)
            self.assertEqual((params['response_type'], params['code_challenge_method'], params['access_type']),
                             ('code', 'S256', 'offline'))
            self.assertEqual((redirect.scheme, redirect.hostname, redirect.path),
                             ('http', '127.0.0.1', '/oauth2/callback'))
            self.assertGreater(redirect.port, 0)
            self.assertNotEqual(redirect.port, other_redirect.port)
            for name in ('state', 'nonce', 'code_challenge'):
                with self.subTest(name=name):
                    self.assertRegex(params[name], re.compile(r'^[A-Za-z0-9_-]{43}$'))
                    self.assertNotEqual(params[name], second[name])
                    self.assertNotIn(params[name], repr(attempt))
            self.assertNotEqual(params['state'], params['nonce'])
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as squatter:
                if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                    squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    squatter.bind(('127.0.0.1', redirect.port))
        with self.assertRaises(CallbackFailure):
            with attempt:
                self.fail('Reentered a disposed OAuth attempt.')

    def test_success_returns_private_single_use_grant_and_static_response(self):
        with LoginAttempt(CLIENT) as attempt, ThreadPoolExecutor(max_workers=1) as executor:
            _, params, redirect = auth_parameters(attempt)
            capture = executor.submit(attempt.wait)
            reply = callback(redirect, {'code': CODE, 'state': params['state'], 'scope': 'ignored by callback'})
            grant = capture.result(timeout=2.)
            self.assertTrue(reply.startswith(b'HTTP/1.1 200 '))
            self.assertIn(b'Cache-Control: no-store\r\n', reply)
            self.assertIn(b'Referrer-Policy: no-referrer\r\n', reply)
            self.assertEqual((grant.code, grant.client_id, grant.redirect_uri, grant.nonce),
                             (CODE, CLIENT, params['redirect_uri'], params['nonce']))
            self.assertEqual(pkce_challenge(grant.verifier), params['code_challenge'])
            for private in (CODE, grant.verifier, grant.nonce, params['state']):
                self.assertNotIn(private, repr(grant))
                self.assertNotIn(private.encode('ascii'), reply)
            with self.assertRaises(CallbackFailure) as unavailable:
                attempt.wait()
            self.assertEqual(unavailable.exception.code, 'oauth_attempt_closed')
            with self.assertRaises(CallbackFailure):
                attempt.authorization_url()
            with self.assertRaises(OSError):
                with socket.create_connection(('127.0.0.1', redirect.port), timeout=.15):
                    self.fail('Listener accepted a connection after consuming a callback.')

    def test_invalid_http_and_query_cannot_consume_the_login_attempt(self):
        with LoginAttempt(CLIENT, timeout=10.) as attempt, ThreadPoolExecutor(max_workers=1) as executor:
            _, params, redirect = auth_parameters(attempt)
            accepted = executor.submit(attempt.wait)
            correct = {'code': CODE, 'state': params['state']}
            cases = [
                (correct | {'state': 'wrong'}, {}), (correct, {'path': '/favicon.ico'}),
                (correct | {'iss': 'https://example.invalid'}, {}), (correct | {'iss': ''}, {}),
                (correct, {'path': redirect.geturl()}), (correct, {'host': 'localhost:' + str(redirect.port)}),
                (correct, {'method': 'POST'}), (correct, {'headers': 'Content-Length: 1\r\n'}),
                (correct, {'headers': 'Host: ' + redirect.netloc + '\r\n'}),
                (list(correct.items()) + [('state', params['state'])], {}),
                (list(correct.items()) + [('code', 'different')], {}),
                (correct | {'error': 'access_denied'}, {}),
                (correct | {'code': ''}, {}), ({'state': params['state']}, {}),
                (correct, {'raw_query': 'code=%ZZ&state=' + params['state']}),
                (correct, {'raw_query': 'code=%0A&state=' + params['state']}),
            ]
            for number, (fields, kwargs) in enumerate(cases):
                with self.subTest(number=number):
                    response = callback(redirect, fields, **kwargs)
                    self.assertTrue(response.startswith(b'HTTP/1.1 400 '))
                    self.assertNotIn(params['state'].encode('ascii'), response)
                    self.assertFalse(accepted.done())
            self.assertTrue(callback(redirect, correct | {'iss': 'https://accounts.google.com'}).startswith(b'HTTP/1.1 200 '))
            self.assertEqual(accepted.result(timeout=2.).code, CODE)

    def test_only_matching_denial_terminates_and_cannot_echo_provider_text(self):
        with LoginAttempt(CLIENT) as attempt, ThreadPoolExecutor(max_workers=1) as executor:
            _, params, redirect = auth_parameters(attempt)
            capture = executor.submit(attempt.wait)
            denial = {'error': 'access_denied', 'error_description': 'provider-private-fixture', 'state': 'wrong'}
            self.assertTrue(callback(redirect, denial).startswith(b'HTTP/1.1 400 '))
            self.assertFalse(capture.done())
            reply = callback(redirect, denial | {'state': params['state']})
            self.assertTrue(reply.startswith(b'HTTP/1.1 400 '))
            self.assertNotIn(b'provider-private-fixture', reply)
            with self.assertRaises(CallbackFailure) as refused:
                capture.result(timeout=2.)
            self.assertEqual(refused.exception.code, 'oauth_consent_denied')
            self.assertNotIn('provider-private-fixture', str(refused.exception))

    def test_one_dripping_connection_cannot_extend_attempt_deadline(self):
        with LoginAttempt(CLIENT, timeout=.35) as attempt:
            _, _, redirect = auth_parameters(attempt)
            start = time.monotonic()
            with socket.create_connection(('127.0.0.1', redirect.port), timeout=1.) as client:
                client.sendall(b'GET /')
                with self.assertRaises(CallbackFailure) as timeout:
                    attempt.wait()
            self.assertEqual(timeout.exception.code, 'oauth_callback_deadline')
            self.assertLess(time.monotonic() - start, 1.)
            with self.assertRaises(CallbackFailure):
                attempt.authorization_url()

    def test_expired_listener_closes_even_before_wait_starts(self):
        with LoginAttempt(CLIENT, timeout=.12) as attempt:
            _, _, redirect = auth_parameters(attempt)
            time.sleep(.18)
            with self.assertRaises(CallbackFailure) as expired:
                attempt.wait()
            self.assertEqual(expired.exception.code, 'oauth_callback_deadline')
            with self.assertRaises(OSError):
                with socket.create_connection(('127.0.0.1', redirect.port), timeout=.15):
                    self.fail('An expired attempt was still listening.')

    def test_concurrent_wait_cannot_steal_callback_receiver(self):
        with LoginAttempt(CLIENT) as attempt, ThreadPoolExecutor(max_workers=1) as executor:
            _, params, redirect = auth_parameters(attempt)
            capture = executor.submit(attempt.wait)
            self.assertTrue(callback(redirect, {'state': 'wrong'}).startswith(b'HTTP/1.1 400 '))
            with self.assertRaises(CallbackFailure) as busy:
                attempt.wait()
            self.assertEqual(busy.exception.code, 'oauth_callback_busy')
            self.assertTrue(callback(redirect, {'state': params['state'], 'code': CODE}).startswith(b'HTTP/1.1 200 '))
            self.assertEqual(capture.result(timeout=2.).code, CODE)

    def test_disposed_attempt_cannot_return_a_grant_from_an_accepted_peer(self):
        have_request, finish_read = Event(), Event()
        read_head = oauth_loopback._read_head

        def pause_after_read(peer, deadline):
            head = read_head(peer, deadline)
            have_request.set()
            if not finish_read.wait(1.5):
                raise AssertionError('Test did not release callback receiver.')
            return head

        with patch.object(oauth_loopback, '_read_head', pause_after_read), ThreadPoolExecutor(max_workers=1) as pool:
            with LoginAttempt(CLIENT) as attempt:
                _, params, redirect = auth_parameters(attempt)
                capture = pool.submit(attempt.wait)
                with socket.create_connection(('127.0.0.1', redirect.port), timeout=1.) as client:
                    query = urlencode({'state': params['state'], 'code': CODE})
                    client.sendall(f'GET {redirect.path}?{query} HTTP/1.1\r\nHost: {redirect.netloc}\r\n\r\n'.encode())
                    self.assertTrue(have_request.wait(1.))
            finish_read.set()
            with self.assertRaises(CallbackFailure) as disposed:
                capture.result(timeout=2.)
            self.assertEqual(disposed.exception.code, 'oauth_attempt_closed')

    def test_rejects_non_google_client_ids_before_binding(self):
        for value in (None, '', 'evil.example', CLIENT + '\n', CLIENT + '/extra', 'a/apps.googleusercontent.com'):
            with self.subTest(variant=repr(value)), self.assertRaises(ValueError):
                LoginAttempt(value)


if __name__ == '__main__':
    unittest.main(verbosity=2)
