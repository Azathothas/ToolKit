"""Tests for MCP stdio, Streamable-HTTP/OpenAI gateway, ACP stdio, watch relay, installer, and CLI.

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
from conftest import write_auth_json

from dot_bridge.acp import AcpAdapter, run_acp_stdio
from dot_bridge.asb import RPC_METHODS, AsbClient
from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient
from dot_bridge.cli import main as cli_main
from dot_bridge.delegate import DelegationManager
from dot_bridge.errors import ValidationError
from dot_bridge.http_server import (
    HttpGatewayConfig,
    create_http_server,
    hash_token,
    parse_token_specs,
)
from dot_bridge.install_mcp import install_launchers, install_mcp_for_targets
from dot_bridge.mcp_stdio import McpDispatcher, _ProfileClients, run_stdio_server
from dot_bridge.profiles import resolve_profile
from dot_bridge.watch import watch_events
from dot_bridge.ws import DotsWsClient


def _make_mock_bundle(codex_home: Path, *, dot_name: str = "Intern", delay_asb: float = 0.0) -> _ProfileClients:
    def backend_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/backend-api/tbo":
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "d-1", "display_name": dot_name, "is_primary": True, "messaging_room_id": "r-1"}]
                },
            )
        if p == "/backend-api/messaging/rooms/r-1":
            return httpx.Response(200, json={"id": "r-1", "members": [{"account_user_id": "u-dot", "aeon_id": "a1"}]})
        if p == "/backend-api/messaging/rooms/r-1/messages" and request.method == "POST":
            return httpx.Response(200, json={"id": "m-1", "created_at": "2026-01-01T00:00:00Z"})
        if p == "/backend-api/messaging/rooms/r-1/messages" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "m-2",
                            "created_at": "2026-01-01T00:00:01Z",
                            "role": "assistant",
                            "content": {"text": f"Hello from {dot_name}"},
                        }
                    ]
                },
            )
        if p == "/backend-api/wham/usage":
            return httpx.Response(200, json={"plan_type": "plus"})
        return httpx.Response(404)

    submitted = threading.Semaphore(0)

    def after_the_message(body: bytes):
        # A stream that opens before the message carries only history, and the client drops that.
        submitted.acquire(timeout=5)
        yield body

    def asb_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        m = payload["method"]
        if m == RPC_METHODS["LIST_MODELS"]:
            assert payload["request"] == {"limit": 100}
            return httpx.Response(200, json={"data": {"values": [{"id": "gpt-6.2-sol"}, {"id": "gpt-5.3-codex"}]}})
        if m == RPC_METHODS["PREWARM"]:
            return httpx.Response(200, json={"thread": {"id": "thr-1"}})
        if m == RPC_METHODS["ADD_USER_MESSAGE"]:
            submitted.release()
            return httpx.Response(200, json={"turn": {"id": "turn-1"}})
        if m == RPC_METHODS["ATTACH"]:
            if delay_asb > 0:
                time.sleep(delay_asb)
            lines = [
                json.dumps(
                    {
                        "result": {
                            "notification": {"itemAgentMessageDelta": {"params": {"delta": f"Reply({dot_name}): "}}}
                        }
                    }
                ),
                json.dumps({"result": {"notification": {"itemAgentMessageDelta": {"params": {"delta": "OK"}}}}}),
                json.dumps(
                    {
                        "result": {
                            "notification": {
                                "threadTokenUsageUpdated": {
                                    "params": {"tokenUsage": {"last": {"inputTokens": 8, "outputTokens": 4}}}
                                }
                            }
                        }
                    }
                ),
                json.dumps(
                    {
                        "result": {
                            "notification": {"turnCompleted": {"params": {"turn": {"status": "TURN_STATUS_COMPLETED"}}}}
                        }
                    }
                ),
            ]
            return httpx.Response(200, content=after_the_message("\n".join(lines).encode()))
        if m in (
            RPC_METHODS["INTERRUPT_TURN"],
            RPC_METHODS["RESUME"],
            RPC_METHODS["UPDATE_CONFIG"],
            RPC_METHODS["ARCHIVE_THREAD"],
        ):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    auth = AuthManager(codex_home)
    b_client = httpx.Client(transport=httpx.MockTransport(backend_handler))
    a_client = httpx.Client(transport=httpx.MockTransport(asb_handler))
    backend = DotsBackendClient(auth, base_url="https://chatgpt.example.com/backend-api", http_client=b_client)
    asb = AsbClient(auth, asb_url="https://asb.example.com/grpc", http_client=a_client)
    ws = DotsWsClient(backend)
    delegates = DelegationManager(backend, asb, ws_client=ws)
    return _ProfileClients(backend=backend, asb=asb, ws=ws, delegates=delegates)


def test_mcp_stdio_protocol_hygiene_tools_and_annotations(two_profiles_env: dict[str, Path]) -> None:
    pctx = resolve_profile(
        codex_home=two_profiles_env["alpha"],
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    dispatcher = McpDispatcher(
        pctx,
        tool_set="legacy",
        client_factory=lambda ctx: _make_mock_bundle(ctx.codex_home, dot_name=f"Dot-{ctx.name}"),
    )

    stdin_lines = (
        "\n".join(
            [
                "{not valid json",
                json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2026-07-28"}}
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "dot_list", "arguments": {}}}
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "dot_list", "arguments": {"profile": "beta"}},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "unknown/method"}),
            ]
        )
        + "\n"
    )
    out_buf = io.StringIO()
    rc = run_stdio_server(dispatcher, stdin=io.StringIO(stdin_lines), stdout=out_buf)
    assert rc == 0

    responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    by_id = {r.get("id"): r for r in responses if r.get("id") is not None}

    # Malformed JSON returned -32700 without crashing server.
    parse_errors = [r for r in responses if r.get("error", {}).get("code") == -32700]
    assert len(parse_errors) == 1

    # Initialize negotiated 2026-07-28 and includes instructions.
    assert by_id[1]["result"]["protocolVersion"] == "2026-07-28"
    assert "dot_delegate" in by_id[1]["result"]["instructions"]

    # All 38 core tools exposed with annotations (33 Phase 3 + wait_any + 4 Plane 3 exec-recorder).
    tools = by_id[2]["result"]["tools"]
    assert len(tools) == 38
    tool_map = {t["name"]: t for t in tools}
    assert tool_map["dot_list"]["annotations"]["readOnlyHint"] is True
    assert tool_map["dot_elicitation_respond"]["annotations"]["destructiveHint"] is True
    assert tool_map["dot_project_list"]["annotations"]["readOnlyHint"] is True
    assert tool_map["dot_analytics"]["annotations"]["readOnlyHint"] is True
    assert tool_map["dot_quota"]["annotations"]["readOnlyHint"] is True
    assert tool_map["dot_project_reset"]["annotations"]["destructiveHint"] is True
    assert tool_map["dot_delegate_wait_any"]["annotations"]["readOnlyHint"] is True
    assert tool_map["dot_exec_agents"]["annotations"]["readOnlyHint"] is True
    assert tool_map["dot_exec_kill"]["annotations"]["destructiveHint"] is True

    # dot_list returns both text and structuredContent.
    assert by_id[3]["result"]["isError"] is False
    assert by_id[3]["result"]["structuredContent"]["dots"][0]["name"] == "Dot-alpha"

    # Cross-profile attempt without opt-in returns isError=True with profile_isolation_error.
    assert by_id[4]["result"]["isError"] is True
    assert by_id[4]["result"]["structuredContent"]["code"] == "profile_isolation_error"

    # Unknown method returns -32601.
    assert by_id[5]["error"]["code"] == -32601


def test_http_gateway_security_mcp_and_openai_endpoints(two_profiles_env: dict[str, Path]) -> None:
    pctx = resolve_profile(
        codex_home=two_profiles_env["alpha"],
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    dispatcher = McpDispatcher(
        pctx,
        tool_set="legacy",
        client_factory=lambda ctx: _make_mock_bundle(ctx.codex_home, dot_name=f"Dot-{ctx.name}"),
    )

    # Refuses to start with zero tokens by default.
    with pytest.raises(ValidationError, match="without bearer tokens") as refusal:
        create_http_server(dispatcher, HttpGatewayConfig(host="127.0.0.1", port=0, principals=()))

    assert "<redacted>" not in str(refusal.value)

    raw_alpha_tok = "tok_alpha_secret_12345"
    raw_beta_tok = "tok_beta_secret_67890"
    principals = parse_token_specs([f"alpha={raw_alpha_tok}", f"beta={raw_beta_tok}"])
    assert principals[0].token_sha256 == hash_token(raw_alpha_tok)

    cfg = HttpGatewayConfig(
        host="127.0.0.1",
        port=0,
        principals=principals,
        rate_limit_per_min=20,
        max_body_bytes=4096,
        # The chat turns below run on the subagent plane (Codex credits): an explicit opt-in.
        default_plane="subagent",
        allow_codex_credits=True,
    )
    server = create_http_server(dispatcher, cfg)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base, timeout=5.0) as client:
            # /healthz works unauthenticated on loopback.
            assert client.get("/healthz").status_code == 200

            # DNS rebinding Host rejected (403).
            assert client.get("/healthz", headers={"Host": "evil.example.com"}).status_code == 403

            # Browser Origin rejected (403).
            assert (
                client.get(
                    "/v1/models",
                    headers={"Authorization": f"Bearer {raw_alpha_tok}", "Origin": "https://evil.example.com"},
                ).status_code
                == 403
            )

            # Missing/wrong token rejected (401).
            assert client.get("/v1/models").status_code == 401
            assert client.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code == 401

            # Oversized body rejected (413).
            big_payload = json.dumps({"pad": "x" * 5000})
            r_big = client.post(
                "/mcp",
                content=big_payload,
                headers={"Authorization": f"Bearer {raw_alpha_tok}", "Content-Type": "application/json"},
            )
            assert r_big.status_code == 413

            # Per-token -> per-profile isolation on POST /mcp!
            r_alpha = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "dot_list", "arguments": {}},
                },
                headers={"Authorization": f"Bearer {raw_alpha_tok}"},
            )
            assert r_alpha.status_code == 200
            assert r_alpha.json()["result"]["structuredContent"]["dots"][0]["name"] == "Dot-alpha"

            r_beta = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "dot_list", "arguments": {}},
                },
                headers={"Authorization": f"Bearer {raw_beta_tok}"},
            )
            assert r_beta.status_code == 200
            assert r_beta.json()["result"]["structuredContent"]["dots"][0]["name"] == "Dot-beta"

            # Notification returns 202 Accepted.
            r_notif = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers={"Authorization": f"Bearer {raw_alpha_tok}"},
            )
            assert r_notif.status_code == 202

            # GET /v1/models combines ASB models + dot:NAME entries.
            r_models = client.get("/v1/models", headers={"Authorization": f"Bearer {raw_alpha_tok}"})
            assert r_models.status_code == 200
            ids = {m["id"] for m in r_models.json()["data"]}
            assert "gpt-5.3-codex" in ids
            assert "dot:Dot-alpha" in ids

            # POST /v1/chat/completions JSON + SSE.
            r_chat = client.post(
                "/v1/chat/completions",
                json={"model": "gpt-5.3-codex", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": f"Bearer {raw_alpha_tok}"},
            )
            assert r_chat.status_code == 200
            assert r_chat.json()["choices"][0]["message"]["content"] == "Reply(Dot-alpha): OK"

            r_chat_sse = client.post(
                "/v1/chat/completions",
                json={"model": "gpt-5.3-codex", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": f"Bearer {raw_alpha_tok}"},
            )
            assert r_chat_sse.status_code == 200
            assert "data: [DONE]" in r_chat_sse.text
            assert "Reply(Dot-alpha): " in r_chat_sse.text

            # POST /v1/responses JSON + full Responses API SSE sequence.
            r_resp_sse = client.post(
                "/v1/responses",
                json={"model": "gpt-5.3-codex", "input": "hi", "stream": True},
                headers={"Authorization": f"Bearer {raw_alpha_tok}"},
            )
            assert r_resp_sse.status_code == 200
            for expected_ev in (
                "event: response.created",
                "event: response.in_progress",
                "event: response.output_item.added",
                "event: response.content_part.added",
                "event: response.output_text.delta",
                "event: response.output_text.done",
                "event: response.content_part.done",
                "event: response.output_item.done",
                "event: response.completed",
            ):
                assert expected_ev in r_resp_sse.text
    finally:
        server.shutdown()
        server.server_close()
        dispatcher.close()


def test_http_gateway_rate_limiter_returns_429(two_profiles_env: dict[str, Path]) -> None:
    pctx = resolve_profile(codex_home=two_profiles_env["alpha"], config_path=two_profiles_env["config"])
    dispatcher = McpDispatcher(pctx, client_factory=lambda ctx: _make_mock_bundle(ctx.codex_home))
    tok = "tok_rate_limit_test"
    cfg = HttpGatewayConfig(host="127.0.0.1", port=0, principals=parse_token_specs([tok]), rate_limit_per_min=2)
    server = create_http_server(dispatcher, cfg)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            hdrs = {"Authorization": f"Bearer {tok}"}
            assert client.get("/v1/models", headers=hdrs).status_code == 200
            assert client.get("/v1/models", headers=hdrs).status_code == 200
            r3 = client.get("/v1/models", headers=hdrs)
            assert r3.status_code == 429
            assert "Retry-After" in r3.headers
    finally:
        server.shutdown()
        server.server_close()
        dispatcher.close()


def test_acp_stdio_initialize_session_prompt_and_streaming(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    bundle = _make_mock_bundle(home, dot_name="AcpDot")
    adapter = AcpAdapter(bundle.backend, bundle.asb, default_mode="subagent", allow_codex_credits=True)

    # Step 1: initialize + session/new directly to capture dynamic sessionId.
    init_res = adapter.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_res is not None
    assert init_res["result"]["agentInfo"]["name"] == "dot-bridge"

    new_res = adapter.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"mode": "subagent"}}
    )
    assert new_res is not None
    sid = new_res["result"]["sessionId"]

    # Step 2: run session/prompt through stdio runner and inspect streamed session/update chunks.
    prompt_line = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hello acp"}]},
            }
        )
        + "\n"
    )
    out_buf = io.StringIO()
    run_acp_stdio(adapter, stdin=io.StringIO(prompt_line), stdout=out_buf)
    lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    updates = [m for m in lines if m.get("method") == "session/update"]
    final_replies = [m for m in lines if m.get("id") == 3]
    assert len(updates) == 2
    assert updates[0]["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    assert final_replies[0]["result"]["stopReason"] == "end_turn"


def test_watch_streams_events_and_routes_to_codex_thread(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    bundle = _make_mock_bundle(home, dot_name="Intern")

    class _FakeWs:
        def __enter__(self) -> _FakeWs:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def send(self, _d: str) -> None:
            pass

        def __init__(self) -> None:
            self.frames = [
                json.dumps(
                    [
                        {
                            "type": "message",
                            "topic_id": "calpico-chatgpt-messaging",
                            "offset": "o1",
                            "payload": {
                                "type": "calpico-message-add",
                                "room_id": "r-1",
                                "message": {"id": "m-u", "role": "user", "content": {"text": "ignore my own echo"}},
                            },
                        },
                        {
                            "type": "message",
                            "topic_id": "calpico-chatgpt-messaging",
                            "offset": "o2",
                            "payload": {
                                "type": "calpico-message-add",
                                "room_id": "r-1",
                                "message": {"id": "m-d", "role": "assistant", "content": {"text": "Build green"}},
                            },
                        },
                    ]
                )
            ]

        def recv(self, timeout: float | None = None) -> str | None:
            return self.frames.pop(0) if self.frames else None

    def ws_url_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/backend-api/celsius/ws/user":
            return httpx.Response(200, json={"websocket_url": "wss://ws.chatgpt.com/user"})
        return httpx.Response(
            200,
            json={"items": [{"id": "d-1", "display_name": "Intern", "is_primary": True, "messaging_room_id": "r-1"}]},
        )

    c = httpx.Client(transport=httpx.MockTransport(ws_url_handler))
    backend = DotsBackendClient(AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=c)
    ws = DotsWsClient(backend, ws_connector=lambda *a, **kw: _FakeWs())

    routed_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        routed_cmds.append(cmd)
        if len(cmd) >= 2 and cmd[1] == "app-server":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='{"jsonrpc":"2.0","id":1,"result":{}}\n{"jsonrpc":"2.0","id":2,"result":{"ok":true}}\n',
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    out = io.StringIO()
    rc = watch_events(
        backend,
        dot_name="Intern",
        route_to_thread="thr-local-99",
        as_json=True,
        heartbeat_seconds=0,
        max_events=2,
        ws_client=ws,
        out_stream=out,
        codex_bin="fake-codex",
        route_runner=fake_runner,
    )
    assert rc == 0
    # Only the assistant message ("Build green") was routed via app-server turn/steer; user echo was skipped!
    assert len(routed_cmds) == 1
    assert routed_cmds[0] == ["fake-codex", "app-server"]
    c.close()
    bundle.backend.close()
    bundle.asb.close()


def test_install_mcp_atomic_toml_and_launcher_shims(two_profiles_env: dict[str, Path], tmp_path: Path) -> None:
    alpha_cfg = two_profiles_env["alpha"] / "config.toml"
    alpha_cfg.write_text('model = "gpt-5.3-codex"\n', encoding="utf-8")
    launcher = str(tmp_path / "opt" / "dot_bridge")  # Absolute on Windows too: a path there has a drive.

    from dot_bridge.profiles import discover_profiles

    assert all(p.codex_home.is_relative_to(tmp_path) for p in discover_profiles(two_profiles_env["config"]))
    results = install_mcp_for_targets(
        all_profiles=True,
        config_path=two_profiles_env["config"],
        command=launcher,
    )
    assert len(results) >= 2
    alpha_entry = next(r for r in results if r["profile"] == "alpha")
    assert alpha_entry["changed"] is True
    assert alpha_entry["backup_path"] is not None
    assert Path(alpha_entry["backup_path"]).is_file()

    parsed = tomllib.loads(alpha_cfg.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5.3-codex"
    srv = parsed["mcp_servers"]["dot_bridge"]
    assert srv["command"] == launcher
    forwarded = [key for key in ("UV_PYTHON_INSTALL_DIR", "UV_OFFLINE") if os.environ.get(key)]
    assert srv.get("env_vars") == (forwarded or None)
    assert "--codex-home" in srv["args"]
    assert str(two_profiles_env["alpha"].resolve()) in srv["args"]
    assert srv["tool_timeout_sec"] == 300
    assert srv["startup_timeout_sec"] == 30

    # Uninstall removes [mcp_servers.dot_bridge] cleanly while keeping existing settings.
    removed = install_mcp_for_targets(profile_name="alpha", config_path=two_profiles_env["config"], uninstall=True)
    assert removed[0]["changed"] is True
    parsed_after = tomllib.loads(alpha_cfg.read_text(encoding="utf-8"))
    assert "dot_bridge" not in parsed_after.get("mcp_servers", {})
    assert parsed_after["model"] == "gpt-5.3-codex"

    # Launcher install into ~/bin (custom dest) never edits PATH.
    bin_dir = tmp_path / "fake-bin"
    inst = install_launchers(dest_dir=bin_dir)
    assert inst["path_modified"] is False
    assert (bin_dir / "dot_bridge").is_file()
    assert (bin_dir / "dot_bridge.cmd").is_file()
    assert (bin_dir / "dot_bridge.ps1").is_file()


def test_cli_version_profiles_and_doctor(two_profiles_env: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["--json", "version"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["version"] == __import__("dot_bridge").__version__

    rc = cli_main(["--json", "profiles"])
    assert rc == 0
    prof_names = {p["name"] for p in json.loads(capsys.readouterr().out)["profiles"]}
    assert {"default", "alpha", "beta"} <= prof_names

    rc = cli_main(["--json", "--codex-home", str(two_profiles_env["alpha"]), "doctor"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["auth"]["account_id"].startswith("hidden-") and "acct-alpha" not in json.dumps(doc["auth"])
    # Ensure no raw access token or refresh token is emitted by doctor!
    assert "access_token" not in doc["auth"]
    assert "refresh_token" not in doc["auth"]
