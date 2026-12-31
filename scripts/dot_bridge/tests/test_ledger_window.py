# SPDX-License-Identifier: 0BSD
"""A read of the last day does not parse the segments that were closed before it."""

import datetime as dt
import json
import os
import time

import pytest

from dot_bridge.analytics import AnalyticsLedger


@pytest.fixture
def ledger(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    entry = ledger.record_turn(profile="default", plane="worker", status="completed", usage={"total_tokens": 1})
    now = time.time()
    for serial, days in enumerate((9, 5, 2), 1):
        path = ledger.state_dir / f"analytics.{serial:012d}.jsonl"
        stamp = dt.datetime.fromtimestamp(now - days * 86400, dt.UTC).isoformat(timespec="microseconds")
        path.write_text(json.dumps(entry | {"ts": stamp, "logical_request_digest": str(days)}) + "\n", encoding="utf-8")
        os.utime(path, (now - days * 86400,) * 2)
    ledger.read_records()  # Older releases left no timestamp bounds. Learn them from the records.
    return ledger


@pytest.mark.parametrize("since, rows, parsed", [("24h", 1, 1), ("3d", 2, 2), ("30d", 4, 4), (None, 4, 4)])
def test_closed_segments_are_not_parsed(ledger, monkeypatch, since, rows, parsed):
    loads, seen = json.loads, []
    monkeypatch.setattr(json, "loads", lambda raw, **options: seen.append(raw) or loads(raw, **options))
    scope = {}
    assert len(ledger.read_records(since=since, scope=scope)) == rows
    assert len(seen) == parsed
    assert scope["segments"] == 4 and "read_error" not in scope


def test_a_byte_budget_still_counts_all_segments(ledger):
    scope = {}
    ledger.read_records(since="24h", max_bytes=1, scope=scope)
    assert scope["truncated_bytes"]


def test_a_clock_that_was_set_back_a_little_hides_nothing(ledger):
    path = ledger.ledger_path
    stamp = time.time() - 86400 - 1800
    os.utime(path, (stamp, stamp))
    assert len(ledger.read_records(since="24h")) == 1


def test_restored_timestamps_and_damaged_lines(ledger):
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    old = path.stat().st_mtime
    path.write_bytes(ledger.ledger_path.read_bytes() + b"{broken\n")
    os.utime(path, (old, old))
    os.utime(ledger.ledger_path, (old, old))
    for _ in range(2):
        scope = {}
        rows = ledger.read_records(since="24h", scope=scope)
        assert rows and scope["duplicate_terminals"] == 1 and scope["malformed"] == 1
    scope = {}
    ledger.read_records(since="2100-01-01", scope=scope)
    assert scope["malformed"] == 1


@pytest.mark.parametrize("file_id_available", [True, False])
def test_same_length_edit_with_restored_mtime(ledger, monkeypatch, file_id_available):
    if not file_id_available:
        from types import SimpleNamespace

        original = os.fstat

        def without_file_id(fd):
            stat = original(fd)
            return SimpleNamespace(
                st_dev=stat.st_dev, st_ino=0, st_size=stat.st_size, st_ctime_ns=0, st_mtime_ns=stat.st_mtime_ns
            )

        monkeypatch.setattr(os, "fstat", without_file_id)
        ledger.read_records(since="24h")
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    stamp = path.stat()
    row = json.loads(path.read_text(encoding="utf-8"))
    row["ts"] = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)).isoformat(timespec="microseconds")
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert path.stat().st_size == stamp.st_size
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert len(ledger.read_records(since="24h")) == 2


@pytest.mark.parametrize("delay", [0, 86400])
def test_edit_in_one_clock_tick_is_visible_even_on_a_later_read(tmp_path, monkeypatch, delay):
    from dot_bridge import analytics

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    old = b'{"ts":"2025-01-01","total_tokens":10}\n'
    path.write_bytes(old * 3)
    stamp = path.stat()
    tick = time.time_ns()
    metadata = analytics.ledger_metadata
    monkeypatch.setattr(analytics, "ledger_metadata", lambda f: (*metadata(f)[:4], tick))
    monkeypatch.setattr(time, "time_ns", lambda: tick)
    ledger.read_records()
    assert not ledger.read_records(since="2025-02-01")
    path.write_bytes(old + old.replace(b"01-01", b"03-01") + old)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    monkeypatch.setattr(time, "time_ns", lambda: tick + delay * 10**9)
    assert [r["total_tokens"] for r in ledger.read_records(since="2025-02-01")] == [10]


def test_an_old_bound_without_content_evidence_is_rebuilt(ledger):
    from dot_bridge import analytics

    path = ledger.state_dir / "analytics.000000000001.jsonl"
    with path.open("rb") as handle:
        device, inode, size, modified, changed = analytics.ledger_metadata(handle)
    path.with_suffix(".window").write_text(f"{device} {inode} {changed} {modified} {size}|0|0")
    assert len(ledger.read_records(since="30d")) == 4


def test_verified_bound_survives_a_read_only_cache(tmp_path, monkeypatch):
    from dot_bridge import analytics

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    path.write_bytes(b'{"ts":"2025-01-01"}\ninvalid\n')
    tick = time.time_ns()
    monkeypatch.setattr(time, "time_ns", lambda: tick)
    ledger.read_records()
    monkeypatch.setattr(time, "time_ns", lambda: tick + 86400 * 10**9)

    def denied(*args, **kwargs):
        raise PermissionError()

    with monkeypatch.context() as patch:
        patch.setattr(analytics, "atomic_write_text", denied)
        scope = {}
        assert not ledger.read_records(since="2025-02-01", scope=scope)
        assert scope["malformed"] == 1

    assert not ledger.read_records(since="2025-02-01")
    monkeypatch.setattr(analytics, "segment_digest", lambda _: pytest.fail("read a stable segment again"))
    monkeypatch.setattr(json, "loads", lambda _: pytest.fail("parsed a stable segment again"))
    assert not ledger.read_records(since="2025-02-01")


def test_damaged_cutoff_cannot_hide_a_retained_record(tmp_path):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    path.write_bytes(b'{"ts":"2025-03-01","total_tokens":10}\n')
    assert len(ledger.read_records()) == 1
    bounds = path.with_suffix(".window")
    saved = bounds.read_bytes()
    # A single changed digit still describes a valid timestamp a year earlier.
    newest = b"1740787200.0"
    assert newest in saved
    bounds.write_bytes(saved.replace(newest, b"1700787200.0"))
    assert [r["total_tokens"] for r in ledger.read_records(since="2025-02-01")] == [10]


def test_unchanged_full_reports_do_not_republish_segment_bounds(ledger, monkeypatch):
    from dot_bridge import analytics

    # Let the proof for the most recent filesystem tick settle before counting writes.
    clock = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: clock)
    expected = ledger.read_records()
    writes = []
    monkeypatch.setattr(analytics, "atomic_write_text", lambda path, *a, **kw: writes.append(path))
    assert ledger.read_records() == expected
    assert not writes


def test_gateway_threads_acquire_the_ledger_file_lock_once_per_turn(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge.analytics import FileLock

    ledger = AnalyticsLedger(tmp_path)
    participants = 16
    ready = threading.Barrier(participants)
    attempts = []
    acquire = FileLock._acquire

    def counted(lock):
        if lock.lock_file == str(ledger.lock_path):
            attempts.append(1)
        return acquire(lock)

    monkeypatch.setattr(FileLock, "_acquire", counted)

    def turn(n):
        ready.wait(timeout=10)
        return ledger.record_turn(profile="default", plane="room", status="completed", response_id=f"turn-{n}")

    with ThreadPoolExecutor(participants) as pool:
        entries = list(pool.map(turn, range(participants)))
    assert len(ledger.read_records()) == len(entries) == participants
    assert 0 < len(attempts) <= participants


def test_serial_room_turns_reuse_one_file_lock(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from dot_bridge import analytics

    factory = Mock(wraps=analytics.FileLock)
    monkeypatch.setattr(analytics, "FileLock", factory)
    ledger = AnalyticsLedger(tmp_path)
    for turn in range(3):
        for status in ("started", "completed"):
            ledger.record_turn(profile="default", plane="room", status=status, response_id=f"turn-{turn}")
    assert factory.call_count == 1
    assert len(ledger.ledger_path.read_bytes().splitlines()) == 6


def test_existing_ledger_needs_one_path_stat_per_append(tmp_path, monkeypatch):
    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(profile="default", plane="room", status="started")
    stat = os.stat
    calls = []

    def counted(path, *args, **kwargs):
        if path == ledger.ledger_path or path == str(ledger.ledger_path):
            calls.append(path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", counted)
    ledger.record_turn(profile="default", plane="room", status="completed")
    assert len(calls) <= 1


def test_failed_unlock_does_not_turn_the_next_append_into_a_nested_hold(tmp_path, monkeypatch):
    import errno
    from dot_bridge.analytics import FileLock

    ledger = AnalyticsLedger(tmp_path)
    release = FileLock.release
    interrupted = False

    def fail_first_release(lock, *args, **kwargs):
        nonlocal interrupted
        if lock.is_locked and not interrupted:
            interrupted = True
            raise OSError(errno.EIO, "unlock failed")
        return release(lock, *args, **kwargs)

    monkeypatch.setattr(FileLock, "release", fail_first_release)
    with pytest.raises(OSError, match="unlock failed"):
        ledger.record_turn(profile="default", plane="room", status="started")
    ledger.record_turn(profile="default", plane="room", status="completed")
    with FileLock(ledger.lock_path).acquire(timeout=0):
        assert len(ledger.ledger_path.read_bytes().splitlines()) == 2
