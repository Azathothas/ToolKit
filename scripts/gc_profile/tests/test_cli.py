import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_bundle import archive, digest


class OfflineCli(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.state = self.scratch / 'absent-state'
        self.source = self.scratch / 'preview.json'

    def call(self, *args, code=0):
        p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8',
                            str(ROOT / 'gc_profile.py'), *map(str, args)],
                           cwd=self.scratch, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=10)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        self.assertEqual(p.stderr, b'')
        self.assertFalse(self.state.exists())
        self.assertEqual(p.stdout.count(b'\n'), 1, p.stdout)
        self.assertTrue(p.stdout.endswith(b'\n'))
        self.assertNotIn(b'\r', p.stdout)
        result = json.loads(p.stdout.decode('utf-8'))
        self.assertEqual(set(result), {'schema_version', 'ok', 'command', 'profile', 'result', 'error'})
        self.assertEqual(result['schema_version'], 1)
        self.assertIs(result['ok'], code == 0)
        if code:
            self.assertEqual(set(result['error']), {'code', 'message', 'retryable', 'operation_id'})
            self.assertIs(result['error']['retryable'], False)
        else:
            self.assertIsNone(result['error'])
        return result

    def test_doctor_reports_offline_capabilities_without_state(self):
        envelope = self.call('doctor', '--format=json', '--state-root', self.state)
        self.assertIsNone(envelope['profile'])
        result = envelope['result']
        self.assertEqual(result['mode'], 'offline')
        self.assertEqual(result['state'], 'absent')
        self.assertIsNone(result['default'])
        self.assertIs(result['isolation_ready'], False)
        self.assertEqual(result['capabilities']['runtime.start'], {
            'status': 'unsupported', 'reason': 'lifetime_release_unproven'})
        self.assertEqual(result['capabilities']['exec'], {
            'status': 'unverified', 'reason': 'workload_binding_unverified'})
        self.assertEqual(result['capabilities']['runtime.ssh'], {
            'status': 'unverified', 'reason': 'native_ssh_unverified'})
        self.assertNotIn('profile.preview', result['capabilities'])

    def test_json_early_exits_and_errors(self):
        for args, code in [(('--help',), 0), (('--version',), 0), (('runtime', '--help'), 0),
                           (('doctor', '--secret-argument=private-marker'), 2),
                           (('doctor', '--format=json'), 2), (('doctor', '--profile', 'NUL'), 2)]:
            with self.subTest(args=args):
                self.assertNotIn('private-marker', str(self.call('--format', 'json', *args, code=code)))

    def test_help_validates_supplied_arguments_but_does_not_require_arguments(self):
        for args in [('doctor', '--help', '--unknown=private-marker'),
                     ('doctor', '--help', '--state-root', 'relative'),
                     ('profile', 'import-ag', '--help', '--source'),
                     ('runtime', 'start', '--help', '--shape', 'gpu'),
                     ('--version', 'doctor', '--help')]:
            with self.subTest(args=args):
                self.call('--format=json', *args, code=2)
        help_text = self.call('--format=json', 'runtime', 'start', '--help')['result']['help']
        self.assertIn('--name NAME --operation-id OPERATION_ID', ' '.join(help_text.split()))

    def test_conflicting_operations_do_not_select_the_last_id(self):
        args = ('runtime', 'start', '--name', 'test', '--shape', 'standard', '--approve-create',
                '--operation-id', 'c068ddda-dfc3-4fff-aa00-b80cc4604874',
                '--operation-id=f1592c32-4ea3-4434-a240-f87ca4eb9bc6')
        rejected = self.call('--format=json', *args, code=2)
        self.assertIsNone(rejected['error']['operation_id'])
        self.call('--format=json', *args[:-1], code=4)

    def test_duplicate_source_is_rejected_before_preview(self):
        self.call('--format=json', 'profile', 'import-ag', 'acct1-pro', '--dry-run',
                  '--source', 'missing-one.json', '--source=missing-two.json', code=2)

    def test_closed_stdout_exits_without_traceback_for_all_json_paths(self):
        for args in [('doctor',), ('--help',), ('doctor', '--unknown')]:
            with self.subTest(args=args):
                reader, writer = os.pipe()
                try:
                    os.close(reader)
                    p = subprocess.run([sys.executable, '-I', '-B', str(ROOT / 'gc_profile.py'),
                                        '--format=json', *args], stdout=writer,
                                       stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=10)
                finally:
                    os.close(writer)
                self.assertEqual((p.returncode, p.stderr), (9, b''))

    def test_literal_format_after_separator_does_not_select_json(self):
        p = subprocess.run([sys.executable, '-I', '-B', str(ROOT / 'gc_profile.py'),
                            'doctor', '--', '--format=json'], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=10)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, b'')
        self.assertIn(b'invalid_arguments', p.stderr)

    def test_profile_preview_is_case_insensitive_and_does_not_echo_hint(self):
        self.source.write_bytes(b'{"schema_version":1,"name":"primary","aliases":["acct1-pro"],'
                                b'"email_hint":"private-marker@example.invalid"}')
        result = self.call('--format=json', '--state-root', self.state, 'profile', 'import-ag',
                           'acct1-pro', '--source', self.source, '--dry-run')['result']
        self.assertEqual(result, {'dry_run': True, 'matched_alias': 'acct1-pro',
                                  'fields': ['aliases', 'email_hint', 'name', 'schema_version']})

    def test_profile_preview_rejects_malformed_projections_without_echo(self):
        for suffix in [b',"token":"private-marker"}', b',"name":"private-marker"}',
                       b',"aliases":["acct1-pro"]}', b',"email_hint":false}',
                       b' }' + b' ' * 16384]:
            with self.subTest(suffix=suffix[:50]):
                self.source.write_bytes(b'{"schema_version":1,"name":"acct1-pro","aliases":[]' + suffix)
                envelope = self.call('profile', 'import-ag', 'acct1-pro', '--source', self.source,
                                     '--dry-run', '--format=json', code=2)
                self.assertNotIn('private-marker', str(envelope))

    def test_write_requests_refuse_before_reading_projection_or_state(self):
        for command, reason in [(['runtime', 'start', '--name', 'test', '--shape', 'standard',
                                  '--operation-id', 'c068ddda-dfc3-4fff-aa00-b80cc4604874',
                                  '--approve-create'], 'lifetime_release_unproven'),
                                (['doctor', '--online'], 'consumer_auth_unverified')]:
            with self.subTest(command=command):
                e = self.call('--state-root', self.state, '--format=json', *command, code=4)
                self.assertEqual(e['error']['code'], reason)

    def test_profile_list_without_managed_state_exits_five(self):
        envelope = self.call('--state-root', self.state, '--format=json', 'profile', 'list', code=5)
        self.assertEqual(envelope['error']['code'], 'profile_state_missing')
        self.assertFalse(self.state.exists())

    def test_usage_without_managed_state_refuses_with_five(self):
        envelope = self.call('--state-root', self.state, '--format=json', 'usage', 'show', code=5)
        self.assertEqual(envelope['error']['code'], 'profile_state_missing')
        self.assertFalse(self.state.exists())

    def test_measure_plan_preserves_budget_boundaries(self):
        plan = self.call('measure', 'plan', '--format=json')['result']
        self.assertEqual(plan['smoke'], {'shape': 'standard', 'work_seconds': 180, 'cleanup_seconds': 300})
        self.assertEqual(plan['comparison'], {'shapes': ['standard', 'highmem'],
                         'work_seconds': 420, 'cleanup_seconds': 600, 'max_trials_per_shape': 3})
        self.assertIs(plan['runnable'], False)


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS.')
class SetupCommand(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ROOT, prefix='.gc-setup-cli-')
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.state = self.scratch / 'private root'
        self.bundle = self.scratch / 'fixture.zip'
        raw = archive()
        self.bundle.write_bytes(raw)
        self.digest = digest(raw)

    def call(self, *args, code=0):
        p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8',
                            str(ROOT / 'gc_profile.py'), *map(str, args)],
                           cwd=self.scratch, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        self.assertEqual(p.stderr, b'')
        self.assertEqual(p.stdout.count(b'\n'), 1, p.stdout)
        return json.loads(p.stdout.decode('utf-8'))

    def setup_args(self, *extra):
        return ('--format=json', '--state-root', self.state, 'setup',
                '--bundle', self.bundle, '--archive-sha256', self.digest, *extra)

    def snapshot(self):
        return {path.relative_to(self.state): (path.stat().st_ino, path.stat().st_mtime_ns,
                                               None if path.is_dir() else path.read_bytes())
                for path in self.state.rglob('*')}

    def test_setup_publishes_then_repeats_without_changing_state(self):
        first = self.call(*self.setup_args())['result']
        self.assertEqual((first['state'], first['changed'], first['release_created']),
                         ('complete', True, True))
        self.assertEqual(first['profile'], 'acct1-pro')
        self.assertEqual({item.name for item in self.state.iterdir()},
                         {'registry', 'release', 'profiles'})
        self.assertTrue((self.state / 'release' / 'app' / 'gc_profile.ps1').is_file())
        self.assertTrue((self.state / 'profiles' / 'acct1-pro' / 'profile.id').is_file())
        before = self.snapshot()
        second = self.call(*self.setup_args())['result']
        self.assertEqual((second['state'], second['changed'], second['release_created']),
                         ('complete', False, False))
        self.assertEqual(self.snapshot(), before)

    def test_a_wrong_archive_digest_refuses_before_creating_the_root(self):
        envelope = self.call('--format=json', '--state-root', self.state, 'setup',
                             '--bundle', self.bundle, '--archive-sha256', 'b' * 64, code=5)
        self.assertEqual(envelope['error']['code'], 'bundle_pin_mismatch')
        self.assertFalse(self.state.exists())

    def test_a_malformed_digest_is_invalid_input(self):
        envelope = self.call('--format=json', '--state-root', self.state, 'setup',
                             '--bundle', self.bundle, '--archive-sha256', 'not-a-digest', code=2)
        self.assertEqual(envelope['error']['code'], 'invalid_arguments')
        self.assertFalse(self.state.exists())

    def test_a_corrupt_archive_with_a_matching_digest_is_a_stable_refusal(self):
        self.bundle.write_bytes(b'not a zip file at all')
        envelope = self.call('--format=json', '--state-root', self.state, 'setup',
                             '--bundle', self.bundle,
                             '--archive-sha256', digest(b'not a zip file at all'), code=5)
        self.assertEqual(envelope['error']['code'], 'bundle_inventory_invalid')
        self.assertFalse(self.state.exists())

    def test_an_unrecognized_root_is_refused_and_left_alone(self):
        self.state.mkdir()
        (self.state / 'stray').write_bytes(b'canary')
        envelope = self.call(*self.setup_args(), code=5)
        self.assertEqual(envelope['error']['code'], 'setup_state_unrecognized')
        self.assertEqual((self.state / 'stray').read_bytes(), b'canary')
        self.assertEqual({item.name for item in self.state.iterdir()}, {'stray'})

    def local(self, *args, code=0):
        return self.call('--format=json', '--state-root', self.state, *args, code=code)

    def test_profile_commands_round_trip_on_a_published_root(self):
        self.call(*self.setup_args())
        listing = self.local('profile', 'list')['result']
        self.assertEqual(listing, {'default': 'acct1-pro', 'profiles': [{'name': 'acct1-pro', 'aliases': []}]})
        self.assertEqual(self.local('profile', 'add', 'work')['result'], {'alias': 'work', 'changed': True})
        self.assertEqual(self.local('profile', 'add', 'work')['result'], {'alias': 'work', 'changed': False})
        self.assertEqual(self.local('profile', 'use', 'work')['result'], {'alias': 'work', 'changed': True})
        self.assertEqual(self.local('profile', 'use', 'work')['result'], {'alias': 'work', 'changed': False})
        listing = self.local('profile', 'list')['result']
        self.assertEqual(listing['default'], 'work')
        self.assertEqual([record['name'] for record in listing['profiles']], ['acct1-pro', 'work'])
        doctor = self.local('doctor')['result']
        self.assertEqual((doctor['state'], doctor['isolation_ready'], doctor['default'], doctor['profiles']),
                         ('complete', True, 'work', 2))
        self.assertEqual(doctor['distribution_pin'], self.digest)
        selected = self.call('--format=json', '--state-root', self.state, '--profile', 'acct1-pro',
                             'doctor')['result']['selected']
        self.assertEqual(selected['name'], 'acct1-pro')

    def test_a_state_root_that_is_a_file_is_invalid_input(self):
        path = self.scratch / 'not a root'
        path.write_bytes(b'x')
        envelope = self.call('--format=json', '--state-root', path, 'profile', 'list', code=2)
        self.assertEqual(envelope['error']['code'], 'invalid_arguments')

    def test_a_lock_only_journal_is_reported_as_incomplete(self):
        self.call(*self.setup_args())
        (self.state / 'registry' / 'state.db').unlink()
        self.assertEqual(self.local('doctor')['result']['state'], 'incomplete')
        envelope = self.local('profile', 'list', code=5)
        self.assertEqual(envelope['error']['code'], 'profile_state_incomplete')
        self.assertIn('did not finish', envelope['error']['message'])

    def test_an_orphan_release_stage_names_the_remedy(self):
        self.call(*self.setup_args())
        (self.state / '.gc-release-stage').mkdir()
        envelope = self.call(*self.setup_args(), code=5)
        self.assertEqual(envelope['error']['code'], 'setup_stage_orphaned')
        self.assertIn('.gc-release-stage', envelope['error']['message'])

    def test_auth_status_and_local_logout_never_claim_a_live_check(self):
        self.call(*self.setup_args())
        status = self.local('auth', 'status')
        self.assertEqual(status['profile'], 'acct1-pro')
        self.assertEqual((status['result']['state'], status['result']['revision']), ('unbound', 0))
        self.assertEqual(status['result']['live_check'], 'unavailable')
        self.assertIsNone(status['result']['reason'])
        self.assertEqual(self.local('auth', 'logout', code=2)['error']['code'], 'invalid_arguments')
        refusal = self.local('auth', 'logout', '--approve-logout', code=5)
        self.assertEqual(refusal['error']['code'], 'credential_not_ready')

    def test_every_gated_command_states_its_reason_instead_of_a_parse_error(self):
        self.call(*self.setup_args())
        lifetime = 'c068ddda-dfc3-4fff-aa00-b80cc4604874'
        operation = 'f1592c32-4ea3-4434-a240-f87ca4eb9bc6'
        attempt = '0b6d1c40-58da-4b6f-9d67-af4f6b2a1d0e'
        source = self.scratch / 'work.py'
        source.write_bytes(b'print(1)' + b'\n')
        cases = [
            (['runtime', 'status', '--name', 'dev'], 'consumer_auth_unverified'),
            (['runtime', 'status', '--runtime-id', 'projects/x/runtimes/y'], 'consumer_auth_unverified'),
            (['runtime', 'reconcile', '--operation-id', operation], 'consumer_auth_unverified'),
            (['runtime', 'ssh', '--name', 'dev', '--lifetime-id', lifetime, '--attempt-id', attempt,
              '--', 'uname', '-a'], 'native_ssh_unverified'),
            (['exec', '--name', 'dev', '--lifetime-id', lifetime, '--attempt-id', attempt,
              '--file', source, '--timeout', '60', '--', 'python', '-c', 'print(1)'],
             'workload_binding_unverified'),
            (['artifact', 'put', '--name', 'dev', '--lifetime-id', lifetime, '--operation-id', operation,
              '--run-id', attempt, '--source', source, '--remote', 'out/result.txt'],
             'workload_binding_unverified'),
            (['artifact', 'get', '--name', 'dev', '--lifetime-id', lifetime, '--run-id', attempt,
              '--remote', 'out/result.txt', '--output', self.scratch / 'out.txt'],
             'workload_binding_unverified'),
            (['artifact', 'log', '--name', 'dev', '--lifetime-id', lifetime, '--run-id', attempt,
              '--output', self.scratch / 'run.log'], 'workload_binding_unverified')]
        for argv, reason in cases:
            with self.subTest(command=argv[0]):
                envelope = self.local(*argv, code=4)
                self.assertEqual(envelope['error']['code'], reason)
                self.assertIsNotNone(envelope['command'])
        both = self.local('runtime', 'status', '--name', 'dev', '--runtime-id', 'x', code=2)
        self.assertEqual(both['error']['code'], 'invalid_arguments')
        neither = self.local('runtime', 'status', code=2)
        self.assertEqual(neither['error']['code'], 'invalid_arguments')

    def test_usage_record_and_show_round_trip(self):
        self.call(*self.setup_args())
        shown = self.local('usage', 'show')['result']
        self.assertEqual((shown['remaining_ccu'], shown['reason']), (None, 'no_local_observation'))
        recorded = self.local('usage', 'record', '--remaining-ccu', '12.5',
                              '--observed-at', '2026-12-08T00:00:00Z')['result']
        self.assertEqual((recorded['changed'], recorded['remaining_ccu'], recorded['observations']),
                         (True, '12.5', 1))
        again = self.local('usage', 'record', '--remaining-ccu', '12.5',
                           '--observed-at', '2026-12-08T00:00:00Z')['result']
        self.assertEqual(again['changed'], False)
        shown = self.local('usage', 'show')
        self.assertEqual(shown['profile'], 'acct1-pro')
        self.assertEqual((shown['result']['remaining_ccu'], shown['result']['observations'],
                          shown['result']['source']), ('12.5', 1, 'manual_colab_settings'))
        bad = self.local('usage', 'record', '--remaining-ccu', 'nope',
                         '--observed-at', 'yesterday', code=2)
        self.assertEqual(bad['error']['code'], 'invalid_usage_observation')

    def test_an_unknown_alias_refuses_without_changing_the_default(self):
        self.call(*self.setup_args())
        envelope = self.local('profile', 'use', 'absent', code=5)
        self.assertEqual(envelope['error']['code'], 'profile_state_conflict')
        self.assertEqual(self.local('profile', 'list')['result']['default'], 'acct1-pro')

    def test_a_metadata_import_is_idempotent_and_a_changed_hint_conflicts(self):
        self.call(*self.setup_args())
        source = self.scratch / 'projection.json'
        source.write_bytes(b'{"schema_version":1,"name":"acct1-pro","aliases":[],'
                           b'"email_hint":"private-marker@example.invalid"}')
        self.assertEqual(self.local('profile', 'import-ag', 'acct1-pro', '--source', source)['result'],
                         {'alias': 'acct1-pro', 'changed': True})
        self.assertEqual(self.local('profile', 'import-ag', 'acct1-pro', '--source', source)['result'],
                         {'alias': 'acct1-pro', 'changed': False})
        preview_result = self.local('profile', 'import-ag', 'acct1-pro', '--source', source,
                                    '--dry-run')['result']
        self.assertEqual(preview_result['matched_alias'], 'acct1-pro')
        source.write_bytes(b'{"schema_version":1,"name":"acct1-pro","aliases":[],'
                           b'"email_hint":"other-marker@example.invalid"}')
        envelope = self.local('profile', 'import-ag', 'acct1-pro', '--source', source, code=5)
        self.assertEqual(envelope['error']['code'], 'profile_state_conflict')
        self.assertNotIn('marker', json.dumps(envelope))


if __name__ == '__main__':
    unittest.main(verbosity=2)
