"""Install and setup plans: one planner for the dry run and the real run (GitHub issues 59 to 64).

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import pe_header

from dot_bridge import hosts, install_mcp, post_install, runtime_env
from dot_bridge.cli import _build_parser, main
from dot_bridge.recipes import OWNERS
from dot_bridge.runtime_env import MIN_CODEX_CLI_VERSION

WINDOWS = os.name == "nt"
# The real lookup; conftest replaces hosts.claude_desktop_cli so no test finds the host's own Claude app.
real_claude_desktop_cli = getattr(hosts, "claude_desktop_cli", None)


@pytest.fixture
def codex_world(tmp_path, monkeypatch):
    """A machine with only fake Codex binaries: a private copy folder, a PATH folder, no packages."""
    local = tmp_path / "local"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    local.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("XDG_DATA_HOME", str(local))
    monkeypatch.setenv("PATH", str(bindir))
    for name in ("DOT_BRIDGE_CODEX_BIN", "DOT_RECORDER_CODEX", "CODEX_ELECTRON_RESOURCES_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime_env, "codex_package_roots", lambda: [])
    monkeypatch.setattr(runtime_env.sys, "platform", "win32" if WINDOWS else "linux")
    versions: dict[str, str] = {}

    def version(path):
        return versions.get(os.path.normcase(str(Path(path))))

    monkeypatch.setattr(runtime_env, "codex_binary_version", version)
    runtime_env.reset_runtime_caches()

    def add(where: str, value: str) -> str:
        if where == "private":
            path = runtime_env.private_codex()
            path.parent.mkdir(parents=True, exist_ok=True)
        else:
            path = bindir / ("codex.exe" if WINDOWS else "codex")
        path.write_bytes(b"stub")
        versions[os.path.normcase(str(path))] = value
        runtime_env.reset_runtime_caches()
        return str(path)

    yield add
    runtime_env.reset_runtime_caches()


def _run(argv, capsys, stdin=""):
    previous = sys.stdin
    sys.stdin = io.StringIO(stdin)
    sys.stdin.isatty = lambda: bool(stdin)
    try:
        code = main(argv)
    finally:
        sys.stdin = previous
    out = capsys.readouterr()
    return code, out.out, out.err


# --- 59 and 60: post-install dry run and JSON -----------------------------------------------------------------


def test_59_dry_run_shows_the_codex_step_the_real_run_takes(tmp_path, capsys, codex_world):
    """Reporter's steps: only Codex 0.174.0 on PATH, a fresh home, then --dry-run, then the real run with n."""
    codex_world("path", "0.174.0")
    home = tmp_path / "home"
    code, out, _ = _run(["--codex-home", str(home), "post-install", "--dry-run"], capsys)
    assert code == post_install.NEEDS_CONFIRMATION
    assert "0.174.0" in out and f"older than {MIN_CODEX_CLI_VERSION}" in out
    assert str(runtime_env.private_codex()) in out
    assert "MCP setup would update" in out
    code, out, err = _run(["--codex-home", str(home), "post-install"], capsys, stdin="n\n")
    assert code == 1 and "Upgrade declined" in err
    assert f"Codex 0.174.0 is outdated. Install private {MIN_CODEX_CLI_VERSION}?" in out
    assert not home.exists()


@pytest.mark.parametrize("front", [False, True])
def test_60_dry_run_json_is_one_object_for_fresh_and_unchanged_homes(tmp_path, capsys, codex_world, front):
    codex_world("path", "0.174.0")
    home = tmp_path / "home"

    def dry(*extra):
        argv = ["--codex-home", str(home), "post-install", "--dry-run", *extra]
        argv = ["--json", *argv] if front else [*argv, "--json"]
        code, out, _ = _run(argv, capsys)
        return code, json.loads(out)

    code, plan = dry()
    assert code == plan["exit_code"] == post_install.NEEDS_CONFIRMATION
    codex = plan["codex_cli"]
    assert (codex["action"], codex["confirm"], codex["minimum"]) == ("install_private", True, MIN_CODEX_CLI_VERSION)
    assert codex["selected"]["version"] == "0.174.0"
    assert codex["download"]["path"] == str(runtime_env.private_codex())
    assert codex["download"]["url"].endswith(post_install._download()["asset"])
    assert plan["mcp"]["status"] == "would update"
    assert all(Path(row["path"]).is_absolute() and row["actual"] is None for row in plan["documents"].values())
    code, plan = dry("--yes")
    assert code == 0 and plan["codex_cli"]["confirm"] is False

    # An unchanged home with a compatible Codex: nothing to do, exit 0, still one JSON object.
    codex_world("path", MIN_CODEX_CLI_VERSION)
    home.mkdir()
    install_mcp.update_codex_config(home, bootstrap=True)
    from dot_bridge.documentation import refresh

    refresh(home)
    code, plan = dry()
    assert code == 0 and plan["codex_cli"]["action"] == "none"
    assert plan["mcp"]["status"] == "no change"
    assert {row["action"] for row in plan["documents"].values()} == {"none"}
    code, plan = dry("--uninstall")
    assert code == 0 and plan["uninstall"] and plan["mcp"]["status"] == "would update"


def test_60_real_run_json_reports_the_applied_plan(tmp_path, capsys, codex_world, monkeypatch):
    codex_world("path", MIN_CODEX_CLI_VERSION)
    home = tmp_path / "home"
    report = {"issues": ["Sign in."], "auth": {"error": "Sign in."}}
    monkeypatch.setattr(
        post_install.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 1, json.dumps(report).encode(), b""),
    )
    code, out, _ = _run(["--codex-home", str(home), "post-install", "--json"], capsys)
    result = json.loads(out)
    assert code == result["exit_code"] == 10
    assert result["mode"] == "apply" and result["mcp"]["status"] == "updated"
    assert result["sign_in"]["action"] == "sign_in" and result["doctor"] == {"exit_code": 1, "issues": 1}
    assert all(Path(row["path"]).is_file() for row in result["documents"].values())


# --- 61: one resolver selects and reports the Codex CLI -----------------------------------------------------


def test_61_newer_path_codex_beats_a_stale_private_copy_and_is_the_one_reported(codex_world):
    """Reporter's steps: private 0.177.4, PATH 0.178.0 (the user upgraded Codex)."""
    private = codex_world("private", "0.177.4")
    on_path = codex_world("path", "0.178.0")
    assert runtime_env.find_codex_binary() == on_path
    info = runtime_env.codex_cli_version_info()
    assert (info["path"], info["version"]) == (on_path, runtime_env.detect_codex_cli_version()) == (on_path, "0.178.0")
    assert info["private"] == {"path": private, "version": "0.177.4", "selected": False, "stale": True}
    assert any("older than" in note and private in note for note in runtime_env.version_advisories())

    keep = post_install.plan_codex(False)
    assert keep["action"] == "none" and "post-install --yes" in keep["message"]
    drop = post_install.plan_codex(True)
    assert drop["action"] == "remove_private"
    assert post_install._apply_codex(drop, as_json=False) == Path(on_path)
    assert not Path(private).exists()


def test_61_explicit_choice_and_outdated_private_copy(codex_world, monkeypatch):
    private = codex_world("private", "0.177.4")
    on_path = codex_world("path", "0.178.0")
    monkeypatch.setenv("DOT_BRIDGE_CODEX_BIN", private)
    runtime_env.reset_runtime_caches()
    assert runtime_env.find_codex_binary() == private
    assert runtime_env.detect_codex_cli_version() == "0.177.4"
    monkeypatch.delenv("DOT_BRIDGE_CODEX_BIN")
    # A private copy below the minimum is never selected over a compatible PATH copy.
    codex_world("private", "0.170.0")
    selection = runtime_env.resolve_codex()
    assert selection.path == on_path and selection.private["stale"]
    # With nothing compatible, the plan replaces the private copy and says so.
    codex_world("path", "0.160.0")
    plan = post_install.plan_codex(False)
    assert plan["action"] == "install_private" and plan["download"]["replaces"]
    assert plan["selected"]["version"] == "0.170.0"


# --- 62: the README states the Codex CLI minimum from the constant ------------------------------------------


def test_62_install_section_states_the_generated_minimum():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    install = readme[readme.index("## Install") : readme.index("### Developer checkout")]
    block = install[install.index("<!-- bridge-docs:begin requirements -->") :]
    assert f"Codex CLI {MIN_CODEX_CLI_VERSION} or newer" in block
    assert "Upgrade declined." in block and "codex --version" in block
    assert f"exits {post_install.NEEDS_CONFIRMATION}" in block
    assert "%LOCALAPPDATA%/DotBridge/tools/codex.exe" in block
    for name in OWNERS:
        skill = Path(__file__).resolve().parents[3] / "skills" / name / "SKILL.md"
        assert f"Codex CLI {MIN_CODEX_CLI_VERSION} or newer" in skill.read_text(encoding="utf-8"), skill


# --- 63: the Claude CLI prerequisite of local scope ----------------------------------------------------------


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(hosts.shutil, "which", lambda name: None)
    calls = []

    def fake_run(command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0)
        calls.append(command)
        config = Path.home() / ".claude.json"
        doc = json.loads(config.read_text()) if config.exists() else {}
        servers = doc.setdefault("projects", {}).setdefault(folder.as_posix(), {}).setdefault("mcpServers", {})
        if command[2] == "add-json":
            servers[command[5]] = json.loads(command[6])
        else:
            servers.pop(command[5])
        config.write_text(json.dumps(doc))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(hosts.subprocess, "run", fake_run)
    return home, folder, calls


def test_63_local_scope_dry_run_checks_the_claude_cli(project, capsys):
    """Reporter's steps: no `claude` on PATH, an empty project, the dry run, then the real run."""
    home, _, calls = project
    base = ["--codex-home", str(home), "install-mcp", "--target", "claude-code", "--scope", "local"]
    for extra in (["--dry-run", "--json"], ["--json"]):
        code, out, _ = _run(base + extra, capsys)
        error = json.loads(out)["error"]
        assert code == 1
        assert error == "Local scope requires the Claude CLI. Put `claude` on PATH or pass --claude-cli PATH."
    assert calls == []


def test_63_claude_cli_option_and_existing_entry(project, capsys, tmp_path):
    home, folder, calls = project
    stub = tmp_path / "claude.exe"
    stub.write_bytes(pe_header())
    stub.chmod(0o755)
    base = ["--codex-home", str(home), "install-mcp", "--target", "claude-code", "--scope", "local"]
    code, out, _ = _run([*base, "--claude-cli", str(stub), "--dry-run", "--json"], capsys)
    row = json.loads(out)["results"][0]
    assert code == 0 and row["claude_cli"] == {"path": str(stub.resolve()), "source": "option"}
    assert calls == []
    code, out, _ = _run([*base, "--claude-cli", str(stub), "--json"], capsys)
    assert code == 0 and calls[0][:5] == [str(stub.resolve()), "mcp", "add-json", "--scope", "local"]
    code, out, _ = _run([*base, "--claude-cli", str(tmp_path / "missing.exe"), "--json"], capsys)
    assert code == 1 and "is not a file" in json.loads(out)["error"]

    # An existing local entry that differs: the CLI cannot replace it, and the message says what to run.
    entry = hosts.claude_entry(home.resolve(), "full")
    config = Path.home() / ".claude.json"
    config.write_text(json.dumps({"projects": {folder.as_posix(): {"mcpServers": {"dot_bridge": entry}}}}))
    code, out, _ = _run([*base, "--claude-cli", str(stub), "--dry-run", "--json"], capsys)
    assert code == 0 and not json.loads(out)["results"][0]["changed"]
    code, out, _ = _run([*base, "--claude-cli", str(stub), "--tool-set", "workers", "--dry-run", "--json"], capsys)
    assert code == 1
    assert "--scope local --uninstall --claude-cli" in json.loads(out)["error"]
    code, out, _ = _run([*base, "--claude-cli", str(stub), "--uninstall", "--json"], capsys)
    assert code == 0 and "dot_bridge" not in json.loads(config.read_text())["projects"][folder.as_posix()]["mcpServers"]


@pytest.mark.skipif(not WINDOWS, reason="the desktop app's bundled CLI is a Windows path")
def test_63_desktop_bundled_cli_is_found_only_when_present(tmp_path, monkeypatch):
    local = tmp_path / "local"
    assert real_claude_desktop_cli({"LOCALAPPDATA": str(local)}) is None
    for version in ("2.1.9", "2.1.345"):
        exe = local / "Claude-Data" / "claude_x" / "claude-code" / version / "abc" / "claude.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(pe_header())
    found = real_claude_desktop_cli({"LOCALAPPDATA": str(local)})
    assert found == str(local / "Claude-Data/claude_x/claude-code/2.1.345/abc/claude.exe")
    monkeypatch.setattr(hosts.shutil, "which", lambda name: None)
    monkeypatch.setattr(hosts, "claude_desktop_cli", lambda environ=None: found)
    monkeypatch.setattr(hosts.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0))
    assert hosts.find_claude_cli() == {"path": found, "source": "desktop"}


# --- 64: every plan that lists files gives the absolute path ------------------------------------------------


def test_64_document_rows_name_their_absolute_targets(project, capsys, tmp_path):
    """Reporter's steps: an empty project, install-mcp claude-code --scope local --dry-run --json."""
    home, folder, _ = project
    stub = tmp_path / "claude.exe"
    stub.write_bytes(pe_header())
    stub.chmod(0o755)
    argv = ["--codex-home", str(home), "install-mcp", "--target", "claude-code", "--scope", "local"]
    code, out, _ = _run([*argv, "--claude-cli", str(stub), "--dry-run", "--json"], capsys)
    documents = json.loads(out)["results"][0]["documents"]
    assert code == 0 and documents
    for key, row in documents.items():
        assert Path(row["path"]) == (folder / ".claude" / key).absolute()
        assert row["creates_folder"] is True and row["actual"] is None and row["status"] == "missing"
    assert not (folder / ".claude").exists()

    code, out, _ = _run(["--codex-home", str(home), "install-mcp", "--dry-run", "--json"], capsys)
    rows = json.loads(out)["results"][0]["documents"]
    assert all(Path(row["path"]) == (home / key).absolute() for key, row in rows.items())
    code, out, _ = _run(
        ["--codex-home", str(home), "install-skill", "--target", "codex", "--dry-run", "--json"], capsys
    )
    rows = json.loads(out)["documents"]
    assert all(Path(row["path"]).is_absolute() for row in rows.values())
    dest = tmp_path / "launchers"
    code, out, _ = _run(["install", "--dest", str(dest), "--dry-run", "--json"], capsys)
    plan = json.loads(out)
    assert plan["creates_folder"] is True and not dest.exists()
    assert all(Path(p).parent == dest.resolve() for p in plan["installed"])


# --- every command that takes --json and runs offline prints one JSON object --------------------------------

# Commands that need a live account, a server, a remote host or a running process. Reviewed: each emits
# through _emit or its own JSON writer when it runs. A new command must join one of the two lists.
NOT_OFFLINE = {
    "update",  # Resolves the target against the repository releases, including in preview.
    "acceptance", "acp", "configuration", "dot", "local-work", "contract", "delegate",
    "env", "exec", "exec-recorder", "fleet", "gateway", "install-provider",
    "logs", "mcp", "mcp-probe", "models", "project", "quota", 
    "renew-sign-in", "serve", "tailnet", "usage", "use", "watch-codex",
    "dot-worker", "claude", "pool",  # Pool creation needs two accounts. Both JSON forms run in test_fix29_m5.
}  # fmt: skip


def _offline_cases(home: Path, tmp: Path):
    from dot_bridge.events import publish

    publish(home, "worker.finished", "unit", 1)
    return {
        "events": ["--codex-home", str(home), "events"],
        "version": ["version"],
        "backups": ["--codex-home", str(home), "backups", "list"],
        "status": ["--codex-home", str(home), "status"],
        "profiles": ["profiles"],
        "recovery": ["--codex-home", str(home), "recovery", "status"],
        "replay": ["--codex-home", str(home), "replay", "status"],
        "machine": ["--codex-home", str(home), "machine", "list"],
        "compute": ["--codex-home", str(home), "compute", "list", "--offline"],
        "analytics": ["--codex-home", str(home), "analytics"],
        "stats": ["--codex-home", str(home), "stats"],
        "post-install": ["--codex-home", str(home), "post-install", "--dry-run"],
        "install-mcp": ["--codex-home", str(home), "install-mcp", "--dry-run"],
        "install-skill": ["--codex-home", str(home), "install-skill", "--target", "codex", "--dry-run"],
        "install": ["install", "--dest", str(tmp / "bin"), "--dry-run"],
        "setup-profile": ["--codex-home", str(home), "setup-profile", "--dry-run"],
        "doctor": ["--codex-home", str(home), "doctor", "--docs-only"],
        "remote-mcp": ["--codex-home", str(home), "remote-mcp", "build-host"],
    }


def test_every_offline_json_command_prints_one_object(tmp_path, capsys, codex_world, monkeypatch):
    codex_world("path", MIN_CODEX_CLI_VERSION)
    from types import SimpleNamespace

    monkeypatch.setattr("dot_bridge.auth.load_auth_file", lambda home: SimpleNamespace(account_id="test"))
    monkeypatch.setattr("dot_bridge.gateway._spawn_child", lambda *a, **kw: pytest.fail("unexpected background task"))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("dot_bridge.remote_mcp._port_free", lambda port: True)
    cases = _offline_cases(home, tmp_path)
    parser = _build_parser()
    commands = next(a for a in parser._actions if a.dest == "command").choices
    assert set(commands) == set(cases) | NOT_OFFLINE, "Classify the new command"
    for name in commands:
        assert "--json" in commands[name]._option_string_actions, name
    for name, argv in cases.items():
        for args in ([*argv, "--json"], ["--json", *argv]):
            code, out, _ = _run(args, capsys)
            assert isinstance(json.loads(out), dict), (name, out[:200])
            assert code in (0, post_install.NEEDS_CONFIRMATION), (name, out[:200])


def test_unrecognized_cli_installs_supported_release(codex_world):
    codex_world("path", None)
    plan = post_install.plan_codex(False)
    assert plan["action"] == "install_private"
    assert MIN_CODEX_CLI_VERSION in plan["message"]
    assert plan["download"]["sha256"] == post_install._download()["sha256"]


@pytest.mark.parametrize("explicit", [False, True])
def test_unreadable_version_skips_only_a_discovered_cli(codex_world, monkeypatch, explicit):
    path = codex_world("path", None)
    if explicit:
        monkeypatch.setenv("DOT_BRIDGE_CODEX_BIN", path)
    plan = post_install.plan_codex(False)
    if explicit:
        assert plan["action"] == "error" and "private" in plan["message"]
    else:
        assert plan["action"] == "install_private" and not plan["confirm"]
        assert plan["download"]["path"] == str(runtime_env.private_codex())
        assert "Skipping" in plan["message"]
    assert path in plan["message"] and "version" in plan["message"]
