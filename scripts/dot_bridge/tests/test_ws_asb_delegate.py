"""Tests for WebSocket push + fallback polling, Plane 2 ASB client, and DelegationManager.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import write_auth_json

from dot_bridge.asb import (
    ASB_METHOD_PREFIX,
    CLOUD_BUILTIN_TOOL_NAMES,
    DANGER_SANDBOX_MODE,
    DEFAULT_APPROVAL_POLICY,
    DEFAULT_SANDBOX_MODE,
    NEVER_APPROVAL_POLICY,
    RPC_METHODS,
    AsbClient,
    alias_dynamic_tools,
    alias_tool_name,
    unalias_tool_name,
)
from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient
from dot_bridge.delegate import DelegationManager
from dot_bridge.errors import AsbRpcError, BackendError, DelegationError, ValidationError
from dot_bridge.ws import DotsWsClient, TurnTiming, parse_ws_frame, parse_ws_frames, wait_for_dot_reply


class _FakeWsSocket:
    def __init__(self, frames: list[str]) -> None:
        self._frames = list(frames)
        self.sent: list[dict[str, Any]] = []

    def __enter__(self) -> _FakeWsSocket:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    def recv(self, timeout: float | None = None) -> str | None:
        if not self._frames:
            return None
        return self._frames.pop(0)


def test_ws_instant_wakeup_and_progress_callback(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.url.path == "/backend-api/celsius/ws/user":
            return httpx.Response(200, json={"websocket_url": "wss://ws.chatgpt.com/user"})
        if request.url.path == "/backend-api/messaging/rooms/room-1":
            return httpx.Response(
                200, json={"id": "room-1", "members": [{"account_user_id": "u-dot", "aeon_id": "a1"}]}
            )
        if request.url.path == "/backend-api/messaging/rooms/room-1/messages":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, json={"items": []})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "m-reply",
                            "created_at": "2026-01-01T00:00:02Z",
                            "role": "assistant",
                            "account_user_id": "u-dot",
                            "raw_messages": [{"author": {"role": "assistant"}, "content": {"text": "Done via push"}}],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    fake_sock = _FakeWsSocket(
        [
            json.dumps(
                [
                    {"id": 1, "reply": {"type": "connect"}},
                    {
                        "id": 2,
                        "reply": {
                            "type": "subscribe",
                            "topic_id": "calpico-chatgpt-messaging",
                            "recovered": True,
                            "last_offset": "off-10",
                            "catchups": [],
                        },
                    },
                ]
            ),
            json.dumps(
                [
                    {
                        "type": "message",
                        "topic_id": "calpico-chatgpt-messaging",
                        "offset": "off-11",
                        "payload": {
                            "type": "calpico-is-responding-heartbeat",
                            "room_id": "room-1",
                            "text": "Thinking...",
                        },
                    },
                    {
                        "type": "message",
                        "topic_id": "calpico-chatgpt-messaging",
                        "offset": "off-12",
                        "payload": {"type": "calpico-message-add", "room_id": "room-1"},
                    },
                ]
            ),
        ]
    )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(
        AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=client
    )
    ws_client = DotsWsClient(backend, ws_connector=lambda *a, **kw: fake_sock, activate_room_live=False)

    progress_msgs: list[str] = []
    replies = wait_for_dot_reply(
        backend,
        dot={"id": "dot-1", "display_name": "Intern"},
        room_id="room-1",
        after="m-sent",
        wait_seconds=10.0,
        ws_client=ws_client,
        on_progress=lambda msg, _meta: progress_msgs.append(msg),
    )
    assert len(replies) == 1
    assert replies[0]["text"] == "Done via push"
    assert any("Thinking" in m for m in progress_msgs)
    # The subscribe batch, then unsubscribe when the waiter closes the stream itself.
    assert len(fake_sock.sent) == 2
    assert {c["command"]["type"] for c in fake_sock.sent[1]} == {"unsubscribe"}
    batch = fake_sock.sent[0]
    assert isinstance(batch, list) and len(batch) == 3
    assert batch[0]["command"]["type"] == "connect"
    assert batch[1]["command"]["type"] == "subscribe"
    assert batch[1]["command"]["topic_id"] == "calpico-chatgpt-messaging"
    assert batch[2]["command"]["topic_id"] == "calpico-room-live:room-1"
    client.close()


def test_ws_failure_falls_back_to_polling(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/backend-api/celsius/ws/user":
            return httpx.Response(503, text="ws down")
        if request.url.path == "/backend-api/messaging/rooms/room-1":
            return httpx.Response(
                200, json={"id": "room-1", "members": [{"account_user_id": "u-dot", "aeon_id": "a1"}]}
            )
        if request.url.path == "/backend-api/messaging/rooms/room-1/messages":
            calls += 1
            if calls < 2:
                return httpx.Response(200, json={"items": []})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "m-poll",
                            "created_at": "2026-01-01T00:00:03Z",
                            "role": "assistant",
                            "content": {"text": "From poll"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(
        AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=client, max_retries=0
    )
    replies = wait_for_dot_reply(
        backend,
        dot={"id": "dot-1", "display_name": "Intern"},
        room_id="room-1",
        after="m-sent",
        wait_seconds=5.0,
        initial_poll_interval=0.2,
        sleep_fn=lambda _s: None,
    )
    assert len(replies) == 1
    assert replies[0]["text"] == "From poll"
    client.close()


def test_parse_ws_frame_handles_room_live_topic_and_surfaces_celsius_errors() -> None:
    ev = parse_ws_frame(
        json.dumps(
            [
                {
                    "type": "message",
                    "topic_id": "calpico-room-live:room-9",
                    "payload": {"type": "calpico-room-live-state", "turn_status": "running"},
                }
            ]
        )
    )
    assert ev is not None
    assert ev.room_id == "room-9"
    assert ev.event_type == "calpico-room-live-state"

    with pytest.raises(BackendError, match="invalid_command_batch"):
        parse_ws_frames(json.dumps([{"id": 0, "type": "error", "error": "invalid_command_batch"}]))


def test_asb_builtin_tool_aliasing_covers_aeon_child_and_dot_worker_names() -> None:
    assert len(CLOUD_BUILTIN_TOOL_NAMES) == 34
    assert {"list_agent_models", "request_plugin_install", "web__run"} <= CLOUD_BUILTIN_TOOL_NAMES
    for name in CLOUD_BUILTIN_TOOL_NAMES:
        aliased = alias_tool_name(name)
        assert aliased == f"local__{name}"
        assert unalias_tool_name(aliased) == name
    assert alias_tool_name("custom_tool") == "custom_tool"
    assert unalias_tool_name("local__custom_tool") == "local__custom_tool"
    specs = alias_dynamic_tools([{"name": "exec_command", "description": "run"}, {"name": "my_tool"}])
    assert [s["name"] for s in specs] == ["local__exec_command", "my_tool"]


def test_asb_enforces_safe_sandbox_defaults_and_runs_dynamic_tool_turn(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home, account_id="acct-asb", is_fedramp=True)
    recorded: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-OpenAI-Fedramp") == "true"
        assert request.headers.get("X-OpenAI-Product-Sku") == "codex"
        payload = json.loads(request.content.decode())
        method = payload["method"]
        recorded.append(payload)

        if method == RPC_METHODS["PREWARM"]:
            assert payload["request"]["ephemeral"] is True
            assert payload["request"]["threadSource"] == "aeon_child"
            assert payload["request"]["sandbox"] == DEFAULT_SANDBOX_MODE
            assert payload["request"]["approvalPolicy"] == {"string": DEFAULT_APPROVAL_POLICY}
            assert payload["request"]["dynamicTools"]["values"][0]["name"] == "local__shell"
            return httpx.Response(200, json={"thread": {"id": "thr-aeon-1"}})
        if method == RPC_METHODS["ADD_USER_MESSAGE"]:
            assert payload["request"]["input"] == {"values": [{"text": {"text": "Run echo hi"}}]}
            assert payload["request"]["clientUserMessageId"]
            return httpx.Response(200, json={"turn": {"id": "turn-1"}})
        if method == RPC_METHODS["ATTACH"]:
            ndjson = "\n".join(
                [
                    json.dumps(
                        {"result": {"notification": {"itemAgentMessageDelta": {"params": {"delta": "Checking... "}}}}}
                    ),
                    json.dumps(
                        {
                            "result": {
                                "serverRequest": {
                                    "itemToolCall": {
                                        "id": {"string": "srv-req-1"},
                                        "params": {"tool": "local__shell", "arguments": '{"cmd":"echo hi"}'},
                                    }
                                }
                            }
                        }
                    ),
                    json.dumps({"result": {"notification": {"itemAgentMessageDelta": {"params": {"delta": "Done!"}}}}}),
                    json.dumps(
                        {
                            "result": {
                                "notification": {
                                    "threadTokenUsageUpdated": {
                                        "params": {"tokenUsage": {"last": {"inputTokens": 30, "outputTokens": 12}}}
                                    }
                                }
                            }
                        }
                    ),
                    json.dumps(
                        {
                            "result": {
                                "notification": {
                                    "turnCompleted": {
                                        "params": {"turn": {"id": "turn-1", "status": "TURN_STATUS_COMPLETED"}}
                                    }
                                }
                            }
                        }
                    ),
                ]
            )
            return httpx.Response(200, content=ndjson.encode("utf-8"), headers={"Content-Type": "application/x-ndjson"})
        if method == RPC_METHODS["RESPOND_SERVER_REQUEST"]:
            assert payload["request"]["requestId"] == "srv-req-1"
            resp_obj = payload["request"]["result"]["dynamicToolCallResponse"]
            assert resp_obj["success"] is True
            assert resp_obj["contentItems"] == {"values": [{"inputText": {"text": "hi"}}]}
            return httpx.Response(200, json={})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    asb = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=client)

    # Dangerous sandbox / approval refused without explicit opt-in.
    with pytest.raises(ValidationError, match="SANDBOX_MODE_DANGER_FULL_ACCESS"):
        asb.prewarm(sandbox_mode=DANGER_SANDBOX_MODE)
    with pytest.raises(ValidationError, match="ASK_FOR_APPROVAL_STRING_NEVER"):
        asb.prewarm(approval_policy=NEVER_APPROVAL_POLICY)

    invoked_tools: list[tuple[str, dict[str, Any]]] = []

    def local_tool(name: str, args: dict[str, Any]) -> str:
        invoked_tools.append((name, args))
        return "hi"

    deltas: list[str] = []
    result = asb.run_turn(
        "Run echo hi",
        dynamic_tools=[{"name": "shell", "description": "local shell"}],
        tool_handler=local_tool,
        on_delta=deltas.append,
    )
    assert result.thread_id == "thr-aeon-1"
    assert result.text == "Checking... Done!"
    assert result.status == "completed"
    assert result.usage["total_tokens"] == 42
    assert invoked_tools == [("shell", {"cmd": "echo hi"})]
    assert deltas == ["Checking... ", "Done!"]
    client.close()


def test_asb_unwraps_embedded_json_rpc_error(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)

    def handler(_request: httpx.Request) -> httpx.Response:
        inner = json.dumps({"error": {"code": "quota_exceeded", "message": "Monthly cap reached"}})
        return httpx.Response(400, json={"error": {"code": "INVALID_ARGUMENT", "message": inner}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    asb = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=client)
    with pytest.raises(AsbRpcError, match="Monthly cap reached") as exc_info:
        asb.list_models()
    assert exc_info.value.status_code == 400
    client.close()


def test_delegation_guardrails_depth_cycle_max_active_and_room_serialization(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    room_concurrency = 0
    max_observed_concurrency = 0
    room_lock_check = threading.Lock()
    sent_counter = 0

    def backend_handler(request: httpx.Request) -> httpx.Response:
        nonlocal room_concurrency, max_observed_concurrency, sent_counter
        if request.url.path == "/backend-api/tbo":
            return httpx.Response(
                200,
                json={"items": [{"id": "d1", "display_name": "Intern", "is_primary": True, "messaging_room_id": "r1"}]},
            )
        if request.url.path == "/backend-api/messaging/rooms/r1":
            return httpx.Response(200, json={"id": "r1", "members": [{"account_user_id": "u-dot", "aeon_id": "a1"}]})
        if request.url.path == "/backend-api/messaging/rooms/r1/messages" and request.method == "POST":
            with room_lock_check:
                room_concurrency += 1
                max_observed_concurrency = max(max_observed_concurrency, room_concurrency)
                sent_counter += 1
                cid = sent_counter
            time.sleep(0.12)
            with room_lock_check:
                room_concurrency -= 1
            return httpx.Response(200, json={"id": f"m-{cid}", "created_at": "2026-01-01T00:00:00Z"})
        if request.url.path == "/backend-api/messaging/rooms/r1/messages" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "m-ans",
                            "created_at": "2026-01-01T00:00:01Z",
                            "role": "assistant",
                            "content": {"text": "Room reply"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    def asb_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        m = payload["method"]
        assert m.startswith(ASB_METHOD_PREFIX)
        if m == RPC_METHODS["PREWARM"]:
            return httpx.Response(200, json={"thread": {"id": "thr-sub"}})
        if m == RPC_METHODS["ADD_USER_MESSAGE"]:
            return httpx.Response(200, json={"turn": {"id": "t1"}})
        if m == RPC_METHODS["ATTACH"]:
            time.sleep(0.15)
            body = (
                json.dumps(
                    {"result": {"notification": {"itemAgentMessageDelta": {"params": {"delta": "Subagent ok"}}}}}
                )
                + "\n"
                + json.dumps(
                    {
                        "result": {
                            "notification": {"turnCompleted": {"params": {"turn": {"status": "TURN_STATUS_COMPLETED"}}}}
                        }
                    }
                )
            )
            return httpx.Response(200, content=body.encode())
        if m == RPC_METHODS["INTERRUPT_TURN"]:
            return httpx.Response(200, json={})
        return httpx.Response(404)

    b_client = httpx.Client(transport=httpx.MockTransport(backend_handler))
    a_client = httpx.Client(transport=httpx.MockTransport(asb_handler))
    backend = DotsBackendClient(
        AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=b_client
    )
    asb = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=a_client)
    # Room turns now wait for completion; this fake has no live state, so a short quiet period ends them.
    mgr = DelegationManager(
        backend,
        asb,
        max_depth=1,
        max_active=2,
        room_timing=TurnTiming(quiet_seconds=0.2, initial_poll_interval=0.05),
        allow_codex_credits=True,
    )

    # Depth guardrail.
    with pytest.raises(DelegationError, match="depth limit"):
        mgr.delegate("nested", depth=1)

    # Self-delegation cycle guardrail in room mode.
    with pytest.raises(DelegationError, match="Self-delegation"):
        mgr.delegate("loop", mode="room", dot="Intern", source_dot="intern")

    # Max active guardrails + async status/cancel.
    d1 = mgr.delegate("task 1", mode="subagent", wait=False)
    d2 = mgr.delegate("task 2", mode="subagent", wait=False)
    with pytest.raises(DelegationError, match="Active delegation limit"):
        mgr.delegate("task 3", mode="subagent", wait=False)

    res1 = mgr.status(d1["id"], wait=True, timeout=5.0)
    res2 = mgr.status(d2["id"], wait=True, timeout=5.0)
    assert res1["status"] == "completed"
    assert res1["text"] == "Subagent ok"
    assert res2["status"] == "completed"

    # Room serialization lock ensures two concurrent room delegations do not overlap on the same room.
    r_results: list[dict[str, Any]] = []
    t_a = threading.Thread(target=lambda: r_results.append(mgr.delegate("r1", mode="room", dot="Intern", wait=True)))
    t_b = threading.Thread(target=lambda: r_results.append(mgr.delegate("r2", mode="room", dot="Intern", wait=True)))
    t_a.start()
    t_b.start()
    t_a.join(timeout=5.0)
    t_b.join(timeout=5.0)
    assert len(r_results) == 2
    assert all(r["status"] == "completed" for r in r_results)
    assert max_observed_concurrency == 1

    b_client.close()
    a_client.close()
