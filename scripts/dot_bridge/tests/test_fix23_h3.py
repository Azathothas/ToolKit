# SPDX-License-Identifier: 0BSD
"""Offline gateway and ledger regressions for H3."""

import json
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import TOKEN
from test_fix22_g4 import BODY, MESSAGES, MODEL, RESPONSES, VERSION, _lost_dispatch, rows, terminal_records
from test_fix22_g4 import h as h
from test_mcp_privacy_defaults import full as full
from test_mcp_privacy_defaults import invoke
from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
from test_r17_p6 import base as base
from test_r17_p6 import config as config
from test_r17_p6 import gateway as pooled  # noqa: F401
from test_worker_plane import done, notif

from dot_bridge import analytics, asb, hedge, replay
from dot_bridge import http_server as http
from dot_bridge.cloud_env import NONE
from dot_bridge.errors import BridgeError
from dot_bridge.provider_bridge import Exchange, Out


@pytest.mark.parametrize("source", ["eof", "snapshot"])
def test_completion_matches_emitted_text(tmp_path, source):
    client = object.__new__(asb.AsbClient)
    client.list_turns = lambda *a, **kw: {"turns": [{"id": "turn", "status": "completed"}]}
    client.list_items = lambda *a, **kw: {"items": []}
    driver = asb.AsbTurnDriver(client, "thread", drift_home=tmp_path)
    driver.turn_id = "turn"
    driver._on_text_delta({"delta": "draft"})
    if source == "eof":
        driver._on_stream_end(None)
    else:
        driver._set_snapshot("different")
        driver._on_turn_completed({"status": "completed"})
    assert driver.status == "failed" and driver.error_code == "stream_lost"


CHAT = "/v1/chat/completions"
WIRES = [RESPONSES, MESSAGES, CHAT]
KEY = {**VERSION, "idempotency-key": "again"}


def body(path):
    return dict(BODY if path != RESPONSES else dict(model=MODEL, input="hello"), stream=True)


def test_rebuild_ledger(h, monkeypatch):
    _, _, retry = _lost_dispatch(h, monkeypatch)
    initial = h.bundle.ledger.read_records()
    receipt = replay.Receipt(next(replay._pending_paths(h.home)))
    receipt.save(**(receipt.data | {"checks": replay.MAX_CHECKS}))
    h.asb.script = lambda t, u, text: [
        notif(
            "threadTokenUsageUpdated", threadId=t, turnId=u, tokenUsage={"last": {"inputTokens": 40, "outputTokens": 2}}
        ),
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="ok"),
        done(t, u),
    ]
    assert completed(retry())["output_text"] == "ok"
    terminals = terminal_records(h)
    assert [r["status"] for r in initial] == ["started"]
    assert [r["status"] for r in terminals] == ["completed"]
    assert terminals[0]["attempt_digest"] != initial[0]["attempt_digest"]
    summary = h.bundle.ledger.summarize()
    assert not summary["scope"]["conflicting_terminals"]
    assert summary["totals"]["total_tokens"] == 42 and summary["totals"]["completed"] == 1


@pytest.mark.parametrize("other, reason", [("primary", "conflicting_terminals"), ("hedge", "conflicting_winners")])
def test_ledger_conflicts(tmp_path, other, reason):
    ledger = analytics.AnalyticsLedger(tmp_path)
    for n, attempt in enumerate(["primary", other]):
        ledger.record_turn(
            profile="demo",
            plane="dot_worker",
            response_id="resp_test",
            attempt_id=attempt,
            status="completed",
            winner=True,
            usage=dict(total_tokens=n + 1, reasoning_tokens=0),
        )
    summary = ledger.summarize()
    assert summary["status"] == "partial" and reason in summary["partial_reasons"]


def test_retry_attempt_counts_usage(tmp_path):
    ledger = analytics.AnalyticsLedger(tmp_path)
    args = dict(response_id="resp_test", profile="demo", plane="dot_worker")
    ledger.record_turn(**args, status="refused", attempt_id="primary", winner=True)
    ex = NS(req=NS(wire="responses"), response_id="resp_test", handle=NS())
    race = hedge.prepare(ex, ledger=ledger, profile="demo", started=0, deadline=1, retry=True, attempt_id="primary")
    ledger.record_turn(
        **args, **hedge.attempt_fields(race), status="completed", usage=dict(total_tokens=42, reasoning_tokens=2)
    )
    assert ledger.summarize()["totals"]["total_tokens"] == 42


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 503, "status": "UNAVAILABLE"},
        {"code": 503, "error": {"status": 14}},
        {"code": 503, "message": json.dumps({"status": "UNAVAILABLE"})},
    ],
)
def test_rpc_status(payload):
    error = asb._unwrap_asb_error(asb.RPC_METHODS["ADD_USER_MESSAGE"], 503, payload)
    assert error.status_code == 503 and http._rpc_fields(error)["grpc_status"] == "UNAVAILABLE"


@pytest.mark.parametrize("model", ["C:/fixtures/Example/private-model", "private-model"])
def test_unknown_model_redacted(h, model):
    assert h.post(MESSAGES, dict(BODY, model=model, thinking={"type": "invalid"}), VERSION).status_code == 400
    assert h.post(RESPONSES, dict(model=model, input="hi")).status_code >= 400
    entries = rows(h, 2)
    assert model not in str(entries)
    assert all(e["requested_model"] == "unknown" and e["error_code"] for e in entries)
    assert entries[0]["model_digest"] == entries[1]["model_digest"]


def analytics_failures(bundle):
    bundle.backend.get_plan_limit_history.side_effect = BridgeError("secret diagnostic", code="private-code")
    bundle.backend.get_daily_workspace_user_token_usage_breakdown.side_effect = BridgeError(
        "secret diagnostic", code="forbidden"
    )


def check_partial(result, prefix):
    assert result["status"] == "partial"
    assert "secret diagnostic" not in str(result)
    for part, code in [("plan_limit_history", "backend_error"), ("daily_token_breakdown", "forbidden")]:
        assert result[prefix + part + "_error"] == code
        assert prefix + part + "_error" in result["partial_reasons"]


def test_http_analytics(h):
    analytics_failures(h.bundle)
    check_partial(h.get("/v1/analytics?include_history=true&include_breakdown=true").json(), "server_")


def test_mcp_analytics(full):
    dispatcher, bundle = full
    bundle.ledger.summarize.return_value = {"status": "complete", "totals": {"turns": 1}}
    analytics_failures(bundle)
    check_partial(
        invoke(dispatcher, "dot_analytics", include_history=True, include_breakdown=True)["structuredContent"], ""
    )


def test_blocked_tool_resolution(tmp_path):
    with replay.claim(tmp_path, "a" * 64) as receipt:
        receipt.save(
            state="submitting",
            phase="tool_delivery",
            key="worker",
            safe=False,
            checks=replay.MAX_CHECKS,
            turn_id="t",
            submitted=["call"],
        )
        ref = receipt.reference()
    result = replay.resolve(tmp_path, ref)
    assert result["status"] == "blocked" and result["retryable"] is False
    [entry] = replay.status(tmp_path, None)["pending"]
    assert not entry["recovery_requested"] and entry["suggested_action"] == result["suggested_action"]


def without_keepalive(path, data):
    """The events of a stream. How many signs of life each reader gets depends on the speed of the computer."""
    found = []
    for block in data.decode().split("\n\n"):
        payload = "".join(line[6:] for line in block.splitlines() if line.startswith("data: "))
        if not payload.startswith("{"):
            found += [payload] if payload else []
            continue
        event = json.loads(payload)
        event.pop("sequence_number", None)  # A sign of life takes a number too.
        if event.get("type") in ("ping", "response.in_progress"):
            continue
        if path == CHAT and event.get("choices") == [] and "usage" not in event:
            continue
        found.append(event)
    return found


@pytest.mark.parametrize("path", WIRES)
def test_capacity_join(h, path):
    h.config["max_concurrent"] = 1
    h.restart()
    h.asb.script = lambda t, u, text: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="first")]
    with (
        httpx.Client(
            base_url=h.base, trust_env=False, headers={"Authorization": "Bearer " + TOKEN, **KEY}, timeout=5
        ) as client,
        client.stream("POST", path, json=body(path)) as first,
    ):
        assert first.status_code == 200
        assert client.post(path, json=body(path), headers={"idempotency-key": "other"}).status_code in (503, 529)
        with client.stream("POST", path, json=body(path)) as second:
            assert second.status_code == 200 and second.headers["x-dot-bridge-replayed"] == "true"
            [turn] = h.asb.added
            h.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
            joined = without_keepalive(path, second.read())
            assert joined and joined == without_keepalive(path, first.read())
    assert len([r for r in rows(h, 3) if r.get("replay_outcome") == "joined"]) == 1


@pytest.mark.parametrize("path", WIRES)
def test_visible_heartbeat(h, monkeypatch, path):
    h.config.update(reasoning_summaries=False, sse_keepalive_seconds=10)
    h.restart()
    clock = Mock(wraps=time)
    # Whole seconds: with a fraction, a step of 10 s comes out a hair shorter when the uptime crosses a power of two.
    start = float(int(time.monotonic()))
    clock.monotonic.return_value = start
    monkeypatch.setattr(http, "time", clock)
    frame_times = [start]
    handler = h.server.RequestHandlerClass
    write_frame = handler._write_sse

    def observe(self, data, **kwargs):
        frame_times.append(clock.monotonic())
        write_frame(self, data, **kwargs)

    monkeypatch.setattr(handler, "_write_sse", observe)

    def stream(self, keepalive_s):
        for i in range(1, 23):
            clock.monotonic.return_value = start + i * 5
            yield Out("reasoning", text="hidden")
        self.final_status = "completed"
        yield Out("end", status="completed")

    monkeypatch.setattr(Exchange, "stream", stream)
    reply = h.post(path, body(path), KEY)
    frame = {RESPONSES: "event: response.in_progress", MESSAGES: "event: ping", CHAT: ": keep-alive"}[path]
    assert reply.text.count(frame) >= 11 and "hidden" not in reply.text
    assert frame_times[-1] - start == pytest.approx(110)
    assert max(b - a for a, b in zip(frame_times, frame_times[1:], strict=False)) <= 10.001


def replay_events(path, data):
    # Named events, including Responses progress and Messages pings, are saved in the receipt.
    if path != CHAT:
        return data
    events = []
    for block in data.split(b"\n\n"):
        lines = [line for line in block.splitlines() if not line.startswith(b":")]
        if not lines:
            continue
        if len(lines) == 1 and lines[0].startswith(b"data: {"):
            chunk = json.loads(lines[0][6:])
            if (
                chunk.keys() == {"id", "object", "model", "choices"}
                and chunk["object"] == "chat.completion.chunk"
                and chunk["choices"] == []
            ):
                continue
        events.append(lines)
    return events


@pytest.mark.parametrize("path", WIRES)
def test_replay_logged(h, path):
    h.asb.script = lambda t, u, text: [done(t, u)]
    first = h.post(path, body(path), KEY)
    second = h.post(path, body(path), KEY)
    assert second.headers["x-dot-bridge-replayed"] == "true"
    assert replay_events(path, second.content) == replay_events(path, first.content)
    [entry] = [r for r in rows(h, 2) if r.get("replay_outcome") == "replayed"]
    assert entry["billing"] == "none" and entry["route"] == "local" and len(h.asb.added) == 1


@pytest.mark.parametrize("path", WIRES)
@pytest.mark.parametrize("legacy", [True, False])
def test_damaged_stream(h, path, legacy):
    h.asb.script = lambda t, u, text: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="answer"), done(t, u)]
    assert h.post(path, body(path), KEY).status_code == 200
    receipt = replay.Receipt(next(replay._pending_paths(h.home)))
    data = receipt.data
    if legacy:
        data.pop("event_count", None)
        data.pop("event_digest", None)
        del data["events"][-2 if path != CHAT else 0]
        if path == CHAT:
            data["events"].insert(1, data["events"][0])
        if path == RESPONSES:
            data["events"][-1][1] = json.dumps(
                dict(json.loads(data["events"][-1][1]), sequence_number=len(data["events"]) - 1)
            )
    else:
        data["events"] = [[name, raw.replace("answer", "corrupt")] for name, raw in data["events"]]
    receipt.save(**data)
    response = h.post(path, body(path), KEY)
    assert (
        response.status_code == (400 if path == MESSAGES else 409)
        and "text/event-stream" not in response.headers["content-type"]
    )


def test_pause_missing_after_restart(h, monkeypatch):
    from dot_bridge import provider_bridge

    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    first = completed(h.post(RESPONSES, cap["body"], cap["headers"]))
    follow = follow_up(cap["body"], first["output"][-1], "kept result")
    thread = h.asb.added[0]["thread"]
    h.asb.listed_turns[thread] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    h.restart()
    h.asb.script = lambda t, u, text: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="fresh"), done(t, u)]
    now = time.time()
    monkeypatch.setattr(replay, "time", Mock(time=lambda: now, monotonic=time.monotonic))
    monkeypatch.setattr(provider_bridge, "PAUSE_WAIT_S", 0.05, raising=False)

    def post():
        return h.post(RESPONSES, follow, cap["headers"])

    for delay in (2, 4):
        reply = post()
        assert reply.status_code == 503
        [entry] = replay.status(h.home, None)["pending"]
        assert entry["phase"] == "pause_verification" and int(reply.headers["Retry-After"]) == delay
        now += delay
        h.restart()
    result = post()
    assert completed(result)["output_text"] == "fresh"
    assert len(h.asb.added) == 2 and "kept result" in h.asb.added[-1]["text"] and not h.asb.responses
    assert post().content == result.content


@pytest.mark.parametrize("inspect", ["status", "resolve"])
def test_operator_lookup_preserves_unsent_tool_result(h, monkeypatch, inspect):
    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    first = completed(h.post(RESPONSES, cap["body"], cap["headers"]))
    follow = follow_up(cap["body"], first["output"][-1], "kept result")
    thread = h.asb.added[0]["thread"]
    row = dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")
    h.asb.listed_turns[thread] = [row]
    h.restart()
    monkeypatch.setattr("dot_bridge.provider_bridge.PAUSE_WAIT_S", 0.01)
    assert h.post(RESPONSES, follow, cap["headers"]).status_code == 503
    [entry] = replay.status(h.home, None)["pending"]
    assert entry["phase"] == "pause_verification"
    [path] = replay._pending_paths(h.home, entry["ref"][:12])
    with replay.owned(path.parent, path.stem, wait=replay.GUARD_WAIT_S):
        row["status"] = "completed"
    if inspect == "resolve":
        replay.resolve(h.home, entry["ref"], h.asb)
    else:
        replay.status(h.home, h.asb)
    h.asb.script = lambda t, u, _: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="fresh"), done(t, u)]
    monkeypatch.setattr(replay, "time", Mock(time=lambda: time.time() + 10, monotonic=time.monotonic))
    reply = h.post(RESPONSES, follow, cap["headers"])
    assert reply.status_code == 200, reply.text
    assert completed(reply)["output_text"] == "fresh"
    assert len(h.asb.added) == 2 and "kept result" in h.asb.added[-1]["text"]
    assert h.post(RESPONSES, follow, cap["headers"]).content == reply.content


@pytest.mark.parametrize("path", WIRES)
def test_incomplete_frontier(h, monkeypatch, path):
    now = start = time.time()
    clock = Mock(time=lambda: now, monotonic=lambda: time.monotonic() + now - start)
    monkeypatch.setattr(replay, "time", clock)
    original = replay.recent_turns
    client = NS(list_turns=lambda *a, **kw: {"turns": [{"id": "same"}] * 2})
    monkeypatch.setattr(replay, "recent_turns", lambda session: original(NS(pool=NS(asb=client), thread_id="thread")))
    for delay in (2, 4, 8, 16, 32, 60, 60):
        reply = h.post(path, body(path), KEY)
        assert reply.status_code == (529 if path == MESSAGES else 503) and "dot_bridge" not in reply.text
        assert reply.headers.get("Retry-After") == str(delay), (
            reply.json()["error"].get("code"),
            rows(h)[-1].get("error_code"),
        )
        now += delay
    now += replay.MAX_OUTAGE_S
    final = h.post(path, body(path), KEY)
    assert final.status_code == (400 if path == MESSAGES else 409) and final.headers["x-should-retry"] == "false"
    assert not h.asb.added and rows(h, 3)[0]["operator_action"]


def test_a_list_that_comes_back_ends_the_refusal(h, monkeypatch):
    """After six seconds without a list the conversation was told to end, for good."""
    now = start = time.time()
    clock = Mock(time=lambda: now, monotonic=lambda: time.monotonic() + now - start)
    monkeypatch.setattr(replay, "time", clock)
    original = replay.recent_turns
    client = NS(list_turns=lambda *a, **kw: {"turns": None})
    with monkeypatch.context() as patch:
        patch.setattr(replay, "recent_turns", lambda session: original(NS(pool=NS(asb=client), thread_id="thread")))
        for delay in (2, 4, 8, 16):
            assert h.post(RESPONSES, body(RESPONSES), KEY).status_code == 503
            now += delay
    assert h.post(RESPONSES, body(RESPONSES), KEY).status_code == 200 and len(h.asb.added) == 1


@pytest.mark.parametrize("path", WIRES)
def test_quiet_hedge_headers(h, monkeypatch, path):
    h.config.update(hedge_first_output=0.02, sse_keepalive_seconds=0.05, confirm_wait_seconds=0)
    h.restart()
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)
    monkeypatch.setattr(Exchange, "open_spare", lambda *a, **kw: None)
    h.asb.script = lambda *a: []
    with httpx.Client(
        base_url=h.base, trust_env=False, headers={"Authorization": "Bearer " + TOKEN, **VERSION}, timeout=2
    ) as client:
        try:
            with client.stream("POST", path, json=body(path)) as response:
                assert response.status_code == 200
                lines = response.iter_lines()
                marker = {RESPONSES: "event: response.in_progress", MESSAGES: "event: ping", CHAT: ": keep-alive"}[path]
                if path == RESPONSES:
                    assert any(marker in line for line in lines)
                assert any(marker in line for line in lines)
                [turn] = h.asb.added
                h.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
                assert any("stop" in line or "completed" in line or "[DONE]" in line for line in lines)
        finally:
            for turn in h.asb.added:
                h.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))


def test_pool_followers_leave_producer_capacity(pooled):  # noqa: F811
    pooled.config["max_concurrent"] = 2
    pooled.restart()
    pooled.asb.script = lambda t, u, text: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="ok")]
    headers = {"Authorization": "Bearer " + TOKEN, **KEY}
    with (
        httpx.Client(base_url=pooled.base, trust_env=False, headers=headers, timeout=5) as client,
        client.stream("POST", RESPONSES, json=body(RESPONSES)) as first,
        client.stream("POST", RESPONSES, json=body(RESPONSES)) as follower,
    ):
        semaphore = pooled.server.state.concurrency_sem
        available = semaphore.acquire(False)
        if available:
            semaphore.release()
        [turn] = pooled.asb.added
        pooled.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
        assert first.read() == follower.read()
    assert available
    assert pooled.post(RESPONSES, body(RESPONSES), KEY).content == first.content
    entries = [r for r in rows(pooled, 3) if r.get("route") == "local"]
    assert [r["replay_outcome"] for r in entries] == ["joined", "replayed"]
    assert all(r["billing"] == "none" for r in entries)


def test_replay_disconnected(h, monkeypatch):
    h.asb.script = lambda t, u, text: [done(t, u)]
    assert h.post(RESPONSES, body(RESPONSES), KEY).status_code == 200
    monkeypatch.setattr(replay.Receipt, "replay", Mock(side_effect=ConnectionAbortedError))
    with pytest.raises(httpx.RemoteProtocolError):
        h.post(RESPONSES, body(RESPONSES), KEY)
    entry = rows(h, 2)[-1]
    assert entry["status"] == 499 and entry["billing"] == "none" and entry["outcome"] == "client_disconnected"


def test_lost_admission_completed_once(h):
    from test_fix21_k1_replay import answer, lose, request

    thread, message = lose(h)
    h.asb.listed_turns[thread] = [answer(message)]
    assert completed(request(h))["output_text"] == "restored answer"
    [entry] = terminal_records(h)
    assert entry["status"] == "completed" and not h.bundle.ledger.summarize()["scope"]["conflicting_terminals"]


def test_cli_partial(h, monkeypatch, capsys):
    from contextlib import nullcontext

    from dot_bridge import cli

    analytics_failures(h.bundle)
    monkeypatch.setattr(cli, "AuthManager", Mock())
    monkeypatch.setattr(cli, "DotsBackendClient", lambda *a, **kw: nullcontext(h.bundle.backend))
    monkeypatch.setattr(cli, "AsbClient", lambda *a, **kw: nullcontext(h.asb))
    capsys.readouterr()
    cli.main(["--codex-home", str(h.home), "analytics", "--history", "--breakdown", "--json"])
    check_partial(json.loads(capsys.readouterr().out), "server_")


@pytest.mark.parametrize("path", WIRES)
def test_intact_legacy_replay(h, path):
    h.asb.script = lambda t, u, text: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="legacy"), done(t, u)]
    first = h.post(path, body(path), KEY)
    receipt = replay.Receipt(next(replay._pending_paths(h.home)))
    data = receipt.data
    data.pop("event_count")
    data.pop("event_digest")
    receipt.save(**data)
    reply = h.post(path, body(path), KEY)
    assert reply.status_code == 200 and len(h.asb.added) == 1
    assert replay_events(path, reply.content) == replay_events(path, first.content)


@pytest.mark.parametrize("eof", [False, True])
def test_callback_stream_never_certifies_draft(eof):
    client = asb.AsbClient(Mock(), http_client=Mock(), user_agent="offline")

    def attach(thread_id, *, on_connected, **kw):
        on_connected()
        yield {"type": "textDelta", "turnId": "turn", "delta": "draft"}
        if not eof:
            yield {
                "type": "turnCompleted",
                "turn": {"id": "turn", "status": "completed", "items": [{"agentMessage": {"text": "actual"}}]},
            }

    client.attach = attach
    client.prewarm = Mock(return_value={"threadId": "thread"})
    client.add_user_message = Mock(return_value={"turnId": "turn"})
    client.list_turns = Mock(return_value={"turns": [{"id": "turn", "status": "completed"}]})
    client.list_items = Mock(return_value={"items": []})
    emitted = []
    with pytest.raises(BridgeError) as result:
        client.run_turn("question", ephemeral=not eof, on_delta=emitted.append)
    assert result.value.code == "stream_lost" and emitted == ["draft"]


def test_frontier_pool(pooled, monkeypatch):  # noqa: F811
    now = start = time.time()
    clock = Mock(time=lambda: now, monotonic=lambda: time.monotonic() + now - start)
    monkeypatch.setattr(replay, "time", clock)
    original = replay.recent_turns
    client = NS(list_turns=lambda *a, **kw: {"turns": None})
    monkeypatch.setattr(replay, "recent_turns", lambda session: original(NS(pool=NS(asb=client), thread_id="thread")))
    for delay in (2, 4, 8, 16):
        reply = pooled.post(RESPONSES, body(RESPONSES), KEY)
        assert reply.status_code == 503 and int(reply.headers["Retry-After"]) == delay
        now += delay
    now += replay.MAX_OUTAGE_S
    assert pooled.post(RESPONSES, body(RESPONSES), KEY).status_code == 409
    assert not pooled.asb.added


def test_unsafe_pause_attach_failure(h, monkeypatch):
    from dot_bridge.worker_plane import WorkerSession

    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    first = completed(h.post(RESPONSES, cap["body"], cap["headers"]))
    follow = follow_up(cap["body"], first["output"][-1], "result")
    h.restart()
    monkeypatch.setattr(
        WorkerSession, "recover_existing", Mock(side_effect=BridgeError("lost", code="upstream_unavailable"))
    )
    response = h.post(RESPONSES, follow, cap["headers"])
    assert response.status_code == 503
    [entry] = replay.status(h.home, None)["pending"]
    assert entry["reconcile_after"] > 0
    receipt = next(
        r for path in replay._pending_paths(h.home) if (r := replay.Receipt(path)).data["state"] == "submitting"
    )
    receipt.save(**(receipt.data | dict(safe=False, checks=replay.MAX_CHECKS)))
    response = h.post(RESPONSES, follow, cap["headers"])
    assert response.status_code == 409 and response.headers["x-should-retry"] == "false"
    assert len(h.asb.added) == 1 and not h.asb.responses


def test_control_events_yield_the_wire_clock(monkeypatch):
    from dot_bridge import provider_bridge

    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0.0
    monkeypatch.setattr(provider_bridge, "time", clock)

    def signals(_):
        for i in range(1, 6):
            clock.monotonic.return_value = float(i)
            yield asb.TurnEvent(type="signal", kind="usage", data={})
        yield asb.TurnEvent(type="completed")

    ex = object.__new__(Exchange)
    ex.announce = False
    ex._events = signals
    ex._signal = lambda _: None
    ex.response_usage = {}
    assert next(ex.stream(1)).kind == "keepalive"
    assert clock.monotonic() == 1


def test_confirmation_signal_budget(monkeypatch):
    from collections import deque

    from dot_bridge import provider_bridge

    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0.0
    monkeypatch.setattr(provider_bridge, "time", clock)

    def signals(**kw):
        for i in range(1, 6):
            clock.monotonic.return_value = float(i)
            yield asb.TurnEvent(type="signal", kind="usage", data={})

    ex = object.__new__(Exchange)
    ex._buffer = deque()
    ex.handle = NS(status="running", signals={}, events=signals)
    ex.prime(2)
    assert clock.monotonic() == 2 and len(ex._buffer) == 2


def test_unreplayable_tool_delivery(h, monkeypatch):
    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    first = completed(h.post(RESPONSES, cap["body"], cap["headers"]))
    follow = follow_up(cap["body"], first["output"][-1], "result")
    del follow["input"][-2]
    monkeypatch.setattr(
        h.asb, "respond_server_request", Mock(side_effect=BridgeError("lost", code="upstream_unavailable"))
    )
    assert h.post(RESPONSES, follow, cap["headers"]).status_code == 503
    r = next(r for path in replay._pending_paths(h.home) if (r := replay.Receipt(path)).data["state"] == "submitting")
    assert not r.data["safe"]


def test_verified_empty_without_deltas(tmp_path):
    client = object.__new__(asb.AsbClient)
    client.list_turns = lambda *a, **kw: {"turns": [{"id": "turn", "status": "completed"}]}
    client.list_items = lambda *a, **kw: {"items": []}
    driver = asb.AsbTurnDriver(client, "thread", drift_home=tmp_path)
    driver.turn_id = "turn"
    driver._on_stream_end(None)
    assert driver.status == "completed" and driver.text_complete and driver.text == ""


@pytest.mark.parametrize("path", WIRES)
def test_eof_refuses_publication(h, path):
    def script(t, u, text):
        h.asb.listed_turns[t] = [dict(id=u, status="completed")]
        return [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="draft"), None]

    h.asb.script = script
    h.asb.list_items = Mock(return_value={"items": []})
    response = h.post(path, body(path), KEY)
    terminal = {MESSAGES: "message_stop", RESPONSES: "response.completed", CHAT: "[DONE]"}[path]
    assert "draft" in response.text and terminal not in response.text and "error" in response.text
    assert replay.Receipt(next(replay._pending_paths(h.home))).data["state"] != "complete"
    assert rows(h)[0]["outcome"] == "failed"


@pytest.mark.parametrize("wait", [0, 0.28])
def test_preheader_race_clock(monkeypatch, wait):
    import queue

    now = 0.0
    monkeypatch.setattr(hedge, "time", NS(monotonic=lambda: now))
    primary = NS(ex=NS(req=NS(stream=True)), error=None)
    race = hedge._Race(primary, None, "demo", "", None, 5, 15, None)

    def wait_ready(timeout):
        nonlocal now
        now += timeout
        raise queue.Empty

    monkeypatch.setattr(race.ready, "get", wait_ready)
    monkeypatch.setattr(race, "_spawn", Mock())
    race.prime(wait)
    assert now == pytest.approx(wait) and not race.committed
    assert next(race.stream(1)).kind == "keepalive"


def test_chat_comment_disconnect_preserves_followers(h):
    handler = object.__new__(h.server.RequestHandlerClass)
    import threading

    handler._sse_write_lock = threading.Lock()
    handler.wfile = Mock()
    handler.wfile.write.side_effect = BrokenPipeError
    handler.connection = Mock()
    handler._live = replay.LiveStream()
    handler._write_sse_comment()
    handler._write_sse("heartbeat")
    assert handler._live.owner_gone and handler._live.frames == [(None, "heartbeat")]
    handler.connection.shutdown.assert_called_once()


def test_blocked_cli_is_not_success(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext

    from dot_bridge import cli

    monkeypatch.setattr(cli, "AuthManager", Mock())
    monkeypatch.setattr(cli, "AsbClient", lambda *a, **kw: nullcontext(None))
    with replay.claim(tmp_path, "a" * 64) as receipt:
        receipt.save(
            state="submitting",
            phase="tool_delivery",
            key="worker",
            safe=False,
            checks=replay.MAX_CHECKS,
            turn_id="turn",
            submitted=["call"],
        )
        ref = receipt.reference()
    assert replay.status(tmp_path, None)["status"] == "blocked"
    capsys.readouterr()
    code = cli.main(["replay", "resolve", ref, "--json", "--codex-home", str(tmp_path)])
    assert code != 0 and json.loads(capsys.readouterr().out)["status"] == "blocked"


@pytest.mark.parametrize("path", WIRES)
def test_completed_replay_at_capacity(h, path):
    h.config["max_concurrent"] = 1
    h.restart()
    h.asb.script = lambda t, u, text: [done(t, u)]
    first = h.post(path, body(path), KEY)
    rows(h)
    with h.server.state.concurrency_sem:
        second = h.post(path, body(path), KEY)
    assert second.status_code == 200
    assert replay_events(path, second.content) == replay_events(path, first.content)
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("terminal", ["failed", "completed"])
def test_terminal_hook_gap(tmp_path, terminal):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    started = threading.Event()
    resume = threading.Event()

    def finish(_):
        started.set()
        resume.wait(4)

    driver = asb.AsbTurnDriver(NS(), "thread", drift_home=tmp_path, on_finish=finish)
    ex = object.__new__(Exchange)
    ex.req = NS(receipt=None)
    ex.environment = NONE
    ex.handle = NS(_driver=driver, status=terminal)
    ex.announce = False
    ex._events = lambda timeout: driver.events(timeout=timeout)
    ex._container_progress = lambda: None
    ex.response_usage = {}
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(driver._finish, terminal, code="turn_stalled" if terminal == "failed" else None)
        try:
            assert started.wait(2)
            events = ex.stream(0.01)
            assert next(events).kind == "keepalive"
        finally:
            resume.set()
        result.result(2)
    end = list(events)[-1]
    assert end.status == terminal
    if terminal == "failed":
        assert end.code == "turn_stalled"


def test_missing_analytics_component(h):
    h.bundle.backend.get_plan_limit_history.return_value = None
    payload = h.get("/v1/analytics?include_history=true").json()
    assert payload["status"] == "partial"
    assert payload["server_plan_limit_history_error"] == "backend_error"
    assert "server_plan_limit_history_error" in payload["partial_reasons"]


def test_invalid_replay_is_unbilled(h):
    h.asb.script = lambda t, u, text: [done(t, u)]
    assert h.post(RESPONSES, body(RESPONSES), KEY).status_code == 200
    receipt = replay.Receipt(next(replay._pending_paths(h.home)))
    receipt.save(**(receipt.data | {"events": []}))
    assert h.post(RESPONSES, body(RESPONSES), KEY).status_code == 409
    recorded = next(row for row in rows(h, 2) if row["status"] == 409)
    assert recorded.get("route") == "local" and recorded["billing"] == "none"
    assert recorded["replay_outcome"] == "invalid"
