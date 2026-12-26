# SPDX-License-Identifier: 0BSD
import threading
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import Harness, sse_events
from test_worker_plane import notif

from dot_bridge import provider_bridge as pb
from dot_bridge.agent_spec import worker_tool
from dot_bridge.cloud_env import NONE, EnvironmentSpec
from dot_bridge.errors import BridgeError
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.log_review import gateway_summary
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile
from dot_bridge.worker_plane import WorkerUnavailable


@pytest.fixture
def h(tmp_path):
    server = Harness(tmp_path, allow_codex_credits=True, fallback_plane="room", expose_cloud_models=True)
    try:
        yield server
    finally:
        server.stop()


def test_mapped_agents(two_profiles_env):
    from test_fix_f import codex_bundle

    alpha = resolve_profile(codex_home=two_profiles_env["alpha"], config_path=two_profiles_env["config"])
    factory = Mock(side_effect=lambda ctx: codex_bundle())
    disp = McpDispatcher(alpha, tool_set="workers", client_factory=factory, allow_codex_credits=True)
    config = HttpGatewayConfig(port=0, principals=parse_token_specs(["alpha=token1", "beta=token2"]))
    server = create_http_server(disp, config)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:

            def call(token, action, **args):
                msg = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": worker_tool(action), "arguments": args},
                }
                response = client.post("/mcp", json=msg, headers={"Authorization": "Bearer " + token})
                assert response.status_code == 200
                return response.json()["result"]["structuredContent"]

            call("token2", "spawn", name="job", prompt="hi", backend="codex")
            assert factory.call_args.args[0].codex_home == two_profiles_env["beta"]
            assert call("token1", "list")["agents"] == []
            assert call("token1", "result", name="job")["code"] == "unknown_id"
            # Another principal's worker is unknown here: close refuses it like result does.
            assert call("token1", "close", name="job")["code"] == "unknown_id"
            assert call("token2", "wait", names=["job"], timeout=2)["ready"]
            assert call("token2", "result", name="job")["status"] == "completed"
            assert call("token2", "close", name="job")["status"] == "closed"
    finally:
        server.shutdown()
        server.server_close()
        disp.close()


def body(chat):
    data = {"messages": [{"role": "user", "content": "hi"}]} if chat else {"input": "hi"}
    return dict(data, model="gpt-6.3-astra")


@pytest.mark.parametrize("chat", [True, False])
def test_managed_never_room(h, chat, monkeypatch):
    data = body(chat)
    data["model"] += "@cloud"
    func = {"name": "client_only", "parameters": {"type": "object"}}
    data["tools"] = [{"type": "function", "function": func} if chat else {"type": "function", **func}]
    path = "/v1/chat/completions" if chat else "/v1/responses"
    refused = Mock(side_effect=WorkerUnavailable("blocked", []))
    monkeypatch.setattr(h.server.state.bridge, "open", refused)
    assert h.post(path, data).status_code == 503
    assert h.post(path, dict(data, project_id="p")).status_code == 400
    assert refused.call_count == 1
    h.bundle.sessions.run.assert_not_called()
    h.bundle.delegates.delegate.assert_not_called()


@pytest.mark.parametrize("chat", [True, False])
@pytest.mark.parametrize("reason", ["preflight_quota", "usage_limit_exceeded"])
def test_project_actual_route(h, chat, reason):
    h.bundle.sessions.run.return_value = dict(
        status="completed",
        plane="room",
        dot="Atlas",
        text="ok",
        failover_used={"from": "subagent:" + reason, "to": "room"},
    )
    for stream in (False, True):
        res = h.post(
            "/v1/chat/completions" if chat else "/v1/responses",
            dict(body(chat), project_id="p", stream=stream),
            {"x-dot-bridge-plane": "subagent"},
        )
        assert res.headers["x-dot-bridge-billing"] == "dot"
        assert res.headers["x-dot-bridge-fallback-from"] == "subagent"
        assert res.headers["x-dot-bridge-fallback-reason"] == reason
        data = sse_events(res.text)[0] if stream else res.json()
        assert data.get("response", data)["model"] == "dot:Atlas"
    for row in h.log(2):
        assert row["plane"] == "room" and row["billing"] == "dot" and row["model"] == "dot:Atlas"
        assert row["fallback_reason"] == reason


@pytest.mark.parametrize("chat", [True, False])
def test_failure_log(h, chat):
    h.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="partial"),
        notif(
            "turnCompleted",
            threadId=thread,
            turn={"id": turn, "status": "TURN_STATUS_FAILED", "error": {"message": "failed"}},
        ),
    ]
    for count, stream in enumerate((False, True), 1):
        res = h.post("/v1/chat/completions" if chat else "/v1/responses", dict(body(chat), stream=stream))
        row = h.log(count)[-1]
        assert row["status"] == res.status_code == (200 if stream else 502)
        assert row["outcome"] == "failed" and row["error_code"]


@pytest.mark.parametrize("plane", ["worker", "subagent"])
def test_no_store(h, plane):
    target = "/v1/responses"
    headers = {"x-dot-bridge-plane": plane}
    response = h.post(target, dict(body(False), store=False), headers)
    assert response.status_code == 200
    rid = response.json()["id"]
    for extra in ({}, {"thread-id": "other"}):
        assert h.post(target, dict(body(False), previous_response_id=rid), headers | extra).status_code == 400
    assert len(h.asb.added) == 1


def test_window_replacement(h):
    first = h.post("/v1/responses", dict(body(False), context_window=128000))
    second = h.post("/v1/responses", dict(body(False), context_window=192000, previous_response_id=first.json()["id"]))
    assert second.status_code == 409 and "full conversation" in second.text
    assert len(h.asb.added) == 1


@pytest.mark.parametrize(
    ("origin", "plane", "environment"),
    [("prewarm", "worker", NONE), ("fork", "subagent", NONE), ("fork", "worker", EnvironmentSpec("managed"))],
)
@pytest.mark.parametrize("output", [False, True])
def test_paused_binding(h, origin, plane, environment, output):
    handle = Mock(status="waiting")
    handle.session.origin = origin
    handle.session.environment = NONE
    binding = pb.Binding(
        "key", "header", "scope", handle=handle, prefix=["hash"], calls={"call": "id"}, last_response_id="resp"
    )
    req = pb.parse_request(
        dict(body(False), previous_response_id="resp"), {}, wire="responses", defaults=h.server.state.defaults
    )
    req.items = [{"type": "function_call_output", "call_id": "call", "output": "ok"}] if output else []
    with pytest.raises(BridgeError) as err:
        h.server.state.bridge._admit(
            Mock(), binding, req, "previous_response", [], plane=plane, environment=environment
        )
    assert err.value.code == "conversation_conflict"
    assert not handle.method_calls


def test_scoped_holds(h):
    state = h.server.state
    other = h.tmp / "other"
    state.note_generation({"error_code": "dot_worker_limit"}, home=h.home)
    assert state.dot_limited(h.home) and not state.dot_limited(other)
    success = dict(path="/v1/responses", status=200, billing="dot", plane="worker", outcome="completed")
    for row in (
        dict(success, billing="none", route="local"),
        dict(success, outcome="failed"),
        dict(success, error_code="failed"),
    ):
        state.note_generation(row, home=h.home)
        assert state.dot_limited(h.home)
    state.note_generation(success, home=other)
    assert state.dot_limited(h.home)
    state.note_generation(success, home=h.home)
    assert not state.dot_limited(h.home)


def test_timestamp_relay(h):
    h.log_path.write_text('{"status":502}\n')
    h.server.state.emit_access_log({"status": 502, "path": "/backend-api/wham/usage"})
    summary = gateway_summary(h.log_path, 1)
    assert summary["status"] == {"502": 1} and summary["undated_excluded"] == 1
