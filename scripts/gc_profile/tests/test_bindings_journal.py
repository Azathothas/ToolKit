import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gcprofile import profiles
from gcprofile.profiles import Registry, StateConflict, StateSchemaError


CLIENT = 'fixture.apps.googleusercontent.com'
ADAPTER = '7' * 64
PROJECT = 'fixture-quota-project'
SUBJECT = 'fixture-subject-0001'
OTHER_SUBJECT = 'fixture-subject-0002'
RECEIPT = {'manifest_sha256': 'e' * 64, 'interpreter': 'tools/python/3.15.2/windows-amd64/python.exe'}


def generation():
    return str(uuid4())


class BindingRecord(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='gc-binding-', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.conn = sqlite3.connect(Path(temp.name) / 'state.db', isolation_level=None)
        self.addCleanup(self.conn.close)
        self.registry = Registry(self.conn)
        self.assertTrue(self.registry.initialize('b' * 64, **RECEIPT))
        self.assertTrue(self.registry.add('work'))

    def bind(self, name=None, *, subject=SUBJECT, revision=0, client=CLIENT, adapter=ADAPTER,
             project=PROJECT, credential=None):
        credential = credential or (generation(), '1' * 64)
        return self.registry.bind(name, client=client, adapter=adapter, project=project, subject=subject,
                                  generation=credential[0], digest=credential[1],
                                  expected_revision=revision)

    def refuses(self, action):
        with self.assertRaises(StateConflict) as observed:
            action()
        return str(observed.exception)

    def test_a_fresh_profile_is_unbound_at_revision_zero(self):
        record = self.registry.binding()
        self.assertEqual((record['profile'], record['state'], record['revision']), ('acct1-pro', 'unbound', 0))
        self.assertIsNone(record['generation'])
        self.assertIsNone(record['digest'])
        self.assertIsNone(record['subject'])

    def test_a_first_bind_records_the_authority_generation_and_subject(self):
        credential = (generation(), '1' * 64)
        record = self.bind(credential=credential)
        self.assertEqual((record['state'], record['revision']), ('ready', 1))
        self.assertEqual((record['generation'], record['digest']), credential)
        self.assertEqual((record['client'], record['adapter'], record['project']), (CLIENT, ADAPTER, PROJECT))
        self.assertEqual(record['subject'], SUBJECT)
        self.assertEqual(self.registry.binding('work')['state'], 'unbound')

    def test_a_losing_competing_bind_changes_nothing(self):
        self.bind()
        before = self.registry.binding()
        message = self.refuses(lambda: self.bind(revision=0, credential=(generation(), '2' * 64)))
        self.assertIn('changed before publication', message)
        self.assertEqual(self.registry.binding(), before)

    def test_a_second_bind_at_the_current_revision_advances_once(self):
        self.bind()
        second = (generation(), '2' * 64)
        record = self.bind(revision=1, credential=second)
        self.assertEqual((record['revision'], record['generation'], record['digest']),
                         (2, second[0], second[1]))
        self.refuses(lambda: self.bind(revision=1, credential=(generation(), '3' * 64)))

    def test_a_different_subject_or_authority_is_sticky(self):
        self.bind()
        before = self.registry.binding()
        self.refuses(lambda: self.bind(revision=1, subject=OTHER_SUBJECT, credential=(generation(), '2' * 64)))
        self.refuses(lambda: self.bind(revision=1, client='other.apps.googleusercontent.com',
                                       credential=(generation(), '2' * 64)))
        self.refuses(lambda: self.bind(revision=1, adapter='8' * 64, credential=(generation(), '2' * 64)))
        self.refuses(lambda: self.bind(revision=1, project='other-project', credential=(generation(), '2' * 64)))
        self.assertEqual(self.registry.binding(), before)

    def test_logout_keeps_the_subject_and_drops_the_generation(self):
        self.bind()
        record = self.registry.logout(None, expected_revision=1)
        self.assertEqual((record['state'], record['revision']), ('logged_out', 2))
        self.assertEqual(record['subject'], SUBJECT)
        self.assertIsNone(record['generation'])
        self.assertIsNone(record['digest'])
        self.assertIn('not allowed', self.refuses(lambda: self.registry.logout(None, expected_revision=2)))

    def test_an_unbound_profile_cannot_refresh_or_logout(self):
        self.refuses(lambda: self.registry.mark_refreshing(None, expected_revision=0))
        self.refuses(lambda: self.registry.logout(None, expected_revision=0))
        self.refuses(lambda: self.registry.publish_refresh(None, expected_revision=0,
                                                           generation=generation(), digest='1' * 64,
                                                           subject=SUBJECT))

    def test_a_refresh_marker_blocks_a_second_attempt_until_publication(self):
        self.bind()
        marker = self.registry.mark_refreshing(None, expected_revision=1)
        self.assertEqual((marker['state'], marker['revision']), ('refreshing', 2))
        self.assertEqual(marker['generation'], self.registry.binding()['generation'])
        self.refuses(lambda: self.registry.mark_refreshing(None, expected_revision=2))
        rotated = (generation(), '4' * 64)
        published = self.registry.publish_refresh(None, expected_revision=2, generation=rotated[0],
                                                  digest=rotated[1], subject=SUBJECT)
        self.assertEqual((published['state'], published['revision'], published['generation']),
                         ('ready', 3, rotated[0]))
        self.refuses(lambda: self.registry.publish_refresh(None, expected_revision=2, generation=generation(),
                                                           digest='5' * 64, subject=SUBJECT))

    def test_a_bind_recovers_the_marker_and_a_stale_publish_then_conflicts(self):
        self.bind()
        marker = self.registry.mark_refreshing(None, expected_revision=1)
        recovered = self.bind(revision=marker['revision'], credential=(generation(), '9' * 64))
        self.assertEqual((recovered['state'], recovered['revision']), ('ready', 3))
        self.refuses(lambda: self.registry.publish_refresh(None, expected_revision=marker['revision'],
                                                           generation=generation(), digest='a' * 64,
                                                           subject=SUBJECT))

    def test_a_bind_after_logout_requires_the_same_subject_and_authority(self):
        self.bind()
        self.registry.logout(None, expected_revision=1)
        rebound = self.bind(revision=2, credential=(generation(), '6' * 64))
        self.assertEqual((rebound['state'], rebound['revision']), ('ready', 3))
        self.registry.logout(None, expected_revision=3)
        self.refuses(lambda: self.bind(revision=4, subject=OTHER_SUBJECT, credential=(generation(), '7' * 64)))

    def test_generation_digest_and_authority_shapes_are_checked_before_write(self):
        self.bind()
        before = self.registry.binding()
        for credential in ((str(uuid4()).upper(), '1' * 64), ('0' * 32, '1' * 64),
                           (generation(), 'A' * 64), (generation(), None), (None, '1' * 64)):
            with self.subTest(credential=credential):
                with self.assertRaises(ValueError):
                    self.bind(revision=1, credential=credential)
        for client, adapter, project in (('', ADAPTER, PROJECT), (CLIENT, '7' * 63, PROJECT),
                                         (CLIENT, ADAPTER, '')):
            with self.subTest(client=client, adapter=adapter, project=project):
                with self.assertRaises(ValueError):
                    self.bind(revision=1, client=client, adapter=adapter, project=project,
                              credential=(generation(), '1' * 64))
        with self.assertRaises(ValueError):
            self.bind(revision=-1)
        with self.assertRaises(ValueError):
            self.registry.bind(None, client=CLIENT, adapter=ADAPTER, project=PROJECT, subject=None,
                               generation=generation(), digest='1' * 64, expected_revision=1)
        with self.assertRaises(ValueError):
            self.registry.bind(None, client=CLIENT, adapter=ADAPTER, project=PROJECT, subject=SUBJECT,
                               generation=None, digest=None, expected_revision=1)
        self.assertEqual(self.registry.binding(), before)

    def test_two_profiles_keep_independent_records(self):
        self.bind()
        work = self.bind('work', credential=(generation(), '8' * 64))
        self.assertEqual((work['profile'], work['state'], work['revision']), ('work', 'ready', 1))
        self.assertEqual(self.registry.binding('acct1-pro')['digest'], '1' * 64)
        self.assertEqual(self.registry.binding('work')['digest'], '8' * 64)
        self.assertNotEqual(self.registry.binding('acct1-pro')['generation'],
                            self.registry.binding('work')['generation'])

    def test_an_older_schema_version_is_refused_without_repair(self):
        temp = tempfile.TemporaryDirectory(prefix='gc-binding-v2-', dir=ROOT)
        self.addCleanup(temp.cleanup)
        conn = sqlite3.connect(Path(temp.name) / 'state.db', isolation_level=None)
        self.addCleanup(conn.close)
        for name, sql in profiles.SCHEMA.items():
            if name != 'gc_binding':
                conn.execute(sql)
        conn.execute(f'PRAGMA application_id = {profiles.APPLICATION_ID}')
        conn.execute('PRAGMA user_version = 2')
        conn.execute("INSERT INTO gc_profiles VALUES ('acct1-pro', ?, NULL)", (str(uuid4()),))
        conn.execute("INSERT INTO gc_aliases VALUES ('acct1-pro', 'acct1-pro')")
        conn.execute('INSERT INTO gc_setup VALUES (1, ?, ?, ?, ?, ?, ?)',
                     ('b' * 64, 'e' * 64, 'acct1-pro', RECEIPT['interpreter'], 'pending', 'acct1-pro'))
        registry = Registry(conn)
        with self.assertRaises(StateSchemaError):
            registry.binding()
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)
        self.assertNotIn('gc_binding', dict(conn.execute('SELECT name, sql FROM sqlite_schema')))


if __name__ == '__main__':
    unittest.main(verbosity=2)
