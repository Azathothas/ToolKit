# SPDX-License-Identifier: 0BSD
"""Offline regressions for #142 and combined recovery."""

import json
from pathlib import Path

import pytest
from conftest import write_auth_json
from test_g2b_managed_state import stop_marker

from dot_bridge import cli, doc_spec, documentation, env_access, gateway, hosts, post_install


@pytest.fixture
def home(isolated_env, monkeypatch):
    path = isolated_env / "codex"
    path.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(isolated_env / "second"))
    monkeypatch.setattr(hosts, "find_claude_cli", lambda _: None)
    return path


@pytest.fixture
def invoke(home, capsys):
    def run(*args, expected=0):
        code = cli.main(["--codex-home", str(home), "--json", *args])
        capture = capsys.readouterr()
        assert code == expected, capture
        return json.loads(capture.out)

    return run


MCP = ("install-mcp", "--target", "claude-code")


def test_preserve_claude_pin_and_override(invoke, tmp_path):
    invoke(*MCP, "--tool-set", "full")
    path = tmp_path / "second" / ".claude.json"
    before = path.read_bytes()
    plan = invoke(*MCP, "--dry-run")["results"][0]
    assert plan["entry"]["args"][-1] == "full" and not plan["changed"]
    assert "existing" in plan["tool_set_reason"] and "full" in plan["tool_set_reason"]
    invoke(*MCP)
    assert path.read_bytes() == before
    assert invoke(*MCP, "--tool-set", "workers")["results"][0]["changed"]


def test_default_claude_config(invoke, tmp_path):
    args = (*MCP, "--claude-config-dir", "~/.claude")
    default = tmp_path / ".claude.json"
    assert invoke(*args, "--dry-run")["results"][0]["config_path"] == str(default)
    invoke(*args)
    assert default.exists() and not (tmp_path / ".claude" / ".claude.json").exists()


def test_default_profile_cli_does_not_inherit_second_profile(invoke, tmp_path, monkeypatch):
    monkeypatch.setattr(hosts, "find_claude_cli", lambda _: {"path": "fake"})

    def add(command, *, env, **kwargs):
        assert "CLAUDE_CONFIG_DIR" not in env
        (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"dot_bridge": json.loads(command[-1])}}))

    monkeypatch.setattr(hosts.subprocess, "run", add)
    invoke(*MCP, "--claude-config-dir", str(tmp_path / ".claude"))


@pytest.mark.parametrize("command", ["install-skill", "install-mcp"])
def test_imported_block(invoke, tmp_path, command):
    profile = tmp_path / "second"
    profile.mkdir()
    global_file = tmp_path / ".claude" / "CLAUDE.md"
    global_file.parent.mkdir()
    global_file.write_text(documentation.HINT)
    local = profile / "CLAUDE.md"
    text = "@~/.claude/CLAUDE.md\n"
    local.write_text(text)
    for flags in (["--dry-run"], []):
        result = invoke(command, "--target", "claude-code", *flags)
        row = result.get("results", [result])[0]["documents"]["CLAUDE.md"]
        assert row["status"] == "imported" and row["action"] == "none"
        assert local.read_text() == text and global_file.read_text() == documentation.HINT
    assert "CLAUDE.md" not in json.loads((profile / ".dot_bridge/docs.json").read_text())


def test_bounded_imports(home):
    root = home / "profile"
    root.mkdir()

    def check():
        return documentation.inspect_docs(root, "claude-code")["CLAUDE.md"]["status"]

    (root / "CLAUDE.md").write_text("@notes.md\n")
    (home / "outside.md").write_text(documentation.HINT)
    notes = root / "notes.md"
    notes.write_text("@CLAUDE.md\n@../outside.md\n")
    assert check() == "missing"
    notes.write_text("\n".join(["@CLAUDE.md", "@nested.md", ""]))
    (root / "nested.md").write_text(documentation.HINT)
    assert check() == "imported"
    notes.write_text("@1.md\n")
    for index in range(1, 5):
        (root / f"{index}.md").write_text(f"@{index + 1}.md\n")
    (root / "5.md").write_text(documentation.HINT)
    assert check() == "missing"


def test_post_install_partial_then_force(home, invoke, monkeypatch):
    monkeypatch.setattr(post_install, "plan_codex", lambda yes: dict(action="keep", error=None, confirm=False))
    monkeypatch.setattr(post_install, "_apply_codex", lambda *a, **kw: home / "codex.exe")
    monkeypatch.setattr(post_install, "_check_sign_in", lambda *a: 0)
    monkeypatch.setattr(post_install, "_offer_cloud_update", lambda *a, **kw: 0)
    key = "skills/cg-profile/SKILL.md"
    skill = home / key
    skill.parent.mkdir(parents=True)
    edited = documentation.bundle()[key] + "private edit\n"
    skill.write_text(edited, encoding="utf-8")
    for flags in (["--dry-run"], []):
        plan = invoke("post-install", *flags, expected=1)
        row = plan["documents"][key]
        assert row["status"] == "modified" and row["action"] == "none"
        assert row["diff_summary"] == {"added": 1, "removed": 0}
        assert "private edit" not in json.dumps(plan)
        assert plan["documents"]["AGENTS.md"]["action"] == "install"
        assert plan["mcp"]["changed"] and plan["codex_cli"]
        assert skill.read_text(encoding="utf-8") == edited
        assert (home / "config.toml").exists() == (not flags)
    assert (home / "AGENTS.md").exists()
    preview = invoke("post-install", "--force", "--dry-run")
    assert preview["documents"][key]["action"] == "replace" and skill.read_text(encoding="utf-8") == edited
    row = invoke("post-install", "--force")["documents"][key]
    assert Path(row["backup_path"]).read_text(encoding="utf-8") == edited
    assert skill.read_text(encoding="utf-8") == documentation.bundle()[key]
    assert invoke("post-install")["documents"][key]["action"] == "none"


def test_document_in_another_encoding_is_an_edited_file(home, invoke, monkeypatch):
    """One file saved in a Windows code page refused the whole setup and gave no file name."""
    monkeypatch.setattr(post_install, "plan_codex", lambda yes: dict(action="keep", error=None, confirm=False))
    monkeypatch.setattr(post_install, "_apply_codex", lambda *a, **kw: home / "codex.exe")
    monkeypatch.setattr(post_install, "_check_sign_in", lambda *a: 0)
    monkeypatch.setattr(post_install, "_offer_cloud_update", lambda *a, **kw: 0)
    key = "skills/cg-profile/SKILL.md"
    skill, agents = home / key, home / "AGENTS.md"
    skill.parent.mkdir(parents=True)
    edited, own = b"my notes \x92\n", b"my rules \x92\n"
    skill.write_bytes(edited)
    agents.write_bytes(own)
    rows = invoke("post-install", expected=1)["documents"]
    assert rows[key]["status"] == "modified" and rows[key]["action"] == "none"
    assert "UTF-8" in rows["AGENTS.md"]["problem"] and rows["AGENTS.md"]["action"] == "none"
    assert rows["skills/dot-bridge/SKILL.md"]["action"] == "install"
    assert skill.read_bytes() == edited and agents.read_bytes() == own
    rows = invoke("post-install", "--force", expected=1)["documents"]
    assert Path(rows[key]["backup_path"]).read_bytes() == edited
    assert skill.read_text(encoding="utf-8") == documentation.bundle()[key]
    assert agents.read_bytes() == own


@pytest.fixture
def listener(home, monkeypatch):
    root = home / ".dot_bridge"
    root.mkdir()
    instance = "d" * 32
    (root / "managed.json").write_text(json.dumps(dict(instance=instance, port=18426, mode="worker")))
    activity = gateway.GatewayActivity(instance, root)
    activity._last_finished -= 60
    monkeypatch.setattr(gateway, "_active", lambda root: True)
    monkeypatch.setattr(gateway, "_reusable_token", lambda path: "fake")
    monkeypatch.setattr(gateway, "_probe", lambda *args: activity.snapshot())
    monkeypatch.setattr(gateway, "_stop_managed", lambda *args: pytest.fail("unconditional stop"))
    return activity


def test_gateway_activity(listener, invoke):
    with listener.request():
        status = invoke("gateway", "status", "--port", "18426")
        assert status["in_flight"] == 1 and status["idle_seconds"] == 0


def test_idle_refusals(listener, invoke, monkeypatch):
    with listener.request():
        assert not invoke("gateway", "stop", "--if-idle", "0", expected=1)["stopped"]
    assert not invoke("gateway", "stop", "--if-idle", "30", expected=1)["stopped"]
    monkeypatch.setattr(gateway, "_probe", lambda *args: True)
    assert not invoke("gateway", "stop", "--if-idle", "0", expected=1)["stopped"]


@pytest.mark.parametrize("race", [False, True])
def test_idle_stop_listener_rechecks_age(listener, invoke, monkeypatch, race):
    def wait(root, seconds):
        if race:
            with listener.request():
                pass
            listener._last_finished -= 10
        # A request is valid for two seconds. Date it anew, so a stalled test machine cannot let it expire.
        request = listener._pending.with_suffix(".idle")
        request.write_text(f"{request.read_text().split()[0]} {gateway.time.monotonic() + 1.9}")
        return listener.begin_drain()

    monkeypatch.setattr(gateway, "_wait_inactive", wait)
    result = invoke("gateway", "stop", "--if-idle", "30", expected=int(race))
    assert result["stopped"] is not race
    with listener.request() as admitted:
        assert admitted is race
    listener._last_finished -= 60
    assert not listener.begin_drain()


def test_idle_timeout_leaves_no_stop_request(listener, invoke, monkeypatch):
    monkeypatch.setattr(gateway, "_wait_inactive", lambda *args: False)
    assert not invoke("gateway", "stop", "--if-idle", "1", expected=1)["stopped"]
    assert not listener.begin_drain()
    assert not list(listener._pending.parent.glob("gateway-update-*"))


def test_idle_stop_never_overrides_another_guard(invoke):
    invoke("gateway", "stop", "--if-idle", "0", "--if-unused", expected=2)
    invoke("gateway", "stop", "--if-idle", "-1", expected=1)
    assert not invoke("gateway", "stop", "--if-idle", "0")["stopped"]


def test_recipes():
    commands = doc_spec.commands()
    assert commands["recovery status"].example == "recovery status --json"
    assert commands["recovery reconcile"].example == "recovery reconcile REF"


def test_account_cooldown_is_profile_scoped(home, invoke):
    from types import SimpleNamespace

    from dot_bridge.auth import AuthManager

    write_auth_json(home)
    manager = env_access.Environments(home, None, SimpleNamespace(auth=AuthManager(home)))
    manager.slot.dir.mkdir(parents=True)
    manager.slot.note_refused(60)
    item = manager.recovery_status()[0]
    assert item["scope"] == "cooldown"
    assert [i["ref"] for i in invoke("recovery", "status")["items"]] == [item["ref"]]
    write_auth_json(home, account_id="another")
    assert not invoke("recovery", "status")["items"]


def test_managed_status_and_recheck(home, invoke, monkeypatch):
    monkeypatch.setattr(cli.DotsBackendClient, "list_computers", lambda *a, **kw: {"items": []})
    write_auth_json(home)
    manager = env_access.Environments(home, None, None)
    slot = stop_marker(manager)
    ref = manager.recovery_status()[0]["ref"]
    marker = home / ".dot_bridge" / ("stop-" + "d" * 32)
    marker.touch()
    items = invoke("recovery", "status")["items"]
    assert any(row["ref"] == ref for row in items)
    assert any(row["cause"] == "gateway_marker" for row in items)
    assert slot.holder()
    assert invoke("recovery", "reconcile", ref)["released"] == [ref]
    assert not slot.holder() and marker.exists()
    stop_marker(manager)
    assert invoke("recovery", "reconcile", ref, expected=1)["status"] == "still_fenced"
    assert slot.holder()
