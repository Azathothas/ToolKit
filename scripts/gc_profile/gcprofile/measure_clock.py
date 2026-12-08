from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class Plan:
    shapes: tuple[str, ...]
    work_seconds: int
    cleanup_seconds: int
    max_trials_per_shape: int

    def __post_init__(self):
        if (type(self.work_seconds) is not int or type(self.cleanup_seconds) is not int
                or not 0 < self.work_seconds < self.cleanup_seconds):
            raise ValueError('The plan requires distinct positive work and cleanup cutoffs.')


SMOKE = Plan(('standard',), work_seconds=180, cleanup_seconds=300, max_trials_per_shape=1)
COMPARISON = Plan(('standard', 'highmem'), work_seconds=420, cleanup_seconds=600, max_trials_per_shape=3)


def offline_plan():
    return {'runnable': False, 'reason': 'lifetime_release_unproven',
            'smoke': {'shape': SMOKE.shapes[0], 'work_seconds': SMOKE.work_seconds,
                      'cleanup_seconds': SMOKE.cleanup_seconds},
            'comparison': {'shapes': list(COMPARISON.shapes), 'work_seconds': COMPARISON.work_seconds,
                           'cleanup_seconds': COMPARISON.cleanup_seconds,
                           'max_trials_per_shape': COMPARISON.max_trials_per_shape}}


class Cutoff(Exception):
    pass


class ClockError(Exception):
    pass


def _finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _validate_timeout(seconds):
    if not _finite_number(seconds) or seconds <= 0:
        raise ValueError('A request timeout must be positive and finite.')


class TrialClock:
    def __init__(self, plan: Plan, clock):
        self._plan = plan
        self._clock = clock
        self._start = self._last = clock()
        self._broken = not _finite_number(self._start)
        if self._broken:
            raise ClockError('Invalid initial monotonic time.')
        self._cleanup = False

    def _elapsed(self):
        if self._broken:
            raise ClockError('Invalid or retrograde monotonic time.')
        now = self._clock()
        if not _finite_number(now) or now < self._last:
            self._broken = True
            raise ClockError('Invalid or retrograde monotonic time.')
        self._last = now
        elapsed = now - self._start
        if not _finite_number(elapsed):
            self._broken = True
            raise ClockError('Invalid elapsed monotonic time.')
        return elapsed

    def remaining_work(self):
        elapsed = self._elapsed()
        return 0. if self._cleanup else max(0., self._plan.work_seconds - elapsed)

    def remaining_cleanup(self):
        return max(0., self._plan.cleanup_seconds - self._elapsed())

    def request_work(self, max_seconds):
        _validate_timeout(max_seconds)
        remaining = self.remaining_work()
        if remaining <= 0:
            raise Cutoff('Work cutoff reached.')
        return min(max_seconds, remaining)

    def request_cleanup(self, max_seconds):
        _validate_timeout(max_seconds)
        self._cleanup = True
        remaining = self.remaining_cleanup()
        if remaining <= 0:
            raise Cutoff('Cleanup-attempt deadline reached.')
        return min(max_seconds, remaining)
