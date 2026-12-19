# SPDX-License-Identifier: 0BSD
import hashlib
import hmac
import json
import subprocess
from unittest.mock import Mock

import httpx
import pytest
from test_desktop_acceptance import FakeRpc

from dot_bridge import acceptance as acc
from dot_bridge import gateway, install_mcp
from dot_bridge.worker_plane import short_hash


@pytest.fixture
def managed(tmp_path, monkeypatch):
    install_mcp.update_codex_provider_config(tmp_path, set_default=True, base_url="http://127.0.0.1:29876/v1")
    root = tmp_path / ".dot_bridge"
    token = "a" * 64
    (root / "managed-token.txt").write_text(token)
    record = {"port": 29876, "mode": "worker", "instance": "b" * 32}
    (root / "managed.json").write_text(json.dumps(record))
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    calls = []

    def handler(request, *, challenged=False):
        calls.append((request.url.host, request.url.port, request.headers.get("Authorization"), challenged))
        body = {"status": "ok", "instance": record["instance"], "models": []}
        if nonce := request.headers.get("X-Bridge-Challenge"):
            assert request.url.path == "/healthz" and "Authorization" not in request.headers
            content = f"health:{record['instance']}:{nonce}".encode()
            body["proof"] = hmac.digest(hashlib.sha256(token.encode()).digest(), content, "sha256").hex()
        return httpx.Response(200, json=body)

    def connection(host, port, timeout):
        # Each managed request must challenge its own connection before sending credentials.
        conn = Mock()

        def request(method, path, body=None, headers=None):
            if conn.request.call_count == 1:
                assert path == "/healthz" and headers["X-Bridge-Challenge"]
            else:
                assert conn.auto_open is False and path.startswith("/v1/")
            outgoing = httpx.Request(method, f"http://{host}:{port}{path}", headers=headers, content=body)
            response = handler(outgoing, challenged=conn.request.call_count == 2)
            reply = conn.getresponse.return_value
            reply.status = response.status_code
            reply.read.return_value = response.content
            reply.getheaders.return_value = response.headers.items()

        conn.request.side_effect = request
        return conn

    monkeypatch.setattr(gateway.http.client, "HTTPConnection", connection)
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.delenv("DOT_BRIDGE_HTTP_TOKEN", raising=False)
    return calls


def test_bind_bearer(tmp_path, managed, monkeypatch):
    acc.run_acceptance(tmp_path, clients="openai")
    assert {c for c in managed if c[2]} == {("127.0.0.1", 29876, "Bearer " + "a" * 64, True)}
    managed.clear()
    acc.run_acceptance(tmp_path, clients="openai", port=29877)
    assert not any(c[2] for c in managed)
    install_mcp.update_codex_provider_config(tmp_path, set_default=True, base_url="https://remote.invalid/v1")
    acc.run_acceptance(tmp_path, clients="openai")
    assert not any(c[2] for c in managed)
    monkeypatch.setenv("DOT_BRIDGE_HTTP_TOKEN", "a" * 64)
    acc.run_acceptance(tmp_path, clients="openai")
    assert not any(c[2] for c in managed)
    monkeypatch.setenv("DOT_BRIDGE_HTTP_TOKEN", "remote-fixture")
    acc.run_acceptance(tmp_path, clients="openai")
    assert {c[2] for c in managed if c[2]} == {"Bearer remote-fixture"}


@pytest.mark.parametrize("change", ["empty", "openai", "custom", "subagent", "mismatch", "unwired"])
def test_no_implicit_paid_turns(tmp_path, managed, monkeypatch, change):
    if change in ("empty", "openai", "custom"):
        (tmp_path / "config.toml").write_text("" if change == "empty" else f'model_provider="{change}"\n')
    elif change == "unwired":
        (tmp_path / "config.toml").write_text('model_provider="dot_bridge"\n')
    else:
        path = tmp_path / ".dot_bridge/managed.json"
        data = json.loads(path.read_text())
        data.update({"mode": "subagent"} if change == "subagent" else {"instance": "c" * 32})
        path.write_text(json.dumps(data))
    monkeypatch.setattr(acc, "windows_image_problem", lambda path: None)
    monkeypatch.setattr(acc, "cli_codex", lambda _: "codex")
    monkeypatch.setattr(acc, "ACCEPTANCE_ROOT", tmp_path / "work")
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
    monkeypatch.setattr(acc.subprocess, "run", run)
    mcp = Mock()
    monkeypatch.setattr(acc, "_mcp", mcp)
    desktop = Mock()
    monkeypatch.setattr(acc, "_desktop", desktop)
    result = acc.run_acceptance(tmp_path, live=True)
    assert not result["ok"]
    assert not any("exec" in call.args[0] for call in run.call_args_list)
    assert not desktop.called or not desktop.call_args.kwargs["live"]
    assert mcp.call_args.kwargs["live"]
    assert not any(c[2] for c in managed)


def test_pin_cli(tmp_path, managed, monkeypatch):
    monkeypatch.setattr(acc, "windows_image_problem", lambda path: None)
    monkeypatch.setattr(acc, "cli_codex", lambda _: "codex")
    monkeypatch.setattr(acc, "ACCEPTANCE_ROOT", tmp_path / "work")
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
    monkeypatch.setattr(acc.subprocess, "run", run)
    acc.run_acceptance(tmp_path, clients="codex-cli", live=True)
    argv = run.call_args.args[0]
    assert "exec" in argv and 'model_provider="dot_bridge"' in argv


@pytest.mark.parametrize("provider", ["openai", "other", None])
def test_wrong_desktop_provider(tmp_path, provider):
    rpc = FakeRpc({"thread/start": {"thread": {"id": "t"}, "modelProvider": provider}}, [])
    report = acc.Report()
    acc._desktop_turn(report, rpc, tmp_path, tmp_path, model="test", effort="high", timeout=0)
    assert not report.checks[0].ok
    assert all(method != "turn/start" for method, _ in rpc.sent)


def test_same_turn_evidence(tmp_path, monkeypatch):
    good = dict(
        path="/v1/responses",
        status=200,
        outcome="completed",
        model="alpha",
        effort="high",
        billing="dot",
        confirmed_effort="high",
        tool_calls=1,
        conv=short_hash("t"),
        route="dot_worker",
    )
    entries = [
        dict(good, **edit)
        for edit in (
            {"model": "beta"},
            {"effort": "low"},
            {"tool_calls": 0},
            {"billing": "codex"},
            {"route": "local"},
            {"outcome": "failed"},
            {"error_code": "failed"},
            {"confirmed_effort": None},
            {"conv": "wrong"},
        )
    ]
    monkeypatch.setattr(acc, "access_entries", lambda *_: entries)

    def confirmed():
        return acc.confirm_in_log(tmp_path, 1, "alpha", "high", want_tool_call=True, thread_id="t")[0]

    assert not confirmed()
    entries[:] = [dict(good, outcome="tool_pause"), dict(good, outcome="failed", error_code="failed")]
    assert not confirmed()
    entries[:] = [good]
    assert confirmed()
