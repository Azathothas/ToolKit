# SPDX-License-Identifier: 0BSD
"""Overlapping completions must not revisit the retained worker history."""

import time

from dot_bridge import placement
from dot_bridge.placement_history import History

from bench_worker_usage import BASE, end, history
from dot_bridge.analytics import AnalyticsLedger


def test_eight_overlapping_workers_have_a_bounded_replay(tmp_path, monkeypatch):
    ledger = AnalyticsLedger(tmp_path)
    history(ledger, 2500)
    now = BASE
    monkeypatch.setattr(time, "time", lambda: now)
    placement.worker_usage(tmp_path)
    timeline = History.timeline
    visited = 0

    def count(self, *args, **kwargs):
        nonlocal visited
        for item in timeline(self, *args, **kwargs):
            visited += 1
            yield item

    monkeypatch.setattr(History, "timeline", count)
    for i in range(200):
        now = BASE + 5 * (i + 1)
        end(ledger, i)
    assert placement.worker_usage(tmp_path)["requests"] == 2700
    assert visited <= 200 * 64
