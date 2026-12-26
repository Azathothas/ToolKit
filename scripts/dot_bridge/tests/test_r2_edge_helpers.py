# SPDX-License-Identifier: 0BSD
import json
from unittest.mock import Mock

import pytest

from dot_bridge import mcp_probe, remote_mcp, watch_codex
from dot_bridge.errors import ValidationError


@pytest.mark.parametrize("as_json", [False, True])
def test_private_commands(tmp_path, capsys, as_json):
    log = tmp_path / "events"
    commands = [
        "curl -u alice:dummy",
        "curl -u'alice:dummy word'",
        'curl --user="a:dummy"',
        "cmdkey /pass:dummy",
        "sh -c 'curl --user a:dummy",
    ]
    log.write_text(
        "\n".join(
            json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": c}}) for c in commands
        )
    )
    watch_codex.watch([log], once=True, as_json=as_json)
    out = capsys.readouterr().out
    assert "dummy" not in out and len(out.splitlines()) == len(commands)


def test_rotation(tmp_path):
    first, second = tmp_path / "old", tmp_path / "new"
    first.write_text('{"type":"error","message":"old"}\n')
    second.write_text('{"type":"error","message":"new"}\n{"type":"error","message":"end"}\n')
    path = Mock()
    path.open.side_effect = [first.open("rb"), second.open("rb")]
    path.stat.side_effect = second.stat
    stream = watch_codex.Stream(path)
    assert list(stream.read(False)) == ["ERROR old"]
    assert list(stream.read(False)) == ["ERROR new", "ERROR end"]


@pytest.mark.parametrize("base", ["http://127.0.0.1", "http://[::1]", "http://localhost", "https://probe.invalid"])
def test_probe_destinations(tmp_path, monkeypatch, base):
    token = tmp_path / "token"
    token.write_text("dummy")
    monkeypatch.setattr(mcp_probe, "_inspect", lambda *_: {})
    assert mcp_probe.probe(base + "/mcp", token, spawn=False) == {}
    with pytest.raises(ValidationError, match="HTTPS"):
        mcp_probe.probe("http://probe.invalid/mcp", tmp_path / "absent", spawn=False)


def test_dedicated_bearers(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_mcp, "_port_free", lambda _: True)
    plans = [remote_mcp.plan(tmp_path, target, 18444, prepare=True) for target in ("a@one", "b@one", "a@two", "a@one")]
    assert len({p["serve"] for p in plans}) == 3
    assert plans[-1]["token_status"] == "no change"
    assert len({p.read_bytes() for p in (tmp_path / ".dot_bridge").glob("*.token")}) == 3


@pytest.mark.parametrize("mode", ["lost", "pending", "forever", "collision"])
def test_reconcile_probe(monkeypatch, mode):
    monkeypatch.setattr(mcp_probe.time, "sleep", lambda _: None)
    attempts = []
    closes = []

    def tool(action, **args):
        if action == "worker_spawn":
            attempts.append(args)
            if mode == "lost" and len(attempts) == 1:
                raise ValidationError("lost reply")
            if mode == "collision":
                raise ValidationError("name in use")
            return {"status": "running", "name": args["name"]}
        if action == "worker_close":
            closes.append(args)
            if len(closes) == 1 or mode == "forever":
                return {"status": "stopping", "remote_archive": "pending"}
            return {"status": "closed", "remote_archive": "confirmed"}
        if action == "worker_wait":
            return {"ready": [{"name": args["names"][0]}]}
        return {"status": "completed", "text": "REMOTE_OK"}

    peer = Mock(tool=tool, progress=0)
    if mode in ("forever", "collision"):
        with pytest.raises(ValidationError, match="cleanup|name in use"):
            mcp_probe._spawn(peer)
    else:
        assert mcp_probe._spawn(peer)["archive"] == "confirmed"
    if mode == "lost":
        assert len(attempts) == 2 and attempts[0] == attempts[1] and attempts[0]["request_key"]
    if mode == "collision":
        assert not closes
    else:
        assert 2 <= len(closes) <= 20


def test_probe_spec_comparison(monkeypatch):
    from dot_bridge import agent_spec

    monkeypatch.setattr(agent_spec, "skill_stamp", lambda: "a" * 12)
    for stamp, expected in (("b" * 12, False), ("a" * 12, True), ("invalid", None)):
        peer = Mock()
        peer.client.headers = {}
        peer.request.side_effect = [
            {"protocolVersion": "2025-06-18", "serverInfo": {"server_version": "1.0+" + stamp}},
            {},
            {"tools": []},
        ]
        report = mcp_probe._inspect(peer, False)
        assert report["skill_matches_server"] is expected
        if expected is None:
            assert "invalid" not in json.dumps(report)


@pytest.mark.parametrize("name", ["worker_wait", "worker_result"])
def test_offline_bootstrap_display(tmp_path, monkeypatch, name):
    from dot_bridge import cli
    from dot_bridge.agents import AgentTeam
    from dot_bridge.profiles import resolve_profile

    def result(team, action, args, ctx):
        setup = {
            "bootstrap": {
                "state": "no_install_script",
                "error_code": "cloud_env_config_error",
                "detail": "The environment has no install script to run.",
            },
            "session_start": {"state": "failed", "error_code": "other"},
        }
        item = {"name": "sample", "status": "completed", "environment_setup": setup}
        return {"ready": [item]} if action == "wait" else item

    monkeypatch.setattr(AgentTeam, "call", result)
    dispatcher = cli.McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="workers")
    try:
        msg = {
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": {"names": ["sample"]} if name == "worker_wait" else {"name": "sample"},
            },
        }
        reply = dispatcher.handle_message(msg)["result"]
        assert "cloud_env_config_error" not in json.dumps(reply)
        data = reply["structuredContent"]
        setup = (data["ready"][0] if name == "worker_wait" else data)["environment_setup"]
        assert setup["bootstrap"] == {"state": "skipped", "reason": "no_install_script"}
        assert setup["session_start"]["error_code"] == "other"
    finally:
        dispatcher.close()
