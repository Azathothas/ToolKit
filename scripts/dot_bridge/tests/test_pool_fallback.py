# SPDX-License-Identifier: 0BSD
"""Codex credits for a pool without Dot credits: only on request, only for a new request, and only so many starts."""

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from test_codex_reserve import CODEX_MODEL, DOT_MODEL, clock, h, reserve  # noqa: F401
from test_limit_wait import PATH
from test_managed_pool_credits import configure, wired  # noqa: F401
from test_worker_plane import tool_req

from dot_bridge import dot_limits, gateway, model_health, pool, replay, upstream
from dot_bridge.asb import RPC_METHODS
from dot_bridge.cli import _build_parser
from dot_bridge.errors import (
    AsbRpcError,
    AuthError,
    BridgeError,
    UsageLimitExceededError,
    WorkspaceCreditsExhaustedError,
)
from dot_bridge.gateway_share import CODEX, Shares


def restart(r, **config):
    r.h.stop()
    r.h.config.update(config)
    r.h.start()


@pytest.fixture
def enabled(reserve):  # noqa: F811
    restart(reserve, codex_fallback_model=CODEX_MODEL, codex_daily_limit=2, codex_models=())
    reserve.shares.set(*CODEX, 5, None)
    return reserve


def pause(r):
    for name in ("a", "b"):
        r.shares.pause(name, None, "dot")


def record_limits(tmp_path, names="ab"):
    for name in names:
        error = UsageLimitExceededError("limit", status_code=429, codex_error_info="USAGE_LIMIT_EXCEEDED")
        dot_limits.remember_worker(tmp_path / name, error)
        assert dot_limits.blocked(dot_limits.health(tmp_path / name))


def billed(r, name):
    return sum(credits == name for _, credits in r.turns)


def refuse_dot(r, error):
    """The service refuses each Dot submission with this error. Codex works."""
    asb, fresh = r.h.asb, set()
    prewarm, send = asb.prewarm, asb.add_user_message

    def noted(**kw):
        reply = prewarm(**kw)
        fresh.add(reply["thread"]["id"])
        return reply

    def refused(thread, *args, **kwargs):
        if thread in fresh:
            return send(thread, *args, **kwargs)
        raise error()

    asb.prewarm, asb.add_user_message = noted, refused


def forbidden(text):
    with pytest.raises(BridgeError) as caught:
        upstream.check_status(None, httpx.Response(403, json={"detail": text}))
    return caught.value


def test_switch_stays_after_restart_and_counts(enabled):
    r = enabled
    first = r.ask("thread", DOT_MODEL)
    pause(r)
    history = ("hello", first.json()["output"][-1], "next")
    second = r.ask("thread", DOT_MODEL, history)
    assert second.status_code == 200 and second.headers["x-dot-bridge-billing"] == "codex"
    assert second.json()["model"] == DOT_MODEL
    assert "hello" in str(r.h.asb.added[-1])
    assert r.h.log(2)[-1]["billing"] == "codex"
    restart(r)
    r.shares.resume("a")
    more = (*history, second.json()["output"][-1], "more")
    assert r.ask("thread", DOT_MODEL, more).status_code == 200
    assert [credit for _, credit in r.turns] == ["dot", "codex", "codex"]
    assert r.ask("other", DOT_MODEL).headers["x-dot-bridge-billing"] == "dot"
    pause(r)
    assert r.ask("new", DOT_MODEL).status_code == 429
    assert len(r.turns) == 4


def test_an_idle_conversation_returns_to_dot(enabled, monkeypatch):
    r = enabled
    pause(r)
    first = r.ask("thread", DOT_MODEL)
    assert first.headers["x-dot-bridge-billing"] == "codex"
    r.shares.resume("a")
    r.shares.resume("b")
    monkeypatch.setattr(pool, "RETURN", 0)
    back = r.ask("thread", DOT_MODEL, ("hello", first.json()["output"][-1], "next"))
    assert back.status_code == 200 and back.headers["x-dot-bridge-billing"] == "dot"
    assert "hello" in str(r.h.asb.added[-1])


# --- who pays


@pytest.mark.parametrize("state", ["open", "limited", "paused"])
def test_a_model_that_dot_does_not_have_finds_no_payer(enabled, tmp_path, state):
    r = enabled
    if state == "limited":
        record_limits(tmp_path)
    if state == "paused":
        assert r.ask("warm", DOT_MODEL).status_code == 200  # The catalog is known.
        pause(r)
    before = len(r.turns)
    reply = r.ask("typo", "absent")
    restart(r, codex_fallback_model=None, codex_daily_limit=None, allow_codex_credits=False)
    plain = r.ask("plain", "absent")
    assert reply.status_code == plain.status_code >= 400
    assert reply.json()["error"]["code"] == plain.json()["error"]["code"]
    assert len(r.turns) == before


def test_a_model_that_dot_refuses_finds_no_payer(enabled, tmp_path, monkeypatch):
    monkeypatch.setattr(model_health, "refused_models", lambda home: {DOT_MODEL: {}})
    assert enabled.ask("open", DOT_MODEL).status_code >= 400
    record_limits(tmp_path)
    assert enabled.ask("limited", DOT_MODEL).status_code >= 400
    assert not enabled.turns


OFF = {
    "no credits": lambda: WorkspaceCreditsExhaustedError("The workspace is out of credits.", status_code=429),
    "deactivated": lambda: forbidden("Your account has been deactivated."),
}


@pytest.mark.parametrize("error", OFF.values(), ids=OFF)
@pytest.mark.parametrize("limited", ["", "a"], ids=["both off", "one limited"])
def test_an_account_that_the_service_switched_off(enabled, tmp_path, error, limited):
    record_limits(tmp_path, limited)
    refuse_dot(enabled, error)
    reply = enabled.ask("one", DOT_MODEL)
    assert reply.status_code == 200 and reply.headers["x-dot-bridge-billing"] == "codex"
    assert billed(enabled, "dot") == 0 and billed(enabled, "codex") == 1
    assert "switched_off" in enabled.shares.fallback_usage(2)["reason"]


OTHER = {
    "plan": lambda: forbidden("Your plan does not include this model."),
    "sign-in": lambda: AuthError("signed out"),
    "unreachable": lambda: AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=503),
}


@pytest.mark.parametrize("error", OTHER.values(), ids=OTHER)
def test_other_trouble_of_an_account_is_no_reason(enabled, tmp_path, error):
    record_limits(tmp_path, "a")
    refuse_dot(enabled, error)
    assert enabled.ask("one", DOT_MODEL).status_code >= 400
    assert not enabled.turns


def test_without_codex_places_the_answer_is_the_one_of_dot(enabled, tmp_path):
    enabled.shares.set(*CODEX, 0, None)
    record_limits(tmp_path)
    reply = enabled.ask("one", DOT_MODEL)
    assert reply.status_code == 400 and reply.json()["error"]["code"] == dot_limits.WORKER
    assert reply.headers.get("x-dot-bridge-billing") != "codex" and not enabled.turns


# --- never twice


def test_admitted_limit_cannot_switch_even_on_repeat(enabled):
    r = enabled
    r.limited.update(a=True, b=True)
    assert r.ask("admitted", DOT_MODEL).status_code == 400
    assert r.ask("admitted", DOT_MODEL).status_code == 400
    assert {c for _, c in r.turns} == {"dot"}
    assert r.ask("fresh", DOT_MODEL).headers["x-dot-bridge-billing"] == "codex"
    assert r.ask("another", DOT_MODEL).status_code == 200
    capped = r.ask("cap", DOT_MODEL)
    assert capped.status_code == 400 and capped.json()["error"]["code"] == dot_limits.WORKER


@pytest.mark.parametrize("taken", [True, False], ids=["the service took it", "it never arrived"])
@pytest.mark.parametrize("dies", [False, True], ids=["connection breaks", "gateway dies"])
def test_a_lost_dot_submission_never_reaches_codex(enabled, tmp_path, monkeypatch, taken, dies):
    """No conversation and no turn id: only what was written before the submission can tell."""
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 2.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0.5)
    r, asb, store = enabled, enabled.h.asb, tmp_path / "pool" / "affinity.sqlite3"
    send, at_death = asb.add_user_message, []

    def lose(*args, **kwargs):
        if at_death:
            return send(*args, **kwargs)
        at_death.append(store.read_bytes())
        if taken:
            send(*args, **kwargs)
        raise AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    asb.add_user_message = lose
    body = dict(model=DOT_MODEL, input="hello")
    replies = [r.h.post(PATH, body, {}).status_code]
    assert at_death
    if dies:
        r.h.stop()
        store.write_bytes(at_death[0])  # What a gateway leaves that ends in the middle of the submission.
        r.h.start()
    record_limits(tmp_path)
    end = time.monotonic() + 6  # Longer than the time after which the pool gives the lost turn up.
    while time.monotonic() < end:
        replies.append(r.h.post(PATH, body, {}).status_code)
        time.sleep(0.3)
    print("SEEN", replies)
    assert billed(r, "codex") == 0
    assert r.h.post(PATH, dict(body, input="other"), {}).headers["x-dot-bridge-billing"] == "codex"


def test_a_proven_refusal_takes_only_its_own_mark_away(enabled, tmp_path):
    from dot_bridge.affinity import Affinity
    from dot_bridge.pool_credits import Fallback

    fallback = Fallback(CODEX_MODEL, lambda codex: None, enabled.shares, 2, fresh=True)
    store = Affinity(tmp_path / "marks")
    assert fallback.mark(store, "one") and fallback.began(store, "one")
    assert not fallback.mark(store, "one"), "an earlier submission keeps its mark"
    fallback.unmark(store, "one")
    assert not fallback.began(store, "one")
    store.path.unlink()
    store.path.write_bytes(b"no database" * 100)
    assert fallback.began(store, "one"), "unreadable marks prove nothing"


# --- the number of starts


def test_the_result_of_a_call_is_no_start(enabled):
    r = enabled
    restart(r, codex_daily_limit=1)
    pause(r)
    answer = r.h.asb.script

    def script(thread, turn, text):
        answer(thread, turn, text)
        return [tool_req(thread, turn, "r", "local__exec_command", {"cmd": "x"})]

    r.h.asb.script = script
    tools = [dict(type="function", name="exec_command", parameters=dict(type="object"))]
    first = r.ask("one", DOT_MODEL, tools=tools)
    assert first.status_code == 200 and first.headers["x-dot-bridge-billing"] == "codex"
    call = first.json()["output"][-1]
    assert call["type"] == "function_call" and r.shares.fallback_usage(1)["used"] == 1
    result = dict(type="function_call_output", call_id=call["call_id"], output="done")
    second = r.ask("one", DOT_MODEL, ("hello", call, result), tools=tools)
    assert second.status_code == 200 and second.headers["x-dot-bridge-billing"] == "codex"
    assert r.shares.fallback_usage(1)["used"] == 1 and len(r.turns) == 1


def on_codex(r):
    """A conversation that used the only start of the day. Gives its whole history with one more message."""
    restart(r, codex_daily_limit=1)
    pause(r)
    first = r.ask("one", DOT_MODEL)
    assert first.headers["x-dot-bridge-billing"] == "codex"
    return "hello", first.json()["output"][-1], "next"


def test_a_used_up_limit_lets_the_conversation_go_back_to_dot(enabled):
    history = on_codex(enabled)
    enabled.shares.resume("a")
    enabled.shares.resume("b")
    back = enabled.ask("one", DOT_MODEL, history)
    assert back.status_code == 200 and back.headers["x-dot-bridge-billing"] == "dot"
    assert "hello" in str(enabled.h.asb.added[-1])
    assert billed(enabled, "codex") == 1


def test_a_used_up_limit_without_a_way_back_is_the_refusal_of_dot(enabled):
    history = on_codex(enabled)
    closed = enabled.ask("one", DOT_MODEL, history)
    assert closed.status_code == 429 and closed.json()["error"]["code"] == "gateway_share_limit"  # Paused.
    enabled.shares.resume("a")
    enabled.shares.resume("b")
    part = enabled.ask("one", DOT_MODEL, ("only the end",))
    error = part.json()["error"]
    assert part.status_code == 400 and error["code"] == dot_limits.WORKER
    assert error["retry_after"] == enabled.shares.fallback_usage(1)["reset"]
    assert len(enabled.turns) == 1


def test_one_place_left_across_connections(tmp_path):
    def claim(i):
        return Shares(tmp_path).fallback_usage(1, reason="paused")["reserved"]

    with ThreadPoolExecutor(4) as workers:
        assert sum(workers.map(claim, range(8))) == 1


def test_an_unreadable_counter_spends_nothing(enabled, tmp_path):
    r = enabled
    with r.shares.transaction() as db:
        db.execute("CREATE TABLE fallback(broken TEXT)")
    record_limits(tmp_path)
    reply = r.ask("one", DOT_MODEL)
    assert reply.status_code == 400 and reply.json()["error"]["code"] == dot_limits.WORKER
    assert not r.turns
    settings = SimpleNamespace(codex_fallback_model=CODEX_MODEL, codex_daily_limit=2)
    assert "error" in gateway.fallback_status(r.h.home, settings)


def test_a_counter_that_breaks_before_the_start_spends_nothing(enabled, tmp_path, monkeypatch):
    usage = Shares.fallback_usage

    def broken(self, limit, *, reason=None):
        if reason:
            raise BridgeError("disk full")
        return usage(self, limit)

    monkeypatch.setattr(Shares, "fallback_usage", broken)
    record_limits(tmp_path)
    reply = enabled.ask("one", DOT_MODEL)
    assert reply.status_code == 400 and reply.json()["error"]["code"] == dot_limits.WORKER
    assert not enabled.turns


# --- the setting


def test_fallback_setting(wired):  # noqa: F811
    home, port = wired
    consent = ("--dot-pool", "pair", "--allow-codex-credits", "--codex-fallback-model", CODEX_MODEL)
    configure(home, "--port", str(port), *consent)
    status = gateway.manage(home, "start")
    assert status["healthy"]
    info = gateway.manage(home, "status")["codex_fallback"]
    assert info["enabled"] and info["starts_per_day"] == 5 and info["starts_today"] == 0
    assert "starts, not an amount" in info["note"] and not any("spen" in key for key in info)
    configure(home, "--codex-daily-limit", "9")
    assert gateway._saved_settings(home)["codex_daily_limit"] == 9
    configure(home, "--no-codex-fallback")
    assert not gateway._saved_settings(home).get("allow_codex_credits")


def test_the_help_says_that_it_counts_starts(capsys):
    for command in ("serve", "gateway"):
        with pytest.raises(SystemExit):
            _build_parser().parse_args([command, "--help"])
        text = " ".join(capsys.readouterr().out.split())
        assert "Counts starts, not an amount: one start can cost any amount" in text
