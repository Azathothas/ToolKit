from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile import profile_worker, winimage
from gcprofile.winimage import run_profile_registry
from gcprofile.winstate import StateIsolationError, state_lease
from test_winstate import set_junction


PIN = 'd' * 64
MANIFEST = 'e' * 64
INTERPRETER = 'tools/python/3.15.2/windows-amd64/python.exe'


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS.')
class ProfileState(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ROOT, prefix='.profile-state-test-')
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.root = self.scratch / 'private state 雪'
        with state_lease(self.root, create=True):
            pass
        self.registry = self.root / 'registry'

    def initialize(self):
        return run_profile_registry(self.root, lambda registry: registry.initialize(PIN, manifest_sha256=MANIFEST, interpreter=INTERPRETER), initialize=True)

    def rejection(self, reason, callback):
        with self.assertRaises(StateIsolationError) as error:
            callback()
        self.assertEqual(error.exception.reason, reason)

    def test_empty_root_bootstraps_only_explicitly_and_reopens_with_managed_siblings(self):
        self.rejection('profile_state_missing', lambda: run_profile_registry(self.root, lambda registry: registry.list()))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(self.initialize())
        self.assertEqual({path.name for path in self.registry.iterdir()}, {'state.db', 'state.db.lock'})
        sibling = self.root / 'release'
        sibling.mkdir()
        (sibling / 'canary').write_bytes(b'unmodified')
        before = self.inventory()
        self.assertFalse(self.initialize())
        self.assertEqual(self.inventory(), before)
        view = run_profile_registry(self.root, lambda registry: registry.list())
        self.assertEqual(view, {'default': 'acct1-pro', 'profiles': [{'name': 'acct1-pro', 'aliases': []}]})

    def inventory(self):
        return {path.relative_to(self.root).as_posix(): (path.stat().st_ino, path.read_bytes())
                for path in self.root.rglob('*') if path.is_file()}

    @contextmanager
    def after_registry_miss(self, action):
        native = winimage._io
        open_leaf = native.open_leaf
        missed = False

        @contextmanager
        def interleave(parent, leaf, **options):
            nonlocal missed
            try:
                with open_leaf(parent, leaf, **options) as handle:
                    yield handle
            except native.nt.NativeError as error:
                if (not missed and leaf == 'registry' and options.get('create_sd') is None
                        and error.code in (2, 3)):
                    missed = True
                    action()
                raise

        with patch.object(native, 'open_leaf', interleave):
            yield
        self.assertTrue(missed)

    def test_initializer_reopens_registry_published_after_initial_miss(self):
        published = {}

        def peer_setup():
            self.assertTrue(self.initialize())
            published.update(self.inventory())

        with self.after_registry_miss(peer_setup):
            self.assertFalse(self.initialize())
        self.assertEqual(self.inventory(), published)

    def test_registry_case_alias_appearing_after_initial_miss_is_refused(self):
        alias = self.root / 'REGISTRY'

        def plant_alias():
            with state_lease(alias, create=True):
                pass

        with self.after_registry_miss(plant_alias):
            self.rejection('state_path_alias', self.initialize)
        self.assertEqual({path.name for path in self.root.iterdir()}, {'REGISTRY'})
        self.assertEqual(list(alias.iterdir()), [])

    def test_missing_registry_does_not_bootstrap_beside_existing_managed_state(self):
        profiles = self.root / 'profiles'
        profiles.mkdir()
        (profiles / 'existing').write_bytes(b'untouched')
        before = self.inventory()
        self.rejection('profile_state_root_not_empty', self.initialize)
        self.assertFalse(self.registry.exists())
        self.assertEqual(self.inventory(), before)

    def test_empty_registry_is_not_new_if_a_managed_sibling_exists(self):
        self.assertTrue(self.initialize())
        for path in self.registry.iterdir():
            path.unlink()
        (self.root / 'profiles').mkdir()
        self.rejection('profile_state_root_not_empty', self.initialize)
        self.assertEqual(list(self.registry.iterdir()), [])

    def test_missing_database_with_lock_does_not_reinitialize(self):
        self.assertTrue(self.initialize())
        (self.registry / 'state.db').unlink()
        before = self.inventory()
        self.rejection('image_missing_database', self.initialize)
        self.assertEqual(before, self.inventory())

    def test_preplanted_registry_junction_never_touches_target(self):
        target = self.scratch / 'foreign'
        target.mkdir()
        (target / 'canary').write_bytes(b'untouched')
        self.registry.mkdir()
        set_junction(self.registry, target)
        try:
            self.rejection('state_reparse_point', self.initialize)
            self.assertEqual([(file.name, file.read_bytes()) for file in target.iterdir()], [('canary', b'untouched')])
        finally:
            self.registry.rmdir()

    def test_first_publication_rechecks_namespace_after_the_stage_is_flushed(self):
        native = winimage._io
        flush = native.flush

        def introduce_managed_sibling(handle):
            flush(handle)
            (self.root / 'profiles').mkdir()

        with patch.object(native, 'flush', introduce_managed_sibling):
            self.rejection('profile_state_root_not_empty', self.initialize)
        self.assertFalse((self.registry / 'state.db').exists())
        before = self.inventory()
        self.rejection('image_missing_database', self.initialize)
        self.assertEqual(before, self.inventory())

    def test_bootstrap_refuses_extra_data_streams_on_managed_objects(self):
        self.assertTrue(self.initialize())
        for path in (self.root, self.registry, self.registry / 'state.db.lock', self.registry / 'state.db'):
            with self.subTest(path=path.name):
                stream = Path(str(path) + ':fixture')
                stream.write_bytes(b'outside SQLite')
                try:
                    self.rejection('profile_state_stream_unexpected', self.initialize)
                    self.assertEqual(stream.read_bytes(), b'outside SQLite')
                finally:
                    stream.unlink()
        self.assertFalse(self.initialize())

    def test_readback_must_match_published_bytes_before_acknowledgement(self):
        native = winimage._io
        open_leaf = native.open_leaf
        target = self.registry / 'state.db'
        tampered = []

        def mutate_on_reopen(parent, leaf, **options):
            if leaf == 'state.db':
                data = target.read_bytes()
                changed = b'X' + data[1:]
                target.write_bytes(changed)
                tampered.append(changed)
            return open_leaf(parent, leaf, **options)

        with patch.object(native, 'open_leaf', mutate_on_reopen):
            self.rejection('image_publication_mismatch', self.initialize)
        self.assertEqual(tampered, [target.read_bytes()])
        self.rejection('image_invalid_database', self.initialize)
        self.assertEqual(tampered, [target.read_bytes()])

    def test_import_cannot_publish_or_return_an_image_that_exhausts_the_list_budget(self):
        def projection(name, aliases):
            return json.dumps({'schema_version': 1, 'name': name, 'aliases': aliases}).encode('ascii')

        first = [f'q{index:03x}' for index in range(1500)]
        second = projection('second', [f'x{index:03x}' for index in range(500)])
        self.assertTrue(self.initialize())
        self.assertTrue(run_profile_registry(self.root, lambda registry: registry.import_projection(
            'first', projection('first', first))))
        expected = {'default': 'acct1-pro', 'profiles': [{'name': 'acct1-pro', 'aliases': []},
                                                      {'name': 'first', 'aliases': first}]}
        self.assertEqual(run_profile_registry(self.root, lambda registry: registry.list()), expected)
        before = self.inventory()

        with self.subTest(path='journal'):
            self.rejection('image_sqlite_vm_steps', lambda: run_profile_registry(
                self.root, lambda registry: registry.import_projection('second', second)))
            self.assertEqual(self.inventory(), before)
            self.assertEqual(run_profile_registry(self.root, lambda registry: registry.list()), expected)

        with self.subTest(path='worker'):
            image = before['registry/state.db.g0001'][1]
            request = profile_worker.make_request('import', {'alias': 'second'}, image=image, projection=second)
            code, payload = profile_worker.process(request)
            self.assertEqual(code, 9)
            self.assertEqual(profile_worker.accept_response(payload, 'import', code), (None, 'image_sqlite_vm_steps', b''))

    def test_capacity_is_256_images_then_reads_and_idempotence_still_work(self):
        self.assertTrue(self.initialize())
        run_profile_registry(self.root, lambda registry: registry.add('work'))
        for index in range(254):
            alias = 'work' if index % 2 == 0 else 'acct1-pro'
            self.assertTrue(run_profile_registry(self.root, lambda registry: registry.use(alias)))
        self.assertEqual(len(list(self.registry.iterdir())), 257)
        self.assertTrue((self.registry / 'state.db.g0255').is_file())
        before = self.inventory()
        self.assertFalse(self.initialize())
        self.rejection('image_generation_limit', lambda: run_profile_registry(self.root, lambda registry: registry.use('work')))
        self.assertEqual(run_profile_registry(self.root, lambda registry: registry.resolve()).name, 'acct1-pro')
        self.assertEqual(before, self.inventory())


if __name__ == '__main__':
    unittest.main()
