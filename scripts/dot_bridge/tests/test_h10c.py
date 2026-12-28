# SPDX-License-Identifier: 0BSD
import json
import os
import re
import subprocess
from pathlib import Path
from shutil import which

import pytest
from test_h6_update import update as update

from dot_bridge import hosts, update_clients, updater


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    from dot_bridge import install_mcp

    # repair normally runs in a child interpreter.
    monkeypatch.setattr(install_mcp, "installed_command", install_mcp.installed_command)
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-profiles/good/.claude"))
    launcher = home / "dot_bridge.exe"

    def profile(name, bound=None, command=None):
        root = tmp_path / "claude-profiles" / name / ".claude"
        root.mkdir(parents=True)
        entry = {
            "command": command or str(home / "old/dot_bridge.exe"),
            "args": ["--codex-home", str(bound or home), "mcp", "--tool-set", "full"],
        }
        (root / ".claude.json").write_text(json.dumps({"mcpServers": {"dot_bridge": entry}}))
        return root

    def repair(apply=True):
        return update_clients.repair([str(home)], str(launcher), apply, True, False)

    return home, profile, repair


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_outside_binding(profiles):
    home, profile, repair = profiles
    other = profile("other", home.parent / "outside")
    before = snapshot(other)
    assert repair()[str(other)]["skipped"] == "other_codex_home"
    assert snapshot(other) == before


@pytest.mark.parametrize("case", ["json", "bare", "path", "cli", "import", "record", "effort"])
def test_unusual_profile(profiles, monkeypatch, case):
    home, profile, repair = profiles
    good = profile("good")
    root = profile("a", home.as_posix() + "/." if case == "path" else home, "dot_bridge" if case == "bare" else None)
    config = root / ".claude.json"
    if case == "json":
        config.write_bytes(b"{")
    elif case == "cli":

        def broken(_):
            raise ValueError("claude --version failed")

        monkeypatch.setattr(hosts, "find_claude_cli", broken)
    elif case == "import":
        source = home.parent / ".claude/CLAUDE.md"
        source.parent.mkdir()
        source.write_text("<!-- dot_bridge:begin -->\nolder guidance\n<!-- dot_bridge:end -->\n")
        (root / "CLAUDE.md").write_text("@~/.claude/CLAUDE.md\n")
    elif case == "record":
        record = home / ".dot_bridge/claude-profiles/broken.json"
        record.parent.mkdir(parents=True)
        record.write_text("null")
    elif case == "effort":
        data = json.loads(config.read_bytes())
        data["mcpServers"]["dot_bridge"]["args"].extend(["--default-effort", "future"])
        config.write_text(json.dumps(data))
    before = snapshot(root)
    for apply in (False, True):
        report = repair(apply)
        assert "error" not in report[str(good)]
        row = report[str(root)]
        if case in ("json", "import"):
            assert row["error"] and str(home) in row["repair"]
            if case == "import":
                assert row["documents"]["CLAUDE.md"]["problem"]
            assert snapshot(root) == before
        else:
            assert "error" not in row
        if case == "record":
            assert report[str(record)]["error"] and "update" in report[str(record)]["repair"]
    if case == "effort":
        assert json.loads(config.read_bytes())["mcpServers"]["dot_bridge"]["args"][-1] == "future"
    assert (good / "CLAUDE.md").is_file()


@pytest.mark.parametrize("outside_profile", [False, True])
def test_unmanaged_skills(profiles, outside_profile):
    home, profile, repair = profiles
    root = profile("good")
    repo = profile("outside", home.parent / "another-codex") if outside_profile else home.parent / "repo"
    target = repo / "skills"
    skill = target / "dot-bridge/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"edited")
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", root / "skills", target], check=True)
    else:
        (root / "skills").symlink_to(target, target_is_directory=True)
    before = snapshot(repo)
    for apply in (False, True):
        row = repair(apply)[str(root)]["documents"]["skills/dot-bridge/SKILL.md"]
        assert row["shared"] and "unmanaged" in row["problem"].lower() and str(target) in row["problem"]
        assert snapshot(repo) == before


def test_current_folder_wrapper(update, tmp_path, monkeypatch):
    args, _, _, launcher = update
    args.dry_run = True
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    shim = cwd / ("dot_bridge.cmd" if os.name == "nt" else "dot_bridge")
    shim.touch(mode=0o755)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", "relative", str(cwd), str(launcher.parent)]))
    import shutil

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(updater, "launcher_info", lambda path: pytest.fail(f"executed {path}"))
    updater.update_release(args)
    assert Path(updater.path_launcher()).resolve() == launcher.resolve()


def test_the_step_after_0115_is_in_one_document():
    root = Path(__file__).resolve().parents[3]
    manual = (root / "scripts/dot_bridge/README.md").read_text(encoding="utf-8")
    assert manual.count("Upgrading from 0.1.15?") == 1 and "older custom Claude profiles" in manual
    others = [root / "scripts/cg_profile/README.md", *root.glob("skills/*/SKILL.md")]
    assert len(others) > 5
    assert not [p for p in others if "0.1.15" in p.read_text(encoding="utf-8")]


def test_install_paragraph():
    from dot_bridge.docs import release_install

    paragraph = release_install({"bridge.tag": "v1"})
    assert "Preview the upgrade and repairs" in paragraph
    assert "For a checkout" in paragraph
    assert "ModuleNotFoundError" in paragraph and "Connection closed" in paragraph
    for block in paragraph.split("\n\n"):
        sentences = re.split(r"(?<=[.!?])\s+", block)
        assert len(sentences) <= 6
        assert all(len(sentence.split()) < 12 for sentence in sentences)


def test_profile_failure_summary(update, monkeypatch):
    args, _, _, _ = update
    monkeypatch.setattr(updater, "clients", lambda *a, **kw: {"bad": {"error": "invalid", "repair": "retry"}})
    for dry_run in (True, False):
        args.dry_run = dry_run
        result = updater.update_release(args)
        assert result["profile_errors"] == 1 and result["error"]
        if not dry_run:
            assert result["path_version"] == "2.0.0"

    from dot_bridge import cli

    assert cli.main(["--codex-home", str(args.codex_home), "update", "--dry-run", "--json"]) == 1


def test_removed_claude_guidance(profiles):
    _, profile, repair = profiles
    root = profile("good")
    repair()
    hint = root / "CLAUDE.md"
    hint.write_bytes(b"my instructions")
    for apply in (False, True, True):
        row = repair(apply)[str(root)]["documents"]["CLAUDE.md"]
        assert row["action"] == "none"
        assert hint.read_bytes() == b"my instructions"


def test_concurrent_config_edit(profiles, monkeypatch):
    from dot_bridge import fileio

    _, profile, repair = profiles
    root = profile("good")
    config = root / ".claude.json"
    replace = fileio.atomic_replace
    edited = b'{"user":"concurrent edit"}'

    def concurrent(src, dst, **options):
        if dst == config:
            config.write_bytes(edited)
        return replace(src, dst, **options)

    monkeypatch.setattr(fileio, "atomic_replace", concurrent)
    row = repair()[str(root)]
    assert "changed during repair" in row["error"]
    assert config.read_bytes() == edited
    assert not (root / "skills").exists()


def test_legacy_plan_preserves_entry(profiles, monkeypatch):
    _, profile, repair = profiles
    root = profile("good")
    config = root / ".claude.json"
    doc = json.loads(config.read_bytes())
    entry = doc["mcpServers"]["dot_bridge"]
    entry.update(env={"EXAMPLE": "local"}, custom="kept")
    entry["args"].append("--allow-codex-credits")
    config.write_text(json.dumps(doc))
    monkeypatch.setattr(hosts, "install_claude", lambda *args: None)
    row = repair()[str(root)]
    assert row["mcp"] == "updated" and row["mcp_changed"]
    new = json.loads(config.read_bytes())["mcpServers"]["dot_bridge"]
    assert new == dict(entry, command=str(root.parents[2] / "codex/dot_bridge.exe"))


def test_monthly_pricing_evidence(tmp_path, monkeypatch):
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.usage_sources import monthly_dot_estimate

    ledger = AnalyticsLedger(tmp_path)
    fields = dict(profile="test", model="gpt-6-sol", plane="dot_worker")
    ledger.record_turn(**fields, status="refused", submission_id="refused")
    ledger.record_turn(**fields, status="completed", submission_id="priced", usage={"input_tokens": 300000})
    result = monthly_dot_estimate(tmp_path)
    assert result["status"] == "estimated" and result["rows_without_tier_evidence"] == 1
    ledger.record_turn(**fields, status="failed", submission_id="started-remotely", turn_id="remote")
    assert monthly_dot_estimate(tmp_path)["status"] == "partial"
    monkeypatch.setenv("DOT_BRIDGE_PRICING_BASIS", "typo")
    result = monthly_dot_estimate(tmp_path)
    assert result["status"] == "unavailable" and "DOT_BRIDGE_PRICING_BASIS" in result["error"]


def test_desktop_pricing_error(tmp_path, monkeypatch):
    from provider_harness import Harness

    server = Harness(tmp_path)
    try:
        monkeypatch.setenv("DOT_BRIDGE_PRICING_BASIS", "typo")
        result = server.get("/v1/codex/usage").json()
        estimate = result["historical_estimate"]
        assert estimate["status"] == "unavailable" and "DOT_BRIDGE_PRICING_BASIS" in estimate["error"]
    finally:
        server.stop()


def test_shared_consumer_rechecks_owner(profiles, monkeypatch):
    from functools import wraps

    _, profile, repair = profiles
    owner, consumer = profile("owner"), profile("consumer")
    (owner / "skills").mkdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", consumer / "skills", owner / "skills"], check=True)
    else:
        (consumer / "skills").symlink_to(owner / "skills", target_is_directory=True)
    original = hosts.install_claude

    @wraps(original)
    def change_owner(ctx, target, directory, scope, tool_set, uninstall, preview, **kw):
        result = original(ctx, target, directory, scope, tool_set, uninstall, preview, **kw)
        if directory == consumer and not preview:
            (owner / "skills/dot-bridge/SKILL.md").write_bytes(b"concurrent owner edit")
        return result

    monkeypatch.setattr(hosts, "install_claude", change_owner)
    result = repair()
    assert "error" not in result[str(owner)]
    assert "Shared skill verification failed" in result[str(consumer)]["error"]


def test_update_preserves_clients_of_a_second_live_installation(profiles):
    home, profile, repair = profiles
    foreign = home.parent / "other release" / "dot_bridge.exe"
    foreign.parent.mkdir()
    foreign.touch(mode=0o755)
    root = profile("good", command=str(foreign))
    config = home / "config.toml"
    config.write_text(
        "[mcp_servers.dot_bridge]\ncommand = " + json.dumps(str(foreign)) + '\nargs = ["mcp"]\nrequired = false\n'
    )
    before = config.read_bytes(), snapshot(root)
    for apply in (False, True):
        result = repair(apply)
        for key in (home, root):
            assert result[str(key)]["skipped"] == "other_installation"
        assert (config.read_bytes(), snapshot(root)) == before
        assert not (home / "skills").exists()
