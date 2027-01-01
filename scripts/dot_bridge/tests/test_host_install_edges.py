# SPDX-License-Identifier: 0BSD
"""Skill freshness, forced replacement, linked skills, Claude uninstall shape and doctor scope.

Every case runs against temporary folders; nothing reads or writes a real host.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from pathlib import Path

import pytest
from conftest import pe_header, write_auth_json

from dot_bridge import hosts
from dot_bridge.cli import main as cli_main
from dot_bridge.errors import ValidationError
from dot_bridge.hosts import (
    claude_code_dirs,
    claude_host_dir,
    install_claude,
    install_skill,
    skill_advisories,
    skill_status,
)
from dot_bridge.profiles import resolve_profile
from dot_bridge.quota_cache import load_preflight, store_preflight

STALE = "---\nname: dot-bridge\n---\nold text\n"


def _link_dir(link: Path, target: Path) -> None:
    """A directory junction on Windows (no privilege needed), a symlink elsewhere."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _skill(root: Path) -> Path:
    return root / "skills" / "dot-bridge" / "SKILL.md"


def test_fresh_install_then_nothing_to_do(tmp_path):
    first = install_skill(tmp_path, "codex", None, False)
    assert first["action"] == "install" and first["skill_current"] and first["backup_path"] is None
    again = install_skill(tmp_path, "codex", None, False)
    assert again["action"] == "none" and not again["changed"]


def test_a_differing_copy_needs_force_and_the_dry_run_says_so_exactly(tmp_path):
    dest = _skill(tmp_path)
    dest.parent.mkdir(parents=True)
    dest.write_text(STALE)
    for dry in (True, False):
        with pytest.raises(ValidationError, match="--force"):
            install_skill(tmp_path, "codex", None, dry)
    plan = install_skill(tmp_path, "codex", None, True, force=True)
    assert (plan["action"], plan["changed"], plan["backup"], plan["backup_path"]) == ("replace", True, True, None)
    assert dest.read_text() == STALE
    done = install_skill(tmp_path, "codex", None, False, force=True)
    assert {k: done[k] for k in ("action", "changed", "backup")} == {
        k: plan[k] for k in ("action", "changed", "backup")
    }
    assert Path(done["backup_path"]).read_text() == STALE
    assert done["skill_current"] and dest.read_text(encoding="utf8") == hosts.SKILL.read_text(encoding="utf8")


def test_uninstall_force_removes_a_differing_copy_after_a_backup(tmp_path):
    dest = _skill(tmp_path)
    dest.parent.mkdir(parents=True)
    dest.write_text(STALE)
    with pytest.raises(ValidationError, match="--force"):
        install_skill(tmp_path, "codex", None, False, uninstall=True)
    assert dest.read_text() == STALE
    done = install_skill(tmp_path, "codex", None, False, uninstall=True, force=True)
    assert done["action"] == "uninstall" and not done["skill_installed"]
    assert Path(done["backup_path"]).read_text() == STALE and not dest.exists()


def test_a_linked_skill_reports_its_target_and_force_refreshes_the_target(tmp_path):
    shared = tmp_path / "agents" / "skills" / "dot-bridge"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").write_text(STALE)
    claude = tmp_path / "claude"
    (claude / "skills").mkdir(parents=True)
    _link_dir(claude / "skills" / "dot-bridge", shared)
    status = skill_status(_skill(claude))
    assert status["skill_linked"] and status["skill_installed"] and status["skill_current"] is False
    assert Path(status["skill_link_target"]).resolve() == (shared / "SKILL.md").resolve()
    with pytest.raises(ValidationError, match="--force"):
        install_skill(tmp_path, "claude-code", claude, False)
    done = install_skill(tmp_path, "claude-code", claude, False, force=True)
    assert done["action"] == "refresh-link-target" and done["skill_current"] and done["linked"]
    assert (shared / "SKILL.md").read_text(encoding="utf8") == hosts.SKILL.read_text(encoding="utf8")
    assert Path(done["backup_path"]).parent.resolve() == shared.resolve()
    assert Path(done["backup_path"]).read_text() == STALE
    with pytest.raises(ValidationError, match="--detach-link"):
        install_skill(tmp_path, "claude-code", claude, False, uninstall=True, force=True)


def test_doctor_advises_each_stale_host_with_its_repair_command(tmp_path):
    shared = tmp_path / "agents" / "dot-bridge"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").write_text(STALE)
    linked = tmp_path / "linked"
    (linked / "skills").mkdir(parents=True)
    _link_dir(linked / "skills" / "dot-bridge", shared)
    local = tmp_path / "local"
    _skill(local).parent.mkdir(parents=True)
    _skill(local).write_text(STALE)
    current = tmp_path / "current"
    install_skill(tmp_path, "claude-code", current, False)
    rows = hosts.inspect_hosts(tmp_path, [linked, local, current], None, False, environ={})
    notes = skill_advisories(rows)
    assert len(notes) == 2
    assert any(str(shared / "SKILL.md").lower() in n.lower() and "through link" in n for n in notes)
    assert any(f'--claude-config-dir "{local}" --force' in n for n in notes)
    assert rows["claude-desktop"]["skill_supported"] is False


def test_doctor_inspects_only_given_dirs_and_the_current_config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in ("a", "b"):
        (tmp_path / "claude-profiles" / name / ".claude").mkdir(parents=True)
    given = tmp_path / "given"
    current = tmp_path / "current"
    assert claude_code_dirs([given], environ={}) == [given]
    assert claude_code_dirs([given], environ={"CLAUDE_CONFIG_DIR": str(current)}) == [given, current]
    assert claude_code_dirs([current], environ={"CLAUDE_CONFIG_DIR": str(current)}) == [current]
    everything = claude_code_dirs([], all_profiles=True, environ={})
    assert everything == [
        tmp_path / "claude-profiles" / "a" / ".claude",
        tmp_path / "claude-profiles" / "b" / ".claude",
        None,
    ]


def test_one_folder_name_per_target():
    folder = Path("chat")
    assert claude_host_dir("claude-desktop", None, folder) == (folder, [])
    alias, notes = claude_host_dir("claude-desktop", folder, None)
    assert alias == folder and "deprecated" in notes[0]
    with pytest.raises(ValidationError):
        claude_host_dir("claude-desktop", Path("x"), Path("y"))
    with pytest.raises(ValidationError, match="--claude-config-dir"):
        claude_host_dir("claude-code", None, folder)


def _ctx(tmp_path):
    return resolve_profile(codex_home=tmp_path)


@pytest.fixture
def no_claude_cli(monkeypatch):
    monkeypatch.setattr("dot_bridge.hosts.shutil.which", lambda _: None)


def _cycle(tmp_path, *, edit=None, reinstall=False):
    ctx = _ctx(tmp_path)
    install_claude(ctx, "claude-desktop", tmp_path, "user", "workers", False, False)
    if reinstall:
        install_claude(ctx, "claude-desktop", tmp_path, "user", "full", False, False)
    path = tmp_path / "claude_desktop_config.json"
    if edit:
        doc = json.loads(path.read_text())
        doc.update(edit)
        path.write_text(json.dumps(doc, indent=2) + "\n")
    install_claude(ctx, "claude-desktop", tmp_path, "user", "workers", True, False)
    return path


def test_uninstall_drops_the_servers_key_it_created_and_keeps_the_newline(tmp_path, no_claude_cli):
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b'{"a": 1}')
    _cycle(tmp_path, edit={"b": 2})
    assert json.loads(path.read_text()) == {"a": 1, "b": 2}
    assert path.read_bytes().endswith(b"\n")  # The intervening edit added it.
    assert not (tmp_path / ("claude_desktop_config.json" + hosts.INSTALL_RECORD_SUFFIX)).exists()


def test_uninstall_keeps_a_servers_key_the_user_had(tmp_path, no_claude_cli):
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b'{"mcpServers": {}}\n')
    _cycle(tmp_path, edit={"b": 2}, reinstall=True)
    assert json.loads(path.read_text()) == {"mcpServers": {}, "b": 2}
    assert path.read_bytes().endswith(b"\n")


def test_a_reinstall_keeps_the_first_install_record(tmp_path, no_claude_cli):
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b'{"a": 1}\n')
    _cycle(tmp_path, edit={"b": 2}, reinstall=True)
    assert json.loads(path.read_text()) == {"a": 1, "b": 2}


def test_uninstall_restores_exact_bytes_and_removes_a_file_it_created(tmp_path, no_claude_cli):
    path = tmp_path / "claude_desktop_config.json"
    original = b'{\r\n  "a": 1\r\n}'
    path.write_bytes(original)
    _cycle(tmp_path)
    assert path.read_bytes() == original
    path.unlink()
    _cycle(tmp_path)
    assert not path.exists()


def test_the_claude_cli_path_is_finished_the_same_way(tmp_path, monkeypatch):
    """When `claude mcp` writes the file, the installer still applies the recorded shape."""
    path = tmp_path / ".claude.json"
    path.write_bytes(b'{"a": 1}')
    executable = tmp_path / "claude.exe"
    executable.write_bytes(pe_header())
    executable.chmod(0o755)
    monkeypatch.setattr("dot_bridge.hosts.shutil.which", lambda _: str(executable))

    def fake_claude(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0)
        doc = json.loads(path.read_text())
        if command[2] == "add-json":
            doc.setdefault("mcpServers", {})[command[-2]] = json.loads(command[-1])
        else:
            doc["mcpServers"].pop(command[-1])
        path.write_text(json.dumps(doc, indent=2) + "\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("dot_bridge.hosts.subprocess.run", fake_claude)
    ctx = _ctx(tmp_path)
    install_claude(ctx, "claude-code", tmp_path, "user", "workers", False, False)
    install_claude(ctx, "claude-code", tmp_path, "user", "workers", True, False)
    assert path.read_bytes() == b'{"a": 1}'


@pytest.mark.parametrize("before", [None, b'{\n\t"migrationVersion": 11,\n\t"autoUpdates": false,\n\t"mine": 1.0\n}'])
@pytest.mark.parametrize("loses", [False, True])
def test_the_claude_cli_may_change_settings_of_its_own(tmp_path, monkeypatch, before, loses):
    """Claude Code 2.1.352 on a computer where it never ran, and with the file of an older version. Both installs ended
    with "verification failed", although the entry was there."""
    path = tmp_path / ".claude.json"
    if before:
        other = {"mcpServers": {"other": {"command": "x"}}}
        path.write_bytes(before[:-2] + b',\n\t"mcpServers": ' + json.dumps(other["mcpServers"]).encode() + b"\n}")
    executable = tmp_path / "claude.exe"
    executable.write_bytes(pe_header())
    executable.chmod(0o755)
    monkeypatch.setattr("dot_bridge.hosts.shutil.which", lambda _: str(executable))

    def fake_claude(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0)
        doc = json.loads(path.read_text()) if path.exists() else {"firstStartVersion": "2.1.352"}
        doc.pop("autoUpdates", None)
        doc["migrationVersion"] = 15
        servers = doc.setdefault("mcpServers", {})
        if command[2] == "add-json":
            servers[command[-2]] = json.loads(command[-1])
        else:
            servers.pop(command[-1])
        if loses:
            servers.pop("other", None) or servers.pop("dot_bridge", None)
        path.write_text(json.dumps(doc, indent=2) + "\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("dot_bridge.hosts.subprocess.run", fake_claude)
    ctx = _ctx(tmp_path)
    if loses:  # A server that is missing afterwards is no setting of the client.
        with pytest.raises(ValidationError, match="verification failed"):
            install_claude(ctx, "claude-code", tmp_path, "user", "workers", False, False)
        return
    install_claude(ctx, "claude-code", tmp_path, "user", "workers", False, False)
    doc = json.loads(path.read_bytes())
    assert doc["mcpServers"]["dot_bridge"]["args"] and doc["migrationVersion"] == 15 and "autoUpdates" not in doc
    install_claude(ctx, "claude-code", tmp_path, "user", "workers", True, False)
    doc = json.loads(path.read_bytes())
    assert "dot_bridge" not in doc.get("mcpServers", {}) and doc["migrationVersion"] == 15
    if before:
        assert doc["mcpServers"] == other["mcpServers"] and b'\n\t"mine": 1.0' in path.read_bytes()


CLIENT_WRITES = {
    # What a later version of the client may write for itself.
    "a setting": (True, lambda doc, ours: doc.update(nextVersionSetting={"a": [1]})),
    "a server of its own": (True, lambda doc, ours: doc["mcpServers"].update(builtin={"type": "sdk"})),
    "another server in a new form": (True, lambda doc, ours: doc["mcpServers"]["other"].update(type="stdio")),
    "a project": (True, lambda doc, ours: doc.update(projects={"/work": {"mcpServers": {}, "allowedTools": []}})),
    "a note in our entry": (True, lambda doc, ours: ours.update(addedAt=5, enabled=True, env={})),
    # What is wrong with our entry, or was lost.
    "another program": (False, lambda doc, ours: ours.update(command="other")),
    "another argument": (False, lambda doc, ours: ours["args"].append("--more")),
    "no arguments": (False, lambda doc, ours: ours.pop("args")),
    "an environment": (False, lambda doc, ours: ours.update(env={"A": "b"})),
    "an address": (False, lambda doc, ours: ours.update(url="http://localhost")),
    "turned off in the entry": (False, lambda doc, ours: ours.update(disabled=True)),
    "not enabled": (False, lambda doc, ours: ours.update(enabled=False)),
    "turned off in a project": (
        False,
        lambda doc, ours: doc.update(projects={"/work": {"disabledMcpServers": ["dot_bridge"]}}),
    ),
    "our entry is gone": (False, lambda doc, ours: doc["mcpServers"].pop("dot_bridge")),
    "another server is gone": (False, lambda doc, ours: doc["mcpServers"].pop("other")),
}


@pytest.mark.parametrize("case", CLIENT_WRITES)
def test_only_our_entry_is_compared_after_the_client_wrote(tmp_path, monkeypatch, case):
    accepted, write = CLIENT_WRITES[case]
    path = tmp_path / ".claude.json"
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    executable = tmp_path / "claude.exe"
    executable.write_bytes(pe_header())
    executable.chmod(0o755)
    monkeypatch.setattr("dot_bridge.hosts.shutil.which", lambda _: str(executable))

    def fake_claude(command, **kwargs):
        if command[1:] != ["--version"]:
            doc = json.loads(path.read_text())
            ours = doc["mcpServers"]["dot_bridge"] = json.loads(command[-1])
            write(doc, ours)
            path.write_text(json.dumps(doc))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("dot_bridge.hosts.subprocess.run", fake_claude)
    if not accepted:
        with pytest.raises(ValidationError, match="verification failed"):
            install_claude(_ctx(tmp_path), "claude-code", tmp_path, "user", "workers", False, False)
        return
    install_claude(_ctx(tmp_path), "claude-code", tmp_path, "user", "workers", False, False)
    doc = json.loads(path.read_bytes())
    ours = doc["mcpServers"]["dot_bridge"]
    assert ours["args"][-1] == "mcp" and "other" in doc["mcpServers"]
    again = json.loads(path.read_bytes())
    write(again, again["mcpServers"]["dot_bridge"])
    assert again == doc  # The writing of the client is still there.


def test_the_client_may_remove_the_empty_list_of_servers(tmp_path, monkeypatch):
    path = tmp_path / ".claude.json"
    path.write_text('{"theme": "dark"}')
    executable = tmp_path / "claude.exe"
    executable.write_bytes(pe_header())
    executable.chmod(0o755)
    monkeypatch.setattr("dot_bridge.hosts.shutil.which", lambda _: str(executable))

    def fake_claude(command, **kwargs):
        if command[1:] != ["--version"]:
            doc = json.loads(path.read_text())
            if command[2] == "add-json":
                doc["mcpServers"] = {command[-2]: json.loads(command[-1])}
            else:
                del doc["mcpServers"]
            path.write_text(json.dumps(doc))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("dot_bridge.hosts.subprocess.run", fake_claude)
    install_claude(_ctx(tmp_path), "claude-code", tmp_path, "user", "workers", False, False)
    install_claude(_ctx(tmp_path), "claude-code", tmp_path, "user", "workers", True, False)
    assert json.loads(path.read_bytes()) == {"theme": "dark"}


def test_install_mcp_cli_takes_the_chat_folder_by_its_canonical_name(tmp_path, capsys, no_claude_cli):
    write_auth_json(tmp_path)
    base = ["--codex-home", str(tmp_path), "install-mcp", "--target", "claude-desktop", "--dry-run", "--json"]
    assert cli_main([*base, "--claude-desktop-dir", str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)["results"][0]
    assert result["config_path"].endswith("claude_desktop_config.json") and "deprecations" not in result
    assert cli_main([*base, "--claude-config-dir", str(tmp_path)]) == 0
    assert "deprecated" in json.loads(capsys.readouterr().out)["results"][0]["deprecations"][0]
    code = ["--codex-home", str(tmp_path), "install-mcp", "--target", "claude-code", "--dry-run", "--json"]
    assert cli_main([*code, "--claude-desktop-dir", str(tmp_path)]) == 1


def _exhausted(reset: str) -> dict:
    window = {"used_percent": 100, "reset_at": reset, "window_seconds": 18000}
    return {"source": "wham_usage", "allowed": False, "limit_reached": True, "five_hour_window": window}


def test_doctor_gives_a_cached_quota_advisory_and_stays_ok(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    write_auth_json(tmp_path)
    reset = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store_preflight(tmp_path, _exhausted(reset))
    assert load_preflight(tmp_path)["preflight"]["limit_reached"] is True
    assert cli_main(["--codex-home", str(tmp_path), "doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True and doc["codex_quota"]["cached"] is True
    assert any(reset in a and "Cached quota" in a for a in doc["advisories"])
    assert not any(k.startswith("claude-code") for k in doc["hosts"])
    past = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store_preflight(tmp_path, _exhausted(past))
    assert cli_main(["--codex-home", str(tmp_path), "doctor", "--json"]) == 0
    assert any("has passed" in a for a in json.loads(capsys.readouterr().out)["advisories"])


def test_uninstall_keeps_the_editors_added_final_newline(tmp_path, no_claude_cli):
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b'{"mcpServers": {"keep": {}}}')
    _cycle(tmp_path, edit={"b": 2})
    assert json.loads(path.read_text()) == {"mcpServers": {"keep": {}}, "b": 2}
    assert path.read_bytes().endswith(b"\n")  # The intervening edit added it.


def test_reinstall_keeps_existing_mcp_options(tmp_path, no_claude_cli):
    ctx = _ctx(tmp_path)
    install = lambda tool_set: install_claude(ctx, "claude-code", tmp_path, "user", tool_set, False, False)
    install("full")
    path = tmp_path / ".claude.json"
    doc = json.loads(path.read_text())
    doc["mcpServers"]["dot_bridge"]["args"].extend(["--allow-codex-credits", "--default-effort=high"])
    path.write_text(json.dumps(doc))
    args = install("compute")["entry"]["args"]
    assert args.count("--allow-codex-credits") == 1 and "--default-effort=high" in args
    assert args[args.index("--tool-set") + 1] == "compute" and "full" not in args
    assert not install("compute")["changed"]


def test_doctor_identifies_obsolete_approval_rules(tmp_path, capsys):
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    old = "mcp__dot_bridge__agent_wait"
    settings.write_text(json.dumps({"permissions": {"allow": [old, "unrelated private rule"]}}))
    cli_main(["--codex-home", str(tmp_path), "doctor", "--local-only", "--json"])
    notes = json.loads(capsys.readouterr().out)["advisories"]
    assert any(old in note and "mcp__dot_bridge__worker_wait" in note for note in notes)
    assert "unrelated private rule" not in str(notes)
