import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile.bundle import BundleFailure, BundlePin, verify_bundle
from tools import build_bundle


def sha(value):
    return hashlib.sha256(value).hexdigest()


class BundleBuildTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='gc-build-', dir=Path(__file__).resolve().parent)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / 'source'
        self.runtime = self.root / 'embed.zip'
        self.output = self.root / 'dist' / 'bundle.zip'
        self.output.parent.mkdir()
        for name in build_bundle.APP_FILES:
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f'SOURCE {name}\n'.encode('ascii'))
        (self.source / 'gcprofile' / 'not_a_release_member.py').write_bytes(b'PRIVATE FIXTURE')
        self.runtime_members = {name: f'CPYTHON {name}\r\n'.encode('ascii') for name in build_bundle.RUNTIME_FILES}
        self.runtime_members['python315._pth'] = build_bundle.RUNTIME_PTH
        self.pin = self.write_embed(self.runtime_members)

    def write_embed(self, members):
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            for name, value in members.items():
                archive.writestr(name, value)
        raw = out.getvalue()
        self.runtime.write_bytes(raw)
        return sha(raw)

    def publish(self, pin):
        with patch.object(build_bundle, 'RUNTIME_SHA256', pin):
            return build_bundle.publish_bundle(self.source, self.runtime, self.output)

    def test_build_is_deterministic_exact_and_noop_on_identical_repeat(self):
        digest, created = self.publish(self.pin)
        self.assertTrue(created)
        raw = self.output.read_bytes()
        first = self.output.stat()
        self.assertEqual(digest, sha(raw))
        self.assertEqual(self.publish(self.pin), (digest, False))
        later = self.output.stat()
        self.assertEqual((first.st_mtime_ns, first.st_ino), (later.st_mtime_ns, later.st_ino))
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
        verified = verify_bundle(self.output, BundlePin(digest, 'windows-amd64', '3.15.2'))
        self.assertEqual(set(verified.paths), {f'app/{name}' for name in build_bundle.APP_FILES}
                         | {f'tools/python/3.15.2/windows-amd64/{name}' for name in self.runtime_members})
        for name, content in self.runtime_members.items():
            self.assertEqual(verified.file_bytes(f'tools/python/3.15.2/windows-amd64/{name}'), content)
        self.assertNotIn(b'PRIVATE FIXTURE', raw)

    def test_refuses_wrong_digest_before_opening_archive(self):
        with patch.object(build_bundle.zipfile, 'ZipFile', side_effect=AssertionError('Opened unpinned ZIP')):
            with self.assertRaises(BundleFailure) as failure:
                self.publish('9' * 64)
        self.assertEqual(failure.exception.code, 'bundle_pin_mismatch')
        self.assertFalse(self.output.exists())

    def test_refuses_even_if_wrong_inventory_or_pth_is_pinned(self):
        for members in (self.runtime_members | {'extra.dll': b'x'},
                        {name: value for name, value in self.runtime_members.items() if name != 'libssl-3.dll'},
                        self.runtime_members | {'python315._pth': b'import site\n'}):
            with self.subTest(keys=sorted(members)), self.assertRaises(BundleFailure):
                self.publish(self.write_embed(members))
            self.assertFalse(self.output.exists())

    def test_refuses_unrelated_existing_output_without_replacing(self):
        self.output.write_bytes(b'retained canary')
        before = self.output.stat()
        with self.assertRaises(BundleFailure) as failure:
            self.publish(self.pin)
        self.assertEqual(failure.exception.code, 'bundle_output_conflict')
        self.assertEqual(self.output.read_bytes(), b'retained canary')
        self.assertEqual(self.output.stat().st_ino, before.st_ino)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_no_replace_even_if_another_writer_wins_at_rename(self):
        native_rename = Path.rename

        def competitor(stage, destination):
            self.assertEqual(destination, self.output)
            with destination.open('xb') as stream:
                stream.write(b'competing writer canary')
            return native_rename(stage, destination)

        with patch.object(Path, 'rename', competitor):
            with self.assertRaises(BundleFailure) as failure:
                self.publish(self.pin)
        self.assertEqual(failure.exception.code, 'bundle_output_conflict')
        self.assertEqual(self.output.read_bytes(), b'competing writer canary')
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_different_source_generates_different_bytes_at_another_output(self):
        before, created = self.publish(self.pin)
        self.assertTrue(created)
        self.output = self.output.with_name('another.zip')
        with patch.object(build_bundle, 'RUNTIME_SHA256', self.pin):
            same, created = build_bundle.publish_bundle(self.source, self.runtime, self.output)
        self.assertTrue(created)
        self.assertEqual(before, same)
        self.assertEqual(self.output.read_bytes(), self.output.with_name('bundle.zip').read_bytes())
        (self.source / 'gc_profile.py').write_bytes(b'NEW SOURCE')
        self.output = self.output.with_name('changed.zip')
        changed, created = self.publish(self.pin)
        self.assertTrue(created)
        self.assertNotEqual(changed, same)

    def test_missing_source_cannot_publish_partial_archive(self):
        (self.source / 'gc_profile.py').unlink()
        with self.assertRaises(BundleFailure):
            self.publish(self.pin)
        self.assertEqual(list(self.output.parent.iterdir()), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
