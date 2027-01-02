# SPDX-License-Identifier: 0BSD
"""A placement reader consumes complete ledger rows once per file revision."""

import json
import os
import time
from datetime import UTC, datetime

import pytest

from dot_bridge import analytics, codex_limits, dot_limits, placement
from test_w3_f import base, configure  # noqa: F401


def row(stamp, tokens, *, plane="worker", **extra):
    return (
        json.dumps(
            dict(
                test_read=True,
                ts=datetime.fromtimestamp(stamp, UTC).isoformat(),
                model="model",
                plane=plane,
                status="completed",
                usage_known=True,
                total_tokens=tokens,
                client="unknown",
            )
            | extra
        )
        + "\n"
    ).encode()


@pytest.mark.parametrize("limits,plane", [(dot_limits, "worker"), (codex_limits, "subagent")])
def test_append_rewrite_and_time_boundaries(base, monkeypatch, limits, plane):  # noqa: F811
    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    path = ledger.ledger_path
    now = time.time()
    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    first = row(now - 30, 123, plane=plane)
    path.write_bytes(first)
    loads = json.loads
    parsed = []

    def count(raw, *args, **kwargs):
        if ('"test_read"' if isinstance(raw, str) else b'"test_read"') in raw:
            parsed.append(len(raw))
        return loads(raw, *args, **kwargs)

    monkeypatch.setattr(json, "loads", count)
    reader = placement.Observations()

    def read():
        return reader.read(member, limits, "model", None)[1]

    assert read() == [123] and len(parsed) == 1
    assert read() == [123] and len(parsed) == 1
    second = row(now - 10, 456, plane=plane)
    with path.open("ab") as out:
        out.write(second[:-2])
    assert read() == [123] and len(parsed) == 1
    with path.open("ab") as out:
        out.write(second[-2:])
    assert read() == [123, 456] and len(parsed) == 2
    stamp = path.stat()
    path.write_bytes(first + row(now - 10, 789, plane=plane))
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert read() == [123, 789] and len(parsed) == 4
    clock[0] = now + 3580
    assert read() == [789] and len(parsed) == 4
    clock[0] = now - 20
    assert read() == [123] and len(parsed) == 4
    assert placement.Observations().read(member, limits, "model", None)[1] == [123]
    assert len(parsed) == 4


def test_source_io_starts_at_the_verified_tail(base, monkeypatch):  # noqa: F811
    from pathlib import Path

    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    path = ledger.ledger_path
    now = time.time()
    rows = [row(now - 40 + n, n + 1) for n in range(4)]
    path.write_bytes(b"".join(rows[:3]))
    original = Path.open
    reads = []

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, n):
            before = self.stream.tell()
            data = self.stream.read(n)
            reads.append((before, len(data)))
            return data

        def readline(self, n):
            before = self.stream.tell()
            data = self.stream.readline(n)
            reads.append((before, len(data)))
            return data

        def __iter__(self):
            while data := self.readline(-1):
                yield data

    def open_file(self, *args, **kwargs):
        stream = original(self, *args, **kwargs)
        return Reader(stream) if self == path and args == ("rb",) else stream

    monkeypatch.setattr(Path, "open", open_file)
    reader = placement.Observations()

    def read():
        assert reader.read(member, dot_limits, "model", None)[1]

    read()
    assert sum(n for _, n in reads) == sum(map(len, rows[:3]))
    reads.clear()
    read()
    tail = (len(rows[0]) + len(rows[1]), len(rows[2]))
    assert reads == [tail]
    reads.clear()
    with path.open("ab") as out:
        out.write(rows[3])
    read()
    assert reads == [tail, (sum(map(len, rows[:3])), len(rows[3]))]


def test_index_matches_worker_accounting_across_late_rows_and_rotation(base, monkeypatch):  # noqa: F811
    import math

    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    path = ledger.ledger_path
    now = time.time()
    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    reader = placement.Observations()

    def check():
        window, samples = reader.read(member, dot_limits, "model", None)
        coverage = {}
        records = ledger.read_records(scope=coverage, with_turn_starts=True)
        timed = dot_limits._timed_rows(records, clock[0])
        usage = dot_limits.worker_estimate(member.profile.codex_home, timed_rows=timed)
        assert (
            samples
            == [
                r["total_tokens"]
                for at, r in timed
                if at >= clock[0] - 3600
                and r.get("status") == "completed"
                and r.get("usage_known")
                and r["model"] == "model"
            ][-8:]
        )
        assert window == [
            placement.Window(
                placement._timestamp(usage["estimated_end_at"]) or math.inf,
                usage["tokens"] / usage["estimated_limit_tokens"],
                usage["estimated_limit_tokens"],
                usage["limit_basis"] != dot_limits.FALLBACK_BASIS
                and not (usage["unmeasured"] or coverage["conflicting_terminals"]),
            )
        ]

    def append(line):
        with path.open("ab") as out:
            out.write(line)
        check()

    append(row(now - 86403, 600))
    append(row(now - 86402, 0, status="refused", error_code=dot_limits.WORKER))
    append(row(now - 3620, None, status="started", response_digest="turn"))
    append(row(now - 3605, 20))
    append(row(now - 3000, 100, response_digest="turn"))
    append(row(now - 2900, 100, response_digest="turn"))
    append(row(now - 2850, 999, response_digest="turn"))
    path.rename(path.with_name("analytics.000000000001.jsonl"))
    append(row(now - 2500, 80))
    append(row(now - 3500, 200))
    path.write_bytes(row(now - 3400, 60) + row(now - 3399, 70) + row(now - 3398, 80))
    check()
    clock[0] += 86401
    check()
    clock[0] = now - 4000
    check()


@pytest.mark.parametrize(("size", "measured"), [(10_000, False), (480_000_000, True)])
def test_a_refusal_after_a_few_tokens_measures_nothing(base, size, measured):  # noqa: F811
    """Its account had the size of the fallback, and the order trusted it like a measured one."""
    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    now = time.time()
    rows = [row(now - 90000, size), row(now - 89990, 0, status="refused", error_code=dot_limits.WORKER)]
    ledger.ledger_path.write_bytes(b"".join([*rows, row(now - 60, 1_000_000)]))
    ((window,), _) = placement.Observations().read(member, dot_limits, "model", None)
    assert window.measured is measured and window.capacity == (size if measured else dot_limits.FALLBACK_TOKENS)


def test_capped_late_completion_updates_calibration(base):  # noqa: F811
    from dot_bridge import quota_cache

    member = configure(base).members[0]
    home = member.profile.codex_home
    ledger = analytics.AnalyticsLedger(home)
    ledger.state_dir.mkdir(exist_ok=True)
    reader = placement.Observations()
    now = time.time()
    end = datetime.fromtimestamp(now + 3600, UTC).isoformat()

    def reading(seconds, percent):
        quota_cache.store_preflight(
            home,
            dict(five_hour_window=dict(used_percent=percent, reset_at=end)),
            now=datetime.fromtimestamp(now - seconds, UTC),
        )
        return reader.read(member, codex_limits, "model", None)[0][0]

    assert reading(120, 10).capacity is None
    ledger.ledger_path.write_bytes(row(now - 80, 200, plane="subagent"))
    assert reading(60, 12).capacity == pytest.approx(10000)
    with ledger.ledger_path.open("ab") as out:
        out.write(row(now - 70, 100, plane="subagent"))
    assert reading(60, 12).capacity == pytest.approx(15000)


def test_threads_publish_only_complete_appends(base, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    import threading

    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    now = time.time()
    ledger.ledger_path.write_bytes(row(now - 50, 100))
    reader = placement.Observations()
    load = json.loads
    decoded = []

    def observed(line, *args, **kw):
        result = load(line, *args, **kw)
        if isinstance(result, dict) and result.get("test_read"):
            decoded.append(result["total_tokens"])
        return result

    monkeypatch.setattr(json, "loads", observed)

    def batch(executor):
        ready = threading.Barrier(6)

        def read(i):
            ready.wait(5)
            return reader.read(member, dot_limits, "model", None)[1]

        return list(executor.map(read, range(6)))

    with ThreadPoolExecutor(6) as executor, ledger.ledger_path.open("ab", buffering=0) as writer:
        line = row(now - 10, 300)
        writer.write(line[:40])
        assert batch(executor) == [[100]] * 6
        writer.write(line[40:])
        assert batch(executor) == [[100, 300]] * 6
    assert decoded == [100, 300]


def test_forked_reader_reopens_private_index(base):  # noqa: F811
    import multiprocessing

    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("process inheritance requires fork")
    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    now = time.time()
    ledger.ledger_path.write_bytes(row(now - 20, 10))
    reader = placement.Observations()
    assert reader.read(member, dot_limits, "model", None)[1] == [10]
    context = multiprocessing.get_context("fork")
    parent, child = context.Pipe(duplex=False)

    def on_child():
        with child, ledger.ledger_path.open("ab", buffering=0) as writer:
            writer.write(row(now - 5, 20))
            child.send((reader.read(member, dot_limits, "model", None)[1], reader.pid))

    process = context.Process(target=on_child)
    process.start()
    child.close()
    try:
        assert parent.poll(10) and parent.recv() == ([10, 20], process.pid)
        process.join(10)
        assert process.exitcode == 0
        assert reader.pid == os.getpid()
        assert reader.read(member, dot_limits, "model", None)[1] == [10, 20]
    finally:
        if process.is_alive():
            process.kill()
        process.join(10)
        process.close()
        parent.close()


def test_growth_during_first_scan_publishes_the_complete_prefix(base, monkeypatch):  # noqa: F811
    from dot_bridge import placement_history

    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    now = time.time()
    ledger.ledger_path.write_bytes(row(now - 20, 10) + row(now - 15, 15))
    parsed = []
    project = placement_history._record

    def during(file, pos, line):
        if not parsed:
            with ledger.ledger_path.open("ab") as writer:
                writer.write(row(now - 10, 20))
        parsed.append(pos)
        return project(file, pos, line)

    monkeypatch.setattr(placement_history, "_record", during)
    reader = placement.Observations()
    assert reader.read(member, dot_limits, "model", None)[1] == [10, 15]
    assert len(parsed) == 2
    assert reader.read(member, dot_limits, "model", None)[1] == [10, 15, 20]
    assert len(parsed) == 3


def test_credit_routers_share_parsed_rows_and_backfill_only_missing_prefix(base, monkeypatch):  # noqa: F811
    from dot_bridge import placement_history

    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    now = time.time()
    with ledger.ledger_path.open("wb") as output:
        for i in range(1000):
            output.write(row(now - 1200 + i, i + 1, plane="worker" if i % 2 else "subagent", padding="x" * 200))
    positions = []
    project = placement_history._record

    def project_once(file, pos, raw):
        positions.append(pos)
        return project(file, pos, raw)

    monkeypatch.setattr(placement_history, "_record", project_once)
    worker, capped = placement.Observations(), placement.Observations()
    assert capped.read(member, codex_limits, "model", None)[1][-1] == 999
    assert 0 < len(positions) < 1000
    assert worker.read(member, dot_limits, "model", None)[1][-1] == 1000
    assert len(set(positions)) == len(positions) == 1000
    assert capped.read(member, codex_limits, "model", None)[1][-1] == 999
    assert len(positions) == 1000


def test_ctime_of_a_path_can_differ_from_that_of_the_open_file(base, monkeypatch):  # noqa: F811
    """Windows gives the creation time for the path and the time of the last change for the open file."""
    from pathlib import Path

    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    now = time.time()
    ledger.ledger_path.write_bytes(row(now - 20, 10))
    look = Path.stat

    class Created:
        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return 1 if name == "st_ctime_ns" else getattr(self.info, name)

    monkeypatch.setattr(
        Path, "stat", lambda self, **kw: Created(look(self, **kw)) if self == ledger.ledger_path else look(self, **kw)
    )
    reader = placement.Observations()
    assert reader.read(member, dot_limits, "model", None)[1] == [10]
    with ledger.ledger_path.open("ab") as out:
        out.write(row(now - 10, 20))
    assert reader.read(member, dot_limits, "model", None)[1] == [10, 20]


def test_failed_reader_is_unknown_use_and_says_so_once(base, monkeypatch, caplog):  # noqa: F811
    from dot_bridge import placement_history

    member = configure(base).members[0]
    ledger = analytics.AnalyticsLedger(member.profile.codex_home)
    ledger.state_dir.mkdir(exist_ok=True)
    ledger.ledger_path.write_bytes(row(time.time() - 20, 10))
    reader = placement.Observations()
    calls = []
    refresh = placement_history.LedgerIndex.refresh

    def fails(times):
        calls.clear()

        def attempt(self, capped):
            calls.append(capped)
            if len(calls) <= times:
                raise OSError("rotated")
            return refresh(self, capped)

        monkeypatch.setattr(placement_history.LedgerIndex, "refresh", attempt)

    fails(1)
    assert reader.read(member, dot_limits, "model", None)[1] == [10] and not caplog.records
    fails(9)
    assert reader.read(member, dot_limits, "model", None) == (None, [])
    assert reader.read(member, dot_limits, "model", None) == (None, [])
    assert len([r for r in caplog.records if "usage history" in r.message]) == 1


def test_account_with_an_unread_history_does_not_look_unused(base, monkeypatch):  # noqa: F811
    from dot_bridge.pool import DotPool
    from test_w3_f import request, run

    pool = DotPool(configure(base))
    a, b = pool.config.members
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="served", count=0))
    monkeypatch.setattr(
        pool._observations,
        "read",
        lambda m, *_: (None if m == a else [placement.Window(2e9, 0.8, None)], [500]),
    )
    assert run(pool, request(), waited=True).member == b


def test_new_conversations_leave_the_used_account_after_each_append(base, monkeypatch):  # noqa: F811
    """The whole way, with the real reader and ledgers that grow, as at a gateway that runs."""
    from dot_bridge.pool import DotPool
    from test_w3_f import request, run

    pool = DotPool(configure(base))
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="served", count=0))
    now = time.time()
    ledgers = []
    for member in pool.config.members:
        ledger = analytics.AnalyticsLedger(member.profile.codex_home)
        ledger.state_dir.mkdir(exist_ok=True)
        ledger.ledger_path.write_bytes(row(now - 90, 1))
        ledgers.append(ledger.ledger_path)
    chosen = []
    for step, used in enumerate((0, 1)):
        with ledgers[used].open("ab") as out:
            out.write(row(now - 60 + step, 10**9 * (step + 1)))
        chosen.append(pool.config.members.index(run(pool, request(f"new-{step}"), waited=True).member))
    assert chosen == [1, 0]
