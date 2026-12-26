# SPDX-License-Identifier: 0BSD
import json
import tomllib

import pytest
from test_desktop_acceptance import FakeRpc

from dot_bridge import acceptance, install_mcp
from dot_bridge.cli import main


def test_no_gateway_keeps_implicit_openai_during_setup(tmp_path, monkeypatch, capsys):
    home = tmp_path / "polaris"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('model = "my-model"\n')
    from types import SimpleNamespace

    cloud = []
    monkeypatch.setattr("dot_bridge.auth.load_auth_file", lambda home: SimpleNamespace(account_id="fixture"))
    monkeypatch.setattr("dot_bridge.gateway._spawn_child", lambda argv, *args: cloud.append(argv))
    args = ["--codex-home", str(home), "setup-profile", "--default-effort", "xhigh", "--json"]
    for flags in (["--dry-run"], [], []):
        assert main(args + flags) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["backend"] == "codex"
        assert result["changes"] == (["MCP", "skill", "AGENTS.md"] if len(cloud) < 2 else [])
        if flags:
            assert not cloud and not result["catalog_pending"]
            assert any("cloud prerequisites" in notice for notice in result["notices"])
            assert list(home.iterdir()) == [config]
    assert len(cloud) == 2 and all("--background" in argv and "--port" not in argv for argv in cloud)
    cfg = tomllib.loads(config.read_text())
    mcp = cfg.pop("mcp_servers")["dot_bridge"]
    assert cfg == {"model": "my-model"}
    assert mcp["args"][-2:] == ["--default-effort", "xhigh"]
    assert mcp["required"]
    assert (home / "skills/dot-bridge/SKILL.md").is_file()
    assert (home / "AGENTS.md").read_text().count("worker_spawn") == 1


def test_codex_required_policy_survives_setup_and_reinstall(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    base = ["--codex-home", str(tmp_path), "install-mcp", "--json"]
    for flags, required in (([], True), (["--no-required"], False), ([], False), (["--required"], True)):
        assert main(base + flags) == 0
        assert json.loads(capsys.readouterr().out)["results"][0]["entry"]["required"] is required
        install_mcp.setup_profile(tmp_path)
        cfg = tomllib.loads((tmp_path / "config.toml").read_text())
        assert cfg["mcp_servers"]["dot_bridge"]["required"] is required
    assert main(base + ["--target", "claude-code", "--required"]) == 1


@pytest.mark.parametrize(
    "attempts,success",
    [(["skip", "ok"], True), (["skip", "skip"], False), (["ok"], True), (["bad"], False), (["failed"], False)],
)
def test_live_shell_retries_only_a_no_tool_answer(tmp_path, monkeypatch, attempts, success):
    monkeypatch.setattr(acceptance.secrets, "token_hex", lambda n: "marker")
    events = []
    for kind in attempts:
        if kind in ("ok", "bad"):
            cmd = {"type": "commandExecution", "command": "echo accmarker", "exitCode": int(kind == "bad")}
            events.append({"method": "item/completed", "params": {"item": cmd}})
        events.append({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "accmarker"}}})
        status = "failed" if kind == "failed" else "completed"
        events.append({"method": "turn/completed", "params": {"turn": {"status": status}}})
    rpc = FakeRpc({"thread/start": {"thread": {"id": "scratch"}, "modelProvider": "dot_bridge"}}, events)
    report = acceptance.Report()
    acceptance._desktop_turn(report, rpc, tmp_path, tmp_path, model="test", effort="low", timeout=1)
    check = next(c for c in report.checks if c.check == "live_tool_turn")
    assert check.ok is success
    assert f"attempts={len(attempts)}" in check.detail
    prompts = [p["input"][0]["text"] for m, p in rpc.sent if m == "turn/start"]
    assert len(prompts) == len(attempts) + 1
    assert all("MUST invoke the shell tool" in p for p in prompts[:-1])
