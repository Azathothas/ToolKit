"""The Windows state-root guard, separate from persistent SQL authorization."""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import re
import sqlite3


if os.name == 'nt':
    try:
        from . import _winstate_native as _native
    except (AttributeError, OSError):
        _native = None
else:
    _native = None


class StateIsolationError(Exception):
    """A stable reason code. Does not include a pathname or an OS error message."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


_INVALID_COMPONENT = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³]')
_SIDECARS = ('state.db-journal', 'state.db-wal', 'state.db-shm')
_NOT_FOUND = (2, 3)  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND


def _windows():
    if _native is None:
        raise StateIsolationError('windows_state_unavailable')
    return _native


def _split_root(root):
    try:
        spelling = os.fspath(root)
        if not isinstance(spelling, str) or len(spelling.encode('utf-16-le')) > 65000:
            raise ValueError
        spelling = spelling.replace('/', '\\')
        if not re.match(r'^[A-Za-z]:\\', spelling):
            raise ValueError
        components = spelling[3:].split('\\')
        for component in components:
            stem = component.split('.', 1)[0].rstrip(' ').upper()
            if (not component or component.endswith((' ', '.'))
                    or _INVALID_COMPONENT.search(component) or _RESERVED.fullmatch(stem)):
                raise ValueError
        return spelling[:2].upper(), components
    except (TypeError, ValueError):
        raise StateIsolationError('invalid_state_root') from None


def default_root() -> Path:
    """Return Local AppData's known folder plus gc_profile without creating it."""
    native = _windows()
    try:
        root = Path(native.local_app_data()) / 'gc_profile'
    except native.NativeError:
        raise StateIsolationError('state_known_folder_unavailable') from None
    _split_root(root)
    return root


def _enter_path(stack, parent, name, *, directory, create_user=None, missing_ok=False):
    try:
        return stack.enter_context(_native.open_path(parent, name, directory=directory))
    except _native.NativeError as error:
        if error.code not in _NOT_FOUND:
            raise
        if create_user is None:
            if missing_ok:
                return None
            raise StateIsolationError('state_root_missing') from None
    with _native.private_directory_sd(create_user) as sd:
        return stack.enter_context(_native.open_path(parent, name, directory=True, create_sd=sd))


def _check_handle(handle, expected, volume=None, *, file=False):
    info = _native.information(handle)
    if _native.is_reparse(info):
        raise StateIsolationError('state_reparse_point')
    if volume is not None and info.volume_serial != volume:
        raise StateIsolationError('state_volume_unsupported')
    if file and info.links != 1:
        raise StateIsolationError('state_hard_link')
    if _native.final_name(handle).rstrip('\\') != expected:
        raise StateIsolationError('state_path_alias')
    return info.volume_serial


def _inspect_state_files(stack, handle, expected, volume, user):
    found = set()
    for name in ('state.db', *_SIDECARS):
        member = _enter_path(stack, handle, name, directory=False, missing_ok=True)
        if member is not None:
            _check_handle(member, expected + '\\' + name, volume, file=True)
            if not _native.is_private(member, user, directory=False):
                raise StateIsolationError('state_acl_not_private')
            found.add(name)
    if 'state.db' not in found and (found or _native.has_entries(handle)):
        raise StateIsolationError('state_missing_database')
    if found.intersection(_SIDECARS):
        raise StateIsolationError('state_recovery_unverified')


def _open_lease(stack, native, drive, components, create):
    device = native.disk_device(drive)
    if device is None:
        raise StateIsolationError('state_volume_unsupported')
    user = native.current_user()
    handle = _enter_path(stack, None, device + '\\', directory=True)
    volume = _check_handle(handle, device)
    if not native.fixed_ntfs(handle):
        raise StateIsolationError('state_volume_unsupported')
    if drive + '\\' not in {path.upper() for path in native.mount_paths(handle)}:
        raise StateIsolationError('state_volume_unsupported')
    expected = device
    for index, component in enumerate(components):
        final = index == len(components) - 1
        handle = _enter_path(stack, handle, component, directory=True,
                             create_user=user if final and create else None)
        expected += '\\' + component
        _check_handle(handle, expected, volume)
    if not native.is_private(handle, user, directory=True):
        raise StateIsolationError('state_acl_not_private')
    _inspect_state_files(stack, handle, expected, volume, user)


class _StateLease:
    def connect(self, *, initialize: bool = False) -> sqlite3.Connection:
        """Always refuse. The stock SQLite VFS is not bound to this lease."""
        raise StateIsolationError('sqlite_path_isolation_unverified')


@contextmanager
def state_lease(root: Path, *, create: bool = False):
    """Inspect NTFS state through held handles; never authorize a SQLite open.

    Hold each directory and present managed file with FILE_SHARE_READ only.
    This blocks ordinary data-write/delete opens, not attributes-only opens.
    ACL and link checks are observations on the held objects, not a reservation
    of future names or protection against an owner changing security metadata.
    In particular this does not authorize reopening any pathname. Compatible
    inspections can run together; there is no SQLite writer lease.
    Only the final directory may be created, with a protected inheritable ACL.
    """
    drive, components = _split_root(root)
    native = _windows()
    with ExitStack() as stack:
        try:
            _open_lease(stack, native, drive, components, create)
        except native.NativeError as error:
            if error.code in (32, 33):  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
                raise StateIsolationError('state_in_use') from None
            if error.code == 4395:  # ERROR_REPARSE_POINT_ENCOUNTERED
                raise StateIsolationError('state_reparse_point') from None
            raise StateIsolationError('state_path_unavailable') from None
        yield _StateLease()
