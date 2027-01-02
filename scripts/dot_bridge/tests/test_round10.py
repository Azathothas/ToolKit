# SPDX-License-Identifier: 0BSD
"""Offline gateway, worker and transport regressions."""

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import CATALOG, Harness
from test_fix_f import server, tool, wait_ready
from test_limit_wait import until
from test_qa_blind_fixes import answer_script, make_bundle, write_catalog
from test_worker_plane import FakeAsb

from dot_bridge import gateway, ws
from dot_bridge.asb import AsbClient
from dot_bridge.auth import AuthManager, load_auth_file, load_refresh_report
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import BackendError, BridgeError, UpstreamForbidden, ValidationError
from dot_bridge.http_server import _status_for
from dot_bridge.model_aliases import load_aliases
from dot_bridge.upstream import last_edge_block
from dot_bridge.worker_plane import read_drift


def configure(home):
    root = home / ".dot_bridge"
    root.mkdir(parents=True, exist_ok=True)
    (root / "model-aliases.json").write_text(
        json.dumps(
            {
                "claude-*": {"model": "gpt-6.3-astra", "effort": "high", "context_window": 128000},
                "claude-mini": "gpt-6.2-sol",
                "o3": "gpt-6.3-astra",
                "wrong": "unknown",
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("chat", [False, True])
def test_model_alias_http(tmp_path, chat, monkeypatch):
    h = Harness(tmp_path)
    configure(h.home)
    monkeypatch.setattr(
        "dot_bridge.http_server.discover_unified_models", lambda *a, **kw: {"models": [{"id": "gpt-6.3-astra"}]}
    )
    try:
        assert any(m["id"] == "o3" and m["dot_bridge_alias"] for m in h.get("/v1/models").json()["data"])
        catalog = h.get("/v1/codex/models").json()
        assert catalog["alias_patterns"]["claude-*"]["context_window"] == 128000
        path = "/v1/chat/completions" if chat else "/v1/responses"
        body = {"messages": [{"role": "user", "content": "hello"}]} if chat else {"input": "hello"}
        r = h.post(path, dict(body, model="claude-one", stream=chat))
        assert r.status_code == 200
        assert r.headers["x-dot-bridge-model-alias"] == "claude-one->gpt-6.3-astra"
        assert h.asb.forks[-1]["config"]["model_context_window"] == 128000
        r = h.post(path, dict(body, model="claude-mini"))
        assert r.headers["x-dot-bridge-model-alias"] == "claude-mini->gpt-6.2-sol"
        for model in ("wrong", "typo"):
            r = h.post(path, dict(body, model=model))
            assert r.status_code == 400 and r.json()["error"]["code"] == "model_not_found"
            assert "claude-*" in r.text and "gpt-6.3-astra" in r.text
    finally:
        h.stop()


def test_alias_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    bundle = make_bundle(FakeAsb())
    answer_script(bundle.asb)
    write_catalog(tmp_path / "home", CATALOG)
    configure(tmp_path / "home")
    d = server(tmp_path, bundle)
    cap = tool(d, "capabilities")["structuredContent"]
    assert cap["alias_patterns"]["claude-*"]["model"] == "gpt-6.3-astra"
    bad = tool(d, "spawn", name="bad", prompt="test", model="typo")["structuredContent"]
    assert "claude-*" in bad["error"] and "gpt-6.2-sol" in bad["error"]
    spawn = tool(d, "spawn", name="aliased", prompt="test", model="claude-test")["structuredContent"]
    assert (spawn["model"], spawn["effort"], spawn["context_window"]) == ("gpt-6.3-astra", "high", 128000)
    reply = wait_ready(d, ["aliased"], verbose=True)[0]
    assert reply["settings"]["confirmed"]["aliased"]["model_alias"] == "claude-test->gpt-6.3-astra"
    tool(d, "close", name="aliased")


@pytest.mark.parametrize("text", ['{"a":"b","a":"c"}', '{"a":{"model":"b","context_window":true}}', '{"*":"b"}'])
def test_alias_invalid(tmp_path, text):
    configure(tmp_path)
    (tmp_path / ".dot_bridge" / "model-aliases.json").write_text(text)
    with pytest.raises(ValidationError):
        load_aliases(tmp_path)


@pytest.mark.parametrize(
    "headers,body,code,status",
    [
        ({"cf-ray": "sample"}, "blocked", "edge_blocked", 503),
        ({"cf-mitigated": "challenge"}, "", "edge_blocked", 503),
        ({}, "<!DOCTYPE html><html>Just a moment</html>", "edge_blocked", 503),
        ({"server": "cloudflare"}, '{"error":{"code":"permission_denied"}}', "forbidden", 403),
        ({}, '{"detail":{"code":"account_deactivated"}}', "account_restricted", 403),
        ({"cf-ray": "sample"}, '{"error":{"message":"Upgrade your plan"}}', "account_restricted", 403),
    ],
)
@pytest.mark.parametrize("asb", [False, True])
def test_classified_403(tmp_path, headers, body, code, status, asb):
    write_auth_json(tmp_path)
    auth = AuthManager(tmp_path, codex_bin="")
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(403, headers=headers, text=body))
    ) as client:
        with pytest.raises(UpstreamForbidden) as failed:
            if asb:
                AsbClient(auth, http_client=client).unary("ThreadService/List")
            else:
                DotsBackendClient(auth, http_client=client).request_json("GET", "/test")
        assert failed.value.code == code and _status_for(failed.value) == status
        assert last_edge_block(tmp_path) == (code == "edge_blocked")
        assert auth.last_refresh is None


def test_direct_refresh_keeps_rotation_on_partial_reply(tmp_path):
    write_auth_json(tmp_path)
    old = load_auth_file(tmp_path)
    response = httpx.Response(200, json={"refresh_token": "replacement"})
    with httpx.Client(transport=httpx.MockTransport(lambda r: response)) as client:
        auth = AuthManager(
            tmp_path, http_client=client, codex_bin="", allow_direct_refresh=True, desktop_wait_seconds=0
        )
        with pytest.raises(BackendError, match="access_token"):
            auth.refresh(previous_access_token=old.access_token)
    after = load_auth_file(tmp_path)
    assert after.access_token == old.access_token and after.refresh_token == "replacement"
    report = load_refresh_report(tmp_path)
    assert report["status"] == "failed" and report["refresh_token_rotated"] is True
    assert "replacement" not in json.dumps(report)


@pytest.mark.parametrize("asb", [False, True])
@pytest.mark.parametrize("short", [False, True])
def test_retry_budget(tmp_path, asb, short, monkeypatch):
    from unittest.mock import Mock
    from dot_bridge import asb as rpc, upstream

    now = time.monotonic()

    def advance(seconds):
        nonlocal now
        now += seconds

    clock = Mock(wraps=time, monotonic=lambda: now, sleep=advance)
    monkeypatch.setattr(upstream, "time", clock)
    monkeypatch.setattr(rpc, "time", clock)

    write_auth_json(tmp_path)
    auth = AuthManager(tmp_path)
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) > 1:
            raise httpx.ReadTimeout("late")
        return httpx.Response(503, text="outage", headers={"Retry-After": "4" if short else "0"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        deadline = now + (0.4 if short else 10)
        with pytest.raises(BridgeError) as info:
            if asb:
                AsbClient(auth, http_client=client).unary("ThreadService/List", idempotent=True, deadline=deadline)
            else:
                DotsBackendClient(auth, http_client=client, max_retries=1, sleep_fn=advance).request_json(
                    "GET", "/test", deadline=deadline
                )
        assert info.value.status_code == 503
        assert len(calls) == (1 if short else 2)


def test_ready_and_room_drift(tmp_path):
    h = Harness(tmp_path)
    try:
        assert h.get("/readyz", auth=False).status_code == 401
        assert h.get("/readyz").status_code == 503
        write_auth_json(h.home)
        backend = SimpleNamespace(auth=AuthManager(h.home))
        for _ in range(2):
            ws.parse_ws_frames('{"reply":{"type":"unknown_shape"}}', backend=backend)
        r = h.get("/readyz")
        assert r.status_code == 200 and r.json()["drift"]["ws:reply"] == 2
        ws.flush_room_drift(h.home)
        # After half a second the timer of the batch writes it, and this call finds nothing left to write.
        until(lambda: read_drift(h.home / ".dot_bridge" / "workers") == {"ws:reply": 2})
        assert "unknown_shape" not in r.text
        h.dispatcher._get_clients.assert_not_called()
    finally:
        h.stop()


def test_room_usage(tmp_path):
    h = Harness(tmp_path, force_plane="room")
    data = {
        "model": "dot:primary",
        "messages": [{"role": "user", "content": "test"}],
        "stream_options": {"include_usage": True},
    }
    try:
        r = h.post("/v1/chat/completions", dict(data, stream=True))
        lines = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
        assert lines[-1] == "[DONE]" and json.loads(lines[-2])["usage"]["estimated"]
        r = h.post("/v1/chat/completions", data)
        assert r.headers["x-dot-bridge-usage"] == "estimated"
        assert r.json()["usage"]["total_tokens"] > 0
    finally:
        h.stop()


def test_port_owner(monkeypatch):
    monkeypatch.setattr(gateway, "_listener_pid", lambda port: 1234)
    monkeypatch.setattr(gateway, "_answers_healthz", lambda port: False)
    assert "PID 1234" in str(gateway._port_in_use(8080))
