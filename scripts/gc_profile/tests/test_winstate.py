from contextlib import closing, contextmanager
import ctypes
from ctypes import wintypes as w
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))

from gcprofile import winstate
from gcprofile.winstate import StateIsolationError, default_root, state_lease


def api(dll, name, result, *args):
    fn = getattr(ctypes.WinDLL(dll, use_last_error=True), name)
    fn.restype = result
    fn.argtypes = args
    return fn


@contextmanager
def open_fixture(path, access, *, share=7):
    open_file = api('kernel32', 'CreateFileW', w.HANDLE, w.LPCWSTR, w.DWORD,
                    w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    handle = open_file(str(path), access, share, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        api('kernel32', 'CloseHandle', w.BOOL, w.HANDLE)(handle)


def set_junction(path, target, *, access=0x40000000):
    substitute = ('\\??\\' + str(target)).encode('utf-16-le')
    display = str(target).encode('utf-16-le')
    names = substitute + b'\0\0' + display + b'\0\0'
    data = struct.pack('<I6H', 0xA0000003, 8 + len(names), 0, 0, len(substitute),
                       len(substitute) + 2, len(display)) + names
    control = api('kernel32', 'DeviceIoControl', w.BOOL, w.HANDLE, w.DWORD,
                  w.LPVOID, w.DWORD, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD),
                  w.LPVOID)
    with open_fixture(path, access) as h:
        written = w.DWORD()
        if not control(h, 0x000900A4, data, len(data), None, 0, ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())


def posix_replace(source, destination):
    class RenameInfo(ctypes.Structure):
        _fields_ = [('flags', w.DWORD), ('directory', w.HANDLE), ('length', w.DWORD),
                    ('name', w.WCHAR * (len(str(destination).encode('utf-16-le')) // 2 + 1))]

    set_info = api('kernel32', 'SetFileInformationByHandle', w.BOOL, w.HANDLE, w.DWORD,
                   w.LPVOID, w.DWORD)
    length = len(str(destination).encode('utf-16-le'))
    info = RenameInfo(3, None, length, str(destination))
    with open_fixture(source, 0x10000) as handle:  # DELETE
        if not set_info(handle, 22, ctypes.byref(info), ctypes.sizeof(info)):  # FileRenameInfoEx
            raise ctypes.WinError(ctypes.get_last_error())


def dacl_sddl(path):
    get_security = api('advapi32', 'GetFileSecurityW', w.BOOL, w.LPCWSTR, w.DWORD,
                       w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD))
    to_string = api('advapi32', 'ConvertSecurityDescriptorToStringSecurityDescriptorW',
                    w.BOOL, w.LPVOID, w.DWORD, w.DWORD, ctypes.POINTER(w.LPWSTR),
                    w.LPVOID)
    needed = w.DWORD()
    get_security(str(path), 4, None, 0, ctypes.byref(needed))
    if ctypes.get_last_error() != 122 or not needed.value:
        raise ctypes.WinError(ctypes.get_last_error())
    sd = ctypes.create_string_buffer(needed.value)
    if not get_security(str(path), 4, sd, len(sd), ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    text = w.LPWSTR()
    if not to_string(sd, 1, 4, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        api('kernel32', 'LocalFree', w.HLOCAL, w.HLOCAL)(ctypes.cast(text, w.HLOCAL))


def open_sqlite(path, *, mode):
    return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=0.1)


@unittest.skipUnless(os.name == 'nt', 'requires native Windows NTFS')
class WindowsState(unittest.TestCase):
    def setUp(self):
        staging = tempfile.TemporaryDirectory(prefix='winstate-', dir=ROOT)
        self.addCleanup(staging.cleanup)
        self.scratch = Path(staging.name)
        self.root = self.scratch / 'private 雪 root'
        self.db = self.root / 'state.db'
        self.journal = self.root / 'state.db-journal'
        self.canary = self.scratch / 'outside-canary'
        self.canary.write_bytes(b'fixture-canary')

    def create_root(self):
        with state_lease(self.root, create=True):
            pass

    def reject(self, root, reason, *, create=False):
        with self.assertRaises(StateIsolationError) as caught:
            with state_lease(root, create=create):
                self.fail('entered a lease on rejected input')
        self.assertEqual(caught.exception.reason, reason)
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn(str(self.scratch), str(caught.exception))
        self.assertEqual(self.canary.read_bytes(), b'fixture-canary')

    def grant_everyone(self, path, rights):
        directory = ctypes.create_unicode_buffer(260)
        get_system = api('kernel32', 'GetSystemDirectoryW', w.UINT, w.LPWSTR, w.UINT)
        self.assertTrue(0 < get_system(directory, len(directory)) < len(directory))
        result = subprocess.run([str(Path(directory.value) / 'icacls.exe'), str(path),
                                 '/grant', '*S-1-1-0:' + rights], cwd=self.scratch,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertIn(';;;WD)', dacl_sddl(path))

    def bootstrap_fixture_db(self):
        self.create_root()
        with closing(open_sqlite(self.db, mode='rwc')) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=DELETE').fetchone(), ('delete',))
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA temp_store=MEMORY')
            self.assertEqual(db.execute('PRAGMA synchronous').fetchone(), (2,))
            self.assertEqual(db.execute('PRAGMA temp_store').fetchone(), (2,))
            db.execute('CREATE TABLE sample (payload BLOB NOT NULL)')
            db.executemany('INSERT INTO sample VALUES (?)', [(b'x' * 8000,)] * 12)
            db.commit()
        self.assertFalse(self.journal.exists())

    def test_default_root_uses_known_folder_not_ambient_variable(self):
        original = default_root()
        override = self.scratch / 'wrong-known-folder'
        existing = os.environ.get('LOCALAPPDATA')
        try:
            os.environ['LOCALAPPDATA'] = str(override)
            self.assertEqual(default_root(), original)
        finally:
            if existing is None:
                os.environ.pop('LOCALAPPDATA', None)
            else:
                os.environ['LOCALAPPDATA'] = existing
        self.assertTrue(original.is_absolute())
        self.assertEqual(original.name, 'gc_profile')
        self.assertFalse(override.exists())

    def test_malformed_windows_paths_are_refused_before_native_lookup(self):
        for path in ('relative', 'C:drive-relative', 'C:\\', r'\rooted', r'\\server\share\state',
                     r'\\?\C:\device', r'\\.\NUL', str(self.root) + ':stream',
                     str(self.root) + '.', str(self.root) + ' ', str(self.root / 'Nul.txt'),
                     str(self.root / 'LPT².log'), str(self.root / 'first' / '..' / 'last')):
            with self.subTest(path=path):
                self.reject(path, 'invalid_state_root', create=True)
        self.assertFalse(self.root.exists())

    def test_existing_component_alias_is_not_accepted(self):
        self.create_root()
        self.reject(self.root.with_name(self.root.name.upper()), 'state_path_alias')
        with state_lease(self.root):
            pass

    def test_existing_short_name_alias_is_not_accepted(self):
        self.create_root()
        short_name = api('kernel32', 'GetShortPathNameW', w.DWORD, w.LPCWSTR, w.LPWSTR, w.DWORD)
        buffer = ctypes.create_unicode_buffer(32768)
        self.assertTrue(0 < short_name(str(self.root), buffer, len(buffer)) < len(buffer))
        if Path(buffer.value).name == self.root.name:
            self.skipTest('NTFS did not assign an 8.3 alias to the fixture')
        self.assertEqual(Path(buffer.value).stat().st_ino, self.root.stat().st_ino)
        self.reject(Path(buffer.value), 'state_path_alias')

    def test_unregistered_drive_name_cannot_authorize_creation(self):
        # Exercise the mount-manager rejection without changing any DOS mappings.
        with patch.object(winstate._native, 'mount_paths', create=True, return_value=()):
            self.reject(self.root, 'state_volume_unsupported', create=True)
        self.assertFalse(self.root.exists())

    def test_missing_root_is_not_created_by_default_or_through_missing_parent(self):
        self.reject(self.root, 'state_root_missing')
        self.assertFalse(self.root.exists())
        self.reject(self.root / 'child', 'state_root_missing', create=True)
        self.assertFalse(self.root.exists())

    def test_created_root_and_default_children_are_private_under_broad_parent(self):
        self.grant_everyone(self.scratch, '(OI)(CI)(RX)')
        self.create_root()
        root_dacl = dacl_sddl(self.root)
        self.assertTrue(root_dacl.startswith('D:P'))
        trustees = set(re.findall(r'\(A;OICI;FA;;;([^)]+)\)', root_dacl))
        self.assertEqual(len(trustees), 3)
        self.assertTrue({'SY', 'BA'} <= trustees)
        self.assertNotIn(';;;WD)', root_dacl)
        with state_lease(self.root):
            child_dir = self.root / 'child-dir'
            child_dir.mkdir()
            grandchild = child_dir / 'grandchild'
            grandchild.write_bytes(b'private fixture')
            with closing(open_sqlite(self.db, mode='rwc')) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE fixture (value INTEGER)')
                for path in (self.db, self.journal, child_dir, grandchild):
                    child_dacl = dacl_sddl(path)
                    child_trustees = set(re.findall(r'\(A;[A-Z]*;FA;;;([^)]+)\)', child_dacl))
                    self.assertEqual(child_dacl.count('('), 3)
                    self.assertTrue(child_trustees == trustees, path.name)
                db.commit()
        with state_lease(self.root):
            pass

    def test_broad_current_or_future_root_acl_is_refused(self):
        for index, flags in enumerate(('(OI)(CI)(RX)', '(OI)(CI)(IO)(RX)')):
            with self.subTest(rights=flags):
                root = self.scratch / f'broad-{index}'
                with state_lease(root, create=True):
                    pass
                self.grant_everyone(root, flags)
                self.reject(root, 'state_acl_not_private')

    def test_broad_database_acl_is_refused(self):
        self.bootstrap_fixture_db()
        self.grant_everyone(self.db, '(RX)')
        before = self.db.read_bytes()
        self.reject(self.root, 'state_acl_not_private')
        self.assertEqual(self.db.read_bytes(), before)

    def test_junction_at_leaf_or_interior_is_refused(self):
        target = self.scratch / 'target'
        target.mkdir()
        child = target / 'state'
        with state_lease(child, create=True):
            pass
        db = child / 'state.db'
        db.write_bytes(b'fixture-db')
        link = self.scratch / 'junction'
        link.mkdir()
        set_junction(link, target)
        self.assertTrue(link.is_junction())
        self.assertEqual((link / 'state' / 'state.db').read_bytes(), b'fixture-db')
        self.reject(link, 'state_reparse_point')
        self.reject(link / 'state', 'state_reparse_point')
        self.assertEqual(db.read_bytes(), b'fixture-db')

    def test_hard_linked_database_and_all_named_sidecars_are_refused(self):
        self.create_root()
        self.db.write_bytes(b'fixture-db')
        for name in ('state.db-journal', 'state.db-wal', 'state.db-shm', 'state.db'):
            with self.subTest(name=name):
                member = self.root / name
                if member == self.db:
                    member.unlink()
                os.link(self.canary, member)
                self.assertEqual(member.stat().st_nlink, 2)
                self.reject(self.root, 'state_hard_link')
                self.assertEqual(member.read_bytes(), b'fixture-canary')
                member.unlink()

    def test_lease_blocks_adding_a_hard_link_to_an_existing_database(self):
        self.bootstrap_fixture_db()
        alias = self.scratch / 'late-alias'
        with state_lease(self.root):
            with self.assertRaises(OSError) as refused:
                os.link(self.db, alias)
            self.assertEqual(refused.exception.winerror, 32)
            self.assertFalse(alias.exists())
        os.link(self.db, alias)
        self.assertEqual(alias.stat().st_ino, self.db.stat().st_ino)
        self.reject(self.root, 'state_hard_link')

    def test_existing_managed_contents_do_not_authorize_reinitialization(self):
        self.create_root()
        (self.root / 'profiles').mkdir()
        self.reject(self.root, 'state_missing_database', create=True)
        self.assertFalse(self.db.exists())

    def test_lease_blocks_ordinary_root_and_interior_renames(self):
        parent = self.scratch / 'interior'
        parent.mkdir()
        root = parent / 'state'
        target = self.scratch / 'target'
        target.mkdir()
        (target / 'state.db').write_bytes(b'outside-db')
        with state_lease(root, create=True):
            pass
        moved_root = parent / 'moved'
        moved_parent = self.scratch / 'moved-interior'
        with state_lease(root):
            for source, destination in ((root, moved_root), (parent, moved_parent)):
                with self.subTest(source=source):
                    with self.assertRaises(OSError) as denied:
                        source.rename(destination)
                    self.assertIn(denied.exception.winerror, (5, 32))
                    self.assertFalse(destination.exists())
            with self.assertRaises(OSError) as denied:
                set_junction(root, target)  # GENERIC_WRITE requests share-checked access.
            self.assertEqual(denied.exception.winerror, 32)
            self.assertFalse(root.is_junction())
        root.rename(moved_root)
        parent.rename(moved_parent)
        free = moved_parent / moved_root.name
        set_junction(free, target)
        self.assertTrue(free.is_junction())
        self.assertEqual((target / 'state.db').read_bytes(), b'outside-db')

    def test_lease_blocks_posix_replacement_of_directory_and_database(self):
        self.create_root()
        replacement_root = self.scratch / 'replacement-dir'
        replacement_root.mkdir()
        with state_lease(self.root):
            with self.assertRaises(OSError) as refused:
                posix_replace(replacement_root, self.root)
            self.assertEqual(refused.exception.winerror, 32)
        posix_replace(replacement_root, self.root)
        self.assertFalse(replacement_root.exists())
        self.root.rmdir()
        self.bootstrap_fixture_db()
        replacement_db = self.root / 'replacement-db'
        replacement_db.write_bytes(b'distinct replacement bytes')
        before = self.db.read_bytes()
        with state_lease(self.root):
            with self.assertRaises(OSError) as refused:
                posix_replace(replacement_db, self.db)
            self.assertEqual(refused.exception.winerror, 32)
        self.assertEqual(self.db.read_bytes(), before)
        posix_replace(replacement_db, self.db)
        self.assertEqual(self.db.read_bytes(), b'distinct replacement bytes')

    def test_attribute_only_reparse_does_not_authorize_sqlite(self):
        self.create_root()
        target = self.scratch / 'target'
        target.mkdir()
        outside_db = target / 'state.db'
        outside_db.write_bytes(b'outside-db')
        with state_lease(self.root) as lease:
            # Attributes-only opens do not participate in read/write sharing.
            set_junction(self.root, target, access=0x100)  # FILE_WRITE_ATTRIBUTES
            self.assertTrue(self.root.is_junction())
            self.reject(self.root, 'state_reparse_point')
            with self.assertRaises(StateIsolationError) as refused:
                lease.connect(initialize=True)
            self.assertEqual(refused.exception.reason, 'sqlite_path_isolation_unverified')
        self.assertEqual(outside_db.read_bytes(), b'outside-db')
        self.assertEqual(list(target.iterdir()), [outside_db])

    def test_native_creation_does_not_follow_a_parent_retagged_during_traversal(self):
        parent = self.scratch / 'parent'
        parent.mkdir()
        candidate = parent / 'state'
        target = self.scratch / 'target'
        target.mkdir()
        marker = target / 'canary'
        marker.write_bytes(b'marker')
        native_open = winstate._native.open_path

        @contextmanager
        def retag_before_create(handle, name, *, directory, create_sd=None):
            if name == 'state' and create_sd is not None:
                set_junction(parent, target, access=0x100)
            with native_open(handle, name, directory=directory, create_sd=create_sd) as opened:
                yield opened

        with patch.object(winstate._native, 'open_path', retag_before_create):
            self.reject(candidate, 'state_path_unavailable', create=True)
        self.assertTrue(parent.is_junction())
        self.assertEqual(list(target.iterdir()), [marker])
        self.assertEqual(marker.read_bytes(), b'marker')

    def test_active_database_writer_and_sealed_database_name_conflict(self):
        self.bootstrap_fixture_db()
        destination = self.root / 'moved-db'
        with closing(open_sqlite(self.db, mode='rw')) as writer:
            writer.execute('BEGIN IMMEDIATE')
            self.reject(self.root, 'state_in_use')
        with state_lease(self.root):
            with self.assertRaises(OSError) as denied:
                self.db.rename(destination)
            self.assertIn(denied.exception.winerror, (5, 32))
        self.db.rename(destination)
        self.assertTrue(destination.exists())

    def test_sqlite_gate_does_not_create_or_modify_database(self):
        self.create_root()
        with state_lease(self.root) as lease:
            with self.assertRaises(StateIsolationError) as refused:
                lease.connect(initialize=True)
            self.assertEqual(refused.exception.reason, 'sqlite_path_isolation_unverified')
        self.assertEqual(list(self.root.iterdir()), [])
        self.bootstrap_fixture_db()
        before = self.db.read_bytes()
        with state_lease(self.root) as lease:
            with self.assertRaises(StateIsolationError) as refused:
                lease.connect()
            self.assertEqual(refused.exception.reason, 'sqlite_path_isolation_unverified')
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse(self.journal.exists())

    def test_raw_sqlite_fixture_commits_reopens_and_rolls_back(self):
        self.bootstrap_fixture_db()
        with closing(open_sqlite(self.db, mode='rw')) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE sample SET payload = ?', (b'uncommitted',))
            self.assertTrue(self.journal.exists())
            db.rollback()
            self.assertFalse(self.journal.exists())
        with closing(open_sqlite(self.db, mode='rw')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*), MIN(payload) FROM sample').fetchone(),
                             (12, b'x' * 8000))

    def test_raw_sqlite_delete_mode_conflicts_with_a_pinned_journal(self):
        self.bootstrap_fixture_db()
        with closing(open_sqlite(self.db, mode='rw')) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=DELETE').fetchone(), ('delete',))
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE sample SET payload = ?', (b'fixture-change',))
            with open_fixture(self.journal, 1, share=3):
                with self.assertRaises(sqlite3.OperationalError) as denied:
                    db.commit()
                self.assertEqual(denied.exception.sqlite_errorname, 'SQLITE_IOERR_DELETE')
                self.assertTrue(self.journal.exists())

    def test_raw_sqlite_persist_coexists_with_pin_but_reopens_in_delete_mode(self):
        self.bootstrap_fixture_db()
        with closing(open_sqlite(self.db, mode='rw')) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=PERSIST').fetchone(), ('persist',))
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE sample SET payload = ?', (b'persisted',))
            with open_fixture(self.journal, 1, share=3):
                db.commit()
                self.assertEqual(self.journal.read_bytes()[:28], b'\0' * 28)
        self.reject(self.root, 'state_recovery_unverified')
        with closing(open_sqlite(self.db, mode='rw')) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone(), ('delete',))
            self.assertEqual(db.execute('SELECT DISTINCT payload FROM sample').fetchall(),
                             [(b'persisted',)])

    def test_lease_refuses_hot_journal_that_raw_sqlite_recovers(self):
        self.bootstrap_fixture_db()
        before = self.db.read_bytes()
        code = (
            'import os, sqlite3, sys\n'
            'db = sqlite3.connect(sys.argv[1], uri=True, timeout=0.1)\n'
            'db.execute("PRAGMA journal_mode=DELETE")\n'
            'db.execute("PRAGMA synchronous=FULL")\n'
            'db.execute("PRAGMA temp_store=MEMORY")\n'
            'db.execute("PRAGMA cache_size=2")\n'
            'db.execute("BEGIN IMMEDIATE")\n'
            'db.execute("UPDATE sample SET payload=zeroblob(8000)")\n'
            'os._exit(23)\n'
        )
        child = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', code,
                                self.db.as_uri() + '?mode=rw'], cwd=self.scratch,
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assertEqual((child.returncode, child.stdout, child.stderr), (23, b'', b''))
        crashed_db, crashed_journal = self.db.read_bytes(), self.journal.read_bytes()
        self.assertNotEqual(crashed_db, before)
        self.assertTrue(crashed_journal.startswith(bytes.fromhex('d9d505f920a163d7')))
        self.reject(self.root, 'state_recovery_unverified')
        self.assertEqual(self.db.read_bytes(), crashed_db)
        self.assertEqual(self.journal.read_bytes(), crashed_journal)
        with closing(open_sqlite(self.db, mode='rw')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*), MIN(payload) FROM sample').fetchone(),
                             (12, b'x' * 8000))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse(self.journal.exists())
        with state_lease(self.root):
            pass


if __name__ == '__main__':
    unittest.main(verbosity=2)
