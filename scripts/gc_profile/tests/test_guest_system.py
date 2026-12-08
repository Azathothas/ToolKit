import errno
import json
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.probes import guest_system as probe


class GuestSystem(unittest.TestCase):
    def setUp(self):
        expected_device = patch.object(probe, '_kvm_device_number', return_value=99)
        expected_device.start()
        self.addCleanup(expected_device.stop)

    def test_release_and_memory_parse_only_allowlisted_values(self):
        self.assertEqual(probe.os_release(b'NAME="Some Linux"\nID=arch\nVERSION_ID="1.2-rc"\nHOSTNAME=private\n'),
                         {'id': 'arch', 'version_id': '1.2-rc'})
        self.assertEqual(probe.os_release(b'ID=one\nID=two\nVERSION_ID="$(touch /tmp/bad)"\n'),
                         {'id': None, 'version_id': None})
        self.assertEqual(probe.mem_total(b'MemFree: 10 kB\nMemTotal:     1234 kB\n'), 1263616)
        for payload in (b'MemTotal: 1 MB\n', b'MemTotal: -1 kB\n', b'MemTotal: 1 kB\nMemTotal: 2 kB\n'):
            self.assertIsNone(probe.mem_total(payload))

    def test_lscpu_allowlist_excludes_identifiers_and_checks_counts(self):
        raw = b'{"lscpu":[{"field":"Architecture:","data":"x86_64"},{"field":"CPU(s):","data":"8"},' \
              b'{"field":"Model name:","data":"Synthetic CPU"},{"field":"Host name:","data":"private"},' \
              b'{"field":"Core(s) per socket:","data":"not a count"}]}'
        self.assertEqual(probe.parse_lscpu(raw), {'architecture': 'x86_64', 'visible_cpus': 8, 'model': 'Synthetic CPU'})
        with self.assertRaises(ValueError):
            probe.parse_lscpu(b'{"lscpu":[{"field":"CPU(s):","data":"1"},{"field":"CPU(s):","data":"2"}]}')
        with self.assertRaises(ValueError):
            probe.parse_lscpu(b'{"lscpu":[],"lscpu":[]}')

    def test_helper_cleanup_uses_a_second_finite_wait_and_withholds_unconfirmed_result(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired('fixture', 1.0)
        with patch.object(probe.subprocess, 'Popen', return_value=child) as launch, \
                patch.object(probe, '_read_lscpu', return_value=('size_limit', None)):
            self.assertEqual(probe._collect_lscpu('/usr/bin/lscpu'), ('cleanup_unconfirmed', None))
        launch.assert_called_once_with(['/usr/bin/lscpu', '--json'], cwd='/', env={'LC_ALL': 'C'},
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        child.stdout.close.assert_called_once_with()
        child.kill.assert_called_once_with()
        child.wait.assert_called_once_with(timeout=1.0)

    def node(self, *, ino=4, mode=stat.S_IFCHR):
        return SimpleNamespace(st_mode=mode, st_dev=2, st_ino=ino, st_rdev=99)

    def test_kvm_visibility_never_opens_without_explicit_consent(self):
        with patch.object(probe, '_device_stat', return_value=self.node()), patch.object(probe, '_query_kvm') as active:
            observed = probe.kvm('x86_64', approve=False)
        active.assert_not_called()
        self.assertEqual(observed, {'device': 'character_node', 'open': 'not_requested', 'api_version': None,
                                    'api_status': 'not_requested'})
        with patch.object(probe, '_device_stat', side_effect=FileNotFoundError), patch.object(probe, '_query_kvm') as active:
            observed = probe.kvm('x86_64', approve=True)
        active.assert_not_called()
        self.assertEqual(observed['device'], 'missing')
        self.assertIsNone(observed['api_version'])

    def test_unsupported_architecture_and_non_kvm_device_do_not_open(self):
        node = self.node()
        with patch.object(probe, '_device_stat', return_value=node), patch.object(probe, '_query_kvm') as query:
            result = probe.kvm('unrecognized', approve=True)
            self.assertEqual(result['api_status'], 'unsupported_architecture')
            node.st_rdev = 14
            result = probe.kvm('x86_64', approve=True)
            self.assertEqual(result['device'], 'unexpected_device_number')
            self.assertEqual(result['open'], 'not_attempted')
        query.assert_not_called()

    def test_kvm_open_and_ioctl_are_separate_and_fd_is_closed_on_every_path(self):
        paths = (
            (self.node(), 12, 'opened', 'observed', 12),
            (self.node(), OSError(errno.ENOTTY, 'not supported'), 'opened', 'unsupported', None),
            (self.node(ino=100), 12, 'device_changed', 'not_attempted', None),
        )
        for actual, outcome, opened, api, version in paths:
            with self.subTest(api=api), patch.object(probe, '_device_stat', return_value=self.node()), \
                    patch.object(probe, '_device_open', return_value=7), patch.object(probe.os, 'fstat', return_value=actual), \
                    patch.object(probe.os, 'close') as close, patch.object(probe, '_ioctl_version') as query:
                if isinstance(outcome, OSError):
                    query.side_effect = outcome
                else:
                    query.return_value = outcome
                observed = probe.kvm('x86_64', approve=True)
            self.assertEqual((observed['open'], observed['api_status'], observed['api_version']), (opened, api, version))
            self.assertEqual(query.call_count, 0 if opened == 'device_changed' else 1)
            close.assert_called_once_with(7)
        with patch.object(probe, '_device_stat', return_value=self.node()), \
                patch.object(probe, '_device_open', side_effect=PermissionError(errno.EACCES, 'denied')):
            observed = probe.kvm('x86_64', approve=True)
        self.assertEqual((observed['open'], observed['api_status']), ('permission_denied', 'not_attempted'))

    @unittest.skipIf(sys.platform.startswith('linux'), 'This control checks unsupported-platform refusal.')
    def test_standalone_command_refuses_to_create_non_linux_evidence(self):
        result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'research/probes/guest_system.py')],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)
        self.assertEqual((json.loads(result.stdout)['reason'], result.stderr), ('requires_linux', b''))


if __name__ == '__main__':
    unittest.main()
