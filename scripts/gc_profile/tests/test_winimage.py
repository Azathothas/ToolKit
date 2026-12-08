from contextlib import closing, contextmanager
import ctypes as c
from ctypes import wintypes as w
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Queue
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch


ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile.profiles import Registry, StateConflict
from gcprofile.winstate import StateIsolationError, state_lease
from test_winstate import api, dacl_sddl, open_fixture, posix_replace, set_junction


BUNDLE = 'b' * 64
MANIFEST = 'c' * 64
INTERPRETER = 'tools/python/3.15.2/windows-amd64/python.exe'


def snapshot(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_nlink, path.read_bytes()


@unittest.skipUnless(os.name == 'nt', 'requires native Windows NTFS')
class WindowsImage(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ROOT, prefix='winimage-')
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.root = self.scratch / 'private 雪 image'
        self.db = self.root / 'state.db'
        self.canary = self.scratch / 'outside-canary'
        self.canary.write_bytes(b'outside-canary')
        self.outside = snapshot(self.canary)

    def test_native_create_relative_flush_publish_and_refuse_collision(self):
        from gcprofile import _winstate_native as nt

        class Rename(c.Structure):
            _fields_ = [('flags', w.DWORD), ('parent', w.HANDLE), ('length', w.DWORD),
                        ('leaf', w.WCHAR * 64)]

        set_info = api('ntdll', 'NtSetInformationFile', w.LONG, w.HANDLE,
                       c.POINTER(nt._IoStatus), w.LPVOID, w.ULONG, w.DWORD)
        write = api('kernel32', 'WriteFile', w.BOOL, w.HANDLE, w.LPVOID,
                    w.DWORD, c.POINTER(w.DWORD), w.LPVOID)
        flush = api('kernel32', 'FlushFileBuffers', w.BOOL, w.HANDLE)

        @contextmanager
        def create_stage(parent, leaf):
            name = nt._UnicodeString(len(leaf) * 2, (len(leaf) + 1) * 2, leaf)
            handle = w.HANDLE()
            io = nt._IoStatus()
            with nt.private_directory_sd(nt.current_user()) as sd:
                attrs = nt._ObjectAttributes(c.sizeof(nt._ObjectAttributes), parent,
                                             c.pointer(name), 0x1040, sd, None)
                status = nt._nt_open(c.byref(handle), 0x00130083, c.byref(attrs),
                                     c.byref(io), None, 0x80, 0, 2, 0x00200060, None, 0)
            self.assertEqual(status, 0, ('NtCreateFile', hex(status & 0xffffffff),
                                         nt._to_dos_error(status)))
            try:
                yield handle
            finally:
                nt._close(handle)

        with state_lease(self.root, create=True):
            pass
        target = self.root / 'fixture-target'
        with open_fixture(self.root, 0x00120081, share=3) as parent:
            for index, expected in enumerate((0, 0xc0000035)):
                stage = self.root / f'fixture-stage-{index}'
                payload = (b'original fixture', b'refused fixture')[index]
                with create_stage(parent, stage.name) as handle:
                    count = w.DWORD()
                    self.assertTrue(write(handle, payload, len(payload), c.byref(count), None),
                                    ('WriteFile', c.get_last_error()))
                    self.assertEqual(count.value, len(payload))
                    self.assertTrue(flush(handle), ('FlushFileBuffers', c.get_last_error()))
                    stage_info = nt.information(handle)
                    rename = Rename(0, parent, 2 * len(target.name), target.name)
                    io = nt._IoStatus()
                    status = set_info(handle, c.byref(io), c.byref(rename), c.sizeof(rename), 65)
                    self.assertEqual(status & 0xffffffff, expected,
                                     ('NtSetInformationFile(65)', hex(status & 0xffffffff),
                                      nt._to_dos_error(status)))
                if index == 0:
                    published = snapshot(target)
                    self.assertEqual(published[1:], ((stage_info.index_high << 32) |
                                                     stage_info.index_low, 1, payload))
                    self.assertFalse(stage.exists())
                    self.assertTrue(dacl_sddl(target).startswith('D:P'))
                else:
                    self.assertEqual(snapshot(target), published)
                    self.assertEqual(snapshot(stage)[1:], ((stage_info.index_high << 32) |
                                                          stage_info.index_low, 1, payload))
        self.assertEqual(snapshot(self.canary), self.outside)

    def test_registry_bootstrap_reopen_and_same_bundle_keep_bytes_and_ids(self):
        from gcprofile import winimage

        self.assertTrue(winimage.run_registry(self.root, lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER),
                                              initialize=True))
        before = snapshot(self.db)
        lock = snapshot(self.root / 'state.db.lock')
        self.assertEqual(winimage.run_registry(self.root, lambda r: r.resolve()).name, 'acct1-pro')
        self.assertFalse(winimage.run_registry(self.root, lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER),
                                               initialize=True))
        self.assertEqual(snapshot(self.db), before)
        self.assertEqual(snapshot(self.root / 'state.db.lock'), lock)
        self.assertEqual({p.name for p in self.root.iterdir()}, {'state.db', 'state.db.lock'})
        for leaf in self.root.iterdir():
            acl = dacl_sddl(leaf)
            self.assertTrue(acl.startswith('D:P'), acl)
            self.assertNotIn(';;;WD)', acl)
        self.assertEqual(snapshot(self.canary), self.outside)

    def run_image(self, operation, *, initialize=False):
        from gcprofile.winimage import run_registry
        return run_registry(self.root, operation, initialize=initialize)

    def bootstrap(self):
        self.assertTrue(self.run_image(lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER), initialize=True))

    def inventory(self):
        return {leaf.name: snapshot(leaf) for leaf in self.root.iterdir()}

    def refuse(self, reason, operation=None, *, initialize=False):
        def unreachable(registry):
            self.fail('refused namespace reached the Registry callback')
        with self.assertRaises(StateIsolationError) as caught:
            self.run_image(operation or unreachable, initialize=initialize)
        if reason is not None:
            self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn(str(self.scratch), str(caught.exception))
        self.assertEqual(snapshot(self.canary), self.outside)

    def test_latest_adjacent_generation_and_noop_preserve_history(self):
        self.bootstrap()
        initial = self.inventory()
        self.assertTrue(self.run_image(lambda r: r.add('second')))
        first = self.inventory()
        self.assertEqual(set(first) - set(initial), {'state.db.g0001'})
        self.assertTrue(self.run_image(lambda r: r.use('second')))
        published = self.inventory()
        self.assertEqual(set(published) - set(first), {'state.db.g0002'})
        for leaf, before in first.items():
            self.assertEqual(published[leaf], before)
        self.assertNotEqual(published['state.db.g0001'][1], published['state.db.g0002'][1])
        self.assertEqual(self.run_image(lambda r: r.resolve()).name, 'second')
        self.assertFalse(self.run_image(lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER), initialize=True))
        self.assertFalse(self.run_image(lambda r: r.use('second')))
        self.assertEqual(self.inventory(), published)
        with self.assertRaises(StateConflict):
            self.run_image(lambda r: r.initialize('c' * 64, manifest_sha256=MANIFEST, interpreter=INTERPRETER), initialize=True)
        self.assertEqual(self.inventory(), published)

    def test_absent_initial_and_gapped_sequence_are_not_bootstrap(self):
        self.bootstrap()
        self.assertTrue(self.run_image(lambda r: r.add('second')))
        first = self.root / 'state.db.g0001'
        gap = self.root / 'state.db.g0002'
        first.rename(gap)
        before = self.inventory()
        self.refuse('image_generation_gap', initialize=True)
        self.assertEqual(self.inventory(), before)
        gap.rename(first)
        self.db.unlink()  # Only this test's private fixture.
        before = self.inventory()
        self.refuse('image_missing_database', initialize=True)
        self.assertEqual(self.inventory(), before)

    def test_lock_only_root_cannot_silently_reinitialize_after_initial_loss(self):
        self.bootstrap()
        self.db.unlink()  # Simulate loss of the only committed fixture image.
        before = self.inventory()
        self.refuse('image_missing_database', initialize=True)
        self.assertEqual(self.inventory(), before)

    def test_missing_lock_cannot_adopt_existing_managed_data(self):
        with state_lease(self.root, create=True):
            pass
        self.refuse('image_missing_database')
        self.assertEqual(list(self.root.iterdir()), [])
        (self.root / 'profiles').mkdir()
        self.refuse('image_missing_lock', initialize=True)
        self.assertEqual([p.name for p in self.root.iterdir()], ['profiles'])
        (self.root / 'profiles').rmdir()
        self.db.write_bytes(b'other-state')
        before = self.inventory()
        self.refuse('image_missing_lock', initialize=True)
        self.assertEqual(self.inventory(), before)

    def test_latest_corrupt_wal_or_oversized_cannot_fall_back(self):
        self.bootstrap()
        self.assertTrue(self.run_image(lambda r: r.add('second')))
        base = snapshot(self.db)
        latest = self.root / 'state.db.g0001'
        valid = latest.read_bytes()
        wal = valid[:18] + b'\x02\x02' + valid[20:]
        bad_page = valid[:100] + b'\xff' + valid[101:]
        for malformed, reason in ((valid[:-1], 'image_invalid_database'),
                                  (wal, 'image_invalid_database'),
                                  (bad_page, 'image_sqlite_refused'),
                                  (b'x' * (1048576 + 1), 'image_too_large')):
            with self.subTest(reason=reason, size=len(malformed)):
                latest.write_bytes(malformed)
                before = self.inventory()
                self.refuse(reason)
                self.assertEqual(self.inventory(), before)
                self.assertEqual(snapshot(self.db), base)
        latest.write_bytes(valid)
        self.assertEqual(list(self.run_image(lambda r: r.list())['profiles']),
                         [{'name': 'acct1-pro', 'aliases': []}, {'name': 'second', 'aliases': []}])

    def test_hard_linked_state_lock_and_orphan_are_refused(self):
        self.bootstrap()
        for name in ('state.db', 'state.db.lock', 'state.db.stage-' + '1' * 32):
            with self.subTest(leaf=name):
                leaf = self.root / name
                original = self.scratch / 'original'
                if leaf.exists():
                    leaf.rename(original)
                os.link(self.canary, leaf)
                shared = snapshot(leaf)
                self.assertEqual(shared[1:], (self.outside[1], 2, self.outside[3]))
                with self.assertRaises(StateIsolationError) as caught:
                    self.run_image(lambda r: self.fail('opened hard link'))
                self.assertEqual(caught.exception.reason, 'state_hard_link')
                self.assertEqual(snapshot(leaf), shared)
                self.assertEqual(snapshot(self.canary), shared)
                leaf.unlink()
                if original.exists():
                    original.rename(leaf)
        self.assertEqual(snapshot(self.canary), self.outside)

    def test_reparse_root_and_member_do_not_touch_target(self):
        target = self.scratch / 'other-root'
        target.mkdir()
        marker = target / 'state.db'
        marker.write_bytes(b'outside fixture')
        expected = snapshot(marker)
        self.root.mkdir()
        set_junction(self.root, target)
        self.assertTrue(self.root.is_junction())
        self.refuse('state_reparse_point', initialize=True)
        self.root.rmdir()
        self.bootstrap()
        latest = self.root / 'state.db.g0001'
        latest.mkdir()
        set_junction(latest, target)
        self.assertTrue(latest.is_junction())
        self.refuse(None)
        self.assertTrue(latest.is_junction())
        self.assertEqual(list(target.iterdir()), [marker])
        self.assertEqual(snapshot(marker), expected)

    def test_root_retagged_after_verification_cannot_bootstrap_into_target(self):
        from gcprofile import winimage

        outside = self.scratch / 'junction-target'
        outside.mkdir()
        marker = outside / 'state.db'
        marker.write_bytes(b'outside fixture')
        before = snapshot(marker)
        open_lock = winimage._open_lock

        def retag_then_open(stack, root, create):
            set_junction(self.root, outside, access=0x100)  # FILE_WRITE_ATTRIBUTES
            self.assertTrue(self.root.is_junction())
            return open_lock(stack, root, create)

        with patch.object(winimage, '_open_lock', retag_then_open):
            self.refuse(None, initialize=True)
        self.assertTrue(self.root.is_junction())
        self.assertEqual(list(outside.iterdir()), [marker])
        self.assertEqual(snapshot(marker), before)
        self.root.rmdir()
        self.bootstrap()

    def test_late_junction_at_rename_is_not_followed_or_replaced(self):
        from gcprofile.winimage import _io

        self.bootstrap()
        old = self.inventory()
        outside = self.scratch / 'junction-target'
        outside.mkdir()
        marker = outside / 'state.db.g0001'
        marker.write_bytes(b'outside destination')
        before = snapshot(marker)
        late = self.root / marker.name
        planted = []
        rename = _io.rename_new

        def retag_then_rename(root, source, destination):
            self.assertEqual(destination, late.name)
            with self.assertRaises(OSError) as caught:
                set_junction(self.root, outside, access=0x100)
            self.assertEqual(caught.exception.winerror, 145)  # ERROR_DIR_NOT_EMPTY
            late.mkdir()
            set_junction(late, outside, access=0x100)
            self.assertTrue(late.is_junction())
            stat = late.lstat()
            planted.append((stat.st_dev, stat.st_ino, stat.st_nlink))
            rename(root, source, destination)

        with patch.object(_io, 'rename_new', retag_then_rename):
            self.refuse('image_target_exists', lambda r: r.add('unpublished'))
        self.assertFalse(self.root.is_junction())
        self.assertTrue(late.is_junction())
        stat = late.lstat()
        self.assertEqual([(stat.st_dev, stat.st_ino, stat.st_nlink)], planted)
        self.assertEqual(list(outside.iterdir()), [marker])
        self.assertEqual(snapshot(marker), before)
        late.rmdir()
        for leaf, expected in old.items():
            self.assertEqual(snapshot(self.root / leaf), expected)
        self.assertEqual(self.run_image(lambda r: r.list())['profiles'], [{'name': 'acct1-pro', 'aliases': []}])

    def test_broad_acl_on_root_lock_and_image_is_refused(self):
        self.bootstrap()
        get_system = api('kernel32', 'GetSystemDirectoryW', w.UINT, w.LPWSTR, w.UINT)
        system = c.create_unicode_buffer(260)
        self.assertTrue(0 < get_system(system, len(system)) < len(system))
        tool = str(Path(system.value) / 'icacls.exe')
        for member in (self.root, self.root / 'state.db.lock', self.db):
            with self.subTest(leaf=member.name):
                before = self.inventory()
                granted = subprocess.run([tool, str(member), '/grant', '*S-1-1-0:(RX)'],
                                         cwd=self.scratch, stdin=subprocess.DEVNULL,
                                         capture_output=True, timeout=8)
                self.assertEqual(granted.returncode, 0, granted.stderr)
                self.assertIn(';;;WD)', dacl_sddl(member))
                self.refuse('state_acl_not_private')
                self.assertEqual(self.inventory(), before)
                restored = subprocess.run([tool, str(member), '/remove:g', '*S-1-1-0'],
                                          cwd=self.scratch, stdin=subprocess.DEVNULL,
                                          capture_output=True, timeout=8)
                self.assertEqual(restored.returncode, 0, restored.stderr)
                self.assertNotIn(';;;WD)', dacl_sddl(member))
        self.assertEqual(self.run_image(lambda r: r.resolve()).name, 'acct1-pro')

    def test_noncanonical_leaves_and_sidecars_are_refused(self):
        self.bootstrap()
        for name, reason in (('state.db-journal', 'image_unexpected_entry'),
                             ('state.db-wal', 'image_unexpected_entry'),
                             ('state.db-shm', 'image_unexpected_entry'),
                             ('state.db.g1', 'image_unexpected_entry'),
                             ('STATE.DB.G0001', 'image_unexpected_entry'),
                             ('state.db.g0000', 'image_generation_limit')):
            with self.subTest(leaf=name):
                leaf = self.root / name
                leaf.write_bytes(b'not state')
                before = self.inventory()
                self.refuse(reason)
                self.assertEqual(self.inventory(), before)
                leaf.unlink()

    def test_expected_target_planted_at_final_rename_is_never_replaced(self):
        from gcprofile.winimage import _io

        for generation in (0, 1):
            with self.subTest(generation=generation):
                self.root = self.scratch / f'collision-{generation}'
                self.db = self.root / 'state.db'
                if generation:
                    self.bootstrap()
                leaf = 'state.db.g0001' if generation else 'state.db'
                target = self.root / leaf
                baseline = self.inventory() if self.root.exists() else {}
                planted = []
                rename = _io.rename_new

                def plant_then_publish(root, source, destination):
                    self.assertEqual(destination, leaf)
                    with target.open('xb') as fixture:
                        fixture.write(b'never replace this identity')
                    planted.append(snapshot(target))
                    rename(root, source, destination)

                operation = (lambda r: r.add('loser')) if generation else (lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER))
                with patch.object(_io, 'rename_new', plant_then_publish):
                    self.refuse('image_target_exists', operation, initialize=not generation)
                self.assertEqual(snapshot(target), planted[0])
                for name, before in baseline.items():
                    self.assertEqual(snapshot(self.root / name), before)
                target.unlink()  # Only the planted fixture; the backend never prunes.
                if not generation:
                    before = self.inventory()
                    self.assertEqual(sum(name.startswith('state.db.stage-') for name in before), 1)
                    self.refuse('image_missing_database', initialize=True)
                    self.assertEqual(self.inventory(), before)

    def test_generation_limit_leaves_existing_files_unchanged(self):
        self.bootstrap()
        old = snapshot(self.db)
        for generation in range(1, 16):
            self.assertTrue(self.run_image(lambda r: r.add(f'alias-{generation}')))
        before = self.inventory()
        self.assertEqual(len(before), 17)
        self.assertEqual(old, before['state.db'])
        self.assertIn('state.db.g0015', before)
        self.assertFalse(self.run_image(lambda r: r.add('alias-15')))
        self.refuse('image_generation_limit', lambda r: r.add('alias-16'))
        self.assertEqual(self.inventory(), before)

    def test_orphan_stages_are_never_authoritative_and_count_against_work(self):
        self.bootstrap()
        orphan = self.root / ('state.db.stage-' + '2' * 32)
        orphan.write_bytes(b'SQLite format 3\0-partial')
        self.assertEqual(self.run_image(lambda r: r.resolve()).name, 'acct1-pro')
        for index in range(29):
            (self.root / f'state.db.stage-{index:032x}').write_bytes(b'untouched')
        before = self.inventory()
        self.assertEqual(len(before), 32)
        self.assertFalse(self.run_image(lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER)))
        self.refuse('image_entry_limit', lambda r: r.add('second'))
        self.assertEqual(self.inventory(), before)
        extra = self.root / ('state.db.stage-' + '3' * 32)
        extra.write_bytes(b'over entry limit')
        before = self.inventory()
        self.refuse('image_entry_limit')
        self.assertEqual(self.inventory(), before)

    def test_sqlite_is_memory_only_and_unfinished_sql_never_publishes(self):
        self.bootstrap()
        before = self.inventory()
        external = self.scratch / 'must-not-create.db'

        def check(registry):
            db = registry._conn
            for key, value in (('journal_mode', 'memory'), ('temp_store', 2),
                               ('trusted_schema', 0), ('synchronous', 2)):
                self.assertEqual(db.execute(f'PRAGMA {key}').fetchone(), (value,))
            for sql, args in (('ATTACH DATABASE ? AS outside', (str(self.canary),)),
                              ('VACUUM INTO ?', (str(external),)),
                              ('PRAGMA temp_store=FILE', ()),
                              ('PRAGMA trusted_schema=ON', ())):
                with self.assertRaises(sqlite3.DatabaseError):
                    db.execute(sql, args)
            self.assertEqual(registry.resolve().name, 'acct1-pro')
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE gc_profiles SET ag_metadata=?', ('not committed',))

        self.refuse('image_transaction_open', check)
        self.assertFalse(external.exists())
        self.assertEqual(self.inventory(), before)

    def test_sqlite_defensive_flags_and_compile_limits_are_read_back(self):
        self.bootstrap()
        before = self.inventory()

        def inspect(registry):
            db = registry._conn
            for setting, value in ((sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True),
                                   (sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False),
                                   (sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, False)):
                self.assertIs(db.getconfig(setting), value)
            for limit, value in ((sqlite3.SQLITE_LIMIT_SQL_LENGTH, 8192),
                                 (sqlite3.SQLITE_LIMIT_VDBE_OP, 1024),
                                 (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 64),
                                 (sqlite3.SQLITE_LIMIT_WORKER_THREADS, 0)):
                self.assertEqual(db.getlimit(limit), value)
            return (db.execute('SELECT 1').fetchone(), registry.resolve().name)

        self.assertEqual(self.run_image(inspect), ((1,), 'acct1-pro'))
        self.assertEqual(self.inventory(), before)

    def test_sqlite_sql_text_and_vm_program_limits_leave_no_publication(self):
        cases = (('SELECT 1' + ' ' * 8192, 'image_sqlite_refused'),
                 ('SELECT ' + ','.join(['1'] * 1500), 'image_sqlite_resource'))
        for statement, reason in cases:
            with self.subTest(reason=reason):
                self.root = self.scratch / reason
                self.db = self.root / 'state.db'
                self.bootstrap()
                before = self.inventory()
                with closing(sqlite3.connect(':memory:')) as control:
                    self.assertEqual(control.execute(statement).fetchone()[0], 1)

                def exceed(registry):
                    self.assertTrue(registry.add('not-published'))
                    registry._conn.execute(statement).fetchone()

                self.refuse(reason, exceed)
                self.assertEqual(self.inventory(), before)
                self.assertEqual(self.run_image(lambda r: r.list())['profiles'],
                                 [{'name': 'acct1-pro', 'aliases': []}])

    def test_sqlite_vm_progress_limit_is_sticky_after_interrupt(self):
        self.bootstrap()
        before = self.inventory()
        numbers = '(' + ' UNION ALL '.join(f'SELECT {index} AS n' for index in range(1, 9)) + ')'
        columns = 'abcdef'
        statement = ('SELECT 1 FROM ' + ' CROSS JOIN '.join(f'{numbers} {name}' for name in columns)
                     + ' WHERE ' + '+'.join(f'{name}.n' for name in columns) + ' < 0')
        with closing(sqlite3.connect(':memory:')) as control:
            self.assertEqual(control.execute(statement).fetchall(), [])

        def exceed(registry):
            self.assertTrue(registry.add('not-published'))
            with self.assertRaises(sqlite3.OperationalError) as caught:
                registry._conn.execute(statement).fetchall()
            self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)

        self.refuse('image_sqlite_vm_steps', exceed)
        self.assertEqual(self.inventory(), before)
        self.assertEqual(self.run_image(lambda r: r.list())['profiles'], [{'name': 'acct1-pro', 'aliases': []}])

    def test_sqlite_operation_return_after_deadline_cannot_publish(self):
        self.bootstrap()
        before = self.inventory()
        clock = [0.0]

        def exceed(registry):
            self.assertTrue(registry.add('not-published'))
            clock[0] = 10.0

        with patch('gcprofile.winimage.monotonic', lambda: clock[0], create=True):
            self.refuse('image_sqlite_deadline', exceed)
        self.assertEqual(self.inventory(), before)
        self.assertEqual(self.run_image(lambda r: r.list())['profiles'], [{'name': 'acct1-pro', 'aliases': []}])

    def test_sqlite_growth_cutoff_does_not_create_a_stage(self):
        self.bootstrap()
        before = self.inventory()

        def grow(registry):
            registry._conn.execute('UPDATE gc_profiles SET ag_metadata=?', ('x' * 1035000,))

        self.refuse('image_too_large', grow)
        self.assertEqual(self.inventory(), before)

    def test_lock_identity_is_compared_with_the_handle_that_was_locked(self):
        from gcprofile.winimage import _io

        self.bootstrap()
        before = self.inventory()
        open_leaf = _io.open_leaf
        information = _io.nt.information
        lock_handles = []

        @contextmanager
        def track_lock(parent, name, **options):
            with open_leaf(parent, name, **options) as handle:
                if name == 'state.db.lock':
                    lock_handles.append(handle.value)
                yield handle

        def report_changed_id(handle):
            info = information(handle)
            if len(lock_handles) == 2 and handle.value == lock_handles[1]:
                info.index_low ^= 1
            return info

        with patch.object(_io, 'open_leaf', track_lock), patch.object(_io.nt, 'information', report_changed_id):
            self.refuse('image_lock_changed')
        self.assertEqual(len(set(lock_handles)), 2)
        self.assertEqual(self.inventory(), before)
        self.assertEqual(self.run_image(lambda r: r.resolve()).name, 'acct1-pro')

    def worker_argv(self, command):
        return [sys.executable, '-I', '-B', '-X', 'utf8', str(Path(__file__).absolute()),
                '--worker', command, str(self.root)]

    def worker(self, command):
        child = subprocess.run(self.worker_argv(command), cwd=self.scratch,
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=8)
        self.assertEqual(child.returncode, 0, (child.stdout, child.stderr))
        self.assertEqual(child.stderr, b'')
        return json.loads(child.stdout)

    @contextmanager
    def paused_worker(self, command):
        with subprocess.Popen(self.worker_argv(command), cwd=self.scratch, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            lines = Queue(1)
            Thread(target=lambda: lines.put(child.stdout.readline()), daemon=True).start()
            try:
                ready = lines.get(timeout=8)
                self.assertTrue(ready, 'child exited before the intended checkpoint')
                yield child, json.loads(ready)
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=8)

    def test_first_bootstrap_owns_exclusion_from_the_lock_creation_syscall(self):
        with self.paused_worker('bootstrap-owner') as (owner, ready):
            self.assertEqual(ready, {'phase': 'lock-created'})
            self.assertEqual({p.name for p in self.root.iterdir()}, {'state.db.lock'})
            with self.paused_worker('bootstrap-peer') as (peer, observed):
                owner_out, owner_err = owner.communicate(b'1', timeout=8)
                if observed == {'phase': 'peer-acquired'}:
                    peer_out, peer_err = peer.communicate(b'1', timeout=8)
                    self.fail(f'Peer acquired the lease before creator: '
                              f'creator={json.loads(owner_out)}, peer={json.loads(peer_out)}, '
                              f'left={sorted(p.name for p in self.root.iterdir())}, '
                              f'stderr={(owner_err, peer_err)}')
                self.assertEqual(observed, {'error': 'image_in_use'})
                self.assertEqual(peer.wait(timeout=8), 0)
                self.assertEqual(peer.stderr.read(), b'')
            self.assertEqual((owner.returncode, json.loads(owner_out), owner_err), (0, {'created': True}, b''))
        before = self.inventory()
        self.assertEqual(self.worker('bootstrap'), {'created': False})
        self.assertEqual(self.inventory(), before)
        self.assertEqual(snapshot(self.canary), self.outside)

    def test_killed_first_bootstrap_releases_exclusion_without_permitting_adoption(self):
        with self.paused_worker('bootstrap-owner') as (owner, ready):
            self.assertEqual(ready, {'phase': 'lock-created'})
            self.assertEqual(self.worker('read'), {'error': 'image_in_use'})
            owner.kill()
            self.assertNotEqual(owner.wait(timeout=8), 0)
        before = self.inventory()
        self.assertEqual(before.keys(), {'state.db.lock'})
        self.assertEqual(self.worker('bootstrap'), {'error': 'image_missing_database'})
        self.assertEqual(self.inventory(), before)
        self.assertEqual(snapshot(self.canary), self.outside)

    def test_second_process_busy_then_reloads_both_writes(self):
        self.bootstrap()
        original = self.inventory()
        lock = self.root / 'state.db.lock'
        replacement = self.scratch / 'different-lock'
        replacement.write_bytes(b'different identity')
        candidate = snapshot(replacement)
        with self.paused_worker('hold') as (holder, ready):
            self.assertEqual(ready, {'phase': 'hold'})
            self.assertEqual(self.worker('second'), {'error': 'image_in_use'})
            self.assertEqual({p.name for p in self.root.iterdir()}, original.keys())
            self.assertEqual(snapshot(self.db), original[self.db.name])
            with self.assertRaises(PermissionError):
                lock.read_bytes()  # The exclusive open blocks other data handles.
            with self.assertRaises(OSError) as caught:
                posix_replace(replacement, lock)
            self.assertEqual(caught.exception.winerror, 32)
            self.assertEqual(snapshot(replacement), candidate)
            info = lock.stat()
            self.assertEqual((info.st_dev, info.st_ino, info.st_nlink), original[lock.name][:3])
            stdout, stderr = holder.communicate(b'1', timeout=8)
            self.assertEqual((holder.returncode, json.loads(stdout), stderr), (0, {'added': True}, b''))
        self.assertEqual(self.worker('second'), {'added': True})
        self.assertEqual(self.worker('read'), {'profiles': ['acct1-pro', 'first', 'second']})
        self.assertEqual(set(self.inventory()) - original.keys(), {'state.db.g0001', 'state.db.g0002'})
        self.assertEqual(snapshot(lock), original[lock.name])
        self.assertEqual(snapshot(self.canary), self.outside)

    def test_terminate_process_after_partial_write_flush_and_rename(self):
        for trial in range(2):
            for phase in ('partial', 'flushed', 'published'):
                with self.subTest(trial=trial, phase=phase):
                    self.root = self.scratch / f'kill-{trial}-{phase}'
                    self.db = self.root / 'state.db'
                    self.bootstrap()
                    before = self.inventory()
                    lock = before['state.db.lock']
                    with self.paused_worker(phase) as (writer, ready):
                        self.assertEqual(ready['phase'], phase)
                        writer.kill()
                        self.assertNotEqual(writer.wait(timeout=8), 0)
                    after = self.inventory()
                    self.assertEqual(after['state.db'], before['state.db'])
                    self.assertEqual(after['state.db.lock'], lock)
                    created = set(after) - before.keys()
                    self.assertEqual(len(created), 1)
                    new_leaf, = created
                    if phase == 'published':
                        self.assertEqual(new_leaf, 'state.db.g0001')
                        self.assertEqual(after[new_leaf][1], ready['inode'])
                        self.assertEqual(sha256(after[new_leaf][3]).hexdigest(), ready['sha256'])
                        self.assertEqual(self.worker('read'), {'profiles': ['acct1-pro', 'published']})
                        self.assertEqual(self.worker('replay'), {'added': False})
                    else:
                        self.assertRegex(new_leaf, r'^state\.db\.stage-[0-9a-f]{32}$')
                        stage = after[new_leaf][3]
                        self.assertEqual(len(stage), ready['bytes'])
                        self.assertEqual(sha256(stage).hexdigest(), ready['sha256'])
                        self.assertEqual(self.worker('read'), {'profiles': ['acct1-pro']})
                        if phase == 'flushed':
                            with closing(sqlite3.connect(':memory:')) as raw:
                                raw.deserialize(stage)
                                self.assertEqual(Registry(raw).resolve('published').name, 'published')
                    self.assertEqual(self.inventory(), after)
                    self.assertEqual(snapshot(self.canary), self.outside)


def _worker(command, root):
    from gcprofile.winimage import _io, _snapshot, run_registry

    def pause(message):
        print(json.dumps(message), flush=True)
        if sys.stdin.buffer.read(1) != b'1':
            raise RuntimeError('checkpoint not released')

    def hold(registry):
        added = registry.add('first')
        pause({'phase': 'hold'})
        return added

    def read(registry):
        return [item['name'] for item in registry.list()['profiles']]

    def publish(registry):
        return registry.add('published')

    data = None
    write = _io.write
    flush = _io.flush
    rename = _io.rename_new

    def write_cut(handle, image):
        nonlocal data
        data = image if command != 'partial' else image[:len(image) // 2]
        write(handle, data)
        if command == 'partial':
            pause({'phase': command, 'bytes': len(data), 'sha256': sha256(data).hexdigest()})

    def flush_cut(handle):
        flush(handle)
        if command == 'flushed':
            pause({'phase': command, 'bytes': len(data), 'sha256': sha256(data).hexdigest()})

    def rename_cut(parent, handle, destination):
        rename(parent, handle, destination)
        info = _io.nt.information(handle)
        pause({'phase': command, 'sha256': sha256(data).hexdigest(),
               'inode': (info.index_high << 32) | info.index_low})

    open_leaf = _io.open_leaf

    @contextmanager
    def after_lock_creation(parent, name, **options):
        with open_leaf(parent, name, **options) as handle:
            if name == 'state.db.lock' and options.get('create_sd') is not None:
                pause({'phase': 'lock-created'})
            yield handle

    def after_peer_acquires(*args, **options):
        pause({'phase': 'peer-acquired'})
        return _snapshot(*args, **options)

    try:
        if command == 'bootstrap-owner':
            with patch.object(_io, 'open_leaf', after_lock_creation):
                result = {'created': run_registry(root, lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER), initialize=True)}
        elif command == 'bootstrap-peer':
            with patch('gcprofile.winimage._snapshot', after_peer_acquires):
                result = {'created': run_registry(root, lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER), initialize=True)}
        elif command == 'bootstrap':
            result = {'created': run_registry(root, lambda r: r.initialize(BUNDLE, manifest_sha256=MANIFEST, interpreter=INTERPRETER), initialize=True)}
        elif command == 'hold':
            result = {'added': run_registry(root, hold)}
        elif command == 'read':
            result = {'profiles': run_registry(root, read)}
        elif command == 'second':
            result = {'added': run_registry(root, lambda r: r.add('second'))}
        elif command == 'replay':
            result = {'added': run_registry(root, publish)}
        else:
            with patch.object(_io, 'write', write_cut), patch.object(_io, 'flush', flush_cut):
                if command == 'published':
                    with patch.object(_io, 'rename_new', rename_cut):
                        result = {'added': run_registry(root, publish)}
                else:
                    result = {'added': run_registry(root, publish)}
    except StateIsolationError as error:
        result = {'error': error.reason}
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--worker':
        _worker(sys.argv[2], Path(sys.argv[3]))
    else:
        unittest.main(verbosity=2)
