# SPDX-License-Identifier: 0BSD
import json
from unittest.mock import Mock

import pytest
from provider_harness import fixture, sse_events
from test_mcp_remote import call, initialize, rpc
from test_mcp_remote import remote as remote
from test_provider_bridge import EXEC_INPUT, codex_turn_script, completed, follow_up
from test_provider_bridge import harness as harness
from test_worker_plane import done, notif, tool_req

from dot_bridge import acceptance, http_server
from dot_bridge.provider_bridge import RequestDefaults, parse_request, room_idempotency_key


def test_room_retries_scoped():
    def key(principal="one", **kwargs):
        body = {"input": "same", "prompt_cache_key": "conv", **kwargs}
        req = parse_request(body, {"Idempotency-Key": "retry"}, wire="responses", defaults=RequestDefaults())
        return room_idempotency_key(req, principal)

    assert key() == key()
    assert (
        len(
            {
                key(),
                key("two"),
                key(instructions="x"),
                key(tools=[{"type": "function", "name": "f"}]),
                key(previous_response_id="a"),
                key(previous_response_id="b"),
            }
        )
        == 6
    )


def test_explicit_session_required_if_present(remote, monkeypatch):
    client, dispatcher, _ = remote
    sid = initialize(client, "editor")
    dispatch = Mock(wraps=dispatcher.handle_message)
    monkeypatch.setattr(dispatcher, "handle_message", dispatch)
    for headers in ({"Mcp-Session-Id": "expired"}, {"Mcp-Session-Id": sid, "Authorization": "Bearer another-token"}):
        assert client.post("/mcp", headers=headers, json=rpc("tools/list")).status_code == 404
    dispatch.assert_not_called()
    assert client.post("/mcp", json=rpc("tools/list")).status_code == 200


def test_session_eviction_protects_worker(remote, monkeypatch):
    client, dispatcher, _ = remote
    monkeypatch.setattr(http_server, "_MCP_SESSION_LIMIT", 2)
    owner = initialize(client, "editor")
    client.headers["Mcp-Session-Id"] = owner
    call(client, "spawn", name="editor", prompt="hi")
    assert call(client, "wait", names=["editor"], timeout=5)["ready"]
    client.headers.pop("Mcp-Session-Id")
    idle = initialize(client, "idle")
    client.headers["Mcp-Session-Id"] = idle
    call(client, "list")
    client.headers.pop("Mcp-Session-Id")
    initialize(client, "third")
    assert client.post("/mcp", headers={"Mcp-Session-Id": idle}, json=rpc("tools/list")).status_code == 404
    client.headers["Mcp-Session-Id"] = owner
    assert call(client, "result", name="editor")["status"] == "completed"
    assert len(dispatcher._http_teams) == 1
    assert call(client, "close", name="editor")["status"] == "closed"


def test_diagnostics_no_team(remote):
    client, dispatcher, _ = remote
    for _ in range(3):
        client.headers.pop("Mcp-Session-Id", None)
        client.headers["Mcp-Session-Id"] = initialize(client, "probe")
        assert call(client, "capabilities")["defaults"]
    assert not dispatcher._http_teams


@pytest.mark.parametrize("chat", [False, True])
def test_invalid_collections_are_400_before_dispatch(harness, chat):
    path = "/v1/chat/completions" if chat else "/v1/responses"
    base = {"messages": [{"role": "user", "content": "hello"}]} if chat else {"input": "hello"}
    for bad in (True, 42, {}, False, 0):
        for fields in (
            {"tools": bad},
            {"tools": [{"type": "function", "function": bad}]},
            {"tool_choice": {"function": bad}},
        ):
            reply = harness.post(path, dict(base, model="gpt-6.3-astra", **fields))
            assert reply.status_code == 400
        if chat:
            assert harness.post(path, {"messages": [{"role": "assistant", "tool_calls": bad}]}).status_code == 400
        else:
            assert harness.post(path, dict(base, tools=[{"type": "namespace", "tools": bad}])).status_code == 400
    assert not harness.asb.added and not harness.asb.forks


def test_tool_pause_usage_model_and_arguments(harness):
    codex_turn_script(harness.asb)
    cap = fixture("codex_turn_request.json")
    path = "/v1/responses"
    first = completed(harness.post(path, cap["body"], cap["headers"]))
    assert first["usage"] is None
    assert harness.log(1)[0]["usage_pending"] is True
    call_item = first["output"][-1]
    assert call_item["input"] == EXEC_INPUT
    assert "sandbox_permissions" not in call_item["input"]
    body = follow_up(cap["body"], call_item, "OK")
    conflict = harness.post(path, dict(body, model="gpt-6.2-sol"), cap["headers"])
    assert conflict.status_code == 409 and "conversation_conflict" in conflict.text
    assert not harness.asb.responses
    final = completed(harness.post(path, dict(body, model=first["model"] + "@high"), cap["headers"]))
    assert final["usage"]["input_tokens"] == 900


@pytest.mark.parametrize("chat", [True, False])
def test_unicode_stream_and_tool_model(harness, chat):
    value = "before\u2028mid\u2029end\u0085"

    def script(thread, turn, text):
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=value, itemId="m1"),
            tool_req(thread, turn, "r1", "test", {"text": value}),
        ]

    harness.asb.script = script
    harness.asb.on_tool = lambda thread, turn, *args: [done(thread, turn)]
    fn = {"name": "test", "parameters": {"type": "object"}}
    body = {"model": "gpt-6.2-sol", "stream": True, "stream_options": {"include_usage": True}}
    if chat:
        path = "/v1/chat/completions"
        body.update(messages=[{"role": "user", "content": "hi"}], tools=[{"type": "function", "function": fn}])
    else:
        path = "/v1/responses"
        body.update(input="hi", tools=[{"type": "function", **fn}])
    events = sse_events(harness.post(path, body).text)
    if chat:
        deltas = [e["choices"][0]["delta"] for e in events if e["choices"]]
        assert any(d.get("content") == value for d in deltas)
        calls = [c for d in deltas for c in d.get("tool_calls", [])]
        assert json.loads("".join(c["function"].get("arguments", "") for c in calls)) == {"text": value}
        assert events[-1]["usage"] is None
        body["messages"] += [
            {"role": "assistant", "content": value, "tool_calls": calls},
            {"role": "tool", "tool_call_id": calls[0]["id"], "content": "ok"},
        ]
        assert harness.post(path, dict(body, model="gpt-6.3-astra")).status_code == 409
        assert not harness.asb.responses
        assert harness.post(path, dict(body, model="gpt-6.2-sol@high")).status_code == 200
        assert harness.asb.responses
    else:
        response = events[-1]["response"]
        assert response["output_text"] == value
        assert json.loads(response["output"][-1]["arguments"]) == {"text": value}


def test_tool_pauses_only_report_fresh_counters(harness):
    def script(thread, turn, text):
        return [
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={"last": {"inputTokens": 456, "outputTokens": 5}},
            ),
            tool_req(thread, turn, "r1", "exec", {"input": EXEC_INPUT}, ns="local__functions"),
        ]

    harness.asb.script = script
    harness.asb.on_tool = lambda thread, turn, *args: [
        tool_req(thread, turn, "r2", "exec", {"input": EXEC_INPUT}, ns="local__functions")
    ]
    cap = fixture("codex_turn_request.json")
    first = completed(harness.post("/v1/responses", cap["body"], cap["headers"]))
    assert first["usage"]["input_tokens"] == 456
    next_body = follow_up(cap["body"], first["output"][-1], "ok")
    second = completed(harness.post("/v1/responses", next_body, cap["headers"]))
    assert second["usage"] is None


def test_model_reroute_rejected(harness, monkeypatch):
    def script(thread, turn, text):
        return [
            notif("modelRerouted", threadId=thread, turnId=turn, fromModel="gpt-6.2-sol", toModel="other"),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="yes", itemId="m1"),
            done(thread, turn),
        ]

    harness.asb.script = script
    assert harness.post("/v1/responses", {"input": "hi", "model": "gpt-6.2-sol"}).status_code == 200
    row = harness.log(1)[-1]
    assert row["model_evidence"] == "modelRerouted" and row["effective_model"] == "other"
    row.update(tool_calls=1, effort="high", confirmed_effort="high")
    monkeypatch.setattr(acceptance, "access_entries", lambda *_: [row])
    assert not acceptance.confirm_in_log(harness.home, 0, "gpt-6.2-sol", "high", want_tool_call=True)[0]
    row["effective_model"] = row["requested_model"]
    assert acceptance.confirm_in_log(harness.home, 0, "gpt-6.2-sol", "high", want_tool_call=True)[0]
