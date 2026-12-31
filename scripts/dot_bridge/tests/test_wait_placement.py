# SPDX-License-Identifier: 0BSD
"""Wait release chooses among eligible accounts before ordinary share admission."""

import pytest

from dot_bridge import codex_limits, dot_limits, quota_cache
from dot_bridge.pool import DotPool
from test_w3_f import base, configure, request, run  # noqa: F401


@pytest.mark.parametrize("limits", [dot_limits, codex_limits])
def test_waited_start_accounts_for_the_input_and_window(base, monkeypatch, limits):  # noqa: F811
    config = configure(base)
    pool = DotPool(config, limits=limits)
    seen = []
    monkeypatch.setattr(limits, "health", lambda home: dict(state="unknown", count=0))
    if limits is dot_limits:
        import time

        from dot_bridge.analytics import AnalyticsLedger
        from test_placement_history import row

        ledger = AnalyticsLedger(config.members[0].profile.codex_home)
        ledger.state_dir.mkdir(exist_ok=True)
        ledger.ledger_path.write_bytes(row(time.time(), dot_limits.FALLBACK_TOKENS - 5))
    else:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        for member in config.members:
            quota_cache.store_preflight(
                member.profile.codex_home,
                dict(
                    five_hour_window=dict(
                        used_percent=99 if member.profile.name == "one" else 10,
                        reset_at=(now + timedelta(hours=1)).isoformat(),
                    )
                ),
                now=now,
            )
    req = request(text="long input " * 30)
    turn = run(pool, req, waited=True, admit_member=lambda member, conversation: seen.append(member))
    assert turn.member == config.members[1]
    assert seen == [turn.member]
    assert turn.placement_reason == ("expected turn fits the window" if limits is dot_limits else "lower projected use")
    # A waited continuation keeps its owner.
    assert run(pool, req, waited=True).member == turn.member


def test_idle_waited_starts_count_across_gateways(base, monkeypatch):  # noqa: F811
    config = configure(base)
    pools = [DotPool(config), DotPool(config)]
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))
    members = [run(pool, request(str(i)), waited=True).member for i, pool in enumerate(pools)]
    assert members == list(config.members)


def _place_from_gateway(config, connection):
    from unittest.mock import patch

    def admitted(member, conversation):
        connection.send(member.account)
        assert connection.poll(15)
        connection.recv()

    with connection, patch.object(dot_limits, "health", return_value={"state": "unknown", "count": 0}):
        run(DotPool(config), request("first"), waited=True, admit_member=admitted)


@pytest.mark.parametrize("running_peer", [True, False], ids=["already-running", "new-peer"])
@pytest.mark.parametrize("crash", [False, True], ids=["reserved", "crashed-before-admission"])
def test_simultaneous_gateway_processes_reserve_different_accounts(base, monkeypatch, crash, running_peer):  # noqa: F811
    from multiprocessing import get_context
    import sys

    config = configure(base)
    peer = DotPool(config) if running_peer else None
    ctx = get_context("fork" if sys.platform == "linux" else "spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_place_from_gateway, args=(config, child))
    process.start()
    child.close()
    try:
        with parent:
            assert parent.poll(15)
            first = parent.recv()
            if crash:
                process.terminate()
                process.join(15)
                assert not process.is_alive()
            monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))
            second = run(peer or DotPool(config), request("second"), waited=True).member.account
            if crash:
                assert second == first
            else:
                assert {first, second} == {m.account for m in config.members}
                parent.send(True)
        process.join(15)
        assert process.exitcode != 0 if crash else process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
        process.join()
        process.close()


def test_refused_admission_releases_projected_work(base, monkeypatch):  # noqa: F811
    from dot_bridge.gateway_share import ShareLimit

    config = configure(base)
    pool = DotPool(config)
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))

    def refuse(member, conversation):
        raise ShareLimit("client", "limited", 1, None, 10, 0)

    with pytest.raises(ShareLimit):
        run(pool, request("refused"), waited=True, admit_member=refuse)
    assert run(DotPool(config), request("next"), waited=True).member == config.members[0]


def test_proven_fit_precedes_an_uncalibrated_earlier_window(base, monkeypatch):  # noqa: F811
    from dot_bridge.placement import Window

    pool = DotPool(configure(base), limits=codex_limits)
    a, b = pool.config.members
    monkeypatch.setattr(codex_limits, "health", lambda home: dict(state="unknown", count=0))
    monkeypatch.setattr(
        pool._observations,
        "read",
        lambda m, *args: ([Window(100, 0.1, None)] if m == a else [Window(200, 0.5, 10000)], [500]),
    )
    turn = run(pool, request(), waited=True)
    assert turn.member == b and turn.placement_reason == "expected turn fits the window"


@pytest.mark.parametrize(
    "ends,used,expected", [((100, 200), (0.8, 0.1), 0), ((200, 200), (0.8, 0.1), 1), ((100, 200), (1.1, 1.2), 0)]
)
def test_window_order_and_over_budget_fallback(base, monkeypatch, ends, used, expected):  # noqa: F811
    from dot_bridge.placement import Window

    pool = DotPool(configure(base))
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))

    def read(member, *args):
        index = pool.config.members.index(member)
        return [Window(ends[index], used[index], 10000)], [500]

    monkeypatch.setattr(pool._observations, "read", read)
    assert run(pool, request(), waited=True).member == pool.config.members[expected]


def test_single_account_keeps_its_route_and_wire_fields(base, monkeypatch):  # noqa: F811
    import json

    pool = DotPool(configure(base, members=["one"]))
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))
    monkeypatch.setattr(pool._observations, "read", lambda *args: pytest.fail("unexpected forecast"))
    turn = run(pool, request(), waited=True)
    assert turn.headers == {} and not turn.placement_reason
    with pool._store.transaction() as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='active_work'").fetchone()
        assert "placed_at" not in json.loads(db.execute("SELECT data FROM routes").fetchone()[0])


def test_clock_rollback_discards_future_forecasts(base, monkeypatch):  # noqa: F811
    import time

    config = configure(base)
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))
    future = time.time() + 86400
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: future)
        assert run(DotPool(config), request("before"), waited=True).member == config.members[0]
    pool = DotPool(config)
    assert run(pool, request("after"), waited=True).member == config.members[0]
    # The old request can still address its real worker after the correction.
    assert run(pool, request("before")).member == config.members[0]


def test_waited_start_reads_each_worker_ledger_once(base, monkeypatch):  # noqa: F811
    from collections import Counter
    from dot_bridge import analytics

    pool = DotPool(configure(base))
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))
    from dot_bridge import placement_history

    reads = Counter()
    original = placement_history.LedgerIndex._read_file

    def read(history, path, *args):
        reads[path] += 1
        return original(history, path, *args)

    paths = []
    for member in pool.config.members:
        ledger = analytics.AnalyticsLedger(member.profile.codex_home)
        ledger.state_dir.mkdir(exist_ok=True)
        ledger.ledger_path.write_bytes(b"{}\n")
        paths.append(ledger.ledger_path)
    monkeypatch.setattr(placement_history.LedgerIndex, "_read_file", read)
    run(pool, request(), waited=True)
    assert reads == dict.fromkeys(paths, 1)


@pytest.mark.parametrize(
    "capacity,measured,used",
    [(None, True, (0.99, 0.10)), (10000, False, (0.80, 0.10)), (10000, True, (1.5, 1.01))],
    ids=["unknown-capacity", "fallback-capacity", "neither-fits"],
)
def test_unproven_fit_uses_lower_projected_load(base, monkeypatch, capacity, measured, used):  # noqa: F811
    from dot_bridge.placement import Window

    pool = DotPool(configure(base))
    a, b = pool.config.members
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="served", count=0))
    monkeypatch.setattr(
        pool._observations,
        "read",
        lambda m, *_: ([Window(2e9 if m == a else 2e9 + 1, used[0] if m == a else used[1], capacity, measured)], [500]),
    )
    turn = run(pool, request(), waited=True)
    assert turn.member == b
    assert turn.placement_reason == "lower projected use"


def test_finish_commits_the_answer_forecast_and_health_together(base, monkeypatch):  # noqa: F811
    from contextlib import contextmanager
    from dot_bridge.pool import DotPool
    from test_w3_f import ANSWER, request, dispatch

    pool = DotPool(configure(base))
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="served", count=0))
    with dispatch(pool, request(), waited=True) as turn:
        commits = []
        transaction = pool._store.transaction

        @contextmanager
        def counted():
            with transaction() as db:
                yield db
            commits.append(True)

        monkeypatch.setattr(pool._store, "transaction", counted)
        turn.finish(response_id="resp", output_items=(ANSWER,))
        assert commits == [True]
    assert pool._store.health(turn.member.account).success


def test_failed_health_write_still_publishes_finished_route(base, monkeypatch):  # noqa: F811
    import sqlite3
    from dot_bridge.pool import PoolError
    from dot_bridge.affinity import digest
    from test_w3_f import ANSWER, dispatch

    pool = DotPool(configure(base))
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="served", count=0))

    def unavailable(*args, **options):
        raise sqlite3.OperationalError("unavailable health record")

    with dispatch(pool, request(), waited=True) as turn:
        monkeypatch.setattr(pool._store, "_note", unavailable)
        with pytest.raises(PoolError):
            turn.finish(response_id="saved", output_items=(ANSWER,))
    with pool._store.transaction() as db:
        assert db.execute("SELECT json_extract(data,'$.intent'), response FROM routes").fetchone() == (
            None,
            digest("saved"),
        )


def test_waited_dispatch_reuses_one_affinity_connection(base, monkeypatch):  # noqa: F811
    import sqlite3

    pool = DotPool(configure(base))
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="served", count=0))
    opened = []
    connect = sqlite3.connect

    def count(path, **options):
        if path == pool._store.path or (
            options.get("uri") and str(path).partition("?")[0] == pool._store.path.as_uri()
        ):
            opened.append(pool._store.path)
        return connect(path, **options)

    monkeypatch.setattr(sqlite3, "connect", count)
    run(pool, request(), waited=True)
    assert opened == [pool._store.path]


def _interrupt_affinity_write(root, ready):
    from dot_bridge.affinity import Affinity

    store = Affinity(root)
    with store.connected():
        with store.transaction() as db:
            db.execute("CREATE TABLE crash_check(id INTEGER PRIMARY KEY, data BLOB)")
            db.execute("INSERT INTO crash_check VALUES(1,zeroblob(1024))")
        with store.transaction() as db:
            db.execute("PRAGMA cache_size=2")
            db.executemany("INSERT INTO crash_check(data) VALUES(zeroblob(8192))", [()] * 60)
            ready.send(
                (db.execute("PRAGMA journal_mode").fetchone()[0], db.execute("PRAGMA synchronous").fetchone()[0])
            )
            ready.recv()


def test_kill_during_reused_journal_recovers_only_committed_work(tmp_path):
    import multiprocessing
    import sqlite3
    from contextlib import closing
    from dot_bridge.affinity import KEEP_JOURNAL

    ctx = multiprocessing.get_context("fork" if "fork" in multiprocessing.get_all_start_methods() else "spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_interrupt_affinity_write, args=(tmp_path, child))
    process.start()
    child.close()
    try:
        assert parent.poll(15)
        mode, sync = parent.recv()
        assert mode == ("persist" if KEEP_JOURNAL else "delete")
        process.kill()
        process.join(10)
        assert not process.is_alive()
        with closing(sqlite3.connect(tmp_path / "affinity.sqlite3")) as db:
            assert db.execute("PRAGMA synchronous").fetchone()[0] == sync
            assert db.execute("SELECT id,length(data) FROM crash_check").fetchall() == [(1, 1024)]
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        if process.is_alive():
            process.kill()
        process.join(10)
        process.close()
        parent.close()


@pytest.mark.parametrize("system", ["this", "windows"])
def test_earlier_version_can_commit_beside_an_open_release(tmp_path, monkeypatch, system):
    """After an update the old gateway finishes its answers. It deletes the journal at each commit, and on Windows
    that fails as long as another process has the file open."""
    import sqlite3
    from contextlib import closing
    from dot_bridge import affinity

    if system == "windows":
        monkeypatch.setattr(affinity, "KEEP_JOURNAL", False)
    first, second = affinity.Affinity(tmp_path), affinity.Affinity(tmp_path)
    with first.connected():
        first.note("one", success=True)
        if system == "windows":
            assert not (tmp_path / "affinity.sqlite3-journal").exists()
        with closing(sqlite3.connect(first.path, timeout=2)) as earlier, earlier:
            assert earlier.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            earlier.execute("INSERT INTO health VALUES ('earlier','{}')")
        second.note("two", success=True)
        first.note("one", success=True)
    with first.transaction() as db:
        assert {row[0] for row in db.execute("SELECT account FROM health")} == {"one", "two", "earlier"}
