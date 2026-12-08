from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gcprofile.measure_clock import (COMPARISON, SMOKE, ClockError, Cutoff, TrialClock, offline_plan)


class FakeClock:
    def __init__(self, time):
        self.time = time

    def __call__(self):
        return self.time


class TimeBudgets(unittest.TestCase):
    def test_request_near_cutoff_is_capped_by_absolute_work_budget(self):
        for plan, offset in [(SMOKE, 179), (COMPARISON, 419)]:
            with self.subTest(plan=plan):
                clock = FakeClock(1000.)
                trial = TrialClock(plan, clock)
                self.assertEqual(trial.request_work(1.25), 1.25)
                clock.time = 1000. + offset
                self.assertEqual(trial.request_work(20), 1.)
                clock.time += 1.
                self.assertEqual(trial.remaining_work(), 0.)
                with self.assertRaises(Cutoff):
                    trial.request_work(1)

    def test_cleanup_retains_reserve_and_expired_work_cannot_restart(self):
        clock = FakeClock(0.)
        trial = TrialClock(SMOKE, clock)
        clock.time = 181.
        with self.assertRaises(Cutoff):
            trial.request_work(5)
        self.assertEqual(trial.request_cleanup(120), 119.)
        clock.time = 300.
        self.assertEqual(trial.remaining_cleanup(), 0.)
        with self.assertRaises(Cutoff):
            trial.request_cleanup(1)

    def test_cleanup_starts_a_one_way_phase_even_before_cutoff(self):
        trial = TrialClock(SMOKE, FakeClock(20.))
        self.assertEqual(trial.request_cleanup(2), 2.)
        self.assertEqual(trial.remaining_work(), 0.)
        with self.assertRaises(Cutoff):
            trial.request_work(1)

    def test_rejects_invalid_or_retrograde_time(self):
        for value in (float('nan'), float('inf'), -float('inf'), True, '0', 10**400):
            with self.subTest(value=value), self.assertRaises(ClockError):
                TrialClock(SMOKE, FakeClock(value))
        clock = FakeClock(10.)
        trial = TrialClock(SMOKE, clock)
        clock.time = 11.
        self.assertEqual(trial.remaining_work(), 179.)
        clock.time = 10.5
        with self.assertRaises(ClockError):
            trial.remaining_work()
        clock.time = 11.5
        with self.assertRaises(ClockError):
            trial.request_cleanup(1)
        trial = TrialClock(SMOKE, FakeClock(10.))
        for timeout in (float('nan'), float('inf'), True, 0, -1):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                trial.request_work(timeout)

    def test_cli_plan_matches_typed_parameters_and_returns_fresh_copies(self):
        result = offline_plan()
        self.assertEqual(result['smoke']['work_seconds'], SMOKE.work_seconds)
        self.assertEqual(result['comparison']['cleanup_seconds'], COMPARISON.cleanup_seconds)
        result['comparison']['shapes'].clear()
        self.assertEqual(offline_plan()['comparison']['shapes'], ['standard', 'highmem'])
        self.assertIs(offline_plan()['runnable'], False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
