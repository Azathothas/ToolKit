from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gcprofile.measure_summary import MAX_INPUT_BYTES, summarize


KEY = {'kind': 'zlib', 'workers': 2, 'work_items': 32, 'payload_bytes': 8192, 'oracle_sha256': 'b' * 64,
       'instrumentation': 'baseline', 'timer_resolution_ns': 10}


def trial(index, wall_ns=(90, 200, 300), **overrides):
    return {'schema_version': 1, 'run_id': str(UUID(int=(4 << 76) + (2 << 62) + index)), 'profile': 'acct1-pro',
            'evidence': 'fixture', 'adapter_sha256': '1' * 64, 'probe_sha256': '2' * 64,
            'rendered_source_sha256': None, 'requested_shape': 'standard', 'observed_shape': 'standard',
            'image_sha256': '3' * 64, 'started_at_utc': '2026-01-01T00:00:00Z',
            'ended_at_utc': '2026-01-01T00:01:00Z', 'outcome': 'succeeded', 'reason': None,
            'cleanup': 'fixture_confirmed', 'balance_samples': [],
            'benchmarks': [KEY | {'wall_ns': list(wall_ns)}]} | overrides


def document(*trials):
    return json.dumps({'schema_version': 1, 'trials': trials}, separators=(',', ':')).encode('utf-8')


class ManifestSummary(unittest.TestCase):
    def test_nested_repeats_contribute_once_per_run_and_failure_remains_visible(self):
        first = trial(1)
        second = trial(2, (480, 70, 105))
        third = trial(3, (93, 91, 92), outcome='failed', reason='oracle_mismatch')
        result = summarize(document(second, first, first, third))
        self.assertEqual(result['outcomes'], {'succeeded': 2, 'failed': 1, 'interrupted': 0, 'unavailable': 0})
        self.assertEqual(result['duplicate_trials'], 1)
        self.assertEqual(result['trials'], [first, second, third])
        [stats] = result['benchmark_groups']
        self.assertEqual((stats['reported_trials'], stats['median_ns'], stats['min_ns'], stats['max_ns']),
                         (2, '152.5', '105', '200'))
        self.assertEqual(stats['run_ids'], [first['run_id'], second['run_id']])
        self.assertIsNone(result['parallel_speedup'])
        self.assertEqual(result['parallel_speedup_reason'], 'worker_overlap_unverified')
        self.assertEqual(len(result['trial_groups']), 1)
        self.assertEqual(result['trial_groups'][0]['outcomes'], result['outcomes'])
        self.assertFalse(result['independence_verified'])
        self.assertEqual(result, summarize(document(first, third, first, second)))

    def test_all_incompatible_strata_stay_separate(self):
        base = trial(1)
        cases = [base, trial(2, evidence='manual_attestation', cleanup='operator_reported'),
                 trial(3, profile='second'), trial(4, image_sha256='4' * 64),
                 trial(5, observed_shape='highmem', requested_shape='highmem'), trial(6, adapter_sha256='5' * 64),
                 trial(7, probe_sha256='6' * 64)]
        for key, value in [('work_items', 31), ('payload_bytes', 64), ('oracle_sha256', 'f' * 64),
                           ('instrumentation', 'perf_stat'), ('timer_resolution_ns', 11), ('workers', 1)]:
            changed = base['benchmarks'][0] | {key: value}
            cases.append(trial(len(cases) + 1, benchmarks=[changed]))
        result = summarize(document(*cases))
        self.assertEqual(len(result['benchmark_groups']), len(cases))
        self.assertTrue(all(group['reported_trials'] == 1 for group in result['benchmark_groups']))
        self.assertIsNone(result['parallel_speedup'])

    def test_unknown_image_unresolved_cleanup_and_low_resolution_withhold_timing(self):
        values = [trial(1, image_sha256=None), trial(2, cleanup='unobserved'), trial(3, (0, 10, 299))]
        result = summarize(document(*values))
        self.assertEqual(result['trials'], values)
        self.assertEqual(result['benchmark_groups'], [])
        self.assertEqual([item['reason'] for item in result['withheld_series']],
                         ['image_unknown', 'cleanup_unobserved', 'timer_resolution'])

    def test_manual_balance_is_preserved_never_a_charge_or_verified_identity(self):
        samples = [{'phase': 'before', 'remaining_ccu': '10.00', 'observed_at_utc': '2026-01-01T00:00:00Z'},
                   {'phase': 'after', 'remaining_ccu': '9.80', 'observed_at_utc': '2026-01-01T00:01:00Z'}]
        result = summarize(document(trial(1, evidence='manual_attestation', cleanup='operator_reported',
                                          balance_samples=samples)))
        self.assertEqual(result['trials'][0]['balance_samples'], samples)
        self.assertEqual(result['billing'], {'reason': 'identity_and_billing_window_unverified',
                                             'displayed_delta_ccu': None, 'attributed_ccu': None, 'settled': None})
        for edits in ({'remaining_ccu': 9.8}, {'observed_at_utc': '2026-01-01T00:00:59Z'},
                      {'source': 'official_cli_usage'}, {'subject': 'private'}):
            bad = [samples[0], samples[1] | edits]
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                summarize(document(trial(1, balance_samples=bad)))

    def test_rejects_inconsistent_outcomes_conflicting_ids_and_unsanitized_fields(self):
        base = trial(1)
        for data in (document(base, base | {'probe_sha256': '3' * 64}), document(base | {'hostname': 'private'}),
                     document(base | {'cleanup': 'operator_reported'}), document(base | {'outcome': 'failed'}),
                     document(base | {'started_at_utc': '2026-01-01T00:00:00+00:00'}),
                     document(base | {'run_id': base['run_id'].upper().replace('0', 'F', 1)}),
                     document(base | {'observed_shape': 'highmem'}), document(base | {'outcome': 'unavailable'}),
                     document(base | {'requested_shape': 'gpu'}), document(base | {'evidence': 'verified_live'}),
                     document(base | {'schema_version': True}), b'{"schema_version":1,"schema_version":1,"trials":[]}',
                     document(*[trial(index) for index in range(33)]), b' ' * (MAX_INPUT_BYTES + 1), b'\xff'):
            with self.subTest(raw_bytes=len(data)), self.assertRaises(ValueError) as error:
                summarize(data)
            self.assertNotIn('private', str(error.exception))

    def test_invalid_benchmark_values_are_not_coerced(self):
        for key, value in [('workers', True), ('work_items', 1.0), ('wall_ns', [80, 90, float('inf')]),
                           ('wall_ns', [30, -1, 300]), ('wall_ns', [3]), ('oracle_sha256', 'PRIVATE'),
                           ('payload_bytes', -1), ('instrumentation', 'untagged'), ('timer_resolution_ns', 0)]:
            base = trial(1)
            base['benchmarks'][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                summarize(document(base))
        base = trial(1)
        base['benchmarks'].append(deepcopy(base['benchmarks'][0]))
        with self.assertRaises(ValueError):
            summarize(document(base))

    def test_no_work_trials_report_without_fabricated_timing_or_release(self):
        unavailable = trial(1, observed_shape=None, image_sha256=None, started_at_utc=None, ended_at_utc=None,
                            benchmarks=[], outcome='unavailable', reason='ineligible', cleanup='not_allocated')
        interrupted = trial(2, observed_shape=None, image_sha256=None, ended_at_utc=None, benchmarks=[],
                            outcome='interrupted', reason='interrupted', cleanup='unobserved')
        result = summarize(document(unavailable, interrupted))
        self.assertEqual(result['trials'], [unavailable, interrupted])
        self.assertEqual(result['benchmark_groups'], [])
        self.assertEqual(result['outcomes']['unavailable'], 1)
        self.assertEqual(result['outcomes']['interrupted'], 1)


class SummaryCli(unittest.TestCase):
    def call(self, raw, *, code, args=('--stdin',)):
        with tempfile.TemporaryDirectory(prefix='.measure-summary-test-', dir=ROOT) as name:
            cwd = Path(name)
            result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'gc_profile.py'),
                                     '--no-input', '--state-root', str(cwd / 'absent-state'), 'measure', 'summarize',
                                     '--format=json', *args], input=raw, cwd=cwd, capture_output=True, timeout=10)
            self.assertEqual(list(cwd.iterdir()), [])
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, b'')
        self.assertTrue(result.stdout.endswith(b'\n'))
        self.assertEqual(result.stdout.count(b'\n'), 1)
        self.assertNotIn(b'private-marker', result.stdout)
        return json.loads(result.stdout)

    def test_summary_json_is_available_without_state_or_network(self):
        response = self.call(document(trial(1)), code=0)
        self.assertEqual(response['command'], 'measure.summarize')
        self.assertIsNone(response['profile'])
        self.assertEqual(response['result']['trials'], [trial(1)])
        self.assertIsNone(response['error'])

    @unittest.skipUnless(os.name == 'nt' and shutil.which('pwsh'), 'Requires native Windows PowerShell 7.')
    def test_native_powershell_source_launcher_inherits_redirected_stdin(self):
        result = subprocess.run([shutil.which('pwsh'), '-NoProfile', '-NonInteractive', '-File',
                                 str(ROOT / 'gc_profile.ps1'), '-PythonExe', sys.executable,
                                 'measure', 'summarize', '--stdin', '--format', 'json'],
                                cwd=ROOT, input=document(trial(1)), capture_output=True, timeout=15)
        self.assertEqual((result.returncode, result.stderr), (0, b''), result.stdout)
        self.assertEqual(result.stdout.count(b'\n'), 1)
        self.assertEqual(json.loads(result.stdout)['result']['outcomes']['succeeded'], 1)

    def test_explicit_profile_applies_to_all_records_without_opening_state(self):
        response = self.call(document(trial(1)), code=2, args=('--stdin', '--profile', 'different'))
        self.assertEqual(response['error']['code'], 'invalid_measurement_manifest')
        response = self.call(document(trial(1)), code=0, args=('--stdin', '--profile', 'acct1-pro'))
        self.assertEqual(response['profile'], 'acct1-pro')

    def test_malformed_or_implicit_input_refuses_with_one_sanitized_error(self):
        response = self.call(document(trial(1, subject='private-marker')), code=2)
        self.assertEqual(response['error']['code'], 'invalid_measurement_manifest')
        response = self.call(b'', code=2, args=())
        self.assertEqual(response['error']['code'], 'invalid_arguments')


if __name__ == '__main__':
    unittest.main()
