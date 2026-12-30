# SPDX-License-Identifier: 0BSD
"""A warm estimate checks the directory without sorting every segment again."""

import time

from bench_worker_usage import BASE, end, history
from dot_bridge import placement
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge import dot_limits
from test_placement_history import row


def test_stable_segments_share_one_order_across_refreshes(tmp_path, monkeypatch):
    now = BASE
    monkeypatch.setattr(time, "time", lambda: now)
    ledger = AnalyticsLedger(tmp_path)
    history(ledger, 80)
    paths = AnalyticsLedger._paths
    walks = []

    def ordered(self):
        walks.append(1)
        return paths(self)

    monkeypatch.setattr(AnalyticsLedger, "_paths", ordered)
    placement.worker_usage(tmp_path)
    walks.clear()
    for i in range(8):
        now += 5
        end(ledger, i)
    assert placement.worker_usage(tmp_path)["requests"] == 88
    assert not walks

    # A deferred append can reorder other files when it is rewritten.
    pending = ledger.state_dir / ("analytics.pending-1-" + "0" * 24 + ".jsonl")
    pending.write_bytes(row(now, 123))
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
    pending.unlink()
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
