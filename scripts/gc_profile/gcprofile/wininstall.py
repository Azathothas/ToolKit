"""Fixed-slot NTFS release publication proof. Does not authorize setup or process launch."""

from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import bundle, winimage, winstate
from .winstate import StateIsolationError


_RELEASE = 'release'
_STAGE = '.gc-release-stage'
RELEASE_STAGE = _STAGE
_RECEIPT = 'release.id'


def _inventory(verified):
    try:
        if (type(verified) is not bundle.VerifiedBundle or type(verified.pin) is not bundle.BundlePin
                or not bundle._hash(verified.manifest_sha256)):
            raise ValueError
        pin = verified.pin
        paths = verified.paths
        if not 1 <= len(paths) <= bundle._MAX_ARTIFACTS:
            raise ValueError
        children = {(): {_RECEIPT}}
        files = {(_RECEIPT,): f'GCPF-RELEASE-1\n{pin.archive_sha256}\n{verified.manifest_sha256}\n'.encode('ascii')}
        spellings = {}
        total = 0
        for path in paths:
            parts = tuple(bundle._path(path, pin))
            data = verified.file_bytes(path)
            if parts in files or type(data) is not bytes or len(data) > bundle.MAX_ARTIFACT_BYTES:
                raise ValueError
            total += len(data)
            if total > bundle.MAX_UNPACKED_BYTES:
                raise ValueError
            for index, leaf in enumerate(parts):
                parent = parts[:index]
                prefix = parts[:index + 1]
                folded = '/'.join(prefix).lower()
                if spellings.setdefault(folded, prefix) != prefix:
                    raise ValueError
                children.setdefault(parent, set()).add(leaf)
            files[parts] = data
        required = ('app/gc_profile.ps1', 'app/gc_profile.py', 'app/gcprofile/__init__.py', pin.interpreter)
        if files.keys() & children.keys() or any(tuple(name.split('/')) not in files for name in required):
            raise ValueError
        return children, files
    except (ValueError, TypeError, KeyError):
        raise StateIsolationError('release_inventory_invalid') from None


class _Scope:
    def __init__(self, root, name, user, volume, children, files):
        self.root = root
        self.name = name
        self.user = user
        self.volume = volume
        self.children = children
        self.files = files
        self.root_id = self.check(root, name, directory=True)

    def check(self, handle, path, *, directory, streams=False):
        info = winimage._canonical(handle, path, self.user, volume=self.volume, directory=directory)
        if streams and not winimage._io.unnamed_data_only(handle, directory=directory):
            raise StateIsolationError('release_stream_unexpected')
        return winimage._identity(info)

    def check_root(self):
        if self.check(self.root, self.name, directory=True) != self.root_id:
            raise StateIsolationError('release_tree_changed')

    def open_release(self, stack):
        io = winimage._io
        try:
            return stack.enter_context(io.open_leaf(self.root, _RELEASE, directory=True))
        except io.nt.NativeError as error:
            if error.code not in winimage._MISSING:
                raise
            return None

    def _new_directory(self, stack, parent, leaf, *, stage=False):
        io = winimage._io
        with io.nt.private_directory_sd(self.user) as sd:
            return stack.enter_context(io.open_leaf(parent, leaf, directory=True, create_sd=sd,
                                                     mode='directory_stage' if stage else 'read'))

    def _verify_names(self, directory, parts):
        expected = self.children[parts]
        try:
            observed = winimage._io.entries(directory, len(expected))
        except OverflowError:
            raise StateIsolationError('release_inventory_mismatch') from None
        if observed != expected:
            raise StateIsolationError('release_inventory_mismatch')

    def _write(self, parent, leaf, path, data):
        io = winimage._io
        with io.private_file_sd(self.user) as sd, io.open_leaf(parent, leaf, mode='stage', create_sd=sd) as file:
            identity = self.check(file, path, directory=False, streams=True)
            if data:
                io.write(file, data)
            io.flush(file)
            return identity

    def _populate(self, directory, name, parts, created):
        for leaf in sorted(self.children[parts]):
            child = (*parts, leaf)
            path = name + '\\' + leaf
            if child in self.children:
                with ExitStack() as stack:
                    handle = self._new_directory(stack, directory, leaf)
                    created[child] = self.check(handle, path, directory=True, streams=True)
                    self._populate(handle, path, child, created)
            else:
                created[child] = self._write(directory, leaf, path, self.files[child])

    def _read_tree(self, stack, directory, name, parts, checks, expected_ids):
        io = winimage._io
        self._record(directory, name, parts, True, checks, expected_ids)
        self._verify_names(directory, parts)
        for leaf in sorted(self.children[parts]):
            child = (*parts, leaf)
            path = name + '\\' + leaf
            is_dir = child in self.children
            try:
                handle = stack.enter_context(io.open_leaf(directory, leaf, directory=is_dir))
            except io.nt.NativeError as error:
                if error.code in winimage._MISSING:
                    raise StateIsolationError('release_inventory_mismatch') from None
                raise
            if is_dir:
                self._read_tree(stack, handle, path, child, checks, expected_ids)
                continue
            self._record(handle, path, child, False, checks, expected_ids)
            data = self.files[child]
            if winimage._size(io.nt.information(handle)) != len(data) or data and io.read(handle, len(data)) != data:
                raise StateIsolationError('release_member_mismatch')
        self._verify_names(directory, parts)

    def _record(self, handle, name, parts, directory, checks, expected_ids):
        identity = self.check(handle, name, directory=directory, streams=True)
        if expected_ids is not None and identity != expected_ids[parts]:
            raise StateIsolationError('release_tree_changed')
        checks[parts] = (handle, name, directory, identity)

    def verify(self, stack, directory, leaf, expected_ids=None):
        checks = {}
        self._read_tree(stack, directory, self.name + '\\' + leaf, (), checks, expected_ids)
        self.recheck(checks)
        return checks

    def recheck(self, checks):
        self.check_root()
        for parts, (handle, name, directory, expected) in checks.items():
            if self.check(handle, name, directory=directory, streams=True) != expected:
                raise StateIsolationError('release_tree_changed')
            if directory:
                self._verify_names(handle, parts)

    def publish(self):
        io = winimage._io
        name = self.name + '\\' + _STAGE
        with ExitStack() as stage:
            try:
                directory = self._new_directory(stage, self.root, _STAGE, stage=True)
            except io.nt.NativeError as error:
                if error.code not in winimage._EXISTS:
                    raise
                raise StateIsolationError('release_stage_exists') from None
            created = {(): self.check(directory, name, directory=True, streams=True)}
            self._populate(directory, name, (), created)
            with ExitStack() as validation:
                self.verify(validation, directory, _STAGE, created)
            self.check_root()
            if self.check(directory, name, directory=True, streams=True) != created[()]:
                raise StateIsolationError('release_tree_changed')
            try:
                io.rename_new(self.root, directory, _RELEASE)
            except io.nt.NativeError as error:
                if error.code in winimage._EXISTS:
                    raise StateIsolationError('release_collision') from None
                raise
        return created


class _ReleaseLease:
    def __init__(self, path, scope, checks, members, *, created):
        self._path = path
        self._scope = scope
        self._checks = checks
        self._members = members
        self.created = created

    def member_path(self, name):
        """Return a path for inspection only. This is not a launch capability."""
        if self._checks is None:
            raise StateIsolationError('release_lease_closed')
        if type(name) is not str or name not in self._members:
            raise ValueError('Unknown release member.')
        with winimage._native_errors():
            self._scope.recheck(self._checks)
        return self._path.joinpath(*name.split('/'))


@contextmanager
def release_tree(root, verified, *, create=False):
    """Publish a verifier snapshot into an existing private root and verify by handle.

    Callers must obtain the archive pin independently. This proof does not select
    that pin, replace an installed release, or repair an interrupted stage.
    """
    children, files = _inventory(verified)
    if winimage._io is None:
        raise StateIsolationError('windows_state_unavailable')
    drive, components = winstate._split_root(root)
    with winimage._native_errors(), ExitStack() as stack:
        scope = _Scope(*winimage._open_root(stack, drive, components, False), children, files)
        directory = scope.open_release(stack)
        created = directory is None
        expected_ids = None
        if created:
            if not create:
                raise StateIsolationError('release_missing')
            expected_ids = scope.publish()
            directory = scope.open_release(stack)
            if directory is None:
                raise StateIsolationError('release_tree_changed')
        checks = scope.verify(stack, directory, _RELEASE, expected_ids)
        lease = _ReleaseLease(Path(drive + '\\', *components, _RELEASE), scope, checks,
                              frozenset(verified.paths), created=created)
        try:
            yield lease
        finally:
            lease._checks = None
