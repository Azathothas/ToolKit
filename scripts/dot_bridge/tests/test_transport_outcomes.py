# SPDX-License-Identifier: 0BSD
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from dot_bridge import acp
from dot_bridge import http_server as http


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(acp, "DelegationManager", Mock())
    # The non-project case drives a subagent turn (Codex credits), so the adapter opts in.
    a = acp.AcpAdapter(Mock(), Mock(), ledger=Mock(), sessions=Mock(), allow_codex_credits=True)
    a._sessions = {sid: acp.AcpSession(sid, project_id="p") for sid in ("a", "b")}
    return a


def prompt(adapter, sid):
    return adapter.handle_message(
        {
            "id": 1,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": sid},
        }
    )


def cancel(adapter, sid):
    adapter.handle_message({"method": "session/cancel", "params": {"sessionId": sid}})


def test_idle_cancel_does_not_interrupt_shared_thread(adapter):
    ready = threading.Event()
    release = threading.Event()

    def run(project, text, *, on_thread_ready, cancel_event, **kwargs):
        on_thread_ready("shared")
        if text == "b":
            ready.set()
            assert release.wait(5)
            assert not cancel_event.is_set()
        return {"thread_id": "shared", "status": "completed"}

    adapter.project_sessions.run.side_effect = run
    assert prompt(adapter, "a")["result"]["stopReason"] == "end_turn"
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(prompt, adapter, "b")
        try:
            assert ready.wait(5)
            cancel(adapter, "a")
            adapter.asb.interrupt_turn.assert_not_called()
        finally:
            release.set()
        assert future.result()["result"]["stopReason"] == "end_turn"
    adapter.cancel_all_sessions()
    adapter.asb.interrupt_turn.assert_not_called()


def test_cancelled_callback_cannot_steal_thread(adapter):
    callbacks = {}

    def run(project, text, *, on_thread_ready, cancel_event, **kwargs):
        callbacks[text] = on_thread_ready
        if text == "a":
            cancel(adapter, "a")
            assert cancel_event.is_set()
            assert prompt(adapter, "b")["result"]["stopReason"] == "cancelled"
        else:
            on_thread_ready("shared")
            callbacks["a"]("shared")
            cancel(adapter, "b")
            assert cancel_event.is_set()
        return {"status": "cancelled"}

    adapter.project_sessions.run.side_effect = run
    assert prompt(adapter, "a")["result"]["stopReason"] == "cancelled"
    adapter.asb.interrupt_turn.assert_called_once_with("shared")


def test_active_cancel_interrupts_once(adapter):
    def run(*args, on_thread_ready, cancel_event, **kwargs):
        on_thread_ready("owned")
        cancel(adapter, "a")
        cancel(adapter, "a")
        assert cancel_event.is_set()
        return {"status": "cancelled"}

    adapter.project_sessions.run.side_effect = run
    assert prompt(adapter, "a")["result"]["stopReason"] == "cancelled"
    cancel(adapter, "a")
    adapter.asb.interrupt_turn.assert_called_once_with("owned")


@pytest.mark.parametrize("project", [True, False])
@pytest.mark.parametrize("status", ["failed", "timeout", "cancelled", None])
def test_acp_terminal_status(adapter, project, status):
    result = {"status": status, "text": "partial", "error": None}
    if project:
        adapter.project_sessions.run.return_value = result
    else:
        adapter._sessions["a"].project_id = None
        adapter._sessions["a"].mode = "subagent"
        adapter.asb.run_turn.return_value = Mock(**result)
    reply = prompt(adapter, "a")
    if status in ("timeout", "cancelled"):
        assert reply["result"]["stopReason"] == status
    else:
        assert "error" in reply and "result" not in reply


@pytest.mark.parametrize("route", ["chat_completions", "responses"])
@pytest.mark.parametrize("stream", [False, True])
# Worker-plane failures (the old "direct" source) are covered in test_provider_bridge.
@pytest.mark.parametrize("source", ["project", "room"])
@pytest.mark.parametrize("status,code", [("failed", 502), ("timeout", 504), ("cancelled", 499)])
def test_http_terminal_status(tmp_path, monkeypatch, route, stream, source, status, code):
    def server(address, handler):
        handler.server_port = address[1]
        return handler

    monkeypatch.setattr(http, "GatewayServer", server)
    dispatcher = Mock()
    dispatcher.profile_ctx.codex_home = tmp_path
    dispatcher.profile_ctx.name = "default"
    bundle = dispatcher._get_clients.return_value
    result = {"status": status, "text": "partial", "error": None, "usage": {}, "model": "m"}

    def run(*args, on_delta=None, **kwargs):
        if on_delta:
            on_delta("partial")
        return Mock(**result) if source == "direct" else result

    bundle.sessions.run.side_effect = run
    bundle.asb.run_turn.side_effect = run
    bundle.delegates.delegate.side_effect = run
    config = http.HttpGatewayConfig(allow_unauthenticated_loopback=True, sse_keepalive_seconds=0)
    handler = http.create_http_server(dispatcher, config)
    h = object.__new__(handler)
    h.server = Mock()
    h._artifact_account, h._stream_started, h._held_writer, h._limit = None, False, None, None
    h._started = time.monotonic()
    bundle.backend.auth.read.return_value.account_id = "transport-fixture"
    h.headers, h._req_id_cached, h._last_body_bytes = {}, None, 0
    body = {"messages": [{"role": "user", "content": "hello"}], "input": "hello", "stream": stream}
    if source == "project":
        body["project_id"] = "p"
    if source == "room":
        body["model"] = "dot:test"
    h._read_json_body = lambda: (True, body)
    h._start_sse = Mock()
    h._write_sse = Mock()
    h._send_json = Mock()
    getattr(h, "_handle_" + route)(http.TokenPrincipal("test", ""))
    if not stream:
        h._send_json.assert_called_once()
        actual, payload = h._send_json.call_args.args[:2]
        assert actual == code
        assert "error" in payload
        assert "partial" not in json.dumps(payload)
        return

    frames = [call.args[0] for call in h._write_sse.call_args_list]
    assert "[DONE]" not in frames
    events = [json.loads(frame) for frame in frames]
    assert "error" in (events[-1].get("response") or events[-1])
    assert all(event.get("type") != "response.completed" for event in events)
    assert all(choice.get("finish_reason") != "stop" for event in events for choice in event.get("choices", []))
    if route == "responses":
        assert events[-1]["type"] == "response.failed"
