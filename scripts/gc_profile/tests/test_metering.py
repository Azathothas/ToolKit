from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile.metering import BalanceBudget, Reading, balance_gate, compare_displayed, manual_reading


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def verified(balance, *, when=START, context='fixture-subject-a', source='official_cli_usage', precision='0.01'):
    return Reading(Decimal(balance), when, source, None if precision is None else Decimal(precision), context)


class Metering(unittest.TestCase):
    def test_manual_zero_preserves_display_precision_and_utc(self):
        reading = manual_reading('0.00', '2026-01-01T00:00:00Z')
        self.assertEqual(reading.public(now=START), {
            'remaining_ccu': '0.00', 'display_precision': '0.01', 'observed_at': '2026-01-01T00:00:00Z',
            'source': 'manual_colab_settings', 'staleness': 'fresh', 'identity_status': 'unverified',
        })
        self.assertEqual(reading.public(now=START + timedelta(seconds=61))['staleness'], 'stale')
        self.assertEqual(reading.public(now=START - timedelta(seconds=1))['staleness'], 'unknown')
        self.assertEqual(reading, manual_reading('0.00', '2026-01-01T00:00:00Z'))

    def test_rejects_implicit_numbers_and_non_utc(self):
        for value in (None, True, 0, 0.0, 'NaN', 'Infinity', '-0.00', '+1', '1e2', ' 1', '01', '.1', '1.',
                      '1,00', '１', '1.0000000000', '1000000000000000000000'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                manual_reading(value, '2026-01-01T00:00:00Z')
        for value in ('2026-01-01T00:00:00', '2026-01-01T00:00:00+00:00', '2026-02-30T00:00:00Z',
                      '2026-01-01t00:00:00z', '2026-01-01T00:00:60Z', '20260101T000000Z', None, 0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                manual_reading('1', value)
        with self.assertRaises(ValueError):
            verified('1.001', precision='0.01')
        with self.assertRaises(ValueError):
            verified('1.00', when=START.replace(tzinfo=None))

    def test_compare_withholds_mixed_and_unproved_context(self):
        later = START + timedelta(seconds=1)
        before = verified('10.00')
        valid = verified('9.00', when=later)
        cases = (
            (None, valid, True, 'balance_missing'),
            (before, verified('9.00', when=later, context=None), True, 'identity_unverified'),
            (before, verified('9.00', when=later, context='fixture-subject-b'), True, 'different_identity'),
            (before, verified('9.00', when=later, source='manual_colab_settings'), True, 'different_meter_source'),
            (before, verified('9.0', when=later, precision='0.1'), True, 'precision_mismatch'),
            (verified('10.00', precision=None), verified('9.00', when=later, precision=None), True,
             'precision_unknown'),
            (before, valid, False, 'window_unverified'),
            (before, verified('9.00'), True, 'observation_order'),
        )
        for first, last, window, reason in cases:
            with self.subTest(reason=reason):
                result = compare_displayed(first, last, comparable_window=window)
                self.assertEqual((result.status, result.reason, result.displayed_delta_ccu),
                                 ('unavailable', reason, None))
        self.assertNotIn('fixture-subject-a', repr(before))
        self.assertNotIn('fixture-subject-a', repr(before.public(now=START)))

    def test_current_meters_never_compute_a_charge(self):
        later = START + timedelta(seconds=1)
        before = verified('100.00')
        for text, confounders, status, delta in (
            ('99.80', (), 'provisional', '0.20'), ('100.00', (), 'provisional', '0.00'),
            ('100.02', (), 'confounded', '-0.02'), ('99.80', ('concurrent_activity',), 'confounded', '0.20'),
            ('99.80', ('prior_debit_pending',), 'confounded', '0.20'),
            ('100.00', ('grant_or_refill',), 'confounded', '0.00'),
        ):
            with self.subTest(balance=text, confounders=confounders):
                result = compare_displayed(before, verified(text, when=later), comparable_window=True,
                                           confounders=confounders)
                output = result.public()
                self.assertEqual((output['status'], output['displayed_delta_ccu']), (status, delta))
                self.assertIsNone(output['attributed_ccu'])
                self.assertIsNone(output['attributed_interval_ccu'])
                self.assertIsNone(output['settled'])
        with self.assertRaises(ValueError):
            compare_displayed(before, verified('0.00', when=later), comparable_window=True,
                              confounders=('untrusted reason',))
        with localcontext() as ambient:
            ambient.prec = 1
            result = compare_displayed(before, verified('99.81', when=later), comparable_window=True)
            self.assertEqual(result.displayed_delta_ccu, Decimal('0.19'))

    def test_plan_uses_one_fixed_baseline_over_the_batch(self):
        baseline = verified('10.00')
        parameters = dict(now=START + timedelta(seconds=2), max_age_seconds=60, floor=Decimal('8.00'),
                          max_drop=Decimal('0.12'))
        first = balance_gate(baseline, verified('9.94', when=START + timedelta(seconds=1)), **parameters)
        next_reading = verified('9.88', when=START + timedelta(seconds=2))
        second = balance_gate(baseline, next_reading, **parameters)
        self.assertEqual((first.allowed, first.reason), (True, None))
        self.assertEqual((second.allowed, second.reason), (False, 'max_drop_reached'))
        self.assertFalse(balance_gate(baseline, next_reading, **parameters, allow_wall_only=True).allowed)
        floor = balance_gate(baseline, verified('8.00', when=next_reading.observed_at), **parameters)
        self.assertEqual((floor.allowed, floor.reason), (False, 'floor_reached'))
        baseline_below = balance_gate(verified('8.00'), verified('8.01', when=next_reading.observed_at), **parameters)
        self.assertFalse(baseline_below.allowed)
        at_start = balance_gate(baseline, baseline, **parameters)
        self.assertTrue(at_start.allowed)
        with self.assertRaises(ValueError):
            balance_gate(baseline, next_reading, **(parameters | {'max_drop': Decimal(0)}))

    def test_threshold_crossing_latches_even_if_the_meter_later_refills(self):
        budget = BalanceBudget(verified('10.00'), max_age_seconds=60, floor=Decimal('8'),
                               max_drop=Decimal('0.10'), allow_wall_only=True)
        first_time = START + timedelta(seconds=1)
        later = START + timedelta(seconds=90)
        self.assertTrue(budget.check(verified('9.93', when=first_time), now=first_time).allowed)
        crossed = budget.check(verified('9.90', when=first_time + timedelta(seconds=1)), now=later)
        self.assertEqual((crossed.allowed, crossed.reason), (False, 'max_drop_reached'))
        self.assertEqual(budget.check(verified('10.00', when=later), now=later), crossed)
        self.assertEqual(budget.check(None, now=later), crossed)

    def test_missing_or_stale_balance_requires_explicit_wall_only_plan(self):
        baseline = verified('10.00')
        stale = verified('9.95', when=START + timedelta(seconds=1))
        parameters = dict(now=START + timedelta(seconds=62), max_age_seconds=60, floor=Decimal('8'),
                          max_drop=Decimal('0.12'))
        for current, reason in [(stale, 'meter_stale'), (None, 'balance_missing')]:
            with self.subTest(reason=reason):
                blocked = balance_gate(baseline, current, **parameters)
                wall = balance_gate(baseline, current, **parameters, allow_wall_only=True)
                self.assertEqual((blocked.allowed, blocked.reason, blocked.mode), (False, reason, 'metered'))
                self.assertEqual((wall.allowed, wall.reason, wall.mode), (True, reason, 'wall_time_only'))
        manual = manual_reading('9.95', '2026-01-01T00:01:02Z')
        self.assertEqual(balance_gate(baseline, manual, **parameters).reason, 'identity_unverified')


if __name__ == '__main__':
    unittest.main(verbosity=2)
