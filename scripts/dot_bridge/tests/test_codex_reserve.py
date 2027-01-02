# SPDX-License-Identifier: 0BSD
"""A pool gives named models Codex credits: only on request, only up to a number, and never instead of Dot credits."""

import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from provider_harness import ANSWER_S
from test_limit_wait import PATH, clock, h, never_idle, pooled, until  # noqa: F401
from test_worker_plane import done, notif, tool_req

from dot_bridge import cli, codex_limits, gateway, replay
from dot_bridge.asb import RPC_METHODS
from dot_bridge.errors import BridgeError
from dot_bridge.gateway_share import CODEX, Shares
from dot_bridge.machine_link import read_json

CODEX_MODEL, DOT_MODEL = "gpt-6.3-astra", "gpt-6.2-sol"


def quota_end(thread, turn):
    error = {"codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"}, "message": "limit"}
    return [notif("turnCompleted", threadId=thread, turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": error})]


@pytest.fixture
def reserve(h, clock, monkeypatch, tmp_path):  # noqa: F811
    """Two accounts. `turns`: (account, credits) of each turn. `full`: accounts whose Codex window is full."""
    h.config.update(allow_codex_credits=True, codex_models=(CODEX_MODEL,), force_plane=None)
    limited, _ = pooled(h, monkeypatch, tmp_path)
    turns, full, names = [], set(), {}
    for name in ("a", "b"):
        bundle = h.dispatcher._get_clients(SimpleNamespace(codex_home=tmp_path / name))
        bundle.quota.after_refusal = Mock(return_value=None)
    prewarm, build = h.asb.prewarm, h.config["worker_pool_factory"]
    started = set()

    def fresh(**kw):
        reply = prewarm(**kw)
        started.add(reply["thread"]["id"])
        return reply

    def factory(ctx, bundle):
        workers = build(ctx, bundle)
        acquire = workers.acquire

        def named(*args, **kwargs):
            session = acquire(*args, **kwargs)
            names[session.thread_id] = ctx.name
            return session

        workers.acquire = named
        return workers

    def script(thread, turn, text):
        credits = "codex" if thread in started else "dot"
        turns.append((names[thread], credits))
        if credits == "codex" and names[thread] in full or credits == "dot" and limited[names[thread]]:
            return quota_end(thread, turn)
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="OK", itemId="m"),
            done(thread, turn),
        ]

    h.asb.prewarm, h.asb.script = fresh, script
    h.config["worker_pool_factory"] = factory
    h.stop()
    h.start()

    def ask(thread, model=CODEX_MODEL, items=("hello",), tools=None):
        rows = [
            dict(type="message", role="user", content=[dict(type="input_text", text=t)]) if isinstance(t, str) else t
            for t in items
        ]
        body = dict(model=model, input=rows, **({"tools": tools} if tools else {}))
        return h.post(PATH, body, {"thread-id": thread, "x-dot-bridge-limit-wait": "0"})

    return SimpleNamespace(h=h, ask=ask, turns=turns, full=full, limited=limited, shares=Shares(h.home))


def test_codex_stays_closed_until_the_operator_names_a_number(reserve):
    reply = reserve.ask("one")
    assert reply.status_code == 429 and reply.json()["error"]["code"] == "gateway_share_limit"
    assert not reserve.turns
    assert reserve.ask("two", DOT_MODEL).status_code == 200
    assert [credits for _, credits in reserve.turns] == ["dot"]


@pytest.mark.parametrize(
    "page",
    [{}, {"data": None}, {"data": {"values": None}}, {"data": {"rows": []}}, {"data": {}, "nextCursor": "more"}],
)
def test_other_pages_without_a_list_prove_nothing(page):
    """Only the exact page of a new thread is empty. In a pool each request on Codex credits begins with it."""
    from dot_bridge import replay

    client = SimpleNamespace(list_turns=lambda *args, **kwargs: page)
    session = SimpleNamespace(pool=SimpleNamespace(asb=client), thread_id="thread")
    with pytest.raises(BridgeError):
        replay.recent_turns(session)
    client.list_turns = lambda *args, **kwargs: {"data": {}}
    assert replay.recent_turns(session) is None


@pytest.mark.parametrize("taken", [True, False], ids=["the service took it", "it never arrived"])
def test_the_reply_to_the_first_request_gets_lost(reserve, monkeypatch, taken):
    """The page of the new thread names no list, before the request and also after one that never arrived."""
    from dot_bridge.errors import AsbRpcError

    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 4.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 1.0)
    reserve.shares.set(*CODEX, 3, None)
    asb, lost = reserve.h.asb, []
    send = asb.add_user_message

    def lose(*args, **kwargs):
        if lost:
            return send(*args, **kwargs)
        lost.append(True)
        if taken:
            send(*args, **kwargs)
        raise AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    asb.add_user_message = lose
    body = dict(model=CODEX_MODEL, input="hello")
    headers = {"thread-id": "one", "turn-id": "turn-1", "x-codex-turn-id": "turn-1"}
    seen, end = [], time.monotonic() + 40
    while time.monotonic() < end:
        reply = reserve.h.post(PATH, body, headers)
        seen.append((reply.status_code, (reply.json().get("error") or {}).get("code")))
        if reply.status_code not in (429, 502, 503, 504):
            break
        time.sleep(0.5)
    print("SEEN", seen, len(reserve.turns))
    assert len(reserve.turns) <= 1
    assert seen[-1][0] in (200, 409), seen


def test_three_conversations_at_a_time_over_all_accounts(reserve, monkeypatch):
    never_idle(monkeypatch)
    reserve.shares.set(*CODEX, 3, None)
    replies = [reserve.ask(f"worker {n}") for n in range(4)]
    assert [r.status_code for r in replies] == [200, 200, 200, 429]
    assert replies[0].headers["x-dot-bridge-billing"] == "codex"
    assert sorted(reserve.turns) == [("a", "codex")] * 2 + [("b", "codex")] or sorted(reserve.turns) == [
        ("a", "codex"),
        *[("b", "codex")] * 2,
    ]
    assert reserve.ask("other", DOT_MODEL).status_code == 200  # The number is not for Dot credits.
    assert reserve.ask("worker 0", items=("hello", replies[0].json()["output"][-1], "go on")).status_code == 200


@pytest.mark.parametrize("state", ["a command runs", "it has answered", "nobody knows"])
def test_a_place_is_free_after_the_answer(reserve, monkeypatch, state):
    """Five workers shared three places. Two waited a quarter of an hour for places of workers that had finished.

    Without a proof of the end the place is free a minute later. With one it is free as soon as somebody needs it."""
    from dot_bridge import gateway_share

    runs = state == "a command runs"
    if state == "nobody knows":
        never_idle(monkeypatch)
    reserve.shares.set(*CODEX, 1, None)
    if runs:
        answer = reserve.h.asb.script

        def script(thread, turn, text):
            answer(thread, turn, text)
            return [tool_req(thread, turn, "r", "local__exec_command", {"cmd": "x"})]

        reserve.h.asb.script = script
    tools = [dict(type="function", name="exec_command", parameters=dict(type="object"))] if runs else None
    first = reserve.ask("first", tools=tools)
    assert first.status_code == 200 and (first.json()["output"][-1]["type"] == "function_call") is runs
    if not runs:
        ended(reserve.shares)
    refused = reserve.ask("second")
    if state == "it has answered":
        assert refused.status_code == 200
        return
    # The client waits as long as it is told, and the place can be free much earlier.
    assert refused.status_code == 429 and 0 < int(refused.headers["retry-after"]) <= 60
    # A command can run for hours. Its turn is open all the time.
    later = time.time() + (86400 if runs else 70)
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: later))
    assert reserve.ask("second").status_code == (429 if runs else 200)


class Clock:
    def __init__(self, monkeypatch):
        from dot_bridge import gateway_share

        self.ahead = 0
        monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: time.time() + self.ahead))


def ended(shares):
    """The client can have its answer a moment before the end of the turn is written."""

    def runs():
        with shares.transaction() as db:
            return db.execute("SELECT * FROM running").fetchall()

    until(lambda: not runs())


@pytest.mark.parametrize("back", [300, 86400])
def test_a_clock_that_goes_back_keeps_no_place_for_ever(reserve, monkeypatch, back):
    """A finished conversation kept its place for as long as the clock had gone back."""
    from dot_bridge import gateway_share

    never_idle(monkeypatch)
    wall = Clock(monkeypatch)
    reserve.shares.set(*CODEX, 1, None)
    assert reserve.ask("first").status_code == 200
    ended(reserve.shares)
    wall.ahead = -back
    refused = reserve.ask("second")
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) <= 60
    wall.ahead += gateway_share.RETURN + 5  # One normal period, by the new time of day.
    assert reserve.ask("second").status_code == 200


def test_the_end_of_a_closure_does_not_move_with_the_clock(tmp_path, monkeypatch):
    wall, shares = Clock(monkeypatch), Shares(tmp_path)
    member = ("account", "a")
    shares.set(*member, 0, time.time() + 100)
    shares.set(*CODEX, 0, time.time() + 100)
    wall.ahead = -86400
    assert shares.closed(*member).retry_after > 86400
    assert shares.closed(*CODEX).retry_after is None  # Its end opens nothing, so there is no time to name.
    wall.ahead = 200
    assert shares.closed(*member) is None and shares.closed(*CODEX) is None


@pytest.mark.parametrize("left", [False, True], ids=["clients stay", "clients leave"])
def test_a_turn_holds_its_place_as_long_as_it_runs(reserve, monkeypatch, left):
    """The place of a turn ended after 15 minutes. A fourth turn then ran beside three long ones."""
    from concurrent.futures import ThreadPoolExecutor

    import httpx
    from provider_harness import TOKEN

    from dot_bridge import gateway_share

    monkeypatch.setattr(gateway_share, "RETURN", 2)
    monkeypatch.setattr(gateway_share, "REST", 1)
    wall = Clock(monkeypatch)
    reserve.shares.set(*CODEX, 3, None)
    asb, open_turns, most = reserve.h.asb, {}, []

    def script(thread, turn, text):
        open_turns[turn] = thread
        most.append(len(open_turns))
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="OK", itemId="m")]

    def finish():
        for turn, thread in list(open_turns.items()):
            del open_turns[turn]
            asb.feed(thread).put(done(thread, turn))

    asb.script = script

    def ask(number, patience):
        body = dict(model=CODEX_MODEL, stream=True, input=[dict(type="message", role="user", content="hello")])
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "thread-id": f"worker {number}",
            "x-dot-bridge-limit-wait": "0",
        }
        try:
            with httpx.stream("POST", reserve.h.base + PATH, json=body, headers=headers, timeout=patience) as reply:
                end = time.monotonic() + patience
                for _ in reply.iter_lines():
                    if time.monotonic() > end:
                        break
                return reply.status_code
        except httpx.TimeoutException:
            return None

    with ThreadPoolExecutor(4) as threads:
        running = [threads.submit(ask, n, 1 if left else 60) for n in range(3)]
        end = time.monotonic() + 15
        while len(open_turns) < 3:
            assert time.monotonic() < end
            time.sleep(0.02)
        began = time.monotonic()
        while time.monotonic() - began < 6:  # Three times what a place without a turn lasts.
            assert ask(4, 20) == 429
            time.sleep(0.2)
        for wall.ahead in (86400, -86400, 0):
            assert ask(4, 20) == 429
        assert most == [1, 2, 3]
        finish()
        if not left:
            assert [r.result(ANSWER_S) for r in running] == [200] * 3
        end = time.monotonic() + 15
        while not open_turns:
            assert time.monotonic() < end
            last = threads.submit(ask, 4, 60)
            while not last.done() and not open_turns:
                time.sleep(0.02)
        finish()
        assert last.result(ANSWER_S) == 200
    assert max(most) == 3


def test_the_place_of_a_dead_gateway_ends_after_one_period(tmp_path):
    import subprocess
    import sys

    import psutil

    from dot_bridge import gateway_share

    shares = Shares(tmp_path)
    shares.set(*CODEX, 1, None)
    code = (
        "import sys, time; from pathlib import Path; from dot_bridge.gateway_share import CODEX, Shares\n"
        "shares = Shares(Path(sys.argv[1])); shares.admit([CODEX], 'long', run='r', now=1000.0)\n"
        "print('up', flush=True); time.sleep(600)"
    )
    with subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE) as other:
        try:
            assert other.stdout.readline().strip() == b"up"
            for now in (1001.0, 5000.0, 90000.0):
                with pytest.raises(gateway_share.ShareLimit):
                    shares.admit([CODEX], "next", now=now)
        finally:
            # On Windows this is a small launcher, and the Python behind it ends a moment later.
            behind = psutil.Process(other.pid).children(recursive=True)
            other.kill()
            assert not psutil.wait_procs(behind, timeout=ANSWER_S)[1]
    # The client of the lost turn has the usual time to come back.
    with pytest.raises(gateway_share.ShareLimit):
        shares.admit([CODEX], "next", now=90001.0)
    with pytest.raises(gateway_share.ShareLimit):
        shares.admit([CODEX], "next", now=90000.0 + gateway_share.RETURN)
    shares.admit([CODEX], "next", now=90002.0 + gateway_share.RETURN)
    assert not list((tmp_path / ".dot_bridge").glob("gateway-run-*"))


def test_a_conversation_that_changes_its_model_changes_who_pays(reserve, monkeypatch):
    """Each request pays for itself, by the model that it names. The history goes to a new worker."""
    never_idle(monkeypatch)
    dot = reserve.ask("one", DOT_MODEL)
    assert dot.status_code == 200 and dot.headers["x-dot-bridge-billing"] != "codex"
    history = ("hello", dot.json()["output"][-1], "go on")
    # Closed: a conversation on Dot credits has no place on the other ones.
    refused = reserve.ask("one", items=history)
    assert refused.status_code == 429 and refused.headers["x-dot-bridge-billing"] == "none"
    assert [credits for _, credits in reserve.turns] == ["dot"]
    reserve.shares.set(*CODEX, 1, None)
    codex = reserve.ask("one", items=history)
    assert codex.status_code == 200 and codex.headers["x-dot-bridge-billing"] == "codex"
    assert "hello" in str(reserve.h.asb.added[-1]["text"]) and "go on" in str(reserve.h.asb.added[-1]["text"])
    assert reserve.ask("two").status_code == 429
    # And back. The place on the other credits stays its own for a minute, and Dot needs none.
    back = reserve.ask("one", DOT_MODEL, items=(*history, codex.json()["output"][-1], "and on"))
    assert back.status_code == 200 and back.headers["x-dot-bridge-billing"] != "codex"
    assert [credits for _, credits in reserve.turns] == ["dot", "codex", "dot"]


def test_neither_credits_replace_the_other(reserve):
    """Four windows went from empty to full in a quarter of an hour, when every worker fell on them at once."""
    reserve.shares.set(*CODEX, 3, None)
    reserve.limited.update(a=True, b=True)
    assert reserve.ask("dot", DOT_MODEL).status_code == 400
    assert {credits for _, credits in reserve.turns} == {"dot"}
    reserve.limited.update(a=False, b=False)
    reserve.turns.clear()
    reserve.full.update("ab")
    for number in range(3):
        assert reserve.ask(f"codex {number}").status_code == 429
    assert {credits for _, credits in reserve.turns} == {"codex"} and len(reserve.turns) == 2


def test_a_full_account_rests_and_the_conversation_goes_on_at_the_next_one(reserve, tmp_path):
    reserve.shares.set(*CODEX, 1, None)
    first = reserve.ask("worker")
    owner = reserve.turns[0][0]
    reserve.full.add(owner)
    more = ("hello", first.json()["output"][-1], "go on")
    refused = reserve.ask("worker", items=more)
    assert refused.status_code == 429 and refused.json()["error"]["code"] in ("usage_limit_exceeded",)
    assert codex_limits.blocked(codex_limits.member_evidence(tmp_path / owner))
    assert reserve.ask("worker", items=(*more, "again")).status_code == 200
    assert reserve.turns[-1][0] != owner
    reserve.turns.clear()
    assert reserve.ask("dot", DOT_MODEL).status_code == 200  # Its Dot credits are not touched by that.


@pytest.mark.parametrize(
    "args", [["--allow-codex-credits"], ["--codex-model", CODEX_MODEL]], ids=["no model", "no consent"]
)
def test_a_pool_needs_the_consent_and_the_model(reserve, args):
    config = dict(reserve.h.config)
    config.update(allow_codex_credits="--allow-codex-credits" in args, codex_models=tuple(args[1:]))
    from dot_bridge.errors import ProfileIsolationError
    from dot_bridge.http_server import HttpGatewayConfig, create_http_server

    with pytest.raises(ProfileIsolationError):
        create_http_server(reserve.h.dispatcher, HttpGatewayConfig(**config))


def test_the_command_and_the_record_for_the_machines(tmp_path, capsys):
    home = ["--codex-home", str(tmp_path), "--json", "gateway", "share"]
    assert cli.main([*home, "set", "--codex", "--max", "3"]) == 0
    assert json.loads(capsys.readouterr().out)["shares"][0]["codex"] == "all"
    assert cli.main([*home, "remove", "--codex"]) == 0
    token = tmp_path / "bearer"
    token.write_text("synthetic")
    principal = SimpleNamespace(profile=None, token_sha256="0" * 64)
    config = dict(host="127.0.0.1", principals=[principal], force_plane=None, default_plane="worker", worker_max=1)
    config.update(allow_codex_credits=True, fallback_plane="none")
    (tmp_path / ".dot_bridge").mkdir(exist_ok=True)
    for models, served in (((), False), ((CODEX_MODEL,), True)):
        with gateway.serving(
            tmp_path, 1234, config=SimpleNamespace(**config, codex_models=models), token_files=[token]
        ):
            row = read_json(tmp_path / ".dot_bridge" / "serve-1234.json")
            assert ("token_file" in row) is served and (not served or row["settings"]["codex_models"] == [CODEX_MODEL])


def test_recorded_refusal_without_reset_reports_a_retry_time(reserve):
    reserve.shares.set(*CODEX, 3, None)
    reserve.full.update("ab")
    for thread in ("first", "second"):
        assert reserve.ask(thread).status_code == 429
    attempts = len(reserve.turns)
    reply = reserve.ask("third")
    assert reply.status_code == 429 and len(reserve.turns) == attempts
    error = reply.json()["error"]
    assert error["code"] == "usage_limit_exceeded"
    assert "recorded Codex usage limit" in error["message"] and "Retry at " in error["message"]
    assert 0 < int(reply.headers["retry-after"]) <= codex_limits.UNKNOWN_S
    assert reply.headers["x-dot-bridge-billing"] == "none"
    # Each row is written after its answer, so the row of an earlier request can be the last one.
    assert sorted(row["billing"] for row in reserve.h.log(3)) == ["codex", "codex", "none"]


def test_closing_codex_explains_running_work(tmp_path, capsys):
    assert cli.main(["--codex-home", str(tmp_path), "gateway", "share", "set", "--codex", "--max", "0"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["shares"] == [{"codex": "all", "max": 0, "until": None}]
    assert "New Codex conversations are closed" in result["message"]
    assert "Running turns can finish" in result["message"]


def test_local_codex_cap_reports_no_payer(reserve):
    reply = reserve.ask("new")
    assert reply.status_code == 429 and not reserve.turns
    row = reserve.h.log(1)[-1]
    assert row["error_code"] == "gateway_share_limit"
    assert row["billing"] == "none"
    assert reply.headers["x-dot-bridge-billing"] == "none"


def machine_stream(reserve, name):
    body = dict(model=CODEX_MODEL, stream=True, input="hello")
    headers = {"thread-id": name, "turn-id": "one", "x-dot-bridge-limit-wait": "1"}
    return reserve.h.post(PATH, body, headers)


def test_machine_stream_waits_in_order(reserve, monkeypatch):
    never_idle(monkeypatch)
    from test_limit_wait import clients, held
    from test_provider_bridge import completed

    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.25)
    wall = Clock(monkeypatch)
    reserve.shares.set(*CODEX, 1, None)
    assert reserve.ask("first").status_code == 200
    ended(reserve.shares)
    with clients(reserve.h, 2) as pool:
        second = pool.submit(machine_stream, reserve, "second")
        held(reserve.h, second)
        third = pool.submit(machine_stream, reserve, "third")
        held(reserve.h, second, third)
        assert len(reserve.turns) == 1
        wall.ahead += 70
        assert reserve.ask("late").status_code == 429
        reply = second.result(ANSWER_S)
        assert ": dot-bridge waiting" in reply.text and ": dot-bridge admitted" in reply.text
        assert completed(reply)["output_text"] == "OK"
        ended(reserve.shares)
        assert len(reserve.turns) == 2 and not third.done()
        wall.ahead += 70
        assert completed(third.result(ANSWER_S))["output_text"] == "OK"
    assert len(reserve.turns) == 3
    assert until(lambda: any(row.get("placement_reason") for row in reserve.h.log(3)))


def test_a_wait_for_the_client_share_is_no_wait_for_all_accounts(reserve, monkeypatch, tmp_path):
    from provider_harness import TOKEN
    from test_limit_wait import clients, held
    from test_provider_bridge import completed
    from dot_bridge.http_server import load_token_file

    never_idle(monkeypatch)
    token = tmp_path / "first.token"
    token.write_text(TOKEN)
    monkeypatch.setattr("dot_bridge.http_server.SHARE_WAIT_S", 0.25)
    reserve.h.config["principals"] = load_token_file(token)
    reserve.h.restart()
    reserve.shares.set(*CODEX, 5, None)
    reserve.shares.set("client", "first", 1, None)
    assert reserve.ask("busy").status_code == 200
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "next")
        held(reserve.h, reply)
        assert reserve.h.server.state.limit_waits.snapshot()["reasons"] == {"client_full": 1}
        reserve.shares.remove("client", "first")
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    rows = until(lambda: len(found := [r for r in reserve.h.log(2) if r.get("status") == 200]) == 2 and found)
    assert not any(row.get("placement_reason") for row in rows)


@pytest.mark.parametrize("until", [None, 3600])
def test_machine_stream_does_not_wait_for_closed_codex_places(reserve, until):
    """The end of a zero limit does not open Codex credits. Only the operator does."""
    import time

    reserve.shares.set(*CODEX, 0, until and time.time() + until)
    reply = machine_stream(reserve, "one")
    assert reply.status_code == 429 and not reserve.turns
    error = reply.json()["error"]
    assert error["code"] == "gateway_share_limit" and "operator" in error["message"]
    assert not error.get("retry_at") and "retry-after" not in reply.headers
    # Responses clients display this type and stop at the first refusal.
    assert reply.headers["x-should-retry"] == "false"
    assert error["type"] == "usage_limit_reached"
    assert reply.headers["x-codex-promo-message"] == error["message"].rstrip(".")


def test_machine_stream_deadline_and_disconnect(reserve, monkeypatch):
    never_idle(monkeypatch)
    import httpx
    from provider_harness import TOKEN, sse_events
    from test_limit_wait import waits

    reserve.h.config["limit_wait_seconds"] = 0.6
    reserve.h.restart()
    reserve.shares.set(*CODEX, 1, None)
    assert reserve.ask("first").status_code == 200
    reply = machine_stream(reserve, "second")
    assert reply.status_code == 200
    error = sse_events(reply.text)[-1]["response"]["error"]
    assert error["reason"] == "gateway_share_limit" and error["retry_at"]
    assert error["code"] == "invalid_prompt"  # End the client retry loop once the gateway wait is spent.
    headers = {"Authorization": f"Bearer {TOKEN}", "thread-id": "gone", "x-dot-bridge-limit-wait": "1"}
    with httpx.stream(
        "POST", reserve.h.base + PATH, headers=headers, json=dict(model=CODEX_MODEL, input="hello", stream=True)
    ) as stream:
        assert stream.status_code == 200
        until(lambda: waits(reserve.h))

    def departed():
        with reserve.shares.transaction() as db:
            return not waits(reserve.h) and not db.execute("SELECT * FROM queue").fetchall()

    until(departed)
    assert len(reserve.turns) == 1


def test_machine_stream_waits_for_recorded_reset(reserve, monkeypatch):
    from datetime import UTC, datetime
    from test_limit_wait import clients, held, waits
    from test_provider_bridge import completed

    reserve.shares.set(*CODEX, 1, None)
    opens = None

    def evidence(home):
        nonlocal opens
        if opens is None:
            opens = time.time() + 0.7
        if time.time() < opens:
            until_time = datetime.fromtimestamp(opens, UTC).isoformat()
            return dict(state="refused", count=1, retry_after=until_time, reset_at=until_time)
        return dict(state="unknown", count=0)

    monkeypatch.setattr(codex_limits, "member_evidence", evidence)
    monkeypatch.setattr(codex_limits, "health", evidence)
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "first")
        held(reserve.h, reply)
        assert not reserve.turns
        writes, force = [], os.fsync
        monkeypatch.setattr(os, "fsync", lambda fd: (writes.append(fd), force(fd)))
        until(lambda: not waits(reserve.h).get("waiting"))
        assert time.time() >= opens
        # How long the answer then needs depends on the disk and the processors. What it costs is counted.
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
        assert len(writes) <= 30
    assert len(reserve.turns) == 1


def test_queue_rank_survives_client_admission(tmp_path):
    shares = Shares(tmp_path)
    shares.set(*CODEX, 1, None)
    shares.wait([CODEX], "first", 1)
    shares.wait([CODEX], "second", 2)
    shares.admit([("client", "agent"), CODEX], "first")


def test_machine_stream_waits_after_empty_quota_refusal(reserve, monkeypatch):
    from datetime import UTC, datetime
    from test_provider_bridge import completed
    from dot_bridge import quota_cache

    reserve.shares.set(*CODEX, 1, None)
    reserve.full.update("ab")

    def window(*args, **kwargs):
        reserve.full.clear()
        reset = datetime.fromtimestamp(time.time() + 0.5, UTC).isoformat()
        return "usage_limit_exceeded", "limit", dict(reset_at=reset, retry_after=reset)

    monkeypatch.setattr(quota_cache, "codex_limit", window)
    assert completed(machine_stream(reserve, "one"))["output_text"] == "OK"
    assert len(reserve.turns) == 2


@pytest.mark.parametrize("full", ["a", "ab"])
def test_a_full_window_sends_a_machine_stream_to_the_account_that_has_room(reserve, monkeypatch, full):
    """The window of one account opens in an hour. The worker waited for it, although another account had room."""
    from datetime import UTC, datetime
    from test_limit_wait import clients
    from test_provider_bridge import completed
    from dot_bridge import quota_cache

    reserve.shares.set(*CODEX, 1, None)
    reserve.full.update("ab")
    opens = {}

    def window(*args, **kwargs):
        account = reserve.turns[-1][0]
        # The account that is asked first opens in an hour, and the other one, if it is full too, in two seconds.
        opens.setdefault(account, time.time() + (2 if opens else 3600))
        if full == "a":
            reserve.full.intersection_update(account)
        elif len(opens) == 2:
            threading.Timer(1.5, reserve.full.discard, [account]).start()
        reset = datetime.fromtimestamp(opens[account], UTC).isoformat()
        return "usage_limit_exceeded", "limit", dict(reset_at=reset, retry_after=reset)

    monkeypatch.setattr(quota_cache, "codex_limit", window)
    monkeypatch.setattr(codex_limits, "LEAST_S", 1)
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "one").result(ANSWER_S)
    assert completed(reply)["output_text"] == "OK"
    asked = [account for account, _ in reserve.turns]
    assert asked[0] != asked[1] and len(asked) == (2 if full == "a" else 3) and asked[-1] == asked[1]


def test_served_turn_reopens_only_its_account(reserve, monkeypatch, tmp_path):
    reserve.shares.set(*CODEX, 2, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name)
    # Open one real trial while both refusals are still recorded.
    from test_early_reset import usage

    monkeypatch.setattr(codex_limits, "CONFIRM_S", 0)
    for _ in range(2):
        codex_limits.observe(codex_limits.ticket(tmp_path / "a"), usage(0))
    assert reserve.ask("served").status_code == 200
    owner = reserve.turns[0][0]
    for name in "ab":
        assert codex_limits.blocked(codex_limits.member_evidence(tmp_path / name)) == (name != owner)


def test_force_one_recorded_refusal(reserve, tmp_path):
    reserve.shares.set(*CODEX, 1, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name)
    refused = reserve.ask("ordinary")
    assert refused.status_code == 429
    assert "x-dot-bridge-force: 1" in refused.json()["error"]["message"]
    reply = reserve.h.post(
        PATH, dict(model=CODEX_MODEL, input="hello"), {"thread-id": "forced", "x-dot-bridge-force": "1"}
    )
    assert reply.status_code == 200
    assert len(reserve.turns) == 1
    reserve.shares.set(*CODEX, 0, None)
    assert (
        reserve.h.post(
            PATH, dict(model=CODEX_MODEL, input="hello"), {"thread-id": "cap", "x-dot-bridge-force": "1"}
        ).status_code
        == 429
    )


def test_preview_and_clear_one(reserve, tmp_path, capsys):
    for name in "ab":
        codex_limits.remember(tmp_path / name)

    def invoke(*args, code=0):
        assert cli.main(["--codex-home", str(tmp_path), "--json", "recovery", *args]) == code
        return json.loads(capsys.readouterr().out)

    rows = invoke("status")["codex_limits"]
    assert len(rows) == 2 and all(r["since"] < r["until"] and r["why"] and r["account"] for r in rows)
    ref = rows[0]["ref"]
    assert invoke("clear", ref)["status"] == "preview"
    assert invoke("status")["codex_limits"] == rows
    assert invoke("clear", ref, "--apply")["status"] == "cleared"
    assert invoke("status")["codex_limits"] == rows[1:]
    assert invoke("clear", ref, "--apply", code=1)["status"] == "stale"


def test_waiters_notice_cleared_windows(reserve, tmp_path, monkeypatch):
    from test_limit_wait import clients, held
    from test_provider_bridge import completed
    from dot_bridge import limit_wait

    monkeypatch.setattr(limit_wait, "WINDOW_CHECK_S", 0.1, raising=False)
    reserve.shares.set(*CODEX, 2, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name)
    with clients(reserve.h, 2) as pool:
        first = pool.submit(machine_stream, reserve, "first")
        held(reserve.h, first)
        second = pool.submit(machine_stream, reserve, "second")
        held(reserve.h, first, second)
        assert not reserve.turns
        for row in codex_limits.refusals():
            assert codex_limits.clear(row["ref"], True)["status"] == "cleared"
        for reply in (first, second):
            assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    assert len(reserve.turns) == 2


def test_background_reads_share_budget_and_resume_stream(reserve, tmp_path, monkeypatch):
    from test_limit_wait import clients, held
    from test_provider_bridge import completed
    from test_early_reset import read, usage
    from dot_bridge import limit_wait

    monkeypatch.setattr(limit_wait, "WINDOW_CHECK_S", 0.1)
    now = Mock(return_value=1000)
    monkeypatch.setattr(codex_limits, "time", SimpleNamespace(monotonic=now, time=time.time))
    reserve.shares.set(*CODEX, 1, None)
    reads = []

    def fetch(home):
        def result(*args):
            reads.append((now(), home.name))
            return usage(0 if home.name == "a" else 100)

        return read(home, result)

    for name in "ab":
        home = tmp_path / name
        codex_limits.remember(home)
        backend = reserve.h.dispatcher._get_clients(SimpleNamespace(codex_home=home)).backend
        backend.get_usage.side_effect = lambda home=home: fetch(home)
    assert not reads
    for n in range(3):
        assert reserve.ask(f"ordinary-{n}").status_code == 429
    until(lambda: len(reads) == 1)
    with clients(reserve.h) as pool:
        stream = pool.submit(machine_stream, reserve, "waiting")
        held(reserve.h, stream)
        assert reads == [(1000, "a")] and not reserve.turns
        now.return_value += 300
        until(lambda: len(reads) == 2)
        assert reads[-1] == (1300, "b") and not reserve.turns
        now.return_value += 300
        assert completed(stream.result(ANSWER_S))["output_text"] == "OK"
        assert reads[-1] == (1600, "a") and len(reads) == 3
        assert reserve.turns == [("a", "codex")]


def test_false_zeros_allow_only_one_turn_before_refusal(reserve, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from test_early_reset import read, usage
    from test_limit_wait import clients

    reserve.shares.set(*CODEX, 10, None)
    reserve.full.update("ab")
    now = Mock(return_value=1000)
    monkeypatch.setattr(codex_limits, "time", SimpleNamespace(monotonic=now, time=time.time))
    home = tmp_path / "a"
    weekly = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0).isoformat()
    bundle = reserve.h.dispatcher._get_clients(SimpleNamespace(codex_home=home))
    bundle.quota.after_refusal.return_value = dict(weekly_window=dict(used_percent=100, reset_at=weekly))
    codex_limits.remember(tmp_path / "b")
    codex_limits.remember(home, weekly)
    for _ in range(2):
        read(home, Mock(return_value=usage(0)))
        now.return_value += 10
    entered, release = threading.Event(), threading.Event()
    original = reserve.h.asb.script

    def slow(*args):
        if not entered.is_set():
            entered.set()
            release.wait(120)
        return original(*args)

    reserve.h.asb.script = slow
    with clients(reserve.h) as pool:
        first = pool.submit(reserve.ask, "one")
        try:
            assert entered.wait(60)
            assert reserve.ask("two").status_code == 429
            assert not reserve.turns
        finally:
            release.set()
        assert first.result(ANSWER_S).status_code == 429
    assert len(reserve.turns) == 1
    assert codex_limits.health(home)["retry_after"] == weekly


def test_pool_reports_its_delay_without_inventing_a_reset(reserve, tmp_path):
    reserve.shares.set(*CODEX, 2, None)
    reserve.full.update("ab")
    for n in range(3):
        reply = reserve.ask(f"turn-{n}")
        assert reply.status_code == 429
        error = reply.json()["error"]
        assert error.get("reset_at") is None
        assert "Check the windows with" not in error["message"]
        assert 0 < int(reply.headers["retry-after"]) <= codex_limits.UNKNOWN_S
        deadlines = [row["until"] for row in codex_limits.refusals()]
        if len(deadlines) == 1:
            # The other signed-in member may already serve a new request.
            assert error["retry_in_s"] <= 1 and int(reply.headers["retry-after"]) == 1
        else:
            assert error["retry_at"] == min(deadlines)


def test_wait_for_early_release_before_weekly_deadline(reserve, tmp_path, monkeypatch):
    from test_limit_wait import clients, held
    from test_provider_bridge import completed
    from dot_bridge import limit_wait

    monkeypatch.setattr(limit_wait, "WINDOW_CHECK_S", 0.1)
    reserve.shares.set(*CODEX, 1, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name, codex_limits._stamp(time.time() + 86400))
    with clients(reserve.h) as pool:
        stream = pool.submit(machine_stream, reserve, "waiting")
        held(reserve.h, stream)
        row = codex_limits.refusals()[0]
        assert codex_limits.clear(row["ref"], True)["status"] == "cleared"
        assert completed(stream.result(ANSWER_S))["output_text"] == "OK"


def test_trial_taken_during_selection_still_reports_recorded_limit(reserve, tmp_path, monkeypatch):
    from test_early_reset import usage

    reserve.shares.set(*CODEX, 4, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name)
    home = tmp_path / "a"
    monkeypatch.setattr(codex_limits, "CONFIRM_S", 0)
    for _ in range(2):
        codex_limits.observe(codex_limits.ticket(home), usage(0))
    router = reserve.h.server.state.codex_pool
    check = router._check
    monkeypatch.setattr(router, "_queue_s", 0)

    def race(member, deadline):
        assert member.profile.codex_home == home
        codex_limits.admit(home)
        return check(member, deadline)

    monkeypatch.setattr(router, "_check", race)
    reply = reserve.ask("raced")
    assert reply.status_code == 429 and reply.json()["error"]["code"] == codex_limits.WORKER
    assert not reserve.turns


def test_woken_stream_keeps_waiting_when_pool_slots_are_taken(reserve, tmp_path, monkeypatch):
    from test_limit_wait import clients, held
    from test_provider_bridge import completed
    from dot_bridge import limit_wait

    monkeypatch.setattr(limit_wait, "WINDOW_CHECK_S", 0.1)
    reserve.shares.set(*CODEX, 1, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name)
    router = reserve.h.server.state.codex_pool
    monkeypatch.setattr(router, "_queue_s", 0)
    with clients(reserve.h) as pool:
        stream = pool.submit(machine_stream, reserve, "waiting")
        held(reserve.h, stream)
        with router._condition:
            for load in router._load.values():
                load.running = router._slots(None)
        for row in codex_limits.refusals():
            codex_limits.clear(row["ref"], True)
        until(lambda: stream.done() or any(w.attempts for w in reserve.h.server.state.limit_waits._waiting))
        assert not stream.done() and not reserve.turns
        with router._condition:
            for load in router._load.values():
                load.running = 0
        assert completed(stream.result(ANSWER_S))["output_text"] == "OK"


def test_worker_estimate_does_not_clear_a_recorded_pool_limit(reserve, tmp_path):
    from dot_bridge import placement
    from dot_bridge.analytics import AnalyticsLedger
    from test_placement_history import row

    reserve.shares.set(*CODEX, 2, None)
    for name in "ab":
        home = tmp_path / name
        codex_limits.remember(home)
        ledger = AnalyticsLedger(home)
        ledger.state_dir.mkdir(exist_ok=True)
        ledger.ledger_path.write_bytes(row(time.time() - 1, 12))
        assert placement.worker_usage(home)["tokens"] == 12
    reply = reserve.ask("after-estimate")
    assert reply.status_code == 429
    assert reply.json()["error"]["code"] == codex_limits.WORKER
    assert not reserve.turns


@pytest.mark.parametrize("model", [DOT_MODEL, CODEX_MODEL])
def test_pause_all_then_resume_one(reserve, model):
    reserve.shares.set(*CODEX, 12, None)
    for name in ("a", "b"):
        reserve.shares.pause(name, None)
    assert reserve.ask("blocked", model).status_code == 429
    assert not reserve.turns
    reserve.shares.resume("b")
    assert reserve.ask("open", model).status_code == 200
    assert [name for name, _ in reserve.turns] == ["b"]


@pytest.mark.parametrize("model", [DOT_MODEL, CODEX_MODEL])
def test_pause_between_choice_and_submission(reserve, model, monkeypatch):
    reserve.shares.set(*CODEX, 3, None)
    shares = reserve.h.server.state.shares
    use = shares.use
    chosen = []

    def pause(name, kind):
        if not chosen:
            chosen.append(name)
            reserve.shares.pause(name, None)
        return use(name, kind)

    monkeypatch.setattr(shares, "use", pause)
    response = reserve.ask("thread", model)
    assert response.status_code == 200, response.text[:320]
    assert len(reserve.turns) == 1 and reserve.turns[0][0] != chosen[0]


@pytest.mark.parametrize("kind", ["compaction", "thread_title"])
def test_helpers_use_only_open_accounts(reserve, kind):
    reserve.shares.pause("a", None)
    headers = {"thread-id": "thread", "x-codex-turn-metadata": json.dumps(dict(request_kind=kind))}
    response = reserve.h.post(PATH, dict(model=DOT_MODEL, input="go"), headers)
    assert response.status_code == 200
    assert reserve.turns == [("b", "dot")]


@pytest.mark.parametrize("closed,other", [(DOT_MODEL, CODEX_MODEL), (CODEX_MODEL, DOT_MODEL)])
def test_pause_one_credit_type_on_one_account(reserve, closed, other):
    reserve.shares.set(*CODEX, 4, None)
    credit = "codex" if closed == CODEX_MODEL else "dot"
    reserve.shares.pause("a", None, credit)
    reserve.shares.pause("b", None, credit)
    assert reserve.ask("paused", closed).status_code == 429
    assert reserve.ask("open", other).status_code == 200
    reserve.shares.resume("a", credit)
    assert reserve.ask("resumed", closed).status_code == 200
    assert reserve.turns[-1] == ("a", credit)


@pytest.mark.parametrize("model", [DOT_MODEL, CODEX_MODEL])
def test_pause_requires_verified_history(reserve, model):
    reserve.shares.set(*CODEX, 3, None)
    first = reserve.ask("thread", model)
    original = reserve.turns[0][0]
    reserve.shares.pause(original, None)
    for items in [("hello", "continue"), ("continue",)]:
        reply = reserve.ask("thread", model, items)
        assert reply.status_code == 429 and "history" in reply.json()["error"]["message"]
        assert len(reserve.turns) == 1
    history = ("hello", first.json()["output"][-1], "continue")
    assert reserve.ask("thread", model, history).status_code == 200
    assert len(reserve.turns) == 2 and reserve.turns[1][0] != original
    text = str(reserve.h.asb.added[-1])
    assert "hello" in text and "OK" in text and "continue" in text


def test_pause_after_dispatch_suppresses_quota_refresh(reserve, tmp_path):
    reserve.shares.set(*CODEX, 3, None)
    reserve.full.update("ab")
    script = reserve.h.asb.script

    def pause_on_refusal(*args):
        result = script(*args)
        reserve.shares.pause(reserve.turns[-1][0], None)
        return result

    reserve.h.asb.script = pause_on_refusal
    reply = reserve.ask("thread")
    assert reply.status_code == 429
    for name, _ in reserve.turns:
        bundle = reserve.h.dispatcher._get_clients(SimpleNamespace(codex_home=tmp_path / name))
        bundle.quota.after_refusal.assert_not_called()
    assert reserve.turns


@pytest.mark.parametrize("credit", ["dot", "codex"])
def test_pause_after_scheduling_login_probe_preserves_quarantine(reserve, credit):
    state = reserve.h.server.state
    router = state.dot_pool if credit == "dot" else state.codex_pool
    member = router.config.members[0]
    backend = reserve.h.dispatcher._get_clients(member.profile).backend
    router._store.note(member.account, code="reauth_required")
    reserve.shares.pause(member.profile.name, None, credit)
    assert not router._check(member, time.monotonic() + 5)
    backend.list_dots.assert_not_called()
    assert router._store.health(member.account).quarantined
    reserve.shares.resume(member.profile.name, credit)
    assert router._check(member, time.monotonic() + 5)
    backend.list_dots.assert_called_once()


def test_canary_refused_by_pause_does_not_add_a_health_failure(reserve, monkeypatch):
    from dot_bridge.affinity import Health
    from dot_bridge.gateway_share import AccountPaused

    router = reserve.h.server.state.dot_pool
    member = router.config.members[0]
    monkeypatch.setattr(router._store, "health", lambda account: Health(failures=1))
    note = Mock()
    monkeypatch.setattr(router._store, "note", note)
    monkeypatch.setattr(router, "_probe", Mock(side_effect=AccountPaused(member.profile.name, None, time.time())))
    assert not router._check_locked(member, time.monotonic() + 5, threading.Event())
    note.assert_not_called()


def test_paused_refused_owner_still_requires_its_history(reserve):
    assert reserve.ask("thread", DOT_MODEL).status_code == 200
    [(name, _)] = reserve.turns
    router = reserve.h.server.state.dot_pool
    owner = next(m for m in router.config.members if m.profile.name == name)
    # A prior quota refusal can leave the route marked refused and the owner unavailable.
    with router._store.transaction() as db:
        db.execute("UPDATE routes SET data=json_set(data,'$.refused',json('true'))")
    router._store.note(owner.account, code="reauth_required")
    reserve.shares.pause(name, None)
    response = reserve.ask("thread", DOT_MODEL, items=("edited first message",))
    assert response.status_code == 429 and "history" in response.json()["error"]["message"]
    assert len(reserve.turns) == 1


@pytest.mark.parametrize("credit", ["dot", "codex"])
def test_window_probe_skips_paused_identity(reserve, tmp_path, credit):
    reserve.shares.set(*CODEX, 2, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name)
    reserve.shares.pause("a", None, credit)
    bundles = [reserve.h.dispatcher._get_clients(SimpleNamespace(codex_home=tmp_path / name)) for name in "ab"]
    assert reserve.ask("probe").status_code == 429
    until(lambda: any(bundle.backend.get_usage.called for bundle in bundles))
    bundles[0].backend.get_usage.assert_not_called()
    bundles[1].backend.get_usage.assert_called_once()


def test_late_window_evidence_cannot_end_an_operator_pause(reserve, tmp_path, monkeypatch):
    from test_early_reset import usage

    reserve.shares.set(*CODEX, 2, None)
    home = tmp_path / "a"
    codex_limits.remember(home)
    before = codex_limits.ticket(home)
    now = Mock(return_value=1000)
    monkeypatch.setattr(codex_limits, "time", SimpleNamespace(monotonic=now, time=time.time))
    codex_limits.observe(before, usage(0))
    now.return_value += codex_limits.CONFIRM_S + 1
    # An already dispatched second reading returns after the operator closes the account.
    reserve.shares.pause("a", None, "codex")
    codex_limits.observe(before, usage(0))
    assert codex_limits.member_evidence(home)["early_retry"]
    assert reserve.ask("another").status_code == 200
    assert reserve.turns == [("b", "codex")]
    assert reserve.shares.paused("a", "codex")
    assert codex_limits.member_evidence(home)["early_retry"]


def test_last_refusal_reports_the_first_pool_retry(reserve, tmp_path):
    from datetime import UTC, datetime

    first = codex_limits._stamp(int(time.time()) + 600)
    last = codex_limits._stamp(int(time.time()) + 18000)
    codex_limits.remember(tmp_path / "a", first)
    bundle = reserve.h.dispatcher._get_clients(SimpleNamespace(codex_home=tmp_path / "b"))
    bundle.quota.after_refusal.return_value = dict(five_hour_window=dict(used_percent=100, reset_at=last))
    reserve.shares.set(*CODEX, 2, None)
    reserve.full.add("b")
    reply = reserve.ask("waiting")
    assert reply.status_code == 429
    error = reply.json()["error"]
    assert error["reset_at"] == last
    assert error["retry_at"] == error["retry_after"] == first
    assert first in error["message"]
    assert (
        abs(int(reply.headers["retry-after"]) - (datetime.fromisoformat(first) - datetime.now(UTC)).total_seconds()) < 2
    )


def test_held_stream_updates_an_earlier_pool_deadline(reserve, tmp_path, monkeypatch):
    from test_limit_wait import clients, held, waits
    from test_provider_bridge import completed

    first = codex_limits._stamp(int(time.time()) + 600)
    later = codex_limits._stamp(int(time.time()) + 18000)
    reserve.shares.set(*CODEX, 2, None)
    for name in "ab":
        codex_limits.remember(tmp_path / name, later)
    notices = []
    handler = reserve.h.server.RequestHandlerClass
    write = handler._write_frame

    def capture(self, raw, *args, **kwargs):
        write(self, raw, *args, **kwargs)
        if raw.startswith(b": dot-bridge limit "):
            notices.append(json.loads(raw.split(b" ", 3)[3]))

    monkeypatch.setattr(handler, "_write_frame", capture)
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "waiting")
        held(reserve.h, reply)
        until(lambda: notices and notices[-1]["retry_at"] == later)
        codex_limits.remember(tmp_path / "b", first)
        until(lambda: notices[-1]["retry_at"] == first, 60)
        assert notices[-1]["waiting_for_credits"] == "codex"
        assert waits(reserve.h)["next_try"] == first
        from dot_bridge.status import status_screen, status_text

        until(lambda: status_screen(reserve.h.home)["gateway"].get("limit_wait", {}).get("next_try") == first, 60)
        assert first in status_text(status_screen(reserve.h.home))
        assert not reserve.turns
        codex_limits.served(codex_limits.ticket(tmp_path / "b"))
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"


@pytest.mark.parametrize("open_credits", ["dot", "codex"])
def test_explicit_credit_assignment_routes_the_same_model(reserve, tmp_path, open_credits):
    from test_provider_bridge import completed

    reserve.h.stop()
    reserve.h.config["dot_model_members"] = (CODEX_MODEL + "=b",)
    reserve.h.start()
    if open_credits == "dot":
        # Codex has a recorded window and its conversation cap is still closed.
        codex_limits.remember(tmp_path / "a")
        expected = ("b", "dot")
    else:
        reserve.shares.set("account", "b", 0, None)
        reserve.shares.set(*CODEX, 1, None)
        expected = ("a", "codex")
    reply = machine_stream(reserve, "one")
    assert completed(reply)["output_text"] == "OK"
    assert reserve.turns == [expected]
    assert reply.headers["x-dot-bridge-billing"] == open_credits


def test_open_dot_member_wakes_a_mixed_credit_wait(reserve, tmp_path):
    from test_limit_wait import clients, held
    from test_provider_bridge import completed

    reserve.h.stop()
    reserve.h.config["dot_model_members"] = (CODEX_MODEL + "=b",)
    reserve.h.start()
    reserve.shares.set(*CODEX, 1, None)
    reserve.shares.set("account", "b", 0, None)
    codex_limits.remember(tmp_path / "a")
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "one")
        held(reserve.h, reply)
        reserve.shares.set("account", "b", 2, None)
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    assert reserve.turns == [("b", "dot")]


def test_mixed_credit_pool_keeps_member_capacity(reserve):
    reserve.h.stop()
    reserve.h.config.update(pool_slots=1, dot_model_members=(CODEX_MODEL + "=b",))
    reserve.h.start()
    state = reserve.h.server.state
    router = state.credit_pools[CODEX_MODEL]
    router._queue_s = 0
    reserve.shares.set(*CODEX, 0, None)
    dot_member = next(m for m in state.dot_pool.config.members if m.profile.name == "b")
    with state.dot_pool._reserve([dot_member], None, resume=True):
        reply = reserve.ask("full")
        assert reply.status_code != 200 and not reserve.turns
    assert reserve.ask("next").status_code == 200
    assert reserve.turns == [("b", "dot")]


def test_machine_spawn_checks_the_pool_instead_of_the_local_dot_window(monkeypatch):
    from pathlib import Path
    from dot_bridge import dot_limits, hosts, machine_workers, machines

    gateway = dict(pooled=True, codex_models=[CODEX_MODEL], mixed_credit_models=[CODEX_MODEL], port=1234)
    monkeypatch.setattr(machines, "require_gateway", lambda home: gateway)
    monkeypatch.setattr(hosts, "checked_model", lambda home, model, effort, **kw: (model, effort))
    monkeypatch.setattr(dot_limits, "admit", lambda home: pytest.fail("the local account cannot refuse a pooled turn"))
    worker = SimpleNamespace(home=Path("/home/user"), team=SimpleNamespace(default_effort="low"))
    for model, credits in ((CODEX_MODEL, "dot_or_codex"), (DOT_MODEL, "dot")):
        result = machine_workers.MachineWorkers._settings(worker, dict(model=model))
        assert result["billing"] == credits


@pytest.mark.parametrize("changed", ["permit_dot_only", "permit_both"])
def test_closed_codex_places_do_not_end_a_timed_dot_wait(reserve, tmp_path, changed):
    from test_limit_wait import clients, held
    from test_provider_bridge import completed

    reserve.h.stop()
    reserve.h.config["dot_model_members"] = (CODEX_MODEL + "=b",)
    reserve.h.start()
    # The Codex window is open but admission is closed. Dot admission has a known reopening.
    reserve.shares.set("account", "b", 0, time.time() + 600)
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "one")
        held(reserve.h, reply)
        if changed == "permit_both":
            reserve.shares.set(*CODEX, 2, None)
            expected = ("a", "codex")
        else:
            reserve.shares.set("account", "b", 2, None)
            expected = ("b", "dot")
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    assert reserve.turns == [expected]


@pytest.mark.parametrize("credits", ["dot", "codex"])
def test_newly_granted_member_serves_an_already_held_request(reserve, tmp_path, monkeypatch, credits):
    from dataclasses import replace
    from dot_bridge import http_server
    from test_limit_wait import clients, held
    from test_provider_bridge import completed

    server = reserve.h
    original = server.server.state.dot_pool.config
    grant = server.home / ".dot_bridge" / "dot-pools.json"
    active = replace(original, revision="first", members=original.members[:1])
    server.stop()
    grant.parent.mkdir(exist_ok=True)
    grant.write_text("[]")
    rejected = threading.Event()

    def load(*args, **kw):
        grant = active
        if grant.principals != original.principals:
            rejected.set()
        return grant

    monkeypatch.setattr(http_server, "load_dot_pool", load)
    server.start()
    if credits == "codex":
        reserve.shares.set(*CODEX, 1, None)
        codex_limits.remember(tmp_path / "a")
        model = CODEX_MODEL
    else:
        reserve.limited["a"] = True
        model = DOT_MODEL
    body = dict(model=model, stream=True, input="hello")
    headers = {"thread-id": "waiting", "turn-id": "one", "x-dot-bridge-limit-wait": "1"}
    with clients(server) as pool:
        reply = pool.submit(server.post, PATH, body, headers)
        held(server, reply)
        # A new member with another principal's grant cannot serve the held request.
        active = replace(original, principals=frozenset(["different"]))
        grant.write_text("[{}]")
        assert rejected.wait(10)
        assert not reply.done()
        active = replace(original, members=original.members[::-1], labels=("b", "a"))
        grant.write_text("[{}, {}]")
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    assert reserve.turns[-1] == ("b", credits)
    assert server.server.state.dot_pool.config.members == active.members


def wait_for_checks(server, monkeypatch):
    manager = server.server.state.limit_waits
    step = Mock(wraps=manager._step)
    monkeypatch.setattr(manager, "_step", step)
    until(lambda: step.call_count >= 3)


def test_model_incompatible_member_does_not_trigger_repeated_dispatch(reserve, tmp_path, monkeypatch):
    from test_limit_wait import clients, held
    from test_provider_bridge import completed

    reserve.shares.set(*CODEX, 2, None)
    deadline = codex_limits.remember(tmp_path / "b")
    router = reserve.h.server.state.codex_pool
    original = router.dispatch
    calls = []

    def dispatch(*args, compatible, **kw):
        calls.append(1)
        return original(
            *args, compatible=lambda member, req: member.profile.name == "b" and compatible(member, req), **kw
        )

    monkeypatch.setattr(router, "dispatch", dispatch)
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "waiting")
        held(reserve.h, reply)
        wait_for_checks(reserve.h, monkeypatch)
        assert calls == [1]
        assert reserve.h.server.state.limit_waits.snapshot()["next_try"] == deadline
        codex_limits.served(codex_limits.ticket(tmp_path / "b"))
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"


def test_mixed_wait_remembers_closed_places_beside_a_window(reserve, tmp_path, clock, monkeypatch):  # noqa: F811
    from dot_bridge import dot_limits
    from test_limit_wait import clients, held, typed
    from test_provider_bridge import completed

    clock.return_value = time.time()
    reserve.h.stop()
    reserve.h.config["dot_model_members"] = (CODEX_MODEL + "=b",)
    reserve.h.start()
    dot_limits.remember_worker(tmp_path / "b", typed("limit"), turn="blocked")
    due = dot_limits.member_evidence(tmp_path / "b")["retry_after"]
    router = reserve.h.server.state.credit_pools[CODEX_MODEL]
    dispatch = Mock(wraps=router.dispatch)
    monkeypatch.setattr(router, "dispatch", dispatch)
    with clients(reserve.h) as executor:
        reply = executor.submit(machine_stream, reserve, "waiting")
        held(reserve.h, reply)
        wait_for_checks(reserve.h, monkeypatch)
        assert dispatch.call_count == 1 and reserve.h.server.state.limit_waits.snapshot()["next_try"] == due
        reserve.shares.set(*CODEX, 2, None)
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    assert reserve.turns == [("a", "codex")]


@pytest.mark.parametrize("first_credits", ["dot", "codex"])
def test_empty_refusal_moves_only_to_an_assigned_payer(reserve, first_credits):
    from test_provider_bridge import completed

    reserve.h.stop()
    dot = "a" if first_credits == "dot" else "b"
    reserve.h.config["dot_model_members"] = (CODEX_MODEL + "=" + dot,)
    reserve.h.start()
    reserve.shares.set(*CODEX, 1, None)
    if first_credits == "dot":
        reserve.limited["a"] = True
    else:
        reserve.full.add("a")
    assert completed(machine_stream(reserve, "one"))["output_text"] == "OK"
    assert reserve.turns == [("a", first_credits), ("b", "codex" if first_credits == "dot" else "dot")]


def test_refusing_member_excludes_incompatible_peers_from_429(reserve, tmp_path, monkeypatch):
    reserve.shares.set(*CODEX, 2, None)
    reserve.full.add("b")
    router = reserve.h.server.state.codex_pool
    original = router.dispatch

    def dispatch(*args, compatible, **kw):
        return original(
            *args, compatible=lambda member, req: member.profile.name == "b" and compatible(member, req), **kw
        )

    monkeypatch.setattr(router, "dispatch", dispatch)
    reply = reserve.ask("waiting")
    assert reply.status_code == 429 and reserve.turns == [("b", "codex")]
    assert reply.json()["error"]["retry_at"] == codex_limits.member_evidence(tmp_path / "b")["retry_after"]


def test_restored_sign_in_rechecks_an_excluded_member(reserve, tmp_path, monkeypatch):
    from conftest import write_auth_json
    from test_limit_wait import clients, held
    from test_provider_bridge import completed

    reserve.shares.set(*CODEX, 2, None)
    codex_limits.remember(tmp_path / "b")
    router = reserve.h.server.state.codex_pool
    original = router.dispatch
    restored = False

    def dispatch(*args, compatible, **kw):
        def offers(member, req):
            return (restored or member.profile.name != "a") and compatible(member, req)

        return original(*args, compatible=offers, **kw)

    monkeypatch.setattr(router, "dispatch", dispatch)
    with clients(reserve.h) as executor:
        reply = executor.submit(machine_stream, reserve, "waiting")
        held(reserve.h, reply)
        restored = True
        write_auth_json(tmp_path / "a", account_id="acct-a", user_id="user-a")
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    assert reserve.turns == [("a", "codex")]


def test_mixed_pool_skips_paused_login_check(reserve, monkeypatch):
    reserve.h.stop()
    reserve.h.config["dot_model_members"] = (CODEX_MODEL + "=b",)
    reserve.h.start()
    router = reserve.h.server.state.credit_pools[CODEX_MODEL]
    member = next(m for m in router.config.members if m.profile.name == "a")
    bundle = reserve.h.dispatcher._get_clients(member.profile)
    router._store.note(member.account, code="reauth_required")
    reserve.shares.pause("a", None, "codex")
    assert not router._check(member, time.monotonic() + 5)
    bundle.backend.list_dots.assert_not_called()


@pytest.mark.parametrize("timed", [False, True])
def test_pausing_first_window_updates_held_request_deadline(reserve, tmp_path, timed):
    from test_limit_wait import clients, held, waits
    from test_provider_bridge import completed

    now = int(time.time())
    first, later = (codex_limits._stamp(now + seconds) for seconds in (600, 18000))
    reserve.shares.set(*CODEX, 2, None)
    for name, deadline in (("a", first), ("b", later)):
        codex_limits.remember(tmp_path / name, deadline)
    with clients(reserve.h) as pool:
        reply = pool.submit(machine_stream, reserve, "waiting")
        held(reserve.h, reply)
        until(lambda: waits(reserve.h).get("next_try") == first)
        reserve.shares.pause("a", now + 900 if timed else None, "codex")
        expected = codex_limits._stamp(now + 900) if timed else later
        until(lambda: waits(reserve.h).get("next_try") == expected)
        codex_limits.served(codex_limits.ticket(tmp_path / "b"))
        assert completed(reply.result(ANSWER_S))["output_text"] == "OK"
    assert reserve.turns == [("b", "codex")]
