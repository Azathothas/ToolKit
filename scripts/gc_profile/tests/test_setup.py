import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile import bundle
from gcprofile import setup as setups
from gcprofile import wininstall, winlayout
from gcprofile.profiles import Profile
from gcprofile.setup import _journal_receipt
from gcprofile.winimage import run_profile_registry
from gcprofile.winstate import StateIsolationError, state_lease
from test_bundle import FILES, PLATFORM, PYTHON_PIN, archive, digest, manifest


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS.')
class SetupCoordinator(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix='.gc-setup-test-')
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.root = self.scratch / 'private root'
        self.archive = self.scratch / 'fixture.zip'
        self.verified = self.verify(archive())

    def verify(self, raw):
        self.archive.write_bytes(raw)
        return bundle.verify_bundle(self.archive, bundle.BundlePin(digest(raw), PLATFORM, PYTHON_PIN))

    def snapshot(self):
        return {path.relative_to(self.root): (path.stat().st_ino, path.stat().st_mtime_ns,
                                              None if path.is_dir() else path.read_bytes())
                for path in self.root.rglob('*')}

    def refuses(self, reason, verified=None):
        with self.assertRaises(StateIsolationError) as observed:
            setups.setup(self.root, self.verified if verified is None else verified)
        self.assertEqual(observed.exception.reason, reason)

    def test_fresh_setup_publishes_all_three_parts_then_repeats_without_writing(self):
        result = setups.setup(self.root, self.verified)
        self.assertEqual((result['state'], result['changed'], result['release_created']),
                         ('complete', True, True))
        self.assertEqual(result['profile'], 'acct1-pro')
        self.assertEqual({item.name for item in self.root.iterdir()}, {'registry', 'release', 'profiles'})
        self.assertEqual(setups.classify(self.root, self.verified), 'complete')
        receipt = _journal_receipt(self.root)
        self.assertEqual((receipt['state'], receipt['archive_sha256']),
                         ('complete', self.verified.archive_sha256))
        self.assertTrue((self.root / 'profiles' / 'acct1-pro' / 'profile.id').is_file())
        for name, data in FILES.items():
            self.assertEqual((self.root / 'release' / name).read_bytes(), data)
        before = self.snapshot()
        repeated = setups.setup(self.root, self.verified)
        self.assertEqual((repeated['state'], repeated['changed'], repeated['release_created']),
                         ('complete', False, False))
        self.assertEqual(self.snapshot(), before)

    def test_a_different_archive_with_the_same_unpacked_bytes_is_refused(self):
        setups.setup(self.root, self.verified)
        document = manifest(FILES)
        document['artifacts'].reverse()
        different = self.verify(archive(document=document))
        self.assertNotEqual(different.archive_sha256, self.verified.archive_sha256)
        before = self.snapshot()
        self.refuses('setup_pin_mismatch', different)
        self.assertEqual(self.snapshot(), before)

    def test_a_journal_without_siblings_is_completed_by_the_next_call(self):
        with state_lease(self.root, create=True):
            pass
        run_profile_registry(self.root, lambda registry: registry.initialize(
            self.verified.archive_sha256, manifest_sha256=self.verified.manifest_sha256,
            interpreter=self.verified.interpreter), initialize=True)
        self.assertEqual(setups.classify(self.root, self.verified), 'pending')
        result = setups.setup(self.root, self.verified)
        self.assertEqual((result['changed'], result['release_created']), (True, True))
        self.assertEqual(setups.classify(self.root, self.verified), 'complete')

    def test_unrecognized_root_contents_are_refused_not_repaired(self):
        with state_lease(self.root, create=True):
            pass
        (self.root / 'stray').write_bytes(b'canary')
        self.refuses('setup_state_unrecognized')
        self.assertEqual((self.root / 'stray').read_bytes(), b'canary')
        self.assertEqual({item.name for item in self.root.iterdir()}, {'stray'})

    def test_a_complete_receipt_without_the_profile_tree_is_refused(self):
        setups.setup(self.root, self.verified)
        shutil.rmtree(self.root / 'profiles')
        self.refuses('setup_receipt_without_tree')

    def _claim_journal(self):
        with state_lease(self.root, create=True):
            pass
        run_profile_registry(self.root, lambda registry: registry.initialize(
            self.verified.archive_sha256, manifest_sha256=self.verified.manifest_sha256,
            interpreter=self.verified.interpreter), initialize=True)

    def test_a_lock_only_journal_is_refused_and_not_adopted(self):
        self._claim_journal()
        (self.root / 'registry' / 'state.db').unlink()
        self.refuses('image_missing_database')
        self.assertEqual({item.name for item in (self.root / 'registry').iterdir()}, {'state.db.lock'})
        self.assertEqual({item.name for item in self.root.iterdir()}, {'registry'})

    def test_a_release_stage_at_the_root_is_refused_with_its_own_reason(self):
        self._claim_journal()
        stage = self.root / '.gc-release-stage'
        stage.write_bytes(b'canary')
        self.refuses('setup_stage_orphaned')
        self.assertEqual(stage.read_bytes(), b'canary')
        self.assertEqual({item.name for item in self.root.iterdir()},
                         {'registry', '.gc-release-stage'})

    def test_an_inert_profile_stage_does_not_block_publication(self):
        self._claim_journal()
        with wininstall.release_tree(self.root, self.verified, create=True):
            pass
        with winlayout.profile_tree(self.root, Profile('inert-probe', str(uuid4())), create=True):
            pass
        stage = self.root / 'profiles' / ('.gc-profile-stage-' + 'a' * 32)
        stage.mkdir()
        result = setups.setup(self.root, self.verified)
        self.assertEqual((result['state'], result['changed'], result['release_created']),
                         ('complete', True, False))
        self.assertTrue(stage.is_dir())
        self.assertTrue((self.root / 'profiles' / 'acct1-pro' / 'profile.id').is_file())


if __name__ == '__main__':
    unittest.main(verbosity=2)
