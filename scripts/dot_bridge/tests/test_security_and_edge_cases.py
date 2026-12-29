"""Comprehensive regression tests closing every finding from security & deep reviews.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json
from filelock import FileLock
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from dot_bridge.acp import AcpAdapter
from dot_bridge.asb import RPC_METHODS, AsbClient
from dot_bridge.auth import AuthManager, load_auth_file
from dot_bridge.backend import DotsBackendClient
from dot_bridge.cli import main as cli_main
from dot_bridge.delegate import DelegationManager
from dot_bridge.errors import AsbRpcError, AuthError, DelegationError, ValidationError, redact_text
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, load_token_file, parse_token_specs
from dot_bridge.install_mcp import install_launchers, install_mcp_for_targets
from dot_bridge.mcp_stdio import McpDispatcher, _ProfileClients
from dot_bridge.profiles import discover_profiles, resolve_profile
from dot_bridge.watch import extract_routable_text, route_message_to_codex_thread, watch_events
from dot_bridge.ws import DotsWsClient, PushEvent, validate_ws_url, wait_for_dot_reply


def test_auth_codex_app_server_can_acquire_auth_lock_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves Strategy 1 does not hold $CODEX_HOME/auth.lock while spawning codex app-server."""
    home = tmp_path / "codex_lock_test"
    write_auth_json(home, account_id="acct-lock", exp=int(time.time() - 100))

    child_acquired_auth_lock = False

    def fake_rpc(argv: list[str], **kwargs: Any) -> dict[Any, Any]:
        nonlocal child_acquired_auth_lock
        # Acquire $CODEX_HOME/auth.lock non-blocking just like real codex.exe does!
        with FileLock(str(home / "auth.lock"), timeout=0):
            child_acquired_auth_lock = True
            write_auth_json(home, account_id="acct-lock", exp=int(time.time() + 3600))
        return {1: {"id": 1, "result": {}}, 2: {"id": 2, "result": {"account": {"type": "chatgpt"}}}}

    monkeypatch.setattr("dot_bridge.auth.run_app_server_rpc", fake_rpc)
    mgr = AuthManager(home, codex_bin="fake-codex", allow_direct_refresh=False)
    refreshed = mgr.read(refresh_if_expired=True)
    assert child_acquired_auth_lock is True
    assert not refreshed.claims.is_expired()


def test_auth_401_with_future_exp_rejects_unrotated_token_and_gates_direct_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "codex_401"
    write_auth_json(home, account_id="acct-401", exp=int(time.time() + 3600))
    initial = load_auth_file(home)

    # Case 1: codex app-server answers without rotating access_token -> must NOT return stale token.
    monkeypatch.setattr(
        "dot_bridge.auth.run_app_server_rpc",
        lambda argv, **kw: {1: {"id": 1, "result": {}}, 2: {"id": 2, "result": {"account": {"type": "chatgpt"}}}},
    )
    mgr = AuthManager(home, codex_bin="fake-codex", allow_direct_refresh=False)
    with pytest.raises(AuthError, match="did not rotate"):
        mgr.refresh(previous_access_token=initial.access_token)

    # Case 2: codex absent from PATH + allow_direct_refresh=False -> refuses direct OAuth refresh.
    mgr_no_codex = AuthManager(home, codex_bin="", allow_direct_refresh=False)
    with pytest.raises(AuthError, match="allow-direct-refresh"):
        mgr_no_codex.refresh(previous_access_token=initial.access_token)

    # Case 3: repr(AuthCredentials) never exposes raw access_token or refresh_token.
    r = repr(initial)
    assert initial.access_token not in r
    assert (initial.refresh_token or "") not in r
    assert "session=abc" not in redact_text("Cookie: session=abc; Set-Cookie: sid=xyz")


def test_explicit_missing_config_raises_validation_error(tmp_path: Path) -> None:
    missing_cfg = tmp_path / "missing_cg_profiles.json"
    with pytest.raises(ValidationError, match="does not exist"):
        discover_profiles(missing_cfg, require_config_exists=True)
    with pytest.raises(ValidationError, match="does not exist"):
        resolve_profile(config_path=missing_cfg)


def test_backend_401_does_not_consume_retries_upload_retries_full_bytes_and_pagination_handles_filtered_items(
    tmp_path: Path,
) -> None:
    home = tmp_path / "codex"
    write_auth_json(home, account_id="acct-b", exp=int(time.time() + 3600))
    rotated_jwt = make_test_jwt(account_id="acct-b", exp=int(time.time() + 7200))

    get_headers_seen: list[dict[str, str]] = []
    tbo_calls = 0
    upload_complete_sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tbo_calls
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": rotated_jwt})
        if request.url.path == "/backend-api/tbo":
            get_headers_seen.append(dict(request.headers))
            tbo_calls += 1
            if tbo_calls == 1:
                return httpx.Response(401, text="revoked")
            return httpx.Response(
                200,
                json={"items": [{"id": "d1", "display_name": "Intern", "is_primary": True, "messaging_room_id": "r1"}]},
            )
        if request.url.path == "/backend-api/messaging/rooms/r1/files/uploads":
            return httpx.Response(200, json={"upload_id": "u1"})
        if request.url.path == "/backend-api/messaging/rooms/r1/files/uploads/u1/complete":
            upload_complete_sizes.append(len(request.content))
            if len(upload_complete_sizes) == 1:
                return httpx.Response(503, text="try again")
            return httpx.Response(200, json={"file_id": "f1"})
        if request.url.path == "/backend-api/messaging/rooms/r1/messages":
            after = request.url.params.get("after")
            if after == "m0":
                # Full page of 2 items where 1 is filtered (message_error) + explicit next_cursor!
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"id": "m1", "role": "system", "content": {"type": "message_error"}},
                            {"id": "m2", "role": "user", "content": {"text": "keep"}},
                        ],
                        "next_cursor": "cur-2",
                    },
                )
            if after == "cur-2":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "m3",
                                "role": "assistant",
                                "raw_messages": [
                                    {"author": {"role": "assistant"}, "content": {"text": "Found page 2"}}
                                ],
                            },
                        ],
                    },
                )
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    auth = AuthManager(
        home,
        codex_bin="",
        allow_direct_refresh=True,
        oauth_url="https://auth.example.com/oauth/token",
        http_client=http_client,
    )
    # max_retries=0 still allows the single 401 refresh + retry!
    backend_zero = DotsBackendClient(
        auth, base_url="https://chatgpt.example.com/backend-api", max_retries=0, http_client=http_client
    )
    dots = backend_zero.list_dots()
    assert len(dots) == 1
    assert tbo_calls == 2
    assert "content-type" not in {k.lower() for k in get_headers_seen[0]}

    # Upload retry sends identical non-zero payload both times!
    backend_retry = DotsBackendClient(
        auth,
        base_url="https://chatgpt.example.com/backend-api",
        max_retries=2,
        http_client=http_client,
        sleep_fn=lambda _s: None,
    )
    sample = tmp_path / "doc.txt"
    sample.write_text("hello retry world", encoding="utf-8")
    up = backend_retry.upload_file(sample, allowed_root=tmp_path, deny_sensitive=True)
    assert up["file_id"] == "f1"
    assert len(upload_complete_sizes) == 2
    assert upload_complete_sizes[0] == upload_complete_sizes[1] and upload_complete_sizes[1] > 100

    # Pagination continues across page with filtered message_error via next_cursor!
    all_msgs = backend_retry.read_all_after("r1", "m0", page_limit=2)
    assert [m["id"] for m in all_msgs] == ["m2", "m3"]

    # Sensitive file upload (auth.json) and directory download target are refused.
    secret_file = tmp_path / "auth.json"
    secret_file.write_text("{}", encoding="utf-8")
    with pytest.raises(ValidationError, match="sensitive"):
        backend_retry.upload_file(secret_file, allowed_root=tmp_path, deny_sensitive=True)

    with pytest.raises(ValidationError, match="directory"):
        backend_retry.download_file("f1", tmp_path, allowed_root=tmp_path)

    http_client.close()


def test_ws_url_validation_and_connection_closed_falls_back_to_polling(tmp_path: Path) -> None:
    assert validate_ws_url("wss://ws.chatgpt.com/v1") == "wss://ws.chatgpt.com/v1"
    assert validate_ws_url("ws://127.0.0.1:9999/ws") == "ws://127.0.0.1:9999/ws"
    with pytest.raises(ValidationError, match="non-TLS"):
        validate_ws_url("ws://ws.chatgpt.com/v1")
    with pytest.raises(ValidationError, match="untrusted WebSocket host"):
        validate_ws_url("wss://evil.example.com/steal")

    home = tmp_path / "codex"
    write_auth_json(home)
    polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.url.path == "/backend-api/celsius/ws/user":
            return httpx.Response(200, json={"websocket_url": "wss://ws.chatgpt.com/user"})
        if request.url.path == "/backend-api/messaging/rooms/r1":
            return httpx.Response(200, json={"id": "r1", "members": [{"account_user_id": "u-dot", "aeon_id": "a1"}]})
        if request.url.path == "/backend-api/messaging/rooms/r1/messages":
            polls += 1
            if polls < 2:
                return httpx.Response(200, json={"items": []})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "m-ok",
                            "created_at": "2026-01-01T00:00:00Z",
                            "role": "assistant",
                            "content": {"text": "Recovered"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    def broken_ws(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionClosedError(Close(1006, "dropped"), None)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(
        AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=client
    )
    ws = DotsWsClient(backend, ws_connector=broken_ws, activate_room_live=False)

    msgs = wait_for_dot_reply(
        backend,
        dot={"id": "d1", "display_name": "Intern"},
        room_id="r1",
        after="m0",
        wait_seconds=5.0,
        ws_client=ws,
        initial_poll_interval=0.2,
        sleep_fn=lambda _s: None,
    )
    assert len(msgs) == 1
    assert msgs[0]["text"] == "Recovered"
    client.close()


def test_asb_attach_before_add_user_message_premature_eof_and_live_interrupt(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    order: list[str] = []
    interrupts: list[str] = []

    def handler_order(request: httpx.Request) -> httpx.Response:
        m = json.loads(request.content.decode())["method"]
        order.append(m)
        if m == RPC_METHODS["PREWARM"]:
            return httpx.Response(200, json={"thread": {"id": "thr-order"}})
        if m == RPC_METHODS["ATTACH"]:
            body = (
                json.dumps({"result": {"notification": {"itemAgentMessageDelta": {"params": {"delta": "hi"}}}}})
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
        if m == RPC_METHODS["ADD_USER_MESSAGE"]:
            return httpx.Response(200, json={"turn": {"id": "t1"}})
        return httpx.Response(404)

    c1 = httpx.Client(transport=httpx.MockTransport(handler_order))
    asb1 = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=c1)
    # Strict allowlist blocks unknown/workspace-write sandbox mode without opt-in.
    with pytest.raises(ValidationError, match="non-readonly sandbox"):
        asb1.prewarm(sandbox_mode="SANDBOX_MODE_WORKSPACE_WRITE")

    res = asb1.run_turn("hello")
    assert res.status == "completed"
    assert order.index(RPC_METHODS["ATTACH"]) < order.index(RPC_METHODS["ADD_USER_MESSAGE"])
    c1.close()

    # Premature EOF without turnCompleted raises AsbRpcError (never silently returns completed!).
    def handler_eof(request: httpx.Request) -> httpx.Response:
        m = json.loads(request.content.decode())["method"]
        if m == RPC_METHODS["PREWARM"]:
            return httpx.Response(200, json={"thread": {"id": "thr-eof"}})
        if m == RPC_METHODS["ATTACH"]:
            return httpx.Response(
                200,
                content=b'{"result":{"notification":{"itemAgentMessageDelta":{"params":{"delta":"partial"}}}}}\n',
            )
        if m == RPC_METHODS["ADD_USER_MESSAGE"]:
            return httpx.Response(200, json={"turn": {"id": "t1"}})
        return httpx.Response(404)

    c2 = httpx.Client(transport=httpx.MockTransport(handler_eof))
    asb2 = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=c2)
    with pytest.raises(AsbRpcError, match="prematurely"):
        asb2.run_turn("hello")
    c2.close()

    # Live InterruptTurn fires when cancelling an active delegation!
    gate = threading.Event()

    def handler_cancel(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        m = payload["method"]
        if m == RPC_METHODS["PREWARM"]:
            return httpx.Response(200, json={"thread": {"id": "thr-live-cancel"}})
        if m == RPC_METHODS["ATTACH"]:
            gate.wait(timeout=3.0)
            return httpx.Response(
                200,
                content=b'{"result":{"notification":{"turnCompleted":{"params":{"turn":{"status":"TURN_STATUS_INTERRUPTED"}}}}}}\n',
            )
        if m == RPC_METHODS["ADD_USER_MESSAGE"]:
            return httpx.Response(200, json={"turn": {"id": "t1"}})
        if m == RPC_METHODS["INTERRUPT_TURN"]:
            interrupts.append(payload["request"]["threadId"])
            gate.set()
            return httpx.Response(200, json={})
        return httpx.Response(404)

    c3 = httpx.Client(transport=httpx.MockTransport(handler_cancel))
    asb3 = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=c3)
    backend_dummy = DotsBackendClient(
        AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=c3
    )
    mgr = DelegationManager(backend_dummy, asb3, allow_codex_credits=True)
    d = mgr.delegate("long work", mode="subagent", wait=False)
    # Wait briefly until thread_id is registered via on_thread_ready.
    for _ in range(30):
        st = mgr.status(d["id"])
        if st.get("thread_id"):
            break
        time.sleep(0.02)
    cancelled = mgr.cancel(d["id"])
    assert cancelled["status"] == "cancelled"
    assert "thr-live-cancel" in interrupts
    c3.close()


def test_canonical_self_delegation_cycle_blocks_omitted_dot_defaulting_to_primary(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/backend-api/tbo":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "d-prim", "display_name": "Intern", "is_primary": True, "messaging_room_id": "r-prim"}
                    ]
                },
            )
        return httpx.Response(404)

    c = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=c)
    asb = AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=c)
    mgr = DelegationManager(backend, asb, server_source_dot="Intern")

    # Omitting `dot` resolves to primary Dot ("Intern"), matching server_source_dot -> rejected!
    with pytest.raises(DelegationError, match="Self-delegation cycle"):
        mgr.delegate("bounce", mode="room", dot=None)
    c.close()


def test_mcp_file_root_destructive_gate_and_no_danger_sandbox_override(
    two_profiles_env: dict[str, Path], tmp_path: Path
) -> None:
    pctx = resolve_profile(codex_home=two_profiles_env["alpha"], config_path=two_profiles_env["config"])

    def _dummy_bundle(ctx: Any) -> _ProfileClients:
        auth = AuthManager(ctx.codex_home)
        c = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"items": []})))
        b = DotsBackendClient(auth, base_url="https://chatgpt.example.com/backend-api", http_client=c)
        a = AsbClient(auth, asb_url="https://asb.example.com/grpc", http_client=c)
        ws = DotsWsClient(b)
        return _ProfileClients(backend=b, asb=a, ws=ws, delegates=DelegationManager(b, a, ws_client=ws))

    # Locked-down serve-style dispatcher: no file root, destructive tools off.
    disp = McpDispatcher(
        pctx, tool_set="full", allowed_file_root=None, enable_destructive_tools=False, client_factory=_dummy_bundle
    )

    # Verify dot_delegate schema does NOT expose allow_danger_sandbox or depth.
    tools_list = disp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert tools_list is not None
    del_tool = next(t for t in tools_list["result"]["tools"] if t["name"] == "dot_delegate")
    assert "allow_danger_sandbox" not in del_tool["inputSchema"]["properties"]
    assert "depth" not in del_tool["inputSchema"]["properties"]

    # File tool blocked when allowed_file_root=None.
    up_res = disp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "dot_upload_file", "arguments": {"path": "x.txt"}},
        }
    )
    assert up_res is not None
    assert up_res["result"]["isError"] is True
    assert "disabled" in up_res["result"]["structuredContent"]["error"]

    # Destructive tool blocked when enable_destructive_tools=False.
    dest_res = disp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "dot_elicitation_respond", "arguments": {"message_id": "m1", "response": {"ok": True}}},
        }
    )
    assert dest_res is not None
    assert dest_res["result"]["isError"] is True
    assert dest_res["result"]["structuredContent"]["code"] == "destructive_tool_disabled"

    # Bad int coercion returns structured isError (ValidationError), NOT -32603.
    bad_type = disp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "dot_read", "arguments": {"limit": "not-an-int"}},
        }
    )
    assert bad_type is not None
    assert bad_type["result"]["isError"] is True
    assert bad_type["result"]["structuredContent"]["code"] == "validation_error"
    disp.close()


def test_http_gateway_bound_token_cannot_escape_and_rejects_transfer_encoding_and_nondict_json(
    two_profiles_env: dict[str, Path], tmp_path: Path
) -> None:
    # Start dispatcher WITH allow_cross_profile=True, and bind token to alpha: token MUST still stay pinned!
    pctx = resolve_profile(
        codex_home=two_profiles_env["alpha"],
        allow_cross_profile=True,
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )

    def _bundle(ctx: Any) -> _ProfileClients:
        def bh(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "d1", "display_name": f"Dot-{ctx.name}", "is_primary": True, "messaging_room_id": "r1"}
                    ]
                },
            )

        auth = AuthManager(ctx.codex_home)
        c = httpx.Client(transport=httpx.MockTransport(bh))
        b = DotsBackendClient(auth, base_url="https://chatgpt.example.com/backend-api", http_client=c)
        a = AsbClient(auth, asb_url="https://asb.example.com/grpc", http_client=c)
        ws = DotsWsClient(b)
        return _ProfileClients(backend=b, asb=a, ws=ws, delegates=DelegationManager(b, a, ws_client=ws))

    dispatcher = McpDispatcher(
        pctx, tool_set="full", allowed_file_root=None, enable_destructive_tools=False, client_factory=_bundle
    )
    tok_file = tmp_path / "tokens.txt"
    tok_file.write_text("# comment\nalpha=secret_alpha_tok\n", encoding="utf-8")
    principals = load_token_file(tok_file) + parse_token_specs(["beta=secret_beta_tok"])
    # Verify distinct principal_ids across token sources.
    assert len({p.principal_id for p in principals}) == 2

    server = create_http_server(dispatcher, HttpGatewayConfig(host="127.0.0.1", port=0, principals=principals))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            # Bound alpha token attempting to query beta profile MUST be refused!
            r_esc = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "dot_list", "arguments": {"profile": "beta"}},
                },
                headers={"Authorization": "Bearer secret_alpha_tok"},
            )
            assert r_esc.status_code == 200
            assert r_esc.json()["result"]["isError"] is True
            assert r_esc.json()["result"]["structuredContent"]["code"] == "profile_isolation_error"

            # Non-dict JSON body on /v1/chat/completions and /v1/responses returns 400 (never hangs!).
            r_arr1 = client.post(
                "/v1/chat/completions",
                content="[]",
                headers={"Authorization": "Bearer secret_alpha_tok", "Content-Type": "application/json"},
            )
            assert r_arr1.status_code == 400

            r_arr2 = client.post(
                "/v1/responses",
                content="[]",
                headers={"Authorization": "Bearer secret_alpha_tok", "Content-Type": "application/json"},
            )
            assert r_arr2.status_code == 400

            # Transfer-Encoding header rejected cleanly (400). Use an empty body so
            # Windows loopback does not emit TCP RST when the server closes early.
            r_te = client.post(
                "/mcp",
                content=b"",
                headers={
                    "Authorization": "Bearer secret_alpha_tok",
                    "Content-Type": "application/json",
                    "Transfer-Encoding": "chunked",
                },
            )
            assert r_te.status_code == 400
    finally:
        server.shutdown()
        server.server_close()
        dispatcher.close()


def test_watch_normalizes_raw_messages_filters_message_error_and_rejects_cmd_shim(tmp_path: Path) -> None:
    # Assistant raw_messages[] extracted properly.
    ev_asst = PushEvent(
        topic="calpico-chatgpt-messaging",
        event_type="calpico-message-add",
        room_id="r1",
        payload={
            "message": {
                "id": "m1",
                "role": "assistant",
                "raw_messages": [{"author": {"role": "assistant"}, "content": {"parts": ["Real assistant reply"]}}],
            }
        },
    )
    assert extract_routable_text(ev_asst) == "Real assistant reply"

    # System message_error filtered out.
    ev_err = PushEvent(
        topic="calpico-chatgpt-messaging",
        event_type="calpico-message-add",
        room_id="r1",
        payload={"message": {"id": "m2", "role": "system", "content": {"type": "message_error", "text": "boom"}}},
    )
    assert extract_routable_text(ev_err) is None

    # JSON-RPC error in app-server turn/steer is detected (never misreported as routed=True)
    # and Windows .cmd shim fallback is refused!
    def app_server_err(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='{"jsonrpc":"2.0","id":2,"error":{"code":-32000,"message":"thread closed"}}\n',
            stderr="",
        )

    res = route_message_to_codex_thread(
        "thr-1",
        "hi & calc.exe",
        codex_home=tmp_path,
        codex_bin="C:\\tools\\codex.cmd" if os.name == "nt" else "/usr/bin/codex.cmd",
        runner=app_server_err,
    )
    if os.name == "nt":
        assert res["routed"] is False
        assert "batch shim" in res["error"]

    # Invalid thread_id / NUL byte rejected before spawning anything.
    assert route_message_to_codex_thread("--bad-flag", "hi", codex_home=tmp_path)["routed"] is False
    assert route_message_to_codex_thread("thr-1", "bad\x00msg", codex_home=tmp_path)["routed"] is False

    # Reconnect loop recovers after ConnectionClosed carrying last_offset!
    write_auth_json(tmp_path)
    attempts = 0
    seen_offsets: list[Any] = []

    class _FlakyWs(DotsWsClient):
        def stream_events(self, **kw: Any) -> Any:
            nonlocal attempts
            attempts += 1
            seen_offsets.append(kw.get("last_offset"))
            if attempts == 1:
                yield PushEvent(
                    "calpico-chatgpt-messaging",
                    "calpico-message-add",
                    "r1",
                    {"message": {"id": "m1", "role": "assistant", "content": {"text": "one"}}},
                    offset="off-1",
                )
                raise ConnectionClosedError(Close(1006, "drop"), None)
            yield PushEvent(
                "calpico-chatgpt-messaging",
                "calpico-message-add",
                "r1",
                {"message": {"id": "m2", "role": "assistant", "content": {"text": "two"}}},
                offset="off-2",
            )

    c = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"items": []})))
    backend = DotsBackendClient(
        AuthManager(tmp_path), base_url="https://chatgpt.example.com/backend-api", http_client=c
    )
    out = io.StringIO()
    rc = watch_events(
        backend,
        as_json=True,
        heartbeat_seconds=0,
        max_events=2,
        ws_client=_FlakyWs(backend),
        out_stream=out,
        sleep_fn=lambda _s: None,
    )
    assert rc == 0
    assert seen_offsets == [None, "off-1"]
    c.close()


def test_install_mcp_preserves_comments_honors_codex_home_and_cli_post_subcommand_json(
    two_profiles_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alpha_cfg = two_profiles_env["alpha"] / "config.toml"
    alpha_cfg.write_text(
        '# Top comment preserved!\nmodel = "gpt-5.3-codex"\n\n[mcp_servers.other]\n# Keep me\ncommand = "other"\n',
        encoding="utf-8",
    )

    # Honors CODEX_HOME env var when no explicit --profile/--codex-home is passed!
    monkeypatch.setenv("CODEX_HOME", str(two_profiles_env["alpha"]))
    launcher = str(tmp_path / "opt" / "dot_bridge")  # Absolute on Windows too: a path there has a drive.
    res = install_mcp_for_targets(command=launcher)
    assert res[0]["codex_home"] == str(two_profiles_env["alpha"].resolve())
    updated_text = alpha_cfg.read_text(encoding="utf-8")
    assert "# Top comment preserved!" in updated_text
    assert "# Keep me" in updated_text
    parsed = tomllib.loads(updated_text)
    assert parsed["mcp_servers"]["dot_bridge"]["command"] == launcher
    assert parsed["mcp_servers"]["other"]["command"] == "other"

    # Uninstall also preserves comments!
    install_mcp_for_targets(uninstall=True)
    after_un = alpha_cfg.read_text(encoding="utf-8")
    assert "# Top comment preserved!" in after_un
    assert "dot_bridge" not in tomllib.loads(after_un)["mcp_servers"]

    # Post-subcommand `--json` (matching README.md examples!) works cleanly!
    rc1 = cli_main(["version", "--json"])
    assert rc1 == 0
    assert json.loads(capsys.readouterr().out)["version"] == __import__("dot_bridge").__version__

    rc2 = cli_main(["doctor", "--json", "--codex-home", str(two_profiles_env["alpha"])])
    assert rc2 == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # Non-ASCII / apostrophe checkout path in install_launchers succeeds without UnicodeEncodeError.
    weird_root = tmp_path / "O'Brien_caf\u00e9"
    weird_root.mkdir(parents=True)
    out_bin = tmp_path / "bin_unicode"
    inst = install_launchers(dest_dir=out_bin, root=weird_root)
    assert len(inst["installed"]) == 6
    assert "O''Brien" in (out_bin / "dot_bridge.ps1").read_text(encoding="utf-8-sig")
    assert "O''Brien" in (out_bin / "dot_executor.ps1").read_text(encoding="utf-8-sig")


def test_acp_adapter_cancels_first_turn_with_interrupt(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    gate = threading.Event()
    interrupted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        m = payload["method"]
        if m == RPC_METHODS["PREWARM"]:
            return httpx.Response(200, json={"thread": {"id": "thr-acp-1"}})
        if m == RPC_METHODS["ATTACH"]:
            gate.wait(timeout=3.0)
            return httpx.Response(
                200,
                content=b'{"result":{"notification":{"turnCompleted":{"params":{"turn":{"status":"TURN_STATUS_INTERRUPTED"}}}}}}\n',
            )
        if m == RPC_METHODS["ADD_USER_MESSAGE"]:
            return httpx.Response(200, json={"turn": {"id": "t1"}})
        if m == RPC_METHODS["INTERRUPT_TURN"]:
            interrupted.append(payload["request"]["threadId"])
            gate.set()
            return httpx.Response(200, json={})
        return httpx.Response(404)

    c = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = AcpAdapter(
        DotsBackendClient(AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=c),
        AsbClient(AuthManager(home), asb_url="https://asb.example.com/grpc", http_client=c),
        default_mode="subagent",
        allow_codex_credits=True,
    )
    sid = adapter.handle_message({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}})["result"][
        "sessionId"
    ]  # type: ignore[index]

    result_box: list[Any] = []
    t = threading.Thread(
        target=lambda: result_box.append(
            adapter.handle_message(
                {"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "work"}}
            )
        )
    )
    t.start()
    for _ in range(40):
        if adapter._sessions[sid].thread_id:
            break
        time.sleep(0.02)
    adapter.handle_message({"jsonrpc": "2.0", "id": 3, "method": "session/cancel", "params": {"sessionId": sid}})
    t.join(timeout=5.0)
    assert "thr-acp-1" in interrupted
    assert result_box[0]["result"]["stopReason"] == "cancelled"
    adapter.close()
    c.close()


def test_symlink_refusal_runs_before_resolve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Proves symlink/reparse checks inspect raw path components BEFORE Path.resolve()."""
    from dot_bridge import backend as backend_mod

    target = tmp_path / "link_dir" / "out.txt"
    (tmp_path / "link_dir").mkdir()

    # Simulate a Windows NTFS junction / POSIX symlink on `link_dir`.
    real_check = backend_mod._is_reparse_or_symlink

    def fake_reparse(p: Path) -> bool:
        if p.name == "link_dir":
            return True
        return real_check(p)

    monkeypatch.setattr(backend_mod, "_is_reparse_or_symlink", fake_reparse)
    with pytest.raises(ValidationError, match="symlink or reparse point"):
        backend_mod._validate_safe_output_path(target, allowed_root=tmp_path)
    with pytest.raises(ValidationError, match="symlink or reparse point"):
        backend_mod._validate_safe_input_path(target, allowed_root=tmp_path)


def test_unnamed_primary_dot_and_dot_authored_user_role_sets_is_from_dot(tmp_path: Path) -> None:
    """Live primary Dots have display_name=='' and send replies with role=='user' + aeon member id."""
    home = tmp_path / "codex"
    write_auth_json(home)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/backend-api/tbo":
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "tbo-prim-1", "display_name": "", "is_primary": True, "messaging_room_id": "r-p"}]
                },
            )
        if request.url.path == "/backend-api/messaging/rooms/r-p":
            return httpx.Response(
                200,
                json={
                    "id": "r-p",
                    "members": [
                        {"account_user_id": "calpico-member-dot", "aeon_id": "aeon-1"},
                        {"account_user_id": "u-me"},
                    ],
                },
            )
        if request.url.path == "/backend-api/messaging/rooms/r-p/messages":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "m-dot",
                            "created_at": "2026-01-01T00:00:00Z",
                            "role": "user",
                            "account_user_id": "calpico-member-dot",
                            "content": {"text": "Hello from primary Dot"},
                        },
                        {
                            "id": "m-me",
                            "created_at": "2026-01-01T00:00:01Z",
                            "role": "user",
                            "account_user_id": "u-me",
                            "content": {"text": "Hello from human"},
                        },
                    ]
                },
            )
        return httpx.Response(404)

    c = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=c)
    dot_obj, room_id = backend.resolve_dot("Dot")
    assert dot_obj["id"] == "tbo-prim-1"
    assert room_id == "r-p"

    page = backend.read_messages_page()
    assert page["dot"] == "Dot"
    assert page["messages"][0]["from"] == "Dot"
    assert page["messages"][0]["is_from_dot"] is True
    assert page["messages"][1]["from"] == "me"
    assert page["messages"][1]["is_from_dot"] is False
    c.close()
