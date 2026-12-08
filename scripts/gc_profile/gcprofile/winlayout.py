"""NTFS profile-tree publication proof; not a setup command or launch authority."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import re
from uuid import UUID, uuid4

from . import winimage, winstate
from .metadata import safe_alias
from .profiles import Profile
from .winstate import StateIsolationError


PROFILE_DIRECTORIES = ('home', 'config', 'data', 'cache', 'tmp', 'workspace', 'runs')
_RECEIPT = 'profile.id'
_EXPECTED = frozenset((*PROFILE_DIRECTORIES, _RECEIPT))
_FILE_LEAF = re.compile(r'[a-z0-9][a-z0-9.-]{0,63}', re.ASCII)
MAX_FILE_BYTES = 65_536


def _receipt(profile):
    try:
        if (type(profile) is not Profile or type(profile.name) is not str
                or type(profile.instance_id) is not str):
            raise ValueError
        name = safe_alias(profile.name)
        instance = UUID(profile.instance_id)
        if instance.version != 4 or str(instance) != profile.instance_id:
            raise ValueError
    except ValueError:
        raise StateIsolationError('invalid_profile_tree_identity') from None
    return f'GCPF-PROFILE-1\n{name}\n{instance}\n'.encode('ascii')


class _Namespace:
    def __init__(self, user, volume):
        self._user = user
        self._volume = volume

    def check(self, handle, fullname, *, directory=True):
        return winimage._canonical(handle, fullname, self._user, volume=self._volume, directory=directory)

    def open_directory(self, stack, parent, leaf, *, missing_reason=None):
        try:
            return stack.enter_context(winimage._io.open_leaf(parent, leaf, directory=True))
        except winimage._io.nt.NativeError as error:
            if error.code not in winimage._MISSING:
                raise
            if missing_reason is not None:
                raise StateIsolationError(missing_reason) from None
            return None

    def create_directory(self, stack, parent, leaf, *, stage=False):
        with winimage._io.nt.private_directory_sd(self._user) as sd:
            return stack.enter_context(winimage._io.open_leaf(parent, leaf, directory=True, create_sd=sd,
                                                              mode='directory_stage' if stage else 'read'))

    def write_receipt(self, parent, fullname, data):
        io = winimage._io
        with io.private_file_sd(self._user) as sd:
            with io.open_leaf(parent, _RECEIPT, create_sd=sd, mode='stage') as handle:
                self.check(handle, fullname, directory=False)
                io.write(handle, data)
                io.flush(handle)
                if winimage._size(self.check(handle, fullname, directory=False)) != len(data):
                    raise StateIsolationError('profile_tree_identity_mismatch')

    def read_tree(self, stack, directory, fullname, expected):
        io = winimage._io
        receipt_path = fullname + '\\' + _RECEIPT
        try:
            receipt = stack.enter_context(io.open_leaf(directory, _RECEIPT))
        except io.nt.NativeError as error:
            if error.code not in winimage._MISSING:
                raise
            raise StateIsolationError('profile_tree_identity_mismatch') from None
        receipt_info = self.check(receipt, receipt_path, directory=False)
        if winimage._size(receipt_info) != len(expected) or io.read(receipt, len(expected)) != expected:
            raise StateIsolationError('profile_tree_identity_mismatch')
        checks = [(receipt, receipt_path, False, winimage._identity(receipt_info))]
        for role in PROFILE_DIRECTORIES:
            handle = self.open_directory(stack, directory, role, missing_reason='profile_tree_incomplete')
            path = fullname + '\\' + role
            info = self.check(handle, path)
            checks.append((handle, path, True, winimage._identity(info)))
        try:
            names = io.entries(directory, len(_EXPECTED))
        except OverflowError:
            raise StateIsolationError('profile_tree_unexpected_entry') from None
        if names != _EXPECTED:
            raise StateIsolationError('profile_tree_unexpected_entry')
        return checks


class _ProfileTree:
    def __init__(self, path, created, scope, checks):
        self._path = path
        self.created = created
        self._scope = scope
        self._checks = checks

    def directory(self, role):
        if type(role) is not str or role not in PROFILE_DIRECTORIES:
            raise ValueError('Unknown profile directory role.')
        if self._checks is None:
            raise StateIsolationError('profile_tree_closed')
        with winimage._native_errors():
            for handle, name, is_directory, identity in self._checks:
                info = self._scope.check(handle, name, directory=is_directory)
                if winimage._identity(info) != identity:
                    raise StateIsolationError('profile_tree_changed')
        return self._path / role

    def _role_handle(self, role):
        if type(role) is not str or role not in PROFILE_DIRECTORIES:
            raise ValueError('Unknown profile directory role.')
        if self._checks is None:
            raise StateIsolationError('profile_tree_closed')
        with winimage._native_errors():
            for handle, name, is_directory, identity in self._checks:
                info = self._scope.check(handle, name, directory=is_directory)
                if winimage._identity(info) != identity:
                    raise StateIsolationError('profile_tree_changed')
        root_name = next((name for _, name, is_directory, _ in self._checks if is_directory), None)
        base = None if root_name is None else root_name + '\\profiles\\' + self._path.name
        if base is None:
            raise StateIsolationError('profile_tree_changed')
        wanted = base + '\\' + role
        for handle, name, is_directory, _ in self._checks:
            if is_directory and name == wanted:
                return handle, name
        raise StateIsolationError('profile_tree_changed')

    @staticmethod
    def _leaf(leaf):
        if (type(leaf) is not str or _FILE_LEAF.fullmatch(leaf) is None
                or leaf.endswith('.') or leaf in ('.', '..')):
            raise ValueError('Expected a lowercase leaf name.')
        return leaf

    def create_file(self, role, leaf, data):
        """Exclusively create one private file under a validated role directory."""
        leaf = self._leaf(leaf)
        if type(data) is not bytes or len(data) > MAX_FILE_BYTES:
            raise ValueError('Expected bounded file bytes.')
        io = winimage._io
        handle, path = self._role_handle(role)
        fullname = path + '\\' + leaf
        with io.private_file_sd(self._scope._user) as sd:
            try:
                with io.open_leaf(handle, leaf, create_sd=sd, mode='stage') as created:
                    before = self._scope.check(created, fullname, directory=False)
                    io.write(created, data)
                    io.flush(created)
                    after = self._scope.check(created, fullname, directory=False)
                    if (winimage._identity(after) != winimage._identity(before)
                            or winimage._size(after) != len(data)
                            or not io.unnamed_data_only(created, directory=False)):
                        raise StateIsolationError('profile_file_identity_mismatch')
            except io.nt.NativeError as error:
                if error.code in winimage._EXISTS:
                    raise StateIsolationError('profile_file_exists') from None
                raise StateIsolationError('profile_file_unavailable') from None
        return fullname

    def append_file(self, role, leaf, data, *, limit=MAX_FILE_BYTES):
        """Append one bounded write to a private role file, creating it exclusively first."""
        leaf = self._leaf(leaf)
        if type(data) is not bytes or not 0 < len(data) <= MAX_FILE_BYTES:
            raise ValueError('Expected bounded file bytes.')
        if type(limit) is not int or not 0 < limit <= MAX_FILE_BYTES:
            raise ValueError('Expected a bounded file limit.')
        io = winimage._io
        handle, path = self._role_handle(role)
        fullname = path + '\\' + leaf
        try:
            self.create_file(role, leaf, data)
        except StateIsolationError as refusal:
            if refusal.reason != 'profile_file_exists':
                raise
        else:
            return fullname
        with ExitStack() as stack:
            try:
                file = stack.enter_context(io.open_leaf(handle, leaf, mode='append'))
            except io.nt.NativeError:
                raise StateIsolationError('profile_file_unavailable') from None
            try:
                info = self._scope.check(file, fullname, directory=False)
                size = winimage._size(info)
                if size + len(data) > limit:
                    raise StateIsolationError('profile_file_too_large')
                io.write(file, data)
                io.flush(file)
            except io.nt.NativeError:
                raise StateIsolationError('profile_file_unavailable') from None
            after = self._scope.check(file, fullname, directory=False)
            if (winimage._identity(after) != winimage._identity(info)
                    or winimage._size(after) != size + len(data)):
                raise StateIsolationError('profile_file_identity_mismatch')
        return fullname

    @contextmanager
    def open_file(self, role, leaf, *, limit=MAX_FILE_BYTES):
        """Hold one role-relative private file open for reading and yield its bytes."""
        leaf = self._leaf(leaf)
        if type(limit) is not int or not 0 < limit <= MAX_FILE_BYTES:
            raise ValueError('Expected a bounded read limit.')
        io = winimage._io
        handle, path = self._role_handle(role)
        fullname = path + '\\' + leaf
        with ExitStack() as stack:
            try:
                opened = stack.enter_context(io.open_leaf(handle, leaf))
            except io.nt.NativeError as error:
                if error.code in winimage._MISSING:
                    raise StateIsolationError('profile_file_missing') from None
                raise StateIsolationError('profile_file_unavailable') from None
            try:
                info = self._scope.check(opened, fullname, directory=False)
                size = winimage._size(info)
                if size > limit:
                    raise StateIsolationError('profile_file_too_large')
                if not io.unnamed_data_only(opened, directory=False):
                    raise StateIsolationError('profile_file_stream_unexpected')
                data = io.read(opened, size)
            except io.nt.NativeError:
                raise StateIsolationError('profile_file_unavailable') from None
            yield data
            after = self._scope.check(opened, fullname, directory=False)
            if winimage._identity(after) != winimage._identity(info):
                raise StateIsolationError('profile_file_identity_mismatch')


def _publish(namespace, parent, parent_path, leaf, expected):
    io = winimage._io
    stage = '.gc-profile-stage-' + uuid4().hex
    path = parent_path + '\\' + stage
    with ExitStack() as staging:
        directory = namespace.create_directory(staging, parent, stage, stage=True)
        before = winimage._identity(namespace.check(directory, path))
        with ExitStack() as children:
            for role in PROFILE_DIRECTORIES:
                handle = namespace.create_directory(children, directory, role)
                namespace.check(handle, path + '\\' + role)
        namespace.write_receipt(directory, path + '\\' + _RECEIPT, expected)
        with ExitStack() as verification:
            namespace.read_tree(verification, directory, path, expected)
        namespace.check(parent, parent_path)
        if winimage._identity(namespace.check(directory, path)) != before:
            raise StateIsolationError('profile_tree_changed')
        try:
            io.rename_new(parent, directory, leaf)
        except io.nt.NativeError as error:
            if error.code in winimage._EXISTS:
                raise StateIsolationError('profile_tree_collision') from None
            raise
        if winimage._identity(namespace.check(directory, parent_path + '\\' + leaf)) != before:
            raise StateIsolationError('profile_tree_changed')
    return before


@contextmanager
def profile_tree(root, profile, *, create=False):
    """Hold the verified tree in an already existing private scratch root.

    This proof trusts the supplied Registry profile and does not validate the
    root's database, bind a child process, or authorize path-only writes.
    """
    expected = _receipt(profile)
    if winimage._io is None:
        raise StateIsolationError('windows_state_unavailable')
    drive, components = winstate._split_root(root)
    with winimage._native_errors(), ExitStack() as stack:
        handle, name, user, volume = winimage._open_root(stack, drive, components, False)
        namespace = _Namespace(user, volume)
        root_id = winimage._identity(namespace.check(handle, name))
        parent = namespace.open_directory(stack, handle, 'profiles')
        if parent is None and create:
            try:
                parent = namespace.create_directory(stack, handle, 'profiles')
            except winimage._io.nt.NativeError as error:
                if error.code not in winimage._EXISTS:
                    raise
                parent = namespace.open_directory(stack, handle, 'profiles', missing_reason='profile_tree_missing')
        if parent is None:
            raise StateIsolationError('profile_tree_missing')
        parent_path = name + '\\profiles'
        parent_id = winimage._identity(namespace.check(parent, parent_path))
        directory = namespace.open_directory(stack, parent, profile.name)
        created = directory is None
        profile_path = parent_path + '\\' + profile.name
        published = None
        if created:
            if not create:
                raise StateIsolationError('profile_tree_missing')
            published = _publish(namespace, parent, parent_path, profile.name, expected)
            directory = namespace.open_directory(stack, parent, profile.name, missing_reason='profile_tree_changed')
        directory_id = winimage._identity(namespace.check(directory, profile_path))
        if published is not None and directory_id != published:
            raise StateIsolationError('profile_tree_changed')
        checks = [(handle, name, True, root_id), (parent, parent_path, True, parent_id),
                  (directory, profile_path, True, directory_id)]
        checks.extend(namespace.read_tree(stack, directory, profile_path, expected))
        verified_path = Path(drive + '\\', *components, 'profiles', profile.name)
        layout = _ProfileTree(verified_path, created, namespace, checks)
        layout.directory('workspace')
        try:
            yield layout
        finally:
            layout._checks = None
