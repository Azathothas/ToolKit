"""Offline reproductions for the 0.1.2 installation upgrade."""
# SPDX-License-Identifier: 0BSD

import io
import json
import os
import shutil
import subprocess
import tomllib
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import tomli_w
from test_agent_tools import call, client

from dot_bridge import cli, install_mcp, post_install, runtime_env

OLD_NAME = "Dot Bridge (estimated USD)"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The reporter's default home, with local checks and no inherited installer options."""
    root = tmp_path / ".codex"
    assert Path.home() == tmp_path
    root.mkdir()
    for key in ("CODEX_HOME", "UV_OFFLINE", "UV_PYTHON_INSTALL_DIR", "DOT_BRIDGE_CODEX_CLI_VERSION"):
        monkeypatch.delenv(key, raising=False)
    binary = tmp_path / "codex.exe"
    binary.touch()
    monkeypatch.setattr(
        runtime_env, "codex_candidates", lambda *a, **k: [runtime_env.CodexCandidate(str(binary), "path")]
    )
    monkeypatch.setattr(runtime_env, "codex_binary_version", lambda p: "0.177.4")
    claims = SimpleNamespace(is_expired=lambda: False, plan_days_remaining=lambda: None)
    credentials = SimpleNamespace(
        claims=claims, last_refresh_advisory="Local fixture", to_safe_dict=lambda: {"claims": {"expired": False}}
    )
    monkeypatch.setattr(cli, "load_auth_file", lambda path: credentials)
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    # This synthetic installation has its own default port. The host may already run a gateway.
    monkeypatch.setattr("dot_bridge.gateway._port_free", lambda port: port == 18426)

    def local_doctor(argv, **kwargs):
        if "configuration" in argv:
            assert "verify" in argv
            return subprocess.CompletedProcess(argv, 1, b"{}", b"")
        assert argv[3] == "dot_bridge" and "doctor" in argv
        with redirect_stdout(io.StringIO()) as stream:
            status = cli.main(argv[4:])
        return subprocess.CompletedProcess(argv, status, stream.getvalue().encode(), b"")

    monkeypatch.setattr(
        post_install, "subprocess", SimpleNamespace(run=local_doctor, SubprocessError=subprocess.SubprocessError)
    )
    return root


def run(*args):
    with redirect_stdout(io.StringIO()) as stdout:
        code = cli.main([*args, "--json"])
    return code, json.loads(stdout.getvalue())


def config(home):
    return tomllib.loads((home / "config.toml").read_text(encoding="utf8"))


def mcp(home):
    return config(home)["mcp_servers"]["dot_bridge"]


def codex_mcp_check(entry, **overrides):
    """Offline equivalent of the reported codex doctor mcp.config input check.

    An invocation-only env table cannot satisfy the host's forwarding requirements.
    """
    effective = {**entry, **overrides}
    return "fail" if any(name not in os.environ for name in effective.get("env_vars", [])) else "ok"


def test_i66_default_install(home):
    assert "CODEX_HOME" not in os.environ
    status, receipt = run("post-install")
    assert status == 0
    entry = mcp(home)
    assert install_mcp.public_command(entry)[1] == ["--codex-home", str(home), "mcp"]
    assert entry["required"] and receipt["mcp"]["changed"]
    codex = codex_mcp_check(entry)
    code, report = run("doctor")
    assert codex == "ok"
    assert code == 0 and report["issues"] == []
    assert report["mcp_config"]["has_codex_home_arg"]
    assert not report["mcp_config"]["has_env_vars_codex_home"]


def legacy_install(home):
    """Recreate the exact MCP table from 0.1.2 without depending on Git at test time."""
    entry = install_mcp.build_mcp_server_entry(home)
    entry["command"], entry["args"] = install_mcp.public_command(entry)
    entry["env_vars"] = ["CODEX_HOME"]
    (home / "config.toml").write_text(tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}}), encoding="utf8")
    return entry


def test_i67_upgrade_with_overrides(home):
    entry = legacy_install(home)
    before = (home / "config.toml").read_bytes()
    assert entry["required"] and install_mcp.public_command(entry)[1][:2] == ["--codex-home", str(home)]
    assert codex_mcp_check(entry) == "fail"
    _, report = run("doctor")
    assert report["mcp_config"]["has_env_vars_codex_home"]
    # A configured worker can still complete a whole turn on a synthetic transport.
    bundle = Mock()
    bundle.sessions.model_resolver.resolve.return_value = ("gpt-6.3-astra", "medium", 872000)
    bundle.sessions.model_resolver.get_catalog.return_value = []

    def turn(prompt, **kw):
        kw["on_thread_ready"]("fixture")
        return SimpleNamespace(status="completed", text="done", usage={}, turn_id="fixture")

    bundle.asb.run_turn.side_effect = turn
    server = client(Path(entry["args"][1]), "offline", bundle)
    try:
        assert not call(server, "spawn", name="check", prompt="test", ephemeral=True)["isError"]
        assert call(server, "wait", names=["check"], timeout=2)["content"][0]["text"] == "done"
        assert not call(server, "close", name="check")["isError"]
    finally:
        server.close()
    pin = {"CODEX_HOME": str(home)}
    variants = [{"env_vars": []}, {"env_vars": [], "env": pin}, {"env": pin}, {}]
    assert [codex_mcp_check(entry, **v) for v in variants] == ["ok", "ok", "fail", "fail"]
    assert before == (home / "config.toml").read_bytes()
    code, receipt = run("post-install")
    assert code == 0 and receipt["mcp"]["changed"]
    assert codex_mcp_check(mcp(home)) == "ok"
    assert not run("post-install")[1]["mcp"]["changed"]


def test_i67_old_doctor(home):
    legacy_install(home)
    code, report = run("doctor")
    assert code == 1
    assert any("CODEX_HOME" in issue and "post-install" in issue and str(home) in issue for issue in report["issues"])


@pytest.mark.parametrize("command", ["install-mcp", "post-install", "setup-profile"])
def test_i67_generated_and_custom_names(home, command, monkeypatch):
    entry = legacy_install(home)
    entry.update(
        env={"CODEX_HOME": str(home)}, env_vars=["CODEX_HOME", "KEEP", "UV_PYTHON_INSTALL_DIR", "EXTRA", "UV_OFFLINE"]
    )
    path = home / "config.toml"
    path.write_text(tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}}), encoding="utf8")
    monkeypatch.setenv("KEEP", "1")
    monkeypatch.setenv("EXTRA", "1")
    monkeypatch.setenv("UV_OFFLINE", "1")
    argv = ["--codex-home", str(home), command]
    before = path.read_bytes()
    assert run(*argv, "--dry-run")[0] == 0 and path.read_bytes() == before
    assert run(*argv)[0] == 0
    assert mcp(home)["env_vars"] == ["KEEP", "EXTRA", "UV_OFFLINE"]
    assert mcp(home)["env"] == entry["env"]
    monkeypatch.delenv("UV_OFFLINE")
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(home))
    assert run(*argv)[0] == 0
    assert mcp(home)["env_vars"] == ["KEEP", "EXTRA", "UV_PYTHON_INSTALL_DIR"]
    previous = path.read_bytes()
    assert run(*argv)[0] == 0 and path.read_bytes() == previous


def test_i66_explicit_pin(home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(home.parent / "other"))
    entry = install_mcp.build_mcp_server_entry(home)
    assert install_mcp.public_command(entry)[1][:2] == ["--codex-home", str(home)]
    assert "CODEX_HOME" not in entry["env_vars"]


def test_u1_new_provider():
    assert install_mcp.DEFAULT_MODEL_PROVIDER_NAME == "Dot Bridge"
    assert install_mcp.build_model_provider_entry()["name"] == "Dot Bridge"


@pytest.mark.parametrize("command", ["post-install", "install-mcp", "setup-profile", "profile-port"])
@pytest.mark.parametrize("old,expected", [(OLD_NAME, "Dot Bridge"), ("My USD gateway", "My USD gateway")])
@pytest.mark.parametrize("active", ["dot_bridge", "openai"])
def test_u1_upgrade(home, command, old, expected, active, monkeypatch):
    # A synthetic profile has no running gateway or picker. Isolate the migration check.
    from dot_bridge import desktop

    monkeypatch.setattr(desktop, "doctor_section", lambda *a, **k: ({}, [], []))
    path = home / "config.toml"
    provider = install_mcp.build_model_provider_entry(name=old)
    provider["request_max_retries"] = 9
    other = {"name": OLD_NAME}
    data = {"model_provider": active, "model_providers": {"dot_bridge": provider, "other": other}}
    path.write_text(tomli_w.dumps(data), encoding="utf8")
    if command == "profile-port":
        argv = ["setup-profile", "--port", "18426"]
    else:
        argv = [command]
    args = ["--codex-home", str(home), *argv]
    before = path.read_bytes()
    status, preview = run(*args, "--dry-run")
    assert status == 0 and path.read_bytes() == before
    status, receipt = run(*args)
    assert status == 0
    current = config(home)
    updated = current["model_providers"]["dot_bridge"]
    assert updated["name"] == expected
    assert updated["request_max_retries"] == 9
    assert current["model_provider"] == active
    assert current["model_providers"]["other"] == other
    if command != "profile-port" or active == "openai":
        assert updated == {**provider, "name": expected}
    after = path.read_bytes()
    assert run(*args)[0] == 0 and path.read_bytes() == after


def test_u1_provider_only_preview(home):
    assert run("install-mcp")[0] == 0
    data = config(home)
    data["model_providers"] = {"dot_bridge": {"name": OLD_NAME, "requires_openai_auth": True}}
    path = home / "config.toml"
    path.write_text(tomli_w.dumps(data), encoding="utf8")
    before = path.read_bytes()
    status, preview = run("install-mcp", "--dry-run")
    row = preview["results"][0]
    assert status == 0 and row["provider_changed"] and row["changed"] and not row["mcp_changed"]
    assert path.read_bytes() == before
    assert run("install-mcp")[0] == 0
    assert config(home)["model_providers"]["dot_bridge"] == {"name": "Dot Bridge", "requires_openai_auth": True}


def test_i67_upgrade_without_list(home):
    entry = legacy_install(home)
    del entry["env_vars"]
    (home / "config.toml").write_text(tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}}))
    assert run("post-install")[0] == 0
    assert codex_mcp_check(mcp(home)) == "ok"
    assert not run("post-install")[1]["mcp"]["changed"]


def test_u1_managed_auth_migration(home):
    provider = {"name": OLD_NAME, "auth": install_mcp.managed_auth(home), "stream_max_retries": 2}
    provider["auth"]["command"] = install_mcp.launcher_command(root=home / "previous")
    data = {"model_provider": "dot_bridge", "model_providers": {"dot_bridge": provider}}
    (home / "config.toml").write_text(tomli_w.dumps(data))
    assert run("--codex-home", str(home), "setup-profile")[0] == 0
    updated = config(home)["model_providers"]["dot_bridge"]
    assert updated["name"] == "Dot Bridge"
    assert updated["auth"]["command"] == install_mcp.launcher_command()
    assert updated["stream_max_retries"] == 2


def test_u1_provider_reinstall(home):
    install_mcp.update_codex_provider_config(home, name="My provider")
    install_mcp.update_codex_provider_config(home)
    assert config(home)["model_providers"]["dot_bridge"]["name"] == "My provider"
    install_mcp.update_codex_provider_config(home, name="Dot Bridge")
    assert config(home)["model_providers"]["dot_bridge"]["name"] == "Dot Bridge"


def test_u1_cg_profile_install(home):
    """Run the profile install loop and pass its actual setup arguments to the offline CLI."""
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell unavailable")
    folder = Path(__file__).resolve().parents[2] / "cg_profile"
    script = """
    $ErrorActionPreference='Stop'
    . './cg_profile.ps1'
    function Get-ChatGptInstances {}
    function Invoke-ProfileGateway {throw 'Unexpected gateway action'}
    function Test-UnconfiguredGatewayRecord {return $false}
    function Write-Ok($Message) { $script:Summary=$Message }
    function Invoke-DotBridgeJson($Arguments) {
        $script:SetupArgs=$Arguments
        [pscustomobject]@{changed=$true; dry_run=$false; backend='codex';changes=@('provider name');notices=@()}
    }
    $view=[pscustomobject]@{Name='demo'; EffectiveCodexDir=$env:FD_TEST_HOME; IsDefault=$false;
        SharesCodexHome=$false; Gateway=$null; DelegateEffort='xhigh'}
    Install-BridgeProfiles @{} @($view)
    @{args=$script:SetupArgs;summary=$script:Summary} | ConvertTo-Json -Compress
    """
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=folder,
        capture_output=True,
        text=True,
        timeout=20,
        env={**os.environ, "FD_TEST_HOME": str(home)},
    )
    assert result.returncode == 0, result.stderr
    installed = json.loads(result.stdout)
    argv = installed["args"]
    assert argv[:3] == ["--codex-home", str(home), "setup-profile"] and argv[-1] == "--json"
    path = home / "config.toml"
    path.write_text(tomli_w.dumps({"model_provider": "openai", "model_providers": {"dot_bridge": {"name": OLD_NAME}}}))
    status, receipt = run(*argv[:-1])
    assert status == 0 and "provider name" in receipt["changes"]
    assert config(home)["model_providers"]["dot_bridge"]["name"] == "Dot Bridge"
    assert "provider unchanged" not in installed["summary"]


def test_u1_inactive_name_only(home):
    entry = {"name": OLD_NAME, "auth": install_mcp.managed_auth(home)}
    entry["auth"]["command"] = install_mcp.launcher_command(root=home / "other")
    path = home / "config.toml"
    path.write_text(tomli_w.dumps({"model_provider": "openai", "model_providers": {"dot_bridge": entry}}))
    for extra in (["--dry-run"], []):
        status, receipt = run("--codex-home", str(home), "setup-profile", *extra)
        assert status == 0 and "provider name" in receipt["changes"]
        assert "provider auth" not in receipt["changes"]
    assert config(home)["model_providers"]["dot_bridge"] == {**entry, "name": "Dot Bridge"}


def test_u1_preserve_exact_label(home):
    path = home / "config.toml"
    label = "  Custom display name  "
    data = {"model_provider": "dot_bridge", "model_providers": {"dot_bridge": {"name": label}}}
    path.write_text(tomli_w.dumps(data))
    assert run("--codex-home", str(home), "setup-profile", "--port", "18426")[0] == 0
    assert config(home)["model_providers"]["dot_bridge"]["name"] == label
