# SPDX-License-Identifier: 0BSD
"""A pool gives named models Codex credits: only on request, only up to a number, and never instead of Dot credits."""

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_limit_wait import PATH, clock, h, pooled  # noqa: F401
from test_worker_plane import done, notif, tool_req

from dot_bridge import cli, codex_limits, gateway
from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error
from dot_bridge.gateway_share import CODEX, Shares
from dot_bridge.machine_link import read_json

CODEX_MODEL, DOT_MODEL = "gpt-6.3-astra", "gpt-6.2-sol"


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
            info = {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"}
            return [_unwrap_asb_error(RPC_METHODS["ATTACH"], None, {"codexErrorInfo": info, "message": "limit"})]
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
        return h.post(PATH, body, {"thread-id": thread})

    return SimpleNamespace(h=h, ask=ask, turns=turns, full=full, limited=limited, shares=Shares(h.home))


def test_codex_stays_closed_until_the_operator_names_a_number(reserve):
    reply = reserve.ask("one")
    assert reply.status_code == 429 and reply.json()["error"]["code"] == "gateway_share_limit"
    assert not reserve.turns
    assert reserve.ask("two", DOT_MODEL).status_code == 200
    assert [credits for _, credits in reserve.turns] == ["dot"]


def test_three_conversations_at_a_time_over_all_accounts(reserve):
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


@pytest.mark.parametrize("runs", [True, False], ids=["a command runs", "it has answered"])
def test_a_place_is_free_a_minute_after_the_answer(reserve, monkeypatch, runs):
    """Five workers shared three places. Two waited a quarter of an hour for places of workers that had finished."""
    from dot_bridge import gateway_share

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
    refused = reserve.ask("second")
    # The client waits as long as it is told, and the place can be free much earlier.
    assert refused.status_code == 429 and 0 < int(refused.headers["retry-after"]) <= 60
    later = time.time() + 70
    monkeypatch.setattr(gateway_share, "time", SimpleNamespace(time=lambda: later))
    assert reserve.ask("second").status_code == (429 if runs else 200)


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
    assert reserve.h.log(3)[-1]["billing"] == reply.headers["x-dot-bridge-billing"] == "none"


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
