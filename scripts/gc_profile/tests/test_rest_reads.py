from dataclasses import dataclass
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@dataclass
class Clock:
    now: float = 10

    def read(self):
        return self.now

    def sleep(self, delay):
        self.now += delay


class ReadClient(unittest.TestCase):
    def setUp(self):
        from gcprofile.rest_reads import ReadAuthorization, Reader, ReadFailure, Response, TransportFault
        self.Auth = ReadAuthorization
        self.Reader = Reader
        self.Failure = ReadFailure
        self.Response = Response
        self.Fault = TransportFault
        self.clock = Clock()
        self.calls = []
        self.backoff = []
        self.auth = self.Auth(token='synthetic-bearer', scopes=frozenset({
            'https://www.googleapis.com/auth/colaboratory.readonly'}), quota_project='fixture-project')

    def reader(self, *results, timeout=4, auth=None):
        test = self
        outcomes = iter(results)

        class Fixture:
            def get(self, path, headers, deadline):
                test.calls.append((path, headers, deadline))
                outcome = next(outcomes)
                if isinstance(outcome, Exception):
                    raise outcome
                if callable(outcome):
                    return outcome()
                return outcome

        def sleep(delay):
            self.backoff.append(delay)
            self.clock.sleep(delay)

        return self.Reader(self.auth if auth is None else auth, Fixture(), clock=self.clock.read,
                           wall=lambda: 1735732800, sleep=sleep, timeout=timeout)

    def subscription_ok(self):
        return self.Response(200, {}, b'{"name":"subscription","tier":"SUBSCRIPTION_TIER_FREE"}')

    def test_subscription_uses_fixed_route_exact_headers_and_no_balance_claim(self):
        client = self.reader(self.subscription_ok())
        self.assertEqual(client.subscription()['tier'], 'free')
        self.assertEqual(self.calls, [('/v1beta/subscription', {
            'Authorization': 'Bearer synthetic-bearer', 'X-Goog-User-Project': 'fixture-project',
            'Accept': 'application/json'}, 14)])
        self.assertNotIn('synthetic-bearer', repr(self.auth))

    def test_exact_runtime_observes_only_and_rejects_url_even_with_full_scope(self):
        auth = self.Auth(token='synthetic-bearer', scopes=frozenset({
            'https://www.googleapis.com/auth/colaboratory'}))
        client = self.reader(self.Response(200, {}, b'{"name":"runtimes/demo","runtimeSpec":'
            b'{"variant":"VARIANT_CPU","accelerator":"NONE","shape":"SHAPE_STANDARD"}}'), auth=auth)
        with self.assertRaises(self.Failure) as error:
            client.runtime('https://alternative.invalid/runtimes/demo')
        self.assertEqual(error.exception.code, 'invalid_runtime_name')
        self.assertEqual(self.calls, [])
        self.assertEqual(client.runtime('runtimes/demo')['ownership'], 'observed_only')
        self.assertEqual([call[0] for call in self.calls], ['/v1beta/runtimes/demo'])
        self.assertNotIn('X-Goog-User-Project', self.calls[0][1])
        for forbidden in ('create', 'delete', 'post', 'request'):
            self.assertFalse(hasattr(client, forbidden))

    def test_wrong_scope_and_malformed_bearer_do_not_reach_transport(self):
        for token, scopes in [('synthetic-bearer', frozenset({'openid'})),
                              ('bad\r\nHeader: value', self.auth.scopes)]:
            with self.subTest(scopes=scopes), self.assertRaises(self.Failure) as error:
                self.reader(auth=self.Auth(token=token, scopes=scopes)).subscription()
            self.assertEqual(error.exception.exit_code, 3)
        self.assertEqual(self.calls, [])

    def test_redirect_auth_and_exact_not_found_do_not_retry_or_reveal_body(self):
        for status, code, exit_code in [(302, 'provider_redirect', 6), (403, 'read_not_authorized', 3),
                                        (404, 'runtime_not_observed', 6)]:
            with self.subTest(status=status):
                self.calls.clear()
                client = self.reader(self.Response(status, {'Location': 'https://other.invalid'}, b'synthetic-secret'))
                with self.assertRaises(self.Failure) as error:
                    client.runtime('runtimes/demo')
                self.assertEqual((error.exception.code, error.exception.exit_code), (code, exit_code))
                self.assertNotIn('synthetic-secret', str(error.exception))
                self.assertEqual(len(self.calls), 1)

    def test_only_transient_failures_retry_against_a_single_deadline(self):
        client = self.reader(self.Fault('synthetic-secret'), self.Response(429, {'Retry-After': '1'}, b''),
                             self.subscription_ok())
        self.assertEqual(client.subscription()['remaining_ccu'], None)
        self.assertEqual(self.backoff, [0.25, 1])
        self.assertEqual([call[2] for call in self.calls], [14, 14, 14])

    def test_http_date_retry_after(self):
        client = self.reader(self.Response(503, {'Retry-After': 'Wed, 01 Jan 2025 12:00:02 GMT'}, b''),
                             self.subscription_ok())
        self.assertEqual(client.subscription()['tier'], 'free')
        self.assertEqual(self.backoff, [2])

    def test_only_two_retries_on_unavailable(self):
        client = self.reader(*([self.Response(503, {}, b'')] * 3), self.subscription_ok())
        with self.assertRaises(self.Failure) as err:
            client.subscription()
        self.assertEqual(err.exception.exit_code, 6)
        self.assertEqual(len(self.calls), 3)

    def test_cutoff_precedes_retry_and_late_success(self):
        with self.assertRaises(self.Failure) as err:
            self.reader(self.Response(503, {'Retry-After': '9'}, b'')).subscription()
        self.assertEqual((err.exception.code, err.exception.exit_code), ('read_deadline', 7))
        self.assertEqual(self.backoff, [])

        def late_success():
            self.clock.now += 4
            return self.subscription_ok()

        with self.assertRaises(self.Failure) as err:
            self.reader(late_success).subscription()
        self.assertEqual(err.exception.exit_code, 7)

    def test_malformed_success_body_never_retries(self):
        with self.assertRaises(self.Failure) as err:
            self.reader(self.Response(200, {}, b'{"data":"synthetic-secret"}')).subscription()
        self.assertEqual(err.exception.code, 'invalid_provider_response')
        self.assertNotIn('synthetic-secret', str(err.exception))
        self.assertEqual(len(self.calls), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
