import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).absolute().parent))

from gcprofile import bundle, journal, setup as setups, usage
from gcprofile.profiles import Profile
from test_bundle import PLATFORM, PYTHON_PIN, archive, digest


NOW = '2026-12-08T02:00:00Z'


@unittest.skipUnless(os.name == 'nt', 'Requires native Windows NTFS.')
class UsageLedger(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix='.gc-usage-test-')
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.root = self.scratch / 'private root'
        self.archive = self.scratch / 'fixture.zip'
        raw = archive()
        self.archive.write_bytes(raw)
        self.verified = bundle.verify_bundle(self.archive, bundle.BundlePin(digest(raw), PLATFORM, PYTHON_PIN))
        setups.setup(self.root, self.verified)
        receipt = setups._journal_receipt(self.root)
        self.profile = Profile(receipt['profile_name'], receipt['profile_instance_id'])
        self.ledger = self.root / 'profiles' / receipt['profile_name'] / 'data' / usage.LEDGER

    def now(self):
        from datetime import datetime, timezone
        return datetime.fromisoformat(NOW)

    def test_record_then_show_reports_the_observation_without_attribution(self):
        first = usage.record(self.root, self.profile, '123.45', '2026-12-08T00:00:00Z')
        self.assertEqual((first['changed'], first['observations'], first['remaining_ccu']),
                         (True, 1, '123.45'))
        shown = usage.show(self.root, self.profile, now=self.now())
        self.assertEqual((shown['remaining_ccu'], shown['observations'], shown['reason']),
                         ('123.45', 1, None))
        self.assertEqual(shown['observed_at'], '2026-12-08T00:00:00Z')
        self.assertEqual(shown['source'], 'manual_colab_settings')
        self.assertEqual(shown['display_precision'], '0.01')
        self.assertEqual(shown['staleness'], 'stale')
        self.assertEqual(shown['identity_status'], 'unverified')
        self.assertIsNone(shown['previous'])
        self.assertIsNone(shown['delta'])
        self.assertEqual(self.ledger.read_bytes().count(b'\n'), 1)

    def test_an_identical_repeat_is_a_no_op_with_unchanged_bytes(self):
        usage.record(self.root, self.profile, '9.5', '2026-12-08T00:00:00Z')
        before = self.ledger.read_bytes()
        repeated = usage.record(self.root, self.profile, '9.5', '2026-12-08T00:00:00Z')
        self.assertEqual((repeated['changed'], repeated['observations']), (False, 1))
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_two_observations_report_a_previous_value_and_no_attributable_delta(self):
        usage.record(self.root, self.profile, '10', '2026-12-08T00:00:00Z')
        usage.record(self.root, self.profile, '7.5', '2026-12-08T01:00:00Z')
        shown = usage.show(self.root, self.profile, now=self.now())
        self.assertEqual((shown['remaining_ccu'], shown['observations']), ('7.5', 2))
        self.assertEqual(shown['previous']['remaining_ccu'], '10')
        self.assertEqual(shown['delta']['status'], 'unavailable')
        self.assertEqual(shown['delta']['reason'], 'identity_unverified')
        self.assertIsNone(shown['delta']['displayed_delta_ccu'])

    def test_an_older_observation_is_refused_and_changes_nothing(self):
        usage.record(self.root, self.profile, '5', '2026-12-08T01:00:00Z')
        before = self.ledger.read_bytes()
        with self.assertRaises(usage.UsageFailure) as observed:
            usage.record(self.root, self.profile, '4', '2026-12-08T00:30:00Z')
        self.assertEqual(observed.exception.code, 'usage_time_order')
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_an_empty_ledger_reports_unknown_not_zero(self):
        shown = usage.show(self.root, self.profile, now=self.now())
        self.assertIsNone(shown['remaining_ccu'])
        self.assertEqual((shown['observations'], shown['reason']), (0, 'no_local_observation'))

    def test_invalid_observations_are_rejected_before_any_write(self):
        for remaining, observed in (('-1', '2026-12-08T00:00:00Z'), ('1e5', '2026-12-08T00:00:00Z'),
                                    ('1.2345678901', '2026-12-08T00:00:00Z'), ('5', '2026-12-08 00:00:00'),
                                    ('5', '2026-12-08T00:00:00+01:00'), (5, '2026-12-08T00:00:00Z')):
            with self.subTest(remaining=remaining, observed=observed):
                with self.assertRaises(ValueError):
                    usage.record(self.root, self.profile, remaining, observed)
        self.assertFalse(self.ledger.exists())

    def test_a_malformed_line_refuses_the_whole_ledger(self):
        usage.record(self.root, self.profile, '5', '2026-12-08T00:00:00Z')
        with open(self.ledger, 'ab') as stream:
            stream.write(b'{"v":1,"remaining":"private-marker"}\n')
        with self.assertRaises(usage.UsageFailure) as observed:
            usage.show(self.root, self.profile, now=self.now())
        self.assertEqual(observed.exception.code, 'usage_ledger_invalid')
        self.assertNotIn('private-marker', str(observed.exception))

    def test_a_full_ledger_refuses_rather_than_dropping_an_observation(self):
        with patch.object(usage, 'MAX_LEDGER_BYTES', 150):
            usage.record(self.root, self.profile, '10', '2026-12-08T00:00:00Z')
            usage.record(self.root, self.profile, '9', '2026-12-08T00:10:00Z')
            with self.assertRaises(usage.UsageFailure) as observed:
                usage.record(self.root, self.profile, '8', '2026-12-08T00:20:00Z')
        self.assertEqual(observed.exception.code, 'usage_ledger_full')

    def test_each_profile_keeps_its_own_ledger(self):
        journal.add_profile(self.root, 'work')
        resolved = journal.resolve_profile(self.root, 'work')
        work = Profile(resolved['name'], resolved['instance_id'])
        usage.record(self.root, work, '42', '2026-12-08T00:00:00Z')
        self.assertEqual(usage.show(self.root, work, now=self.now())['remaining_ccu'], '42')
        self.assertEqual(usage.show(self.root, self.profile, now=self.now())['reason'],
                         'no_local_observation')

    def test_a_profile_without_a_published_tree_is_refused(self):
        absent = Profile('absent', str(uuid4()))
        with self.assertRaises(usage.UsageFailure) as observed:
            usage.show(self.root, absent, now=self.now())
        self.assertEqual(observed.exception.code, 'usage_state_unavailable')


if __name__ == '__main__':
    unittest.main(verbosity=2)
