from datetime import datetime
import re

from .jsonio import decode_object
from .measure_summary import _enum, _exact_fields, _integer, _invalid, _version


MAX_WORKLOAD_BYTES = 96 * 1024
_MAX_CLOCK_NS = (1 << 63) - 1
_MAX_ELAPSED_NS = 600_000_000_000
_ITEMS = 4096
_FIXTURE = 'fd548aa7839b4a2c47849a7432dca9c0832fc3c455c538f507dee2b901fc8cea'
_ORACLES = {
    'compile': (83, '5476dba1f4bd59f1444ca1fd0770c1db808311b772f7685b3ff60ad7956418a8'),
    'zlib': (10848, 'c8925733b571e07901814ef5a75d1a24718441dfbb7d04d83b4b8ae55dab4300'),
}
_UTC = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?\+00:00')
_TEXT = re.compile(r'[ -~]{1,128}')
_ROOT = {'schema_version', 'ok', 'reason', 'settings', 'series', 'scratch', 'clock', 'environment',
         'fixture_sha256', 'parallel_speedup', 'finished_at_utc'}
_CLOCK = {'implementation', 'resolution_ns', 'process_cpu_implementation', 'process_cpu_resolution_ns'}
_ENVIRONMENT = {'platform', 'architecture', 'python_version', 'zlib_version'}
_SERIES = {'kind', 'workers', 'work_items', 'payload_bytes', 'oracle_sha256', 'warmup', 'repeats'}
_REPEAT = {'status', 'wall_ns', 'overlap_ns', 'coordinated_start_ns', 'process_cpu_ns', 'processes',
           'pool_startup_ns', 'pool_teardown_ns'}
_PROCESS = {'index', 'pid', 'ready_ns', 'start_ns', 'end_ns', 'cpu_ns', 'items', 'oracle_sha256'}


def _text(value):
    if type(value) is not str or _TEXT.fullmatch(value) is None:
        raise _invalid()


def _clock(clock):
    _exact_fields(clock, _CLOCK)
    for field in ('implementation', 'process_cpu_implementation'):
        _text(clock[field])
    for field in ('resolution_ns', 'process_cpu_resolution_ns'):
        _integer(clock[field], 1, _MAX_ELAPSED_NS)
    return clock['resolution_ns']


def _scratch(scratch):
    _exact_fields(scratch, {'bytes', 'sha256', 'write_flush_fsync_ns', 'read_verify_ns'})
    length, oracle = _ORACLES['zlib']
    _integer(scratch['bytes'], length, length)
    _enum(scratch['sha256'], (oracle,))
    for field in ('write_flush_fsync_ns', 'read_verify_ns'):
        _integer(scratch[field], 0, _MAX_ELAPSED_NS)


def _repeat(sample, workers, oracle, resolution):
    _exact_fields(sample, _REPEAT)
    coordinated = sample['coordinated_start_ns']
    _integer(coordinated, 0, _MAX_CLOCK_NS)
    _integer(sample['pool_startup_ns'], 0, _MAX_ELAPSED_NS)
    _integer(sample['pool_teardown_ns'], 0, _MAX_ELAPSED_NS)
    _integer(sample['wall_ns'], 1, _MAX_ELAPSED_NS)
    _integer(sample['process_cpu_ns'], 0, _MAX_ELAPSED_NS * workers)
    before_workers = max(0, coordinated - sample['pool_startup_ns'])
    rows = sample['processes']
    if type(rows) is not list or len(rows) != workers:
        raise _invalid()
    pids, starts, ends, cpu = set(), [], [], 0
    items, extra = divmod(_ITEMS, workers)
    for index, row in enumerate(rows):
        _exact_fields(row, _PROCESS)
        _integer(row['index'], index, index)
        _integer(row['pid'], 1, (1 << 32) - 1)
        if row['pid'] in pids:
            raise _invalid()
        pids.add(row['pid'])
        expected_items = items + (index < extra)
        _integer(row['items'], expected_items, expected_items)
        _enum(row['oracle_sha256'], (oracle,))
        _integer(row['ready_ns'], before_workers, coordinated)
        _integer(row['start_ns'], coordinated, _MAX_CLOCK_NS)
        _integer(row['end_ns'], row['start_ns'] + 1, _MAX_CLOCK_NS)
        _integer(row['cpu_ns'], 0, _MAX_ELAPSED_NS)
        starts.append(row['start_ns'])
        ends.append(row['end_ns'])
        cpu += row['cpu_ns']
    wall = max(ends) - coordinated
    if sample['wall_ns'] != wall or sample['process_cpu_ns'] != cpu:
        raise _invalid()
    overlap = max(0, min(ends) - max(starts)) if workers > 1 else None
    if overlap is None:
        if sample['overlap_ns'] is not None:
            raise _invalid()
    else:
        _integer(sample['overlap_ns'], overlap, overlap)
    if wall <= resolution or any(end - start <= resolution for start, end in zip(starts, ends, strict=True)):
        status = 'below_timer_resolution'
    elif overlap is not None and overlap <= resolution:
        status = 'overlap_not_observed'
    else:
        status = 'verified'
    _enum(sample['status'], (status,))
    return wall, status


def _benchmarks(series, settings, resolution):
    keys = [(kind, workers) for kind in _ORACLES for workers in settings]
    if type(series) is not list or len(series) != len(keys):
        raise _invalid()
    benchmarks, withheld = [], []
    for (kind, workers), item in zip(keys, series, strict=True):
        _exact_fields(item, _SERIES)
        _enum(item['kind'], (kind,))
        _integer(item['workers'], workers, workers)
        bytes_per_item, oracle = _ORACLES[kind]
        payload_bytes = bytes_per_item * _ITEMS
        _integer(item['work_items'], _ITEMS, _ITEMS)
        _integer(item['payload_bytes'], payload_bytes, payload_bytes)
        _enum(item['oracle_sha256'], (oracle,))
        _repeat(item['warmup'], workers, oracle, resolution)
        repeats = item['repeats']
        if type(repeats) is not list or len(repeats) != 3:
            raise _invalid()
        results = [_repeat(repeat, workers, oracle, resolution) for repeat in repeats]
        statuses = {status for _, status in results}
        if 'below_timer_resolution' in statuses:
            withheld.append({'kind': kind, 'workers': workers, 'reason': 'below_timer_resolution'})
        elif 'overlap_not_observed' in statuses:
            withheld.append({'kind': kind, 'workers': workers, 'reason': 'overlap_not_observed'})
        else:
            benchmarks.append({'kind': kind, 'workers': workers, 'work_items': _ITEMS,
                               'payload_bytes': payload_bytes, 'oracle_sha256': oracle, 'instrumentation': 'baseline',
                               'timer_resolution_ns': resolution, 'wall_ns': [wall for wall, _ in results]})
    return benchmarks, withheld


def project(raw: bytes) -> dict:
    source = decode_object(raw, MAX_WORKLOAD_BYTES)
    _exact_fields(source, _ROOT)
    _version(source['schema_version'])
    if source['ok'] is not True or source['reason'] is not None or source['parallel_speedup'] is not None:
        raise _invalid()
    _enum(source['fixture_sha256'], (_FIXTURE,))
    end = source['finished_at_utc']
    if type(end) is not str or _UTC.fullmatch(end) is None:
        raise _invalid()
    datetime.fromisoformat(end)
    settings = source['settings']
    if type(settings) is not list or not 1 <= len(settings) <= 2:
        raise _invalid()
    _integer(settings[0], 1, 1)
    if len(settings) == 2:
        _integer(settings[1], 2, 4)
    environment = source['environment']
    _exact_fields(environment, _ENVIRONMENT)
    for item in environment.values():
        _text(item)
    _scratch(source['scratch'])
    benchmarks, withheld = _benchmarks(source['series'], settings, _clock(source['clock']))
    return {'schema_version': 1, 'source': 'fixed_workload_report_v1', 'provenance_verified': False,
            'benchmarks': benchmarks, 'withheld_series': withheld, 'parallel_speedup': None}
