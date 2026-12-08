import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

RECEIPT = {'manifest_sha256': 'e' * 64, 'interpreter': 'tools/python/3.15.2/windows-amd64/python.exe'}


class ProfileRegistry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='gc-profiles-', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.conn = sqlite3.connect(self.root / 'state.db', isolation_level=None)
        self.addCleanup(self.conn.close)
        from gcprofile.profiles import Registry, StateConflict, StateSchemaError
        self.registry = Registry(self.conn)
        self.state_conflict = StateConflict
        self.schema_error = StateSchemaError

    def projection(self, *names, hint=None):
        data = {'schema_version': 1, 'name': names[0], 'aliases': list(names[1:])}
        if hint is not None:
            data['email_hint'] = hint
        path = self.root / 'allowlisted.json'
        path.write_text(json.dumps(data), encoding='utf-8')
        return path

    def test_repeat_setup_preserves_db_bytes_and_selected_default(self):
        self.assertTrue(self.registry.initialize('b' * 64, **RECEIPT))
        self.assertEqual(self.registry.resolve().name, 'acct1-pro')
        self.assertTrue(self.registry.add('work'))
        self.assertEqual(self.registry.resolve().name, 'acct1-pro')
        self.assertTrue(self.registry.use('work'))
        self.assertFalse(self.registry.use('work'))
        self.assertFalse(self.registry.add('work'))
        original = self.registry.resolve()
        before = (self.root / 'state.db').read_bytes()
        self.assertFalse(self.registry.initialize('b' * 64, **RECEIPT))
        self.assertEqual((self.root / 'state.db').read_bytes(), before)
        self.assertEqual(self.registry.resolve(), original)
        with self.assertRaises(self.state_conflict):
            self.registry.initialize('c' * 64, **RECEIPT)
        self.assertEqual((self.root / 'state.db').read_bytes(), before)

    def test_other_schema_is_not_bootstrapped(self):
        self.conn.execute('CREATE TABLE unrelated (name TEXT)')
        with self.assertRaises(self.schema_error):
            self.registry.initialize('a' * 64, **RECEIPT)
        self.assertEqual(self.conn.execute('PRAGMA user_version').fetchone(), (0,))
        self.assertEqual(self.conn.execute('SELECT name FROM sqlite_schema').fetchall(), [('unrelated',)])

    def test_newer_and_missing_current_schema_are_not_repaired(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        self.conn.execute('PRAGMA user_version = 99')
        with self.assertRaises(self.schema_error):
            self.registry.resolve()
        self.conn.execute('PRAGMA user_version = 1')
        self.conn.execute('DROP TABLE gc_setup')
        with self.assertRaises(self.schema_error):
            self.registry.initialize('a' * 64, **RECEIPT)

    def test_initial_import_fills_placeholder_without_rebinding_or_default_switch(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        original = self.registry.resolve()
        self.registry.add('job')
        self.registry.use('job')
        source = self.projection('Owner', 'acct1-pro', 'dev', hint='private@example.invalid')
        self.assertTrue(self.registry.import_metadata('acct1-pro', source))
        self.assertFalse(self.registry.import_metadata('acct1-pro', source))
        self.assertEqual(self.registry.resolve('owner'), original)
        self.assertEqual(self.registry.resolve('dev'), original)
        self.assertEqual(self.registry.resolve().name, 'job')
        view = self.registry.list()
        self.assertEqual(view, {'default': 'job', 'profiles': [
            {'name': 'acct1-pro', 'aliases': ['dev', 'owner']}, {'name': 'job', 'aliases': []}]})
        self.assertNotIn('private@example.invalid', str(view))
        self.assertNotIn(original.instance_id, str(view))

    def test_conflicting_import_and_changed_import_roll_back_all_aliases(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        self.registry.add('taken')
        source = self.projection('acct1-pro', 'earlier', 'taken')
        with self.assertRaises(self.state_conflict):
            self.registry.import_metadata('acct1-pro', source)
        with self.assertRaises(self.state_conflict):
            self.registry.resolve('earlier')
        self.assertTrue(self.registry.import_metadata('acct1-pro', self.projection('acct1-pro', 'earlier')))
        with self.assertRaises(self.state_conflict):
            self.registry.import_metadata('acct1-pro', self.projection('acct1-pro', 'other'))
        with self.assertRaises(self.state_conflict):
            self.registry.add('earlier')
        with self.assertRaises(self.state_conflict):
            self.registry.resolve('other')
        self.assertEqual(self.registry.resolve('earlier'), self.registry.resolve('acct1-pro'))

    def test_new_import_does_not_change_default(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        self.assertTrue(self.registry.import_metadata('test', self.projection('test', 'dev')))
        self.assertEqual(self.registry.resolve('dev').name, 'test')
        self.assertEqual(self.registry.resolve().name, 'acct1-pro')

    def test_corrupt_profile_identifier_cannot_escape_into_profile_paths(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        self.conn.execute("UPDATE gc_profiles SET instance_id = '../fixture'")
        with self.assertRaises(self.schema_error):
            self.registry.resolve()

    def test_missing_canonical_claim_is_rejected_not_hidden(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        self.registry.add('test')
        self.conn.execute("UPDATE gc_aliases SET alias = 'different' WHERE alias = 'test'")
        with self.assertRaises(self.schema_error):
            self.registry.list()

    def test_read_command_does_not_bootstrap_uninitialized_db(self):
        with self.assertRaises(self.schema_error):
            self.registry.list()
        self.assertEqual(self.conn.execute('PRAGMA user_version').fetchone(), (0,))
        self.assertEqual(self.conn.execute('SELECT name FROM sqlite_schema').fetchall(), [])


class SetupReceipt(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='gc-profiles-', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.conn = sqlite3.connect(Path(temp.name) / 'state.db', isolation_level=None)
        self.addCleanup(self.conn.close)
        from gcprofile.profiles import Registry, StateConflict, StateSchemaError

        self.Registry, self.StateConflict, self.StateSchemaError = Registry, StateConflict, StateSchemaError
        self.registry = Registry(self.conn)

    def test_pending_receipt_names_the_reserved_identity_and_completes_once(self):
        self.assertTrue(self.registry.initialize('a' * 64, **RECEIPT))
        receipt = self.registry.setup_receipt()
        self.assertEqual(receipt['state'], 'pending')
        self.assertEqual(receipt['archive_sha256'], 'a' * 64)
        self.assertEqual(receipt['manifest_sha256'], 'e' * 64)
        self.assertEqual(receipt['profile_name'], 'acct1-pro')
        self.assertEqual(receipt['default_alias'], 'acct1-pro')
        self.assertEqual(receipt['interpreter'], RECEIPT['interpreter'])
        self.assertEqual(receipt['profile_instance_id'], self.registry.resolve('acct1-pro').instance_id)
        self.assertTrue(self.registry.complete_setup())
        self.assertFalse(self.registry.complete_setup())
        self.assertEqual(self.registry.setup_receipt()['state'], 'complete')
        self.assertFalse(self.registry.initialize('a' * 64, **RECEIPT))
        self.assertEqual(self.registry.setup_receipt()['state'], 'complete')

    def test_a_different_manifest_interpreter_or_archive_cannot_replace_the_receipt(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        for change in ({'manifest_sha256': 'f' * 64}, {'interpreter': 'tools/python/3.14.10/windows-amd64/python.exe'},
                       {'archive_sha256': 'b' * 64}):
            with self.subTest(change=change), self.assertRaises(self.StateConflict):
                self.registry.initialize(*(('a' * 64,) if 'archive_sha256' not in change else (change['archive_sha256'],)),
                                         **(RECEIPT | change if 'archive_sha256' not in change else RECEIPT))
        self.assertEqual(self.registry.setup_receipt()['archive_sha256'], 'a' * 64)

    def test_only_a_bundle_relative_executable_member_is_accepted(self):
        for interpreter in (r'C:\abs\python.exe', '/abs/python.exe', 'python.exe',
                            'tools/../python.exe', r'tools\python.exe', 'tools/python.exe:evil',
                            'tools/python.txt', '', 'a' * 300 + '/python.exe'):
            with self.subTest(interpreter=interpreter), self.assertRaises(ValueError):
                self.registry.initialize('a' * 64, manifest_sha256='e' * 64, interpreter=interpreter)
        for digest in ('A' * 64, 'a' * 63, 'a' * 65, 1, None):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                self.registry.initialize('a' * 64, manifest_sha256=digest, interpreter=RECEIPT['interpreter'])

    def test_an_invalid_state_cannot_be_written_and_old_or_malformed_receipts_refuse(self):
        self.registry.initialize('a' * 64, **RECEIPT)
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE gc_setup SET state = 'unknown'")
        self.conn.execute('UPDATE gc_setup SET interpreter = ?', (r'C:\abs\python.exe',))
        with self.assertRaises(self.StateSchemaError):
            self.registry.setup_receipt()
        self.conn.execute('UPDATE gc_setup SET interpreter = ?', (RECEIPT['interpreter'],))
        self.conn.execute('PRAGMA user_version = 1')
        with self.assertRaises(self.StateSchemaError):
            self.registry.setup_receipt()


if __name__ == '__main__':
    unittest.main(verbosity=2)
