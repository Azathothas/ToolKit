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


def test_random_histories_match_replay(tmp_path, monkeypatch):
    import json
    import random

    from dot_bridge import dot_limits

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    now = BASE
    scoped = False
    evidence = {}
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(dot_limits, "scope", lambda home: "member" if scoped else None)
    monkeypatch.setattr(dot_limits, "_state", lambda *args, **kwargs: evidence.copy())

    def check(seed, step):
        reference = dot_limits.worker_estimate(tmp_path)
        assert placement.worker_usage(tmp_path) == reference, (seed, step)

    for seed in range(2048):
        rng = random.Random(seed)
        now = BASE
        scoped = seed % 2
        evidence = {}

        def row(at, seq):
            opened = at - rng.choice((0, 1, 12, 40, 60, 3700))
            status = rng.choice(("completed", "completed", "tool_pause", "refused", "started"))
            return dict(
                ts=dot_limits._stamp(at),
                turn_started_at=dot_limits._stamp(opened),
                plane=rng.choice(("worker", "dot_worker", "dot_worker_shared", "room")),
                status=status,
                usage_known=rng.randrange(5) > 0,
                total_tokens=rng.choice((None, 0, 10, 2000)),
                estimated_tokens=rng.randrange(4) == 0,
                response_digest=str(seq),
                error_code=dot_limits.WORKER if status == "refused" else None,
                server_notice=dot_limits.WORKER if rng.randrange(12) == 0 else None,
                probe=rng.randrange(8) == 0,
            )

        # Include timestamp ties and rows on either side of every time cutoff.
        offsets = (-7 * 86400, -86400, -3601, -3600, -3599, -32, -4, -1, 0, 1)
        rows = [row(now + rng.choice(offsets), i) for i in range(72)]
        ledger.ledger_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
        check(seed, "initial")
        with ledger.ledger_path.open("a", encoding="utf8") as peer:
            for i in range(8):
                if scoped and i % 2 == 0:
                    field = rng.choice(
                        ("last_named_reset_at", "last_recovery_first_hit_at", "first_hit_at", "reset_at")
                    )
                    evidence[field] = dot_limits._stamp(now + rng.choice(offsets))
                now += rng.choice((-30, 0, 0, 1, 4, 3599, 3600))
                seq = rng.randrange(72) if i % 3 == 0 else 72 + i
                record = row(now + rng.choice((-1, 0, 1)), seq)
                peer.write(json.dumps(record) + "\n")
                peer.flush()
                check(seed, i)


def test_last_hour_ends_at_the_exact_second_without_an_append(tmp_path, monkeypatch):
    from dot_bridge import dot_limits

    ledger = AnalyticsLedger(tmp_path)
    now = BASE
    monkeypatch.setattr(time, "time", lambda: now)
    end(ledger, 0)
    assert placement.worker_usage(tmp_path)["last_hour_tokens"] == 100
    now += 3600
    assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)


def test_capped_duplicate_survives_the_loss_of_its_first_terminal(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from dot_bridge import codex_limits, dot_limits
    from test_placement_history import row

    ledger = AnalyticsLedger(tmp_path)
    ledger.state_dir.mkdir()
    now = BASE
    monkeypatch.setattr(time, "time", lambda: now)
    reader = placement.Observations()
    member = SimpleNamespace(profile=SimpleNamespace(codex_home=tmp_path))
    # First read covers only the capped tail. A concurrent worker reader then
    # fills the physical prefix, while the first terminal ages out of the hour.
    ledger.ledger_path.write_bytes(
        row(now - 4000, 3, padding=" " * 262144)
        + row(now - 3599, 5, plane="subagent", response_digest="same")
        + row(now - 3550, 7, plane="subagent", response_digest="same")
    )

    for advance, expected in ((0, [5]), (2, [7])):
        now += advance
        cutoff = datetime.fromtimestamp(now - 3600, UTC).isoformat()
        plain = ledger.read_records(since=cutoff, max_bytes=256 * 1024)
        assert reader.read(member, codex_limits, "model", None)[1] == [r["total_tokens"] for r in plain] == expected
        assert placement.worker_usage(tmp_path) == dot_limits.worker_estimate(tmp_path)
