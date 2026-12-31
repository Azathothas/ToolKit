# SPDX-License-Identifier: 0BSD
"""Operator ruling 2026-12-14: "dots means always use dots credits, never codex/main credit".

Dot credits (worker plane, room plane) are every default and the only automatic choice. Codex credits (the
subagent plane: Prewarm threads, delegate/project subagent, worker_spawn backend=codex) run only behind an
explicit opt-in and are never a fallback."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from provider_harness import Harness
from test_phase3_sessions_analytics import _FakeBroadcastAsbState, _make_auth_home, _make_mock_backend

from dot_bridge import credits
from dot_bridge import gateway as gw
from dot_bridge.acp import AcpAdapter, AcpSession
from dot_bridge.agents import AdmissionLimit, AgentTeam, require_quota
from dot_bridge.async_cli import submit
from dot_bridge.auth import AuthManager
from dot_bridge.cli import _build_parser, main
from dot_bridge.delegate import DelegationManager
from dot_bridge.errors import CodexCreditsDisabledError, ValidationError
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.mcp_stdio import McpDispatcher, _ProfileClients
from dot_bridge.profiles import resolve_profile
from dot_bridge.provider_bridge import FALLBACK_PLANES, WorkerBridge
from dot_bridge.sessions import ProjectSessionManager
from dot_bridge.worker_plane import WorkerPool


def _default(func, name):
    return inspect.signature(func).parameters[name].default


# --- the policy module ---


def test_billing_and_refusals():
    assert [credits.billing_of(p) for p in ("worker", "room", "dot_worker", "subagent", "codex", "codex_prewarm")] == [
        "dot",
        "dot",
        "dot",
        "codex",
        "codex",
        "codex",
    ]
    credits.require_codex_credits(True, "x")
    with pytest.raises(CodexCreditsDisabledError) as exc:
        credits.require_codex_credits(False, "The subagent plane")
    assert exc.value.code == "codex_credits_disabled" and "--allow-codex-credits" in str(exc.value)
    assert "never a default or a fallback" in str(exc.value)
    for fallback in ("none", "room"):
        credits.refuse_codex_fallback(fallback, "fallback")
    with pytest.raises(ValidationError, match="never spends Codex credits"):
        credits.refuse_codex_fallback("subagent", "fallback")
    assert credits.describe(False, "") == "disabled" and credits.describe(True, "gateway") == "enabled(gateway)"


# --- production defaults: Dot credits everywhere, no opt-in anywhere ---


def test_production_defaults_are_dot_credits():
    cfg = HttpGatewayConfig()
    assert (cfg.default_plane, cfg.force_plane, cfg.fallback_plane, cfg.allow_codex_credits) == (
        "worker",
        None,
        "none",
        False,
    )
    assert FALLBACK_PLANES == ("none", "room") and gw.FALLBACK_PLANES == ("none", "room")
    assert gw.DEFAULT_MODE == "worker" and gw.GatewaySettings("worker", 18426).allow_codex_credits is False
    assert _default(DelegationManager.delegate, "mode") == "room"
    assert _default(DelegationManager.__init__, "allow_codex_credits") is False
    assert _default(ProjectSessionManager.run, "plane") == "room"
    assert _default(ProjectSessionManager.fanout, "default_plane") == "room"
    assert _default(ProjectSessionManager.__init__, "allow_codex_credits") is False
    assert "alternate_profile_finder" not in inspect.signature(ProjectSessionManager.__init__).parameters
    assert _default(AcpAdapter.__init__, "default_mode") == "room" and AcpSession("s").mode == "room"
    assert _default(AcpAdapter.__init__, "allow_codex_credits") is False
    assert _default(McpDispatcher.__init__, "allow_codex_credits") is False
    assert _default(AgentTeam.__init__, "allow_codex_credits") is False
    assert _default(WorkerPool.__init__, "allow_codex_credits") is False
    assert _default(WorkerBridge.__init__, "allow_codex_credits") is False


def test_cli_defaults_are_dot_credits():
    parse = _build_parser().parse_args
    serve = parse(["serve"])
    assert (serve.default_plane, serve.force_plane, serve.fallback_plane, serve.allow_codex_credits) == (
        "worker",
        None,
        "none",
        False,
    )
    delegate = parse(["delegate", "task"])
    assert (delegate.mode, delegate.allow_codex_credits) == ("room", False)
    run = parse(["project", "run", "p", "x"])
    assert (run.plane, run.fallback_plane, run.allow_codex_credits) == ("room", "none", False)
    assert parse(["project", "fanout"]).plane == "room"
    acp = parse(["acp"])
    assert (acp.mode, acp.allow_codex_credits) == ("room", False)
    assert parse(["mcp"]).allow_codex_credits is False
    gateway = parse(["gateway", "status", "--port", "18426"])
    assert (gateway.mode, gateway.fallback, gateway.allow_codex_credits) == (None, None, None)
    settings, _ = gw.gateway_settings(gateway.mode, gateway.port, environ={})
    assert (settings.mode, settings.fallback, settings.allow_codex_credits) == ("worker", "none", False)


# --- gateway (serve) ---


def _server(tmp_path, **cfg):
    dispatcher = MagicMock()
    dispatcher.profile_ctx = resolve_profile(codex_home=tmp_path)
    return create_http_server(dispatcher, HttpGatewayConfig(port=0, principals=parse_token_specs(["t"]), **cfg))


@pytest.mark.parametrize("setting", ["default_plane", "force_plane"])
def test_serve_refuses_a_subagent_plane_without_the_opt_in(tmp_path, setting):
    with pytest.raises(CodexCreditsDisabledError, match="--allow-codex-credits"):
        _server(tmp_path, **{setting: "subagent"})
    server = _server(tmp_path, **{setting: "subagent"}, allow_codex_credits=True)
    server.server_close()


def test_serve_refuses_a_subagent_fallback_even_with_the_opt_in(tmp_path):
    for allow in (False, True):
        with pytest.raises(ValidationError, match="never spends Codex credits"):
            _server(tmp_path, fallback_plane="subagent", allow_codex_credits=allow)


@pytest.mark.parametrize(
    "argv",
    [["--force-plane", "subagent"], ["--default-plane", "subagent"], ["--fallback-plane", "subagent"]],
)
def test_cli_serve_refuses_codex_credits_at_startup(tmp_path, capsys, argv):
    home = _make_auth_home(tmp_path)
    assert main(["--codex-home", str(home), "--json", "serve", "--port", "0", *argv]) == 1
    out = json.loads(capsys.readouterr().out)
    assert "Codex credits" in out["error"]
    assert out["code"] == ("validation_error" if argv[0] == "--fallback-plane" else "codex_credits_disabled")


def test_plane_header_subagent_is_403_unless_the_gateway_opted_in(tmp_path):
    body = {"model": "gpt-6.3-astra", "input": "hi"}
    hdr = {"x-dot-bridge-plane": "subagent"}
    h = Harness(tmp_path / "closed", force_plane=None)
    try:
        refused = h.post("/v1/responses", body, hdr)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "codex_credits_disabled"
        assert not h.asb.forks
        default = h.post("/v1/responses", body)
        assert default.status_code == 200
        assert default.headers["x-dot-bridge-route"] == "dot_worker"
        assert default.headers["x-dot-bridge-billing"] == "dot"
        rows = h.log(2)
        assert rows[0]["status"] == 403 and rows[0]["billing"] == "codex"
        assert rows[1]["route"] == "dot_worker" and rows[1]["billing"] == "dot"
    finally:
        h.stop()
    h = Harness(tmp_path / "open", force_plane=None, allow_codex_credits=True)
    try:
        allowed = h.post("/v1/responses", body, hdr)
        assert allowed.status_code == 200
        assert allowed.headers["x-dot-bridge-route"] == "subagent"
        assert allowed.headers["x-dot-bridge-billing"] == "codex"
    finally:
        h.stop()


def test_worker_bridge_and_pool_refuse_prewarm_without_the_opt_in():
    bridge = WorkerBridge(lambda *a: None, janitor=False)
    with pytest.raises(CodexCreditsDisabledError):
        bridge.open(None, None, SimpleNamespace(), principal_id="p", plane="subagent")


# --- managed gateway and its settings ---


def test_managed_gateway_mode_and_fallback(tmp_path):
    settings, _ = gw.gateway_settings(None, 18426, environ={})
    assert settings.mode == "worker" and "--allow-codex-credits" not in gw.serve_argv(settings, tmp_path)
    with pytest.raises(CodexCreditsDisabledError, match="allowCodexCredits"):
        gw.gateway_settings("subagent", 18426, environ={})
    opted, _ = gw.gateway_settings("subagent", 18426, allow_codex_credits=True, environ={})
    argv = gw.serve_argv(opted, tmp_path)
    assert argv[argv.index("--force-plane") + 1] == "subagent" and argv[-1] == "--allow-codex-credits"
    assert opted.serve_settings()["allow_codex_credits"] is True
    for allow in (None, True):
        with pytest.raises(ValidationError, match="never spends Codex credits"):
            gw.gateway_settings("worker", 18426, fallback="subagent", allow_codex_credits=allow, environ={})
    with pytest.raises(ValidationError, match="true or false"):
        gw.gateway_settings("worker", 18426, allow_codex_credits="yes", environ={})


def test_managed_gateway_record_without_the_key_matches_dot_settings(tmp_path):
    """A record written before allowCodexCredits existed ran without it: no spurious restart."""
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    settings, _ = gw.gateway_settings("worker", 18426, environ={})
    old = settings.serve_settings()
    old.pop("allow_codex_credits")
    record = {"instance": "a" * 32, "mode": "worker", "port": 18426, "settings": old}
    (root / "managed.json").write_text(json.dumps(record), encoding="utf-8")
    assert gw._read_record(root / "managed.json")["settings"] == settings.serve_settings()


# --- project sessions and delegation ---


@pytest.fixture
def managers(tmp_path):
    auth = AuthManager(_make_auth_home(tmp_path))
    backend = _make_mock_backend(auth)
    state = _FakeBroadcastAsbState()
    asb = state.make_client(auth)
    return SimpleNamespace(
        state=state,
        sessions=ProjectSessionManager(backend, asb),
        delegates=DelegationManager(backend, asb),
    )


def test_project_subagent_needs_the_opt_in_and_never_falls_back_to_it(managers):
    s = managers.sessions
    with pytest.raises(CodexCreditsDisabledError):
        s.run("p", "x", plane="subagent")
    with pytest.raises(ValidationError, match="never spends Codex credits"):
        s.run("p", "x", fallback_plane="subagent")
    with pytest.raises(CodexCreditsDisabledError):
        s.fanout([{"project_id": "a", "prompt": "x"}, {"project_id": "b", "prompt": "y", "plane": "subagent"}])
    assert managers.state.prewarm_requests == [] and s.list_projects() == []
    s.allow_codex_credits = True
    assert s.run("p", "x", plane="subagent")["plane"] == "subagent"


def test_project_default_is_the_dot_room(managers):
    res = managers.sessions.run("p", "hello room")
    assert res["plane"] == "room" and managers.state.prewarm_requests == []


def test_delegate_subagent_needs_the_opt_in(managers):
    with pytest.raises(CodexCreditsDisabledError):
        managers.delegates.delegate("x", mode="subagent")
    assert managers.state.prewarm_requests == []
    managers.delegates.allow_codex_credits = True
    assert managers.delegates.delegate("x", mode="subagent", wait=True, timeout=5)["status"] == "completed"


@pytest.mark.parametrize(
    "argv",
    [
        ["delegate", "x", "--mode", "subagent"],
        ["project", "run", "p", "x", "--plane", "subagent"],
        ["project", "fanout", "--plane", "subagent", "--tasks-json", '[{"project_id": "p", "prompt": "x"}]'],
        ["acp", "--mode", "subagent"],
    ],
)
def test_cli_subagent_commands_need_the_opt_in(tmp_path, capsys, argv):
    home = _make_auth_home(tmp_path)
    assert main(["--codex-home", str(home), "--json", *argv]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "codex_credits_disabled"


def test_delegate_no_wait_is_a_subagent_job_behind_the_opt_in(tmp_path):
    args = _build_parser().parse_args(["delegate", "x", "--no-wait"])
    with pytest.raises(ValidationError, match="--mode subagent --allow-codex-credits"):
        submit(args, tmp_path)
    args = _build_parser().parse_args(["delegate", "x", "--no-wait", "--mode", "subagent"])
    with pytest.raises(CodexCreditsDisabledError):
        submit(args, tmp_path)


# --- MCP ---


def _mcp(tmp_path, **kwargs):
    auth = AuthManager(_make_auth_home(tmp_path))
    backend = _make_mock_backend(auth)
    asb = _FakeBroadcastAsbState().make_client(auth)
    bundle = _ProfileClients(backend, asb, Mock(), DelegationManager(backend, asb))
    d = McpDispatcher(resolve_profile(codex_home=auth.codex_home), client_factory=lambda _: bundle, **kwargs)
    return d, bundle


def _call(d, tool, **args):
    return d.handle_message({"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]


def test_mcp_tools_default_to_dot_credits_and_refuse_codex_without_the_server_flag(tmp_path):
    d, bundle = _mcp(tmp_path, tool_set="full")
    init = d.handle_message({"id": 0, "method": "initialize", "params": {}})["result"]["instructions"]
    assert "Dot credits are the default" in init and "--allow-codex-credits" in init
    tools = {t["name"]: t for t in d.handle_message({"id": 2, "method": "tools/list"})["result"]["tools"]}
    assert tools["worker_spawn"]["inputSchema"]["properties"]["backend"]["default"] == "dots"
    assert tools["dot_delegate"]["inputSchema"]["properties"]["mode"]["default"] == "room"
    assert tools["dot_project_run"]["inputSchema"]["properties"]["plane"]["default"] == "room"
    for tool, args in (
        ("worker_spawn", dict(name="a", prompt="x", backend="codex")),
        ("dot_delegate", dict(task="x", mode="subagent")),
        ("dot_project_run", dict(project_id="p", prompt="x", plane="subagent")),
        ("dot_project_fanout", dict(tasks=[dict(project_id="p", prompt="x")], plane="subagent")),
    ):
        result = _call(d, tool, **args)
        assert result["isError"] and result["structuredContent"]["code"] == "codex_credits_disabled", tool
    assert bundle.delegates.allow_codex_credits is False and bundle.sessions.allow_codex_credits is False
    assert not bundle.delegates._records
    d.close()


def test_mcp_delegate_defaults_to_the_room(tmp_path):
    d, bundle = _mcp(tmp_path, tool_set="full")
    bundle.delegates.delegate = Mock(return_value={"status": "completed"})
    assert not _call(d, "dot_delegate", task="x")["isError"]
    assert bundle.delegates.delegate.call_args.kwargs["mode"] == "room"
    d.close()


def test_mcp_server_flag_reaches_every_manager(tmp_path):
    d, bundle = _mcp(tmp_path, tool_set="full", allow_codex_credits=True)
    d._get_clients(d.profile_ctx)
    assert bundle.delegates.allow_codex_credits and bundle.sessions.allow_codex_credits and d.team.allow_codex_credits
    init = d.handle_message({"id": 0, "method": "initialize", "params": {}})["result"]["instructions"]
    assert "was started with --allow-codex-credits" in init
    d.close()


# --- ACP ---


def test_acp_defaults_to_the_room_and_refuses_subagent(tmp_path):
    with pytest.raises(CodexCreditsDisabledError):
        AcpAdapter(Mock(), Mock(), ledger=Mock(), sessions=Mock(), default_mode="subagent")
    adapter = AcpAdapter(Mock(), Mock(), ledger=Mock(), sessions=Mock())
    sid = adapter.handle_message({"id": 1, "method": "session/new", "params": {}})["result"]["sessionId"]
    assert adapter._sessions[sid].mode == "room"
    refused = adapter.handle_message({"id": 2, "method": "session/new", "params": {"mode": "subagent"}})
    assert "Codex credits" in refused["error"]["message"]


# --- doctor and the quota advisory ---


def _doctor(home, capsys):
    main(["--codex-home", str(home), "--json", "doctor", "--claude-desktop-dir", str(home / "none")])
    return json.loads(capsys.readouterr().out)


def test_doctor_reports_codex_credits(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    home = _make_auth_home(tmp_path)
    assert _doctor(home, capsys)["codex_credits"] == "disabled"
    root = home / ".dot_bridge"
    root.mkdir(exist_ok=True)
    (root / "managed.json").write_text(json.dumps({"settings": {"allow_codex_credits": True}}), encoding="utf-8")
    (home / "config.toml").write_text(
        '[mcp_servers.dot_bridge]\ncommand="dot_bridge"\nargs=["mcp", "--allow-codex-credits"]\n', encoding="utf-8"
    )
    assert _doctor(home, capsys)["codex_credits"] == "enabled(mcp:codex,gateway)"


def test_quota_advisory_never_suggests_a_codex_route():
    with pytest.raises(AdmissionLimit) as exc:
        require_quota({"allowed": False, "weekly_window": {"used_percent": 100, "reset_at": "soon"}})
    text = str(exc.value)
    assert "Dot credits (the default) still run" in text and "backend=" not in text


def test_skill_and_readme_state_the_ruling():
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "--allow-codex-credits" in readme and "codex_credits_disabled" in readme


def test_gateway_opt_in_keeps_the_requested_action():
    original = ["gateway", "configure", "--port", "18426", "--mode", "subagent"]
    with pytest.raises(CodexCreditsDisabledError) as refused:
        gw.gateway_settings("subagent", 18426, environ={})
    hint = refused.value.details["opt_in"]
    assert "original gateway command with" in hint
    words = [*original, hint.split()[-1]]
    args = _build_parser().parse_args(words)
    assert args.action == "configure"
    settings, _ = gw.gateway_settings(args.mode, args.port, allow_codex_credits=args.allow_codex_credits, environ={})
    assert settings.mode == "subagent" and settings.port == 18426 and settings.allow_codex_credits
