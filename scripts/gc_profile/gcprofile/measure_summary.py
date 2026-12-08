from collections import Counter, defaultdict
from datetime import datetime
import re
from uuid import UUID

from .jsonio import decode_object
from .metadata import safe_alias
from .metering import _UTC, manual_reading


MAX_INPUT_BYTES = 262_144
MAX_TRIALS = 32
_SHA256 = re.compile(r'[0-9a-f]{64}', re.ASCII)
_SHAPES = ('standard', 'highmem')
_OUTCOMES = ('succeeded', 'failed', 'interrupted', 'unavailable')
_REASONS = {
    'failed': ('oracle_mismatch', 'wrong_shape', 'workload_failed', 'evidence_missing', 'cutoff'),
    'interrupted': ('interrupted', 'cutoff'),
    'unavailable': ('ineligible', 'gated', 'provider_unavailable', 'identity_unverified'),
}
_PHASES = ('before', 'after', 'after_30s', 'after_120s')
_TRIAL_FIELDS = frozenset(('schema_version', 'run_id', 'profile', 'evidence', 'adapter_sha256', 'probe_sha256',
                           'rendered_source_sha256', 'requested_shape', 'observed_shape', 'image_sha256',
                           'started_at_utc', 'ended_at_utc', 'outcome', 'reason', 'cleanup', 'balance_samples',
                           'benchmarks'))
_STRATUM = ('profile', 'evidence', 'adapter_sha256', 'probe_sha256', 'requested_shape', 'observed_shape', 'image_sha256')
_SERIES = ('kind', 'workers', 'work_items', 'payload_bytes', 'oracle_sha256', 'instrumentation', 'timer_resolution_ns')


def _invalid():
    return ValueError('Unsupported measurement manifest.')


def _exact_fields(value, fields):
    if type(value) is not dict or value.keys() != fields:
        raise _invalid()


def _version(value):
    if type(value) is not int or value != 1:
        raise _invalid()


def _enum(value, choices):
    if type(value) is not str or value not in choices:
        raise _invalid()


def _hash(value, *, optional=False):
    if optional and value is None:
        return
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise _invalid()


def _integer(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise _invalid()


def _uuid(value):
    if type(value) is not str or len(value) != 36:
        raise _invalid()
    try:
        parsed = UUID(value)
    except ValueError:
        raise _invalid() from None
    if parsed.version != 4 or str(parsed) != value:
        raise _invalid()


def _utc(value):
    if value is None:
        return None
    if type(value) is not str or _UTC.fullmatch(value) is None:
        raise _invalid()
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise _invalid() from None


def _samples(values, start, end):
    if type(values) is not list or len(values) > len(_PHASES):
        raise _invalid()
    seen = {}
    for sample in values:
        _exact_fields(sample, {'phase', 'remaining_ccu', 'observed_at_utc'})
        phase = sample['phase']
        _enum(phase, _PHASES)
        if phase in seen:
            raise _invalid()
        observed = manual_reading(sample['remaining_ccu'], sample['observed_at_utc']).observed_at
        if phase == 'before':
            if start is not None and observed > start:
                raise _invalid()
        elif end is None or observed < end:
            raise _invalid()
        seen[phase] = observed, sample
    ordered = [seen[phase] for phase in _PHASES if phase in seen]
    if any(earlier[0] >= later[0] for earlier, later in zip(ordered, ordered[1:])):
        raise _invalid()
    return [record for _, record in ordered]


def _series(values):
    if type(values) is not list or len(values) > 16:
        raise _invalid()
    seen = {}
    for record in values:
        _exact_fields(record, {*_SERIES, 'wall_ns'})
        _enum(record['kind'], ('compile', 'zlib'))
        _enum(record['instrumentation'], ('baseline', 'perf_stat'))
        _integer(record['workers'], 1, 4)
        _integer(record['work_items'], 1, 1_000_000)
        _integer(record['payload_bytes'], 0, 1 << 32)
        _integer(record['timer_resolution_ns'], 1, 600_000_000_000)
        _hash(record['oracle_sha256'])
        samples = record['wall_ns']
        if type(samples) is not list or len(samples) != 3:
            raise _invalid()
        for sample in samples:
            _integer(sample, 0, 600_000_000_000)
        key = tuple(record[field] for field in ('kind', 'workers', 'instrumentation'))
        if key in seen:
            raise _invalid()
        seen[key] = record
    return [seen[key] for key in sorted(seen)]


def _trial(value):
    _exact_fields(value, _TRIAL_FIELDS)
    _version(value['schema_version'])
    _uuid(value['run_id'])
    if type(value['profile']) is not str:
        raise _invalid()
    safe_alias(value['profile'])
    evidence = value['evidence']
    _enum(evidence, ('fixture', 'manual_attestation'))
    for key in ('adapter_sha256', 'probe_sha256'):
        _hash(value[key])
    for key in ('rendered_source_sha256', 'image_sha256'):
        _hash(value[key], optional=True)
    requested, observed = value['requested_shape'], value['observed_shape']
    _enum(requested, _SHAPES)
    if observed is not None:
        _enum(observed, _SHAPES)
    start, end = _utc(value['started_at_utc']), _utc(value['ended_at_utc'])
    if end is not None and (start is None or end <= start):
        raise _invalid()
    outcome, reason, cleanup = value['outcome'], value['reason'], value['cleanup']
    _enum(outcome, _OUTCOMES)
    complete = 'fixture_confirmed' if evidence == 'fixture' else 'operator_reported'
    _enum(cleanup, (complete, 'unobserved', 'not_allocated'))
    benchmarks = _series(value['benchmarks'])
    if outcome == 'succeeded':
        if reason is not None or observed != requested or end is None or cleanup == 'not_allocated':
            raise _invalid()
    else:
        _enum(reason, _REASONS[outcome])
    if ((outcome == 'unavailable' and cleanup != 'not_allocated')
            or (cleanup == 'not_allocated' and (observed is not None or value['image_sha256'] is not None or benchmarks))
            or (benchmarks and (start is None or observed is None))
            or (cleanup == complete and end is None)):
        raise _invalid()
    return value | {'balance_samples': _samples(value['balance_samples'], start, end), 'benchmarks': benchmarks}


def _withheld(trial, series):
    if trial['outcome'] != 'succeeded':
        return 'trial_not_successful'
    if trial['image_sha256'] is None:
        return 'image_unknown'
    if trial['cleanup'] == 'unobserved':
        return 'cleanup_unobserved'
    if min(series['wall_ns']) <= series['timer_resolution_ns']:
        return 'timer_resolution'
    return None


def _median_text(ordered):
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return str(ordered[middle])
    whole, half = divmod(ordered[middle - 1] + ordered[middle], 2)
    return f'{whole}.5' if half else str(whole)


def _outcomes(trials):
    counts = Counter(trial['outcome'] for trial in trials)
    return {outcome: counts[outcome] for outcome in _OUTCOMES}


def summarize(raw: bytes, *, profile: str | None = None) -> dict:
    document = decode_object(raw, MAX_INPUT_BYTES)
    _exact_fields(document, {'schema_version', 'trials'})
    _version(document['schema_version'])
    records = document['trials']
    if type(records) is not list or not 1 <= len(records) <= MAX_TRIALS:
        raise _invalid()
    by_id = {}
    for record in records:
        trial = _trial(record)
        run_id = trial['run_id']
        if (profile is not None and profile != trial['profile']
                or run_id in by_id and by_id[run_id] != trial):
            raise _invalid()
        by_id[run_id] = trial
    trials = [by_id[key] for key in sorted(by_id)]
    trial_groups = defaultdict(list)
    groups = defaultdict(list)
    withheld = []
    for trial in trials:
        stratum = tuple(trial[field] for field in _STRATUM)
        trial_groups[stratum].append(trial)
        for series in trial['benchmarks']:
            reason = _withheld(trial, series)
            if reason is not None:
                withheld.append({'run_id': trial['run_id'], 'kind': series['kind'], 'workers': series['workers'],
                                 'instrumentation': series['instrumentation'], 'reason': reason})
                continue
            key = stratum + tuple(series[field] for field in _SERIES)
            groups[key].append((trial['run_id'], sorted(series['wall_ns'])[1]))
    summaries = []
    for key in sorted(groups):
        items = groups[key]
        medians = sorted(value for _, value in items)
        summaries.append(dict(zip(_STRATUM + _SERIES, key)) | {
            'reported_trials': len(items), 'run_ids': [run_id for run_id, _ in items],
            'median_ns': _median_text(medians), 'min_ns': str(medians[0]), 'max_ns': str(medians[-1]),
        })
    trial_keys = sorted(trial_groups, key=lambda values: tuple(value or '' for value in values))
    observations = [dict(zip(_STRATUM, key)) | {'outcomes': _outcomes(trial_groups[key])} for key in trial_keys]
    return {'trials': trials, 'outcomes': _outcomes(trials), 'trial_groups': observations,
            'duplicate_trials': len(records) - len(trials), 'benchmark_groups': summaries,
            'withheld_series': withheld, 'independence_verified': False, 'parallel_speedup': None,
            'parallel_speedup_reason': 'worker_overlap_unverified',
            'billing': {'reason': 'identity_and_billing_window_unverified', 'displayed_delta_ccu': None,
                        'attributed_ccu': None, 'settled': None}}
