# SPDX-License-Identifier: 0BSD
"""The end of a turn must not cost more because the retained ledger is long.

The limits count parsed rows and traced memory, not seconds, so a slow computer gives the same result.
"""

import json
import sqlite3
import threading
import time
import tracemalloc

import pytest

from dot_bridge import dot_limits, events, placement
from dot_bridge.analytics import AnalyticsLedger

ROWS = 4000
TURNS = 12


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(dot_limits, "BACKGROUND_BYTES", float("inf"))
    ledger = AnalyticsLedger(tmp_path)
    entry = ledger.record_turn(
        profile="default", plane="worker", status="completed", response_id="old", usage={"total_tokens": 1000}
    )
    now = time.time()
    with ledger.ledger_path.open("w", encoding="utf-8", newline="\n") as out:
        for n in range(ROWS):
            stamp = dot_limits._stamp(now - 7200 + n)
            out.write(json.dumps(entry | {"ts": stamp, "logical_request_digest": f"{n:064}", "old": True}) + "\n")
    return ledger


@pytest.fixture
def parsed(monkeypatch):
    """The number of old rows that were parsed again."""
    loads, seen = json.loads, []

    def count(raw, *args, **kwargs):
        if ('"old": true' if isinstance(raw, str) else b'"old": true') in raw:
            seen.append(1)
        return loads(raw, *args, **kwargs)

    monkeypatch.setattr(json, "loads", count)
    return seen


@pytest.fixture
def clock(monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)


def end(ledger, n, tokens=1000, **fields):
    ledger.record_turn(
        profile="default",
        plane="worker",
        status="completed",
        response_id=f"turn{n}",
        usage={"total_tokens": tokens},
        **fields,
    )


def together(count, work):
    start = threading.Barrier(count)

    def run(n):
        start.wait()
        work(n)

    threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
    [t.start() for t in threads]
    [t.join() for t in threads]


def test_turns_of_a_gateway_read_the_retained_ledger_once(ledger, parsed, monkeypatch):
    size = ledger.ledger_path.stat().st_size
    tracemalloc.start()
    try:
        together(TURNS, lambda n: end(ledger, n, quota_log=lambda row: None))
        for n in range(TURNS):
            end(ledger, TURNS + n, quota_log=lambda row: None)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(parsed) <= ROWS
    assert peak < size
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    fresh, kept = dot_limits.worker_estimate(ledger.codex_home), dot_limits.repeated_estimate(ledger.codex_home)
    assert fresh["requests"] == ROWS + 2 * TURNS
    assert kept == fresh


def test_a_process_without_a_log_reads_the_ledger_twice_at_most(ledger, parsed):
    for n in range(TURNS):
        end(ledger, n)
    assert len(parsed) <= 2 * ROWS


def test_one_estimate_runs_and_one_waits(ledger, monkeypatch):
    running, most, reads = [], [], []
    release = threading.Event()
    estimate = dot_limits.worker_estimate

    def slow(home):
        running.append(1)
        most.append(len(running))
        # A writer that finds the ledger locked puts its row into a file of its own.
        reads.append(sum(path.read_bytes().count(b"\n") for path in ledger._paths()[1]))
        release.wait(20)
        running.pop()
        return estimate(home)

    monkeypatch.setattr(dot_limits, "repeated_estimate", slow)
    calls = []
    threads = [
        threading.Thread(target=end, args=(ledger, n, 100_000_000), kwargs=dict(quota_log=calls.append))
        for n in range(TURNS)
    ]
    [t.start() for t in threads]
    limit = time.monotonic() + 20
    # All others have written their row and gone on, although no estimate has ended.
    while sum(t.is_alive() for t in threads) > 2 and time.monotonic() < limit:
        time.sleep(0.01)
    assert sum(t.is_alive() for t in threads) == 2
    release.set()
    [t.join() for t in threads]
    assert max(most) == 1 and len(reads) == 2
    # The one that waited saw every turn, so no level is lost.
    assert reads[-1] == ROWS + TURNS
    assert [row["estimated_threshold"] for row in calls] == [80, 95]
    assert [row["kind"] for row in events.read(ledger.codex_home, None)] == ["quota.estimate80", "quota.estimate95"]


def background():
    return [t for t in threading.enumerate() if t.name == "quota-estimate"]


def test_no_turn_waits_for_the_first_read_and_no_level_is_lost(ledger, parsed, monkeypatch):
    monkeypatch.setattr(dot_limits, "BACKGROUND_BYTES", 2**20)
    read, release, calls = placement.worker_usage, threading.Event(), []

    def held(home):
        assert release.wait(20)
        return read(home)

    monkeypatch.setattr(placement, "worker_usage", held)
    # Each of these would hang if it waited for the read.
    for n in range(TURNS):
        end(ledger, n, 40_000_000, quota_log=calls.append)
    assert not calls and 1 <= len(background()) <= 2
    release.set()
    [t.join(20) for t in background()]
    assert not background()
    assert [row["estimated_threshold"] for row in calls] == [80, 95]
    assert len(parsed) <= ROWS
    # Now the index is there, and the warning comes with its turn again.
    monkeypatch.setattr(threading, "Thread", None)
    end(ledger, TURNS, quota_log=calls.append)


def test_no_turn_waits_while_the_first_read_is_sorted(ledger, monkeypatch):
    """All lines are read then, but the estimate still takes seconds."""
    from dot_bridge import placement_history

    monkeypatch.setattr(dot_limits, "BACKGROUND_BYTES", 2**20)
    resolve, sorting, release, calls = placement_history.History.resolve, threading.Event(), threading.Event(), []

    def held(self, *args):
        sorting.set()
        assert release.wait(20)
        return resolve(self, *args)

    monkeypatch.setattr(placement_history.History, "resolve", held)
    end(ledger, 0, quota_log=calls.append)
    assert sorting.wait(20) and not placement.unread_usage(ledger.codex_home)
    turn = threading.Thread(target=end, args=(ledger, 1, 480_000_000), kwargs=dict(quota_log=calls.append))
    turn.start()
    turn.join(5)
    waited = turn.is_alive()
    release.set()
    turn.join(20)
    [t.join(20) for t in background()]
    assert not waited and [row["estimated_threshold"] for row in calls] == [80, 95]


def test_a_process_ends_without_waiting_and_the_next_one_warns(ledger, tmp_path):
    import os
    import subprocess
    import sys

    code = """
import sys, threading, time
from pathlib import Path
from dot_bridge import dot_limits, placement
from dot_bridge.analytics import AnalyticsLedger
dot_limits.BACKGROUND_BYTES = 0
if sys.argv[2] == "hang":
    placement.worker_usage = lambda home: time.sleep(60)
AnalyticsLedger(Path(sys.argv[1])).record_turn(
    profile="default", plane="worker", status="completed", response_id=sys.argv[2],
    usage={"total_tokens": 240_000_000}, quota_log=lambda row: print(row["estimated_threshold"], flush=True))
if sys.argv[2] != "hang":
    [t.join() for t in threading.enumerate() if t.name == "quota-estimate"]
"""
    env = dict(os.environ, TMPDIR=str(tmp_path / "t"), TEMP=str(tmp_path / "t"), TMP=str(tmp_path / "t"))
    (tmp_path / "t").mkdir()

    def run(name):
        return subprocess.run(
            [sys.executable, "-P", "-c", code, str(ledger.codex_home), name],
            env=env, capture_output=True, text=True, timeout=30,
        )  # fmt: skip

    first, second = run("hang"), run("next")
    assert (first.returncode, first.stdout, first.stderr) == (0, "", "")
    assert (second.returncode, second.stdout.split(), second.stderr) == (0, ["80", "95"], "")
    assert not list((tmp_path / "t").iterdir())


def test_a_new_segment_during_the_first_read_does_not_begin_it_again(ledger, parsed, monkeypatch, clock):
    from dot_bridge import placement_history

    manifest, calls = placement_history.LedgerIndex._manifest, []

    def segment(self):
        calls.append(1)
        if len(calls) == 2:
            line = ledger.ledger_path.read_text(encoding="utf-8").splitlines()[0].replace('"old": true', '"old": false')
            name = ledger.ledger_path.with_name(f"analytics.pending-{time.time_ns()}-{'0' * 24}.jsonl")
            name.write_text(line.replace("0" * 64, "f" * 64) + "\n", encoding="utf-8")
        return manifest(self)

    monkeypatch.setattr(placement_history.LedgerIndex, "_manifest", segment)
    assert dot_limits.repeated_estimate(ledger.codex_home)["requests"] == ROWS + 1
    assert len(parsed) == ROWS


@pytest.mark.parametrize("error", [OSError("rotated"), sqlite3.OperationalError("database or disk is full")])
def test_a_failed_index_still_warns(ledger, monkeypatch, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(placement.Observations, "_read", fail)
    calls = []
    end(ledger, 0, 480_000_000, quota_log=calls.append)
    assert [row["estimated_threshold"] for row in calls] == [80, 95]


def test_the_plain_read_keeps_only_what_the_estimate_needs(ledger, monkeypatch, clock):
    end(ledger, 0, 480_000_000)
    read, kept = AnalyticsLedger.read_records, []

    def whole(self, **options):
        rows = read(self, **options)
        kept.extend(rows)
        return read(self, **options | {"fields": None})

    slim = dot_limits.worker_estimate(ledger.codex_home)
    monkeypatch.setattr(AnalyticsLedger, "read_records", whole)
    full = dot_limits.worker_estimate(ledger.codex_home)
    assert slim == full
    assert set().union(*kept) <= set(dot_limits.ESTIMATE_FIELDS)
