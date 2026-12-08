import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile import bundle, setup as setups
from gcprofile.credential_state import CredentialState, CredentialStateFailure
from gcprofile.oidc import GoogleIdentity, ISSUER
from gcprofile.oauth_wire import OAuthFailure, VerifiedLogin
from gcprofile.rest_reads import Response
from test_bundle import PLATFORM, PYTHON_PIN, archive, digest
from test_refresh import ACCESS, CLIENT, REPLACEMENT, REPLY, SCOPE, SECRET, SUBJECT, FakeWire, obj


ADAPTER = '2' * 64
PROJECT = 'fixture-quota-project'
NOW = 1_800_000_000
OTHER_SUBJECT = 'fixture-other-subject'


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS and DPAPI.')
class CredentialStateProof(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix='.gc-credential-test-')
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.root = self.scratch / 'private root'
        self.archive = self.scratch / 'fixture.zip'
        raw = archive()
        self.archive.write_bytes(raw)
        self.verified = bundle.verify_bundle(self.archive, bundle.BundlePin(digest(raw), PLATFORM, PYTHON_PIN))
        setups.setup(self.root, self.verified)
        self.clock = [10.]
        self.state = CredentialState(self.root, clock=lambda: self.clock[0], wall=lambda: NOW)
        identity = GoogleIdentity(ISSUER, SUBJECT, CLIENT, NOW + 60)
        self.login = VerifiedLogin(identity, ACCESS, 'synthetic.login-refresh', SCOPE, 70., 120)

    def bind(self, login=None, **overrides):
        return self.state.bind(None, self.login if login is None else login,
                               client=overrides.get('client', CLIENT), adapter=ADAPTER,
                               project=PROJECT, verified_started_utc=NOW,
                               client_secret=overrides.get('secret', SECRET))

    def refuses(self, code, action):
        with self.assertRaises(CredentialStateFailure) as observed:
            action()
        self.assertEqual(observed.exception.code, code)
        for private in (ACCESS, SUBJECT, OTHER_SUBJECT, SECRET, CLIENT, 'synthetic.login-refresh'):
            self.assertNotIn(private, str(observed.exception))
        return observed.exception

    def config(self):
        return self.root / 'profiles' / 'acct1-pro' / 'config'

    def test_bind_stores_one_envelope_and_publishes_ready(self):
        result = self.bind()
        self.assertEqual((result['state'], result['revision']), ('ready', 1))
        self.assertEqual(result['subject'], SUBJECT)
        self.assertEqual(result['client'], CLIENT)
        staged = sorted(item.name for item in self.config().iterdir())
        self.assertEqual(staged, [result['generation'] + '.bin'])
        self.assertEqual(result['digest'], self.state._read(None)['digest'])

    def test_a_second_bind_at_the_current_revision_keeps_the_old_generation(self):
        first = self.bind()
        second = self.bind()
        self.assertEqual(second['revision'], 2)
        self.assertNotEqual(first['generation'], second['generation'])
        self.assertEqual(sorted(item.name for item in self.config().iterdir()),
                         sorted([first['generation'] + '.bin', second['generation'] + '.bin']))

    def test_a_different_subject_or_client_is_refused_before_staging(self):
        first = self.bind()
        before = sorted(item.name for item in self.config().iterdir())
        other = VerifiedLogin(GoogleIdentity(ISSUER, OTHER_SUBJECT, CLIENT, NOW + 60), ACCESS,
                              'synthetic.login-refresh', SCOPE, 70., 120)
        self.refuses('credential_subject_mismatch', lambda: self.bind(other))
        wrong_client = VerifiedLogin(GoogleIdentity(ISSUER, SUBJECT, 'other.apps.googleusercontent.com', NOW + 60),
                                     ACCESS, 'synthetic.login-refresh', SCOPE, 70., 120)
        self.refuses('credential_identity_invalid', lambda: self.bind(wrong_client))
        self.assertEqual(sorted(item.name for item in self.config().iterdir()), before)
        self.assertEqual(self.state._read(None)['generation'], first['generation'])

    def test_an_expired_login_is_refused_before_any_write(self):
        expired = VerifiedLogin(GoogleIdentity(ISSUER, SUBJECT, CLIENT, NOW - 1), ACCESS,
                                'synthetic.login-refresh', SCOPE, 70., 120)
        self.refuses('credential_expired', lambda: self.bind(expired))
        self.assertEqual(self.state._read(None)['state'], 'unbound')
        self.assertEqual([item.name for item in self.config().iterdir()], [])

    def test_refresh_publishes_the_marker_and_returns_a_permit(self):
        bound = self.bind()
        permit = self.state.refresh(None, FakeWire())
        self.assertEqual(permit.generation, bound['generation'])
        self.assertGreater(permit.revision, bound['revision'])
        record = self.state._read(None)
        self.assertEqual((record['state'], record['revision']), ('ready', permit.revision))
        self.assertEqual(record['generation'], bound['generation'])

    def test_a_rotated_refresh_stages_a_new_generation_before_publishing_it(self):
        bound = self.bind()
        rotated = dict(REPLY) | {'refresh_token': REPLACEMENT}
        permit = self.state.refresh(None, FakeWire(response=obj(rotated)))
        self.assertNotEqual(permit.generation, bound['generation'])
        record = self.state._read(None)
        self.assertEqual(record['generation'], permit.generation)
        self.assertEqual(sorted(item.name for item in self.config().iterdir()),
                         sorted([bound['generation'] + '.bin', permit.generation + '.bin']))
        self.state.refresh(None, FakeWire(response=obj(rotated)))

    def test_a_failed_identity_check_leaves_the_marker_until_a_new_bind(self):
        self.bind()
        with self.assertRaises(OAuthFailure):
            self.state.refresh(None, FakeWire(claim=obj({'sub': OTHER_SUBJECT})))
        record = self.state._read(None)
        self.assertEqual(record['state'], 'refreshing')
        self.refuses('credential_not_ready', lambda: self.state.refresh(None, FakeWire()))
        recovered = self.bind()
        self.assertEqual((recovered['state'], recovered['revision']), ('ready', 3))
        self.state.refresh(None, FakeWire())

    def test_a_losing_marker_refuses_and_a_new_bind_recovers(self):
        self.bind()
        record = self.state._read(None)
        marker = self.state._admit(None, record['revision'], self.clock[0] + 30)
        self.assertEqual(marker['state'], 'refreshing')
        self.refuses('credential_binding_changed',
                     lambda: self.state._admit(None, record['revision'], self.clock[0] + 30))
        recovered = self.bind()
        self.assertEqual((recovered['state'], recovered['revision']),
                         ('ready', marker['revision'] + 1))

    def test_logout_keeps_the_subject_clears_the_generation_and_blocks_refresh(self):
        bound = self.bind()
        record = self.state.logout(None)
        self.assertEqual((record['state'], record['subject']), ('logged_out', SUBJECT))
        self.assertIsNone(record['generation'])
        self.refuses('credential_not_ready', lambda: self.state.logout(None))
        self.refuses('credential_not_ready', lambda: self.state.refresh(None, FakeWire()))
        rebound = self.bind()
        self.assertNotEqual(rebound['generation'], bound['generation'])

    def test_the_handoff_refuses_after_logout_and_returns_the_transport_response(self):
        self.bind()
        permit = self.state.refresh(None, FakeWire())

        class Transport:
            def __init__(self, action=None):
                self.calls = []
                self.action = action

            def get(self, path, headers, deadline):
                self.calls.append((path, headers, deadline))
                if self.action:
                    self.action()
                return Response(200, {}, b'{"name":"subscription","tier":"SUBSCRIPTION_TIER_PRO"}')

        transport = Transport()
        result = self.state.reader(permit, transport).subscription()
        self.assertEqual((result['tier'], len(transport.calls)), ('pro', 1))
        self.state.logout(None)
        self.refuses('credential_binding_changed',
                     lambda: self.state.reader(permit, transport).subscription())
        self.assertEqual(len(transport.calls), 1)

    def test_one_bind_and_one_refresh_cost_three_journal_generations(self):
        journal = self.root / 'registry'
        before = len(list(journal.iterdir()))
        self.bind()
        after_bind = len(list(journal.iterdir()))
        self.state.refresh(None, FakeWire())
        after_refresh = len(list(journal.iterdir()))
        self.assertEqual((after_bind - before, after_refresh - after_bind), (1, 2))


if __name__ == '__main__':
    unittest.main(verbosity=2)
