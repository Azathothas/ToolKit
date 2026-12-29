# SPDX-License-Identifier: 0BSD
"""G4 offline gateway regressions, with isolated profiles and scripted workers."""

import json
import os
import socket
import time
from contextlib import contextmanager, nullcontext
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import CATALOG, TOKEN, Harness
from test_r17_p6 import base as base
from test_r17_p6 import config as config
from test_r17_p6 import gateway as pooled  # noqa: F401
from test_w3_e import END, USER, encode, fold
from test_w3_g import setup as race_setup  # noqa: F401
from test_worker_plane import done, notif

from dot_bridge import desktop, gateway, hedge, http_server, log_review, runtime_env, worker_plane
from dot_bridge.agent_spec import DEFAULT_MODEL
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.anthropic import parse_messages
from dot_bridge.cli import _build_parser
from dot_bridge.errors import BridgeError, ValidationError
from dot_bridge.provider_bridge import Exchange, Out

MODEL = CATALOG[0]["slug"]
MESSAGES = "/v1/messages"
COUNT = MESSAGES + "/count_tokens"
RESPONSES = "/v1/responses"
VERSION = {"anthropic-version": "2023-06-01"}
BODY = dict(model=MODEL, messages=[USER], max_tokens=64)
PORT = 18426
BASE = f"http://127.0.0.1:{PORT}/v1"


@pytest.fixture
def h(tmp_path):
    server = Harness(tmp_path, confirm_wait_seconds=0)
    server.bundle.ledger = AnalyticsLedger(server.home)
    try:
        yield server
    finally:
        server.stop()


def rows(h, count=1):
    limit = time.monotonic() + 5
    while True:
        text = h.log_path.read_text(encoding="utf8") if h.log_path.exists() else ""
        entries = [json.loads(line) for line in text.splitlines() if line]
        if len(entries) >= count or time.monotonic() > limit:
            return entries
        time.sleep(0.01)


def terminal_records(h):
    deadline = time.monotonic() + 5
    while True:
        records = [r for r in h.bundle.ledger.read_records() if r["status"] != "started"]
        if any(r["status"] == "completed" for r in records) or time.monotonic() > deadline:
            return records
        time.sleep(0.01)


def test_claude_display_updates_signed_replay():
    headers = {
        **VERSION,
        "anthropic-beta": (
            "claude-code-20250219,interleaved-thinking-2025-05-14,context-management-2025-06-27,"
            "advisor-tool-2026-03-01,thinking-token-count-2026-05-13,effort-2025-11-24,"
            "thinking-display-updates-2026-08-18"
        ),
    }
    body = dict(
        BODY,
        model="claude-sonnet-4-6",
        stream=True,
        thinking={"type": "adaptive", "display": "updates"},
        output_config={"effort": "high"},
        context_management={"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
    )
    req = parse_messages(body, headers, principal_id="fixture")
    assert req.body["reasoning"]["effort"] == "high"
    enc, frames = encode(req, Out("reasoning", text="summary"), END)
    assert fold(frames) == enc.message
    [block] = enc.message["content"]
    assert block["thinking"] == "summary" and block["signature"]
    body["messages"] = [USER, {"role": "assistant", "content": [block]}, USER]
    assert len(parse_messages(body, headers, principal_id="fixture").body["input"]) == 2
    block["thinking"] = "changed"
    with pytest.raises(ValidationError):
        parse_messages(body, headers, principal_id="fixture")


@pytest.mark.parametrize("path", [COUNT, MESSAGES])
def test_refusal_logged_once(h, path):
    body = dict(BODY, model=DEFAULT_MODEL, thinking={"type": "adaptive", "display": "wrong"})
    result = h.post(path + "?beta=true", body, VERSION)
    assert result.status_code == 400
    message = result.json()["error"]["message"]
    assert all(s in message for s in ("thinking.display", "summarized", "updates", "omitted"))
    [entry] = rows(h)
    assert entry["path"] == path and entry["status"] == 400 and entry["route"] == "local"
    assert entry["wire"] == "messages" and entry["requested_model"] == DEFAULT_MODEL
    assert entry["error_code"] == "validation_error"
    assert USER["content"] not in str(entry) and "beta=true" not in str(entry)


def test_early_wire_errors_keep_secrets_out(h):
    headers = {"Authorization": "Bearer " + TOKEN, **VERSION}
    with httpx.Client(base_url=h.base, trust_env=False, headers=headers) as client:
        for path in (MESSAGES, COUNT, RESPONSES):
            assert client.post(path, content=b"{").status_code == 400
        assert client.post("/v1/chat/completions", json={"model": "bad name", "messages": "private"}).status_code == 400
        assert client.post(COUNT, json=dict(BODY, model="bad name", max_tokens=0)).status_code == 400
    entries = rows(h, 5)
    assert [r["wire"] for r in entries] == ["messages", "messages", "responses", "chat", "messages"]
    assert all(e["status"] == 400 and e["error_code"] and e["route"] == "local" for e in entries)
    assert "bad name" not in str(entries) and "private" not in str(entries)


def test_count_model_parity_without_admission(h, monkeypatch):
    root = h.home / ".dot_bridge"
    root.mkdir(exist_ok=True)
    aliases = {"claude-*": MODEL, "broken": {"model": MODEL, "context_window": 9999999}}
    (root / "model-aliases.json").write_text(json.dumps(aliases))
    catalog = [*CATALOG, dict(CATALOG[0], slug="hidden-one", visibility="hide")]
    monkeypatch.setattr(h.server.state.catalog, "rows", lambda *_: (catalog, None))
    claim = Mock(side_effect=AssertionError("unexpected receipt"))
    original = http_server.replay.claim
    monkeypatch.setattr(http_server.replay, "claim", claim)
    for model in ("unknown-one", "hidden-one", "broken"):
        res = h.post(COUNT, dict(BODY, model=model), VERSION)
        assert res.status_code == 400
    valid = h.post(COUNT, dict(model="claude-test", messages=[USER]), VERSION)
    assert valid.status_code == 200 and valid.json()["estimated"]
    assert MODEL in valid.headers["x-dot-bridge-model-alias"]
    claim.assert_not_called()
    assert not h.asb.added and not h.pools and not h.bundle.ledger.read_records()
    monkeypatch.setattr(http_server.replay, "claim", original)
    for model in ("unknown-one", "hidden-one", "broken"):
        assert h.post(MESSAGES, dict(BODY, model=model), VERSION).status_code == 400
    entries = rows(h, 7)
    assert len(entries) == 7
    assert [e.get("error_code") for e in entries[:3]] == [e["error_code"] for e in entries[4:]]
    assert all(e["route"] == "local" and e["billing"] == "none" for e in entries)


def test_alias_refusal_keeps_requested_model(h, monkeypatch):
    root = h.home / ".dot_bridge"
    root.mkdir(exist_ok=True)
    (root / "model-aliases.json").write_text(json.dumps({"claude-*": MODEL}))
    monkeypatch.setattr(Exchange, "early_failure", lambda self: BridgeError("Denied.", code="forbidden"))
    reply = h.post(MESSAGES, dict(BODY, model="claude-test", stream=True), VERSION)
    assert reply.status_code == 403
    [entry] = rows(h)
    assert entry["requested_model"] == "claude-test"
    assert entry["model"] == MODEL and entry["error_code"] == "forbidden"


def test_pool_count_only_checks_eligible_members(h, monkeypatch):
    from dot_bridge.profiles import Member, PoolConfig

    h.stop()
    member = Member(h.dispatcher.profile_ctx, http_server.hash_token("harness-account"))
    cfg = PoolConfig(
        "fixture", "rev", (member,), frozenset([h.config["principals"][0].principal_id]), True, h.tmp / "pool"
    )
    monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: cfg)
    h.config["dot_pool"] = "fixture"
    h.start()
    dispatch = Mock(side_effect=AssertionError("Count must not reserve a pool slot"))
    monkeypatch.setattr(h.server.state.dot_pool, "dispatch", dispatch)
    assert h.post(COUNT, dict(BODY, model="unlisted"), VERSION).status_code == 400
    assert h.post(COUNT, BODY, VERSION).json()["estimated"]
    dispatch.assert_not_called()
    assert not h.pools and not h.asb.added


def test_occupied_port_all_views_and_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "_port_free", lambda _: True)
    desktop.use_backend(tmp_path, "dots", port=PORT, gateway_fetch=None)
    gateway.manage(tmp_path, "configure", "worker", PORT)
    monkeypatch.setattr(gateway, "_port_free", lambda _: False)
    monkeypatch.setattr(gateway, "_listener_pid", lambda _: 1234)
    monkeypatch.setattr(gateway, "_process_name", lambda _: "other.exe", raising=False)
    spawn = Mock(side_effect=AssertionError("must not start a child"))
    monkeypatch.setattr(gateway, "_spawn_child", spawn)
    status = gateway.manage(tmp_path, "status")
    assert not status["healthy"] and not status["running"]
    section, issues, _ = desktop.doctor_section(tmp_path, None)
    use = desktop.use_backend(tmp_path, "status")
    for view in (status, section, use):
        owner = view["foreign_listener"]
        assert owner["pid"] == 1234 and owner["process"] == "other.exe"
    for notes in (status["advisories"], issues, use["issues"]):
        assert any("other.exe" in s and "PID 1234" in s and "prompts" in s for s in notes)
    for action in ("start", "token"):
        with pytest.raises(BridgeError, match="other.exe") as exc:
            gateway.manage(tmp_path, action)
        assert exc.value.code == "port_in_use"
    with pytest.raises(BridgeError, match="other.exe"):
        desktop.use_backend(tmp_path, "dots", port=PORT, gateway_fetch=None)
    spawn.assert_not_called()


def test_saved_port_before_provider_setup(tmp_path, monkeypatch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        gateway.manage(tmp_path, "configure", "worker", port)
        monkeypatch.setattr(gateway, "_listener_pid", lambda _: os.getpid())
        status = gateway.manage(tmp_path, "status")
        assert status["error_code"] == "port_in_use"
        assert status["foreign_listener"]["process"]
        report, issues, _ = desktop.doctor_section(tmp_path, None)
        assert report["foreign_listener"] == status["foreign_listener"]
        assert report["error"] in issues
        with pytest.raises(BridgeError) as failure:
            gateway.manage(tmp_path, "start")
        assert failure.value.code == "port_in_use"


def test_port_unknown_busy_and_verified(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "_listener_pid", lambda _: None)
    monkeypatch.setattr(gateway, "_port_free", lambda _: False)
    assert gateway.provider_listener(tmp_path, BASE)["foreign_listener"]["pid"] is None
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    monkeypatch.setattr(gateway, "_read_record", lambda _: dict(port=PORT, instance="fixture"))
    monkeypatch.setattr(gateway, "_reusable_token", lambda _: "fixture")
    for proof in (True, None, False):
        monkeypatch.setattr(gateway, "_probe", Mock(return_value=proof))
        result = gateway.provider_listener(tmp_path, BASE)
        assert ("foreign_listener" in result) == (proof is False)
        assert bool(result) == (proof is not True)
    monkeypatch.setattr(gateway, "_port_free", lambda _: True)
    assert not gateway.provider_listener(tmp_path, BASE)


def test_refuse_body_on_failed_proof(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    monkeypatch.setattr(gateway, "_read_record", lambda _: dict(port=PORT, instance="fixture"))
    monkeypatch.setattr(gateway, "_reusable_token", lambda _: "fixture")
    connection = Mock()
    monkeypatch.setattr(gateway.http.client, "HTTPConnection", Mock(return_value=connection))
    connection.getresponse.return_value.status = 200
    connection.getresponse.return_value.read.return_value = b"{}"
    with pytest.raises(ValidationError, match="gateway status"):
        gateway.managed_request(tmp_path, BASE, "/responses", timeout=1, body={"input": "private"})
    connection.request.assert_called_once()
    assert connection.request.call_args.args == ("GET", "/healthz")
    assert "Authorization" not in connection.request.call_args.kwargs["headers"]


def test_verification_reasons(tmp_path, monkeypatch):
    def reason(base=BASE):
        assert not gateway.verified_gateway(tmp_path, base, dot_only=True)
        return gateway.gateway_refusal(tmp_path, base, dot_only=True)

    assert "gateway start" in reason()
    record = dict(mode="worker", port=PORT, instance="fixture", settings={})
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    monkeypatch.setattr(gateway, "_read_record", lambda _: record)
    assert "port" in reason(BASE + "wrong")
    record["mode"] = "subagent"
    assert "plane" in reason()
    record["mode"] = "worker"
    record["settings"]["allow_codex_credits"] = True
    assert "allows Codex credits" in reason()
    record["settings"].clear()
    assert "use dots" in reason()
    monkeypatch.setattr(gateway, "_wired", lambda *_: True)
    assert "credential" in reason()
    monkeypatch.setattr(gateway, "_reusable_token", lambda _: "fixture")
    monkeypatch.setattr(gateway, "_probe", lambda *_: False)
    assert "identity" in reason()
    monkeypatch.setattr(gateway, "_probe", lambda *_: True)
    assert gateway.verified_gateway(tmp_path, BASE, dot_only=True)


def test_desktop_default_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_env, "codex_desktop_version_info", lambda: dict(source="default", version="1.2.3"))
    monkeypatch.setattr(runtime_env, "codex_cli_version_info", lambda: dict(source="detected"))
    monkeypatch.setattr(gateway, "_port_free", lambda _: True)
    for _ in range(2):
        notes = gateway.manage(tmp_path, "status", "worker", PORT, fallback="room", environ={})["advisories"]
        assert any("room" in n for n in notes)
        assert all("Desktop" not in n for n in notes)


def test_stream_wait_cli_and_persistence(tmp_path):
    parser = _build_parser()
    assert parser.parse_args(["serve"]).confirm_wait_seconds == 8
    args = parser.parse_args(["gateway", "configure", "--port", str(PORT), "--confirm-wait-seconds", "0"])
    gateway.run_gateway_command(tmp_path, args)
    settings, _ = gateway.gateway_settings(**gateway._saved_settings(tmp_path), environ={})
    assert settings.confirm_wait_seconds == 0
    forwarded = parser.parse_args(["serve", *gateway.serve_argv(settings, tmp_path)])
    assert forwarded.confirm_wait_seconds == 0
    assert parser.parse_args(["serve", "--confirm-wait-seconds", "0.25"]).confirm_wait_seconds == 0.25
    for bad in ("nan", "inf", "-0.1"):
        with pytest.raises(SystemExit):
            parser.parse_args(["serve", "--confirm-wait-seconds", bad])
        with pytest.raises(ValidationError):
            gateway.gateway_settings("worker", PORT, confirm_wait_seconds=float(bad))


@pytest.mark.parametrize("path", [MESSAGES, RESPONSES])
def test_wait_zero_stream_and_late_confirmation(h, monkeypatch, path):
    prime, stream = Exchange.prime, Exchange.stream
    waits = []

    def observe(self, seconds):
        waits.append(seconds)
        return prime(self, seconds)

    def delayed(self, interval):
        # No signal until the writer has committed headers.
        thread = self.session.thread_id
        turn = self.handle.turn_id
        feed = h.asb.feed(thread)
        feed.put(
            notif(
                "rawResponseItemCompleted",
                threadId=thread,
                turnId=turn,
                item={"configurationUpdate": {"reasoning": {"effort": "high"}}},
            )
        )
        feed.put(notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="answer"))
        feed.put(done(thread, turn))
        yield from stream(self, interval)

    monkeypatch.setattr(Exchange, "prime", observe)
    monkeypatch.setattr(Exchange, "stream", delayed)
    h.asb.script = lambda *_: []
    body = BODY if path == MESSAGES else {"model": MODEL, "input": "hello"}
    r = h.post(path, dict(body, stream=True), VERSION)
    assert waits == [0] and r.status_code == 200 and "answer" in r.text
    assert r.headers["x-dot-bridge-confirmed-effort"] != "high"
    [entry] = rows(h)
    assert entry["confirmed_effort"] == "high" and entry["effort_evidence"] == "configuration_update"
    h.asb.script = lambda t, u, _: [done(t, u)]
    monkeypatch.setattr(Exchange, "stream", stream)
    h.post(path, body, VERSION)
    assert waits == [0, 8]


@pytest.mark.parametrize(
    "code,status",
    [
        ("cloud_env_busy", 429),
        ("dot_worker_limit", 400),
        ("forbidden", 403),
        ("turn_timeout", 504),
        ("interrupted", 499),
    ],
)
def test_failure_during_headers(h, monkeypatch, code, status):
    original = Exchange.headers

    def headers(self):
        data = original(self)
        self.handle = Mock(
            status="interrupted" if code == "interrupted" else "failed",
            error_code=code,
            error_message="fixture",
            signals={},
            upstream_error=None,
            first_output_ms=None,
            first_event_ms=None,
            submitted_at=time.monotonic(),
        )
        self.handle.events.return_value = []
        return data

    monkeypatch.setattr(Exchange, "headers", headers)
    h.asb.script = lambda t, u, _: [done(t, u)]
    r = h.post(RESPONSES, dict(model=MODEL, input="hello", stream=True))
    assert r.status_code == status and r.json()["error"]["code"] == code
    if code == "dot_worker_limit":
        assert r.headers["X-Should-Retry"] == "false"
    if status in (429, 503):
        assert int(r.headers["retry-after"]) > 0
    assert rows(h)[0]["error_code"] == code


@pytest.mark.parametrize("path", [MESSAGES, RESPONSES])
def test_acquisition_on_both_logs(h, path):
    result = h.post(path, BODY if path == MESSAGES else dict(model=MODEL, input="hello"), VERSION)
    assert result.status_code == 200
    [entry] = rows(h)
    [terminal] = terminal_records(h)
    review = log_review.gateway_summary(h.log_path, None)
    for key in ("acquire_ms", "queue_ms", "fork_queue_ms", "fork_ms", "verify_ms", "attach_ms", "first_output_ms"):
        assert terminal[key] == entry[key] >= 0
        assert review["latency"][key.removesuffix("_ms")]["p50_ms"] == entry[key]
    assert h.bundle.ledger.summarize()["totals"]["latency"]["acquire"]["samples"] == 1


def test_refusal_has_timings_without_fork(h, monkeypatch):
    def refuse(*args, **kwargs):
        if hasattr(worker_plane, "_attempt"):
            worker_plane._attempt.get()[1].update(queue_ms=7, fork_queue_ms=7, acquire_ms=11)
        raise worker_plane.DotWorkerLimitError("busy", retry_after=30)

    monkeypatch.setattr(h.server.bridge, "open", refuse)
    result = h.post(RESPONSES, dict(model=MODEL, input="hello"))
    assert result.status_code == 400 and result.json()["error"]["code"] == "dot_worker_limit"
    assert result.headers["X-Should-Retry"] == "false"
    assert int(result.headers["Retry-After"]) >= 1
    assert result.headers["x-dot-bridge-queue"] == "fork_slot"
    assert result.headers["x-dot-bridge-fork-queue-ms"] == "7"
    [row] = rows(h)
    [refused] = [r for r in h.bundle.ledger.read_records() if r["status"] == "refused"]
    for item in (row, refused):
        assert item["queue_ms"] == item["fork_queue_ms"] == 7
        assert item["acquire_ms"] == 11 and "fork_ms" not in item


def test_retry_refusal_has_own_spans(h, monkeypatch):
    bridge = h.server.bridge
    original = bridge.open
    monkeypatch.setattr(http_server.replay.WorkerQueue, "slot", lambda *_: nullcontext(True))
    calls = []

    def open_attempt(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            if hasattr(worker_plane, "_attempt"):
                worker_plane._attempt.get()[1]["acquire_ms"] = 47
            raise worker_plane.DotWorkerLimitError("busy", retry_after=0.01)
        ex = original(*args, **kwargs)
        if hasattr(worker_plane, "_attempt"):
            worker_plane._attempt.get()[1].update(acquire_ms=29, queue_ms=9, fork_queue_ms=9)
        return ex

    monkeypatch.setattr(bridge, "open", open_attempt)
    r = h.post(RESPONSES, dict(model=MODEL, input="hello"))
    assert r.status_code == 200 and r.headers["x-dot-bridge-queue"] == "fork_slot"
    [entry] = rows(h)
    assert entry["queue_ms"] == 9 + entry["admission_queue_ms"]
    assert [a["acquire_ms"] for a in entry["attempt_timings"]] == [47, 29]
    records = terminal_records(h)
    assert [(r["status"], r["acquire_ms"]) for r in records] == [("refused", 47), ("completed", 29)]


def test_hedged_attempts_keep_separate_timings(race_setup, monkeypatch):  # noqa: F811
    ledger, _, ex, prepare = race_setup
    ex.timings = {"fork_ms": 47}
    original = ex.open_spare

    def spare(*args, **kwargs):
        if hasattr(worker_plane, "_attempt"):
            worker_plane._attempt.get()[1]["attach_ms"] = 19
        return original(*args, **kwargs)

    monkeypatch.setattr(ex, "open_spare", spare)
    race = prepare()
    race.prime(0)
    try:
        assert not race.early_failure()
        list(race.stream(1))
    finally:
        race.close()
    assert hedge.attempt_fields(race)["diagnostics"] == {"attach_ms": 19}
    [loser] = [row for row in ledger.read_records() if not row["winner"]]
    assert loser["fork_ms"] == 47 and "attach_ms" not in loser


def test_successful_message_clears_admission_cooldown(h, monkeypatch):
    state = h.server.state
    monkeypatch.setattr(http_server, "DOT_LIMIT_HOLD_S", float("inf"))
    state.note_generation({"error_code": "dot_worker_limit"}, home=h.home)
    assert h.post(COUNT, BODY, VERSION).status_code == 200
    assert state.dot_limited(h.home)
    monkeypatch.setattr(http_server.replay.WorkerQueue, "slot", lambda *_: nullcontext(True))
    assert h.post(MESSAGES, BODY, VERSION).status_code == 200
    assert rows(h, 2)[-1]["outcome"] == "completed"
    assert not state.dot_limited(h.home)


def test_reuse_omits_prior_fork(h):
    initial = h.post(RESPONSES, dict(model=MODEL, input="hello"))
    followup = h.post(RESPONSES, dict(model=MODEL, previous_response_id=initial.json()["id"], input="again"))
    assert followup.status_code == 200
    first, second = rows(h, 2)
    assert first["fork_ms"] >= 0
    assert second["attach_ms"] >= 0
    assert "fork_ms" not in second and "fork_queue_ms" not in second
    assert "x-dot-bridge-fork-queue-ms" not in followup.headers


def _lost_dispatch(h, monkeypatch):
    from test_resilience import BODY as request
    from test_resilience import HEADERS

    from dot_bridge.asb import RPC_METHODS
    from dot_bridge.errors import AsbRpcError

    captured = {}
    original = h.asb.add_user_message

    def lost(thread, text, **kw):
        captured["thread"] = thread
        captured["message"] = kw["client_user_message_id"]
        raise AsbRpcError("private failure", method=RPC_METHODS["ADD_USER_MESSAGE"], rpc_code=14, status_code=502)

    monkeypatch.setattr(http_server.replay, "recent_turns", lambda session: [{"id": "baseline", "status": "completed"}])
    monkeypatch.setattr(h.asb, "add_user_message", lost)
    response = h.post(RESPONSES, request, HEADERS)
    monkeypatch.setattr(h.asb, "add_user_message", original)
    assert response.status_code == 502
    h.asb.listed_turns[captured["thread"]] = [{"id": "baseline", "status": "completed"}]
    return captured, response, lambda: h.post(RESPONSES, request, HEADERS)


def test_no_successor_rebuild_once_after_restart(h, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from test_provider_bridge import completed
    from test_worker_plane import tool_req

    from dot_bridge import replay

    old, _, retry = _lost_dispatch(h, monkeypatch)
    receipt = replay.Receipt(next(replay._pending_paths(h.home)))
    assert receipt.data["baseline"] == "baseline"
    h.restart()
    now = time.time()
    monkeypatch.setattr(replay, "time", Mock(time=lambda: now, monotonic=time.monotonic))
    began = now
    for delay in [2, 4]:
        refusal = retry()
        assert refusal.status_code == 503
        assert int(refusal.headers["Retry-After"]) == delay
        now += delay
    assert now - began == 6

    def answer(thread, turn, text):
        assert thread != old["thread"]
        h.asb.feed(old["thread"]).put(tool_req(old["thread"], "late", "late", "exec", {"input": "old"}))
        h.asb.feed(old["thread"]).put(
            notif("itemAgentMessageDelta", threadId=old["thread"], turnId="late", delta="obsolete")
        )
        h.asb.feed(old["thread"]).put(done(old["thread"], "late"))
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="fresh"), done(thread, turn)]

    h.asb.script = answer
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: retry(), range(2)))
    assert all(r.status_code == 200 and completed(r)["output_text"] == "fresh" for r in responses)
    assert responses[0].content == responses[1].content
    assert not h.asb.responses and len(h.asb.added) == 1
    assert any(r.get("replay_outcome") == "isolated_rebuild" for r in rows(h, 4))


def test_rpc_diagnostics_and_operator_only_hint(h, monkeypatch):
    from dot_bridge import replay

    _, failure, retry = _lost_dispatch(h, monkeypatch)
    pending = retry()
    assert pending.status_code == 503 and "dot_bridge" not in pending.text and "HOME" not in pending.text
    entry, refused = rows(h, 2)
    for key, value in (("rpc_method", "AddUserMessage"), ("grpc_status", "UNAVAILABLE"), ("cause_class", "rpc")):
        assert entry[key] == value and value in failure.text
    assert "private failure" not in failure.text + str(entry)
    check = replay.status(h.home, None)
    assert check["status"] == "pending"
    assert refused["operator_action"] == check["pending"][0]["suggested_action"]


def test_expired_pending_fence(tmp_path):
    from dot_bridge import replay

    for state in ("active", "submitting"):
        key = ("a" if state == "active" else "b") * 64
        with replay.claim(tmp_path, key) as r:
            r.save(state=state, created_at=time.time() - 93000)
            assert replay.status(tmp_path, None)["pending"]
        result = replay.status(tmp_path, None)
        assert result["retired"] == 1 and result["pending"] == []
        with pytest.raises(BridgeError, match="expired"), replay.claim(tmp_path, key):
            pytest.fail("stale request dispatched")


def test_managed_unknown_is_terminal(h, monkeypatch):
    from dot_bridge import replay
    from dot_bridge.provider_bridge import EnvironmentSpec

    _, _, retry = _lost_dispatch(h, monkeypatch)
    r = replay.Receipt(next(replay._pending_paths(h.home)))
    r.save(**(r.data | {"checks": 6, "safe": False}))
    monkeypatch.setattr(h.server.bridge, "environment_for", lambda req: EnvironmentSpec(mode="managed"))
    result = retry()
    assert result.status_code == 409 and result.headers["x-should-retry"] == "false"
    assert not h.asb.added and not h.asb.interrupts


@pytest.mark.parametrize("pause", ["open", "silent", "mixed"])
def test_tool_delivery_resolve(h, monkeypatch, pause):
    from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
    from test_worker_plane import tool_req

    from dot_bridge import replay
    from dot_bridge.errors import AsbRpcError

    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    first = completed(h.post(RESPONSES, cap["body"], cap["headers"]))
    follow = follow_up(cap["body"], first["output"][-1], "original result")
    thread = h.asb.added[0]["thread"]
    h.asb.listed_turns[thread] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    with monkeypatch.context() as m:
        m.setattr(h.asb, "respond_server_request", Mock(side_effect=AsbRpcError("lost", status_code=504)))
        assert h.post(RESPONSES, follow, cap["headers"]).status_code == 503
    h.restart()
    [entry] = replay.status(h.home, h.asb)["pending"]
    assert entry["phase"] == "tool_delivery"
    decision = replay.resolve(h.home, entry["ref"], h.asb)
    assert not decision["cleared"] and decision["status"] == "recovery_requested"
    attach = h.asb.attach

    redeliver = pause == "open"
    if redeliver:
        h.asb.list_items = Mock(return_value={"items": [{"agentMessage": {"text": "Done: CAPTURE-OK"}}]})
    if pause == "mixed":
        original_pending = worker_plane.TurnHandle.pending_tool_calls

        def mixed(handle):
            calls = original_pending(handle)
            if calls:
                return [*calls, Mock(request_id="different", call_id="other")]
            return calls

        monkeypatch.setattr(worker_plane.TurnHandle, "pending_tool_calls", mixed)

    def resume(t, **kwargs):
        if pause != "silent" and t == thread:
            yield tool_req(t, "turn-1", "r1", "exec", {"input": "text(1)"}, ns="local__functions")
        yield from attach(t, **kwargs)

    h.asb.attach = resume
    h.asb.script = lambda t, u, text: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="rebuilt"),
        done(t, u),
    ]
    result = h.post(RESPONSES, follow, cap["headers"])
    assert result.status_code == 200
    assert completed(result)["output_text"] == ("Done: CAPTURE-OK" if redeliver else "rebuilt")
    assert len(h.asb.responses) == int(redeliver)
    if not redeliver:
        assert h.asb.added[-1]["thread"] != thread and "original result" in h.asb.added[-1]["text"]
    assert h.post(RESPONSES, follow, cap["headers"]).content == result.content
    recovery, replayed = rows(h, 4)[-2:]
    assert recovery["replay_outcome"] == ("tool_redelivery" if redeliver else "isolated_rebuild")
    assert replayed["replay_outcome"] == "replayed" and replayed["billing"] == "none"


@pytest.mark.parametrize("case", ["late", "early", "live", "open", "history", "deadline", "empty"])
def test_tool_delivery_after_timeout(h, monkeypatch, case):
    from test_provider_bridge import codex_turn_script, completed, fixture, follow_up

    from dot_bridge import provider_bridge, replay, upstream
    from dot_bridge.errors import AsbRpcError

    cap = fixture("codex_turn_request.json")
    asb = h.asb
    codex_turn_script(asb, final="recovered")
    asb.archive_thread = Mock(side_effect=AsbRpcError("archive timeout"))

    def send(body):
        return h.post(RESPONSES, body, cap["headers"])

    first = send(cap["body"])
    assert first.status_code == 200 and send(cap["body"]).content == first.content
    follow = follow_up(cap["body"], completed(first)["output"][-1], "one")
    thread, turn = asb.added[0]["thread"], asb.added[0]["turn"]
    asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]

    def finish():
        asb.listed_turns[thread] = [dict(id=turn, status="completed", items=[{"agentMessage": {"text": "recovered"}}])]

    def lost(*args):
        # FakeAsb has already recorded the result. Age only the receipt clock.
        clock.time.return_value = time.time() + 60
        raise AsbRpcError("timeout", rpc_code="UNKNOWN") from TimeoutError()

    clock = Mock(wraps=time)
    monkeypatch.setattr(replay, "time", clock)
    with monkeypatch.context() as m:
        m.setattr(asb, "on_tool", lost)
        assert send(follow).status_code == 503

    if case == "early":
        finish()
    elif case == "open":
        attach = asb.attach

        def resume(t, **kwargs):
            yield asb.script(t, turn, "")[-1]
            yield from attach(t, **kwargs)

        asb.attach = resume
        asb.list_items = Mock(return_value={"items": [{"agentMessage": {"text": "recovered"}}]})
    else:
        start = time.monotonic()
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            before = elapsed
            elapsed += seconds
            if case == "history" and elapsed >= 20:
                finish()
            if case == "live" and before < 3 <= elapsed:
                finish()
                asb.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="recovered"))
                asb.feed(thread).put(done(thread, turn))
            if case == "live" and elapsed >= 3:
                time.sleep(0.01)  # Let the real Attach reader run.

        wait_clock = Mock(wraps=time)
        wait_clock.monotonic.side_effect = lambda: start + elapsed
        wait_clock.sleep.side_effect = advance
        monkeypatch.setattr(provider_bridge, "time", wait_clock)
        if case == "deadline":
            monkeypatch.setattr(upstream, "current_deadline", lambda: start + 8)
        elif case == "empty":
            asb.listed_turns[thread] = []

    reads = len(asb.list_turns_calls)
    result = send(follow)
    if case in ("late", "deadline", "empty"):
        assert result.status_code == 503 and int(result.headers["retry-after"]) > 0
        # Reserve the last second for history. Without evidence of progress, check once at two seconds.
        assert elapsed == pytest.approx({"late": 44, "deadline": 7, "empty": 2}[case])
        assert len(asb.list_turns_calls) - reads >= 3
        finish()
        result = send(follow)
    elif case == "history":
        assert 20 <= elapsed <= 25
    elif case == "live":
        assert 3 <= elapsed < 5
    assert result.status_code == 200 and completed(result)["output_text"] == "recovered"
    assert send(follow).content == result.content
    assert len(asb.added) == 1
    assert asb.responses == [("r1", True, "one")] * (2 if case == "open" else 1)
    assert not asb.interrupts and not asb.archived
    asb.archive_thread.assert_not_called()


def test_retry_after_proven_pre_dispatch_failure(h, monkeypatch):
    from test_provider_bridge import codex_turn_script, completed, fixture

    from dot_bridge import replay

    def fail_before_dispatch(*args, **kwargs):
        assert replay.current_receipt.get().data["phase"] == "prepared"
        exc = BridgeError("timeout", code="upstream_unavailable")
        exc.before_dispatch = True
        raise exc

    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    with monkeypatch.context() as m:
        m.setattr(worker_plane.WorkerSession, "start_turn", fail_before_dispatch)
        assert h.post(RESPONSES, cap["body"], cap["headers"]).status_code == 503
        assert not h.asb.added
    result = h.post(RESPONSES, cap["body"], cap["headers"])
    assert result.status_code == 200 and completed(result)["output"][-1]["type"] == "custom_tool_call"
    assert h.post(RESPONSES, cap["body"], cap["headers"]).content == result.content
    assert len(h.asb.added) == 1


def test_attach_circuit_wait_inside_request(h, monkeypatch):
    original = h.asb.attach
    count = []

    def controlled(*args, **kwargs):
        count.append(1)
        if len(count) == 1:
            exc = BridgeError("closed", code="upstream_unavailable", details={"circuit": "attach", "local": True})
            exc.retry_after = 0.02
            raise exc
        yield from original(*args, **kwargs)

    monkeypatch.setattr(h.asb, "attach", controlled)
    r = h.post(RESPONSES, dict(model=MODEL, input="question", stream=True), {"idempotency-key": "once"})
    assert r.status_code == 200 and "response.completed" in r.text
    assert len(h.asb.added) == 1 and len(count) == 2
    assert rows(h)[0]["replay_outcome"] == "attach_circuit_wait"

    # The same circuit metadata after dispatch is not proof that a retry is safe.
    def error(*args, **kwargs):
        exc = BridgeError("attach circuit", code="upstream_unavailable", details={"local": True, "circuit": "attach"})
        exc.retry_after = 0.01
        raise exc

    submit = Mock(side_effect=error)
    monkeypatch.setattr(h.asb, "add_user_message", submit)
    r = h.post(RESPONSES, dict(model=MODEL, input="question"), {"idempotency-key": "sent"})
    assert r.status_code == 503
    submit.assert_called_once()
    assert rows(h, 2)[1]["error_code"] == "upstream_unavailable"


@pytest.mark.parametrize("path", [RESPONSES, MESSAGES])
def test_stream_retry_joins_before_completion(h, path):
    h.asb.script = lambda t, u, text: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="first", itemId="m")]
    body = dict(BODY if path == MESSAGES else dict(model=MODEL, input="hello"), stream=True)
    headers = {"Authorization": "Bearer " + TOKEN, "idempotency-key": "repeat", **VERSION}
    with httpx.Client(base_url=h.base, trust_env=False, headers=headers, timeout=4) as client:
        with client.stream("POST", path, json=body) as first:
            assert first.status_code == 200
            assert any("first" in line for line in first.iter_lines())
            with client.stream("POST", path, json=body) as second:
                assert second.status_code == 200
                assert second.headers["x-dot-bridge-replayed"] == "true"
                text = second.iter_lines()
                assert any("first" in line for line in text)
                first.close()
                [turn] = h.asb.added
                feed = h.asb.feed(turn["thread"])
                feed.put(
                    notif(
                        "itemAgentMessageDelta", threadId=turn["thread"], turnId=turn["turn"], delta="last", itemId="m"
                    )
                )
                feed.put(done(turn["thread"], turn["turn"]))
                end = "\n".join(text)
                assert "last" in end and ("message_stop" if path == MESSAGES else "response.completed") in end
        assert len(h.asb.added) == 1 and not h.asb.interrupts


def test_orphan_grace_clock(monkeypatch):
    from dot_bridge import replay

    clock = 100.0
    monkeypatch.setattr(replay, "time", Mock(monotonic=lambda: clock))
    flight = replay.LiveStream()
    assert not flight.abandoned(True)
    clock += 11.99
    assert not flight.abandoned(True)
    flight.readers = 1
    clock += 0.01
    assert not flight.abandoned(True)
    flight.readers = 0
    assert not flight.abandoned(True)
    clock += 12
    assert flight.abandoned(True)


def test_new_reader_waits_for_a_producer_that_gave_up(tmp_path, monkeypatch):
    """The producer still closes its stream. A reader that joins now would only get its broken end."""
    import threading

    from dot_bridge import replay

    monkeypatch.setattr(replay, "READER_GRACE_S", 0)
    first, second, owners = Mock(), Mock(_disconnected=lambda: False), []

    def retry():
        with replay.live_stream(tmp_path, "key", second) as owner:
            owners.append(owner)

    with replay.live_stream(tmp_path, "key", first) as owner:
        first._live.start({})
        assert owner and first._live.abandoned(True)
        thread = threading.Thread(target=retry)
        thread.start()
        limit = time.monotonic() + 10
        while not first._live.readers and thread.is_alive() and time.monotonic() < limit:
            time.sleep(0.001)
    thread.join(10)
    assert owners == [True] and not second._start_sse.called


def test_last_reader_timeout_releases_claim(h, monkeypatch):
    from dot_bridge import replay

    monkeypatch.setattr(replay, "READER_GRACE_S", 0.1)
    h.asb.script = lambda *_: []
    headers = {"Authorization": "Bearer " + TOKEN, "idempotency-key": "orphan"}
    body = dict(model=MODEL, input="hello", stream=True)
    with httpx.stream("POST", h.base + RESPONSES, headers=headers, json=body, trust_env=False, timeout=5) as stream:
        assert stream.status_code == 200
    [row] = rows(h)
    assert row["status"] == 499 and not h.asb.interrupts
    [turn] = h.asb.added
    h.asb.listed_turns[turn["thread"]] = [dict(id=turn["turn"], status="completed")]
    item = {"agentMessage": {"id": "m", "text": "finished"}}
    h.asb.list_items = lambda *_, **__: {"data": {"values": [item]}}
    reply = h.post(RESPONSES, body, headers)
    assert "response.completed" in reply.text and "finished" in reply.text
    assert len(h.asb.added) == 1


def test_silent_turn_rechecks_and_bounds(h, monkeypatch):
    from dot_bridge import replay

    h.asb.script = lambda *_: []
    monkeypatch.setattr(replay, "SILENCE_S", 0.35)
    r = h.post(RESPONSES, dict(model=MODEL, input="hello", stream=True), {"idempotency-key": "silent"})
    assert h.asb.attach_count == 1 and len(h.asb.added) == 1
    assert (
        sum(call["thread"] == h.asb.added[0]["thread"] and call["limit"] == 20 for call in h.asb.list_turns_calls) == 3
    )
    assert r.text.count("event: response.in_progress") > 1
    assert "turn_stalled" in r.text and "response.completed" not in r.text
    assert h.asb.interrupts
    assert rows(h)[0]["replay_outcome"] == "silence_unconfirmed"
    h.asb.script = lambda t, u, text: [done(t, u)]
    retry = h.post(RESPONSES, dict(model=MODEL, input="hello", stream=True), {"idempotency-key": "silent"})
    assert "response.completed" in retry.text and len(h.asb.added) == 2


@pytest.mark.parametrize("path", [RESPONSES, MESSAGES, "/v1/chat/completions"])
def test_eof_never_publishes_success(h, monkeypatch, path):
    monkeypatch.setattr(hedge._Race, "stream", lambda *_: iter([Out("text", text="partial")]))
    body = (
        BODY
        if path == MESSAGES
        else dict(model=MODEL, input="hello")
        if path == RESPONSES
        else dict(model=MODEL, messages=[USER])
    )
    r = h.post(path, dict(body, stream=True), {**VERSION, "idempotency-key": "cutoff"})
    assert "error" in r.text and not any(key in r.text for key in ("message_stop", "response.completed", "[DONE]"))
    assert rows(h)[0]["error_code"] == "stream_lost"


def test_matching_hedge_readers_share_one_refusal(h, monkeypatch):
    h.config["hedge_first_output"] = 60
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    h.asb.script = lambda *_: []
    headers = {"Authorization": "Bearer " + TOKEN, "thread-id": "shared"}
    body = dict(model=MODEL, input="hello", stream=True)
    with (
        httpx.Client(base_url=h.base, trust_env=False, headers=headers, timeout=6) as client,
        client.stream("POST", RESPONSES, json=body) as first,
        client.stream("POST", RESPONSES, json=body) as retry,
    ):
        assert retry.headers["x-dot-bridge-replayed"] == "true"
        (row,) = h.asb.added
        thread, turn = row["thread"], row["turn"]
        h.asb.feed(thread).put(
            notif("error", threadId=thread, turnId=turn, willRetry=False, error={"code": "cyber_policy"})
        )
        assert first.read() == retry.read()
        assert "response.failed" in first.text and len(h.asb.added) == 1


@pytest.fixture
def available_spare(monkeypatch):
    def spare(self, key, *, primary, **kwargs):
        return self.acquire(
            key,
            model=MODEL,
            effort=primary.requested.get("effort"),
            tools=[],
            fresh=True,
            context_window=primary.requested.get("context_window"),
            developer_instructions=None,
        )

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire_spare", spare)


@pytest.fixture
def overload_on_reservation(h, monkeypatch, available_spare):
    from test_worker_plane import overloaded

    acquire = worker_plane.WorkerPool.acquire_spare

    def reserve(pool, key, *, primary, **kw):
        spare = acquire(pool, key, primary=primary, **kw)
        first = h.asb.added[0]
        h.asb.feed(first["thread"]).put(overloaded(first["thread"], first["turn"]))
        return spare

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire_spare", reserve)


def test_hedge_retry_sees_only_winner(h, monkeypatch, overload_on_reservation):
    h.config["hedge_first_output"] = 0.02
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)

    def script(t, u, text):
        if len(h.asb.added) == 1:
            return []
        return [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="winner")]

    h.asb.script = script
    headers = {"Authorization": "Bearer " + TOKEN, "thread-id": "hedge"}
    body = dict(model=MODEL, input="hello", stream=True)
    with (
        httpx.Client(base_url=h.base, trust_env=False, headers=headers, timeout=4) as client,
        client.stream("POST", RESPONSES, json=body) as first,
    ):
        with client.stream("POST", RESPONSES, json=body) as retry:
            assert retry.headers["x-dot-bridge-replayed"] == "true"
            # Both readers may already have headers when the spare starts.
            from test_runtime_hardening import _until

            _until(lambda: len(h.asb.added) == 2)
            assert len(h.asb.added) == 2
            a, b = h.asb.added
            h.asb.feed(a["thread"]).put(
                notif("itemAgentMessageDelta", threadId=a["thread"], turnId=a["turn"], delta="late")
            )
            h.asb.feed(b["thread"]).put(done(b["thread"], b["turn"]))
            assert retry.read() == first.read() and "winner" in retry.text and "late" not in retry.text


@pytest.mark.parametrize("matching", [True, False])
def test_silent_partial_verified_prefix(h, monkeypatch, matching):
    from test_provider_bridge import completed

    from dot_bridge import replay

    monkeypatch.setattr(replay, "SILENCE_S", 0.3)

    def partial(t, u, text):
        h.asb.listed_turns[t] = [{"id": u, "status": "TURN_STATUS_IN_PROGRESS"}]
        return [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="draft"), None]

    h.asb.script = partial
    h.asb.list_items = Mock(return_value={"items": [{"agentMessage": {"text": "draft done" if matching else "other"}}]})
    attach = h.asb.attach

    def resume(t, **kwargs):
        if h.asb.added:
            yield notif(
                "itemAgentMessageDelta", threadId=t, turnId="turn-1", delta="draft done" if matching else "other"
            )
            yield done(t, "turn-1")
        yield from attach(t, **kwargs)

    h.asb.attach = resume
    result = h.post(RESPONSES, dict(model=MODEL, input="hello", stream=True), {"idempotency-key": "partial"})
    if matching:
        assert completed(result)["output_text"] == "draft done"
    else:
        assert "response.completed" not in result.text and "stream_lost" in result.text
    assert len(h.asb.added) == 1


def test_rpc_status_from_envelope_and_untrusted_fields():
    from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error

    err = _unwrap_asb_error(RPC_METHODS["ATTACH"], 502, {"error": {"status": "UNAVAILABLE", "message": "private"}})
    assert http_server._rpc_fields(err) == dict(rpc_method="Attach", grpc_status="UNAVAILABLE", cause_class="rpc")
    err.method = err.rpc_code = "private"
    assert "private" not in str(http_server._rpc_fields(err))


def test_corrupt_published_stream_refuses_before_headers(h):
    from dot_bridge import replay

    headers = {"idempotency-key": "cut-short"}
    body = dict(model=MODEL, input="question", stream=True)
    assert "response.completed" in h.post(RESPONSES, body, headers).text
    rows(h)
    with replay.claim(h.home, next(replay._pending_paths(h.home)).stem) as receipt:
        receipt.save(**(receipt.data | {"events": receipt.data["events"][:-1]}))
    reply = h.post(RESPONSES, body, headers)
    assert reply.status_code >= 400 and "response.completed" not in reply.text
    assert len(h.asb.added) == 1


def test_clock_bound_survives_legacy_backoff(tmp_path, monkeypatch):
    from dot_bridge import replay

    now = 1000.0
    monkeypatch.setattr(replay, "time", Mock(time=lambda: now))
    with replay.claim(tmp_path, "a" * 64) as receipt:
        receipt.save(state="submitting", created_at=now, reconcile_at=now + 60, phase="dispatching")
        assert not receipt.delay()
        now += 20
        assert receipt.due() and receipt.unresolved().code == "conversation_conflict"


@pytest.mark.parametrize("stream", [True, False])
def test_pool_route_precedes_success(pooled, monkeypatch, stream):  # noqa: F811
    from dot_bridge.pool import Turn

    order = []
    cls = pooled.server.RequestHandlerClass
    finish = Turn.finish
    send = cls._write_sse if stream else cls._send_json

    def observe_finish(self, **kwargs):
        finish(self, **kwargs)
        order.append("committed")

    def observe_send(self, *args, **kwargs):
        if kwargs.get("event") == "response.completed" or (not stream and args[0] == 200):
            order.append("delivered")
        return send(self, *args, **kwargs)

    monkeypatch.setattr(Turn, "finish", observe_finish)
    monkeypatch.setattr(cls, "_write_sse" if stream else "_send_json", observe_send)
    r = pooled.post(RESPONSES, dict(model=MODEL, input="hello", stream=stream), {"idempotency-key": "pool"})
    assert r.status_code == 200
    assert order[:2] == ["committed", "delivered"]


def _clocked_worker(h, monkeypatch, *, limit=14400, hedge_delay=0):
    from test_runtime_hardening import FakeClock

    from dot_bridge.asb import AsbTurnDriver

    clock = FakeClock()
    drivers = []
    original = AsbTurnDriver.__init__

    def init(driver, *args, **kwargs):
        kwargs.update(clock=clock, turn_timeout_s=limit)
        original(driver, *args, **kwargs)
        drivers.append(driver)

    monkeypatch.setattr(AsbTurnDriver, "__init__", init)
    h.config.update(worker_turn_timeout_s=limit, hedge_first_output=hedge_delay, sse_keepalive_seconds=0.04)
    h.restart()
    levels = [{"effort": value} for value in ("high", "xhigh", "max")]
    catalog = [dict(CATALOG[0], supported_reasoning_levels=levels)]
    monkeypatch.setattr(h.server.state.catalog, "rows", lambda *_: (catalog, None))

    def silent(thread, turn, text):
        h.asb.listed_turns[thread] = [dict(id=turn, status="TURN_STATUS_IN_PROGRESS")]
        return []

    h.asb.script = silent
    return clock, drivers


def _release_clocked_workers(drivers):
    # A failed assertion can leave a fake worker waiting on a clock that never advances.
    for driver in drivers:
        if driver.status == "running":
            driver.detach()


@contextmanager
def _clocked_request(h, drivers, path, effort):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(_silent_request, h, path, effort)
        try:
            yield future
        finally:
            _release_clocked_workers(drivers)


def _silent_request(h, path, effort):
    body = (
        dict(BODY, thinking={"type": "adaptive"}, output_config={"effort": effort})
        if path == MESSAGES
        else dict(model=MODEL, input="think", reasoning={"effort": effort})
    )
    return h.post(path, dict(body, stream=True), VERSION)


@pytest.mark.parametrize("path", [RESPONSES, MESSAGES])
@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_ten_minutes_running_then_answer(h, monkeypatch, path, effort):
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch)
    with _clocked_request(h, drivers, path, effort) as result:
        _until(lambda: result.done() or (drivers and drivers[0]._admitted_at))
        assert not result.done()
        [driver] = drivers
        assert h.asb.added[0]["effort"] == effort
        thread, turn = driver.thread_id, driver.turn_id
        try:
            for check in range(1, 14):
                clock.t += 45
                _until(
                    lambda check=check: (
                        result.done()
                        or sum(c["thread"] == thread and c["limit"] == 20 for c in h.asb.list_turns_calls) == check
                    )
                )
                assert not result.done() and not h.asb.interrupts
            clock.t += 15
            assert clock.t - driver._admitted_at == 600
            assert len([c for c in h.asb.list_turns_calls if c["thread"] == thread and c["limit"] == 20]) == 13
        finally:
            h.asb.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="long answer"))
            h.asb.feed(thread).put(done(thread, turn))
        reply = result.result(6)
    assert reply.status_code == 200 and "long answer" in reply.text
    assert ("message_stop" if path == MESSAGES else "response.completed") in reply.text
    assert "event: ping" in reply.text if path == MESSAGES else reply.text.count("event: response.in_progress") > 1
    assert not h.asb.interrupts and len(h.asb.added) == 1 and h.asb.attach_count == 1


@pytest.mark.parametrize("path", [RESPONSES, MESSAGES])
def test_named_turn_limit_interrupts_running(h, monkeypatch, path):
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch, limit=120)
    with _clocked_request(h, drivers, path, "max") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        driver = drivers[0]
        for _ in range(2):
            clock.t += 45
            _until(lambda: driver._last_probe_at == clock.t)
        assert not h.asb.interrupts
        clock.t += 30
        reply = result.result(6)
    assert h.asb.interrupts == [driver.turn_id]
    assert "--worker-turn-timeout" in reply.text and "120 seconds ended this turn" in reply.text
    assert "response.completed" not in reply.text and "message_stop" not in reply.text
    assert rows(h)[0]["error_code"] == "turn_timeout"


@pytest.mark.parametrize("terminal", ["completed", "failed"])
def test_pinned_poll_delivers_terminal(h, monkeypatch, terminal):
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch)
    with _clocked_request(h, drivers, RESPONSES, "xhigh") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        driver = drivers[0]
        h.asb.listed_turns[driver.thread_id] = [
            dict(id="another", status="completed"),
            dict(id=driver.turn_id, status=terminal, error={"code": "UNAVAILABLE", "message": "private"}),
        ]
        clock.t += 45
        reply = result.result(6)
    assert not h.asb.interrupts and len(h.asb.added) == 1
    if terminal == "completed":
        assert "from items" in reply.text and "response.completed" in reply.text
    else:
        assert "UNAVAILABLE" in reply.text and "private" not in reply.text and "response.completed" not in reply.text


def test_managed_turn_limit_persists(tmp_path):
    parser = _build_parser()
    assert parser.parse_args(["serve"]).worker_turn_timeout == 14400
    args = parser.parse_args(["gateway", "configure", "--port", str(PORT), "--worker-turn-timeout", "7200"])
    gateway.run_gateway_command(tmp_path, args)
    settings, _ = gateway.gateway_settings(**gateway._saved_settings(tmp_path), environ={})
    assert settings.worker_turn_timeout_s == 7200
    assert parser.parse_args(["serve", *gateway.serve_argv(settings, tmp_path)]).worker_turn_timeout == 7200
    for bad in (float("nan"), float("inf"), 59, 604801):
        with pytest.raises(ValidationError):
            gateway.gateway_settings("worker", PORT, worker_turn_timeout_s=bad)


def test_unreadable_checks_reset_after_running(h, monkeypatch):
    from test_runtime_hardening import _until

    from dot_bridge.errors import AsbRpcError

    clock, drivers = _clocked_worker(h, monkeypatch)
    with _clocked_request(h, drivers, RESPONSES, "xhigh") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        driver = drivers[0]
        original = h.asb.list_turns
        for count in (1, 2, 0, 1, 2):
            h.asb.list_turns = original if count == 0 else Mock(side_effect=AsbRpcError("unavailable", status_code=503))
            clock.t += 45
            _until(lambda count=count: driver._missing_checks == count)
            assert not h.asb.interrupts and not result.done()
        # The third failed lookup replaces the silent stream. It proves nothing about the turn.
        clock.t += 45
        _until(lambda: driver.signals.get("reattached"))
        assert not h.asb.interrupts and not result.done()
        h.asb.feed(driver.thread_id).put(
            notif(
                "itemCompleted",
                threadId=driver.thread_id,
                turnId=driver.turn_id,
                item={"agentMessage": {"text": "from items"}},
            )
        )
        h.asb.feed(driver.thread_id).put(done(driver.thread_id, driver.turn_id))
        reply = result.result(5)
    assert "response.completed" in reply.text and "turn_stalled" not in reply.text
    assert not h.asb.interrupts and len(h.asb.added) == 1


def test_agent_wait_does_not_end_quiet_worker(h, monkeypatch, tmp_path):
    from test_agent_tools import call
    from test_qa_blind_fixes import make_bundle
    from test_runtime_hardening import _until
    from test_worker_plane import make_pool

    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import resolve_profile

    clock, drivers = _clocked_worker(h, monkeypatch)
    bundle = make_bundle(h.asb)
    home = tmp_path / "worker"
    home.mkdir()
    dispatcher = McpDispatcher(
        resolve_profile(codex_home=home), client_factory=lambda _: bundle, tool_set="workers", max_wait_seconds=5
    )
    dispatcher.team.pool_factory = lambda _: make_pool(home, bundle.backend, bundle.asb)
    try:
        start = call(dispatcher, "spawn", backend="dots", name="quiet", prompt="think", timeout_s=900)
        assert not start["isError"]
        _until(lambda: drivers and drivers[0]._admitted_at)
        driver = drivers[0]
        for _ in range(14):
            clock.t += 45
            _until(lambda: driver._last_probe_at == clock.t)
        assert not call(dispatcher, "wait", names=["quiet"], timeout=0)["structuredContent"]["ready"]
        assert not h.asb.interrupts and driver.status == "running"
        feed = h.asb.feed(driver.thread_id)
        feed.put(notif("itemAgentMessageDelta", threadId=driver.thread_id, turnId=driver.turn_id, delta="finished"))
        feed.put(done(driver.thread_id, driver.turn_id))
        assert (
            call(dispatcher, "wait", names=["quiet"], timeout=5)["structuredContent"]["ready"][0]["status"]
            == "completed"
        )
    finally:
        _release_clocked_workers(drivers)
        dispatcher.close()


def test_quiet_hedge_keeps_only_the_original_submission(h, monkeypatch):
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch, hedge_delay=0.02)
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)

    def spare(self, key, *, primary, **kwargs):
        return self.acquire(
            key,
            model=MODEL,
            effort=primary.requested.get("effort"),
            tools=[],
            fresh=True,
            context_window=primary.requested.get("context_window"),
            developer_instructions=None,
        )

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire_spare", spare)
    with _clocked_request(h, drivers, RESPONSES, "max") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        try:
            for _ in range(14):
                clock.t += 45
                _until(lambda: all(d._last_probe_at == clock.t for d in drivers))
            assert not result.done() and not h.asb.interrupts
        finally:
            winner = drivers[-1]
            feed = h.asb.feed(winner.thread_id)
            feed.put(notif("itemAgentMessageDelta", threadId=winner.thread_id, turnId=winner.turn_id, delta="winner"))
            feed.put(done(winner.thread_id, winner.turn_id))
        reply = result.result(5)
    assert "winner" in reply.text and "response.completed" in reply.text
    rows(h)
    assert len(h.asb.added) == 1 and winner.turn_id not in h.asb.interrupts


def test_running_turn_survives_exhausted_attach_budget(h, monkeypatch):
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch)
    with _clocked_request(h, drivers, RESPONSES, "xhigh") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        driver = drivers[0]
        driver.max_reconnects = 0
        h.asb.feed(driver.thread_id).put(None)
        _until(lambda: driver._reader_lost)
        clock.t += 45
        _until(lambda: h.asb.attach_count == 2)
        feed = h.asb.feed(driver.thread_id)
        h.asb.list_items = Mock(return_value={"items": [{"agentMessage": {"text": "back"}}]})
        feed.put(notif("itemAgentMessageDelta", threadId=driver.thread_id, turnId=driver.turn_id, delta="back"))
        feed.put(done(driver.thread_id, driver.turn_id))
        reply = result.result(5)
    assert "back" in reply.text and "response.completed" in reply.text
    assert len(h.asb.added) == 1 and not h.asb.interrupts


@pytest.mark.parametrize("status", ["running", "TURN_STATUS_RUNNING"])
def test_pinned_running_overrides_ambiguous_notification(h, monkeypatch, status):
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch)
    with _clocked_request(h, drivers, RESPONSES, "xhigh") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        driver = drivers[0]
        feed = h.asb.feed(driver.thread_id)
        h.asb.listed_turns[driver.thread_id] = [dict(id=driver.turn_id, status=status)]
        feed.put(notif("turnCompleted", threadId=driver.thread_id, turn={"id": driver.turn_id}))
        _until(lambda: result.done() or driver._pinned_running)
        assert not result.done()
        clock.t += 45
        _until(lambda: driver._last_probe_at == clock.t)
        feed.put(notif("itemAgentMessageDelta", threadId=driver.thread_id, turnId=driver.turn_id, delta="later"))
        feed.put(done(driver.thread_id, driver.turn_id))
        reply = result.result(5)
    assert "later" in reply.text and "response.completed" in reply.text and not h.asb.interrupts


def test_pinned_completion_cannot_certify_a_different_draft(h, monkeypatch):
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch)
    with _clocked_request(h, drivers, RESPONSES, "max") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        driver = drivers[0]
        h.asb.feed(driver.thread_id).put(
            notif("itemAgentMessageDelta", threadId=driver.thread_id, turnId=driver.turn_id, delta="draft")
        )
        _until(lambda: driver._emitted_text == "draft")
        h.asb.listed_turns[driver.thread_id] = [dict(id=driver.turn_id, status="completed")]
        clock.t += 45
        reply = result.result(5)
    assert "stream_lost" in reply.text and "response.completed" not in reply.text


@pytest.mark.parametrize("source", ["spare", "selected"])
@pytest.mark.parametrize("path", [RESPONSES, MESSAGES, "/v1/chat/completions"])
def test_hedge_policy_on_the_wire(h, monkeypatch, overload_on_reservation, source, path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge.dot_limits import snapshot
    from test_runtime_hardening import _until

    h.config.update(hedge_first_output=0.02, confirm_wait_seconds=1)
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    h.asb.script = lambda *_: []
    req = dict(model=MODEL, input="same question", stream=True)
    if path != RESPONSES:
        req = dict(model=MODEL, messages=[{"role": "user", "content": "same question"}], max_tokens=64, stream=True)
    headers = {"thread-id": "original", **VERSION}
    sent_text = Event()
    handler = h.server.RequestHandlerClass
    emit = handler._write_sse

    def observe(writer, data, **kwargs):
        emit(writer, data, **kwargs)
        if '"first"' in data:
            sent_text.set()

    monkeypatch.setattr(handler, "_write_sse", observe)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(h.post, path, req, headers)
        _until(lambda: len(h.asb.added) == 2)
        first, spare = h.asb.added
        thread, turn = spare["thread"], spare["turn"]
        if source == "selected":
            h.asb.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="first"))
            assert sent_text.wait(2)
        h.asb.feed(thread).put(
            notif(
                "error",
                threadId=thread,
                turnId=turn,
                willRetry=False,
                error={"code": "cyber_policy", "message": "service reason"},
            )
        )
        reply = future.result(4)
    assert reply.headers["x-dot-bridge-hedged"] == "1"
    assert "service reason" in reply.text
    if source == "selected":
        assert reply.status_code == 200 and reply.text.count('"invalid_prompt"') == 1
        assert all(end not in reply.text for end in ("response.completed", "message_stop", "[DONE]"))
    else:
        assert reply.status_code == 400 and reply.json()["error"]["retryable"] is False
    # Finish cleanup before checking the terminal primary and replaying the refusal.
    h.restart()
    assert first["turn"] not in h.asb.interrupts
    assert h.post(path, req, headers).status_code == 400
    assert len(h.asb.added) == 2 and snapshot(h.home)["policy_refusals"]["count"] == 1


def test_earlier_policy_stops_repeat_and_suppresses_conversation_race(h, monkeypatch, available_spare):
    req = dict(model=MODEL, input="same question")
    headers = {"thread-id": "original"}
    h.asb.script = lambda t, u, _: [
        notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyber_policy"})
    ]
    assert h.post(RESPONSES, req, headers).status_code == 400
    h.config["hedge_first_output"] = 0.02
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    delays = []
    prime = hedge._Race.prime

    def observe(race, wait):
        delays.append(race.seconds)
        return prime(race, wait)

    monkeypatch.setattr(hedge._Race, "prime", observe)
    h.asb.script = lambda t, u, _: [done(t, u)]
    assert h.post(RESPONSES, req, {"thread-id": "another"}).status_code == 400
    assert h.post(RESPONSES, req | {"input": "a new question"}, headers).status_code == 200
    assert h.post(RESPONSES, req | {"input": "independent"}, {"thread-id": "fresh"}).status_code == 200
    assert h.post(RESPONSES, req | {"input": "sdk repeat"}, {"x-stainless-retry-count": "1"}).status_code == 200
    assert delays == [0, 0.02, 0]
    markers = list((h.home / ".dot_bridge" / "hedge-refusals").iterdir())
    assert len(markers) == 2 and all(len(p.name) == 64 and p.read_bytes() == b"" for p in markers)


def test_spare_admission_policy_survives_cleanup_failure(h, monkeypatch, overload_on_reservation):
    from dot_bridge.errors import PolicyRefusal

    h.config.update(hedge_first_output=0.02)
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    h.asb.script = lambda *_: []
    start = worker_plane.WorkerSession.start_turn
    release = worker_plane.WorkerPool.release
    submissions = []

    def submit(session, *args, **kwargs):
        submissions.append(session.key)
        if session.key.startswith("gw1:hedge:"):
            raise PolicyRefusal("spare admission reason")
        return start(session, *args, **kwargs)

    def broken(pool, key, **kwargs):
        if key.startswith("gw1:hedge:"):
            raise BridgeError("archive unavailable")
        return release(pool, key, **kwargs)

    monkeypatch.setattr(worker_plane.WorkerSession, "start_turn", submit)
    monkeypatch.setattr(worker_plane.WorkerPool, "release", broken)
    reply = h.post(RESPONSES, dict(model=MODEL, input="question"), {"thread-id": "original"})
    assert reply.headers["x-dot-bridge-hedged"] == "1"
    assert reply.status_code == 400 and "spare admission reason" in reply.text
    assert len(submissions) == 2 and rows(h)[0]["error_code"] == "cyber_policy"


def test_prior_refusal_during_spare_acquisition_prevents_submission(h, monkeypatch, available_spare):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    h.config["hedge_first_output"] = 0.02
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    acquired, resume, released = Event(), Event(), Event()
    acquire = worker_plane.WorkerPool.acquire_spare
    release = worker_plane.WorkerPool.release

    def wait_for_decision(pool, key, **kwargs):
        session = acquire(pool, key, **kwargs)
        acquired.set()
        assert resume.wait(3)
        return session

    def archive(pool, key, **kwargs):
        if key.startswith("gw1:hedge:"):
            released.set()
        return release(pool, key, **kwargs)

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire_spare", wait_for_decision)
    monkeypatch.setattr(worker_plane.WorkerPool, "release", archive)
    h.asb.script = lambda t, u, _: []
    req = dict(model=MODEL, input="same history")
    with ThreadPoolExecutor(1) as executor:
        primary = executor.submit(h.post, RESPONSES, req, {"thread-id": "original"})
        try:
            assert acquired.wait(2)
            h.asb.script = lambda t, u, _: [
                notif("error", threadId=t, turnId=u, willRetry=False, error={"code": "cyber_policy"})
            ]
            assert h.post(RESPONSES, req, {"thread-id": "other", "idempotency-key": "key"}).status_code == 400
            resume.set()
            assert released.wait(2)
        finally:
            resume.set()
            if h.asb.added:
                row = h.asb.added[0]
                h.asb.feed(row["thread"]).put(done(row["thread"], row["turn"]))
        assert primary.result(3).status_code == 200
    assert len(h.asb.added) == 2


def test_matching_readers_share_preheader_hedge_refusal(h, monkeypatch, overload_on_reservation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge.dot_limits import snapshot
    from test_runtime_hardening import _until

    h.config.update(hedge_first_output=0.02, confirm_wait_seconds=5)
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    joined = Event()
    follow = http_server.replay.LiveStream.follow

    def observe(stream, handler):
        joined.set()
        return follow(stream, handler)

    monkeypatch.setattr(http_server.replay.LiveStream, "follow", observe)
    h.asb.script = lambda *_: []
    req, headers = dict(model=MODEL, input="same", stream=True), {"thread-id": "shared"}
    with ThreadPoolExecutor(2) as executor:
        first = executor.submit(h.post, RESPONSES, req, headers)
        _until(lambda: len(h.asb.added) == 2)
        second = executor.submit(h.post, RESPONSES, req, headers)
        assert joined.wait(2)
        row = h.asb.added[1]
        h.asb.feed(row["thread"]).put(
            notif(
                "error",
                threadId=row["thread"],
                turnId=row["turn"],
                willRetry=False,
                error={"code": "cyber_policy", "message": "shared service reason"},
            )
        )
        owner, reader = first.result(5), second.result(5)
    assert owner.status_code == reader.status_code == 400
    assert owner.json() == reader.json() and "shared service reason" in reader.text
    assert reader.headers["x-dot-bridge-replayed"] == "true" and reader.headers["x-dot-bridge-hedged"] == "1"
    _until(lambda: snapshot(h.home)["policy_refusals"]["count"] > 0)
    assert len(h.asb.added) == 2 and snapshot(h.home)["policy_refusals"]["count"] == 1


def test_silent_primary_refused_after_spare_is_ready(h, monkeypatch, available_spare):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge.dot_limits import snapshot
    from test_runtime_hardening import _until

    h.config.update(hedge_first_output=0.01, confirm_wait_seconds=2)
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    ready = Event()
    acquire = worker_plane.WorkerPool.acquire_spare

    def reserve(*args, **kwargs):
        spare = acquire(*args, **kwargs)
        ready.set()
        return spare

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire_spare", reserve)
    h.asb.script = lambda *_: []
    req = dict(input="question", model=MODEL, stream=True)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(h.post, RESPONSES, req, {"thread-id": "original"})
        assert ready.wait(2)
        # Keep the primary silent past the point at which the old gateway submitted the spare.
        time.sleep(0.1)
        row = h.asb.added[0]
        h.asb.feed(row["thread"]).put(
            notif("error", threadId=row["thread"], turnId=row["turn"], error={"code": "cyber_policy"}, willRetry=True)
        )
        assert future.result(5).status_code == 400
    assert len(h.asb.added) == 1
    _until(lambda: snapshot(h.home)["policy_refusals"]["count"] == 1)


def test_policy_on_timeout_interrupt_ends_the_silent_request(h, monkeypatch):
    from threading import Event
    from dot_bridge.errors import PolicyRefusal
    from test_runtime_hardening import _until

    clock, drivers = _clocked_worker(h, monkeypatch, limit=120)
    interrupted = Event()

    def refuse(*args, **kwargs):
        interrupted.set()
        raise PolicyRefusal("service decision")

    h.asb.interrupt_turn = refuse
    with _clocked_request(h, drivers, RESPONSES, "max") as result:
        _until(lambda: drivers and drivers[0]._admitted_at)
        clock.t += 120
        assert interrupted.wait(3)
        clock.t += drivers[0].interrupt_grace_s + 1
        reply = result.result(5)
    assert "cyber_policy" in reply.text
    assert "cyber_policy" in _silent_request(h, RESPONSES, "max").text
    assert len(h.asb.added) == 1


def test_refused_count_replays_without_blocking_generation(h, monkeypatch):
    from dot_bridge.errors import PolicyRefusal

    rows = h.server.state.catalog.rows
    denied = Mock(side_effect=PolicyRefusal())
    monkeypatch.setattr(h.server.state.catalog, "rows", denied)
    for _ in range(2):
        reply = h.post(COUNT, BODY, VERSION)
        assert reply.status_code == 400 and reply.json()["error"]["code"] == "cyber_policy"
    assert denied.call_count == 1
    monkeypatch.setattr(h.server.state.catalog, "rows", rows)
    assert h.post(MESSAGES, BODY, VERSION).status_code == 200
    assert len(h.asb.added) == 1
