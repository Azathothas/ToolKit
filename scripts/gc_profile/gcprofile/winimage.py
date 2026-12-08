"""Bounded NTFS SQLite images. Not connected to the production CLI.

An exclusive lock-file handle serializes cooperating local processes, not
other actors with our OS identity. No data is pruned or orphan promoted.
"""

from contextlib import ExitStack, closing, contextmanager
import os
import re
import sqlite3
from time import monotonic
from uuid import uuid4

from . import winstate
from .profiles import APPLICATION_ID, SCHEMA_VERSION, Registry, StateSchemaError
from .winstate import StateIsolationError


if os.name == 'nt':
    try:
        from . import _winimage_native as _io
    except (AttributeError, OSError):
        _io = None
else:
    _io = None


IMAGE_LIMIT = 1 << 20
LAST_GENERATION = 15  # 16 retained images including state.db.
ENTRY_LIMIT = 32  # Includes the lock and any orphan stages.
_PROFILE_LAST_GENERATION = 255
_PROFILE_ENTRY_LIMIT = 273
_PROFILE_JOURNAL = 'registry'
_INITIAL = 'state.db'
_LOCK = 'state.db.lock'
_GENERATION = re.compile(r'state\.db\.g([0-9]{4})')
_STAGE = re.compile(r'state\.db\.stage-[0-9a-f]{32}')
_MISSING = (2, 3)  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
_EXISTS = (80, 183)  # ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS


def _identity(info):
    return info.volume_serial, info.index_high, info.index_low


def _size(info):
    return (info.size_high << 32) | info.size_low


def _profile_streams(handle, *, directory):
    if not _io.unnamed_data_only(handle, directory=directory):
        raise StateIsolationError('profile_state_stream_unexpected')


def _entries(root, limit=ENTRY_LIMIT):
    try:
        return _io.entries(root, limit)
    except OverflowError:
        raise StateIsolationError('image_entry_limit') from None


def _canonical(handle, name, user, *, volume=None, directory=False):
    native = _io.nt
    info = native.information(handle)
    if native.is_reparse(info):
        raise StateIsolationError('state_reparse_point')
    if volume is not None and info.volume_serial != volume:
        raise StateIsolationError('state_volume_unsupported')
    if not directory and info.links != 1:
        raise StateIsolationError('state_hard_link')
    if native.final_name(handle) != name:
        raise StateIsolationError('state_path_alias')
    if not native.is_private(handle, user, directory=directory):
        raise StateIsolationError('state_acl_not_private')
    return info


def _open_root(stack, drive, components, create):
    native = _io.nt
    device = native.disk_device(drive)
    if device is None:
        raise StateIsolationError('state_volume_unsupported')
    user = native.current_user()
    parent = winstate._enter_path(stack, None, device + '\\', directory=True)
    volume = winstate._check_handle(parent, device)
    if not native.fixed_ntfs(parent) or drive + '\\' not in {
            mount.upper() for mount in native.mount_paths(parent)}:
        raise StateIsolationError('state_volume_unsupported')
    expected = device
    for name in components[:-1]:
        parent = winstate._enter_path(stack, parent, name, directory=True)
        expected += '\\' + name
        winstate._check_handle(parent, expected, volume)
    leaf = components[-1]
    expected += '\\' + leaf
    try:
        root = stack.enter_context(_io.open_leaf(parent, leaf, directory=True))
    except native.NativeError as error:
        if error.code not in _MISSING:
            raise
        if not create:
            raise StateIsolationError('state_root_missing') from None
        try:
            with native.private_directory_sd(user) as sd:
                root = stack.enter_context(_io.open_leaf(parent, leaf, directory=True, create_sd=sd))
        except native.NativeError as collision:
            if collision.code not in _EXISTS:
                raise
            root = stack.enter_context(_io.open_leaf(parent, leaf, directory=True))
    return root, expected, user, volume


def _open_lock(stack, root, create):
    try:
        return stack.enter_context(_io.open_leaf(root.handle, _LOCK, mode='exclusive'))
    except _io.nt.NativeError as error:
        if error.code not in _MISSING:
            raise
    if root.entries():
        # The bootstrap owner may have created the lock since the first open.
        try:
            return stack.enter_context(_io.open_leaf(root.handle, _LOCK, mode='exclusive'))
        except _io.nt.NativeError as error:
            if error.code not in _MISSING:
                raise
            raise StateIsolationError('image_missing_lock') from None
    if not create:
        raise StateIsolationError('image_missing_database')
    return None


class _ImageRoot:
    def __init__(self, root, name, user, volume, *, entry_limit=ENTRY_LIMIT, last_generation=LAST_GENERATION,
                 check_streams=False):
        self.handle = root
        self.name = name
        self.user = user
        self.volume = volume
        self.entry_limit = entry_limit
        self.last_generation = last_generation
        self.check_streams = check_streams
        self.identity = _identity(self._root_info())

    def entries(self):
        return _entries(self.handle, self.entry_limit)

    def _root_info(self):
        info = _canonical(self.handle, self.name, self.user, volume=self.volume, directory=True)
        if self.check_streams:
            _profile_streams(self.handle, directory=True)
        return info

    def file_info(self, handle, leaf):
        info = _canonical(handle, self.name + '\\' + leaf, self.user, volume=self.volume)
        if self.check_streams:
            _profile_streams(handle, directory=False)
        return info

    def lock_info(self, handle):
        info = self.file_info(handle, _LOCK)
        if _size(info) != 0:
            raise StateIsolationError('image_invalid_lock')
        return info

    def verify(self, lock_id):
        if _identity(self._root_info()) != self.identity:
            raise StateIsolationError('image_root_changed')
        try:
            with _io.open_leaf(self.handle, _LOCK, mode='identity') as named:
                if _identity(self.lock_info(named)) == lock_id:
                    return
        except _io.nt.NativeError as error:
            if error.code not in _MISSING:
                raise
        raise StateIsolationError('image_lock_changed')

    def locked_id(self, stack, create, check_new=None):
        handle = _open_lock(stack, self, create)
        created = False
        if handle is None:
            if check_new is not None:
                check_new()
            try:
                with _io.private_file_sd(self.user) as sd:
                    handle = stack.enter_context(_io.open_leaf(self.handle, _LOCK, create_sd=sd, mode='exclusive'))
                created = True
            except _io.nt.NativeError as error:
                if error.code not in _EXISTS:
                    raise
                handle = stack.enter_context(_io.open_leaf(self.handle, _LOCK, mode='exclusive'))
        lock_id = _identity(self.lock_info(handle))
        self.verify(lock_id)
        return lock_id, created


def _inventory(names, last_generation):
    images = {}
    for leaf in names:
        if leaf == _INITIAL:
            images[0] = leaf
        elif leaf == _LOCK or _STAGE.fullmatch(leaf):
            continue
        elif match := _GENERATION.fullmatch(leaf):
            generation = int(match[1])
            if not 0 < generation <= last_generation:
                raise StateIsolationError('image_generation_limit')
            images[generation] = leaf
        else:
            raise StateIsolationError('image_unexpected_entry')
    if images and 0 not in images:
        raise StateIsolationError('image_missing_database')
    if images and len(images) != max(images) + 1:
        raise StateIsolationError('image_generation_gap')
    return images


def _snapshot(stack, root, names, *, created_lock):
    if created_lock and names != {_LOCK}:
        raise StateIsolationError('image_namespace_changed')
    images = _inventory(names, root.last_generation)
    generation = max(images, default=-1)
    if generation < 0 and not created_lock:
        raise StateIsolationError('image_missing_database')
    latest = images.get(generation)
    data = None
    for leaf in sorted(names - {_LOCK}):
        handle = stack.enter_context(_io.open_leaf(root.handle, leaf))
        size = _size(root.file_info(handle, leaf))
        if size > IMAGE_LIMIT:
            raise StateIsolationError('image_too_large')
        if leaf == latest:
            if size < 512:
                raise StateIsolationError('image_invalid_database')
            data = _io.read(handle, size)
    return generation, data


def _page_size(data):
    if (len(data) < 512 or data[:16] != b'SQLite format 3\x00'
            or data[18:20] != b'\x01\x01'):
        raise StateIsolationError('image_invalid_database')
    size = int.from_bytes(data[16:18], 'big')
    if size == 1:
        size = 65536
    if (not 512 <= size <= 65536 or size & (size - 1) or len(data) % size
            or int.from_bytes(data[28:32], 'big') != len(data) // size):
        raise StateIsolationError('image_invalid_database')
    return size


_DEFENSES = {'SQLITE_DBCONFIG_DEFENSIVE': True, 'SQLITE_DBCONFIG_TRUSTED_SCHEMA': False,
             'SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION': False}
_SQL_LIMITS = {
    sqlite3.SQLITE_LIMIT_ATTACHED: 0,
    sqlite3.SQLITE_LIMIT_LENGTH: IMAGE_LIMIT,
    sqlite3.SQLITE_LIMIT_SQL_LENGTH: 8192,
    sqlite3.SQLITE_LIMIT_VDBE_OP: 1024,
    sqlite3.SQLITE_LIMIT_EXPR_DEPTH: 64,
    sqlite3.SQLITE_LIMIT_WORKER_THREADS: 0,
}
_SQL_SECONDS = 2.0
_PROGRESS_INTERVAL = 1000
_PROGRESS_SAMPLES = 100

_SETTINGS = {'journal_mode': ('MEMORY', 'memory'), 'temp_store': ('MEMORY', 2),
             'trusted_schema': ('OFF', 0), 'synchronous': ('FULL', 2)}
_READ_PRAGMAS = frozenset((*_SETTINGS, 'database_list', 'foreign_keys', 'quick_check',
                           'foreign_key_check', 'application_id', 'user_version',
                           'page_size', 'page_count', 'max_page_count'))
_WRITE_PRAGMAS = frozenset((('foreign_keys', 'ON'), ('application_id', str(APPLICATION_ID)),
                            ('user_version', str(SCHEMA_VERSION))))
_SQL_ACTIONS = frozenset((sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
                           sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_CREATE_TABLE,
                           sqlite3.SQLITE_CREATE_INDEX))


def _authorize(action, first, second, database, source):
    if database not in (None, 'main') or source is not None:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        if (second is None and first in _READ_PRAGMAS) or (first, second) in _WRITE_PRAGMAS:
            return sqlite3.SQLITE_OK
    elif action in _SQL_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _configure(connection, data):
    try:
        for name, expected in _DEFENSES.items():
            option = getattr(sqlite3, name)
            connection.setconfig(option, expected)
            if connection.getconfig(option) != expected:
                raise StateIsolationError('image_sqlite_settings')
    except (AttributeError, sqlite3.Error):
        raise StateIsolationError('image_sqlite_settings') from None
    for limit, expected in _SQL_LIMITS.items():
        connection.setlimit(limit, expected)
        if connection.getlimit(limit) != expected:
            raise StateIsolationError('image_sqlite_settings')
    if data is not None:
        page_size = _page_size(data)
        connection.deserialize(data)
    else:
        page_size = connection.execute('PRAGMA page_size').fetchone()[0]
    for key, (setting, expected) in _SETTINGS.items():
        connection.execute(f'PRAGMA {key} = {setting}')
        if connection.execute(f'PRAGMA {key}').fetchone() != (expected,):
            raise StateIsolationError('image_sqlite_settings')
    pages = IMAGE_LIMIT // page_size
    if connection.execute(f'PRAGMA max_page_count = {pages}').fetchone() != (pages,):
        raise StateIsolationError('image_sqlite_settings')
    connection.set_authorizer(_authorize)


class _SqlBudget:
    def __init__(self):
        self.deadline = monotonic() + _SQL_SECONDS
        self.remaining = _PROGRESS_SAMPLES
        self.reason = None

    def _check_time(self):
        if self.reason is None and monotonic() >= self.deadline:
            self.reason = 'image_sqlite_deadline'

    def progress(self):
        self._check_time()
        if self.reason is None:
            self.remaining -= 1
            if not self.remaining:
                self.reason = 'image_sqlite_vm_steps'
        return int(self.reason is not None)

    def check(self):
        self._check_time()
        if self.reason is not None:
            raise StateIsolationError(self.reason) from None


def _operate_once(data, operation):
    budget = _SqlBudget()
    try:
        with closing(sqlite3.connect(':memory:', isolation_level=None, timeout=0)) as connection:
            connection.set_progress_handler(budget.progress, _PROGRESS_INTERVAL)
            _configure(connection, data)
            budget.check()
            registry = Registry(connection)
            if data is not None:
                registry.resolve()
            budget.check()
            result = operation(registry)
            budget.check()
            if connection.in_transaction:
                raise StateIsolationError('image_transaction_open')
            registry.resolve()
            image = connection.serialize()
        budget.check()
    except StateSchemaError:
        budget.check()
        raise StateIsolationError('image_invalid_database') from None
    except sqlite3.Error as error:
        budget.check()
        if getattr(error, 'sqlite_errorcode', None) in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_TOOBIG):
            raise StateIsolationError('image_too_large') from None
        raise StateIsolationError('image_sqlite_refused') from None
    except MemoryError:
        budget.check()
        # SQLite also reports a VDBE program allocation cutoff as NOMEM.
        raise StateIsolationError('image_sqlite_resource') from None
    if len(image) > IMAGE_LIMIT:
        raise StateIsolationError('image_too_large')
    _page_size(image)
    return result, image


def _operate(data, operation):
    """Require a changed image to support a fresh, budgeted list without changing bytes."""
    result, image = _operate_once(data, operation)
    if image != data:
        _, listed_image = _operate_once(image, Registry.list)
        if listed_image != image:
            raise StateIsolationError('image_invalid_database')
    return result, image


def _publish(root, lock_id, names, generation, image, *, check_new=None):
    if generation > root.last_generation:
        raise StateIsolationError('image_generation_limit')
    if len(names) >= root.entry_limit:
        raise StateIsolationError('image_entry_limit')
    target = _INITIAL if generation == 0 else f'state.db.g{generation:04d}'
    stage = f'state.db.stage-{uuid4().hex}'
    with _io.private_file_sd(root.user) as sd:
        with _io.open_leaf(root.handle, stage, create_sd=sd, mode='stage') as handle:
            stage_identity = _identity(root.file_info(handle, stage))
            _io.write(handle, image)
            _io.flush(handle)
            stage_info = root.file_info(handle, stage)
            if _identity(stage_info) != stage_identity or _size(stage_info) != len(image):
                raise StateIsolationError('image_stage_size')
            root.verify(lock_id)
            if root.entries() != names | {stage}:
                raise StateIsolationError('image_namespace_changed')
            if check_new is not None:
                check_new()
            try:
                _io.rename_new(root.handle, handle, target)
            except _io.nt.NativeError as error:
                if error.code in _EXISTS:
                    raise StateIsolationError('image_target_exists') from None
                raise
    with _io.open_leaf(root.handle, target) as published:
        info = root.file_info(published, target)
        if _identity(info) != stage_identity or _size(info) != len(image) or _io.read(published, len(image)) != image:
            raise StateIsolationError('image_publication_mismatch')
        root.verify(lock_id)
        if root.entries() != names | {target}:
            raise StateIsolationError('image_namespace_changed')
        if check_new is not None:
            check_new()


@contextmanager
def _native_errors():
    try:
        yield
    except _io.nt.NativeError as error:
        if error.code in (32, 33):
            reason = 'image_in_use'
        elif error.code == 4395:
            reason = 'state_reparse_point'
        else:
            reason = 'image_native_io'
        raise StateIsolationError(reason) from None


def run_registry(root, operation, *, initialize=False):
    """Run trusted Registry work under one nonblocking proof lease.

    The callback is trusted local Python. It must not change the connection's
    guards, suppress SQL errors, dispatch work, or acknowledge durability.
    The sampled SQLite progress budget and deadline checks are not parser or
    process memory containment and cannot preempt arbitrary Python or C calls.
    Only the return from this function acknowledges publication; otherwise the
    callback's SQLite commits are in memory. A process killed after publication
    may leave a committed image without an acknowledgement. If first bootstrap
    leaves a lock but no initial image, use a new fixture root; this proof never
    distinguishes an interrupted first write from deletion of its only image.
    No power-loss or detection of out-of-band tail removal is claimed.
    """
    if _io is None:
        raise StateIsolationError('windows_state_unavailable')
    drive, components = winstate._split_root(root)
    with _native_errors(), ExitStack() as stack:
        bounded = _ImageRoot(*_open_root(stack, drive, components, initialize))
        return _run_locked(stack, bounded, operation, initialize=initialize)


def _run_locked(stack, bounded, operation, *, initialize, check_new=None):
    lock_id, created_lock = bounded.locked_id(stack, initialize, check_new)
    names = bounded.entries()
    generation, data = _snapshot(stack, bounded, names, created_lock=created_lock)
    result, image = _operate(data, operation)
    bounded.verify(lock_id)
    if bounded.entries() != names:
        raise StateIsolationError('image_namespace_changed')
    if data != image:
        _publish(bounded, lock_id, names, generation + 1, image, check_new=check_new if created_lock else None)
    return result


def _empty_profile_namespace(root, expected):
    try:
        if _io.entries(root, 1) == expected:
            return
    except OverflowError:
        pass
    raise StateIsolationError('profile_state_root_not_empty')


def _open_profile_journal(stack, root, user, initialize):
    def open_existing():
        return stack.enter_context(_io.open_leaf(root, _PROFILE_JOURNAL, directory=True))

    try:
        return open_existing()
    except _io.nt.NativeError as error:
        if error.code not in _MISSING:
            raise
        if not initialize:
            raise StateIsolationError('profile_state_missing') from None
    try:
        _empty_profile_namespace(root, set())
    except StateIsolationError:
        # A peer may have created the journal since the first open.
        try:
            return open_existing()
        except _io.nt.NativeError as error:
            if error.code not in _MISSING:
                raise
        raise
    try:
        with _io.nt.private_directory_sd(user) as sd:
            return stack.enter_context(_io.open_leaf(root, _PROFILE_JOURNAL, directory=True, create_sd=sd))
    except _io.nt.NativeError as error:
        if error.code not in _EXISTS:
            raise
        return open_existing()


def run_profile_registry(root, operation, *, initialize=False):
    """Local profile registry only; do not put credentials or job traffic here.

    The supplied root must already be private. The first commit requires an
    otherwise empty root. A later call cannot turn a missing registry beside
    other state, or a lock without its first image, into a new installation.
    """
    if _io is None:
        raise StateIsolationError('windows_state_unavailable')
    drive, components = winstate._split_root(root)
    with _native_errors(), ExitStack() as stack:
        parent, name, user, volume = _open_root(stack, drive, components, False)
        parent_id = _identity(_canonical(parent, name, user, volume=volume, directory=True))
        _profile_streams(parent, directory=True)

        def check_parent():
            info = _canonical(parent, name, user, volume=volume, directory=True)
            if _identity(info) != parent_id:
                raise StateIsolationError('image_root_changed')
            _profile_streams(parent, directory=True)
            _empty_profile_namespace(parent, {_PROFILE_JOURNAL})

        journal = _open_profile_journal(stack, parent, user, initialize)
        bounded = _ImageRoot(journal, name + '\\' + _PROFILE_JOURNAL, user, volume,
                             entry_limit=_PROFILE_ENTRY_LIMIT, last_generation=_PROFILE_LAST_GENERATION,
                             check_streams=True)
        return _run_locked(stack, bounded, operation, initialize=initialize, check_new=check_parent)
