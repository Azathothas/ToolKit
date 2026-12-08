import hashlib
from pathlib import Path
import sys
import unittest
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gcprofile.fake_artifacts import (MAX_ARTIFACT_BYTES, MAX_LOG_BYTES, ArtifactRefusal, FakeArtifacts,
                                      remote_path)


def uid(value):
    return str(UUID(int=(4 << 76) + (2 << 62) + value))


LIFETIME = uid(1)
OTHER_LIFETIME = uid(2)
RUN = uid(3)


class RemotePath(unittest.TestCase):
    def test_accepts_only_relative_canonical_components(self):
        self.assertEqual(remote_path('out/report.json'), 'out/report.json')
        self.assertEqual(remote_path('a b'.replace(' ', '_') + '/x-1.txt'), 'a_b/x-1.txt')
        self.assertEqual(remote_path('a.b.c'), 'a.b.c')
        for value in ('', '/abs', '../escape', 'a/../b', 'a//b', 'a\\b', 'C:/x', 'a/./b', 'a/',
                      'a/b.', 'a/b ', 'nul.txt', 'sub/COM1.log', 'x' * 65, '/'.join(['a'] * 17),
                      'a:b', 'a*b', 'a?b', 'a\x00b', None, b'a', 1, 'a' * 1025):
            with self.subTest(value=value), self.assertRaises(ArtifactRefusal) as observed:
                remote_path(value)
            self.assertEqual(observed.exception.reason, 'invalid_remote_path')
            self.assertEqual(str(observed.exception), 'invalid_remote_path')

    def test_case_and_dot_forms_are_not_silently_normalized(self):
        self.assertNotEqual(remote_path('A/B'), remote_path('a/b'))
        for value in ('a/..hidden', 'a/.hidden'):
            self.assertEqual(remote_path(value), value)


class Artifacts(unittest.TestCase):
    def setUp(self):
        self.store = FakeArtifacts([LIFETIME, OTHER_LIFETIME])

    def test_put_and_get_are_bound_to_the_exact_lifetime_and_run(self):
        receipt = self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='logs/a.txt', data=b'alpha')
        self.assertEqual((receipt['remote'], receipt['size'], receipt['replaced']), ('logs/a.txt', 5, False))
        self.assertEqual(receipt['sha256'], hashlib.sha256(b'alpha').hexdigest())
        fetched = self.store.get(lifetime_id=LIFETIME, run_id=RUN, remote='logs/a.txt')
        self.assertEqual(fetched['data'], b'alpha')
        self.assertEqual(fetched['sha256'], receipt['sha256'])
        for edit in ({'lifetime_id': OTHER_LIFETIME}, {'run_id': uid(9)}):
            with self.subTest(edit=edit), self.assertRaises(ArtifactRefusal) as observed:
                self.store.get(**{'lifetime_id': LIFETIME, 'run_id': RUN, 'remote': 'logs/a.txt'} | edit)
            self.assertEqual(observed.exception.reason, 'artifact_missing')

    def test_overwrite_is_refused_by_default_and_never_replaces_implicitly(self):
        first = self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='a.bin', data=b'one')
        with self.assertRaises(ArtifactRefusal) as observed:
            self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='a.bin', data=b'two')
        self.assertEqual(observed.exception.reason, 'artifact_exists')
        self.assertEqual(self.store.get(lifetime_id=LIFETIME, run_id=RUN, remote='a.bin')['sha256'],
                         first['sha256'])
        replaced = self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='a.bin', data=b'two', overwrite=True)
        self.assertTrue(replaced['replaced'])
        self.assertEqual(self.store.get(lifetime_id=LIFETIME, run_id=RUN, remote='a.bin')['data'], b'two')

    def test_unknown_lifetime_unverified_confinement_and_bad_identifiers_refuse(self):
        closed = FakeArtifacts([], confinement_enforced=False)
        for call, reason in ((lambda: closed.put(lifetime_id=LIFETIME, run_id=RUN, remote='a', data=b'x'),
                              'confinement_unverified'),
                             (lambda: self.store.put(lifetime_id=uid(7), run_id=RUN, remote='a', data=b'x'),
                              'unknown_lifetime'),
                             (lambda: self.store.put(lifetime_id='not-a-uuid', run_id=RUN, remote='a', data=b'x'),
                              'invalid_lifetime_id'),
                             (lambda: self.store.put(lifetime_id=LIFETIME, run_id=uid(0xAB).upper(), remote='a', data=b'x'),
                              'invalid_run_id'),
                             (lambda: self.store.log(lifetime_id=uid(7), run_id=RUN, acknowledge_work_data=True),
                              'unknown_lifetime')):
            with self.subTest(reason=reason), self.assertRaises(ArtifactRefusal) as observed:
                call()
            self.assertEqual(observed.exception.reason, reason)
        self.assertEqual(FakeArtifacts([LIFETIME], confinement_enforced='yes').confinement_enforced, False)

    def test_size_limits_apply_to_both_sides(self):
        for data in (b'', b'x' * (MAX_ARTIFACT_BYTES + 1), 'text', bytearray(b'x')):
            with self.subTest(size=len(data) if hasattr(data, '__len__') else data), \
                    self.assertRaises(ArtifactRefusal) as observed:
                self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='a', data=data)
            self.assertEqual(observed.exception.reason, 'artifact_size')
        self.assertEqual(self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='big',
                                        data=b'x' * MAX_ARTIFACT_BYTES)['size'], MAX_ARTIFACT_BYTES)

    def test_log_requires_an_explicit_acknowledgement_and_is_bounded(self):
        self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='one.txt', data=b'1')
        self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='two.txt', data=b'22')
        self.store.put(lifetime_id=LIFETIME, run_id=uid(9), remote='other.txt', data=b'333')
        with self.assertRaises(ArtifactRefusal) as observed:
            self.store.log(lifetime_id=LIFETIME, run_id=RUN)
        self.assertEqual(observed.exception.reason, 'work_data_not_acknowledged')
        log = self.store.log(lifetime_id=LIFETIME, run_id=RUN, acknowledge_work_data=True)
        self.assertEqual((log['entries'], log['bytes']), (['one.txt', 'two.txt'], 3))
        self.assertEqual(set(log), {'lifetime_id', 'run_id', 'entries', 'bytes'})

    def test_digest_mismatch_and_the_artifact_limit_refuse(self):
        self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='a', data=b'alpha')
        self.store._items[(LIFETIME, RUN, 'a')] = (b'alphA', self.store._items[(LIFETIME, RUN, 'a')][1])
        with self.assertRaises(ArtifactRefusal) as observed:
            self.store.get(lifetime_id=LIFETIME, run_id=RUN, remote='a')
        self.assertEqual(observed.exception.reason, 'artifact_digest_mismatch')
        small = FakeArtifacts([LIFETIME])
        for index in range(64):
            small.put(lifetime_id=LIFETIME, run_id=RUN, remote=f'f{index}', data=b'x')
        with self.assertRaises(ArtifactRefusal) as observed:
            small.put(lifetime_id=LIFETIME, run_id=RUN, remote='overflow', data=b'x')
        self.assertEqual(observed.exception.reason, 'artifact_limit')

    def test_listing_is_lifetime_scoped_and_carries_no_payload(self):
        self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='a', data=b'alpha')
        self.store.put(lifetime_id=OTHER_LIFETIME, run_id=RUN, remote='a', data=b'beta')
        [record] = self.store.listing(LIFETIME)
        self.assertEqual((record.remote, record.run_id, record.size), ('a', RUN, 5))
        self.assertEqual(record.sha256, hashlib.sha256(b'alpha').hexdigest())
        self.assertFalse(hasattr(record, 'data'))
        with self.assertRaises(ArtifactRefusal):
            self.store.listing(uid(8))

    def test_a_new_lifetime_cannot_read_the_previous_incarnation(self):
        self.store.put(lifetime_id=LIFETIME, run_id=RUN, remote='a', data=b'alpha')
        fresh = FakeArtifacts([OTHER_LIFETIME])
        with self.assertRaises(ArtifactRefusal) as observed:
            fresh.get(lifetime_id=OTHER_LIFETIME, run_id=RUN, remote='a')
        self.assertEqual(observed.exception.reason, 'artifact_missing')
        self.assertEqual(fresh.listing(OTHER_LIFETIME), ())


if __name__ == '__main__':
    unittest.main(verbosity=2)
