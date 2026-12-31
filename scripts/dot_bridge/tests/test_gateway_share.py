# SPDX-License-Identifier: 0BSD
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from provider_harness import Harness, TOKEN
from test_worker_plane import done

from dot_bridge import cli, http_server
from dot_bridge.gateway_share import Shares


def test_live_client_limit(tmp_path, capsys):
    path = tmp_path / "client.token"
    path.write_text(TOKEN)
    h = Harness(tmp_path, principals=http_server.load_token_file(path))
    h.asb.script = lambda t, u, _: [done(t, u)]
    args = ["--codex-home", str(h.home), "--json", "gateway", "share"]

    def post(thread):
        return h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "work"}, {"thread-id": thread})

    try:
        assert post("working").status_code == 200
        assert cli.main(args + ["set", "--client", "client", "--max", "0", "--dry-run"]) != 0
        assert post("preview").status_code == 200
        assert cli.main(args + ["set", "--client", "client", "--max", "0"]) == 0
        capsys.readouterr()
        assert cli.main(args + ["list"]) == 0
        assert json.loads(capsys.readouterr().out)["shares"][0]["max"] == 0
        response = post("fresh")
        assert response.status_code == 429 and "retry-after" not in response.headers
        assert response.headers["x-should-retry"] == "false"
        assert "operator" in response.json()["error"]["message"] and not response.json()["error"].get("retry_at")
        assert response.json()["error"]["client"] == "client"
        mcp = h.post("/mcp", {"id": 1, "method": "tools/call", "params": {"name": "agent_spawn", "arguments": {}}})
        assert mcp.status_code == 429
        tasks = [{"project_id": "test", "prompt": "hello"}]
        assert h.post("/v1/projects/fanout", {"tasks": tasks}).status_code == 429
        h.bundle.sessions.fanout.assert_not_called()
        assert len(h.asb.added) == 2
        assert post("working").status_code == 200
        assert cli.main(args + ["remove", "--client", "client"]) == 0
        assert post("fresh").status_code == 200
    finally:
        h.stop()


def test_atomic_places_and_return_window(tmp_path):
    from dot_bridge.gateway_share import Shares, ShareLimit

    shares = Shares(tmp_path)
    shares.set("account", "member", 1, None)

    def attempt(n):
        try:
            shares.admit([("account", "member")], str(n), now=100)
        except ShareLimit:
            return None
        return n

    with ThreadPoolExecutor(max_workers=4) as pool:
        winners = [n for n in pool.map(attempt, range(16)) if n is not None]
    assert len(winners) == 1
    shares.admit([("account", "member")], "second", now=280)
    shares.set("account", "member", 0, None)
    shares.admit([("account", "member")], str(winners[0]), now=999)
    with pytest.raises(ShareLimit):
        shares.admit([("account", "member")], "second", now=1180)


def test_expiry_releases_both_subjects_and_refusal_rolls_back(tmp_path):
    from dot_bridge.gateway_share import ShareLimit, Shares

    limits = Shares(tmp_path)
    client, account = ("client", "client"), ("account", "member")
    limits.set(*client, 1, None)
    limits.set(*account, 0, 160)
    with pytest.raises(ShareLimit) as denied:
        limits.admit([client, account], "first", now=100)
    assert denied.value.retry_after == 60 and denied.value.fields["until"] is not None
    limits.admit([client], "other", now=101)
    with pytest.raises(ShareLimit) as full:
        limits.admit([client], "first", now=102)
    assert full.value.retry_after == 179
    limits.admit([client, account], "other", now=160)


def test_a_home_without_room_for_limits_admits(tmp_path):
    from dot_bridge.errors import BridgeError
    from dot_bridge.gateway_share import Shares

    home = tmp_path / "file"
    home.write_text("not a folder")
    limits = Shares(home)
    limits.admit([("client", "client")], "first")
    with pytest.raises(BridgeError):
        limits.set("client", "client", 1, None)
    # A limit file that exists and cannot be read still refuses. It may hold a limit.
    broken = Shares(tmp_path)
    broken.path.parent.mkdir()
    broken.path.write_text("not a database, and long enough to be recognized as a damaged file" * 20)
    with pytest.raises(BridgeError):
        broken.admit([("client", "client")], "first")


@pytest.mark.parametrize("batch", [("new", "returning"), ("returning", "new")])
def test_returning_conversation_takes_its_place_before_new_batch_members(tmp_path, batch):
    from dot_bridge.gateway_share import ACTIVE, ShareLimit, Shares

    limits = Shares(tmp_path)
    client = ("client", "client")
    limits.set(*client, 1, None)
    limits.admit([client], "returning", now=100)

    with pytest.raises(ShareLimit):
        limits.admit_many([client], batch, now=100 + ACTIVE)
    # A refused batch must leave the free place available.
    limits.admit([client], "other", now=100 + ACTIVE)


def test_subject_iterator_applies_to_every_conversation(tmp_path):
    from dot_bridge.gateway_share import ShareLimit, Shares

    limits = Shares(tmp_path)
    client = ("client", "client")
    limits.set(*client, 1, None)
    with pytest.raises(ShareLimit):
        limits.admit_many(iter([client]), ["one", "two"], now=100)


def test_a_busy_file_delays_a_request_and_does_not_end_it(tmp_path):
    """Twelve waiting requests and two gateways on a slow disk: one of them got "database is locked" after 5 seconds."""
    import sqlite3
    import threading
    import time

    shares = Shares(tmp_path)
    shares.set("account", "a", 1, None)
    held = threading.Event()

    def other_gateway():
        db = sqlite3.connect(shares.path, isolation_level=None)
        db.execute("BEGIN IMMEDIATE")
        held.set()
        time.sleep(6.5)
        db.execute("COMMIT")
        db.close()

    holder = threading.Thread(target=other_gateway)
    holder.start()
    assert held.wait(5)
    errors = []

    def ask(number):
        try:
            shares.wait([("account", "a")], f"client {number}", number)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    clients = [threading.Thread(target=ask, args=(n,)) for n in range(12)]
    for thread in clients:
        thread.start()
    for thread in [holder, *clients]:
        thread.join(40)
    assert not errors
    with shares.transaction() as db:
        assert db.execute("SELECT count(*) FROM queue").fetchone() == (12,)


def test_oldest_waiter_keeps_rank_across_client_and_account_admission(tmp_path):
    from time import monotonic

    from dot_bridge.gateway_share import Shares

    shares = Shares(tmp_path)
    account = ("account", "member")
    client = ("client", "first")
    shares.set(*account, 1, None)
    since = monotonic()
    shares.wait([account], "first", since - 2)
    shares.wait([account], "second", since - 1)

    shares.admit([client, account], "first")
    with shares.transaction() as db:
        assert db.execute("SELECT conversation FROM queue").fetchall() == [("second",)]


def test_recovered_turn_end_is_written_only_once(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from dot_bridge.errors import BridgeError
    from dot_bridge.gateway_share import CODEX, ShareLimit, Shares

    shares = Shares(tmp_path)
    shares.set(*CODEX, 1, None)
    shares.admit([CODEX], "first", run="turn")

    @contextmanager
    def unavailable():
        raise BridgeError("write failed")
        yield

    with monkeypatch.context() as patch:
        patch.setattr(shares, "transaction", unavailable)
        shares.end("turn", True)

    from unittest.mock import Mock

    end = Mock(wraps=shares._end)
    monkeypatch.setattr(shares, "_end", end)
    for _ in range(2):
        with pytest.raises(ShareLimit):
            shares.admit([CODEX], "second")
    assert end.call_count == 1
    with shares.transaction() as db:
        assert db.execute("SELECT run FROM running").fetchall() == []
    shares.close()


def test_slow_transaction_publishes_a_fresh_queue_heartbeat(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import Mock

    from dot_bridge import gateway_share

    shares = gateway_share.Shares(tmp_path)
    subject = ("account", "member")
    shares.set(*subject, 1, None)
    clock = Mock(return_value=100)
    monkeypatch.setattr(gateway_share, "monotonic", clock)
    transaction = shares.transaction

    @contextmanager
    def slow_open():
        with transaction() as db:
            clock.return_value = 100 + gateway_share.SILENT + 1
            yield db

    with monkeypatch.context() as patch:
        patch.setattr(shares, "transaction", slow_open)
        shares.wait([subject], "first", 100)
    with pytest.raises(gateway_share.ShareLimit):
        shares.admit([subject], "newcomer")


@pytest.mark.parametrize(
    ("fault", "cause", "action"),
    [
        ("busy", "locked", "retry"),
        ("full", "storage limit", "space"),
        ("readonly", "read-only", "writable"),
    ],
)
def test_share_storage_error_explains_recovery(tmp_path, monkeypatch, fault, cause, action):
    import sqlite3
    from contextlib import closing

    from dot_bridge.errors import BridgeError
    from dot_bridge.gateway_share import Shares

    shares = Shares(tmp_path)
    shares.set("client", "sample", 1, None)
    connect = sqlite3.connect
    with closing(connect(shares.path)) as other:
        if fault == "busy":
            other.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(sqlite3, "connect", lambda path, **_: connect(path, timeout=0))
        with pytest.raises(BridgeError) as caught:
            with shares.transaction() as db:
                if fault == "readonly":
                    db.execute("PRAGMA query_only=ON")
                if fault == "full":
                    pages = db.execute("PRAGMA page_count").fetchone()[0]
                    db.execute(f"PRAGMA max_page_count={pages}")
                db.execute("INSERT INTO queue VALUES('client','sample',zeroblob(100000),0,0)")
    message = str(caught.value).lower()
    assert cause in message and action in message


def test_fractional_retry_timestamp_can_be_followed(tmp_path):
    from datetime import datetime
    from dot_bridge.gateway_share import Shares, ShareLimit

    shares = Shares(tmp_path)
    subject = ("client", "client")
    shares.set(*subject, 1, None)
    shares.admit([subject], "first", now=100.75)
    with pytest.raises(ShareLimit) as refusal:
        shares.admit([subject], "next", now=101.75)
    retry = datetime.fromisoformat(refusal.value.fields["retry_at"]).timestamp()
    shares.admit([subject], "next", now=retry)
    assert retry == 101.75 + refusal.value.retry_after


@pytest.mark.parametrize("until", [None, 500])
def test_oversized_batch_cannot_fit_after_visit_timeout(tmp_path, until):
    from dot_bridge.gateway_share import ShareLimit, Shares

    shares = Shares(tmp_path)
    subject = ("client", "sample")
    shares.set(*subject, 1, until)
    with pytest.raises(ShareLimit) as refusal:
        shares.admit_many([subject], ["one", "two"], now=100)
    assert "smaller" in str(refusal.value)
    if until:
        assert refusal.value.retry_after == 400
        shares.admit_many([subject], ["one", "two"], now=100 + refusal.value.retry_after)
    else:
        assert refusal.value.retry_after is None and refusal.value.fields["retry_at"] is None
        shares.admit([subject], "one", now=100)


def test_retry_time_fits_the_whole_batch(tmp_path):
    from dot_bridge.gateway_share import Shares, ShareLimit

    shares = Shares(tmp_path)
    subject = ("client", "sample")
    shares.set(*subject, 2, None)
    shares.admit([subject], "a", now=100)
    shares.admit([subject], "b", now=140)
    with pytest.raises(ShareLimit) as refusal:
        shares.admit_many([subject], ["c", "d"], now=160)
    shares.admit_many([subject], ["c", "d"], now=160 + refusal.value.retry_after)
    assert refusal.value.retry_after == 160


def test_share_timeout_names_the_local_writer_and_recovery(tmp_path, monkeypatch):
    from dot_bridge import gateway_share
    from dot_bridge.errors import BridgeError

    shares = gateway_share.Shares(tmp_path)
    monkeypatch.setattr(gateway_share, "LOCK_S", 0)
    with shares._writer, pytest.raises(BridgeError) as caught:
        with shares.transaction():
            pytest.fail("A second transaction acquired the writer")
    assert "another request" in str(caught.value).lower()
    assert "retry" in str(caught.value).lower()


def test_machine_waits_for_its_client_share(tmp_path, monkeypatch):
    from test_limit_wait import held, clients
    from dot_bridge import limit_wait
    from conftest import write_auth_json

    token = tmp_path / "client.token"
    token.write_text(TOKEN)
    h = Harness(tmp_path, principals=http_server.load_token_file(token), limit_wait_seconds=12)
    write_auth_json(h.home)
    h.asb.script = lambda t, u, _: [done(t, u)]
    monkeypatch.setattr(http_server, "SHARE_WAIT_S", 0.15)
    monkeypatch.setattr(limit_wait, "POLL_S", 0.05)
    shares = Shares(h.home)
    shares.set("client", "client", 1, None)
    body = {"model": "gpt-6.3-astra", "input": "work", "stream": True}

    def post(thread, wait):
        headers = {"thread-id": thread}
        if wait is not None:
            headers["X-Dot-Bridge-Limit-Wait"] = wait
        return h.post("/v1/responses", body, headers)

    try:
        assert post("busy", None).status_code == 200
        for opt in (None, "0"):
            assert post("next", opt).status_code == 429
        with clients(h, 2) as workers:
            reply = workers.submit(post, "next", "1")
            held(h, reply)
            with shares.transaction() as db:
                assert db.execute("SELECT kind,name FROM queue").fetchall() == [("client", "client")]
            later = workers.submit(post, "later", "1")
            held(h, reply, later)
            shares.set("client", "client", 2, None)
            result = reply.result(timeout=10)
            assert result.status_code == 200 and ": dot-bridge waiting" in result.text
            assert "response.completed" in result.text
            held(h, later)
            shares.remove("client", "client")
            assert "response.completed" in later.result(timeout=10).text
    finally:
        h.stop()


def test_machine_gets_temporary_zero_client_share_immediately(tmp_path):
    from conftest import write_auth_json

    token = tmp_path / "closed.token"
    token.write_text(TOKEN)
    h = Harness(tmp_path, principals=http_server.load_token_file(token), limit_wait_seconds=1)
    write_auth_json(h.home)
    try:
        Shares(h.home).set("client", "closed", 0, time.time() + 3600)
        response = h.post(
            "/v1/responses",
            {"model": "gpt-6.3-astra", "input": "work", "stream": True},
            {"thread-id": "next", "X-Dot-Bridge-Limit-Wait": "1"},
        )
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "gateway_share_limit"
    finally:
        h.stop()


def test_pause_preserves_limit_and_expires_once(tmp_path, capsys, monkeypatch):
    from dot_bridge import gateway_share
    from types import SimpleNamespace

    # Keep the boundary exactly representable through ISO 8601 microsecond rounding.
    now = 1_800_000_000.125
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: now))
    shares = Shares(tmp_path)
    shares.set("account", "a", 4, None)
    args = ["--codex-home", str(tmp_path), "--json", "gateway", "share"]
    assert cli.main(args + ["pause", "--account", "a", "--until", gateway_share.timestamp(now + 20)]) == 0
    row = json.loads(capsys.readouterr().out)["shares"][0]
    assert row["paused"] and row["max"] == 0
    with shares.transaction() as db:
        # A previous release must keep this indefinite cap even if no updated gateway sees the expiry.
        assert db.execute("SELECT maximum FROM limits WHERE kind='account'").fetchone() == (4,)
    now -= 30
    assert shares.paused("a")
    now += 50
    assert shares.list() == [dict(account="a", max=4, until=None)]
    now -= 30
    assert not shares.paused("a")
    assert cli.main(args + ["pause", "--account", "a"]) == 0
    assert cli.main(args + ["resume", "--account", "a"]) == 0
    assert shares.list()[0]["max"] == 4


def test_pause_warns_once_about_direct_access(tmp_path, capsys):
    args = ["--codex-home", str(tmp_path), "--json", "gateway", "share"]
    assert cli.main(args + ["pause", "--account", "a"]) == 0
    message = json.loads(capsys.readouterr().out)["message"]
    assert message.count("MCP") == 1 and "signed in" in message
    assert cli.main(args + ["list"]) == 0
    assert "MCP" not in capsys.readouterr().out


def test_pause_resolves_the_pool_member_alias(tmp_path, capsys):
    home = tmp_path / "primary"
    member = tmp_path / "member"
    home.mkdir()
    member.mkdir()
    config = tmp_path / "profiles.json"
    config.write_text(
        json.dumps(
            {
                "profiles": {
                    "base": {"codexHomeDir": str(home)},
                    "second": {"codexHomeDir": str(member), "aliases": ["alt"]},
                }
            }
        )
    )
    args = ["--config", str(config), "--profile", "base", "--json", "gateway", "share"]
    assert cli.main(args + ["pause", "--account", "ALT"]) == 0
    assert json.loads(capsys.readouterr().out)["shares"][0]["account"] == "second"
    assert cli.main(args + ["resume", "--account", "Second"]) == 0
    assert not Shares(home).paused("second")


def test_preview_pause_and_resume_without_changing_the_share(tmp_path, capsys):
    args = ["--codex-home", str(tmp_path), "--json", "gateway", "share"]
    for op in ("pause", "resume"):
        assert cli.main(args + [op, "--account", "a", "--dry-run"]) == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["dry_run"] and plan["operation"] == op and plan["account"] == "a"
        assert not Shares(tmp_path).path.exists()


def test_pause_blocks_eight_waiters_across_gateways(tmp_path):
    from dot_bridge.gateway_share import ShareLimit, CODEX
    from threading import Barrier, Event

    admin, serving = Shares(tmp_path), Shares(tmp_path)
    ready, release = Barrier(9), Event()
    admin.set(*CODEX, 10, None)

    def wait(i):
        serving.wait([CODEX], str(i), time.monotonic())
        ready.wait(10)
        release.wait(10)
        with pytest.raises(ShareLimit):
            serving.admit([CODEX], str(i), account="a")

    with ThreadPoolExecutor(8) as workers:
        requests = [workers.submit(wait, i) for i in range(8)]
        ready.wait(10)
        try:
            admin.pause("a", None)
        finally:
            release.set()
        for request in requests:
            request.result()


def test_expiry_during_turn_preserves_last_use(tmp_path, monkeypatch):
    from dot_bridge import gateway_share
    from types import SimpleNamespace

    now = 100
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: now))
    admin, serving = Shares(tmp_path), Shares(tmp_path)
    with serving.use("a", "dot"):
        admin.pause("a", 105)
        now = 106
        assert not admin.list()
        with admin.use("a", "codex"):
            admin.pause("a", None)
            assert admin.list()[0]["running"] == {"dot": 1, "codex": 1}
        now = 80
        assert admin.list()[0]["running"] == {"dot": 1}
    assert admin.list()[0]["last_use_at"] == gateway_share.timestamp(now)
    admin.close()
    serving.close()


@pytest.mark.parametrize("project", [False, True])
def test_pause_blocks_room_and_project(tmp_path, project):
    h = Harness(tmp_path, force_plane="room")
    try:
        Shares(h.home).pause("default", None)
        h.bundle.sessions.fanout.return_value = {}
        response = (
            h.post("/v1/projects/fanout", {"tasks": [{"project_id": "test", "prompt": "go"}]})
            if project
            else h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "go"})
        )
        assert response.status_code == 429
        h.bundle.sessions.fanout.assert_not_called()
        h.bundle.delegates.delegate.assert_not_called()
    finally:
        h.stop()


def test_pause_stops_gateway_mcp_worker(tmp_path):
    from test_mcp_compute import server, call, scope
    from unittest.mock import Mock

    d = server(tmp_path, tool_set="workers", bundle=Mock())
    gateway = http_server.create_http_server(
        d, http_server.HttpGatewayConfig(port=0, principals=http_server.parse_token_specs([TOKEN]))
    )
    try:
        Shares(tmp_path).pause(d.profile_ctx.name, None)
        result, failed = call(d, "worker_spawn", http=True, scope=scope("first"), name="sample", prompt="go")
        assert failed and "gateway_share_limit" in str(result) and "resume" in str(result)
    finally:
        gateway.server_close()
        d.close()


@pytest.mark.parametrize("strategy", ["prewarm", "room"])
def test_pause_before_background_seed(tmp_path, monkeypatch, strategy):
    from dot_bridge.gateway_share import AccountPaused

    h = Harness(tmp_path)
    try:
        state = h.server.state
        pool = state.bridge.state(h.dispatcher.profile_ctx, h.bundle).pool
        pool.fork_seed = strategy
        monkeypatch.setattr(pool, "discover_sources", lambda **_: [])
        monkeypatch.setattr(pool, "_prewarm_seed", lambda *_: pytest.fail("prewarm seed ran"))
        monkeypatch.setattr(pool, "_room_seed", lambda *_: pytest.fail("room seed ran"))
        Shares(h.home).pause("default", None)
        with pytest.raises(AccountPaused):
            pool._seed_locked("model", time.monotonic() + 10, [])
    finally:
        h.stop()


@pytest.mark.parametrize("replacement", [7, 0, None])
def test_resume_keeps_a_limit_changed_by_an_older_gateway(tmp_path, replacement):
    import sqlite3
    from contextlib import closing

    shares = Shares(tmp_path)
    shares.set("account", "member", 2, None)
    shares.pause("member", None)
    # Earlier releases only know the limits table.
    with closing(sqlite3.connect(shares.path)) as db, db:
        db.execute("DELETE FROM limits WHERE kind='account' AND name='member'")
        if replacement is not None:
            db.execute("INSERT INTO limits VALUES('account','member',?,NULL)", (replacement,))
    assert Shares(tmp_path).paused("member")
    Shares(tmp_path).resume("member")
    assert shares.list() == ([] if replacement is None else [dict(account="member", max=replacement, until=None)])


def test_pause_survives_abrupt_writer_exit(tmp_path):
    import subprocess
    import sys

    child = """import os, sys
from pathlib import Path
from dot_bridge.gateway_share import Shares
shares = Shares(Path(sys.argv[1]))
with shares.use("member", "dot"):
    shares.pause("member", None)
    os._exit(17)
"""
    result = subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=30)
    assert result.returncode == 17
    restarted = Shares(tmp_path)
    assert restarted.paused("member", "dot") and restarted.paused("member", "codex")
    assert restarted.list()[0]["unconfirmed"] == 1
    restarted.resume("member")
    assert not Shares(tmp_path).list()


def test_pause_status_without_managed_port(tmp_path, capsys):
    Shares(tmp_path).pause("a", None)
    assert cli.main(["--codex-home", str(tmp_path), "--json", "gateway", "status"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["gateway_pauses"][0]["account"] == "a"
    assert result["running"] is None and "port" in result["advisories"][0]


def test_gateway_status_leads_with_paused_credits(tmp_path, capsys):
    Shares(tmp_path).pause("member", None, "codex")
    assert cli.main(["--codex-home", str(tmp_path), "--json", "gateway", "status", "--port", "43210"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert next(iter(report)) == "gateway_pauses"
    assert report["gateway_pauses"][0]["credits"] == "codex"


@pytest.fixture
def two_member_pause(tmp_path):
    from conftest import write_auth_json

    config = tmp_path / "profiles.json"
    config.write_text(
        json.dumps({"profiles": {name: {"codexHomeDir": str(tmp_path / name)} for name in ("primary", "a", "b")}})
    )
    for name in ("a", "b"):
        write_auth_json(tmp_path / name, account_id=name)
    home = tmp_path / "primary"
    root = home / ".dot_bridge"
    root.mkdir(parents=True)
    (root / "dot-pools.json").write_text(json.dumps([{"id": "sample", "members": ["a", "b"]}]))
    return home, [
        "--config",
        str(config),
        "--profile",
        "primary",
        "--json",
        "gateway",
        "share",
        "pause",
        "--credits",
        "dot",
        "--account",
    ]


def test_last_account_guard_excludes_signed_out_members(two_member_pause, tmp_path, capsys):
    home, args = two_member_pause
    (tmp_path / "b" / "auth.json").unlink()
    assert cli.main(args + ["a"]) != 0
    assert "last" in capsys.readouterr().out
    assert not Shares(home).paused("a")


def test_warn_before_pausing_the_last_member_per_credit_type(two_member_pause, capsys):
    home, args = two_member_pause
    assert cli.main(args + ["a"]) == 0
    capsys.readouterr()
    before = Shares(home).list()
    assert cli.main(args + ["b", "--dry-run"]) == 0
    assert "last" in json.loads(capsys.readouterr().out)["warning"]
    assert cli.main(args + ["b"]) != 0
    assert "last" in capsys.readouterr().out
    assert Shares(home).list() == before
    assert cli.main(args + ["b", "--allow-last"]) == 0
    assert "last" in json.loads(capsys.readouterr().out)["warning"]
    assert not Shares(home).paused("b", "codex")


def test_two_gateways_cannot_pause_each_others_last_member(tmp_path):
    from threading import Barrier
    from dot_bridge.errors import ValidationError

    barrier = Barrier(2)

    def pause(name):
        barrier.wait(60)
        try:
            Shares(tmp_path).pause(name, None, pools=[{"a", "b"}])
            return True
        except ValidationError as exc:
            assert "last" in str(exc)
            return False

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(pause, ("a", "b"))) == [False, True]


def test_paused_probe_is_still_due_after_resume(tmp_path, monkeypatch):
    from dot_bridge import limit_wait

    h = Harness(tmp_path)
    calls = []
    monkeypatch.setattr(limit_wait.dot_limits, "member_evidence", lambda _: dict(probe_due=True, retry_after=123))
    monkeypatch.setattr(limit_wait, "probe", lambda *_: calls.append(1) or "completed")
    try:
        shares = Shares(h.home)
        ctx = h.dispatcher.profile_ctx
        waits = h.server.state.limit_waits
        shares.pause(ctx.name, None)
        assert waits.test(ctx, 5)
        assert not calls
        shares.resume(ctx.name)
        assert waits.test(ctx, 5)
        assert calls == [1]
    finally:
        h.stop()


@pytest.mark.parametrize("existing, visible", [(None, None), (4, 4)])
def test_old_gateway_reads_the_original_cap_after_pause_expiry(tmp_path, existing, visible):
    import sqlite3
    from contextlib import closing

    shares = Shares(tmp_path)
    if existing is not None:
        shares.set("account", "member", existing, None)
    shares.pause("member", time.time() + 60)
    assert shares.paused("member")
    # Only an old reader remains. Its SELECT cannot run cleanup from the new release.
    with closing(sqlite3.connect(shares.path)) as old:
        query = "SELECT maximum FROM limits WHERE kind='account' AND name='member' AND (until IS NULL OR until>?)"
        value = old.execute(query, (time.time() + 61,)).fetchone()
        assert value == (None if visible is None else (visible,))
        if existing is None:
            assert old.execute(query, (time.time(),)).fetchone() == (0,)


@pytest.mark.parametrize("credit", ["dot", "codex"])
def test_paused_http_usage_reads_stay_local(tmp_path, credit):
    h = Harness(tmp_path)
    try:
        shares = Shares(h.home)
        shares.pause("default", None, credit)
        h.bundle.quota.snapshot.return_value = {}
        h.bundle.ledger.summarize.return_value = {}
        for path in ("/v1/quota", "/v1/analytics?include_history=true"):
            response = h.get(path)
            assert response.status_code == 429, response.text
            assert response.json()["error"]["code"] == "gateway_share_limit"
        assert h.get("/v1/analytics").status_code == 200
        h.bundle.quota.snapshot.assert_not_called()
        h.bundle.backend.get_plan_limit_history.assert_not_called()
        shares.resume("default")
        assert h.get("/v1/quota").status_code == 200
        h.bundle.quota.snapshot.assert_called_once()
    finally:
        h.stop()


@pytest.mark.parametrize(
    "tool,args", [("dot_quota", {}), ("dot_usage", {}), ("dot_analytics", {"include_history": True})]
)
def test_paused_gateway_mcp_usage_reads_stay_local(tmp_path, tool, args):
    from test_mcp_compute import server, call, scope
    from unittest.mock import MagicMock

    bundle = MagicMock()
    bundle.ledger.summarize.return_value = {}
    bundle.quota.snapshot.return_value = bundle.backend.get_usage.return_value = {}
    d = server(tmp_path, tool_set="legacy", bundle=bundle)
    gateway = http_server.create_http_server(
        d, http_server.HttpGatewayConfig(port=0, principals=http_server.parse_token_specs([TOKEN]))
    )
    try:
        Shares(tmp_path).pause(d.profile_ctx.name, None)
        result, failed = call(d, tool, http=True, scope=scope("first"), **args)
        assert failed and "gateway_share_limit" in str(result)
        bundle.backend.get_usage.assert_not_called()
        bundle.quota.snapshot.assert_not_called()
        bundle.backend.get_plan_limit_history.assert_not_called()
    finally:
        gateway.server_close()
        d.close()


def test_pause_that_expires_while_waiting_preserves_the_existing_pause(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from dot_bridge import gateway_share
    from dot_bridge.errors import ValidationError

    shares = Shares(tmp_path)
    shares.pause("member", None)
    now = 100
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: now))
    until = gateway_share.expiry(gateway_share.timestamp(101))
    transaction = shares.transaction

    @contextmanager
    def after_wait(**kwargs):
        nonlocal now
        now = 102
        with transaction(**kwargs) as db:
            yield db

    monkeypatch.setattr(shares, "transaction", after_wait)
    with pytest.raises(ValidationError, match="future"):
        shares.pause("member", until)
    assert shares.paused("member") and shares.paused("member", "codex")


@pytest.mark.parametrize("other_gateway", [False, True])
def test_late_detach_cannot_disown_the_recovered_reader(tmp_path, other_gateway):
    from types import SimpleNamespace

    first = Shares(tmp_path)
    second = Shares(tmp_path) if other_gateway else first
    callbacks = []
    handle = SimpleNamespace(
        turn_id="turn",
        session=SimpleNamespace(thread_id="thread"),
        when_over=callbacks.append,
        error_code="stream_lost",
        closed_by_service=False,
    )
    try:
        first.track("member", "dot", handle)
        first.pause("member", None)
        second.recover("member", handle, None)
        callbacks[0]()
        [row] = first.list()
        assert row["running"] == {"recovered": 1} and not row["unconfirmed"]
        handle.closed_by_service = True
        callbacks[1]()
        [row] = first.list()
        assert not row["running"] and not row["unconfirmed"] and row["last_use_at"]
    finally:
        first.close()
        second.close()


def test_gateway_capability_probe_respects_pause(tmp_path, monkeypatch):
    from test_mcp_compute import server, call, scope
    from unittest.mock import Mock

    d = server(tmp_path, tool_set="workers", bundle=Mock())
    probe = Mock(return_value={})
    monkeypatch.setattr("dot_bridge.agents.AgentTeam.capabilities", probe)
    gateway = http_server.create_http_server(
        d, http_server.HttpGatewayConfig(port=0, principals=http_server.parse_token_specs([TOKEN]))
    )
    try:
        Shares(tmp_path).pause(d.profile_ctx.name, None)
        result, failed = call(d, "bridge_capabilities", http=True, scope=scope("session"), refresh=True)
        assert failed and "gateway_share_limit" in str(result)
        probe.assert_not_called()
        result, failed = call(d, "bridge_capabilities", http=True, scope=scope("session"), slot_only=True)
        assert not failed
        probe.assert_called_once()
    finally:
        gateway.server_close()
        d.close()


def test_warm_unpaused_turn_skips_schema_creation(tmp_path, monkeypatch):
    import sqlite3

    shares = Shares(tmp_path)
    with shares.use("member", "dot"):
        pass
    statements = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    with shares.use("member", "dot"):
        pass
    assert statements and not any(s.startswith("CREATE") for s in statements)


def test_combined_pause_expires_on_one_clock_read(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import gateway_share

    clock = SimpleNamespace(time=lambda: 100)
    monkeypatch.setattr(gateway_share, "time", clock)
    shares = Shares(tmp_path)
    shares.pause("member", 101)
    readings = iter([102])
    clock.time = lambda: next(readings, 99)
    assert shares.list() == []
    assert not shares.paused("member") and not shares.paused("member", "codex")


@pytest.mark.parametrize("admitted", [False, True])
def test_reconcile_claim_after_crash_before_reader_registration(tmp_path, admitted):
    import subprocess
    import sys
    from types import SimpleNamespace

    child = """import os, sys
from pathlib import Path
from dot_bridge import replay
from dot_bridge.gateway_share import Shares
home = Path(sys.argv[1])
receipt = replay.Receipt(home / "receipt.json")
receipt.save(state="submitting", phase="prepared")
with replay.submitting(receipt), Shares(home).use("member", "dot"):
    receipt.dispatch()
    os._exit(27)
"""
    assert subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=30).returncode == 27
    from dot_bridge import replay

    shares = Shares(tmp_path)
    receipt = replay.Receipt(tmp_path / "receipt.json")
    shares.pause("member", None)
    assert shares.list()[0]["unconfirmed"] == 1
    callbacks = []
    handle = SimpleNamespace(
        turn_id="turn",
        session=SimpleNamespace(thread_id="thread"),
        when_over=callbacks.append,
        error_code=None,
        closed_by_service=True,
    )
    try:
        shares.recover("member", handle if admitted else None, receipt)
        [row] = shares.list()
        assert row["unconfirmed"] == 0
        assert row["running"] == ({"recovered": 1} if admitted else {})
        for finish in callbacks:
            finish()
        assert not shares.list()[0]["running"]
    finally:
        shares.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file creation modes")
def test_first_pause_creates_a_private_share_database(tmp_path):
    from stat import S_IMODE

    shares = Shares(tmp_path)
    previous = os.umask(0o022)
    try:
        shares.pause("member", None)
    finally:
        os.umask(previous)
    assert S_IMODE(shares.path.stat().st_mode) == 0o600


def test_an_unreadable_share_directory_never_admits(tmp_path, monkeypatch):
    from dot_bridge.errors import BridgeError

    shares = Shares(tmp_path)
    shares.pause("member", None)
    stat = type(tmp_path).stat

    def inaccessible(path, *args, **kwargs):
        if path == shares.path:
            raise PermissionError("denied")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), "stat", inaccessible)
    with pytest.raises(BridgeError, match="access"):
        with shares.use("member", "dot"):
            pytest.fail("paused turn was admitted")


def test_paused_model_discovery_makes_no_service_calls(tmp_path):
    h = Harness(tmp_path)
    try:
        Shares(h.home).pause("default", None)
        response = h.get("/v1/models")
        assert response.status_code == 429 and response.json()["error"]["code"] == "gateway_share_limit"
        h.bundle.backend.list_dots.assert_not_called()
        h.bundle.backend.get_wham_models.assert_not_called()
    finally:
        h.stop()


def test_paused_gateway_mcp_model_discovery_makes_no_service_calls(tmp_path):
    from test_mcp_compute import server, call, scope
    from unittest.mock import MagicMock

    bundle = MagicMock()
    d = server(tmp_path, tool_set="legacy", bundle=bundle)
    gateway = http_server.create_http_server(
        d, http_server.HttpGatewayConfig(port=0, principals=http_server.parse_token_specs([TOKEN]))
    )
    try:
        Shares(tmp_path).pause(d.profile_ctx.name, None)
        result, failed = call(d, "dot_models", http=True, scope=scope("session"))
        assert failed and "gateway_share_limit" in str(result)
        bundle.backend.get_wham_models.assert_not_called()
    finally:
        gateway.server_close()
        d.close()


def test_repeating_a_pause_keeps_its_original_restoration(tmp_path):
    shares = Shares(tmp_path)
    shares.set("account", "member", 2, None)
    for _ in range(2):
        shares.pause("member", None)
    shares.resume("member")
    assert shares.list() == [dict(account="member", max=2, until=None)]


def test_unpaused_gateway_turn_needs_no_share_transaction(tmp_path, monkeypatch):
    import sqlite3

    h = Harness(tmp_path)
    submissions = []

    def answer(thread, turn, text):
        submissions.append(turn)
        return [done(thread, turn)]

    h.asb.script = answer
    shares = h.server.state.shares
    calls = []
    original = sqlite3.connect

    def connect(path, *args, **kwargs):
        if shares.path.name in str(path):
            calls.append(path)
        return original(path, *args, **kwargs)

    def send(thread):
        return h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "work"}, {"thread-id": thread})

    try:
        monkeypatch.setattr(sqlite3, "connect", connect)
        assert send("first").status_code == 200
        assert send("second").status_code == 200
        assert len(submissions) == 2
        assert not calls
        admin = Shares(h.home)
        admin.pause("default", None)
        assert admin.list()[0]["last_use_at"]
        assert send("closed").status_code == 429
        assert len(submissions) == 2
    finally:
        h.stop()


def test_pause_imports_mapped_claim_after_crash(tmp_path):
    import subprocess
    import sys

    child = """import os, sys
from pathlib import Path
from dot_bridge.gateway_share import Shares
shares = Shares(Path(sys.argv[1]), serving=True)
with shares.use("member", "dot"):
    pass
with shares.use("member", "dot"):
    os._exit(17)
"""
    assert subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=30).returncode == 17
    admin = Shares(tmp_path)
    admin.pause("member", None)
    [row] = admin.list()
    assert row["unconfirmed"] == 1 and row["last_use_at"]


def test_share_grant_uses_serving_token_ids(tmp_path, capsys):
    token_file = tmp_path / "friend.token"
    token_file.write_text("# ignored\n" + TOKEN + "\npinned=another-example\n", encoding="utf-8-sig")
    argv = ["--codex-home", str(tmp_path), "--json", "gateway", "share", "grant", "--token-file", str(token_file)]
    assert cli.main(argv) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"principals": [p.principal_id for p in http_server.load_token_file(token_file)]}
    assert TOKEN not in output.out + output.err and "another-example" not in output.out + output.err


def test_doctor_reports_the_same_pauses_as_status(tmp_path, capsys):
    Shares(tmp_path).pause("member", None, "codex")
    base = ["--codex-home", str(tmp_path), "--json"]
    cli.main(base + ["doctor", "--local-only"])
    report = json.loads(capsys.readouterr().out)
    assert cli.main(base + ["gateway", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert report["gateway_pauses"] == status["gateway_pauses"]


def test_profile_quota_skips_paused_usage(tmp_path, capsys, monkeypatch):
    from conftest import write_auth_json
    from unittest.mock import Mock

    write_auth_json(tmp_path)
    Shares(tmp_path).pause(tmp_path.name, None, "dot")
    snapshot = Mock(side_effect=AssertionError("asked a paused account"))
    monkeypatch.setattr(cli.QuotaInspector, "snapshot", snapshot)
    assert cli.main(["--codex-home", str(tmp_path), "--json", "quota", "--all-profiles"]) == 0
    rows = json.loads(capsys.readouterr().out)["profiles"]
    [row] = [item for item in rows if item["profile"] == tmp_path.name]
    assert row["codex_error"] == "gateway_share_limit"
    assert "worker_usage" in row["dot"]
    snapshot.assert_not_called()


def test_one_paused_profile_keeps_local_quota(tmp_path, capsys, monkeypatch):
    from conftest import write_auth_json
    from unittest.mock import Mock

    write_auth_json(tmp_path)
    Shares(tmp_path).pause(tmp_path.name, None, "codex")
    snapshot = Mock(side_effect=AssertionError("asked a paused account"))
    monkeypatch.setattr(cli.QuotaInspector, "snapshot", snapshot)
    assert cli.main(["--codex-home", str(tmp_path), "--json", "quota"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["codex_error"] == "gateway_share_limit" and "worker_usage" in report["dot"]
    snapshot.assert_not_called()


def test_live_doctor_explains_a_paused_probe(tmp_path, monkeypatch, capsys):
    from dot_bridge import network_health
    from unittest.mock import Mock

    Shares(tmp_path).pause(tmp_path.name, None, "dot")
    monkeypatch.setattr(network_health, "sample", lambda *a, **kw: dict(issues=[], advisories=[]))
    listing = Mock(side_effect=AssertionError("live check during pause"))
    monkeypatch.setattr(cli.DotsBackendClient, "list_dots", listing)
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--live", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["live_ping"]["code"] == "gateway_share_limit"
    listing.assert_not_called()


def test_pool_turn_checks_share_file_once_per_admission(tmp_path, monkeypatch):
    from dot_bridge.gateway_share import CODEX

    admin = Shares(tmp_path / "codex")
    admin.set(*CODEX, 2, None)
    h = Harness(tmp_path)
    try:
        shares = h.server.state.shares
        stat = type(tmp_path).stat
        reads = []

        def counted(path, *args, **kwargs):
            if path == shares.path:
                reads.append(path)
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(type(tmp_path), "stat", counted)
        assert not shares.paused("a", "codex")
        shares.admit([CODEX], "first", run="one", account="a")
        with shares.use("a", "codex"):
            pass
        shares.end("one", True)
        assert len(reads) <= 1
        admin.pause("a", None)
        assert shares.paused("a", "codex")
    finally:
        h.stop()


def test_uncapped_pool_checks_open_members_without_writer(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    try:
        shares = h.server.state.shares
        with monkeypatch.context() as patch:
            patch.setattr(shares, "transaction", lambda: pytest.fail("extra share writer"))
            assert shares.closed("account", "member") is None
            shares.require_usage_read("member")
        admin = Shares(h.home)
        admin.set("account", "member", 0, None)
        assert shares.closed("account", "member")
        admin.remove("account", "member")
        assert shares.closed("account", "member") is None
    finally:
        h.stop()


@pytest.mark.skipif(not hasattr(os, "posix_fallocate"), reason="requires filesystem space reservation")
def test_activity_storage_fits_before_a_turn_is_admitted(tmp_path, monkeypatch):
    from dot_bridge import gateway_share

    # Reject any sparse mapped file, as its first write could fail after admission.
    map_file = gateway_share.mmap.mmap

    def reserved(fd, size):
        info = os.fstat(fd)
        assert info.st_blocks * 512 >= info.st_size
        return map_file(fd, size)

    shares = Shares(tmp_path, serving=True)
    with monkeypatch.context() as patch:
        patch.setattr(gateway_share.mmap, "mmap", reserved)
        shares.start()
    assert shares._mapped is not None
    shares.close()


@pytest.mark.parametrize("stage", ["reserve", "map"])
def test_failed_activity_file_keeps_database_admission_available(tmp_path, monkeypatch, stage):
    import errno

    from dot_bridge import gateway_share

    if stage == "reserve" and not hasattr(os, "posix_fallocate"):
        pytest.skip("filesystem has no separate allocation step")

    def full(*args):
        raise OSError(errno.ENOSPC, "No space for the activity file")

    shares = Shares(tmp_path, serving=True)
    try:
        with monkeypatch.context() as patch:
            if stage == "reserve":
                patch.setattr(os, "posix_fallocate", full)
            else:
                patch.setattr(gateway_share.mmap, "mmap", full)
            shares.start()
            with shares.use("member", "dot"):
                admin = Shares(tmp_path)
                admin.pause("member", None)
                assert admin.list()[0]["running"] == {"dot": 1}
            assert not list(shares.path.parent.glob("*.activity"))
        admin.resume("member")
        with shares.use("member", "dot"):
            assert shares._mapped is not None
    finally:
        shares.close()
