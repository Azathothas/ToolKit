# SPDX-License-Identifier: 0BSD
"""Keep each published worker estimate consistent across calls."""

from datetime import datetime
import time

from dot_bridge import dot_limits, placement
from dot_bridge.analytics import AnalyticsLedger
from test_placement_history import row


def test_read_crossing_hour_boundary_uses_one_instant(tmp_path, monkeypatch):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    at = 2_000_000_000
    ledger.ledger_path.write_bytes(row(at, 100))
    now = at + 3599
    monkeypatch.setattr(time, "time", lambda: now)
    assert placement.worker_usage(tmp_path)["last_hour_tokens"] == 100
    original = placement.Observations._read

    def advance_after_read(*args, **kwargs):
        nonlocal now
        result = original(*args, **kwargs)
        now += 1
        return result

    monkeypatch.setattr(placement.Observations, "_read", advance_after_read)
    usage = placement.worker_usage(tmp_path)
    reported = datetime.fromisoformat(usage["estimated_at"]).timestamp()
    now = reported
    assert usage == dot_limits.worker_estimate(tmp_path)
