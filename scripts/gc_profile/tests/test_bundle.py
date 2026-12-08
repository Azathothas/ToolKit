import hashlib
import io
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile import bundle


PLATFORM = 'windows-amd64'
PYTHON_PIN = '3.13.15'
RUNTIME = f'tools/python/{PYTHON_PIN}/{PLATFORM}'
FILES = {'app/gc_profile.py': b'fixture source', 'app/gc_profile.ps1': b'fixture launcher',
         'app/gcprofile/__init__.py': b'', f'{RUNTIME}/python.exe': b'fixture executable'}


def digest(value):
    return hashlib.sha256(value).hexdigest()


def manifest(files):
    return {'schema_version': 1, 'platform': PLATFORM, 'python_pin': PYTHON_PIN,
            'artifacts': [{'path': path, 'bytes': len(data), 'sha256': digest(data)} for path, data in files.items()]}


def archive(files=FILES, *, document=None, extras=()):
    out = io.BytesIO()
    if document is None:
        document = manifest(files)
    raw = document if type(document) is bytes else json.dumps(document, separators=(',', ':')).encode('utf-8')
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr('bundle.json', raw)
        for path, data in [*files.items(), *extras]:
            member = zipfile.ZipInfo(path, (2000, 1, 1, 0, 0, 0)) if type(path) is str else path
            member.compress_type = zipfile.ZIP_DEFLATED
            zipped.writestr(member, data)
    return out.getvalue()


class BundleValidation(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='gc-bundle-', dir=Path(__file__).resolve().parent)
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / 'fixture bundle.zip'

    def verify(self, raw, *, archive_sha256=None, python_pin=PYTHON_PIN, platform=PLATFORM):
        self.source.write_bytes(raw)
        pin = bundle.BundlePin(archive_sha256 or digest(raw), platform, python_pin)
        return bundle.verify_bundle(self.source, pin)

    def refuses(self, raw, code, **overrides):
        with self.assertRaises(bundle.BundleFailure) as error:
            self.verify(raw, **overrides)
        self.assertEqual(error.exception.code, code)
        self.assertNotIn(str(self.source), str(error.exception))

    def test_accepts_only_verified_snapshot_bytes_without_writing_or_executing(self):
        original = archive()
        verified = self.verify(original)
        initial_file_stat = self.source.stat()
        verified_again = bundle.verify_bundle(self.source, bundle.BundlePin(digest(original), PLATFORM, PYTHON_PIN))
        self.assertEqual((verified.archive_sha256, verified.platform, verified.python_pin),
                         (digest(original), PLATFORM, PYTHON_PIN))
        self.assertEqual(verified, verified_again)
        self.assertEqual(verified.paths, tuple(sorted(FILES)))
        self.assertEqual(verified.interpreter, f'{RUNTIME}/python.exe')
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual((self.source.stat().st_ino, self.source.stat().st_mtime_ns),
                         (initial_file_stat.st_ino, initial_file_stat.st_mtime_ns))
        self.assertEqual(list(self.source.parent.iterdir()), [self.source])
        self.source.write_bytes(archive(FILES | {'app/gc_profile.py': b'substituted'}))
        self.assertEqual(verified.file_bytes('app/gc_profile.py'), b'fixture source')
        self.assertNotIn('fixture executable', repr(verified))
        with self.assertRaises(KeyError):
            verified.file_bytes('APP/gc_profile.py')

    def test_out_of_band_archive_pin_is_checked_before_parsing(self):
        trusted = archive()
        with patch.object(bundle.zipfile, 'ZipFile', side_effect=AssertionError('Unapproved bytes were parsed')):
            self.refuses(b'this is not the pinned archive', 'bundle_pin_mismatch', archive_sha256=digest(trusted))
        with self.assertRaises(ValueError):
            bundle.BundlePin('1' * 63, PLATFORM, PYTHON_PIN)
        self.refuses(trusted, 'bundle_manifest_invalid', python_pin='3.13.16')

    def test_a_bare_digest_pin_reads_the_python_pin_from_the_authenticated_manifest(self):
        original = archive()
        self.source.write_bytes(original)
        verified = bundle.verify_pinned(self.source, digest(original))
        self.assertEqual((verified.archive_sha256, verified.python_pin, verified.interpreter),
                         (digest(original), PYTHON_PIN, f'{RUNTIME}/python.exe'))
        self.assertEqual(verified.paths, tuple(sorted(FILES)))
        self.source.write_bytes(archive())
        with self.assertRaises(bundle.BundleFailure) as error:
            bundle.verify_pinned(self.source, 'b' * 64)
        self.assertEqual(error.exception.code, 'bundle_pin_mismatch')
        for digest_value in ('B' * 64, 'b' * 63, '', None):
            with self.subTest(digest=digest_value):
                with self.assertRaises(bundle.BundleFailure) as malformed:
                    bundle.verify_pinned(self.source, digest_value)
                self.assertEqual(malformed.exception.code, 'bundle_pin_mismatch')

    def test_a_bare_digest_pin_refuses_a_corrupt_archive_with_a_stable_code(self):
        for corrupt in (b'', b'not a zip file at all', archive()[:100]):
            with self.subTest(length=len(corrupt)):
                self.source.write_bytes(corrupt)
                with self.assertRaises(bundle.BundleFailure) as error:
                    bundle.verify_pinned(self.source, digest(corrupt))
                self.assertEqual(error.exception.code, 'bundle_inventory_invalid')
        document = archive(document=manifest(FILES) | {'python_pin': 'not-a-version'})
        self.source.write_bytes(document)
        with self.assertRaises(bundle.BundleFailure) as manifest_error:
            bundle.verify_pinned(self.source, digest(document))
        self.assertEqual(manifest_error.exception.code, 'bundle_manifest_invalid')

    def test_a_bare_digest_pin_refuses_an_authenticated_manifest_without_a_usable_python_pin(self):
        document = manifest(FILES)
        document['python_pin'] = '03.13'
        raw = archive(document=document)
        self.source.write_bytes(raw)
        with self.assertRaises(bundle.BundleFailure) as error:
            bundle.verify_pinned(self.source, digest(raw))
        self.assertEqual(error.exception.code, 'bundle_manifest_invalid')

    def test_member_digests_lengths_and_exact_inventory_must_all_match(self):
        original = manifest(FILES)
        self.refuses(archive(FILES | {'app/gc_profile.py': b'fixture sourcx'}, document=original),
                     'bundle_member_mismatch')
        self.refuses(archive(FILES | {'app/gc_profile.py': b'shorter'}, document=original),
                     'bundle_member_mismatch')
        self.refuses(archive(extras=[('app/undeclared.py', b'x')]), 'bundle_inventory_invalid')
        files = {path: data for path, data in FILES.items() if path != 'app/gc_profile.ps1'}
        self.refuses(archive(files), 'bundle_inventory_invalid')
        self.refuses(archive(files, document=original), 'bundle_inventory_invalid')
        self.refuses(archive(document=original | {'schema_version': True}), 'bundle_manifest_invalid')
        malformed = b'{"schema_version":1,' + json.dumps(original).encode('ascii')[1:]
        self.refuses(archive(document=malformed), 'bundle_manifest_invalid')

    def test_windows_path_hazards_and_archive_symlinks_fail_closed(self):
        cases = ['../outside', 'app/../../outside', 'app/../gc_profile.py', 'app//extra',
                 'app/./b', 'app/file.py:stream', 'app/Con.txt', 'app/Aux.bin', 'app/folder./file',
                 'app/folder /file', 'app/sub\\file.py', 'app/COM¹.txt', 'app/clock$/file',
                 'app/__pycache__/injected.pyc', 'app/.env', '/app/evil', 'C:/app/evil',
                 'tools/python/3.13.16/windows-amd64/python.exe']
        for path in cases:
            with self.subTest(path=path):
                self.refuses(archive(FILES | {path: b'x'}), 'bundle_manifest_invalid')
        symlink = zipfile.ZipInfo('app/gc_profile.py')
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        files = {path: data for path, data in FILES.items() if path != symlink.filename}
        self.refuses(archive(files, document=manifest(FILES), extras=[(symlink, FILES[symlink.filename])]),
                     'bundle_inventory_invalid')

    def test_case_insensitive_and_file_directory_collisions_are_refused(self):
        for additions in ({'app/GC_PROFILE.py': b'substitute'}, {'app/gcprofile': b'not a directory'},
                          {'app/GCProfile/hide.py': b'collision'}):
            with self.subTest(additions=tuple(additions)):
                self.refuses(archive(FILES | additions), 'bundle_manifest_invalid')

    def test_bounds_archive_and_uncompressed_artifact_bytes(self):
        data = archive()
        with patch.object(bundle, 'MAX_BUNDLE_BYTES', len(data) - 1):
            self.refuses(data, 'bundle_too_large')
        with patch.object(bundle, 'MAX_ARTIFACT_BYTES', 3):
            self.refuses(data, 'bundle_manifest_invalid')
        with patch.object(bundle, 'MAX_UNPACKED_BYTES', 17):
            self.refuses(data, 'bundle_manifest_invalid')

    def test_rejects_source_directory_and_relative_source(self):
        data = archive()
        pin = bundle.BundlePin(digest(data), PLATFORM, PYTHON_PIN)
        for source in (Path('relative-fixture.zip'), self.source.parent):
            with self.subTest(source=source.name), self.assertRaises(bundle.BundleFailure) as error:
                bundle.verify_bundle(source, pin)
            self.assertEqual(error.exception.code, 'bundle_source_invalid')


if __name__ == '__main__':
    unittest.main(verbosity=2)
