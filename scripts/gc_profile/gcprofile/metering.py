from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Context, Decimal
import re


_BALANCE = re.compile(r'(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,9})?', re.ASCII)
_UTC = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z', re.ASCII)
_SOURCES = {'manual_colab_settings', 'official_cli_usage'}
_CONFOUNDERS = {'concurrent_activity', 'prior_debit_pending', 'grant_or_refill'}


def _valid_decimal(value):
    return (type(value) is Decimal and value.is_finite() and not value.is_signed()
            and -9 <= value.as_tuple().exponent <= 0 and value.adjusted() < 18)


def _validate_utc(value):
    if type(value) is not datetime or value.tzinfo is not timezone.utc:
        raise ValueError('Expected an explicit UTC time.')


def _validate_age(value):
    if type(value) is not int or value <= 0:
        raise ValueError('Expected a positive observation age limit in seconds.')


def _decimal_text(value):
    return None if value is None else format(value, 'f')


@dataclass(frozen=True)
class Reading:
    remaining_ccu: Decimal
    observed_at: datetime
    source: str
    display_precision: Decimal | None
    verified_context: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if not _valid_decimal(self.remaining_ccu):
            raise ValueError('Invalid CCU display value.')
        _validate_utc(self.observed_at)
        if type(self.source) is not str or self.source not in _SOURCES:
            raise ValueError('Unknown account meter source.')
        if self.display_precision is not None:
            precision = self.display_precision
            if (not _valid_decimal(precision) or precision.as_tuple().digits != (1,)
                    or precision.as_tuple().exponent != self.remaining_ccu.as_tuple().exponent):
                raise ValueError('CCU display precision does not match the recorded value.')
        if self.verified_context is not None and (type(self.verified_context) is not str
                                                  or not 0 < len(self.verified_context) <= 512):
            raise ValueError('Invalid verified account context.')

    def staleness(self, *, now, max_age_seconds=60):
        _validate_utc(now)
        _validate_age(max_age_seconds)
        age = (now - self.observed_at).total_seconds()
        if age < 0:
            return 'unknown'
        return 'stale' if age > max_age_seconds else 'fresh'

    def public(self, *, now, max_age_seconds=60):
        return {'remaining_ccu': _decimal_text(self.remaining_ccu),
                'observed_at': self.observed_at.isoformat().replace('+00:00', 'Z'),
                'source': self.source, 'display_precision': _decimal_text(self.display_precision),
                'staleness': self.staleness(now=now, max_age_seconds=max_age_seconds),
                'identity_status': 'verified' if self.verified_context is not None else 'unverified'}


def manual_reading(remaining: str, observed_at: str) -> Reading:
    if type(remaining) is not str or not _BALANCE.fullmatch(remaining):
        raise ValueError('Expected a nonnegative CCU display value in decimal notation.')
    if type(observed_at) is not str or not _UTC.fullmatch(observed_at):
        raise ValueError('Expected an observation timestamp as YYYY-MM-DDTHH:MM:SSZ.')
    time = datetime.fromisoformat(observed_at)
    balance = Decimal(remaining)
    precision = Decimal((0, (1,), balance.as_tuple().exponent))
    return Reading(balance, time, 'manual_colab_settings', precision)


@dataclass(frozen=True)
class BalanceDelta:
    status: str
    reason: str
    displayed_delta_ccu: Decimal | None = None

    def public(self):
        return {'status': self.status, 'reason': self.reason,
                'displayed_delta_ccu': _decimal_text(self.displayed_delta_ccu),
                'attributed_ccu': None, 'attributed_interval_ccu': None, 'settled': None}


def _context_mismatch(before, after):
    if before is None or after is None:
        return 'balance_missing'
    if before.verified_context is None or after.verified_context is None:
        return 'identity_unverified'
    if before.verified_context != after.verified_context:
        return 'different_identity'
    if before.source != after.source:
        return 'different_meter_source'
    if before.display_precision is None or after.display_precision is None:
        return 'precision_unknown'
    if before.display_precision != after.display_precision:
        return 'precision_mismatch'
    return None


def _subtract(before, after):
    return Context(prec=32).subtract(before, after)


def compare_displayed(before: Reading | None, after: Reading | None, *, comparable_window: bool,
                      confounders=()) -> BalanceDelta:
    if type(comparable_window) is not bool or type(confounders) is not tuple or any(
            type(reason) is not str or reason not in _CONFOUNDERS for reason in confounders):
        raise ValueError('Invalid meter comparison evidence.')
    reason = _context_mismatch(before, after)
    if reason is not None:
        return BalanceDelta('unavailable', reason)
    if not comparable_window:
        return BalanceDelta('unavailable', 'window_unverified')
    if before.observed_at >= after.observed_at:
        return BalanceDelta('unavailable', 'observation_order')
    delta = _subtract(before.remaining_ccu, after.remaining_ccu)
    if confounders:
        return BalanceDelta('confounded', 'intervening_activity', delta)
    if delta < 0:
        return BalanceDelta('confounded', 'balance_increased', delta)
    return BalanceDelta('provisional', 'settlement_and_attribution_unverified', delta)


@dataclass(frozen=True)
class Gate:
    allowed: bool
    reason: str | None
    mode: str = 'metered'


def _validate_thresholds(max_age_seconds, floor, max_drop, allow_wall_only):
    _validate_age(max_age_seconds)
    if not _valid_decimal(floor) or not _valid_decimal(max_drop) or max_drop == 0 or type(allow_wall_only) is not bool:
        raise ValueError('Invalid measurement balance thresholds.')


def balance_gate(baseline: Reading | None, current: Reading | None, *, now, max_age_seconds, floor, max_drop,
                 allow_wall_only=False) -> Gate:
    _validate_utc(now)
    _validate_thresholds(max_age_seconds, floor, max_drop, allow_wall_only)
    reason = _context_mismatch(baseline, current)
    if reason is None and (baseline.observed_at > current.observed_at or current.observed_at > now
                           or baseline.observed_at == current.observed_at and baseline != current):
        reason = 'observation_order'
    if reason is None:
        if min(baseline.remaining_ccu, current.remaining_ccu) <= floor:
            return Gate(False, 'floor_reached')
        if _subtract(baseline.remaining_ccu, current.remaining_ccu) >= max_drop:
            return Gate(False, 'max_drop_reached')
        if current.staleness(now=now, max_age_seconds=max_age_seconds) == 'stale':
            reason = 'meter_stale'
    if reason is not None:
        return Gate(allow_wall_only, reason, 'wall_time_only' if allow_wall_only else 'metered')
    return Gate(True, None)


class BalanceBudget:
    def __init__(self, baseline: Reading | None, *, max_age_seconds, floor, max_drop, allow_wall_only=False):
        _validate_thresholds(max_age_seconds, floor, max_drop, allow_wall_only)
        self._baseline = baseline
        self._policy = dict(max_age_seconds=max_age_seconds, floor=floor, max_drop=max_drop,
                            allow_wall_only=allow_wall_only)
        self._stop = None

    def check(self, current: Reading | None, *, now) -> Gate:
        if self._stop is not None:
            return self._stop
        gate = balance_gate(self._baseline, current, now=now, **self._policy)
        if not gate.allowed:
            self._stop = gate
        return gate
