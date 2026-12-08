from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gcprofile.measure_summary import summarize
from gcprofile.measure_workload import MAX_WORKLOAD_BYTES, project
from test_measure_summary import document, trial


COMPILE = '5476dba1f4bd59f1444ca1fd0770c1db808311b772f7685b3ff60ad7956418a8'
ZLIB = 'c8925733b571e07901814ef5a75d1a24718441dfbb7d04d83b4b8ae55dab4300'
FIXTURE = 'fd548aa7839b4a2c47849a7432dca9c0832fc3c455c538f507dee2b901fc8cea'


def raw(value):
    return json.dumps(value, separators=(',', ':')).encode('utf-8')


def report():
    series = []
    for kind, size, oracle in [('compile', 339968, COMPILE), ('zlib', 44433408, ZLIB)]:
        for workers in (1, 2):
            start, end = 1005, 1120
            rows = [{'index': index, 'pid': 81410 + index, 'ready_ns': 995, 'start_ns': start + index * 15,
                     'end_ns': end + index * 10, 'cpu_ns': 45, 'items': 4096 // workers, 'oracle_sha256': oracle}
                    for index in range(workers)]
            sample = {'status': 'verified', 'coordinated_start_ns': 1000, 'wall_ns': 120 + 10 * (workers - 1),
                      'overlap_ns': 100 if workers == 2 else None, 'process_cpu_ns': 45 * workers,
                      'processes': rows, 'pool_startup_ns': 15, 'pool_teardown_ns': 50}
            series.append({'kind': kind, 'workers': workers, 'work_items': 4096, 'payload_bytes': size,
                           'oracle_sha256': oracle, 'warmup': deepcopy(sample), 'repeats': [deepcopy(sample) for _ in range(3)]})
    return {'schema_version': 1, 'ok': True, 'reason': None, 'settings': [1, 2], 'series': series,
            'scratch': {'bytes': 10848, 'sha256': ZLIB, 'write_flush_fsync_ns': 42, 'read_verify_ns': 30},
            'clock': {'implementation': 'clock_gettime(CLOCK_MONOTONIC)', 'resolution_ns': 10,
                      'process_cpu_implementation': 'clock_gettime(CLOCK_PROCESS_CPUTIME_ID)', 'process_cpu_resolution_ns': 10},
            'environment': {'platform': 'Linux', 'architecture': 'x86_64', 'python_version': '3.14.8', 'zlib_version': '1.3.2'},
            'fixture_sha256': FIXTURE, 'parallel_speedup': None, 'finished_at_utc': '2026-01-01T00:00:00+00:00'}


class WorkloadProjection(unittest.TestCase):
    def test_report_produces_manifest_compatible_allowlisted_series_without_authentication(self):
        source = report()
        projected = project(raw(source))
        self.assertFalse(projected['provenance_verified'])
        self.assertIsNone(projected['parallel_speedup'])
        self.assertEqual(projected['withheld_series'], [])
        self.assertEqual(len(projected['benchmarks']), 4)
        self.assertEqual(projected['benchmarks'][1], {
            'kind': 'compile', 'workers': 2, 'work_items': 4096, 'payload_bytes': 339968,
            'oracle_sha256': COMPILE, 'instrumentation': 'baseline', 'timer_resolution_ns': 10,
            'wall_ns': [130, 130, 130],
        })
        rendered = raw(projected)
        for secret in (b'81410', b'1120', b'processes', b'2026-01-01', b'x86_64', b'pool_', b'coordinated'):
            self.assertNotIn(secret, rendered)
        stats = summarize(document(trial(1, benchmarks=projected['benchmarks'])))
        self.assertEqual(len(stats['benchmark_groups']), 4)
        self.assertFalse(stats['independence_verified'])
        self.assertIsNone(stats['billing']['attributed_ccu'])

    def test_worker_overlap_is_recomputed_and_missing_overlap_withholds_series(self):
        source = report()
        second = source['series'][1]['repeats'][2]
        second['processes'][1].update(start_ns=1120, end_ns=1130)
        second.update(overlap_ns=0, status='overlap_not_observed')
        second['processes'][1]['end_ns'] = 1135
        second['wall_ns'] = 135
        result = project(raw(source))
        self.assertEqual(result['withheld_series'], [{'kind': 'compile', 'workers': 2, 'reason': 'overlap_not_observed'}])
        self.assertEqual(len(result['benchmarks']), 3)
        second.update(overlap_ns=100, status='verified')
        with self.assertRaises(ValueError):
            project(raw(source))

    def test_short_worker_interval_withholds_without_zeroing_the_wall_sample(self):
        source = report()
        for sample in source['series'][1]['repeats']:
            sample['processes'][1].update(start_ns=1121, end_ns=1130)
            sample.update(overlap_ns=0, status='below_timer_resolution')
        result = project(raw(source))
        self.assertEqual(result['withheld_series'], [{'kind': 'compile', 'workers': 2, 'reason': 'below_timer_resolution'}])
        self.assertEqual(len(result['benchmarks']), 3)

    def test_refuses_incomplete_and_unexpected_reports_without_projecting_a_prefix(self):
        source = report()
        values = [source | {'ok': False, 'reason': 'work_deadline'}, source | {'schema_version': True},
                  source | {'settings': [1, True]}, source | {'finished_at_utc': 'private-marker'},
                  source | {'fixture_sha256': COMPILE}, source | {'scratch': source['scratch'] | {'sha256': COMPILE}},
                  source | {'series': source['series'][:-1]}, source | {'unexpected': 'private-marker'}]
        for field, replacement in [('wall_ns', 2), ('process_cpu_ns', 8), ('pool_startup_ns', -1), ('status', ['verified'])]:
            changed = deepcopy(source)
            changed['series'][-1]['repeats'][-1][field] = replacement
            values.append(changed)
        for field, replacement in [('items', 2047), ('pid', 81410), ('start_ns', 990), ('index', True),
                                   ('oracle_sha256', COMPILE), ('extra', 'private-marker')]:
            changed = deepcopy(source)
            changed['series'][-1]['repeats'][-1]['processes'][1][field] = replacement
            values.append(changed)
        inputs = [*[raw(item) for item in values], b' ' * (MAX_WORKLOAD_BYTES + 1), raw(source).replace(
            b'"ok":true', b'"ok":false,"ok":true', 1)]
        for index, payload in enumerate(inputs):
            with self.subTest(case=index), self.assertRaises(ValueError) as observed:
                project(payload)
            self.assertNotIn('private-marker', str(observed.exception))

    def test_profile_filter_is_refused_rather_than_silently_ignored(self):
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='.workload-projection-test-') as temporary:
            scratch = Path(temporary)
            result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'gc_profile.py'),
                                     '--profile', 'acct1-pro', '--state-root', str(scratch / 'absent-state'),
                                     'measure', 'project-workload', '--stdin', '--format=json'],
                                    cwd=scratch, input=raw(report()), capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stderr), (2, b''))
        envelope = json.loads(result.stdout)
        self.assertEqual(envelope['error']['code'], 'invalid_arguments')
        self.assertIsNone(envelope['result'])

    def test_actual_workload_command_and_offline_cli_roundtrip(self):
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='.workload-projection-test-') as temporary:
            scratch = Path(temporary)
            probe = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8',
                                    str(ROOT / 'research/probes/guest_fixed_workload.py'), '--scratch', str(scratch),
                                    '--workers', '2', '--work-seconds', '50'], cwd=scratch, stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=60, check=True)
            self.assertEqual(probe.stderr, b'')
            cli = [sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'gc_profile.py'),
                   '--state-root', str(scratch / 'absent-state'), 'measure', 'project-workload', '--stdin', '--format=json']
            accepted = subprocess.run(cli, cwd=scratch, input=probe.stdout, capture_output=True, timeout=8, check=True)
            invalid = subprocess.run(cli, cwd=scratch, input=b'{"hostname":"private-marker"}', capture_output=True, timeout=8)
            self.assertEqual(list(scratch.iterdir()), [])
        self.assertEqual((accepted.stderr, invalid.stderr), (b'', b''))
        envelope = json.loads(accepted.stdout)
        self.assertTrue(envelope['ok'])
        self.assertEqual(envelope['command'], 'measure.project-workload')
        result = envelope['result']
        self.assertEqual(result, project(probe.stdout))
        self.assertEqual(len(result['benchmarks']) + len(result['withheld_series']), 4)
        self.assertTrue(any(series['workers'] == 1 for series in result['benchmarks']))
        self.assertEqual(invalid.returncode, 2)
        self.assertEqual(json.loads(invalid.stdout)['error']['code'], 'invalid_workload_report')
        self.assertNotIn(b'private-marker', invalid.stdout)


    def test_series_order_settings_and_partition_variants_are_recomputed_not_trusted(self):
        reversed_order = report()
        reversed_order['series'].reverse()
        with self.assertRaises(ValueError):
            project(raw(reversed_order))
        single = report()
        single['settings'] = [1]
        single['series'] = [item for item in single['series'] if item['workers'] == 1]
        result = project(raw(single))
        self.assertEqual([(item['kind'], item['workers']) for item in result['benchmarks']],
                         [('compile', 1), ('zlib', 1)])
        three = report() | {'settings': [1, 3]}
        for item in three['series']:
            if item['workers'] != 2:
                continue
            item['workers'] = 3
            for sample in [item['warmup'], *item['repeats']]:
                rows = [{'index': index, 'pid': 81410 + index, 'ready_ns': 995,
                         'start_ns': 1005 + index, 'end_ns': end, 'cpu_ns': 30, 'items': count,
                         'oracle_sha256': item['oracle_sha256']}
                        for index, (end, count) in enumerate(zip((1120, 1119, 1125), (1366, 1365, 1365)))]
                sample.update(coordinated_start_ns=1000, wall_ns=125, overlap_ns=112, process_cpu_ns=90,
                              processes=rows, status='verified')
        result = project(raw(three))
        self.assertIn(('compile', 3), [(item['kind'], item['workers']) for item in result['benchmarks']])
        self.assertEqual(result['withheld_series'], [])
        three['series'][-1]['repeats'][0]['processes'][0]['items'] = 1366
        three['series'][-1]['repeats'][0]['processes'][1]['items'] = 1366
        with self.assertRaises(ValueError):
            project(raw(three))

    def test_a_declared_startup_longer_than_the_clock_is_accepted_but_a_wrong_wall_is_not(self):
        source = report()
        sample = source['series'][0]['repeats'][0]
        sample['coordinated_start_ns'] = 10
        for row in sample['processes']:
            row['ready_ns'] = 5
            row['start_ns'] = 20
            row['end_ns'] = 130
        sample['pool_startup_ns'] = 900
        sample['wall_ns'] = 120
        sample['overlap_ns'], sample['status'] = None, 'verified'
        result = project(raw(source))
        self.assertEqual(result['benchmarks'][0]['wall_ns'][0], 120)
        sample['wall_ns'] = 121
        with self.assertRaises(ValueError):
            project(raw(source))

    def test_the_byte_cap_accepts_a_valid_report_at_the_limit_and_refuses_one_byte_more(self):
        body = raw(report())
        self.assertLess(len(body), MAX_WORKLOAD_BYTES)
        exact = body + b' ' * (MAX_WORKLOAD_BYTES - len(body))
        self.assertEqual(len(exact), MAX_WORKLOAD_BYTES)
        self.assertEqual(project(exact), project(body))
        with self.assertRaises(ValueError):
            project(exact + b' ')

    def test_text_output_and_a_bare_projection_without_a_trial_are_handled_honestly(self):
        projected = project(raw(report()))
        with self.assertRaises(ValueError):
            summarize(raw(projected))
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='.workload-projection-test-') as temporary:
            scratch = Path(temporary)
            result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'gc_profile.py'),
                                     '--state-root', str(scratch / 'absent-state'), 'measure',
                                     'project-workload', '--stdin'], cwd=scratch, input=raw(report()),
                                    capture_output=True, timeout=10, check=True)
            self.assertEqual(list(scratch.iterdir()), [])
        self.assertEqual(result.stderr, b'')
        self.assertEqual(json.loads(result.stdout), projected)

if __name__ == '__main__':
    unittest.main()
