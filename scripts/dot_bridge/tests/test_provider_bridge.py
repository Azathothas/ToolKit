# SPDX-License-Identifier: 0BSD
"""Worker plane behind /v1/responses and /v1/chat/completions: binding, delta, tool loop, planes, catalog."""

from __future__ import annotations

import copy
import json
import socket
import time
from pathlib import Path
from typing import Any

import pytest
from provider_harness import TOKEN, Harness, fixture, sse_events
from test_worker_plane import done, notif, tool_req

from dot_bridge.errors import BridgeError, UsageLimitExceededError
from dot_bridge.provider_bridge import (
    BRIDGE_PREAMBLE,
    IMAGE_NOTICE,
    RequestDefaults,
    alias_instruction_refs,
    chat_to_responses,
    integral_numbers,
    item_hash,
    parse_request,
    render_turn,
)
from dot_bridge.responses import extract_call_object

EXEC_INPUT = "const r = await tools.exec_command({cmd: 'echo CAPTURE-OK'});\ntext(JSON.stringify(r));"


@pytest.fixture
def harness(tmp_path: Path):
    h = Harness(tmp_path)
    yield h
    h.stop()


def codex_turn_script(asb, *, effort: str = "high", final: str = "Done: CAPTURE-OK"):
    def script(thread, turn, text):
        return [
            notif(
                "rawResponseItemCompleted",
                threadId=thread,
                turnId=turn,
                item={"configurationUpdate": {"reasoning": {"effort": effort}}},
            ),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="Running it. ", itemId="m1"),
            tool_req(thread, turn, "r1", "exec", {"input": EXEC_INPUT}, ns="local__functions"),
        ]

    def on_tool(thread, turn, rid, out, ok):
        return [
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={"last": {"inputTokens": 900, "outputTokens": 12}, "modelContextWindow": 828400},
            ),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=final, itemId="m2"),
            done(thread, turn),
        ]

    asb.script, asb.on_tool = script, on_tool


def completed(resp) -> dict[str, Any]:
    events = sse_events(resp.text)
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    assert events[-1]["type"] == "response.completed", events[-1]
    return events[-1]["response"]


def follow_up(first_body: dict[str, Any], call_item: dict[str, Any], output_text: str) -> dict[str, Any]:
    body = copy.deepcopy(first_body)
    echo = {**call_item}
    body["input"] = [
        *body["input"],
        echo,
        {
            "type": "custom_tool_call_output",
            "id": "ctco_x",
            "call_id": call_item["call_id"],
            "output": [{"type": "input_text", "text": output_text}],
        },
    ]
    return body


def test_codex_capture_tool_loop_and_next_turn_stay_on_one_worker(harness):
    asb = harness.asb
    codex_turn_script(asb)
    cap = fixture("codex_turn_request.json")
    hdrs = cap["headers"]
    r1 = harness.post("/v1/responses", cap["body"], hdrs)
    assert r1.status_code == 200
    assert r1.headers["x-dot-bridge-route"] == "dot_worker"
    assert r1.headers["x-dot-bridge-binding"] == "header"
    assert r1.headers["x-dot-bridge-confirmed-effort"] == "high"
    assert r1.headers["x-dot-bridge-worker-generation"] == "1"
    assert r1.headers["x-dot-bridge-billing-basis"] == "forked_dot_thread"
    resp = completed(r1)
    assert resp["model"] == "gpt-6.3-astra"
    kinds = [i["type"] for i in resp["output"]]
    assert kinds == ["message", "custom_tool_call"]
    call = resp["output"][1]
    assert (call["name"], call["namespace"], call["input"]) == ("exec", "functions", EXEC_INPUT)
    assert '"type": "response.output_text.delta"' in r1.text.replace('"type":"', '"type": "')
    # Instructions travel through UpdateConfig with the bridge preamble; the turn carries only user items.
    update = asb.updates[-1]
    assert BRIDGE_PREAMBLE in update["developer_instructions"]
    assert "You are Codex" in update["developer_instructions"]
    namespaces = {spec["namespace"]["name"] for spec in update["dynamic_tools"] if "namespace" in spec}
    assert {"local__functions", "local__collaboration", "local__clock"} <= namespaces
    first_text = asb.added[0]["text"]
    assert "Run echo CAPTURE-OK then say done" in first_text and "You are Codex" not in first_text
    assert (asb.added[0]["model"], asb.added[0]["effort"]) == ("gpt-6.3-astra", "high")

    # Tool follow-up (same turn id, full replay): routed to the paused turn, which streams on.
    body2 = follow_up(cap["body"], call, "CAPTURE-OK")
    r2 = harness.post("/v1/responses", body2, hdrs)
    resp2 = completed(r2)
    assert resp2["output_text"] == "Done: CAPTURE-OK"
    assert resp2["usage"]["input_tokens"] == 900
    # The first usage signal can arrive during durable receipt publication, before headers.
    assert r2.headers["x-dot-bridge-context-window"] in ("unconfirmed", "828400")
    assert harness.log(2)[-1]["confirmed_context_window"] == "828400"
    assert asb.responses == [("r1", True, "CAPTURE-OK")]
    assert len(asb.added) == 1 and len(asb.forks) == 1

    # Next user turn with another model and effort: only the new message is delivered, same thread.
    codex_turn_script(asb, effort="medium")
    asb.script = lambda thread, turn, text: [
        notif(
            "rawResponseItemCompleted",
            threadId=thread,
            turnId=turn,
            item={"configurationUpdate": {"reasoning": {"effort": "medium"}}},
        ),
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="multiplied"),
        done(thread, turn),
    ]
    body3 = copy.deepcopy(body2)
    body3["model"] = "gpt-6.2-sol"
    body3["reasoning"] = {"effort": "medium"}
    body3["input"] += [
        *resp2["output"],
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Add multiply."}]},
    ]
    r3 = harness.post("/v1/responses", body3, hdrs)
    assert completed(r3)["output_text"] == "multiplied"
    assert asb.added[1]["text"] == "Add multiply."
    assert (asb.added[1]["model"], asb.added[1]["effort"]) == ("gpt-6.2-sol", "medium")
    assert asb.added[1]["thread"] == asb.added[0]["thread"] and len(asb.forks) == 1
    assert r3.headers["x-dot-bridge-confirmed-effort"] == "medium"
    assert r3.headers["x-dot-bridge-context-window"] == "828400"
    rows = harness.log(3)
    assert [r["mode"] for r in rows] == ["new_turn", "continue", "new_turn"]
    assert {r["route"] for r in rows} == {"dot_worker"} and len({r["worker"] for r in rows}) == 1
    assert [r["confirmed_effort"] for r in rows] == ["high", "high", "medium"]
    log_text = harness.log_path.read_text(encoding="utf-8")
    for secret in (TOKEN, "CAPTURE-OK", cap["headers"]["thread-id"], "Add multiply"):
        assert secret not in log_text


def test_codex_sub_agent_gets_its_own_worker_with_its_own_settings(harness):
    asb = harness.asb
    cap = fixture("codex_turn_request.json")
    harness.post("/v1/responses", cap["body"], cap["headers"])
    meta = json.loads(cap["headers"]["x-codex-turn-metadata"])
    meta.update(agent_name="/root/divide", reasoning_effort="medium")
    child = {**cap["headers"], "x-codex-turn-metadata": json.dumps(meta)}
    body = {**cap["body"], "model": "gpt-6.3-astra", "reasoning": {"effort": "medium"}}
    r = harness.post("/v1/responses", body, child)
    assert r.status_code == 200
    assert len(asb.forks) == 2
    assert asb.added[0]["thread"] != asb.added[1]["thread"]
    assert asb.added[1]["effort"] == "medium"
    rows = harness.log(2)
    assert rows[0]["worker"] != rows[1]["worker"] and rows[1]["agent_name"] == "/root/divide"


def test_prefix_mismatch_starts_a_new_generation_with_a_transcript(harness):
    asb = harness.asb
    body = {"model": "gpt-6.3-astra", "input": [{"role": "user", "content": "first question"}], "stream": False}
    hdrs = {"session-id": "conv-edit"}
    assert harness.post("/v1/responses", body, hdrs).status_code == 200
    edited = {
        **body,
        "input": [
            {"role": "user", "content": "edited question"},
            {"role": "assistant", "content": "an answer"},
            {"role": "user", "content": "and now?"},
        ],
    }
    r = harness.post("/v1/responses", edited, hdrs)
    assert r.status_code == 200
    assert r.headers["x-dot-bridge-worker-generation"] == "2"
    assert len(asb.forks) == 2 and asb.archived  # the old generation is archived
    text = asb.added[-1]["text"]
    assert text.startswith('<conversation_transcript reason="new_generation">')
    assert "edited question" in text and "[assistant]\nan answer" in text and "and now?" in text
    assert harness.log(2)[-1]["mode"] == "bootstrap"


def test_gateway_restart_between_tool_call_and_output_reattaches(harness):
    asb = harness.asb
    codex_turn_script(asb)
    cap = fixture("codex_turn_request.json")
    resp = completed(harness.post("/v1/responses", cap["body"], cap["headers"]))
    call = resp["output"][-1]
    harness.restart()
    # Real Attach replays the thread. Simulate that on the replacement reader only.
    attach = asb.attach

    def replay(tid, **kw):
        yield from asb.script(tid, asb.added[0]["turn"], "")
        yield from attach(tid, **kw)

    asb.attach = replay
    r = harness.post("/v1/responses", follow_up(cap["body"], call, "TOOL-RESULT-42"), cap["headers"])
    assert completed(r)["output_text"] == "Done: CAPTURE-OK"
    assert len(asb.forks) == len(asb.added) == 1
    assert asb.responses == [("r1", True, "TOOL-RESULT-42")]
    assert not asb.interrupts
    assert harness.log(2)[-1]["mode"] == "continue"


def test_stateless_chat_client_tool_loop_binds_by_history_prefix(harness):
    asb = harness.asb
    asb.script = lambda thread, turn, text: [tool_req(thread, turn, "w1", "get_weather", {"city": "Oslo"})]
    asb.on_tool = lambda thread, turn, rid, out, ok: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="Sunny in Oslo"),
        done(thread, turn),
    ]
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
    messages = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Weather in Oslo?"}]
    r1 = harness.post("/v1/chat/completions", {"model": "gpt-6.2-sol", "messages": messages, "tools": tools})
    assert r1.status_code == 200 and r1.headers["x-dot-bridge-binding"] == "one_shot"
    choice = r1.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["function"]["name"] == "get_weather" and json.loads(call["function"]["arguments"]) == {"city": "Oslo"}
    messages += [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "12C sunny"},
    ]
    r2 = harness.post(
        "/v1/chat/completions",
        {"model": "gpt-6.2-sol", "messages": messages, "tools": tools, "stream": True},
    )
    assert r2.headers["x-dot-bridge-binding"] == "prefix"
    chunks = sse_events(r2.text)
    assert "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c.get("choices")) == "Sunny in Oslo"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop" and r2.text.rstrip().endswith("data: [DONE]")
    assert asb.responses == [("w1", True, "12C sunny")] and len(asb.forks) == 1 and len(asb.added) == 1


def test_previous_response_id_continues_the_bound_worker(harness):
    asb = harness.asb
    r1 = harness.post("/v1/responses", {"model": "gpt-6.2-sol", "input": "hello"})
    rid = r1.json()["id"]
    r2 = harness.post("/v1/responses", {"model": "gpt-6.2-sol", "previous_response_id": rid, "input": "again"})
    assert r2.status_code == 200 and r2.headers["x-dot-bridge-binding"] == "previous_response"
    assert asb.added[-1]["text"] == "again" and asb.added[0]["thread"] == asb.added[1]["thread"]
    stale = harness.post("/v1/responses", {"model": "gpt-6.2-sol", "previous_response_id": rid, "input": "x"})
    assert stale.status_code == 400


@pytest.mark.parametrize(
    ("fallback", "route", "status"),
    # A subagent fallback (Codex credits) is refused at startup: see test_credit_policy.py.
    [("none", None, 400), ("room", "room", 200)],
)
def test_admission_refusal_is_a_real_status_or_a_reported_fallback(tmp_path, fallback, route, status):
    h = Harness(tmp_path, fallback_plane=fallback)
    try:
        original = h.asb.add_user_message

        def refuse_forks(tid, text, **kw):
            if tid.startswith("fork-"):
                raise UsageLimitExceededError("workspace is out of credits", retry_after=30)
            return original(tid, text, **kw)

        h.asb.add_user_message = refuse_forks
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi", "stream": True})
        assert r.status_code == status
        if status == 400:
            assert r.headers["X-Should-Retry"] == "false"
            assert int(r.headers["retry-after"]) >= 1
            assert r.headers["content-type"].startswith("application/json")
            assert r.json()["error"]["code"] == "dot_worker_limit"
            return
        assert r.headers["x-dot-bridge-route"] == route
        assert r.headers["x-dot-bridge-fallback-from"] == "worker"
        assert r.headers["x-dot-bridge-fallback-reason"] == "dot_worker_limit"
        assert r.headers["x-dot-bridge-billing"] == "dot"
        resp = completed(r)
        assert resp["model"] == ("dot:Dot" if route == "room" else "gpt-6.3-astra")
        last = h.log(1)[-1]
        assert last["fallback_from"] == "worker" and last["route"] == route and last["billing"] == "dot"
    finally:
        h.stop()


def test_failed_turn_streams_a_complete_response_failed(harness):
    harness.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="partial"),
        notif(
            "turnCompleted",
            threadId=thread,
            turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"message": "model exploded"}},
        ),
    ]
    r = harness.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi", "stream": True})
    events = sse_events(r.text)
    last = events[-1]
    assert last["type"] == "response.failed" and isinstance(last["sequence_number"], int)
    assert last["response"]["status"] == "failed" and last["response"]["id"].startswith("resp_")
    assert set(last["response"]["error"]) == {"code", "message"}
    assert not any(e["type"] == "response.completed" for e in events)
    plain = harness.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"}, {"session-id": "np"})
    assert plain.status_code == 502 and "Attach" in plain.json()["error"]["message"]
    assert "model exploded" not in plain.text and "model exploded" not in r.text


def test_tool_choice_none_offers_no_tools_and_required_says_so(harness):
    body = {
        "model": "gpt-6.3-astra",
        "input": "hi",
        "tools": [{"type": "function", "name": "t", "parameters": {"type": "object"}}],
        "tool_choice": "none",
    }
    harness.post("/v1/responses", body, {"session-id": "a"})
    assert harness.asb.updates[-1]["dynamic_tools"] == []
    harness.post("/v1/responses", {**body, "tool_choice": "required"}, {"session-id": "b"})
    assert len(harness.asb.updates[-1]["dynamic_tools"]) == 1
    assert "must answer this turn with a call" in harness.asb.added[-1]["text"]


def test_routes_health_compact_and_unknown(harness):
    assert harness.get("/healthz", auth=False).status_code == 200
    assert harness.get("/v1/nothing", auth=False).status_code == 404
    assert harness.get("/v1/nothing").status_code == 404
    compact = harness.post("/v1/responses/compact", {"model": "gpt-6.3-astra", "input": "x"})
    assert compact.status_code == 404 and compact.json()["error"]["code"] == "route_not_found"
    assert harness.get("/v1/responses/resp_1").status_code == 404


def test_catalog_is_the_validation_source_and_worker_windows_are_explicit(tmp_path):
    h = Harness(tmp_path, default_context_window=600000)
    try:
        models = h.get("/v1/codex/models").json()["models"]
        astra = next(m for m in models if m["slug"] == "gpt-6.3-astra")
        assert astra["context_window"] == 600000 and astra["effective_context_window_percent"] == 95
        bad_model = h.post("/v1/responses", {"model": "gpt-nope", "input": "x"})
        assert bad_model.status_code == 400 and bad_model.json()["error"]["code"] == "model_not_found"
        bad_effort = h.post("/v1/responses", {"model": "gpt-6.2-sol", "input": "x", "reasoning": {"effort": "xhigh"}})
        assert bad_effort.json()["error"]["code"] == "unsupported_effort"
        assert h.post("/v1/responses", {"model": "gpt-6.2-sol", "input": "x"}).status_code == 200
        assert h.asb.forks[-1]["config"] == {
            "model_context_window": 600000,
            "model_auto_compact_token_limit": 450000,
        }
        override = h.post(
            "/v1/responses",
            {"model": "gpt-6.2-sol", "input": "x"},
            {"x-dot-bridge-context-window": "872000", "session-id": "w"},
        )
        assert override.status_code == 200 and h.asb.forks[-1]["config"]["model_context_window"] == 872000
    finally:
        h.stop()
    h2 = Harness(tmp_path / "two")
    try:
        astra = next(m for m in h2.get("/v1/codex/models").json()["models"] if m["slug"] == "gpt-6.3-astra")
        assert astra["context_window"] == 872000
        assert h2.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "x"}).status_code == 200
        assert h2.asb.forks[-1]["config"]["model_context_window"] == 872000, "advertised window = fork window"
        assert [lvl["effort"] for lvl in astra["supported_reasoning_levels"]] == ["low", "medium", "high", "xhigh"]
    finally:
        h2.stop()


def test_room_plane_reports_the_dot_and_wires_idempotency_priority_and_busy(tmp_path):
    h = Harness(tmp_path, force_plane="room")
    try:
        delegate = h.bundle.delegates.delegate
        meta = {"thread_id": "t-1", "turn_id": "turn-1", "agent_name": "/root/helper", "request_kind": "turn"}
        hdrs = {"x-codex-turn-metadata": json.dumps(meta)}
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"}, hdrs)
        assert r.json()["model"] == "dot:Dot" and r.headers["x-dot-bridge-route"] == "room"
        kwargs = delegate.call_args.kwargs
        assert kwargs["priority"] == "background" and kwargs["idempotency_key"].startswith("gw:")
        again = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"}, hdrs)
        assert again.status_code == 200 and delegate.call_args.kwargs["idempotency_key"] == kwargs["idempotency_key"]
        delegate.return_value = {"status": "failed", "error_code": "room_busy", "retry_after": 7, "error": "busy"}
        busy = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"})
        assert busy.status_code == 429 and busy.headers["retry-after"] == "7"
        assert h.bundle.delegates.delegate.call_args.kwargs["priority"] == "interactive"
        delegate.return_value = {"status": "completed", "complete": False, "text": "half", "dot": "Dot"}
        incomplete = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hi"})
        assert incomplete.status_code == 502 and "half" not in incomplete.text
    finally:
        h.stop()


def test_tolerant_room_tool_json_keeps_nonce_validation():
    reply = 'Sure.\n```json\n{"request":"abc","tool":"t","arguments":{}}\n```\nDone.'
    assert extract_call_object(reply) == {"request": "abc", "tool": "t", "arguments": {}}
    assert extract_call_object("plain answer {not json}") is None
    with pytest.raises(BridgeError):
        extract_call_object('{"request":"a","tool":"t","arguments":{}} {"request":"a","tool":"u","arguments":{}}')
    with pytest.raises(BridgeError):
        extract_call_object('{"request":"a","request":"b","tool":"t","arguments":{}}')


def test_client_disconnect_interrupts_the_turn_and_the_next_request_recovers(harness):
    asb = harness.asb
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="\u2026")
    ]
    port = int(harness.base.rsplit(":", 1)[1])
    raw = json.dumps({"model": "gpt-6.3-astra", "input": "long task", "stream": True}).encode()
    sock = socket.create_connection(("127.0.0.1", port))
    sock.sendall(
        b"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
        + f"Authorization: Bearer {TOKEN}\r\nsession-id: cancel-me\r\nContent-Length: {len(raw)}\r\n\r\n".encode()
        + raw
    )
    assert b"200" in sock.recv(4096)
    sock.close()
    deadline = time.monotonic() + 5
    while not asb.interrupts and time.monotonic() < deadline:
        time.sleep(0.05)
    assert asb.interrupts, "a vanished client interrupts the worker turn"
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="fresh"),
        done(thread, turn),
    ]
    body = {
        "model": "gpt-6.3-astra",
        "input": [{"role": "user", "content": "long task"}, {"role": "user", "content": "try again"}],
    }
    r = harness.post("/v1/responses", body, {"session-id": "cancel-me"})
    assert r.status_code == 200 and r.json()["output_text"] == "fresh"
    assert asb.added[-1]["text"] == "try again"


def test_reasoning_summaries_stream_as_reasoning_items_and_are_never_echoed(harness):
    asb = harness.asb
    asb.script = lambda thread, turn, text: [
        notif("itemReasoningSummaryTextDelta", threadId=thread, turnId=turn, delta="thinking", summaryIndex=0),
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="answer"),
        done(thread, turn),
    ]
    body = {"model": "gpt-6.3-astra", "input": [{"role": "user", "content": "q"}], "stream": True}
    r = harness.post("/v1/responses", body, {"session-id": "rs"})
    resp = completed(r)
    assert [i["type"] for i in resp["output"]] == ["reasoning", "message"]
    assert resp["output"][0]["summary"] == [{"type": "summary_text", "text": "thinking"}]
    assert "response.reasoning_summary_text.delta" in r.text
    replay = {**body, "input": [*body["input"], *resp["output"], {"role": "user", "content": "next"}]}
    harness.post("/v1/responses", replay, {"session-id": "rs"})
    assert asb.added[-1]["text"] == "next"


def test_changed_instructions_rebind_the_worker_config(harness):
    body = {"model": "gpt-6.3-astra", "instructions": "rule one", "input": [{"role": "user", "content": "a"}]}
    harness.post("/v1/responses", body, {"session-id": "ins"})
    later = {**body, "instructions": "rule two", "input": [*body["input"], {"role": "user", "content": "b"}]}
    harness.post("/v1/responses", later, {"session-id": "ins"})
    assert len(harness.asb.updates) == 2 and "rule two" in harness.asb.updates[-1]["developer_instructions"]
    assert len(harness.asb.forks) == 1


def test_environment_header_is_refused_unless_enabled(tmp_path):
    h = Harness(tmp_path)
    try:
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "x"}, {"x-dot-bridge-environment": "managed"})
        assert r.status_code == 400 and "allow-environment-header" in r.json()["error"]["message"]
        r = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "x"}, {"x-dot-bridge-environment": "pc"})
        assert r.status_code == 400
        assert not h.asb.forks
    finally:
        h.stop()


def test_capture_items_hash_to_a_prefix_and_render_without_instructions():
    a, b = fixture("codex_turn_request.json"), fixture("codex_tool_followup.json")
    ra = parse_request(a["body"], a["headers"], wire="responses", defaults=RequestDefaults())
    rb = parse_request(b["body"], b["headers"], wire="responses", defaults=RequestDefaults())
    ha, hb = [item_hash(i) for i in ra.items], [item_hash(i) for i in rb.items]
    assert hb[: len(ha)] == ha and len(hb) == len(ha) + 2
    # A volatile id or status never changes a hash; content does.
    item = rb.items[-2]
    assert item_hash({**item, "id": "other", "status": "in_progress"}) == item_hash(item)
    assert item_hash({**item, "input": "x"}) != item_hash(item)
    assert (ra.conv_source, ra.agent_name, ra.effort, ra.request_kind) == ("header", "/root", "high", "turn")
    assert "You are Codex" in ra.instructions and len(ra.tools) == 3


def test_render_marks_images_and_unknown_items():
    text = render_turn(
        [
            {"role": "user", "content": [{"type": "input_text", "text": "look"}, {"type": "input_image"}]},
            {"type": "mystery", "x": 1},
        ]
    )
    assert "look" in text and IMAGE_NOTICE in text and '"type":"mystery"' in text


def test_chat_messages_map_to_items_with_tool_calls_and_outputs():
    body = chat_to_responses(
        {
            "model": "m",
            "messages": [
                {"role": "system", "content": "s"},
                {"role": "user", "content": [{"type": "text", "text": "u"}]},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "r"},
            ],
            "tool_choice": {"type": "function", "function": {"name": "f"}},
            "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        }
    )
    assert [i["type"] for i in body["input"]] == ["message", "message", "function_call", "function_call_output"]
    assert body["tool_choice"] == {"type": "function", "name": "f"} and body["tools"][0]["name"] == "f"


def test_serve_accepts_the_managed_gateway_argv(tmp_path, monkeypatch):
    from dot_bridge import cli
    from dot_bridge.gateway import gateway_settings, serve_argv

    settings, _ = gateway_settings(
        "worker",
        18999,
        fallback="room",
        default_model="gpt-6.3-astra",
        default_effort="high",
        default_context_window=600000,
        environ={},
    )
    args = cli._build_parser().parse_args(["serve", *serve_argv(settings, tmp_path)])
    assert (args.force_plane, args.fallback_plane, args.max_body_mib, args.rate_limit) == ("worker", "room", 64, 600)
    assert (args.default_model, args.default_effort, args.default_context_window) == ("gpt-6.3-astra", "high", 600000)
    old = cli._build_parser().parse_args(
        ["serve", "--max-body-mb", "8", "--rate-limit", "5", "--worker-strategy", "fork"]
    )
    assert (old.max_body_mib, old.rate_limit, old.worker_strategy) == (8, 5, ["fork"])


def test_contract_command_runs_the_canary(monkeypatch, tmp_path, capsys):
    from conftest import write_auth_json

    from dot_bridge import cli, contract

    home = tmp_path / "codex"
    write_auth_json(home)
    seen = {}

    def fake_run(clients, codex_home, **kw):
        seen["clients"] = clients
        return {"schema_version": 1, "ok": False, "counts": {"drift": 1}, "checks": []}

    monkeypatch.setattr(contract, "run_checks", fake_run)
    rc = cli.main(["--codex-home", str(home), "--json", "contract"])
    assert rc == 1 and json.loads(capsys.readouterr().out)["counts"] == {"drift": 1}
    assert hasattr(seen["clients"], "backend") and hasattr(seen["clients"], "asb")


def test_struct_doubles_become_integers_for_client_schemas():
    # Live 2026-12-14: Codex refused `wait` arguments {"max_tokens": 10000.0} ("expected u64").
    assert integral_numbers({"a": 10000.0, "b": [1.0, 2.5], "c": {"d": 3.0}, "e": True}) == {
        "a": 10000,
        "b": [1, 2.5],
        "c": {"d": 3},
        "e": True,
    }


def test_instructions_name_the_client_tools_not_the_worker_builtins():
    # Live 2026-12-14: Codex's text sent the worker to its built-in cloud spawn_agent (policy_violation).
    cap = fixture("codex_turn_request.json")
    req = parse_request(cap["body"], cap["headers"], wire="responses", defaults=RequestDefaults())
    text = (
        "Call `spawn_agent` and `wait_agent` directly, such as `to=functions.collaboration.spawn_agent`. "
        "Use functions.exec for code; clock.sleep waits; my_spawn_agent and `exec` stay."
    )
    out = alias_instruction_refs(text, req.tools)
    assert "`local__collaboration__spawn_agent`" in out and "`local__collaboration__wait_agent`" in out
    assert "to=local__collaboration__spawn_agent" in out and "local__functions__exec for code" in out
    assert "local__clock__sleep" in out and "my_spawn_agent" in out and "`exec`" in out


@pytest.mark.parametrize("wall_shift", [3900, -60], ids=["long-pause", "clock-rollback"])
def test_headerless_tool_result_survives_restart_within_tool_deadline(harness, wall_shift):
    from dot_bridge.http_server import WORKER_TOOL_DEADLINE_S

    factory = harness.config["worker_pool_factory"]

    def pool_with_gateway_deadline(*args, **kwargs):
        pool = factory(*args, **kwargs)
        pool.tool_deadline_s = WORKER_TOOL_DEADLINE_S
        return pool

    harness.stop()
    harness.config["worker_pool_factory"] = pool_with_gateway_deadline
    harness.start()
    asb = harness.asb
    codex_turn_script(asb)
    body = fixture("codex_turn_request.json")["body"].copy()
    body.pop("prompt_cache_key", None)
    call = completed(harness.post("/v1/responses", body))["output"][-1]
    harness.restart()
    original_clock = harness.server.bridge.clock
    harness.server.bridge.clock = lambda: original_clock() + wall_shift
    attach = asb.attach

    def resume(thread, **kwargs):
        yield from asb.script(thread, asb.added[0]["turn"], "")
        yield from attach(thread, **kwargs)

    asb.attach = resume
    reply = harness.post("/v1/responses", follow_up(body, call, "result"))
    assert len(asb.added) == 1 and asb.responses == [("r1", True, "result")]
    assert completed(reply)["output_text"] == "Done: CAPTURE-OK"


def test_completed_room_stream_uses_the_dispatch_model(tmp_path):
    h = Harness(tmp_path, force_plane="room", sse_keepalive_seconds=0)
    try:
        h.bundle.backend.list_dots.reset_mock()
        response = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hello", "stream": True})
        assert completed(response)["model"] == "dot:Dot"
        h.bundle.backend.list_dots.assert_not_called()
        assert sse_events(response.text)[0]["response"]["model"] == "dot:Dot"
    finally:
        h.stop()


@pytest.mark.parametrize("size", [12, 9000])
def test_completed_room_stream_writes_ready_events_together(tmp_path, monkeypatch, size):
    h = Harness(tmp_path, force_plane="room", sse_keepalive_seconds=0)
    reply = "x" * size
    h.bundle.delegates.delegate.return_value["text"] = reply
    handler = h.server.RequestHandlerClass
    send = handler._write_frame
    writes = []

    def counted(self, frame, *args, **kwargs):
        writes.append(bytes(frame))
        return send(self, frame, *args, **kwargs)

    monkeypatch.setattr(handler, "_write_frame", counted)
    try:
        response = h.post("/v1/responses", {"model": "gpt-6.3-astra", "input": "hello", "stream": True})
        assert completed(response)["output"][0]["content"][0]["text"] == reply
        if size < 8192:
            assert len(writes) == 3  # Two opening frames, then the complete short reply.
        assert all(frame.count(b"\n\nevent:") == 0 for frame in writes if len(frame) > 8192)
    finally:
        h.stop()
