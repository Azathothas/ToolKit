import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.probes import guest_perf_stat as probe


COMPLETE = (b'12.345678;msec;task-clock;12345678;100.00;1.5;CPUs utilized\n'
            b'1000;;cycles;12300000;100.00;;\n'
            b'1999;;instructions;12300000;100.00;9.99;insn per cycle\n')


class GuestPerfStat(unittest.TestCase):
    def test_observes_only_requested_counters_and_does_not_trust_displayed_ipc(self):
        result = probe.report(COMPLETE, capture_status='completed')
        self.assertEqual(result['status'], 'observed')
        self.assertEqual(result['events']['task-clock'], {
            'status': 'observed', 'displayed_value': 12345678, 'unit': 'ns',
            'reported_runtime_ns': 12345678, 'displayed_running_percent': '100.00',
        })
        self.assertEqual(result['events']['cycles']['displayed_value'], 1000)
        self.assertEqual(result['events']['instructions']['displayed_value'], 1999)
        self.assertIsNone(result['ipc'])
        self.assertEqual(result['ipc_reason'], 'counter_pair_not_attested')
        self.assertNotIn('9.99', json.dumps(result))

    def test_recognizes_missing_unsupported_and_not_counted_without_imputing_zero(self):
        for raw, expected in (
            (b'', ('missing', 'missing', 'missing')),
            (b'<not counted>;msec;task-clock;0;100.00;;\n'
             b'<not supported>;;cycles;0;100.00;;\n', ('not_counted', 'not_supported', 'missing')),
        ):
            result = probe.report(raw, capture_status='completed')
            self.assertEqual(result['status'], 'partial')
            self.assertEqual(tuple(row['status'] for row in result['events'].values()), expected)
            self.assertTrue(all(row['displayed_value'] is None for row in result['events'].values()))
            self.assertEqual(result['ipc_reason'], 'counter_pair_unavailable')

    def test_numeric_zero_is_distinct_from_nonrunning_or_multiplexed(self):
        result = probe.report(b'0;;cycles;80;100.00\n1;;instructions;1;0.01\n0;msec;task-clock;0;100.00\n',
                              capture_status='completed')
        self.assertEqual(result['events']['cycles']['displayed_value'], 0)
        self.assertEqual(result['events']['task-clock']['status'], 'not_counted')
        instruction = result['events']['instructions']
        self.assertEqual((instruction['status'], instruction['displayed_value'],
                          instruction['displayed_running_percent']), ('partial_coverage', None, '0.01'))
        self.assertIsNone(result['ipc'])

    def test_failed_collection_never_admits_plausible_complete_rows(self):
        for status in ('command_failed', 'incomplete_capture', 'permission_denied', 'unavailable'):
            with self.subTest(status=status):
                result = probe.report(COMPLETE, capture_status=status)
                self.assertEqual(result['status'], status)
                self.assertTrue(all(row['status'] == status and row['displayed_value'] is None
                                    for row in result['events'].values()))
                self.assertIsNone(result['ipc'])

    def test_rejects_ambiguous_layout_and_never_returns_a_partial_valid_prefix(self):
        bad_lines = (
            b'1;;cycles;2;100.00\n', b'1;;cpu_core/cycles/;2;100.00\n', b'1;;cycles:u;2;100.00\n',
            b'1.0;1;;cycles;2;100.00\n', b'1;;private-diagnostic-id;2;100.00\n',
            b'1;;cycles;2;100.00;123\n', b'1;;cycles;2;100.00;;', b'\x1b[31m1;;cycles;2;100.00\n',
            b'# secret marker\n', b'\n' * 33, b'x' * 8193,
        )
        for bad in bad_lines:
            with self.subTest(bad=bad[:80]):
                result = probe.report(COMPLETE + bad, capture_status='completed')
                self.assertEqual(result['status'], 'invalid_capture')
                self.assertTrue(all(row['displayed_value'] is None for row in result['events'].values()))
                self.assertNotIn('private-diagnostic-id', json.dumps(result))

    def test_units_bounds_and_decimal_grammar_are_strict(self):
        for record in (
            b'12;sec;task-clock;5;100\n', b'0.0000001;msec;task-clock;5;100\n',
            b'1;msec;cycles;5;100.00\n', b'1.00;;cycles;5;100.00\n',
            b'1,000;;cycles;5;100.00\n', b'1e3;;cycles;5;100.00\n',
            b'18446744073709551616;;cycles;5;100.00\n', b'10;;cycles;18446744073709551616;100.00\n',
            b'1;;cycles;5;100.01\n', b'1;;cycles;5;100.000\n', b'1;;cycles;-1;100.00\n',
        ):
            with self.subTest(record=record):
                self.assertEqual(probe.report(record, capture_status='completed')['status'], 'invalid_capture')

    def test_subprocess_parse_command_reports_success_and_invalid_input(self):
        argv = [sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'research/probes/guest_perf_stat.py'),
                '--capture-status', 'completed']
        for raw, status, code in ((b'# started on Tue Dec  8 01:02:03 2026\r\n\r\n' + COMPLETE.replace(b'\n', b'\r\n'),
                                   'observed', 0), (b'1;;cycles;1;100.00', 'invalid_capture', 8)):
            result = subprocess.run(argv, input=raw, capture_output=True, timeout=10)
            self.assertEqual((result.returncode, result.stderr), (code, b''))
            self.assertEqual(json.loads(result.stdout)['status'], status)


if __name__ == '__main__':
    unittest.main()
