import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.probes import guest_cgroup as probe


class CgroupProbe(unittest.TestCase):
    def test_v2_mount_root_is_removed_and_all_visible_ancestors_are_measured(self):
        membership = b'0::/delegated/project/worker\n'
        mounts = (b'23 9 0:24 /delegated /sys/fs/cgroup\\040work rw - cgroup2 cgroup rw\n'
                  b'24 9 0:25 /unrelated /trap rw - cgroup2 cgroup rw\n')
        values = {
            (('project', 'worker'), 'cpu.max'): b'200000 100000\n',
            (('project',), 'cpu.max'): b'10000 50000\n',
            ((), 'cpu.max'): b'max 100000\n',
            (('project', 'worker'), 'cpuset.cpus.effective'): b'0-1,6,10-11\n',
            (('project', 'worker'), 'cpu.stat'): b'usage_usec 12\nnr_throttled 3\nthrottled_usec 5\n',
            (('project', 'worker'), 'memory.max'): b'max\n',
            (('project',), 'memory.max'): b'1048576\n',
            ((), 'memory.max'): b'2097152\n',
            (('project', 'worker'), 'memory.current'): b'4096\n',
        }
        calls = []

        def read(mount, relative, filename):
            calls.append((mount.mount_id, mount.point, relative, filename))
            try:
                return values[relative, filename]
            except KeyError:
                raise FileNotFoundError from None

        result = probe.observe(membership, mounts, read)
        cpu, memory = result['controllers']['cpu'], result['controllers']['memory']
        self.assertEqual(cpu['mode'], 'v2')
        self.assertFalse(cpu['mount_root_is_slash'])
        self.assertEqual(cpu['visible_bandwidth_ceiling'], {'quota_us': 10000, 'period_us': 50000})
        self.assertEqual([item['levels_up'] for item in cpu['ancestors']], [0, 1, 2])
        self.assertTrue(cpu['all_visible_limits_read'])
        self.assertEqual(cpu['ancestors'][2]['bandwidth']['status'], 'unlimited_at_level')
        self.assertEqual(memory['visible_ceiling_bytes'], 1048576)
        self.assertEqual(memory['leaf_current']['bytes'], 4096)
        self.assertEqual(result['controllers']['cpuset']['ancestors'][0]['cpus']['count'], 5)
        self.assertEqual(result['controllers']['cpuacct']['leaf_usage']['nanoseconds'], 12000)
        self.assertEqual(cpu['leaf_throttling']['throttled_ns'], 5000)
        self.assertTrue(all(call[0:2] == (23, ('sys', 'fs', 'cgroup work')) for call in calls))
        self.assertNotIn('delegated', str(result))
        self.assertNotIn('cgroup work', str(result))
        self.assertIsNone(result['outside_visible_effective_limits'])

    def test_hybrid_uses_per_controller_membership_and_reports_v1_raw_memory(self):
        membership = b'0::/unified/g\n8:cpu:/batch/w\n7:cpuacct:/acct/w\n6:memory:/memory/w\n'
        mounts = (b'10 1 0:10 /unified /unified rw - cgroup2 cgroup rw\n'
                  b'11 1 0:11 /batch /cpu rw - cgroup cgroup rw,cpu\n'
                  b'12 1 0:12 /acct /acct rw - cgroup cgroup rw,cpuacct\n'
                  b'13 1 0:13 /memory /mem rw - cgroup cgroup rw,memory\n')
        values = {(11, ('w',), 'cpu.cfs_quota_us'): b'-1', (11, ('w',), 'cpu.cfs_period_us'): b'100000',
                  (11, (), 'cpu.cfs_quota_us'): b'90000', (11, (), 'cpu.cfs_period_us'): b'100000',
                  (11, ('w',), 'cpu.stat'): b'nr_throttled 2\nthrottled_time 17\n',
                  (12, ('w',), 'cpuacct.usage'): b'17', (13, ('w',), 'memory.usage_in_bytes'): b'99',
                  (13, ('w',), 'memory.limit_in_bytes'): b'9223372036854771712',
                  (10, ('g',), 'cpuset.cpus.effective'): b'0-2'}

        def read(mount, relative, filename):
            try:
                return values[mount.mount_id, relative, filename]
            except KeyError:
                raise FileNotFoundError from None

        controllers = probe.observe(membership, mounts, read)['controllers']
        self.assertEqual([controllers[name]['mode'] for name in ('cpu', 'cpuacct', 'memory', 'cpuset')],
                         ['v1', 'v1', 'v1', 'v2'])
        self.assertEqual(controllers['cpu']['visible_bandwidth_ceiling'], {'quota_us': 90000, 'period_us': 100000})
        self.assertEqual(controllers['cpu']['leaf_throttling']['throttled_ns'], 17)
        self.assertEqual(controllers['cpuacct']['leaf_usage']['nanoseconds'], 17)
        self.assertEqual(controllers['memory']['leaf_current']['bytes'], 99)
        self.assertEqual(controllers['memory']['ancestors'][0]['limit']['status'], 'raw_v1')
        self.assertEqual(controllers['memory']['ancestors'][0]['limit']['bytes'], 9223372036854771712)
        self.assertIsNone(controllers['memory']['visible_ceiling_bytes'])

    def test_missing_permission_malformed_and_mount_mismatch_do_not_imply_unlimited(self):
        membership = b'0::/container/w\n'
        mounts = b'1 0 0:1 / /cg rw - cgroup2 cgroup rw\n'

        def read(_mount, relative, filename):
            if filename == 'cpu.max':
                if relative == ('container', 'w'):
                    raise PermissionError
                if relative == ('container',):
                    return b'1000 0'
                return b'max 100000'
            if filename == 'memory.max':
                raise probe.MountMismatch
            raise FileNotFoundError

        controllers = probe.observe(membership, mounts, read)['controllers']
        cpu = controllers['cpu']
        self.assertTrue(cpu['mount_root_is_slash'])
        self.assertIsNone(cpu['visible_bandwidth_ceiling'])
        self.assertFalse(cpu['all_visible_limits_read'])
        self.assertEqual([entry['bandwidth']['status'] for entry in cpu['ancestors']],
                         ['permission_denied', 'malformed', 'unlimited_at_level'])
        self.assertEqual(controllers['memory']['ancestors'][0]['limit']['status'], 'mount_changed')
        self.assertEqual(controllers['cpuacct']['leaf_usage']['status'], 'unavailable')

    def test_mount_candidate_prefers_more_visible_ancestors_and_matches_components(self):
        mounts = (b'31 1 0:31 /team/blue /partial rw - cgroup2 cgroup rw\n'
                  b'29 1 0:31 /team /complete rw - cgroup2 cgroup rw\n'
                  b'27 1 0:27 /te /trap rw - cgroup2 cgroup rw\n')
        observed = set()

        def read(mount, relative, name):
            observed.add((mount.mount_id, relative))
            raise FileNotFoundError

        probe.observe(b'0::/team/blue/leaf\n', mounts, read)
        self.assertEqual(observed, {(29, ('blue', 'leaf')), (29, ('blue',)), (29, ())})

    def test_traversal_duplicate_membership_and_oversized_metadata_never_read_paths(self):
        def read(*_):
            self.fail('Read from malformed topology')

        valid = b'12 1 0:1 / /cg rw - cgroup2 cgroup rw\n'
        for data in (b'0::/../different\n', b'0::/a\n0::/b\n', b'0::/a//b\n',
                     b'0::/a\0b\n', b'0::/' + b'x' * probe.PROC_LIMIT):
            self.assertEqual(probe.observe(data, valid, read)['reason'], 'topology_malformed')
        self.assertEqual(probe.observe(b'0::/safe\n', valid.replace(b'/cg', b'/cg\\077'), read)['reason'],
                         'topology_malformed')
        result = probe.observe(b'5:cpu:/g\n0::/g\n', valid, lambda *_: b'max 100000')
        self.assertEqual(result['controllers']['cpu']['reason'], 'matching_mount_missing')

    def test_capture_discards_values_if_membership_changes_during_collection(self):
        mount = b'12 1 0:1 / /cg rw - cgroup2 cgroup rw\n'
        with patch.object(probe.sys, 'platform', 'linux'), patch.object(probe, '_read_member', return_value=b'0'), \
                patch.object(probe, '_snapshot', side_effect=[(b'0::/first\n', mount), (b'0::/second\n', mount)]):
            result = probe.capture()
        self.assertEqual(result['controllers'], {})
        self.assertEqual(result['reason'], 'topology_changed')

    def test_mount_id_must_match_the_open_descriptor_and_is_not_optional(self):
        for raw in (b'mnt_id:\t24\n', b'pos:\t0\n', b'mnt_id:\t23\nmnt_id:\t23\n'):
            with patch.object(probe, '_proc', return_value=raw) as read:
                with self.assertRaises(probe.MountMismatch):
                    probe._check_mount(4, 23)
            read.assert_called_once_with('/proc/self/fdinfo/4', probe.VALUE_LIMIT)
        with patch.object(probe, '_proc', return_value=b'pos:\t0\nmnt_id:\t23\n'):
            probe._check_mount(4, 23)

    def test_v1_cpuset_fallback_is_labelled_configured_and_refuses_overlapping_intervals(self):
        mount = b'12 1 0:1 / /cpuset rw - cgroup cgroup rw,cpuset\n'

        def read(_mount, relative, leaf):
            if leaf == 'cpuset.effective_cpus':
                raise FileNotFoundError
            return b'0-3,3-4' if relative else b'0-3,5'

        cpus = probe.observe(b'4:cpuset:/test\n', mount, read)['controllers']['cpuset']['ancestors']
        self.assertEqual(cpus[0]['cpus']['status'], 'malformed')
        self.assertEqual(cpus[1]['cpus'], {'status': 'observed', 'source': 'configured', 'count': 5})

    @unittest.skipIf(sys.platform.startswith('linux'), 'This control checks unsupported-platform refusal.')
    def test_actual_script_returns_unsupported_on_non_linux(self):
        run = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(ROOT / 'research/probes/guest_cgroup.py')],
                             stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=5)
        self.assertEqual(json.loads(run.stdout)['reason'], 'requires_linux')
        self.assertEqual(run.stderr, b'')


if __name__ == '__main__':
    unittest.main()
