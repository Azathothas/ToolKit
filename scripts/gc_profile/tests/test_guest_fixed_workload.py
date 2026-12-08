import hashlib
import json
import multiprocessing
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.probes import guest_fixed_workload as probe


class FixedWorkload(unittest.TestCase):
    def test_partition_remains_fixed_and_balanced(self):
        for workers in range(1, 5):
            counts = probe.partition(4096, workers)
            self.assertEqual((len(counts), sum(counts)), (workers, 4096))
            self.assertLessEqual(max(counts) - min(counts), 1)
        for total, workers in ((0, 1), (1, 2), (10, 5), (10, True)):
            with self.assertRaises(ValueError):
                probe.partition(total, workers)

    def observations(self, *, overlap=True):
        second_start = 105 if overlap else 110
        return [{'index': 0, 'pid': 11, 'ready_ns': 90, 'start_ns': 101, 'end_ns': 110,
                 'cpu_ns': 7, 'items': 2, 'oracle_sha256': 'a' * 64},
                {'index': 1, 'pid': 12, 'ready_ns': 95, 'start_ns': second_start, 'end_ns': 120,
                 'cpu_ns': 5, 'items': 1, 'oracle_sha256': 'a' * 64}]

    def test_intersection_uses_worker_timestamps_not_pool_size_and_needs_resolution(self):
        confirmed = probe.summarize_repeat(self.observations(), (2, 1), 'a' * 64, 100, 1)
        self.assertEqual((confirmed['overlap_ns'], confirmed['status'], confirmed['wall_ns']), (5, 'verified', 20))
        serial = probe.summarize_repeat(self.observations(overlap=False), (2, 1), 'a' * 64, 100, 1)
        self.assertEqual((serial['overlap_ns'], serial['status']), (0, 'overlap_not_observed'))
        low = probe.summarize_repeat(self.observations(), (2, 1), 'a' * 64, 100, 20)
        self.assertEqual(low['status'], 'below_timer_resolution')

    def test_wrong_result_total_or_worker_sequence_is_not_a_sample(self):
        for field, value in (('pid', 11), ('index', 0), ('items', 2), ('ready_ns', 102), ('start_ns', 99),
                             ('end_ns', 100), ('cpu_ns', -1), ('oracle_sha256', 'b' * 64)):
            with self.subTest(field=field):
                rows = self.observations()
                rows[1][field] = value
                with self.assertRaises(probe.TrialFailure):
                    probe.summarize_repeat(rows, (2, 1), 'a' * 64, 100, 1)

    def test_unpinned_fixture_bytes_never_reach_compile(self):
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='.gc-workload-test-') as scratch:
            tampered = Path(scratch) / 'fixture.py'
            tampered.write_bytes(b'def fixture(_): return 385\n')
            with self.assertRaisesRegex(probe.TrialFailure, '^fixture_pin_mismatch$'):
                probe.load_fixture(tampered)

    def test_expired_work_budget_refuses_before_launching_a_child(self):
        before = {child.pid for child in multiprocessing.active_children()}
        with self.assertRaisesRegex(probe.TrialFailure, '^work_deadline$'):
            probe.repeat('compile', (1,), b'', b'', 'a' * 64, time.monotonic() - 1, 1)
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)

    def test_cleanup_reaps_an_owned_running_child(self):
        child = multiprocessing.get_context('spawn').Process(target=time.sleep, args=(15,))
        child.start()
        try:
            self.assertTrue(child.is_alive())
            probe._terminate([child])
            self.assertFalse(child.is_alive())
            self.assertIsNotNone(child.exitcode)
        finally:
            if child.is_alive():
                child.kill()
                child.join(2)
            if not child.is_alive():
                child.close()

    def test_command_completes_fixed_oracles_across_two_worker_settings(self):
        script = ROOT / 'research/probes/guest_fixed_workload.py'
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='.gc-workload-test-') as scratch:
            result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(script), '--scratch', scratch,
                                     '--workers', '2', '--work-seconds', '50'], check=True,
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            self.assertEqual(list(Path(scratch).iterdir()), [])
        self.assertEqual(result.stderr, b'')
        output = json.loads(result.stdout)
        self.assertEqual((output['ok'], output['settings'], output['schema_version']), (True, [1, 2], 1))
        self.assertIsNone(output['parallel_speedup'])
        self.assertEqual(len(output['series']), 4)
        compile_expected = hashlib.sha256(b'385\n').hexdigest()
        for series in output['series']:
            workers = series['workers']
            self.assertEqual(series['work_items'], 4096)
            self.assertEqual(len(series['repeats']), 3)
            if series['kind'] == 'compile':
                self.assertEqual(series['oracle_sha256'], compile_expected)
                self.assertEqual(series['payload_bytes'], 4096 * 83)
            else:
                self.assertEqual(series['oracle_sha256'], output['scratch']['sha256'])
            for repeat in [series['warmup'], *series['repeats']]:
                self.assertIn(repeat['status'], ('verified', 'overlap_not_observed', 'below_timer_resolution'))
                self.assertEqual(len({row['pid'] for row in repeat['processes']}), workers)
                self.assertEqual(sum(row['items'] for row in repeat['processes']), 4096)
                self.assertTrue(all(row['oracle_sha256'] == series['oracle_sha256'] for row in repeat['processes']))


if __name__ == '__main__':
    unittest.main()
