# SPDX-License-Identifier: 0BSD
"""Check indexed counts against replay when retained segments change."""

import time

from dot_bridge import dot_limits, placement
from dot_bridge.analytics import AnalyticsLedger
from test_placement_history import row


def test_growing_retained_segment_with_a_repaired_prefix(tmp_path, monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    first, boundary, new = row(now - 3, 10), row(now - 2, 20), row(now - 1, 40)
    path.write_bytes(first + boundary)
    assert placement.worker_usage(tmp_path)["tokens"] == 30
    path.write_bytes(row(now - 3, 11) + boundary + new)
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)


def test_complete_object_at_eof_matches_replay_through_repair(tmp_path, monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    for path in (ledger.ledger_path, ledger.state_dir / "analytics.000000000001.jsonl"):
        complete = row(now - 10, 20).rstrip(b"\n")
        path.write_bytes(complete)
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        with path.open("ab") as stream:
            stream.write(b"broken\n" + row(now - 5, 10))
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        path.write_bytes(complete)
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        with path.open("ab") as stream:
            stream.write(b"\n" + row(now - 5, 10))
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
        path.unlink()


def test_segment_repaired_during_a_cold_scan_matches_a_complete_snapshot(tmp_path, monkeypatch):
    from dot_bridge.placement_history import LedgerIndex

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    path = ledger.state_dir / "analytics.000000000001.jsonl"
    boundary = row(now - 2, 20)
    path.write_bytes(row(now - 3, 10) + boundary)
    manifest = LedgerIndex._manifest
    repaired = False

    def change_after_listing(index):
        nonlocal repaired
        files = manifest(index)
        if not repaired:
            repaired = True
            path.write_bytes(row(now - 3, 11) + boundary + row(now - 1, 40))
        return files

    monkeypatch.setattr(LedgerIndex, "_manifest", change_after_listing)
    # The complete snapshots have 30 and 71 tokens. Neither has 31.
    assert dot_limits.repeated_estimate(tmp_path)["tokens"] in (30, 71)
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)


def test_report_cutoff_preserves_repaired_refusal_samples(tmp_path, monkeypatch):
    import os
    from datetime import UTC, datetime
    from types import SimpleNamespace

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    segment = ledger.state_dir / "analytics.000000000001.jsonl"
    old = now - 9 * 86400
    hit = row(old + 1, 0, status="refused", error_code=dot_limits.WORKER)
    segment.write_bytes(row(old, 20) + hit)
    ledger.ledger_path.write_bytes(row(now - 5, 8))
    ledger.read_records()
    since = datetime.fromtimestamp(now - 86400, UTC).isoformat()
    assert [r["total_tokens"] for r in ledger.read_records(since=since)] == [8]

    # Some filesystems cannot identify the retained file. Its last row can
    # survive an in-place correction along with its size and write time.
    stamp = segment.stat()
    fstat = os.fstat

    def without_identity(fd):
        info = fstat(fd)
        if (info.st_dev, info.st_ino) == (stamp.st_dev, stamp.st_ino):
            return SimpleNamespace(
                st_dev=info.st_dev, st_ino=0, st_size=info.st_size, st_mtime_ns=info.st_mtime_ns, st_ctime_ns=0
            )
        return info

    monkeypatch.setattr(os, "fstat", without_identity)
    assert placement.worker_usage(tmp_path)["tokens_at_refusals"] == [20]
    segment.write_bytes(row(old, 30) + hit)
    os.utime(segment, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert [r["total_tokens"] for r in ledger.read_records(since=since)] == [8]
    usage = placement.worker_usage(tmp_path)
    assert usage["tokens_at_refusals"] == [30]
    assert usage == dot_limits.snapshot(tmp_path)["worker_usage"] == dot_limits.worker_estimate(tmp_path)
