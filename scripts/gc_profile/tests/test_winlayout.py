from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from threading import Barrier
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile.profiles import Profile
from gcprofile.winlayout import PROFILE_DIRECTORIES, profile_tree
from gcprofile.winstate import StateIsolationError, state_lease
from test_winstate import dacl_sddl, open_fixture, set_junction


PROFILE = Profile('acct1-pro', 'fb7c0bc9-425a-4201-b82d-c6deeb570dad')
OTHER = Profile('second', '8d028dc2-4e33-4adc-afea-3dc1d9ac94a9')


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS.')
class ProfileLayout(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ROOT, prefix='.winlayout-test-')
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.root = self.scratch / 'private root 雪'
        with state_lease(self.root, create=True):
            pass
        self.profiles = self.root / 'profiles'
        self.primary = self.profiles / PROFILE.name
        self.outside = self.scratch / 'outside'
        self.outside.mkdir()
        (self.outside / 'canary').write_bytes(b'outside control')

    def inventory(self):
        return {str(path.relative_to(self.root)): (path.stat().st_ino, None if path.is_dir() else path.read_bytes())
                for path in self.root.rglob('*')}

    def denies(self, reason, profile=PROFILE, *, create=False):
        with self.assertRaises(StateIsolationError) as error:
            with profile_tree(self.root, profile, create=create):
                self.fail('Refused path supplied a profile layout.')
        self.assertEqual(error.exception.reason, reason)
        self.assertNotIn(str(self.scratch), str(error.exception))
        self.assertEqual((self.outside / 'canary').read_bytes(), b'outside control')

    def test_fresh_tree_receipt_repeat_and_second_profile_are_independent(self):
        self.denies('profile_tree_missing')
        self.assertEqual(list(self.root.iterdir()), [])
        with profile_tree(self.root, PROFILE, create=True) as layout:
            self.assertTrue(layout.created)
            self.assertEqual(layout.directory('workspace'), self.primary / 'workspace')
            with self.assertRaises(ValueError):
                layout.directory('../outside')
        self.assertEqual({path.name for path in self.primary.iterdir()}, set(PROFILE_DIRECTORIES) | {'profile.id'})
        for path in [self.profiles, self.primary, *self.primary.iterdir()]:
            acl = dacl_sddl(path)
            self.assertTrue(acl.startswith('D:P'), acl)
            self.assertNotIn(';;;WD)', acl)
        (self.primary / 'workspace' / 'local.py').write_bytes(b'owned user work')
        before = self.inventory()
        with profile_tree(self.root, PROFILE, create=True) as layout:
            self.assertFalse(layout.created)
        self.assertEqual(before, self.inventory())
        with profile_tree(self.root, OTHER, create=True) as layout:
            self.assertTrue(layout.created)
            self.assertNotEqual(layout.directory('home').stat().st_ino, (self.primary / 'home').stat().st_ino)
        self.assertEqual((self.primary / 'workspace' / 'local.py').read_bytes(), b'owned user work')

    def test_wrong_profile_id_and_missing_receipt_do_not_authorize_adoption(self):
        with profile_tree(self.root, PROFILE, create=True):
            pass
        before = self.inventory()
        self.denies('profile_tree_identity_mismatch', Profile(PROFILE.name, OTHER.instance_id), create=True)
        self.assertEqual(before, self.inventory())
        (self.primary / 'profile.id').unlink()
        before = self.inventory()
        self.denies('profile_tree_identity_mismatch', create=True)
        self.assertEqual(before, self.inventory())

    def test_existing_profile_or_role_junction_never_resolves_to_outside(self):
        with profile_tree(self.root, PROFILE, create=True):
            pass
        home = self.primary / 'home'
        home.rmdir()
        home.mkdir()
        set_junction(home, self.outside)
        self.denies('state_reparse_point', create=True)
        self.assertEqual({p.name for p in self.outside.iterdir()}, {'canary'})
        home.rmdir()
        other = self.profiles / OTHER.name
        other.mkdir()
        set_junction(other, self.outside)
        self.denies('state_reparse_point', OTHER, create=True)
        self.assertEqual({p.name for p in self.outside.iterdir()}, {'canary'})

    def test_case_variant_and_missing_role_are_not_repaired(self):
        with profile_tree(self.root, PROFILE, create=True):
            pass
        config = self.primary / 'config'
        config.rename(self.primary / 'Config')
        before = self.inventory()
        self.denies('state_path_alias', create=True)
        self.assertEqual(self.inventory(), before)
        (self.primary / 'Config').rmdir()
        self.denies('profile_tree_incomplete', create=True)

    def test_profile_validation_precedes_mutation(self):
        for profile in (Profile('..', PROFILE.instance_id), Profile('COM1', PROFILE.instance_id),
                        Profile(None, PROFILE.instance_id), Profile('invalid-id', 'not-a-uuid')):
            self.denies('invalid_profile_tree_identity', profile, create=True)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_root_projection_does_not_reconsume_a_pathlike(self):
        alternative = self.scratch / 'different root'
        with state_lease(alternative, create=True):
            pass
        with profile_tree(self.root, PROFILE, create=True), profile_tree(alternative, PROFILE, create=True) as other:
            other_workspace = other.directory('workspace')
        choices = iter((self.root, alternative))
        calls = []

        class ChangingRoot:
            def __fspath__(self):
                path = next(choices)
                calls.append(path)
                return str(path)

        with profile_tree(ChangingRoot(), PROFILE) as layout:
            workspace = layout.directory('workspace')
            self.assertNotEqual(workspace.stat().st_ino, other_workspace.stat().st_ino)
            self.assertEqual(workspace, self.primary / 'workspace')
        self.assertEqual(calls, [self.root])

    def test_role_checks_plain_string_before_path_projection(self):
        class MisleadingRole(str):
            def __eq__(self, other):
                return other == 'home'

        with profile_tree(self.root, PROFILE, create=True) as layout:
            self.assertEqual(layout.directory('home'), self.primary / 'home')
            with self.assertRaises(ValueError):
                layout.directory(MisleadingRole('unverified'))

    def test_rename_stage_never_opens_existing_file_or_directory_without_descriptor(self):
        from gcprofile import _winimage_native as native

        with profile_tree(self.root, PROFILE, create=True):
            pass
        before = self.inventory()
        with open_fixture(self.primary, 0x00120081, share=3) as parent:
            for directory, mode, leaf in ((True, 'directory_stage', 'home'), (False, 'stage', 'profile.id')):
                for descriptor in (None, wintypes.LPVOID()):
                    with self.subTest(mode=mode, descriptor=repr(descriptor)), self.assertRaises(ValueError):
                        with native.open_leaf(parent, leaf, directory=directory, mode=mode, create_sd=descriptor):
                            self.fail('Opened an existing object as an exclusive create-only stage.')
        self.assertEqual(self.inventory(), before)

    def test_receipt_flush_failure_cannot_publish_a_canonical_tree(self):
        from gcprofile import _winimage_native as native

        with patch.object(native, 'flush', side_effect=native.nt.NativeError(29)), patch.object(native, 'rename_new') as rename:
            self.denies('image_native_io', create=True)
        rename.assert_not_called()
        self.assertFalse(self.primary.exists())
        [orphan] = self.profiles.iterdir()
        orphan_id = orphan.stat().st_ino
        with profile_tree(self.root, PROFILE, create=True) as layout:
            self.assertTrue(layout.created)
        self.assertEqual(orphan.stat().st_ino, orphan_id)
        self.assertNotEqual(self.primary.stat().st_ino, orphan_id)

    def test_interrupt_after_rename_reopens_the_complete_published_tree(self):
        from gcprofile import _winimage_native as native

        real_rename = native.rename_new

        def interrupt(*args):
            real_rename(*args)
            raise KeyboardInterrupt

        with patch.object(native, 'rename_new', interrupt):
            with self.assertRaises(KeyboardInterrupt):
                with profile_tree(self.root, PROFILE, create=True):
                    self.fail('Interrupted publication returned success.')
        before = self.inventory()
        with profile_tree(self.root, PROFILE, create=True) as layout:
            self.assertFalse(layout.created)
        self.assertEqual(self.inventory(), before)

    def test_late_stage_receipt_change_cannot_yield_or_repair_a_layout(self):
        from gcprofile import _winimage_native as native

        real_rename = native.rename_new

        def change_receipt(*args):
            [stage] = self.profiles.iterdir()
            receipt = stage / 'profile.id'
            data = receipt.read_bytes()
            receipt.write_bytes(b'X' + data[1:])
            return real_rename(*args)

        with patch.object(native, 'rename_new', change_receipt):
            self.denies('profile_tree_identity_mismatch', create=True)
        self.assertTrue(self.primary.is_dir())
        before = self.inventory()
        self.denies('profile_tree_identity_mismatch', create=True)
        self.assertEqual(self.inventory(), before)

    def test_interrupted_stage_is_inert_and_does_not_poison_new_publish(self):
        from gcprofile import _winimage_native as native

        def interrupt(*_):
            raise KeyboardInterrupt

        with patch.object(native, 'rename_new', interrupt):
            with self.assertRaises(KeyboardInterrupt):
                with profile_tree(self.root, PROFILE, create=True):
                    self.fail('Interrupted stage supplied a profile layout.')
        self.assertFalse(self.primary.exists())
        [orphan] = self.profiles.iterdir()
        old_identity = orphan.stat().st_ino
        self.denies('profile_tree_missing')
        with profile_tree(self.root, PROFILE, create=True) as layout:
            self.assertTrue(layout.created)
        self.assertEqual(orphan.stat().st_ino, old_identity)
        self.assertNotEqual(self.primary.stat().st_ino, old_identity)

    def test_retag_after_open_invalidates_path_projection_and_closed_lease_refuses(self):
        with profile_tree(self.root, PROFILE, create=True) as layout:
            home = layout.directory('home')
            set_junction(home, self.outside, access=0x100)
            self.assertTrue(home.is_junction())
            with self.assertRaises(StateIsolationError) as observed:
                layout.directory('workspace')
            self.assertEqual(observed.exception.reason, 'state_reparse_point')
        with self.assertRaises(StateIsolationError) as observed:
            layout.directory('home')
        self.assertEqual(observed.exception.reason, 'profile_tree_closed')
        self.assertEqual({p.name for p in self.outside.iterdir()}, {'canary'})

    def test_hard_linked_receipt_is_not_a_profile_identity(self):
        with profile_tree(self.root, PROFILE, create=True):
            pass
        receipt = self.primary / 'profile.id'
        outside_receipt = self.outside / 'receipt-copy'
        os.link(receipt, outside_receipt)
        old = outside_receipt.read_bytes()
        self.denies('state_hard_link', create=True)
        self.assertEqual(outside_receipt.read_bytes(), old)
        outside_receipt.unlink()
        with profile_tree(self.root, PROFILE, create=True) as layout:
            self.assertFalse(layout.created)

    def test_two_fully_staged_directories_publish_exactly_one_profile(self):
        from gcprofile import _winimage_native as native

        barrier = Barrier(2, timeout=5)
        real_rename = native.rename_new

        def pause(parent, source, destination):
            barrier.wait()
            return real_rename(parent, source, destination)

        def provision(profile):
            try:
                with profile_tree(self.root, profile, create=True) as layout:
                    self.assertTrue(layout.created)
                    return profile
            except StateIsolationError as error:
                return error.reason

        # Both callers claim the same canonical alias, but different profile
        # identities. Neither staged account may adopt the other receipt.
        other = Profile(PROFILE.name, OTHER.instance_id)
        with patch.object(native, 'rename_new', pause), ThreadPoolExecutor(max_workers=2) as executor:
            peers = [executor.submit(provision, profile) for profile in (PROFILE, other)]
            results = [future.result(timeout=8) for future in peers]
        self.assertIn('profile_tree_collision', results)
        [winner] = [result for result in results if isinstance(result, Profile)]
        with profile_tree(self.root, winner) as layout:
            self.assertFalse(layout.created)
        self.denies('profile_tree_identity_mismatch', other if winner == PROFILE else PROFILE, create=True)

    def test_collision_from_last_native_boundary_preserves_replacement(self):
        from gcprofile import _winimage_native as native

        real_rename = native.rename_new

        def collision(parent, source, destination):
            self.primary.mkdir()
            set_junction(self.primary, self.outside)
            return real_rename(parent, source, destination)

        with patch.object(native, 'rename_new', collision):
            self.denies('profile_tree_collision', create=True)
        self.denies('state_reparse_point', create=True)
        self.assertEqual({p.name for p in self.outside.iterdir()}, {'canary'})


if __name__ == '__main__':
    unittest.main()
