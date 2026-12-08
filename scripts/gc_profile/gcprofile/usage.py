"""Bounded local CCU observations for one profile.

The ledger is append-only: one ASCII JSON line per manual observation in
`profiles/<alias>/data/usage.ndjson`. It stores only the displayed balance and
the UTC observation time. It is not a provider reading: the CLI records what
the operator saw, never claims settlement, and never attributes a use.

The file is capped at 64 KiB, about nine hundred observations, and every line is
validated on read. A malformed line refuses the whole ledger rather than being
skipped, because a silently dropped observation would change the reported
balance.
"""

from contextlib import ExitStack
from datetime import datetime, timezone
import json

from . import metering, winlayout
from .jsonio import decode_object
from .winstate import StateIsolationError


MAX_LEDGER_BYTES = 65_536
MAX_LINE_BYTES = 256
LEDGER = 'usage.ndjson'
_KEYS = {'v', 'remaining', 'observed'}
_SOURCE = 'manual_colab_settings'


class UsageFailure(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _line(reading):
    document = {'v': 1, 'remaining': format(reading.remaining_ccu, 'f'),
                'observed': reading.observed_at.isoformat().replace('+00:00', 'Z')}
    raw = (json.dumps(document, ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
    if len(raw) > MAX_LINE_BYTES:
        raise UsageFailure('usage_invalid', 'The observation is too long to record.')
    return raw


def _readings(raw):
    readings = []
    for number, line in enumerate(raw.split(b'\n'), 1):
        if not line:
            continue
        try:
            document = decode_object(line, MAX_LINE_BYTES)
            if document.keys() != _KEYS or type(document['v']) is not int or document['v'] != 1:
                raise ValueError
            reading = metering.manual_reading(document['remaining'], document['observed'])
        except ValueError:
            raise UsageFailure('usage_ledger_invalid',
                               f'Observation {number} in the local ledger is not valid.') from None
        if readings and reading.observed_at < readings[-1].observed_at:
            raise UsageFailure('usage_ledger_invalid',
                               'The local ledger is not in observation order.')
        readings.append(reading)
    return readings


def read(root, profile):
    try:
        with winlayout.profile_tree(root, profile, create=False) as layout, \
                ExitStack() as stack:
            try:
                raw = stack.enter_context(layout.open_file('data', LEDGER, limit=MAX_LEDGER_BYTES))
            except StateIsolationError as refusal:
                if refusal.reason == 'profile_file_missing':
                    return []
                raise UsageFailure('usage_state_unavailable',
                                   f'The local usage ledger could not be read: {refusal.reason}.') from None
    except StateIsolationError as refusal:
        raise UsageFailure('usage_state_unavailable',
                           f'The profile tree could not be read: {refusal.reason}.') from None
    return _readings(raw)


def record(root, profile, remaining, observed_at):
    reading = metering.manual_reading(remaining, observed_at)
    readings = read(root, profile)
    if readings and readings[-1].remaining_ccu == reading.remaining_ccu \
            and readings[-1].observed_at == reading.observed_at:
        return {'changed': False, 'observations': len(readings),
                'remaining_ccu': format(reading.remaining_ccu, 'f'),
                'observed_at': reading.observed_at.isoformat().replace('+00:00', 'Z')}
    if readings and reading.observed_at < readings[-1].observed_at:
        raise UsageFailure('usage_time_order',
                           'The observation is older than the last recorded observation.')
    try:
        with winlayout.profile_tree(root, profile, create=False) as layout:
            layout.append_file('data', LEDGER, _line(reading), limit=MAX_LEDGER_BYTES)
    except StateIsolationError as refusal:
        if refusal.reason == 'profile_file_too_large':
            raise UsageFailure('usage_ledger_full',
                               'The local usage ledger is full. Remove it to start a new series.') from None
        raise UsageFailure('usage_state_unavailable',
                           f'The observation could not be recorded: {refusal.reason}.') from None
    return {'changed': True, 'observations': len(readings) + 1,
            'remaining_ccu': format(reading.remaining_ccu, 'f'),
            'observed_at': reading.observed_at.isoformat().replace('+00:00', 'Z')}


def show(root, profile, *, now=None):
    readings = read(root, profile)
    if now is None:
        now = datetime.now(timezone.utc)
    if not readings:
        return {'remaining_ccu': None, 'observed_at': None, 'source': None, 'display_precision': None,
                'staleness': None, 'identity_status': None, 'observations': 0,
                'previous': None, 'delta': None, 'reason': 'no_local_observation',
                'active_assignments': None, 'rate_ccu_per_hour': None, 'tier': None,
                'unavailable': {'reason': 'consumer_auth_unverified',
                                'fields': ['active_assignments', 'rate_ccu_per_hour', 'tier']}}
    latest = readings[-1]
    previous = readings[-2] if len(readings) > 1 else None
    result = latest.public(now=now) | {
        'observations': len(readings),
        'previous': None if previous is None else previous.public(now=now),
        'delta': None if previous is None else metering.compare_displayed(
            previous, latest, comparable_window=True).public(),
        'reason': None,
        'active_assignments': None, 'rate_ccu_per_hour': None, 'tier': None,
        'unavailable': {'reason': 'consumer_auth_unverified',
                        'fields': ['active_assignments', 'rate_ccu_per_hour', 'tier']},
    }
    return result
