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
