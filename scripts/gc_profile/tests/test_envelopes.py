import os
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile import bundle, journal, setup as setups
from gcprofile.bindings import FixtureBindings
from gcprofile.envelopes import EnvelopeConflict, EnvelopeFailure, EnvelopeMissing, ProfileEnvelopes
from gcprofile.oidc import GoogleIdentity, ISSUER
from gcprofile.oauth_wire import VerifiedLogin
from gcprofile.profiles import Profile
from gcprofile.winlayout import MAX_FILE_BYTES
from test_bundle import PLATFORM, PYTHON_PIN, archive, digest
from test_refresh import ACCESS, CLIENT, FakeWire, NOW, SCOPE, SECRET, SUBJECT


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS.')
class ProfileEnvelopesProof(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix='.gc-envelopes-test-')
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.root = self.scratch / 'private root'
        self.archive = self.scratch / 'fixture.zip'
        raw = archive()
        self.archive.write_bytes(raw)
        self.verified = bundle.verify_bundle(self.archive, bundle.BundlePin(digest(raw), PLATFORM, PYTHON_PIN))
        setups.setup(self.root, self.verified)
        receipt = setups._journal_receipt(self.root)
        self.instance = receipt['profile_instance_id']
        self.profile = Profile('acct1-pro', self.instance)
        self.store = ProfileEnvelopes(self.root, self.profile)
        self.config = self.root / 'profiles' / 'acct1-pro' / 'config'

    def refuses(self, error_type, action, code=None):
        with self.assertRaises(error_type) as observed:
            action()
        if code is not None:
            self.assertEqual(observed.exception.code, code)
        return observed.exception

    def test_stage_then_lease_returns_the_exact_bytes_from_one_private_file(self):
        generation = str(uuid4())
        blob = b'GCPF-ENVELOPE synthetic fixture bytes'
        self.store.stage(generation, blob)
        with self.store.lease(generation) as held:
            self.assertEqual(held, blob)
        path = self.config / (generation + '.bin')
        self.assertEqual(path.read_bytes(), blob)
        self.assertEqual([item.name for item in self.config.iterdir()], [generation + '.bin'])

    def test_existing_generation_is_a_conflict_and_keeps_the_first_bytes(self):
        generation = str(uuid4())
        self.store.stage(generation, b'first')
        self.refuses(EnvelopeConflict, lambda: self.store.stage(generation, b'second'), 'envelope_conflict')
        with self.store.lease(generation) as held:
            self.assertEqual(held, b'first')

    def test_two_generations_coexist_and_an_absent_one_refuses(self):
        first, second = str(uuid4()), str(uuid4())
        self.store.stage(first, b'one')
        self.store.stage(second, b'two')
        with self.store.lease(first) as held:
            self.assertEqual(held, b'one')
        with self.store.lease(second) as held:
            self.assertEqual(held, b'two')
        self.refuses(EnvelopeMissing, lambda: self._lease(str(uuid4())), 'envelope_missing')

    def _lease(self, generation):
        with self.store.lease(generation) as _:
            pass

    def test_generation_and_blob_inputs_are_bounded_and_canonical(self):
        for value in ('', 'not-a-uuid', str(uuid4()).upper(), '0' * 32, str(uuid4()) + 'x', None, 7):
            with self.subTest(generation=value):
                self.refuses(EnvelopeFailure, lambda: self.store.stage(value, b'x'),
                             'envelope_generation_invalid')
                self.refuses(EnvelopeFailure, lambda: self._lease(value), 'envelope_generation_invalid')
        generation = str(uuid4())
        for blob in (b'', b'x' * (MAX_FILE_BYTES + 1), 'text', None):
            with self.subTest(blob=type(blob).__name__):
                self.refuses(EnvelopeFailure, lambda: self.store.stage(generation, blob), 'envelope_bytes_invalid')

    def test_a_wrong_profile_identity_or_missing_tree_refuses(self):
        other = ProfileEnvelopes(self.root, Profile('acct1-pro', str(uuid4())))
        self.refuses(EnvelopeFailure, lambda: other.stage(str(uuid4()), b'x'), 'envelope_unavailable')
        absent = ProfileEnvelopes(self.scratch / 'nowhere', self.profile)
        self.refuses(EnvelopeFailure, lambda: absent.stage(str(uuid4()), b'x'), 'envelope_unavailable')

    def test_a_second_data_stream_on_the_envelope_refuses_the_lease(self):
        generation = str(uuid4())
        self.store.stage(generation, b'sealed')
        with open(str(self.config / (generation + '.bin')) + ':hidden', 'wb') as stream:
            stream.write(b'extra')
        self.refuses(EnvelopeFailure, lambda: self._lease(generation), 'envelope_invalid')

    def test_a_hard_link_to_the_envelope_refuses_the_lease(self):
        generation = str(uuid4())
        self.store.stage(generation, b'sealed')
        try:
            os.link(self.config / (generation + '.bin'), self.scratch / 'linked.bin')
        except OSError:
            self.skipTest('This filesystem does not support a hard link fixture.')
        self.refuses(EnvelopeFailure, lambda: self._lease(generation), 'envelope_invalid')

    def test_a_directory_at_the_generation_leaf_is_a_store_refusal(self):
        generation = str(uuid4())
        (self.config / (generation + '.bin')).mkdir()
        self.refuses(EnvelopeFailure, lambda: self.store.stage(generation, b'x'))
        self.refuses(EnvelopeFailure, lambda: self._lease(generation))

    def test_an_invalid_profile_instance_is_named_as_such(self):
        bad = ProfileEnvelopes(self.root, Profile('acct1-pro', 'not-a-uuid'))
        self.refuses(EnvelopeFailure, lambda: bad.stage(str(uuid4()), b'x'), 'envelope_profile_invalid')

    def test_a_profile_added_by_the_journal_gets_a_usable_tree(self):
        journal.add_profile(self.root, 'work')
        resolved = journal.resolve_profile(self.root, 'work')
        store = ProfileEnvelopes(self.root, Profile(resolved['name'], resolved['instance_id']))
        generation = str(uuid4())
        store.stage(generation, b'sealed for work')
        journal.add_profile(self.root, 'work')
        with store.lease(generation) as held:
            self.assertEqual(held, b'sealed for work')

    def test_a_state_root_whose_path_ends_with_the_profile_spelling_still_works(self):
        nested = self.scratch / 'profiles' / 'acct1-pro'
        nested.parent.mkdir()
        setups.setup(nested, self.verified)
        receipt = setups._journal_receipt(nested)
        store = ProfileEnvelopes(nested, Profile('acct1-pro', receipt['profile_instance_id']))
        generation = str(uuid4())
        store.stage(generation, b'nested root')
        with store.lease(generation) as held:
            self.assertEqual(held, b'nested root')

    def test_the_binding_fixture_accepts_the_real_store(self):
        journal = FixtureBindings(self.scratch / 'fixture.db', self.store, profile_instance=self.instance,
                                  client_id=CLIENT, adapter_sha256='2' * 64, quota_project=None,
                                  clock=lambda: 10., wall=lambda: NOW)
        journal.initialize()
        login = VerifiedLogin(GoogleIdentity(ISSUER, SUBJECT, CLIENT, NOW + 60), ACCESS,
                              'synthetic.login-refresh', SCOPE, 70., 120)
        observation = journal.bind(journal.observe(), login, verified_started_utc=NOW, client_secret=SECRET)
        self.assertEqual(observation.state, 'ready')
        staged = sorted(item.name for item in self.config.iterdir())
        self.assertEqual(staged, [observation.generation + '.bin'])
        with self.store.lease(observation.generation) as held:
            self.assertIsInstance(held, bytes)
        permit = journal.refresh(FakeWire())
        self.assertEqual(permit.binding.generation, observation.generation)


if __name__ == '__main__':
    unittest.main(verbosity=2)
