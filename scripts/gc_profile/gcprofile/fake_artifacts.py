"""Bounded fake artifact transfer. Local fixture only; not a live transport."""

from dataclasses import dataclass
import hashlib
import re
from uuid import UUID


MAX_ARTIFACT_BYTES = 1 << 20
MAX_LOG_BYTES = 1 << 18
MAX_ARTIFACTS = 64
MAX_REMOTE_COMPONENTS = 16
_REMOTE_COMPONENT = re.compile(r'[A-Za-z0-9._-]{1,64}', re.ASCII)
_RESERVED = re.compile(r'(?i)CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]')
_SHA256 = re.compile(r'[0-9a-f]{64}', re.ASCII)


class ArtifactRefusal(Exception):
    """A stable reason code. Never carries a path, digest or caller payload."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class StoredArtifact:
    remote: str
    run_id: str
    sha256: str
    size: int


def _uuid4(value, reason):
    if type(value) is not str or len(value) != 36:
        raise ArtifactRefusal(reason)
    try:
        parsed = UUID(value)
    except ValueError:
        raise ArtifactRefusal(reason) from None
    if parsed.version != 4 or str(parsed) != value:
        raise ArtifactRefusal(reason)
    return value


def remote_path(value):
    """Return a canonical relative artifact path or refuse it.

    This is client-side lexical validation for the fixture. It does not prove
    that any remote service confines the same name to the same location.
    """
    if type(value) is not str or not 0 < len(value) <= 1024 or '\\' in value:
        raise ArtifactRefusal('invalid_remote_path')
    parts = value.split('/')
    if not 1 <= len(parts) <= MAX_REMOTE_COMPONENTS:
        raise ArtifactRefusal('invalid_remote_path')
    for part in parts:
        stem = part.split('.', 1)[0]
        if (part in ('.', '..') or _REMOTE_COMPONENT.fullmatch(part) is None
                or part.endswith(('.', ' ')) or _RESERVED.fullmatch(stem)):
            raise ArtifactRefusal('invalid_remote_path')
    return '/'.join(parts)


class FakeArtifacts:
    """Per-lifetime, per-run artifact namespace with exclusive publication.

    An artifact is visible only under the exact lifetime and run that wrote it.
    A new lifetime starts empty, so a recycled label cannot read the previous
    incarnation's data. Nothing here models provider-side confinement.
    """

    def __init__(self, lifetimes, *, confinement_enforced=True):
        self._lifetimes = frozenset(lifetimes)
        self._items = {}
        self.confinement_enforced = confinement_enforced is True

    def _lifetime(self, lifetime_id):
        _uuid4(lifetime_id, 'invalid_lifetime_id')
        if lifetime_id not in self._lifetimes:
            raise ArtifactRefusal('unknown_lifetime')

    def put(self, *, lifetime_id, run_id, remote, data, overwrite=False):
        if not self.confinement_enforced:
            raise ArtifactRefusal('confinement_unverified')
        self._lifetime(lifetime_id)
        _uuid4(run_id, 'invalid_run_id')
        remote = remote_path(remote)
        if type(data) is not bytes or not 0 < len(data) <= MAX_ARTIFACT_BYTES:
            raise ArtifactRefusal('artifact_size')
        key = (lifetime_id, run_id, remote)
        existed = key in self._items
        if existed and overwrite is not True:
            raise ArtifactRefusal('artifact_exists')
        if not existed and len(self._items) >= MAX_ARTIFACTS:
            raise ArtifactRefusal('artifact_limit')
        self._items[key] = (data, hashlib.sha256(data).hexdigest())
        return {'remote': remote, 'run_id': run_id, 'size': len(data),
                'sha256': self._items[key][1], 'replaced': existed}

    def get(self, *, lifetime_id, run_id, remote):
        self._lifetime(lifetime_id)
        _uuid4(run_id, 'invalid_run_id')
        remote = remote_path(remote)
        stored = self._items.get((lifetime_id, run_id, remote))
        if stored is None:
            raise ArtifactRefusal('artifact_missing')
        data, sha256 = stored
        if hashlib.sha256(data).hexdigest() != sha256 or _SHA256.fullmatch(sha256) is None:
            raise ArtifactRefusal('artifact_digest_mismatch')
        return {'remote': remote, 'run_id': run_id, 'size': len(data), 'sha256': sha256, 'data': data}

    def log(self, *, lifetime_id, run_id, acknowledge_work_data=False):
        self._lifetime(lifetime_id)
        _uuid4(run_id, 'invalid_run_id')
        if acknowledge_work_data is not True:
            raise ArtifactRefusal('work_data_not_acknowledged')
        entries = [(remote, stored) for (lifetime, run, remote), stored in sorted(self._items.items())
                   if (lifetime, run) == (lifetime_id, run_id)]
        total = sum(len(data) for _, (data, _) in entries)
        if total > MAX_LOG_BYTES:
            raise ArtifactRefusal('log_size')
        return {'lifetime_id': lifetime_id, 'run_id': run_id, 'entries': [remote for remote, _ in entries],
                'bytes': total}

    def listing(self, lifetime_id):
        """Private reconciliation view; never part of a published report."""
        self._lifetime(lifetime_id)
        return tuple(StoredArtifact(remote, run, digest, len(data))
                     for (lifetime, run, remote), (data, digest) in sorted(self._items.items())
                     if lifetime == lifetime_id)
