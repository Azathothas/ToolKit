import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile import bundle, winimage
from gcprofile.wininstall import release_tree
from gcprofile.winstate import StateIsolationError, state_lease
from test_bundle import FILES, PLATFORM, PYTHON_PIN, archive, digest, manifest
from test_winstate import dacl_sddl, open_fixture, set_junction


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS.')
class ReleasePublication(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ROOT, prefix='.wininstall-test-')
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.root = self.scratch / 'private release 雪'
        with state_lease(self.root, create=True):
            pass
        self.release = self.root / 'release'
        self.source = self.scratch / 'fixture.zip'
        self.outside = self.scratch / 'outside'
        self.outside.mkdir()
        (self.outside / 'canary').write_bytes(b'untouched')
        self.verified = self.verify(archive())

    def verify(self, raw):
        self.source.write_bytes(raw)
        return bundle.verify_bundle(self.source, bundle.BundlePin(digest(raw), PLATFORM, PYTHON_PIN))

    def snapshot(self):
        return {path.relative_to(self.root): (path.stat().st_ino, path.stat().st_mtime_ns,
                                              None if path.is_dir() else path.read_bytes())
                for path in self.root.rglob('*')}

    def denies(self, reason, verified=None, *, create=True):
        with self.assertRaises(StateIsolationError) as observed:
            with release_tree(self.root, self.verified if verified is None else verified, create=create):
                self.fail('Refused tree yielded a lease.')
        self.assertEqual(observed.exception.reason, reason)
        self.assertNotIn(str(self.scratch), str(observed.exception))
        self.assertEqual((self.outside / 'canary').read_bytes(), b'untouched')

    def test_publication_uses_frozen_bytes_and_repeat_preserves_all_ids(self):
        self.denies('release_missing', create=False)
        self.assertEqual(list(self.root.iterdir()), [])
        self.source.write_bytes(b'substituted archive')
        with release_tree(self.root, self.verified, create=True) as lease:
            self.assertTrue(lease.created)
            self.assertEqual(lease.member_path(self.verified.interpreter), self.release / self.verified.interpreter)
            for name, data in FILES.items():
                self.assertEqual(lease.member_path(name).read_bytes(), data)
            for invalid in ('../outside/canary', 'APP/gc_profile.py', 'release.id'):
                with self.assertRaises(ValueError):
                    lease.member_path(invalid)
        with self.assertRaisesRegex(StateIsolationError, '^release_lease_closed$'):
            lease.member_path(self.verified.interpreter)
        self.assertEqual({p.relative_to(self.release).as_posix() for p in self.release.rglob('*') if p.is_file()},
                         set(FILES) | {'release.id'})
        for path in (self.release, *self.release.rglob('*')):
            self.assertTrue(dacl_sddl(path).startswith('D:P'))
        before = self.snapshot()
        with release_tree(self.root, self.verified, create=True) as repeated:
            self.assertFalse(repeated.created)
        self.assertEqual(before, self.snapshot())

    def test_pin_receipt_distinguishes_same_unpacked_bytes_from_different_archive(self):
        with release_tree(self.root, self.verified, create=True):
            pass
        document = manifest(FILES)
        document['artifacts'].reverse()
        different = self.verify(archive(document=document))
        self.assertNotEqual(different.archive_sha256, self.verified.archive_sha256)
        before = self.snapshot()
        self.denies('release_member_mismatch', different)
        self.assertEqual(self.snapshot(), before)

    def test_extra_case_missing_and_modified_entries_refuse_without_repair(self):
        with release_tree(self.root, self.verified, create=True):
            pass
        extra = self.release / 'app' / 'stray.py'
        extra.write_bytes(b'canary')
        before = self.snapshot()
        self.denies('release_inventory_mismatch')
        self.assertEqual(self.snapshot(), before)
        extra.unlink()
        original = self.release / 'app' / 'gc_profile.py'
        changed_case = original.with_name('GC_PROFILE.PY')
        original.rename(changed_case)
        self.denies('release_inventory_mismatch')
        changed_case.rename(original)
        original.write_bytes(b'X' * len(FILES['app/gc_profile.py']))
        before = self.snapshot()
        self.denies('release_member_mismatch')
        self.assertEqual(self.snapshot(), before)
        original.unlink()
        self.denies('release_inventory_mismatch')

    def test_hardlink_named_stream_and_reparse_point_refuse(self):
        with release_tree(self.root, self.verified, create=True):
            pass
        original = self.release / 'app' / 'gc_profile.py'
        link = self.outside / 'same-file'
        os.link(original, link)
        self.denies('state_hard_link')
        self.assertEqual(link.read_bytes(), FILES['app/gc_profile.py'])
        link.unlink()
        for target in (original, original.parent):
            stream = Path(str(target) + ':fixture')
            stream.write_bytes(b'stream canary')
            self.denies('release_stream_unexpected')
            self.assertEqual(stream.read_bytes(), b'stream canary')
            stream.unlink()
        package = self.release / 'app' / 'gcprofile'
        for path in package.iterdir():
            path.unlink()
        package.rmdir()
        package.mkdir()
        set_junction(package, self.outside)
        self.denies('state_reparse_point')
        package.rmdir()

    def test_file_handles_deny_write_and_member_path_rechecks_inventory(self):
        with release_tree(self.root, self.verified, create=True) as lease:
            member = lease.member_path('app/gc_profile.py')
            with self.assertRaises(PermissionError):
                member.write_bytes(b'late write')
            with self.assertRaises(PermissionError):
                member.unlink()
            extra = self.release / 'app' / 'extra'
            extra.write_bytes(b'late entry')
            with self.assertRaisesRegex(StateIsolationError, '^release_inventory_mismatch$'):
                lease.member_path('app/gc_profile.py')
        self.assertEqual(member.read_bytes(), FILES['app/gc_profile.py'])

    def test_root_spelling_is_consumed_once(self):
        root = self.root
        calls = []

        class OneSpelling:
            def __fspath__(self):
                calls.append(True)
                if len(calls) != 1:
                    raise AssertionError('Reconsumed root spelling')
                return str(root)

        with release_tree(OneSpelling(), self.verified, create=True) as lease:
            self.assertEqual(lease.member_path('app/gc_profile.py'), self.release / 'app/gc_profile.py')
        self.assertEqual(calls, [True])

    def test_flush_failure_leaves_only_one_inert_stage_and_never_replays(self):
        native = winimage._io
        with patch.object(native, 'flush', side_effect=native.nt.NativeError(29)), patch.object(native, 'rename_new') as rename:
            self.denies('image_native_io')
        rename.assert_not_called()
        self.assertFalse(self.release.exists())
        [orphan] = self.root.iterdir()
        self.assertNotEqual(orphan, self.release)
        before = self.snapshot()
        self.denies('release_stage_exists')
        self.assertEqual(self.snapshot(), before)

    def test_interrupt_after_rename_is_not_acknowledged_but_repeat_verifies(self):
        native = winimage._io
        real_rename = native.rename_new

        def interrupt(*args):
            real_rename(*args)
            raise KeyboardInterrupt

        with patch.object(native, 'rename_new', interrupt):
            with self.assertRaises(KeyboardInterrupt):
                with release_tree(self.root, self.verified, create=True):
                    self.fail('Interrupted publication acknowledged success.')
        before = self.snapshot()
        with release_tree(self.root, self.verified, create=True) as lease:
            self.assertFalse(lease.created)
        self.assertEqual(self.snapshot(), before)

    def test_last_boundary_collision_does_not_replace_competitor(self):
        native = winimage._io
        real_rename = native.rename_new

        def collide(parent, stage, leaf):
            with native.nt.private_directory_sd(native.nt.current_user()) as sd:
                with native.open_leaf(parent, leaf, directory=True, create_sd=sd):
                    (self.release / 'owned').write_bytes(b'competitor')
            return real_rename(parent, stage, leaf)

        with patch.object(native, 'rename_new', collide):
            self.denies('release_collision')
        self.assertEqual((self.release / 'owned').read_bytes(), b'competitor')
        self.denies('release_inventory_mismatch')

    def test_last_boundary_child_replacement_with_equal_bytes_is_not_acknowledged(self):
        native = winimage._io
        real_rename = native.rename_new

        def replace_child(*args):
            [stage] = self.root.iterdir()
            child = stage / 'app' / 'gc_profile.py'
            other = self.outside / 'former'
            child.rename(other)
            with open_fixture(child.parent, 0x00120081) as parent, native.private_file_sd(native.nt.current_user()) as sd:
                with native.open_leaf(parent, child.name, create_sd=sd, mode='stage') as replacement:
                    native.write(replacement, FILES['app/gc_profile.py'])
                    native.flush(replacement)
            return real_rename(*args)

        with patch.object(native, 'rename_new', replace_child):
            self.denies('release_tree_changed')
        published = self.release / 'app' / 'gc_profile.py'
        former = self.outside / 'former'
        self.assertNotEqual(published.stat().st_ino, former.stat().st_ino)
        self.assertEqual(published.read_bytes(), former.read_bytes())
        before = self.snapshot()
        with release_tree(self.root, self.verified, create=True) as reopened:
            self.assertFalse(reopened.created)
            self.assertEqual(reopened.member_path('app/gc_profile.py'), published)
        self.assertEqual(self.snapshot(), before)


if __name__ == '__main__':
    unittest.main()
