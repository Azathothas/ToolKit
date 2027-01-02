# SPDX-License-Identifier: 0BSD
"""Codex credits for a pool without Dot credits: only on request, only for a new request, and only so many starts."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_codex_reserve import CODEX_MODEL, DOT_MODEL, clock, h, reserve  # noqa: F401
from test_fix32_f5 import error_for
from test_limit_wait import PATH
from test_managed_pool_credits import configure, wired  # noqa: F401
from provider_harness import TOKEN
from test_worker_plane import done, notif, tool_req

from dot_bridge import (
    dot_limits,
    gateway,
    gateway_restart,
    http_server,
    limit_wait,
    model_health,
    pool,
    pool_credits,
    replay,
    upstream,
)
from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error
from dot_bridge.cli import _build_parser
from dot_bridge.errors import (
    AsbRpcError,
    AuthError,
    BridgeError,
    UsageLimitExceededError,
    ValidationError,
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


@pytest.mark.parametrize("second", ["full", "at a pace", "without a pace"])
def test_the_status_announces_the_second_payer_before_the_limit(tmp_path, monkeypatch, second):
    """Every Dot account has to be full, so the last one counts. One without a pace gives no time at all."""
    homes = [tmp_path / name for name in "ab"]
    times = {homes[0]: dot_limits._stamp(time.time() + 1800)}
    if second == "at a pace":
        times[homes[1]] = dot_limits._stamp(time.time() + 3600)
    monkeypatch.setattr(dot_limits, "health", lambda home: {"full": second == "full" and home == homes[1]})
    monkeypatch.setattr(dot_limits, "blocked", lambda evidence: evidence["full"])
    monkeypatch.setattr(dot_limits, "repeated_estimate", lambda home: {"estimated_empty_at": times.get(home)})
    members = [SimpleNamespace(profile=SimpleNamespace(codex_home=home)) for home in homes]
    monkeypatch.setattr(gateway, "_managed_pool", lambda *args, **kwargs: SimpleNamespace(members=members))
    settings = SimpleNamespace(dot_pool="pair", codex_fallback_model=CODEX_MODEL, codex_daily_limit=None)
    status = gateway.fallback_status(tmp_path, settings)
    if second == "without a pace":
        assert "expected_at" not in status and "expected" not in status
        return
    assert status["expected_at"] == (times[homes[1]] if second == "at a pace" else times[homes[0]])
    assert status["expected"].startswith("Estimate: ") and status["expected_at"][11:16] in status["expected"]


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
    send, at_death, over = asb.add_user_message, [], []

    def lose(*args, **kwargs):
        if over:
            return send(*args, **kwargs)
        # The whole first request loses what it sends. On a slow machine it sends again what never arrived, and an
        # answer would end the message: the same words are a new one then, and Codex may take it.
        at_death.append(store.read_bytes())
        if taken:
            send(*args, **kwargs)
        raise AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    asb.add_user_message = lose
    body = dict(model=DOT_MODEL, input="hello")
    replies = [r.h.post(PATH, body, {}).status_code]
    over.append(True)
    assert at_death and replies != [200]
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

    fallback = Fallback(CODEX_MODEL, lambda codex: None, enabled.shares, 2)
    store = Affinity(tmp_path / "marks")
    fallback.bind(store, "one", 3600)
    assert fallback.payer() is None
    fallback.submit("first", "dot")
    fallback.submit("second", "dot")
    fallback.refused("second")
    assert fallback.payer() == "dot", "an earlier submission keeps its line"
    fallback.refused("first")
    assert fallback.payer() is None
    store.path.unlink()
    store.path.write_bytes(b"no database" * 100)
    assert fallback.payer() == "dot", "unreadable marks prove nothing"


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
    assert part.status_code == 429 and error["code"] == "gateway_share_limit"
    # Dot is open. The answer must not speak of a Dot limit that does not exist.
    assert "complete history" in error["message"] and "quota exhausted" not in error["message"]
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

    def broken(self, limit, *, reason=None, give_back=None):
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
    assert (
        info["enabled"] and info["limit_per_day"] is None and info["answered_today"] == 0 and info["left_today"] is None
    )
    assert "Each message that Codex answers counts as one" in info["note"] and not any("spen" in key for key in info)
    assert "No daily number is set" in info["note"] and "--codex-daily-limit N sets one" in info["note"]
    configure(home, "--codex-daily-limit", "9")
    assert gateway._saved_settings(home)["codex_daily_limit"] == 9
    configure(home, "--codex-daily-limit", "none")
    assert "codex_daily_limit" not in gateway._saved_settings(home)
    configure(home, "--no-codex-fallback")
    assert not gateway._saved_settings(home).get("allow_codex_credits")


def test_the_help_says_what_counts(capsys):
    for command in ("serve", "gateway"):
        with pytest.raises(SystemExit):
            _build_parser().parse_args([command, "--help"])
        text = " ".join(capsys.readouterr().out.split())
        assert "Each message that Codex answers counts as one" in text and "One message can cost any amount" in text


# --- an accepted turn that the limit ended at once


LIMIT = {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"}


def limit_over_attach():
    """As in a real case: the service accepts the message, and 11 ms later the stream ends with the typed limit."""
    return _unwrap_asb_error(
        RPC_METHODS["ATTACH"], None, {"code": "UNKNOWN", "codexErrorInfo": LIMIT, "message": "You have hit your limit."}
    )


# The whole list of a real turn that met the limit at once. A turn that had worked before the limit showed 50 items more.
SEEN = {"userMessage": {"content": []}, "startedAtMs": 1, "completedAtMs": 2}


def service_shows(r, *, limited="ab", turns=None, items=None, events=()):
    """Dot ends each message of these accounts with the limit. The list of turns shows that, or what `turns` says."""
    asb, answer, script = r.h.asb, r.h.asb.script, r.h.asb.script
    for name in limited:
        r.limited[name] = True

    def ended(thread, turn, text):
        out = answer(thread, turn, text)
        name, credits = r.turns[-1]
        if credits == "codex" or not r.limited[name]:
            return out
        row = dict(id=turn, status="TURN_STATUS_FAILED", error={"codexErrorInfo": LIMIT, "message": "limit"})
        asb.listed_turns[thread] = turns(row) if turns else [row]
        return [*events, limit_over_attach()]

    asb.script = ended
    asb.list_items = lambda thread, turn_id=None, **kw: {"items": items or [SEEN]}
    return script


def test_a_message_that_dot_ended_at_once_goes_on_with_codex(enabled):
    r = enabled
    service_shows(r)
    reply = r.ask("one", DOT_MODEL)
    assert reply.status_code == 200 and reply.headers["x-dot-bridge-billing"] == "codex"
    assert reply.headers["x-dot-bridge-fallback-reason"] == "limit"
    assert sorted(c for _, c in r.turns) == ["codex", "dot", "dot"]  # Each Dot account once, and the answer once.
    row = r.h.log(3)[-1]  # The two accounts of Dot that refused have a row each.
    assert row["billing"] == "codex" and row["fallback_reason"] == "limit"


def test_another_open_dot_account_comes_first(enabled):
    r = enabled
    service_shows(r, limited="a")
    for number in range(4):
        reply = r.ask(f"c{number}", DOT_MODEL)
        assert reply.status_code == 200 and reply.headers["x-dot-bridge-billing"] == "dot"
    assert billed(r, "codex") == 0


@pytest.mark.parametrize("repeat", ["same", "no stream", "cache key"])
def test_an_accepted_turn_without_proof_stays_on_dot(enabled, repeat):
    r = enabled
    service_shows(r, items=[{"userMessage": {"content": []}}, {"reasoning": {}}])
    body = dict(model=DOT_MODEL, input="hello", stream=False)
    assert r.h.post(PATH, body, {}).headers.get("x-dot-bridge-billing") != "codex"
    change = {"same": {}, "no stream": {"stream": True}, "cache key": {"prompt_cache_key": "other"}}[repeat]
    r.h.post(PATH, body | change, {"X-Dot-Bridge-Limit-Wait": "0"})
    assert billed(r, "codex") == 0
    assert r.h.post(PATH, dict(body, input="another"), {}).headers["x-dot-bridge-billing"] == "codex"


def proof(**change):
    """A turn that the service ended with the limit, in all that the proof reads."""
    cause = limit_over_attach()
    rows = [dict(id="t2", status="TURN_STATUS_FAILED"), dict(id="t1", status="TURN_STATUS_COMPLETED")]
    asb = SimpleNamespace(
        list_turns=lambda *a, **k: {"turns": change.get("turns", rows)},
        list_items=lambda *a, **k: {"items": change.get("items", [{"id": "i", "userMessage": {"content": []}}])},
    )
    session = SimpleNamespace(pool=SimpleNamespace(asb=asb), thread_id="thread")
    handle = dict(turn_id="t2", session=session, status="failed", upstream_error=cause, first_output_ms=None)
    handle = SimpleNamespace(**(handle | dict(partial_text="", usage={}) | change.get("handle", {})))
    binding = SimpleNamespace(**(dict(calls={}, paused={}) | change.get("binding", {})))
    receipt = SimpleNamespace(data=dict(turn_id="t2", baseline="t1") | change.get("receipt", {}))
    receipt.events = change.get("events", [("response.created", "{}"), ("response.in_progress", "{}")])
    if "slow" in change:
        asb.list_turns = Mock(side_effect=change["slow"])
    exchange = SimpleNamespace(handle=handle, binding=binding, _output_seen=change.get("output", False))
    return pool_credits.missing_proof(exchange, receipt)


def test_the_proof_holds_for_a_turn_that_did_nothing():
    assert proof() is None
    assert proof(items=[SEEN]) is None
    assert proof(turns=[dict(id="t2", status="TURN_STATUS_FAILED")], receipt={"baseline": None}) is None


ROW = dict(id="t2", status="TURN_STATUS_FAILED")
OLD = dict(id="t1", status="TURN_STATUS_COMPLETED")


@pytest.mark.parametrize(
    "missing",
    [
        dict(handle=dict(status="running")),
        dict(handle=dict(turn_id=None)),
        dict(handle=dict(upstream_error=None)),
        dict(handle=dict(upstream_error=AsbRpcError("gone", method="Attach", rpc_code="UNKNOWN"))),
        dict(handle=dict(upstream_error=UsageLimitExceededError("limit", status_code=429))),
        dict(handle=dict(first_output_ms=5)),
        dict(handle=dict(partial_text="half")),
        dict(handle=dict(usage={"output_tokens": 1})),
        dict(handle=dict(usage={"input_tokens": 9})),
        dict(output=True),
        dict(binding=dict(calls={"c": "r"})),
        dict(binding=dict(paused={"calls": {}})),
        dict(receipt=dict(turn_id="t9")),
        dict(receipt=dict(attempted=["r"])),
        dict(receipt=dict(baseline="t0")),
        dict(turns=[]),
        dict(turns=[OLD]),
        dict(turns=[dict(ROW, status="TURN_STATUS_IN_PROGRESS"), OLD]),
        dict(turns=[dict(ROW, status="TURN_STATUS_COMPLETED"), OLD]),
        dict(turns=[dict(id="t2"), OLD]),
        dict(turns=[dict(ROW, id="t3"), ROW]),
        dict(turns=[ROW, dict(id="t3", status="TURN_STATUS_FAILED")]),
        dict(slow=TimeoutError("slow")),
        dict(slow=BridgeError("no answer")),
        dict(items=[{"userMessage": {}}, {"reasoning": {}}]),
        dict(items=[{"userMessage": {}}, {"commandExecution": {}}]),
        dict(items=[{"agentMessage": {"text": ""}}]),
        dict(items=[SEEN, {"reasoning": {}, "startedAtMs": 3, "completedAtMs": 4}]),
        dict(items=[dict(SEEN, reasoning={})]),
        dict(items=None),
        dict(items=[]),
        dict(receipt=dict(rebuilt=True)),
        dict(events=[("response.output_text.delta", "{}")]),
    ],
    ids=lambda change: " ".join(f"{k}:{v}"[:60] for k, v in change.items()),
)
def test_the_proof_needs_every_sign(missing):
    assert proof(**missing)


@pytest.mark.parametrize(
    "extra",
    [
        {"previous_response_id": "resp_1"},
        {"input": [{"type": "message", "role": "user", "content": [{"type": "input_image", "file_id": "f"}]}]},
    ],
)
def test_only_a_complete_history_without_files_changes_the_payer(enabled, extra):
    r = enabled
    service_shows(r)
    r.h.post(PATH, dict(model=DOT_MODEL, input="hello") | extra, {"thread-id": "one"})
    assert billed(r, "codex") == 0


def test_a_client_that_left_gets_no_second_payer(enabled, monkeypatch):
    r = enabled
    service_shows(r)
    real = pool_credits.missing_proof
    handler = {}

    def left(exchange, receipt):
        handler["asked"] = True
        return real(exchange, receipt)

    monkeypatch.setattr(pool_credits, "missing_proof", left)
    server = r.h.server.RequestHandlerClass
    monkeypatch.setattr(server, "_disconnected", lambda self: bool(r.turns))
    try:
        r.ask("one", DOT_MODEL)
    except httpx.HTTPError:
        pass
    time.sleep(0.5)
    assert billed(r, "codex") == 0 and not handler


@pytest.mark.parametrize("after", ["the proof", "the submission"])
def test_a_gateway_that_dies_between_the_payers_runs_nothing_twice(enabled, monkeypatch, after):
    """Nothing but the notes on the disk is left. The message has no conversation and no id."""
    r = enabled
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 1.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0.5)
    service_shows(r)
    send, died = r.h.asb.add_user_message, []

    class Dead(BaseException):
        pass

    if after == "the proof":
        forget = pool_credits.Fallback.forget

        def noted(self, attempt):
            forget(self, attempt)
            if not died and len(r.turns) == 2:
                died.append(True)
                raise Dead

        monkeypatch.setattr(pool_credits.Fallback, "forget", noted)
    else:

        def lost(thread, text, **kw):
            out = send(thread, text, **kw)
            if r.turns[-1][1] == "codex" and not died:
                died.append(True)
                raise Dead
            return out

        r.h.asb.add_user_message = lost
    body = dict(model=DOT_MODEL, input="hello", stream=False)
    try:
        r.h.post(PATH, body, {})
    except httpx.HTTPError:
        pass
    assert died
    restart(r)
    for name in "ab":  # Dot is open again. Nobody may run there what Codex runs already.
        r.limited[name] = after == "the proof"
    before = len(r.turns)
    r.h.post(PATH, dict(body, user="someone"), {})
    assert billed(r, "codex") == (1 if after == "the proof" else billed(r, "codex"))
    assert after == "the proof" or "dot" not in [c for _, c in r.turns[before:]]


@pytest.mark.parametrize("first", ["did nothing", "reasoning", "unreadable"])
def test_each_dot_account_that_took_the_message_needs_its_own_proof(enabled, first):
    """The first account took the message before the second one. What the second one proves says nothing about it."""
    r, asb = enabled, enabled.h.asb
    service_shows(r)
    items = asb.list_items

    def of_the_first(thread):
        return asb.added and thread == asb.added[0]["thread"]

    def list_items(thread, turn_id=None, **kw):
        if first == "reasoning" and of_the_first(thread):
            return {"items": [{"userMessage": {"content": []}}, {"reasoning": {"summary": []}}]}
        if first == "unreadable" and of_the_first(thread):
            raise BridgeError("no answer")
        return items(thread, turn_id=turn_id, **kw)

    asb.list_items = list_items
    r.h.post(PATH, dict(model=DOT_MODEL, input="hello", stream=False), {"thread-id": "one"})
    assert billed(r, "codex") == (first == "did nothing")


@pytest.mark.parametrize("before", ["the answer went out", "the answer got lost"])
def test_the_same_words_later_are_a_new_message_only_after_the_answer(enabled, monkeypatch, before):
    """No conversation and no id. A later proof must not cover what an earlier submission did."""
    r = enabled
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 1.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0.5)
    body = dict(model=DOT_MODEL, input="hello", stream=False)
    if before == "the answer got lost":
        send, lost = r.h.asb.add_user_message, []

        def lose(*args, **kwargs):
            out = send(*args, **kwargs)
            if not lost:
                lost.append(True)
                raise AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)
            return out

        r.h.asb.add_user_message = lose
    r.h.post(PATH, body, {})
    assert r.turns == [(r.turns[0][0], "dot")]
    service_shows(r)
    r.h.post(PATH, dict(body, user="someone"), {})
    assert billed(r, "codex") == (before == "the answer went out")


def test_a_client_that_left_in_the_middle_has_no_answer(enabled):
    """It read the first words of a stream. The turn goes on to its end, and then the same words come again."""
    r, asb = enabled, enabled.h.asb
    answer, go_on = asb.script, threading.Event()

    def script(thread, turn, text):
        out = answer(thread, turn, text)

        def late():
            go_on.wait(20)
            asb.feed(thread).put(done(thread, turn))

        threading.Thread(target=late, daemon=True).start()
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="working", itemId="m"), *out[:0]]

    asb.script = script
    body = dict(model=DOT_MODEL, input="hello", stream=True)
    head = {"X-Dot-Bridge-Limit-Wait": "0", "Authorization": "Bearer " + TOKEN}
    with httpx.stream("POST", r.h.base + PATH, json=body, headers=head, timeout=20) as reply:
        for piece in reply.iter_text():
            if "working" in piece:
                break
    go_on.set()
    end = time.monotonic() + 15
    while time.monotonic() < end and not r.h.log(1)[-1].get("outcome"):
        time.sleep(0.1)
    time.sleep(0.5)
    asb.script = answer
    service_shows(r)
    r.h.post(PATH, dict(body, user="someone"), {"X-Dot-Bridge-Limit-Wait": "0"})
    assert billed(r, "codex") == 0


@pytest.mark.parametrize("patience", [1, 30], ids=["gives up", "waits"])
def test_a_client_without_a_stream_that_gives_up_has_no_answer(enabled, monkeypatch, patience):
    """A library with a timeout closes the connection, and the answer is written into nowhere. Then it asks again."""
    r, asb = enabled, enabled.h.asb
    answer = asb.script

    def script(thread, turn, text):
        out = answer(thread, turn, text)
        threading.Timer(2, lambda: [asb.feed(thread).put(event) for event in out]).start()
        return []

    asb.script = script
    handler = r.h.server.RequestHandlerClass
    send, first = handler._send_json, []

    def accepted(self, status, *args, **kwargs):
        # The system takes all bytes of an answer, also if the other side has closed the connection already.
        if patience == 1 and status == 200 and not first:
            first.append(True)
            self.wfile = Mock(write=len)
        send(self, status, *args, **kwargs)

    monkeypatch.setattr(handler, "_send_json", accepted)
    body, head = dict(model=DOT_MODEL, input="hello", stream=False), {"Authorization": "Bearer " + TOKEN}
    # A new connection for each request, and it closes at once after a complete answer.
    try:
        assert httpx.post(r.h.base + PATH, json=body, headers=head, timeout=patience).status_code == 200
    except httpx.ReadTimeout:
        assert patience == 1
    end = time.monotonic() + 15
    while time.monotonic() < end and not r.h.log(1):
        time.sleep(0.1)
    time.sleep(0.5)
    asb.script = answer
    service_shows(r)
    r.h.post(PATH, dict(body, user="someone"), {})
    assert billed(r, "codex") == (patience == 30)


def test_a_lost_result_of_a_call_keeps_the_line_of_its_message(enabled, monkeypatch):
    """Dot answered a message with a call, and the result of the call got lost. Then the message comes again."""
    r, asb = enabled, enabled.h.asb
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 1.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0.5)
    answer = asb.script

    def script(thread, turn, text):
        out = answer(thread, turn, text)
        return out if len(r.turns) > 1 else [tool_req(thread, turn, "r", "local__exec_command", {"cmd": "x"})]

    def lost(*args):
        raise AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    asb.script, asb.on_tool = script, lost
    items = [dict(type="message", role="user", content=[dict(type="input_text", text="hello")])]
    tools = [dict(type="function", name="exec_command", parameters=dict(type="object"))]
    body = dict(model=DOT_MODEL, input=items, tools=tools, stream=False)
    call = r.h.post(PATH, body, {}).json()["output"][-1]
    result = dict(type="function_call_output", call_id=call["call_id"], output="done")
    r.h.post(PATH, dict(body, input=[*items, call, result]), {})
    asb.script = answer
    service_shows(r)
    r.h.post(PATH, body, {})
    assert billed(r, "codex") == 0


def test_the_same_words_after_an_answer_of_codex_go_to_dot_again(enabled):
    r = enabled
    restart(r, codex_daily_limit=3)
    pause(r)
    body = dict(model=DOT_MODEL, input="ping", stream=False)
    assert r.h.post(PATH, body, {}).headers["x-dot-bridge-billing"] == "codex"
    r.shares.resume("a")
    r.shares.resume("b")
    for _ in range(3):
        reply = r.h.post(PATH, body, {})
        assert reply.status_code == 200 and reply.headers["x-dot-bridge-billing"] == "dot"
    assert r.shares.fallback_usage(3)["used"] == 1


def test_a_lost_message_on_codex_never_runs_on_dot_as_well(enabled, monkeypatch):
    r = enabled
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 1.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0.5)
    pause(r)
    send = r.h.asb.add_user_message

    def lose(*args, **kwargs):
        send(*args, **kwargs)
        raise AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    r.h.asb.add_user_message = lose
    body = dict(model=DOT_MODEL, input="ping", stream=False)
    r.h.post(PATH, body, {})
    r.h.asb.add_user_message = send
    r.shares.resume("a")
    r.shares.resume("b")
    r.h.post(PATH, dict(body, user="someone"), {})
    assert billed(r, "codex") >= 1 and billed(r, "dot") == 0


# --- a message that waits for Dot


@pytest.mark.parametrize("place", ["opens later", "was open"])
def test_a_message_that_waits_for_dot_looks_at_codex_again(enabled, monkeypatch, tmp_path, place):
    r = enabled
    monkeypatch.setattr(limit_wait, "LOOK_S", 0.2)
    restart(r, limit_wait_seconds=30)
    service_shows(r)
    if place == "opens later":
        r.shares.set(*CODEX, 0, None)
    with ThreadPoolExecutor(1) as clients:
        try:
            body = dict(model=DOT_MODEL, input=[dict(type="message", role="user", content="hello")], stream=True)
            reply = clients.submit(r.h.post, PATH, body, {"thread-id": "one"})
            if place == "opens later":
                time.sleep(1.5)
                assert not reply.done() and billed(r, "codex") == 0
                r.shares.set(*CODEX, 5, None)
            assert "OK" in reply.result(20).text
        finally:
            r.h.stop()
    assert billed(r, "codex") == 1


def test_a_service_that_hangs_at_the_end_of_the_limit_is_no_reason_to_pay(enabled, tmp_path, monkeypatch, clock):  # noqa: F811
    """The limit is over by its time, and the test of the account gets no answer. That is a fault, not a limit."""
    r, asb = enabled, enabled.h.asb
    monkeypatch.setattr(pool, "TEST_WAIT_S", 0.5)
    record_limits(tmp_path)
    clock.return_value += 2 * 3600
    assert all(dot_limits.health(tmp_path / name)["probe_due"] for name in "ab")
    release = threading.Event()

    def hangs():
        release.wait(20)
        return AsbRpcError("no reply", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=504)

    refuse_dot(r, hangs)
    try:
        assert r.ask("one", DOT_MODEL).status_code >= 400
        assert not r.turns and asb.add_user_message
    finally:
        release.set()


@pytest.mark.parametrize("payer", ["dot", "codex"])
def test_an_open_call_goes_on_after_a_restart_without_a_message_left(enabled, monkeypatch, payer):
    """The gateway restarts while the client runs a command, and the messages of today are used up. Dot is open."""
    r = enabled
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 2.0)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0.5)
    restart(r, codex_daily_limit=1)
    if payer == "codex":
        pause(r)
    answer, asb = r.h.asb.script, r.h.asb

    def script(thread, turn, text):
        out = answer(thread, turn, text)
        return out if "done" in str(text) else [tool_req(thread, turn, "r", "local__exec_command", {"cmd": "x"})]

    asb.script = script
    tools = [dict(type="function", name="exec_command", parameters=dict(type="object"))]
    call = r.ask("one", DOT_MODEL, tools=tools).json()["output"][-1]
    for row in asb.added:  # The turn ended at the service together with its gateway.
        asb.listed_turns[row["thread"]] = [dict(id=row["turn"], status="TURN_STATUS_INTERRUPTED")]

    def gone(*args):
        raise AsbRpcError("gone", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=404, rpc_code="NOT_FOUND")

    asb.on_tool = gone
    restart(r)
    if payer == "codex":
        r.shares.resume("a")
        r.shares.resume("b")
    result = dict(type="function_call_output", call_id=call["call_id"], output="done")
    end, seen = time.monotonic() + 20, []
    while time.monotonic() < end:
        reply = r.ask("one", DOT_MODEL, ("hello", call, result), tools=tools)
        seen.append((reply.status_code, reply.headers.get("x-dot-bridge-billing"), reply.text[:160]))
        if reply.status_code == 200:
            break
        time.sleep(0.5)
    assert seen[-1][:2] == (200, "dot"), seen
    assert billed(r, "codex") == (payer == "codex")


# --- refusals at the submission


@pytest.mark.parametrize(
    "status, code, extra, clean",
    [
        (429, None, {}, True),
        (400, None, {}, True),
        (403, None, {}, True),
        (200, "RESOURCE_EXHAUSTED", {}, True),
        (200, "RESOURCE_EXHAUSTED", {"turnId": "t"}, False),
        (200, "RESOURCE_EXHAUSTED", {"admissionOutcome": "ADMISSION_OUTCOME_STARTED"}, False),
        (200, "RESOURCE_EXHAUSTED", {"admissionOutcome": "ADMISSION_OUTCOME_QUEUED"}, False),
        (200, "RESOURCE_EXHAUSTED", {"response": {"turnId": "t"}}, False),
        (409, None, {}, False),
        (200, "ABORTED", {}, False),
        (503, None, {}, False),
    ],
)
def test_only_a_plain_refusal_at_the_submission_changes_the_payer(enabled, status, code, extra, clean):
    answer = {
        "codexErrorInfo": LIMIT,
        "message": "You have hit your limit.",
        **({"code": code} if code else {}),
        **extra,
    }
    refuse_dot(enabled, lambda: _unwrap_asb_error(RPC_METHODS["ADD_USER_MESSAGE"], status, answer))
    enabled.ask("one", DOT_MODEL)
    assert billed(enabled, "codex") == clean


def test_a_message_that_codex_refuses_is_not_counted(enabled, tmp_path):
    record_limits(tmp_path)
    r, send = enabled, enabled.h.asb.add_user_message

    def full(*args, **kwargs):
        raise UsageLimitExceededError(
            "limit", method=RPC_METHODS["ADD_USER_MESSAGE"], status_code=429, codex_error_info="USAGE_LIMIT_EXCEEDED"
        )

    r.h.asb.add_user_message = full
    error = r.ask("one", DOT_MODEL).json()["error"]
    assert error["code"] == dot_limits.WORKER and "original result" not in error["message"]
    assert r.shares.fallback_usage(2)["used"] == 0
    r.h.asb.add_user_message = send


# --- the other roads


def test_each_round_begins_with_dot_and_is_counted(enabled, monkeypatch):
    """Dot and Codex refuse this model for one account. The next round must not spend without a count."""
    r = enabled
    restart(r, codex_daily_limit=1)
    monkeypatch.setattr(model_health, "refused_models", lambda home: {DOT_MODEL: {}} if home.name == "a" else {})
    pause(r)
    answer = r.h.asb.script

    def script(thread, turn, text):
        out = answer(thread, turn, text)
        if r.turns[-1][0] != "a":
            return out
        failed = dict(id=turn, status="TURN_STATUS_FAILED", error=error_for(DOT_MODEL))
        r.h.asb.listed_turns[thread] = [failed]
        return [notif("turnCompleted", threadId=thread, turn=failed)]

    r.h.asb.script, r.h.asb.list_items = script, lambda *a, **k: {"items": []}
    for number in range(4):
        r.ask(f"c{number}", DOT_MODEL)
    assert billed(r, "codex") == 1 == r.shares.fallback_usage(1)["used"]


@pytest.mark.parametrize("history", ["edited", "without answers"])
def test_an_edited_history_goes_back_but_never_loses_answers(enabled, monkeypatch, history):
    r = enabled
    pause(r)
    first = r.ask("one", DOT_MODEL)
    r.shares.resume("a")
    r.shares.resume("b")
    monkeypatch.setattr(pool, "RETURN", 0)
    items = ("hello, changed", first.json()["output"][-1], "next") if history == "edited" else ("hello", "next")
    reply = r.ask("one", DOT_MODEL, items)
    assert reply.headers["x-dot-bridge-billing"] == ("dot" if history == "edited" else "codex")


def test_codex_closed_and_dot_open_goes_back_at_once(enabled):
    r = enabled
    pause(r)
    first = r.ask("one", DOT_MODEL)
    r.shares.resume("a")
    r.shares.resume("b")
    r.shares.set(*CODEX, 0, None)
    reply = r.ask("one", DOT_MODEL, ("hello", first.json()["output"][-1], "next"))
    assert reply.status_code == 200 and reply.headers["x-dot-bridge-billing"] == "dot"


def test_a_clock_that_jumps_ahead_keeps_the_count_of_today(tmp_path, monkeypatch):
    shares, now = Shares(tmp_path), time.time()
    assert shares.fallback_usage(1, reason="limit")["reserved"]
    monkeypatch.setattr("dot_bridge.gateway_share.time", Mock(time=lambda: now + 3 * 86400))
    shares.fallback_usage(1, reason="limit")
    monkeypatch.setattr("dot_bridge.gateway_share.time", Mock(time=lambda: now))
    assert not shares.fallback_usage(1, reason="limit")["reserved"]


def test_without_a_number_of_the_user_there_is_no_limit(enabled, tmp_path, monkeypatch):
    r = enabled
    restart(r, codex_daily_limit=None)
    record_limits(tmp_path)
    items = ("hello",)
    for _ in range(4):
        reply = r.ask("one", DOT_MODEL, items)
        assert reply.status_code == 200 and reply.headers["x-dot-bridge-billing"] == "codex"
        items = (*items, reply.json()["output"][-1], "next")
    usage = r.shares.fallback_usage(None)
    assert usage["used"] == 4 and usage["left"] is None and usage["reasons"] == {"limit": 1, "continuation": 3}
    # Then the count only informs, so a broken one stops nobody.
    monkeypatch.setattr(Shares, "fallback_usage", Mock(side_effect=BridgeError("disk full")))
    assert r.ask("one", DOT_MODEL, items).status_code == 200


def test_zero_switches_it_off(enabled, tmp_path):
    restart(enabled, codex_daily_limit=0)
    record_limits(tmp_path)
    assert enabled.ask("one", DOT_MODEL).status_code == 400
    assert not enabled.turns
    off = gateway.fallback_status(
        enabled.h.home, SimpleNamespace(codex_fallback_model=CODEX_MODEL, codex_daily_limit=0)
    )
    assert off["enabled"] is False and off["left_today"] == 0


def test_programs_sign_in_with_the_setting_and_no_other_route_gets_consent():
    settings = dict(mode="worker", dot_pool="pair", allow_codex_credits=True, codex_fallback_model=CODEX_MODEL)
    gateway.require_dot_settings(settings)
    for change in (dict(mode="subagent"), dict(dot_pool=None), dict(codex_fallback_model=None)):
        with pytest.raises(BridgeError, match="Codex credits"):
            gateway.require_dot_settings(settings | change)


@pytest.mark.parametrize("named", [dict(codex_fallback_model=CODEX_MODEL), dict(codex_models=(CODEX_MODEL,))])
@pytest.mark.parametrize("order", [dict(credits="dot,codex"), dict(credits_for=[f"{CODEX_MODEL}=codex,dot"])])
def test_a_credit_order_and_named_pool_models_do_not_go_together(enabled, named, order):
    """Each of them decides who pays for a message after a refusal. With both, two payers could have the same one."""
    given = dict(mode="worker", dot_pool="pair", allow_codex_credits=True)
    with pytest.raises(ValidationError, match="One gateway cannot use both"):
        gateway.gateway_settings(port=1234, **given, **named, **order, environ={})
    config = http_server.HttpGatewayConfig(port=0, dot_pool="pair", allow_codex_credits=True, **named, **order)
    with pytest.raises(ValidationError, match="Choose"):
        http_server.create_http_server(enabled.h.dispatcher, config)
    # Each way alone is taken.
    gateway.gateway_settings(port=1234, **given, **named, environ={})
    gateway.gateway_settings(port=1234, **given, **order, environ={})


@pytest.mark.parametrize("record", ["unreadable", "missing", "switched off"])
def test_a_crash_never_brings_back_a_consent_that_was_taken_back(tmp_path, monkeypatch, record):
    """The gateway began with Codex, a graceful restart took the change to Dot only, and then a listener crashed."""
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    given = dict(port=1234, mode="worker", dot_pool="pair", allow_codex_credits=True, codex_fallback_model=CODEX_MODEL)
    first = gateway.gateway_settings(**given, codex_models=("other",), codex_accounts=("a",), environ={})[0]
    now = gateway.gateway_settings(port=1234, mode="worker", dot_pool="pair", environ={})[0].serve_settings()
    instance = "a" * 32
    text = json.dumps(dict(instance=instance, port=1234, mode="worker", version=gateway.RECORD_VERSION, settings=now))
    if record != "missing":
        (root / "managed.json").write_text("{" if record == "unreadable" else text)
    (root / "gateway-settings.json").write_text(json.dumps(now))
    seen = []

    class Started(Exception):
        pass

    def generation(args, listener, **options):
        seen.append(args)
        raise Started

    monkeypatch.setattr(gateway_restart, "Generation", generation)
    arguments = ["--codex-home", str(tmp_path), "serve", *gateway.serve_argv(first, root)]
    with pytest.raises(Started):
        gateway_restart.supervise(arguments, alone=True, crashes=1, instance=instance)
    (args,) = seen
    assert not [a for a in args if "codex-" in a and a != "--codex-home"] and CODEX_MODEL not in args
    assert args[args.index("--dot-pool") + 1] == "pair" and args[args.index("--port") + 1] == "1234"


def test_a_graceful_restart_cannot_take_a_route_without_consent(tmp_path, monkeypatch):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    running = gateway.gateway_settings(port=1234, mode="worker", environ={})[0].serve_settings()
    (root / "managed.json").write_text(json.dumps(dict(instance="i", port=1234, mode="worker", settings=running)))
    monkeypatch.setattr(gateway, "_read_record", lambda path: json.loads(path.read_text()))
    monkeypatch.setattr(
        gateway, "_saved_settings", lambda home: dict(port=1234, mode="subagent", allow_codex_credits=True)
    )
    with pytest.raises(BridgeError, match="Codex credits"):
        gateway_restart._managed_args(root, "i", "1234", saved=True)


# --- the consent


def test_a_consent_holds_for_the_accounts_it_was_given_for():
    members = [SimpleNamespace(account=c * 64) for c in "abc"]
    settings = gateway.gateway_settings(
        port=1234,
        mode="worker",
        dot_pool="pair",
        allow_codex_credits=True,
        codex_fallback_model=CODEX_MODEL,
        environ={},
    )[0]
    pair, more, other = ([members[n] for n in row] for row in ((0, 1), (0, 1, 2), (1, 2)))
    assert settings.codex_accounts == ()
    given = gateway._with_consent(settings, SimpleNamespace(members=pair), named=True)
    assert len(given.codex_accounts) == 2
    assert gateway._with_consent(given, SimpleNamespace(members=pair), named=False) == given
    assert gateway._with_consent(given, SimpleNamespace(members=pair[:1]), named=False) == given
    for pool_ in (more, other):
        with pytest.raises(BridgeError, match="nobody allowed"):
            gateway._with_consent(given, SimpleNamespace(members=pool_), named=False, before="another")
    # The same pool with a later member: it serves Dot only, and other settings can change.
    assert gateway._with_consent(given, SimpleNamespace(members=more), named=False, before="pair") == given
    assert len(gateway._with_consent(given, SimpleNamespace(members=more), named=True).codex_accounts) == 3
    argv = gateway.serve_argv(given, Path("root"))
    assert argv[argv.index("--codex-accounts") + 1].count(",") == 1


@pytest.mark.parametrize("allowed", ["", "b", "ab"])
def test_codex_credits_of_an_account_without_consent_are_never_spent(enabled, tmp_path, allowed):
    r = enabled
    pool_ = r.h.server.state.dot_pool.config
    digests = tuple(pool_credits.codex_account(m) for m in pool_.members if m.profile.name in allowed)
    restart(r, codex_accounts=digests or ("none",), codex_daily_limit=9)
    record_limits(tmp_path)
    replies = [r.ask(f"c{n}", DOT_MODEL).status_code for n in range(4)]
    assert {name for name, _ in r.turns} <= set(allowed)
    assert replies == [200 if allowed else 400] * 4


def test_another_pool_and_a_new_member_ask_again(wired, tmp_path):  # noqa: F811
    home, port = wired
    consent = ("--dot-pool", "pair", "--allow-codex-credits", "--codex-fallback-model", CODEX_MODEL)
    configure(home, "--port", str(port), *consent)
    saved = gateway._saved_settings(home)
    assert len(saved["codex_accounts"]) == 2
    settings = gateway.gateway_settings(**saved, environ={})[0]
    assert gateway.without_consent(home, settings) == []
    later = gateway.gateway_settings(**(saved | {"codex_accounts": saved["codex_accounts"][:1]}), environ={})[0]
    assert len(gateway.without_consent(home, later)) == 1
    configure(home, "--codex-daily-limit", "7")  # Nothing about the accounts: the consent stays.
    assert gateway._saved_settings(home)["codex_accounts"] == saved["codex_accounts"]
