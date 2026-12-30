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


def test_interrupted_fold_does_not_publish_a_partial_estimate(tmp_path, monkeypatch):
    import pytest
    from dot_bridge.placement_history import WorkerCounter

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger.ledger_path.write_bytes(row(now - 5, 10))
    assert placement.worker_usage(tmp_path)["tokens"] == 10
    with ledger.ledger_path.open("ab") as stream:
        stream.write(row(now - 4, 11) + row(now - 3, 12))
    add = WorkerCounter.add

    def fail_after_one(*args):
        add(*args)
        raise MemoryError("interrupted fold")

    with monkeypatch.context() as patch:
        patch.setattr(WorkerCounter, "add", fail_after_one)
        with pytest.raises(MemoryError):
            placement.worker_usage(tmp_path)
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)


def test_published_refusal_samples_survive_the_next_read(tmp_path, monkeypatch):
    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    ledger.ledger_path.write_bytes(row(now - 5, 10))
    published = placement.worker_usage(tmp_path)
    with ledger.ledger_path.open("ab") as stream:
        stream.write(row(now - 2, 0, status="refused", error_code=dot_limits.WORKER))
    # A logged-in reader can see an ordinary refusal without a new scoped marker.
    monkeypatch.setattr(dot_limits, "scope", lambda home: "member")
    assert placement.worker_usage(tmp_path)["tokens_at_refusals"] == [10]
    assert published["tokens_at_refusals"] == []
