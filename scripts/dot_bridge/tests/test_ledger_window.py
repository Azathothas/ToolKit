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
