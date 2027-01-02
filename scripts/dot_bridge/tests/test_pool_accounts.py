# SPDX-License-Identifier: 0BSD
"""Accounts of a pool that the operator closes, fills or combines from several workspaces while workers run."""

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_limit_wait import (  # noqa: F401
    CAP,
    PATH,
    clients,
    clock,
    completed,
    h,
    held,
    never_idle,
    person,
    pooled,
    until,
    waits,
)
from test_provider_bridge import EXEC_INPUT, follow_up
from test_worker_plane import tool_req

from dot_bridge import auth, dot_limits
from dot_bridge.gateway_share import Shares
from dot_bridge.profiles import ProfileContext, ProfileInfo, foreground_pool, load_dot_pool


def probes(served, name):
    return [s for s in served if s[:2] == (name, "test")]


def test_a_closed_account_gets_no_test_turn_before_its_time(h, clock, monkeypatch, tmp_path):  # noqa: F811
    """A test turn would open the 24 hours of the account early."""
    clock.return_value = now = time.time()
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited.update(a=True, b=True)
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        end = time.time() + 3
        Shares(h.home).set("account", "b", 0, end)
        limited["b"] = False
        clock.return_value = now + 620  # The next check of both accounts is due.
        until(lambda: probes(served, "a"))
        while time.time() < end - 0.3:
            assert not probes(served, "b") and not reply.done()
            time.sleep(0.05)
        assert completed(reply.result(15))["output_text"] == "DONE"
    assert len(probes(served, "b")) == 1 and served[-1] == ("b", "turn", False)


def test_a_new_request_does_not_test_a_closed_account(h, clock, monkeypatch, tmp_path):  # noqa: F811
    clock.return_value = now = time.time()
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited["a"] = True
    assert completed(h.post(PATH, CAP["body"], person(1)))["output_text"] == "DONE"
    assert dot_limits.member_evidence(tmp_path / "a")["count"]
    Shares(h.home).set("account", "a", 0, None)
    clock.return_value = now + 620
    assert completed(h.post(PATH, CAP["body"], person(2)))["output_text"] == "DONE"
    assert not probes(served, "a") and served[-1][0] == "b"


@pytest.mark.parametrize("managed", [False, True])
def test_a_request_waits_for_a_place(h, clock, monkeypatch, tmp_path, managed):  # noqa: F811
    never_idle(monkeypatch)
    from provider_harness import TOKEN
    from dot_bridge import gateway

    instance = "a" * 32
    if managed:
        h.config["instance"] = instance

    def status():
        if managed:
            return gateway._probe(h.server.server_address[1], TOKEN, instance)
        return h.get("/healthz").json()

    clock.return_value = time.time()
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.1, raising=False)
    _, served = pooled(h, monkeypatch, tmp_path)
    shares = Shares(h.home)
    shares.set("account", "a", 1, None)
    shares.set("account", "b", 1, None)
    for number in (1, 2):
        assert completed(h.post(PATH, CAP["body"], person(number)))["output_text"] == "DONE"
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(3))
        held(h, reply)
        row = until(
            lambda: next(
                (r for r in map(json.loads, h.log_path.read_text().splitlines()) if r.get("event") == "limit_wait"),
                None,
            )
        )
        assert row["reason"] == "account_full"
        # Each time it asks for a place again, the request leaves the list for a moment.
        queue = until(lambda: status().get("limit_wait"))
        assert queue["next_try"] and queue["reasons"] == {"account_full": 1}
        assert datetime.fromisoformat(row["retry_at"]).timestamp() > time.time()
        time.sleep(0.5)
        assert not reply.done() and len(served) == 2
        shares.set("account", "b", 2, None)
        assert completed(reply.result(15))["output_text"] == "DONE"
    assert [s[0] for s in served].count("b") == 2
    assert until(lambda: any(row.get("placement_reason") for row in h.log(3)))
    if managed:
        assert " to b: " in status()["last_placement"]


def test_a_conversation_that_lost_its_place_goes_on_elsewhere(h, clock, monkeypatch, tmp_path):  # noqa: F811
    """A worker can be busy with one long command while the operator closes its account."""
    clock.return_value = time.time()
    _, served = pooled(h, monkeypatch, tmp_path)
    shares = Shares(h.home)
    shares.set("account", "b", 0, None)
    first = completed(h.post(PATH, CAP["body"], person(1)))
    shares.remove("account", "b")
    shares.set("account", "a", 0, None)
    with closing(sqlite3.connect(shares.path)) as db, db:
        db.execute("UPDATE visits SET seen=seen-1000")
    message = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go on"}]}
    body = CAP["body"] | {"input": [*CAP["body"]["input"], *first["output"], message]}
    headers = json.loads(json.dumps(person(1)).replace('"turn_id": "', '"turn_id": "next-'))
    assert completed(h.post(PATH, body, headers))["output_text"] == "DONE"
    assert [s[0] for s in served] == ["a", "b"]


@pytest.mark.parametrize("closed", ["", "for some hours", "without an end"])
@pytest.mark.parametrize("others", ["open", "open later", "limited until later"])
def test_a_tool_result_for_a_limited_account_goes_on_elsewhere(h, clock, monkeypatch, tmp_path, others, closed):  # noqa: F811
    """The limit came while a worker ran a command. It then waited a day, although another account was free.

    `closed`: the time of the limit is over, but the operator closed the account, so nobody tests it."""
    clock.return_value = now = time.time()
    limited, served = pooled(h, monkeypatch, tmp_path)
    shares, answer = Shares(h.home), h.asb.script

    def script(thread, turn, text):
        events = answer(thread, turn, text)
        if served[-1] != ("a", "turn", False):
            return events
        return [tool_req(thread, turn, f"r-{turn}", "exec", {"input": EXEC_INPUT}, ns="local__functions")]

    h.asb.script = script
    shares.set("account", "b", 0, None)
    call = completed(h.post(PATH, CAP["body"], person(1)))["output"][-1]
    limited["a"] = True
    a = tmp_path / "a"
    dot_limits._record(a, dot_limits.WORKER, dot_limits.scope(a), now, source="worker")
    b = tmp_path / "b"
    if others == "limited until later":
        hint = datetime.fromtimestamp(now + 1200).strftime("Try again at %H:%M")
        dot_limits._record(b, dot_limits.WORKER, dot_limits.scope(b), now, source="worker", hint=hint)
        assert dot_limits.blocked(dot_limits.member_evidence(b))
        limited["b"] = True
    if closed:
        shares.set("account", "a", 0, now + 9000 if closed == "for some hours" else None)
        clock.return_value = now + 620
        assert dot_limits.member_evidence(a)["probe_due"]
    shares.remove("account", "b")
    if others == "open later":
        shares.set("account", "b", 0, time.time() + 2)
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, follow_up(CAP["body"], call, "result"), person(1))
        if others == "limited until later":
            held(h, reply)
            limited["b"] = False
            clock.return_value = now + 1300
        assert completed(reply.result(15))["output_text"] == "DONE"
    if not closed and others == "limited until later":
        return  # Both limits are over, and its own account comes first.
    assert [s for s in served if s[1] == "turn"] == [("a", "turn", False), ("b", "turn", False)]
    assert not closed or not probes(served, "a")


@pytest.mark.parametrize("own", ["closed", "full"])
@pytest.mark.parametrize("others", ["open", "open later"])
def test_a_tool_result_that_lost_its_place_goes_on_elsewhere(h, clock, monkeypatch, tmp_path, own, others):  # noqa: F811
    """The command took so long that the conversation lost its place. No limit is known at its account."""
    clock.return_value = time.time()
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.1)
    _, served = pooled(h, monkeypatch, tmp_path)
    shares, answer = Shares(h.home), h.asb.script

    def script(thread, turn, text):
        events = answer(thread, turn, text)
        if served[-1] != ("a", "turn", False):
            return events
        return [tool_req(thread, turn, f"r-{turn}", "exec", {"input": EXEC_INPUT}, ns="local__functions")]

    h.asb.script = script
    shares.set("account", "b", 0, None)
    call = completed(h.post(PATH, CAP["body"], person(1)))["output"][-1]
    shares.set("account", "a", int(own == "full"), None)
    with shares.transaction() as db:
        db.execute("DELETE FROM visits WHERE kind='account'")
        if own == "full":
            db.execute("INSERT INTO visits VALUES('account','a','somebody else',?)", (time.time(),))
    shares.set("account", "b", 0, time.time() + 2) if others == "open later" else shares.remove("account", "b")
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, follow_up(CAP["body"], call, "result"), person(1))
        assert completed(reply.result(15))["output_text"] == "DONE"
    assert [s for s in served if s[1] == "turn"] == [("a", "turn", False), ("b", "turn", False)]
    if others == "open later":
        [row] = [r for r in map(json.loads, h.log_path.read_text().splitlines()) if r.get("event") == "limit_wait"]
        assert row["conv"] and row["waits_for"] == [0, 1]
        assert row["error_code"] == "gateway_share_limit" and row["reason"].startswith("account_")


@pytest.mark.parametrize("reader", ["here", "in another process", "in another process, no interrupt"])
def test_the_old_turn_ends_when_its_tool_result_moves(h, clock, monkeypatch, tmp_path, reader):  # noqa: F811
    """Its timer went on. The first worker was told that the call had timed out, although it had succeeded."""
    clock.return_value = now = time.time()
    from dot_bridge import asb, worker_plane

    turn_clock = Mock(return_value=time.monotonic())
    monkeypatch.setattr(worker_plane, "AsbTurnDriver", partial(asb.AsbTurnDriver, clock=turn_clock))
    # This turn emits a single tool call, so it needs no batching interval.
    monkeypatch.setattr(asb, "TOOL_SETTLE_S", 0)
    h.tool_deadline_s = 3
    limited, served = pooled(h, monkeypatch, tmp_path)
    shares, answer = Shares(h.home), h.asb.script

    def script(thread, turn, text):
        events = answer(thread, turn, text)
        if served[-1] != ("a", "turn", False):
            return events
        return [tool_req(thread, turn, f"r-{turn}", "exec", {"input": EXEC_INPUT}, ns="local__functions")]

    h.asb.script = script
    shares.set("account", "b", 0, None)
    call = completed(h.post(PATH, CAP["body"], person(1)))["output"][-1]
    pool, old = next((p, s) for p in h.pools for s in p._sessions.values() if s.awaiting_tools)
    thread, driver = old.thread_id, old._turn._driver
    if reader != "here":
        # Another gateway of this home reads the turn. This one knows only the records on the disk.
        pool._sessions.clear()
        for state in h.server.state.bridge._states.values():
            state.store._bindings.clear()
    if reader.endswith("no interrupt"):
        monkeypatch.setattr(h.asb, "interrupt_turn", Mock(side_effect=OSError("offline")))
    limited["a"] = True
    a = tmp_path / "a"
    dot_limits._record(a, dot_limits.WORKER, dot_limits.scope(a), now, source="worker")
    shares.remove("account", "b")
    shares.set("account", "a", 1, None)
    with clients(h, 2) as executor:
        twice = [
            executor.submit(h.post, PATH, follow_up(CAP["body"], call, "unique-result"), person(1)) for _ in range(2)
        ]
        assert [completed(r.result(15))["output_text"] for r in twice] == ["DONE", "DONE"]
    assert [s[:2] for s in served] == [("a", "turn"), ("b", "turn")]
    assert sum("unique-result" in str(message["text"]) for message in h.asb.added) == 1
    if reader != "in another process, no interrupt":
        assert h.asb.interrupts == [driver.turn_id]  # The service has ended the turn, wherever its reader is.
        until(lambda: driver.status in ("interrupted", "failed"))
    turn_clock.return_value += h.tool_deadline_s + 1
    until(lambda: driver.status in ("interrupted", "failed"))
    assert not h.asb.responses, "the first worker got a second answer to its call"
    if reader == "here":
        until(lambda: thread in h.asb.archived)
        assert thread not in {s.thread_id for p in h.pools for s in p._sessions.values()}
    # The place of the conversation at the first account is free.
    shares.admit([("account", "a")], "somebody else")


def test_who_waits_longest_gets_the_next_place(h, clock, monkeypatch, tmp_path):  # noqa: F811
    """A waiting request lost three places in a row to clients that came later."""
    never_idle(monkeypatch)
    from dot_bridge import gateway_share

    clock.return_value = time.time()
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=clock))
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.4)
    _, served = pooled(h, monkeypatch, tmp_path)
    shares, order = Shares(h.home), []
    shares.set("account", "a", 0, None)
    shares.set("account", "b", 1, None)
    assert completed(h.post(PATH, CAP["body"], person(1)))["output_text"] == "DONE"

    def ask(number):
        reply = completed(h.post(PATH, CAP["body"], person(number)))
        order.append(number)
        return reply["output_text"]

    with clients(h, 4) as executor:
        replies = [executor.submit(ask, 2)]
        until(lambda: waits(h).get("waiting") == 1)
        for number in (3, 4, 5):
            clock.return_value += gateway_share.ACTIVE + 1  # One place opens, and at this moment a new client comes.
            replies.append(executor.submit(ask, number))
            until(lambda count=number - 2: len(order) == count, 12)
            until(lambda: waits(h).get("waiting") == 1)
        clock.return_value += gateway_share.ACTIVE + 1
        assert [r.result(15) for r in replies] == ["DONE"] * 4
    assert order == [2, 3, 4, 5]


def test_a_client_that_left_holds_nobody_up(h, clock, monkeypatch, tmp_path):  # noqa: F811
    never_idle(monkeypatch)
    import httpx
    from provider_harness import TOKEN

    clock.return_value = time.time()
    pooled(h, monkeypatch, tmp_path)
    shares = Shares(h.home)
    shares.set("account", "a", 0, None)
    shares.set("account", "b", 1, None)
    assert completed(h.post(PATH, CAP["body"], person(1)))["output_text"] == "DONE"
    headers = {"Authorization": f"Bearer {TOKEN}", **person(2)}
    with httpx.stream("POST", h.base + PATH, json=CAP["body"], headers=headers, timeout=10) as reply:
        lines = reply.iter_lines()  # Without a name it would be closed at once, and the connection with it.
        next(lines)
        until(lambda: waits(h).get("waiting") == 1)
    until(lambda: not waits(h))
    shares.set("account", "b", 2, None)
    began = time.monotonic()
    assert completed(h.post(PATH, CAP["body"], person(3)))["output_text"] == "DONE"
    assert time.monotonic() - began < 5


def test_the_order_holds_over_two_gateways_of_one_home(tmp_path, monkeypatch):
    """During a restart the old process still holds its waiting requests."""
    from dot_bridge import gateway_share

    old, new, place = Shares(tmp_path), Shares(tmp_path), ("account", "a")
    old.set(*place, 1, None)
    old.wait([place], "first", 10.0)
    new.wait([place], "second", 20.0)
    for late in ("second", "third"):
        with pytest.raises(gateway_share.ShareLimit) as refused:
            new.admit([place], late)
        assert refused.value.retry_after <= gateway_share.SILENT
    old.admit([place], "first")
    new.leave(place, "first")
    with pytest.raises(gateway_share.ShareLimit):
        old.admit([place], "third")
    # A process that ended gives no sign of life any more.
    now = gateway_share.monotonic()
    monkeypatch.setattr(gateway_share, "monotonic", lambda: now + gateway_share.SILENT + 1)
    old.admit([place], "third")


def test_the_gateway_has_a_place_for_each_slot(h, clock, monkeypatch, tmp_path):  # noqa: F811
    h.config["pool_slots"] = 20
    pooled(h, monkeypatch, tmp_path)
    assert h.server.state.concurrency_sem._value == 40


@pytest.mark.parametrize("split_catalog", [False, True])
def test_a_pool_lists_the_models_of_its_members(h, clock, monkeypatch, tmp_path, split_catalog):  # noqa: F811
    """The home of the gateway has no sign-in. Without a list, no machine and no client can start work."""
    models = h.bundle.backend.get_wham_models.return_value
    h.bundle.backend.get_wham_models.return_value = {"models": []}
    pooled(h, monkeypatch, tmp_path)
    for index, name in enumerate(("a", "b")):
        bundle = h.dispatcher._get_clients(SimpleNamespace(codex_home=tmp_path / name))
        member_models = {"models": models["models"][index::2]} if split_catalog else models
        bundle.backend.get_wham_models = Mock(return_value=member_models)
    get_rows = h.server.state.catalog.rows

    def rows(backend, home, *args):
        offered, source = get_rows(backend, home, *args)
        return offered, "live_stale" if split_catalog and home == tmp_path / "b" else source

    monkeypatch.setattr(h.server.state.catalog, "rows", rows)
    response = h.get("/v1/codex/models")
    assert response.headers["x-dot-bridge-catalog-source"] == ("live_stale" if split_catalog else "live")
    found = response.json()["models"]
    assert [row["slug"] for row in found][:2] == [row["slug"] for row in models["models"]]


@pytest.fixture
def seats(tmp_path, monkeypatch):
    """Three accounts: two seats of one workspace, and one with a workspace of its own."""
    places = {"one": "team", "two": "team", "three": "alone"}

    def creds(home, **_):
        claims = SimpleNamespace(chatgpt_account_id=places[home.name], chatgpt_user_id="user-" + home.name)
        return SimpleNamespace(account_id=places[home.name], claims=claims)

    monkeypatch.setattr(auth, "load_auth_file", creds)
    monkeypatch.setattr(auth.AuthManager, "read", lambda self, **_: creds(self.codex_home))
    profiles = tuple(ProfileInfo(name, tmp_path / name) for name in places)
    for profile in profiles:
        profile.codex_home.mkdir()
    return ProfileContext("gateway", tmp_path, "test", allow_cross_profile=True, discovered=profiles)


def test_a_pool_takes_accounts_of_several_workspaces(seats):
    config = foreground_pool(seats, ["one", "two", "three"], "bearer")
    assert len({member.account for member in config.members}) == 3
    assert load_dot_pool(seats, config.id) == config
    entry = json.loads((seats.codex_home / ".dot_bridge" / "dot-pools.json").read_text())[0]
    assert entry["member_key"] == "user" and entry["share_history"] is True


def test_request_waits_for_timed_reopening_beside_indefinite_closure(h, clock, monkeypatch, tmp_path):  # noqa: F811
    from dot_bridge import gateway_share

    now = time.time()
    clock.return_value = now
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=clock))
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.01)
    _, served = pooled(h, monkeypatch, tmp_path)
    shares = Shares(h.home)
    shares.set("account", "a", 0, None)
    shares.set("account", "b", 0, now + 120)
    with clients(h) as pool:
        reply = pool.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        assert not served
        clock.return_value = now + 120
        assert completed(reply.result(5))["output_text"] == "DONE"
    assert served == [("b", "turn", False)]


@pytest.mark.parametrize("all_out", [False, True])
def test_status_and_doctor_name_a_signed_out_member(tmp_path, monkeypatch, capsys, all_out):
    from conftest import write_auth_json

    from dot_bridge import cli, gateway
    from dot_bridge.pool import DotPool
    from dot_bridge.profiles import MANAGED_PRINCIPAL, resolve_profile

    for name in ("home", "a", "b"):
        write_auth_json(tmp_path / name, account_id="acct-" + name, user_id="user-" + name)
    home = tmp_path / "home"
    (home / ".dot_bridge").mkdir()
    entry = dict(id="team", members=["a", "b"], principals=[MANAGED_PRINCIPAL], share_history=True)
    (home / ".dot_bridge" / "dot-pools.json").write_text(json.dumps([entry]))
    known = tmp_path / "profiles.json"
    known.write_text(json.dumps({"profiles": {n: {"codexHomeDir": str(tmp_path / n)} for n in ("a", "b")}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(known))
    DotPool(load_dot_pool(resolve_profile(codex_home=home), "team"))
    assert {m["state"] for m in gateway._pool_status(home, "team")["members"]} == {"unknown"}
    if all_out:
        (tmp_path / "a" / "auth.json").unlink()
    (tmp_path / "b" / "auth.json").unlink()
    first, second = gateway._pool_status(home, "team")["members"]
    assert (first["state"], second["state"]) == ("signed_out" if all_out else "unknown", "signed_out")
    assert ("next_step" in first) == all_out and str(tmp_path / "b") in second["next_step"]
    cli.main(["--codex-home", str(home), "doctor", "--local-only", "--json"])
    advice = [a for a in json.loads(capsys.readouterr().out)["advisories"] if a.startswith("Pool member")]
    assert len(advice) == (2 if all_out else 1)
    for name in "ab" if all_out else "b":
        assert any(a.startswith(f"Pool member {name} is signed out.") and "Run `" in a for a in advice)
    if all_out:
        assert all("other members serve" not in a for a in advice)


@pytest.mark.parametrize("warm,closing", [(False, False), (True, False), (True, True)])
def test_voluntary_move_needs_no_catalog_fetch(h, clock, monkeypatch, tmp_path, warm, closing):  # noqa: F811
    from dot_bridge.placement import Window

    clock.return_value = time.time()
    _, served = pooled(h, monkeypatch, tmp_path)
    state = h.server.state
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.05)
    monkeypatch.setattr(
        state.dot_pool._observations,
        "read",
        lambda m, *_: ([Window(time.time() + 3600, 0.95 if m.profile.name == "a" else 0, 10000)], [1000]),
    )
    shares = Shares(h.home)
    for member in state.dot_pool.config.members:
        shares.set("account", member.profile.name, 0, time.time() + 60)
    user = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "begin"}]}
    body = {"model": CAP["body"]["model"], "stream": True, "input": [user]}
    headers = {"thread-id": "local-conversation"}
    with clients(h) as executor:
        first = executor.submit(h.post, PATH, body, headers)
        held(h, first)
        shares.remove("account", "a")
        answer = completed(first.result(15))
    shares.remove("account", "b")
    monkeypatch.setattr(dot_limits, "member_evidence", lambda home: dict(state="served", count=0))
    catalog = state.catalog
    if warm:
        for path, _, version in list(catalog._rows):
            if path == str(tmp_path / "a"):
                catalog.rows(h.bundle.backend, tmp_path / "b", version)
    fetches = []
    fetch = catalog._fetch

    def counted(backend, home, *args):
        fetches.append(home)
        return fetch(backend, home, *args)

    monkeypatch.setattr(catalog, "_fetch", counted)
    if closing:
        # This conversation visited the destination before. The operator closes it after
        # verification, just as this optional move arrives to renew the old visit.
        with shares.transaction() as db:
            [(visit,)] = db.execute("SELECT conversation FROM visits WHERE kind='account' AND name='a'")
        shares.admit([("account", "b")], visit)
        admit = Shares.admit

        def close_before_admission(store, subjects, conversation, **options):
            if ("account", "b") in subjects:
                shares.set("account", "b", 0, None)
            return admit(store, subjects, conversation, **options)

        monkeypatch.setattr(Shares, "admit", close_before_admission)
    follow = body | {"input": [user, *answer["output"], user]}
    assert completed(h.post(PATH, follow, headers))["output_text"] == "DONE"
    assert tmp_path / "b" not in fetches
    assert [name for name, kind, _ in served if kind == "turn"] == ["a", "b" if warm and not closing else "a"]


def test_pause_finishes_pending_tool_on_original_account(h, clock, monkeypatch, tmp_path):  # noqa: F811
    _, served = pooled(h, monkeypatch, tmp_path)
    shares, answer = Shares(h.home), h.asb.script

    def script(thread, turn, text):
        answer(thread, turn, text)
        return [tool_req(thread, turn, f"r-{turn}", "exec", {"input": EXEC_INPUT}, ns="local__functions")]

    h.asb.script = script
    call = completed(h.post(PATH, CAP["body"], person(1)))["output"][-1]
    shares.pause(served[0][0], None)
    assert shares.list()[0]["running"] == {"dot": 1}
    h.asb.script = answer
    assert completed(h.post(PATH, follow_up(CAP["body"], call, "result"), person(1)))["output_text"] == "DONE"
    assert len(served) == 1 and h.service.count("tool") == 1
    assert not shares.list()[0]["running"] and shares.list()[0]["last_use_at"]


def test_indefinite_pause_of_every_account_ends_limit_wait(h, clock, monkeypatch, tmp_path):  # noqa: F811
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited.update(a=True, b=True)
    with clients(h) as workers:
        reply = workers.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        before = list(served)
        for name in ("a", "b"):
            Shares(h.home).pause(name, None)
        until(reply.done, 60)
        assert "paused" in reply.result().text
        assert served == before


def test_signed_out_member_cannot_strand_a_waiter_when_last_member_pauses(h, clock, monkeypatch, tmp_path):  # noqa: F811
    limited, served = pooled(h, monkeypatch, tmp_path)
    limited.update(a=True, b=True)
    with clients(h) as workers:
        reply = workers.submit(h.post, PATH, CAP["body"], person(1))
        held(h, reply)
        before = list(served)
        (tmp_path / "b" / "auth.json").unlink()
        bundle = h.dispatcher._get_clients(SimpleNamespace(codex_home=tmp_path / "b"))
        bundle.backend.auth.read.side_effect = auth.AuthError("No sign-in.")
        Shares(h.home).pause("a", None)
        until(reply.done, 6)
        assert "paused" in reply.result().text and served == before


def test_picker_fetches_from_open_members_only(h, clock, monkeypatch, tmp_path):  # noqa: F811
    models = h.bundle.backend.get_wham_models.return_value
    h.bundle.backend.get_wham_models.return_value = {"models": []}
    pooled(h, monkeypatch, tmp_path)
    backends = [h.dispatcher._get_clients(SimpleNamespace(codex_home=tmp_path / name)).backend for name in "ab"]
    for backend in backends:
        backend.get_wham_models = Mock(return_value=models)
    Shares(h.home).pause("a", None)
    response = h.get("/v1/codex/models")
    assert response.status_code == 200 and response.json()["models"]
    backends[0].get_wham_models.assert_not_called()
    backends[1].get_wham_models.assert_called_once()


def test_raised_account_cap_wakes_the_queue_before_the_old_recheck(h, clock, monkeypatch, tmp_path):  # noqa: F811
    never_idle(monkeypatch)
    clock.return_value = time.time()
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 60)
    _, served = pooled(h, monkeypatch, tmp_path)
    shares = Shares(h.home)
    for name in ("a", "b"):
        shares.set("account", name, 1, None)
    for n in (1, 2):
        assert completed(h.post(PATH, CAP["body"], person(n)))["output_text"] == "DONE"
    with clients(h) as executor:
        waiting = executor.submit(h.post, PATH, CAP["body"], person(3))
        held(h, waiting)
        shares.set("account", "b", 2, None)
        assert completed(waiting.result(30))["output_text"] == "DONE"
    assert served[-1][0] == "b"
