import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import zipfile

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile import bundle
from gcprofile.metadata import local_path


PLATFORM = 'windows-amd64'
PYTHON_PIN = '3.15.2'
RUNTIME_URL = 'https://www.python.org/ftp/python/3.15.2/python-3.15.2-embed-amd64.zip'
RUNTIME_SHA256 = 'd012f3aa29cf07436dae8aea1fec0fd195c2612a0b059b1f915ae0afb9ad1f62'
RUNTIME_PTH = b'python315.zip\r\n.\r\n\r\n# Uncomment to run site.main() automatically\r\n#import site\r\n'
RUNTIME_FILES = (
    'LICENSE.txt', '_asyncio.pyd', '_bz2.pyd', '_ctypes.pyd', '_decimal.pyd', '_elementtree.pyd',
    '_hashlib.pyd', '_lzma.pyd', '_multiprocessing.pyd', '_overlapped.pyd', '_queue.pyd',
    '_remote_debugging.pyd', '_socket.pyd', '_sqlite3.pyd', '_ssl.pyd', '_uuid.pyd', '_wmi.pyd',
    '_zoneinfo.pyd', '_zstd.pyd', 'build-details.json', 'libcrypto-3.dll', 'libffi-8.dll',
    'libssl-3.dll', 'libtommath.dll', 'pyexpat.pyd', 'python.cat', 'python.exe', 'python3.dll',
    'python315._pth', 'python315.dll', 'python315.zip', 'python3t.dll', 'pythonw.exe', 'select.pyd',
    'sqlite3.dll', 'unicodedata.pyd', 'vcruntime140.dll', 'vcruntime140_1.dll', 'winsound.pyd',
)
APP_FILES = (
    'gc_profile.ps1', 'gc_profile.py', 'gcprofile/__init__.py', 'gcprofile/_dpapi_native.py',
    'gcprofile/_oidc_cng.py', 'gcprofile/_winimage_native.py', 'gcprofile/_winlaunch_native.py',
    'gcprofile/_winstate_native.py',
    'gcprofile/bundle.py', 'gcprofile/cli.py',
    'gcprofile/consumer.py', 'gcprofile/credential_state.py', 'gcprofile/credentials.py',
    'gcprofile/envelopes.py', 'gcprofile/fake_artifacts.py',
    'gcprofile/fake_jobs.py', 'gcprofile/fake_provider.py',
    'gcprofile/jsonio.py', 'gcprofile/journal.py', 'gcprofile/lifecycle.py',
    'gcprofile/measure_clock.py', 'gcprofile/measure_summary.py', 'gcprofile/measure_workload.py',
    'gcprofile/metadata.py', 'gcprofile/metering.py',
    'gcprofile/oauth_loopback.py', 'gcprofile/oauth_wire.py', 'gcprofile/oidc.py',
    'gcprofile/profile_worker.py', 'gcprofile/profiles.py', 'gcprofile/refresh.py', 'gcprofile/rest_reads.py',
    'gcprofile/rest_tls.py', 'gcprofile/setup.py', 'gcprofile/usage.py', 'gcprofile/winimage.py',
    'gcprofile/wininstall.py', 'gcprofile/winlayout.py', 'gcprofile/winlaunch.py', 'gcprofile/winstate.py',
)


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _runtime_files(runtime_source):
    raw = bundle._read_source(runtime_source)
    if not secrets.compare_digest(_sha(raw), RUNTIME_SHA256):
        raise bundle.BundleFailure('bundle_pin_mismatch')
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except (zipfile.BadZipFile, OSError, ValueError):
        raise bundle.BundleFailure('bundle_inventory_invalid') from None
    with archive:
        members = bundle._inventory(archive)
        if members.keys() != set(RUNTIME_FILES):
            raise bundle.BundleFailure('bundle_inventory_invalid')
        if sum(item.file_size for item in members.values()) > bundle.MAX_BUNDLE_BYTES:
            raise bundle.BundleFailure('bundle_too_large')
        files = {name: bundle._read_member(archive, member, bundle.MAX_ARTIFACT_BYTES)
                 for name, member in members.items()}
    if files['python315._pth'] != RUNTIME_PTH:
        raise bundle.BundleFailure('bundle_inventory_invalid')
    return files


def _stored(archive, name, payload):
    item = zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0))
    item.create_system = 3
    item.external_attr = (stat.S_IFREG | 0o644) << 16
    archive.writestr(item, payload)


def _archive(source_root, runtime_source):
    try:
        source_root = local_path(os.fspath(source_root))
        if not source_root.is_absolute():
            raise ValueError
    except (TypeError, ValueError):
        raise bundle.BundleFailure('bundle_source_invalid') from None
    prefix = f'tools/python/{PYTHON_PIN}/{PLATFORM}'
    files = {f'{prefix}/{name}': value for name, value in _runtime_files(runtime_source).items()}
    total = sum(len(value) for value in files.values())
    for name in APP_FILES:
        payload = bundle._read_source(source_root / name)
        total += len(payload)
        if total > bundle.MAX_BUNDLE_BYTES:
            raise bundle.BundleFailure('bundle_too_large')
        files[f'app/{name}'] = payload
    inventory = [{'path': name, 'bytes': len(files[name]), 'sha256': _sha(files[name])} for name in sorted(files)]
    manifest = {'schema_version': 1, 'platform': PLATFORM, 'python_pin': PYTHON_PIN, 'artifacts': inventory}
    canonical = (json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', allowZip64=False) as archive:
        _stored(archive, 'bundle.json', canonical)
        for item in inventory:
            _stored(archive, item['path'], files[item['path']])
    raw = output.getvalue()
    if len(raw) > bundle.MAX_BUNDLE_BYTES:
        raise bundle.BundleFailure('bundle_too_large')
    return raw


def _already_published(output, raw):
    try:
        output.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise bundle.BundleFailure('bundle_output_conflict') from None
    try:
        existing = bundle._read_source(output)
    except bundle.BundleFailure:
        raise bundle.BundleFailure('bundle_output_conflict') from None
    if existing != raw:
        raise bundle.BundleFailure('bundle_output_conflict')
    return True


def publish_bundle(source_root, runtime_source, output):
    """Build inside a trusted Windows checkout. This is not the product installer."""
    try:
        output = local_path(os.fspath(output))
        if os.name != 'nt' or not output.is_absolute() or not output.parent.is_dir():
            raise ValueError
    except (OSError, TypeError, ValueError):
        raise bundle.BundleFailure('bundle_output_invalid') from None
    raw = _archive(source_root, runtime_source)
    digest = _sha(raw)
    if _already_published(output, raw):
        return digest, False
    try:
        with tempfile.TemporaryDirectory(dir=output.parent, prefix='gc-build-stage-') as directory:
            stage = Path(directory) / 'bundle.zip'
            with stage.open('xb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            bundle.verify_bundle(stage, bundle.BundlePin(digest, PLATFORM, PYTHON_PIN))
            try:
                stage.rename(output)
            except FileExistsError:
                if _already_published(output, raw):
                    return digest, False
                raise
    except OSError:
        raise bundle.BundleFailure('bundle_output_invalid') from None
    return digest, True


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description='Build a Windows release artifact offline.')
    parser.add_argument('--runtime', required=True, type=Path, help='Explicit absolute path to the pinned CPython ZIP.')
    parser.add_argument('--out', required=True, type=Path, help='Explicit absolute output in a trusted directory.')
    arguments = parser.parse_args(argv)
    try:
        digest, created = publish_bundle(Path(__file__).resolve().parents[1], arguments.runtime, arguments.out)
    except bundle.BundleFailure as failure:
        print(f'{failure.code}: {failure}', file=sys.stderr)
        return 1
    print(json.dumps({'archive_sha256': digest, 'created': created, 'platform': PLATFORM, 'python_pin': PYTHON_PIN},
                     sort_keys=True, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
