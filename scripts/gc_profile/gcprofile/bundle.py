from dataclasses import dataclass, field
import hashlib
import io
import os
from pathlib import Path
import re
import secrets
import stat
import zipfile
import zlib

from .jsonio import decode_object
from .metadata import RESERVED, local_path


MAX_BUNDLE_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 96 * 1024 * 1024
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
_MAX_MANIFEST_BYTES = 262_144
_MAX_ARTIFACTS = 512
_PLATFORM = 'windows-amd64'
_MANIFEST = 'bundle.json'
_SHA256 = re.compile(r'[0-9a-f]{64}', re.ASCII)
_VERSION = re.compile(r'[1-9][0-9]{0,2}\.(?:0|[1-9][0-9]{0,2})\.(?:0|[1-9][0-9]{0,2})', re.ASCII)
_LEAF = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}', re.ASCII)
_REPARSE_POINT = stat.FILE_ATTRIBUTE_REPARSE_POINT
_ZIP_ALLOWED_FLAGS = (1 << 3) | (1 << 11)
_MESSAGES = {
    'bundle_source_invalid': 'Expected an explicit absolute bundle file on a local path.',
    'bundle_too_large': 'The offline bundle exceeds the archive size limit.',
    'bundle_pin_mismatch': 'The offline bundle does not match the approved archive digest.',
    'bundle_inventory_invalid': 'The archive inventory does not match the supported bundle.',
    'bundle_manifest_invalid': 'The bundle manifest does not match the approved platform or format.',
    'bundle_member_mismatch': 'An archive member did not match its declared length or digest.',
    'bundle_output_conflict': 'The release archive destination already exists with different or unreadable content.',
    'bundle_output_invalid': 'Expected a writable Windows release archive path with an existing parent directory.',
}


class BundleFailure(Exception):
    def __init__(self, code):
        super().__init__(_MESSAGES[code])
        self.code = code


@dataclass(frozen=True)
class BundlePin:
    archive_sha256: str
    platform: str
    python_pin: str

    def __post_init__(self):
        if not _hash(self.archive_sha256) or self.platform != _PLATFORM or not _version(self.python_pin):
            raise ValueError('Expected an approved Windows AMD64 bundle pin.')

    @property
    def interpreter(self):
        return self._tools_prefix + 'python.exe'

    @property
    def _tools_prefix(self):
        return f'tools/python/{self.python_pin}/{self.platform}/'


@dataclass(frozen=True)
class VerifiedBundle:
    pin: BundlePin
    manifest_sha256: str
    _artifacts: tuple[tuple[str, bytes], ...] = field(repr=False)

    @property
    def archive_sha256(self):
        return self.pin.archive_sha256

    @property
    def platform(self):
        return self.pin.platform

    @property
    def python_pin(self):
        return self.pin.python_pin

    @property
    def paths(self):
        return tuple(path for path, _ in self._artifacts)

    @property
    def interpreter(self):
        return self.pin.interpreter

    def file_bytes(self, path):
        for member, data in self._artifacts:
            if member == path:
                return data
        raise KeyError(path)


def _hash(value):
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _version(value):
    return type(value) is str and _VERSION.fullmatch(value) is not None


def _regular(details):
    return stat.S_ISREG(details.st_mode) and not getattr(details, 'st_file_attributes', 0) & _REPARSE_POINT


def _read_source(source):
    try:
        source = local_path(os.fspath(source))
        if not source.is_absolute():
            raise ValueError
        original = source.lstat()
        if not _regular(original):
            raise ValueError
        if original.st_size > MAX_BUNDLE_BYTES:
            raise BundleFailure('bundle_too_large')
        with source.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            if not _regular(opened) or not os.path.samestat(original, opened):
                raise ValueError
            if opened.st_size > MAX_BUNDLE_BYTES:
                raise BundleFailure('bundle_too_large')
            raw = stream.read(MAX_BUNDLE_BYTES + 1)
    except (OSError, ValueError, TypeError):
        raise BundleFailure('bundle_source_invalid') from None
    if len(raw) > MAX_BUNDLE_BYTES:
        raise BundleFailure('bundle_too_large')
    return raw


def _path(value, pin):
    if type(value) is not str or len(value) > 240 or not value.startswith(('app/', pin._tools_prefix)):
        raise ValueError
    parts = value.split('/')
    if len(parts) > 12:
        raise ValueError
    for leaf in parts:
        if (not _LEAF.fullmatch(leaf) or leaf.endswith('.') or leaf.split('.', 1)[0].lower() in RESERVED
                or leaf.lower() == '__pycache__'):
            raise ValueError
    return parts


def _read_manifest(raw, pin):
    try:
        manifest = decode_object(raw, _MAX_MANIFEST_BYTES)
        if (manifest.keys() != {'schema_version', 'platform', 'python_pin', 'artifacts'}
                or type(manifest['schema_version']) is not int or manifest['schema_version'] != 1
                or manifest['platform'] != pin.platform or manifest['python_pin'] != pin.python_pin
                or type(manifest['artifacts']) is not list or not 1 <= len(manifest['artifacts']) <= _MAX_ARTIFACTS):
            raise ValueError
        files = {}
        spellings = {}
        directories = set()
        total = 0
        for record in manifest['artifacts']:
            if type(record) is not dict or record.keys() != {'path', 'bytes', 'sha256'}:
                raise ValueError
            path, size, digest = record['path'], record['bytes'], record['sha256']
            parts = _path(path, pin)
            if path in files or type(size) is not int or not 0 <= size <= MAX_ARTIFACT_BYTES or not _hash(digest):
                raise ValueError
            total += size
            if total > MAX_UNPACKED_BYTES:
                raise ValueError
            for depth in range(1, len(parts) + 1):
                ancestor = '/'.join(parts[:depth])
                if spellings.setdefault(ancestor.lower(), ancestor) != ancestor:
                    raise ValueError
                if depth < len(parts):
                    directories.add(ancestor)
            files[path] = (size, digest)
        if files.keys() & directories:
            raise ValueError
        return files
    except ValueError:
        raise BundleFailure('bundle_manifest_invalid') from None


def _inventory(archive):
    members = archive.infolist()
    if not 1 <= len(members) <= _MAX_ARTIFACTS + 1:
        raise BundleFailure('bundle_inventory_invalid')
    by_name = {}
    for member in members:
        mode = member.external_attr >> 16
        dos_flags = member.external_attr & 0xffff
        if (member.orig_filename != member.filename or member.filename in by_name or member.is_dir()
                or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or dos_flags & (0x10 | _REPARSE_POINT)
                or member.flag_bits & ~_ZIP_ALLOWED_FLAGS
                or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise BundleFailure('bundle_inventory_invalid')
        by_name[member.filename] = member
    return by_name


def _read_member(archive, member, limit):
    if not 0 <= member.file_size <= limit:
        raise BundleFailure('bundle_member_mismatch')
    try:
        with archive.open(member) as payload:
            data = payload.read(limit + 1)
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, ValueError, zlib.error):
        raise BundleFailure('bundle_member_mismatch') from None
    if len(data) != member.file_size:
        raise BundleFailure('bundle_member_mismatch')
    return data


def verify_bundle(source: Path, pin: BundlePin) -> VerifiedBundle:
    """Read bytes only. The caller supplies a pin from an independent trusted distribution channel."""
    if type(pin) is not BundlePin:
        raise ValueError('Expected an approved bundle pin.')
    return _verify(_read_source(source), pin)


def verify_pinned(source: Path, archive_sha256: str) -> VerifiedBundle:
    """Authenticate one archive against a bare digest, then verify it.

    The Python pin is read from the manifest only after the digest matches, so
    the digest from the distribution channel authenticates that pin too. This
    reads the source once, which keeps the digest check and the member checks on
    the same bytes instead of two opens of a replaceable path.
    """
    if type(archive_sha256) is not str or _SHA256.fullmatch(archive_sha256) is None:
        raise BundleFailure('bundle_pin_mismatch')
    raw = _read_source(source)
    if not secrets.compare_digest(hashlib.sha256(raw).hexdigest(), archive_sha256):
        raise BundleFailure('bundle_pin_mismatch')
    return _verify(raw, BundlePin(archive_sha256, _PLATFORM, _declared_python_pin(raw)))


def _declared_python_pin(raw):
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zipped:
            members = _inventory(zipped)
            if _MANIFEST not in members:
                raise BundleFailure('bundle_inventory_invalid')
            document = decode_object(_read_member(zipped, members[_MANIFEST], _MAX_MANIFEST_BYTES),
                                     _MAX_MANIFEST_BYTES)
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError):
        raise BundleFailure('bundle_inventory_invalid') from None
    try:
        value = document['python_pin']
        if not _version(value):
            raise ValueError
        return value
    except (ValueError, KeyError, TypeError):
        raise BundleFailure('bundle_manifest_invalid') from None


def _verify(raw, pin):
    if not secrets.compare_digest(hashlib.sha256(raw).hexdigest(), pin.archive_sha256):
        raise BundleFailure('bundle_pin_mismatch')
    try:
        zipped = zipfile.ZipFile(io.BytesIO(raw))
    except (zipfile.BadZipFile, OSError, ValueError):
        raise BundleFailure('bundle_inventory_invalid') from None
    with zipped:
        by_name = _inventory(zipped)
        if _MANIFEST not in by_name:
            raise BundleFailure('bundle_inventory_invalid')
        manifest = _read_member(zipped, by_name.pop(_MANIFEST), _MAX_MANIFEST_BYTES)
        declarations = _read_manifest(manifest, pin)
        required = {'app/gc_profile.ps1', 'app/gc_profile.py', 'app/gcprofile/__init__.py', pin.interpreter}
        if declarations.keys() != by_name.keys() or not required <= declarations.keys():
            raise BundleFailure('bundle_inventory_invalid')
        artifacts = []
        for path, (size, digest) in sorted(declarations.items()):
            member = by_name[path]
            if member.file_size != size:
                raise BundleFailure('bundle_member_mismatch')
            data = _read_member(zipped, member, size)
            if not secrets.compare_digest(hashlib.sha256(data).hexdigest(), digest):
                raise BundleFailure('bundle_member_mismatch')
            artifacts.append((path, data))
    return VerifiedBundle(pin, hashlib.sha256(manifest).hexdigest(), tuple(artifacts))
