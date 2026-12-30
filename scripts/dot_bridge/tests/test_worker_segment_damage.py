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
