"""Offline setup and CLI regressions for 0.1.3."""
# SPDX-License-Identifier: 0BSD

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import pe_header

from dot_bridge import auth, cli, documentation, env_access, hosts, install_mcp
from dot_bridge import post_install as post
from dot_bridge import runtime_env as rt
from dot_bridge.errors import AuthError, ValidationError


@pytest.fixture
def binaries(tmp_path, monkeypatch):
    for key in (
        "DOT_BRIDGE_CODEX_BIN",
        "DOT_RECORDER_CODEX",
        "CODEX_ELECTRON_RESOURCES_PATH",
        "DOT_BRIDGE_CODEX_CLI_VERSION",
    ):
        monkeypatch.delenv(key, raising=False)
    for key in ("LOCALAPPDATA", "XDG_DATA_HOME", "PATH"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(rt, "codex_package_roots", lambda: [])
    monkeypatch.setattr(rt.sys, "platform", "win32" if os.name == "nt" else "linux")
    private = rt.private_codex()
    private.parent.mkdir(parents=True)
    other = tmp_path / private.name
    private.write_text("0.177.4")
    other.write_text("0.178.0")

    def probe(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "codex-cli " + Path(argv[0]).read_text() + "\n", "")

    # These files hold mutable version strings consumed by the fake probe.
    monkeypatch.setattr(rt, "windows_image_problem", lambda path: None)
    monkeypatch.setattr(rt, "run_subprocess_tree_safe", probe)
    rt.reset_runtime_caches()
    yield private, other
    rt.reset_runtime_caches()


@pytest.mark.parametrize(
    "status,stdout,stderr", [(1, "", "Requires node 22.0.0"), (1, "codex-cli 0.200.0", ""), (0, "node 22.0.0", "")]
)
def test_probe_identity(binaries, monkeypatch, status, stdout, stderr):
    monkeypatch.setattr(
        rt, "run_subprocess_tree_safe", lambda *a, **kw: subprocess.CompletedProcess([], status, stdout, stderr)
    )
    assert rt.codex_binary_version(str(binaries[0])) is None


def test_unverified_private(binaries, monkeypatch):
    private, other = binaries
    real = rt.run_subprocess_tree_safe

    def timeout(argv, **kw):
        if argv[0] == str(private):
            raise subprocess.TimeoutExpired(argv, 5)
        return real(argv, **kw)

    monkeypatch.setattr(rt, "run_subprocess_tree_safe", timeout)
    assert post.plan_codex(True)["action"] == "none"
    other.write_text("0.1.0")
    assert post.plan_codex(True)["action"] == "error"


def test_probe_recovers(binaries, monkeypatch):
    p = str(binaries[0])
    with monkeypatch.context() as m:
        m.setattr(rt, "run_subprocess_tree_safe", Mock(side_effect=subprocess.TimeoutExpired([], 5)))
        assert rt.codex_binary_version(p) is None
    assert rt.codex_binary_version(p) == "0.177.4"


def test_advertised_upgrade(binaries):
    private, other = binaries
    other.unlink()
    assert rt.codex_cli_version_info()["path"] == str(private)
    other.write_text("0.178.0")
    assert rt.detect_codex_cli_version() == "0.178.0"
    other.write_text("0.179.10")
    assert rt.detect_codex_cli_version() == "0.179.10"


def test_refresh_order(binaries, tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "codex_candidates", rt.codex_candidates)
    manager = auth.AuthManager(tmp_path)
    monkeypatch.setattr(
        auth, "load_auth_file", lambda home: SimpleNamespace(claims=SimpleNamespace(is_expired=lambda **kw: False))
    )
    monkeypatch.setattr(manager._pin, "check", lambda value: value)
    monkeypatch.setattr(manager, "_remaining", lambda: 1)
    attempted = Mock(return_value=True)
    monkeypatch.setattr(manager, "_try_app_server", attempted)
    monkeypatch.setattr(manager, "_succeeded", lambda *a: True)
    manager._refresh_strategies(None, "proactive_expiry")
    assert attempted.call_args.args[0].path == str(binaries[1])
    assert rt.locate_refresh_codex(which=lambda n: str(binaries[1]))[0] == str(binaries[1])


@pytest.mark.parametrize("key", ["DOT_BRIDGE_CODEX_BIN", "DOT_RECORDER_CODEX"])
def test_missing_pin(binaries, monkeypatch, key, tmp_path, capsys):
    monkeypatch.setenv(key, str(binaries[1].with_name("missing")))
    monkeypatch.setattr(auth, "codex_candidates", rt.codex_candidates)
    for call in (
        rt.resolve_codex,
        rt.locate_refresh_codex,
        lambda: auth.AuthManager(binaries[1].parent)._codex_candidates(),
    ):
        with pytest.raises(AuthError, match=key):
            call()
    plan = post.plan_codex(True)
    assert plan["action"] == "error"
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == plan["error"]


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("install", [True, False])
def test_stale_plan(binaries, which, install, monkeypatch):
    if install:
        binaries[0].write_text("0.166.11")
        binaries[1].write_text("0.170.12")
    plan = post.plan_codex(True)
    assert plan["action"] == ("install_private" if install else "remove_private")
    target = binaries[which]
    replacement = target.with_suffix(".new")
    replacement.write_bytes(target.read_bytes())
    os.utime(replacement, ns=(target.stat().st_atime_ns, target.stat().st_mtime_ns))
    replacement.replace(target)
    monkeypatch.setattr(post.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("stale download"))
    with pytest.raises(ValidationError, match="changed"):
        post._apply_codex(plan, as_json=True)
    assert binaries[0].exists()


def test_thread_retry(monkeypatch):
    monkeypatch.setattr(rt, "VERSION_TTL_SECONDS", 0)
    rt._ttl_cached("retry", lambda: {})
    started = threading.Event()
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError))
        assert rt._ttl_cached("retry", lambda: {}) == {}
    rt._ttl_cached("retry", lambda: started.set() or {})
    assert started.wait(2)


def test_setup_local(binaries, tmp_path, monkeypatch, capsys):
    home = tmp_path / "selected home"
    leases = home / ".dot_bridge/env/leases.json"
    leases.parent.mkdir(parents=True)
    leases.write_text(json.dumps({"env-" + "a" * 32: {"mode": "draft", "state": "cleanup_pending"}}))
    from dot_bridge import asb, backend

    def fail(*a, **kw):
        pytest.fail("remote access")

    for mod, name in (
        (backend, "DotsBackendClient"),
        (asb, "AsbClient"),
        (cli, "DotsBackendClient"),
        (cli, "AsbClient"),
    ):
        monkeypatch.setattr(mod, name, fail)
    monkeypatch.setattr(cli, "load_auth_file", Mock(side_effect=AuthError("Sign in.")))

    def doctor(args, **kw):
        if args[0] == "git":  # The nested doctor asks for the commit of this checkout.
            return subprocess.CompletedProcess(args, 1, "", "")
        capsys.readouterr()
        status = cli.main(args[4:])
        report = capsys.readouterr().out
        assert json.loads(report)["environments"]["pending"]
        return subprocess.CompletedProcess(args, status, report.encode(), b"")

    monkeypatch.setattr(post.subprocess, "run", doctor)
    assert post.post_install(home, yes=False, uninstall=False, dry_run=False, as_json=True) == 5
    assert "env gc" in capsys.readouterr().out


@pytest.mark.parametrize(
    "response", [b"", b"?", b"[]", b'{"issues":[],"auth":{}}', b'{"issues":"bad","auth":null}', None]
)
def test_doctor_failure(binaries, tmp_path, monkeypatch, capsys, response):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, response, b""))
    if response is None:
        run.side_effect = subprocess.TimeoutExpired(["private-output"], 90)
    monkeypatch.setattr(post.subprocess, "run", run)
    code = post.post_install(tmp_path, yes=False, dry_run=False, uninstall=False, as_json=True)
    receipt = json.loads(capsys.readouterr().out)
    assert code == receipt["exit_code"] == 5
    assert receipt["mcp"]["changed"] and receipt["sign_in"]["action"] == "failed"
    assert "private-output" not in receipt["sign_in"]["detail"]


def test_login_home(binaries, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other"))
    home = tmp_path / "selected home"
    data = {"issues": ["Expired"], "auth": {"claims": {"expired": True}}}
    monkeypatch.setattr(
        post.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, json.dumps(data), b"")
    )
    assert post.post_install(home, yes=False, dry_run=False, uninstall=False, as_json=True) == 10
    notice = json.loads(capsys.readouterr().out)["sign_in"]["detail"]
    assert "CODEX_HOME" in notice and str(home) in notice and "login" in notice
    assert post._login_command(home, binaries[1]) in notice
    # The guide says so too: without the setup once more nothing checks the cloud.
    assert notice.endswith(f"Then run `dot_bridge --codex-home {post._shell_path(home)} post-install` again.")
    if os.name == "nt":
        assert "& '" in notice


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize("cause", ["platform", "LOCALAPPDATA"])
def test_blocked_setup(binaries, tmp_path, monkeypatch, capsys, as_json, cause):
    for p in binaries:
        p.unlink()
    if cause == "platform":
        monkeypatch.setattr(post.platform, "machine", lambda: "unsupported")
    else:
        monkeypatch.setattr(post, "private_codex", Mock(side_effect=KeyError("LOCALAPPDATA")))
    assert post.post_install(tmp_path, yes=False, dry_run=True, uninstall=False, as_json=as_json) == 1
    out = capsys.readouterr().out
    assert cause in out and "would update" not in out
    if as_json:
        assert json.loads(out)["mcp"]["action"] == "blocked"


@pytest.mark.parametrize("yes", [True, False])
def test_private_notice(binaries, tmp_path, monkeypatch, capsys, yes):
    data = {"issues": [], "auth": {"claims": {"expired": False}}}
    monkeypatch.setattr(
        post.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(data), b"")
    )
    for preview in (True, False):
        assert post.post_install(tmp_path, yes=yes, dry_run=preview, uninstall=False) == 0
        out = capsys.readouterr().out
        assert out.count(str(binaries[0])) == 1
        assert ("--yes" in out) == (not yes)
        if not preview and yes:
            assert "Removed" in out


@pytest.mark.parametrize("level", ["ultra", "persistent"])
@pytest.mark.parametrize("command", ["install-mcp", "setup-profile", "mcp"])
def test_worker_default(tmp_path, monkeypatch, capsys, level, command):
    monkeypatch.setattr(cli, "run_stdio_server", lambda dispatcher: 0)
    argv = ["--codex-home", str(tmp_path), command, "--default-effort", level, "--json"]
    if command != "mcp":
        argv.append("--dry-run")
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "unsupported_effort"


def test_delegate_effort():
    import shutil

    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell unavailable")
    script = Path(__file__).resolve().parents[2] / "cg_profile/cg_profile.ps1"
    code = """
    $ErrorActionPreference='Stop'
    . './cg_profile.ps1'
    foreach ($level in 'ultra','persistent') {
        $cfg=New-DefaultConfig
        $cfg.profiles.demo=@{userDataDir=$PWD.Path;delegateEffort=$level;gateway=@{port=18537;defaultEffort=$level}}
        $issues=(Test-Config $cfg).Errors -join ' '
        if ($issues -notmatch 'delegateEffort' -or $issues -match 'defaultEffort') { exit 3 }
    }
    """
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", code], cwd=script.parent, capture_output=True, timeout=30
    )
    assert result.returncode == 0


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "config dir"
    folder.mkdir()
    executable = tmp_path / "my claude.exe"
    executable.write_bytes(pe_header())
    executable.chmod(0o755)
    monkeypatch.setattr(hosts.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0)))
    return SimpleNamespace(codex_home=tmp_path, name="demo"), folder, executable


@pytest.mark.parametrize("preview", [False, True])
def test_document_as_cli(project, preview):
    ctx, folder, _ = project
    doc = folder / "README.md"
    doc.write_text("Hello")
    with pytest.raises(ValidationError, match="executable"):
        hosts.install_claude(ctx, "claude-code", folder, "local", "workers", False, preview, claude_cli=doc)
    hosts.subprocess.run.assert_not_called()


@pytest.mark.parametrize("remove", [False, True])
def test_local_noop(project, remove):
    ctx, folder, executable = project
    if remove:
        entry = hosts.claude_entry(ctx.codex_home, "workers")
        (folder / ".claude.json").write_text(
            json.dumps({"projects": {Path.cwd().as_posix(): {"mcpServers": {"dot_bridge": entry}}}})
        )
    with pytest.raises(ValidationError, match="verification failed"):
        hosts.install_claude(ctx, "claude-code", folder, "local", "workers", remove, False, claude_cli=executable)


def test_local_repair(project):
    ctx, folder, executable = project
    entry = hosts.claude_entry(ctx.codex_home, "full")
    (folder / ".claude.json").write_text(
        json.dumps({"projects": {Path.cwd().as_posix(): {"mcpServers": {"dot_bridge": entry}}}})
    )
    with pytest.raises(ValidationError) as err:
        hosts.install_claude(ctx, "claude-code", folder, "local", "workers", False, True, claude_cli=executable)
    assert all(
        part in str(err.value)
        for part in (
            "dot_bridge --codex-home",
            str(ctx.codex_home),
            "install-mcp",
            "--uninstall",
            "--scope local",
            str(folder),
            str(executable),
        )
    )


def test_hint_roundtrip(tmp_path, binaries, monkeypatch):
    hint = tmp_path / "AGENTS.md"
    original = b"\xef\xbb\xbfdot_bridge worker_spawn\r\n"
    hint.write_bytes(original)
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, b'{"issues":[],"auth":{"claims":{"expired":false}}}'),
    )
    for remove in (False, True):
        assert post.post_install(tmp_path, yes=False, dry_run=False, uninstall=remove) == 0
        assert hint.read_bytes() == original
    assert "dot_bridge" not in (tmp_path / "config.toml").read_text()


def test_preview_notice(tmp_path):
    (tmp_path / "AGENTS.md").write_text("dot_bridge worker_spawn")
    result = hosts.install_skill(tmp_path, "codex", None, True)
    assert "plan" in result["notices"][0].lower() and "install" in result["notices"][0]
    assert not Path(result["path"]).exists()


@pytest.mark.parametrize("bootstrap", [True, False])
def test_setup_lock(tmp_path, binaries, bootstrap, monkeypatch):
    from filelock import FileLock, Timeout

    real = documentation.refresh
    synchronized = threading.Barrier(2, timeout=5)
    acquired = []

    def contender():
        synchronized.wait()
        try:
            with FileLock(str(tmp_path / ".dot_bridge/setup.lock"), timeout=0):
                acquired.append(True)
        except Timeout:
            acquired.append(False)
        synchronized.wait()

    def refresh(*a, **kw):
        if not kw.get("preview"):
            synchronized.wait()
            synchronized.wait()
        return real(*a, **kw)

    monkeypatch.setattr(documentation, "refresh", refresh)
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, b'{"issues":[],"auth":{"claims":{"expired":false}}}'),
    )
    thread = threading.Thread(target=contender)
    thread.start()
    if bootstrap:
        post.post_install(tmp_path, yes=False, dry_run=False, uninstall=False)
    else:
        install_mcp.install_mcp_for_targets(codex_home=tmp_path)
    thread.join(5)
    assert acquired == [False]


def test_bad_skill(tmp_path):
    for root, data in ((tmp_path, b"\xff"), (Path.home() / ".agents", b"old")):
        skill = root / "skills/dot-bridge/SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_bytes(data)
    notes = hosts.host_skill_advisories(tmp_path, "new", {})
    assert any("unverified" in note for note in notes)
    assert any("--target agents" in note for note in notes)


def test_default_skill_repair(tmp_path, monkeypatch):
    active = tmp_path / "custom"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(active))
    rows = hosts.inspect_hosts(tmp_path, [], None, False, all_claude_profiles=True)
    assert str(Path.home() / ".claude") in rows["claude-code"]["skill_repair"]
    assert str(active) in rows["claude-code:" + str(active)]["skill_repair"]


def test_stage_cleanup(tmp_path, monkeypatch):
    import tempfile

    original = tempfile.NamedTemporaryFile
    from contextlib import contextmanager

    @contextmanager
    def broken(**kw):
        with original(**kw) as handle:
            yield handle
            raise OSError("flush failed")

    hint = tmp_path / "AGENTS.md"
    hint.write_bytes(b"mine")
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", broken)
    with pytest.raises(ValidationError, match="flush failed"):
        documentation.refresh(tmp_path)
    assert hint.read_bytes() == b"mine"
    assert {p.name for p in (tmp_path / ".dot_bridge").iterdir()} == {"docs.lock"}


@pytest.mark.parametrize("child", [True, False])
@pytest.mark.parametrize("preview", [True, False])
def test_launcher_obstruction(tmp_path, child, preview):
    path = tmp_path / "file"
    path.touch()
    with pytest.raises(ValidationError, match="directory"):
        install_mcp.install_launchers(dest_dir=path / "bin" if child else path, dry_run=preview)


@pytest.mark.parametrize("port", [None, 18537])
def test_account_preview(tmp_path, monkeypatch, port):
    from dot_bridge import gateway

    monkeypatch.setattr(auth, "load_auth_file", lambda home: SimpleNamespace(account_id="fixture"))
    monkeypatch.setattr(gateway, "_spawn_child", lambda *a, **kw: pytest.fail("preview spawned a process"))
    plan = install_mcp.setup_profile(tmp_path, port=port, dry_run=True)
    assert plan["catalog_pending"] == (port is not None)
    assert any("cloud prerequisites" in msg and ("model catalog" in msg) == bool(port) for msg in plan["notices"])


@pytest.mark.parametrize(
    "argv",
    [
        ["analytics", "--table"],
        ["stats", "--table"],
        ["configuration", "show", "--script"],
        ["configuration", "show", "--start-skill"],
    ],
)
@pytest.mark.parametrize("front", [True, False])
def test_output_conflicts(tmp_path, capsys, argv, front):
    cmd = ["--codex-home", str(tmp_path), *argv]
    assert cli.main(["--json", *cmd] if front else [*cmd, "--json"]) == 1
    assert "--json" in json.loads(capsys.readouterr().out)["error"]


@pytest.fixture
def backend(monkeypatch):
    from unittest.mock import MagicMock

    fake = MagicMock()
    monkeypatch.setattr(cli, "DotsBackendClient", fake)
    monkeypatch.setattr(cli, "AsbClient", MagicMock())
    monkeypatch.setattr(cli, "AuthManager", MagicMock())
    return fake.return_value.__enter__.return_value


@pytest.mark.parametrize("as_json", [True, False])
def test_cleanup_notice(tmp_path, backend, capsys, monkeypatch, as_json):
    from dot_bridge.errors import BackendError

    failure = BackendError(
        "operation failed", status_code=422, details={"cleanup": {"worker": "sensitive", "state": "cleanup_pending"}}
    )
    monkeypatch.setattr(env_access, "env_command", Mock(side_effect=failure))
    cmd = ["--codex-home", str(tmp_path), "env", "start"]
    assert cli.main(cmd + (["--json"] if as_json else [])) == 1
    result = capsys.readouterr()
    out = result.out + result.err
    assert "cleanup_pending" in out and "env gc" in out and "sensitive" not in out
    if as_json:
        assert json.loads(out)["code"] == "validation_error"


def test_read_out(tmp_path, backend, monkeypatch, capsys):
    dest = tmp_path / "exists"
    dest.write_bytes(b"original")
    access = Mock()

    def pull(remote, local, *, force):
        if local.exists() and not force:
            raise ValidationError("exists")
        local.write_bytes(b"a" * 128)
        return {}

    access.pull.side_effect = pull
    opened = Mock(return_value=access)
    monkeypatch.setattr(env_access, "open_target", opened)
    cmd = ["--codex-home", str(tmp_path), "env", "read", "/data", "--out", str(dest), "--json"]
    assert cli.main(cmd + ["--output-bytes-cap", "64"]) == 1
    opened.assert_not_called()
    assert cli.main(cmd) == 1 and dest.read_bytes() == b"original"
    assert cli.main(cmd + ["--force"]) == 0 and dest.stat().st_size == 128


@pytest.mark.parametrize(
    "argv,method,expected,ignored",
    [
        (["dot", "threads", "--thread-id", "thread", "--dot", "unused"], "get_dot_by_thread", "thread_id", "unused"),
        (
            ["dot", "threads", "--start", "--thread-id", "unused", "--dot", "source"],
            "start_dot_thread",
            "dot",
            "unused",
        ),
        (["dot", "read", "--after", "cursor"], "read_messages_page", "message_id", "unused"),
        (["dot", "read", "--reply-root", "cursor"], "read_messages_page", "message_id", "unused"),
        (["dot", "computers", "--environment-id", "unused", "--dot", "source"], "list_computers", "dot", "unused"),
    ],
)
def test_404_context(tmp_path, backend, capsys, argv, method, expected, ignored):
    from dot_bridge.errors import BackendError

    getattr(backend, method).side_effect = BackendError("missing", status_code=404)
    assert cli.main(["--codex-home", str(tmp_path), *argv, "--json"]) == 1
    error = json.loads(capsys.readouterr().out)
    assert ignored not in error["error"]
    if expected != "dot":
        assert error["code"] == "unknown_id" and expected in error["error"]


def test_stdin_restore(capsys):
    from test_install_plans import _run

    before = sys.stdin
    try:
        _run(["version"], capsys)
        assert sys.stdin is before
    finally:
        sys.stdin = before


@pytest.mark.parametrize("installed", [True, False])
@pytest.mark.parametrize("shell", ["sh", "pwsh"])
def test_wrapper_preview(tmp_path, installed, shell):
    import shutil

    if not shutil.which(shell):
        pytest.skip(f"{shell} unavailable")
    root = Path(__file__).resolve().parents[1]
    receipt = tmp_path / "tools/dot-bridge/uv-receipt.toml"
    receipt.parent.mkdir(parents=True)
    if installed:
        receipt.touch()
    if shell == "sh":
        for name, body in {
            "uv": """case "$*" in
--version) echo 'uv 0.12.0';;
 'tool dir --bin') echo "$PWD";;
 'tool dir') echo "$PWD/tools";;
 *) exit 2;;
esac""",
            "tools/dot-bridge/bin/python": "echo verified",
            # uv refuses a command that is there before the tool, and the installer says so first.
            **({"dot_bridge": 'echo "$@"'} if installed else {}),
        }.items():
            cmd = tmp_path / name
            cmd.parent.mkdir(parents=True, exist_ok=True)
            cmd.write_text("#!/bin/sh\n" + body + "\n", newline="\n")
            cmd.chmod(0o755)
        shutil.copyfile(root / "install.sh", tmp_path / "install.sh")
        (tmp_path / "pyproject.toml").touch()
        args = ["sh", "-c", 'export XDG_DATA_HOME="$PWD" PATH="$PWD:$PATH"; sh install.sh --dry-run --yes']
    else:
        # Substitute verification and the launcher so the test cannot touch any installed tool.
        source = (root / "install.ps1").read_text()
        resolver = source[source.index("function Get-BridgeRoot") : source.index("function Assert-BridgeTool")]
        code = (
            resolver
            + """
        $DryRun=$Yes=$true
        $toolDir='tools'
        function Assert-BridgeTool {}
        function Invoke-TestBridge { $args -join ' '; $global:LASTEXITCODE=0 }
        $bridge='Invoke-TestBridge'
        """
            + source[source.index("$flags = @()") : source.index("if (!$replaced) {")]
        )
        args = ["pwsh", "-NoProfile", "-Command", code]
    result = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    if installed:
        assert "post-install --dry-run --yes" in result.stdout
    else:
        assert "initial install" in result.stdout.lower() and "no change" not in result.stdout.lower()


@pytest.mark.parametrize("level", ["ultra", "persistent", "high"])
def test_gateway_default(tmp_path, monkeypatch, level):
    dispatcher = Mock()
    server = Mock()
    monkeypatch.setattr(cli, "McpDispatcher", dispatcher)
    monkeypatch.setattr(cli, "create_http_server", server)
    assert cli.main(["--codex-home", str(tmp_path), "serve", "--default-effort", level]) == 0
    assert server.call_args.args[1].default_effort == level
    assert dispatcher.call_args.kwargs["default_effort"] == ("high" if level == "high" else None)


@pytest.mark.parametrize("style", ["--default-effort=ultra", "--default-effort persistent"])
def test_existing_default(tmp_path, style):
    install_mcp.update_codex_config(tmp_path, bootstrap=True)
    config = tmp_path / "config.toml"
    text = config.read_text()
    import tomllib

    import tomli_w

    doc = tomllib.loads(text)
    args = doc["mcp_servers"]["dot_bridge"]["args"]
    doc["mcp_servers"]["dot_bridge"]["args"] = [*args, *style.split()]
    config.write_text(tomli_w.dumps(doc))
    with pytest.raises(ValidationError, match="--default-effort"):
        install_mcp.update_codex_config(tmp_path, bootstrap=True, dry_run=True)
    assert install_mcp.update_codex_config(tmp_path, default_effort="high", preserve_settings=True, dry_run=True)[
        "changed"
    ]


def test_doctor_snapshot(tmp_path, binaries, monkeypatch, capsys):
    real = rt.codex_candidates
    calls = Mock(wraps=real)
    monkeypatch.setattr(rt, "codex_candidates", calls)
    monkeypatch.setattr(cli, "load_auth_file", Mock(side_effect=AuthError("Sign in.")))
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--local-only", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["codex_binary"] == data["runtime"]["codex_cli"]["path"] == str(binaries[1])
    assert calls.call_count == 1


def test_publication_drift(tmp_path, binaries, monkeypatch):
    import hashlib
    import io
    import tarfile

    private, other = binaries
    private.write_text("0.160.0")
    other.unlink()
    spec = post._download()
    data = post.CODEX.encode()
    if os.name != "nt":
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            info = tarfile.TarInfo(spec["name"])
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        data = archive.getvalue()
    spec["sha256"] = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(post, "_download", lambda: spec)

    def download(*a, **kw):
        private.write_text("0.199.0")
        return io.BytesIO(data)

    monkeypatch.setattr(post.urllib.request, "urlopen", download)
    with pytest.raises(ValidationError, match="changed"):
        post._apply_codex(post.plan_codex(True), as_json=True)
    assert private.read_text() == "0.199.0"


def test_gc_notice(tmp_path, monkeypatch, backend, capsys):
    monkeypatch.setattr(env_access, "env_command", lambda *a: {"pending": ["sample"]})
    assert cli.main(["--codex-home", str(tmp_path), "env", "gc", "--json"]) == 1
    assert "check pending" in json.loads(capsys.readouterr().out)["recovery"]


def test_receipt_refresh(tmp_path, binaries, monkeypatch, capsys):
    apply = post._apply_codex

    def change(plan, **kw):
        install_mcp.update_codex_config(tmp_path, bootstrap=True)
        return apply(plan, **kw)

    monkeypatch.setattr(post, "_apply_codex", change)
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, b'{"issues":[],"auth":{"claims":{"expired":false}}}'),
    )
    assert post.post_install(tmp_path, yes=False, dry_run=False, uninstall=False, as_json=True) == 0
    mcp = json.loads(capsys.readouterr().out)["mcp"]
    assert mcp["status"] == "no change" and not mcp["changed"]


def test_explicit_refresh_modes(tmp_path, monkeypatch, binaries):
    private, other = binaries
    monkeypatch.setattr(auth, "codex_candidates", rt.codex_candidates)
    assert auth.AuthManager(tmp_path, codex_bin="")._codex_candidates() == ([], "disabled")
    assert auth.AuthManager(tmp_path, codex_bin=str(private))._codex_candidates()[0][0].path == str(private)
    monkeypatch.setenv("CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH", str(private))
    assert auth.AuthManager(tmp_path, codex_bin=str(private))._codex_candidates()[0][0].path == str(other)


def test_incompatible_probe_is_not_a_selection(binaries, monkeypatch):
    private, other = binaries
    monkeypatch.setattr(
        rt, "run_subprocess_tree_safe", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "node 22.0.0")
    )
    assert rt.find_codex_binary() is None
    assert post.plan_codex(True)["action"] == "error"


def test_unverified_pin(binaries, monkeypatch):
    private, other = binaries
    monkeypatch.setenv("DOT_BRIDGE_CODEX_BIN", str(other))
    other.write_text("bad")
    assert post.plan_codex(True)["action"] == "error"
    assert rt.find_codex_binary() is None


def test_manual_setup_rows():
    from dot_bridge.reference import manual_prose

    root = Path(__file__).resolve().parents[1]
    for name, marker, expected in [
        ("README.md", "| 1 | `codex app-server`", "newest"),
        ("README.md", "| `--scope` | Claude Code", "--claude-cli"),
        ("../cg_profile/README.md", "| `profiles.<name>.delegateEffort`", "max"),
    ]:
        lines = manual_prose((root / name).read_text(encoding="utf8")).splitlines()
        row = next(line for line in lines if line.startswith(marker))
        assert expected in row


@pytest.mark.parametrize("which", [0, 1])
def test_publication_reprobes(binaries, monkeypatch, which):
    plan = post.plan_codex(True)
    real = rt.run_subprocess_tree_safe

    def transient(argv, **kwargs):
        if argv[0] == str(binaries[which]):
            raise subprocess.TimeoutExpired(argv, 5)
        return real(argv, **kwargs)

    monkeypatch.setattr(rt, "run_subprocess_tree_safe", transient)
    with pytest.raises(ValidationError, match="changed"):
        post._apply_codex(plan, as_json=False)
    assert binaries[0].exists()


def test_shared_publication_lock(binaries, monkeypatch):
    from filelock import FileLock, Timeout

    check = post._check_private_plan
    state = []

    def observed(plan):
        try:
            with FileLock(str(binaries[0]) + ".lock", timeout=0):
                state.append("open")
        except Timeout:
            state.append("locked")
        check(plan)

    monkeypatch.setattr(post, "_check_private_plan", observed)
    post._apply_codex(post.plan_codex(True), as_json=False)
    assert state == ["locked"]
