# SPDX-License-Identifier: 0BSD
"""Offline tests for native Codex model provider, /v1/codex/models, Dots-only routing, and install-provider."""

from __future__ import annotations

import gzip
import json
import threading
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from dot_bridge.errors import BackendError, UsageLimitExceededError, ValidationError
from dot_bridge.http_server import (
    HttpGatewayConfig,
    _normalize_responses_usage,
    create_http_server,
    parse_token_specs,
)
from dot_bridge.install_mcp import (
    build_model_provider_entry,
    update_codex_provider_config,
)
from dot_bridge.profiles import ProfileContext


def _make_fake_dispatcher(codex_home: Path, *, wham_models: list[dict[str, Any]] | None = None) -> MagicMock:
    pctx = ProfileContext(
        name="polaris0xff",
        codex_home=codex_home,
        source="test",
        email="polaris@example.test",
        locked_codex_home=codex_home,
        allow_cross_profile=False,
    )
    bundle = MagicMock()
    bundle.backend = MagicMock()
    bundle.backend.auth.read.return_value.account_id = "native-provider-fixture"
    if wham_models is None:
        wham_models = [
            {
                "slug": "gpt-6.3-astra",
                "display_name": "GPT-6.3-Astra",
                "visibility": "list",
                "default_reasoning_level": "low",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "Low"},
                    {"effort": "high", "description": "High"},
                    {"effort": "persistent", "description": "Persistent"},
                ],
                "context_window": 272000,
                "max_context_window": 872000,
            },
            {
                "slug": "gpt-reserve",
                "display_name": "GPT-Reserve",
                "visibility": "hide",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [{"effort": "medium", "description": "Medium"}],
                "context_window": 272000,
                "max_context_window": 872000,
            },
        ]
    bundle.backend.get_wham_models.return_value = {"models": wham_models}
    bundle.backend.list_dots.return_value = [{"id": "dot-1", "display_name": "", "is_primary": True}]
    bundle.delegates = MagicMock()
    bundle.delegates.delegate.return_value = {
        "status": "completed",
        "dot": "Dot",
        "text": "DOT_REPLY_TEXT",
        "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16},
    }
    bundle.asb = MagicMock()
    bundle.ledger = MagicMock()

    dispatcher = MagicMock()
    dispatcher.profile_ctx = pctx
    dispatcher.allow_danger_sandbox = False
    dispatcher._get_clients.return_value = bundle
    return dispatcher


def _start_server(dispatcher: MagicMock, cfg: HttpGatewayConfig):
    srv = create_http_server(dispatcher, cfg)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def test_codex_models_catalog_serves_live_and_promotes_hidden(tmp_path: Path) -> None:
    disp = _make_fake_dispatcher(tmp_path)
    tok = "unit-test-token-alpha"
    cfg = HttpGatewayConfig(port=0, principals=parse_token_specs([tok]))
    srv, base = _start_server(disp, cfg)
    try:
        with httpx.Client(timeout=5.0) as client:
            unauth = client.get(f"{base}/v1/codex/models")
            assert unauth.status_code == 401

            r = client.get(
                f"{base}/v1/codex/models?client_version=0.177.4",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r.status_code == 200
            data = r.json()
            assert len(data["models"]) == 2
            assert data["models"][0]["slug"] == "gpt-6.3-astra"
            assert data["models"][0]["context_window"] == 872000
            assert data["models"][0]["supported_reasoning_levels"][-1]["effort"] == "persistent"
            assert data["models"][1]["visibility"] == "hide"
            disp._get_clients.return_value.backend.get_wham_models.assert_called_with(client_version="0.177.4")

            r_all = client.get(
                f"{base}/v1/codex/models?client_version=0.177.4&include_hidden=true",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r_all.status_code == 200
            assert all(m["visibility"] == "list" for m in r_all.json()["models"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_codex_nested_additional_tools_are_scoped_to_current_call():
    from dot_bridge.responses import ResponseHistory, Turn

    tools = [{"type": "namespace", "name": "functions", "tools": [{"name": "exec", "type": "custom"}]}]
    raw = [{"type": "additional_tools", "role": "developer", "tools": tools}, {"role": "user", "content": "check"}]
    history = ResponseHistory()
    turn = Turn.prepare({"input": raw}, history, ("host", "thread", "agent"), {})
    assert list(turn.tools) == ["functions.exec"]
    text = json.dumps({"request": turn.request, "tool": "functions.exec", "arguments": "text(1)"})
    item = turn.output(text, "m")
    assert item["namespace"] == "functions" and item["name"] == "exec" and item["input"] == "text(1)"
    assert turn.prompt.count("functions.exec") == 1
    history.save(turn.scope, "r", turn.items)
    following = Turn.prepare({"previous_response_id": "r", "input": "hello"}, history, turn.scope, {})
    assert not following.tools


def test_codex_models_catalog_falls_back_to_local_models_cache(tmp_path: Path) -> None:
    cache_payload = {
        "models": [
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "visibility": "list"},
        ]
    }
    (tmp_path / "models_cache.json").write_text(json.dumps(cache_payload), encoding="utf-8")
    disp = _make_fake_dispatcher(tmp_path)
    disp._get_clients.return_value.backend.get_wham_models.side_effect = BackendError("offline")
    tok = "unit-test-token-cache"
    cfg = HttpGatewayConfig(port=0, principals=parse_token_specs([tok]), expose_hidden_models=True)
    srv, base = _start_server(disp, cfg)
    try:
        with httpx.Client(timeout=5.0) as client:
            r = client.get(f"{base}/v1/codex/models", headers={"Authorization": f"Bearer {tok}"})
            assert r.status_code == 200
            models = r.json()["models"]
            assert len(models) == 1
            assert models[0]["slug"] == "gpt-6.2-sol"
    finally:
        srv.shutdown()
        srv.server_close()


def test_force_plane_room_routes_codex_responses_to_dots_and_logs_zero_pii(tmp_path: Path) -> None:
    disp = _make_fake_dispatcher(tmp_path)
    log_file = tmp_path / "gateway.jsonl"
    tok = "unit-test-secret-tok-xyz"
    cfg = HttpGatewayConfig(
        port=0,
        principals=parse_token_specs([tok]),
        force_plane="room",
        max_body_bytes=4 * 1024 * 1024,
        log_file=log_file,
    )
    srv, base = _start_server(disp, cfg)
    try:
        codex_meta = {
            "thread_id": "thr-123",
            "turn_id": "turn-456",
            "agent_name": "/root/explorer",
            "model": "gpt-6.3-astra",
            "reasoning_effort": "high",
        }
        body = {
            "model": "gpt-6.3-astra",
            "stream": True,
            "reasoning": {"effort": "high"},
            "tools": [{"type": "function", "name": "exec_command"}],
            "input": [
                {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "HUGE CODEX SYSTEM BOILERPLATE " * 100}],
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                "<environment_context><cwd>C:\\work</cwd></environment_context>\n"
                                "<permissions instructions>strict</permissions instructions>\n\n"
                                "PRIVATE_PROMPT_MARKER_999: Say hello"
                            ),
                        }
                    ],
                },
            ],
        }
        with httpx.Client(timeout=10.0) as client:
            r = client.post(
                f"{base}/v1/responses",
                json=body,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "x-codex-turn-metadata": json.dumps(codex_meta),
                },
            )
            assert r.status_code == 200
            assert "event: response.completed" in r.text
            assert "DOT_REPLY_TEXT" in r.text
            # The room cannot honour a picker model: the reply names the Dot that answered.
            assert '"model": "dot:Dot"' in r.text and '"model": "gpt-6.3-astra"' not in r.text
            assert r.headers["x-dot-bridge-route"] == "room"
            assert '"cached_tokens": null' in r.text
            assert r.headers["x-dot-bridge-usage"] == "estimated"

        # Plane 2 ASB must NEVER be called under force_plane="room".
        bundle = disp._get_clients.return_value
        bundle.asb.run_turn.assert_not_called()
        bundle.delegates.delegate.assert_called_once()
        sent_prompt = bundle.delegates.delegate.call_args.args[0]
        assert "HUGE CODEX SYSTEM BOILERPLATE" in sent_prompt
        assert "<environment_context>" in sent_prompt
        assert "/root/explorer" in sent_prompt
        assert "PRIVATE_PROMPT_MARKER_999: Say hello" in sent_prompt

        # Verify zero-PII structured JSONL access log.
        log_text = log_file.read_text(encoding="utf-8")
        assert "PRIVATE_PROMPT_MARKER_999" not in log_text
        assert "DOT_REPLY_TEXT" not in log_text
        assert tok not in log_text
        rec = json.loads(log_text.strip().splitlines()[-1])
        assert rec["path"] == "/v1/responses"
        assert rec["status"] == 200
        assert rec["plane"] == "room"
        assert rec["model"] == "gpt-6.3-astra"
        assert rec["effort"] == "high"
        assert rec["agent_name"] == "/root/explorer"
        assert "thr-123" not in log_text and "turn-456" not in log_text
        assert rec["conv"] and rec["route"] == "room"
        assert rec["tools_count"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_fallback_plane_room_only_triggers_when_opted_in(tmp_path: Path) -> None:
    from provider_harness import Harness

    def refuse_prewarm(h):
        original = h.asb.add_user_message

        def add(tid, text, **kw):
            if tid.startswith("prewarm-"):
                raise UsageLimitExceededError("out of credits")
            return original(tid, text, **kw)

        h.asb.add_user_message = add

    # Fail-closed default ("none") on an opted-in subagent plane -> HTTP 429 before any stream.
    h1 = Harness(tmp_path / "closed", force_plane=None, default_plane="subagent", allow_codex_credits=True)
    try:
        refuse_prewarm(h1)
        r1 = h1.post("/v1/responses", {"model": "gpt-6.2-sol", "input": "ping", "stream": False})
        assert r1.status_code == 429
        assert not h1.bundle.delegates.delegate.called
    finally:
        h1.stop()

    # Opt-in fallback_plane="room" -> the Dot room answers, and the route says so.
    h2 = Harness(
        tmp_path / "room", force_plane=None, default_plane="subagent", allow_codex_credits=True, fallback_plane="room"
    )
    try:
        refuse_prewarm(h2)
        r2 = h2.post("/v1/responses", {"model": "gpt-6.2-sol", "input": "ping", "stream": False})
        assert r2.status_code == 200
        assert r2.json()["output_text"] == "ROOM_REPLY"
        assert r2.json()["model"] == "dot:Dot"
        assert r2.headers["x-dot-bridge-route"] == "room"
        assert r2.headers["x-dot-bridge-fallback-from"] == "subagent"
        # The fallback ran on Dot credits and says so.
        assert r2.headers["x-dot-bridge-billing"] == "dot"
    finally:
        h2.stop()


def test_gzip_request_body_accepted_and_zip_bomb_rejected(tmp_path: Path) -> None:
    disp = _make_fake_dispatcher(tmp_path)
    tok = "unit-test-token-gzip"
    cfg = HttpGatewayConfig(
        port=0,
        principals=parse_token_specs([tok]),
        force_plane="room",
        max_body_bytes=4096,
    )
    srv, base = _start_server(disp, cfg)
    try:
        small_gz = gzip.compress(json.dumps({"model": "gpt-6.2-sol", "input": "hi", "stream": False}).encode("utf-8"))
        bomb_gz = gzip.compress(b'{"input":"' + (b"A" * 20000) + b'"}')
        with httpx.Client(timeout=5.0) as client:
            ok_r = client.post(
                f"{base}/v1/responses",
                content=small_gz,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                },
            )
            assert ok_r.status_code == 200

            bomb_r = client.post(
                f"{base}/v1/responses",
                content=bomb_gz,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                },
            )
            assert bomb_r.status_code == 413
    finally:
        srv.shutdown()
        srv.server_close()


def test_user_wrappers_remain_part_of_the_conversation() -> None:
    from dot_bridge.responses import ResponseHistory, Turn

    raw = [
        {"role": "developer", "content": "sys"},
        {"role": "user", "content": "<INSTRUCTIONS>rules</INSTRUCTIONS> Actual question?"},
    ]
    prompt = Turn.prepare({"input": raw}, ResponseHistory(), ("host", "thread", "agent"), {}).prompt
    assert "sys" in prompt and "<INSTRUCTIONS>rules</INSTRUCTIONS>" in prompt and "Actual question?" in prompt


def test_usage_normalization() -> None:
    norm = _normalize_responses_usage({"input_tokens": 50, "cached_input_tokens": 10, "output_tokens": 20})
    assert norm == {
        "input_tokens": 50,
        "input_tokens_details": {"cached_tokens": 10},
        "output_tokens": 20,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 70,
    }


def test_install_provider_preserves_comments_redacts_token_and_uninstalls(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '# Top comment\nmodel = "gpt-6.3-astra"\n\n[mcp_servers.dot_bridge]\ncommand = "dot_bridge.cmd"\n',
        encoding="utf-8",
    )

    with pytest.raises(ValidationError):
        update_codex_provider_config(tmp_path, provider_id="openai")

    entry_default = build_model_provider_entry(expose_hidden_models=True)
    assert entry_default["wire_api"] == "responses"
    assert entry_default["env_key"] == "DOT_BRIDGE_HTTP_TOKEN"
    assert entry_default["model_catalog_url"].endswith("/codex/models/all")

    res = update_codex_provider_config(
        tmp_path,
        provider_id="dot_bridge",
        base_url="http://127.0.0.1:18426/v1",
        bearer_token="secret-local-token",
        set_default=True,
    )
    assert res["changed"] is True
    assert res["backup_path"] is not None
    assert res["entry"]["experimental_bearer_token"] == "<redacted>"
    assert "secret-local-token" not in json.dumps(res)

    text = cfg_path.read_text(encoding="utf-8")
    assert "# Top comment" in text
    parsed = tomllib.loads(text)
    assert parsed["model_provider"] == "dot_bridge"
    assert parsed["model_providers"]["dot_bridge"]["base_url"] == "http://127.0.0.1:18426/v1"
    assert parsed["model_providers"]["dot_bridge"]["model_catalog_url"] == "http://127.0.0.1:18426/v1/codex/models"
    assert parsed["model_providers"]["dot_bridge"]["experimental_bearer_token"] == "secret-local-token"
    assert parsed["mcp_servers"]["dot_bridge"]["command"] == "dot_bridge.cmd"

    # Idempotent re-run reports changed=False.
    res2 = update_codex_provider_config(
        tmp_path,
        provider_id="dot_bridge",
        base_url="http://127.0.0.1:18426/v1",
        bearer_token="secret-local-token",
        set_default=True,
    )
    assert res2["changed"] is False

    # Uninstall removes both [model_providers.dot_bridge] and top-level model_provider.
    res_un = update_codex_provider_config(tmp_path, provider_id="dot_bridge", uninstall=True)
    assert res_un["changed"] is True
    parsed_after = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert "model_provider" not in parsed_after
    assert "dot_bridge" not in (parsed_after.get("model_providers") or {})
    assert parsed_after["mcp_servers"]["dot_bridge"]["command"] == "dot_bridge.cmd"


@pytest.mark.parametrize("kind", ["function", "custom"])
@pytest.mark.parametrize("stream", [True, False])
def test_client_tools_round_trip_and_replay(tmp_path, kind, stream):
    dispatcher = _make_fake_dispatcher(tmp_path)
    delegate = dispatcher._get_clients.return_value.delegates.delegate
    args = {"path": "sample.txt"} if kind == "function" else "inspect sample.txt"

    def reply(prompt, **kwargs):
        request = json.loads(prompt.split("\n")[-1])
        assert "keyword" in prompt and "first-fact" in prompt
        if "result-marker" in prompt:
            return {"status": "completed", "text": "verified"}
        return {
            "status": "completed",
            "text": json.dumps({"request": request["request"], "tool": "inspect", "arguments": args}),
        }

    delegate.side_effect = reply
    srv, base = _start_server(
        dispatcher, HttpGatewayConfig(port=0, force_plane="room", allow_unauthenticated_loopback=True)
    )
    try:
        history = [{"role": "user", "content": "first-fact"}] + [{"role": "user", "content": str(n)} for n in range(6)]
        body = {
            "input": history,
            "instructions": "keyword",
            "tools": [{"type": kind, "name": "inspect"}],
            "stream": stream,
        }
        result = httpx.post(base + "/v1/responses", json=body)
        if stream:
            events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")]
            assert not any("output_text" in e["type"] for e in events)
            assert any(e["type"].endswith(".delta") for e in events)
            payload = events[-1]["response"]
        else:
            payload = result.json()
        item = payload["output"][0]
        assert item["type"] == ("custom_tool_call" if kind == "custom" else "function_call")
        assert item["name"] == "inspect"
        if kind == "function":
            assert json.loads(item["arguments"]) == args
        else:
            assert item["input"] == args
        output = {"type": item["type"] + "_output", "call_id": item["call_id"], "output": "result-marker"}
        more = {"input": [output], "previous_response_id": payload["id"], "instructions": "keyword"}
        assert httpx.post(base + "/v1/responses", json=more).json()["output_text"] == "verified"
        hdr = {"x-codex-turn-metadata": json.dumps({"thread_id": "other"})}
        assert httpx.post(base + "/v1/responses", json=more, headers=hdr).status_code == 400
    finally:
        srv.shutdown()
        srv.server_close()
