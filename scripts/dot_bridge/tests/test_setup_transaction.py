# SPDX-License-Identifier: 0BSD
"""Setup must verify the launcher and the selected home before changing either."""

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import tomli_w
from filelock import FileLock

from dot_bridge import documentation, hosts, install_mcp, post_install, runtime_env
from dot_bridge.errors import ValidationError

ROOT = Path(__file__).resolve().parents[1]


def test_g02_setup_can_preview_guarded_port_move(tmp_path):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    record = root / "managed.json"
    record.write_text('{"mode":"worker","instance":"' + "p" * 32 + '","port":18871}')
    with FileLock(root / "gateway.owner"):
        result = install_mcp.setup_profile(tmp_path, port=18873, dry_run=True)
    assert "provider/catalog" in result["changes"]
    assert not (tmp_path / "config.toml").exists() and not (root / "gateway-settings.json").exists()


@pytest.mark.parametrize("custom", ["signed", "helper", "other-home"])
def test_s04_preserves_credentials_outside_managed_home(tmp_path, custom, monkeypatch):
    auth = install_mcp.managed_auth(tmp_path)
    _, auth["args"] = install_mcp.public_command(auth)
    auth["command"] = install_mcp.launcher_command(root=tmp_path / "other")
    if custom == "helper":
        auth["command"] = str(tmp_path / "different")
    if custom == "other-home":
        auth["args"][1] = str(tmp_path / "different")
    provider = {"auth": auth, "requires_openai_auth": custom == "signed"}
    config = tmp_path / "config.toml"
    config.write_text(tomli_w.dumps({"model_provider": "dot_bridge", "model_providers": {"dot_bridge": provider}}))
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    install_mcp.setup_profile(tmp_path)
    assert tomllib.loads(config.read_text())["model_providers"]["dot_bridge"] == provider
    assert hosts.checkout_moves({str(tmp_path): False}, install_mcp.project_root()) == []


@pytest.mark.parametrize("args", [[], ["mcp"], ["-P", "-m", "dot_bridge", "mcp"]])
@pytest.mark.parametrize("preview", [False, True])
def test_s01_foreign_command_precedes_provider_and_mcp(tmp_path, monkeypatch, args, preview):
    config = tmp_path / "config.toml"
    entry = {"command": str(tmp_path / "unrelated"), "args": args}
    original = tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}})
    config.write_text(original)
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    with pytest.raises(ValidationError, match="Another command"):
        install_mcp.setup_profile(tmp_path, port=18873, dry_run=preview)
    assert config.read_text() == original and list(tmp_path.iterdir()) == [config]


@pytest.mark.parametrize("args", [["exec", "mcp"], ["--config", "mcp", "doctor"]])
def test_s01_mcp_argument_does_not_prove_command_ownership(tmp_path, args):
    path = tmp_path / "config.toml"
    entry = {"command": install_mcp.launcher_command(), "args": args}
    path.write_text(tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}}))
    for remove in (False, True):
        with pytest.raises(ValidationError, match="Another command"):
            install_mcp.update_codex_config(tmp_path, bootstrap=True, dry_run=True, uninstall=remove)


def test_s01_explicit_install_keeps_private_environment(tmp_path):
    path = tmp_path / "config.toml"
    env = {"DOT_BRIDGE_WORKSPACE_ROOT": "custom path", "PODMAN": "custom runtime"}
    entry = dict(install_mcp.build_mcp_server_entry(tmp_path), env=env)
    original = tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}}).encode()
    path.write_bytes(original)
    for preview in (True, False):
        plan = install_mcp.update_codex_config(tmp_path, tool_set="full", dry_run=preview)
        assert plan["changed"] and "env" not in plan["entry"]
        if preview:
            assert path.read_bytes() == original
    updated = tomllib.loads(path.read_text())["mcp_servers"]["dot_bridge"]
    assert updated["args"][-2:] == ["--tool-set", "full"]
    assert updated["env"] == env
    saved = path.read_bytes()
    assert not install_mcp.update_codex_config(tmp_path, tool_set="full")["changed"]
    assert path.read_bytes() == saved


def test_s01_legacy_python_and_policy(tmp_path, monkeypatch):
    entry = {
        "command": sys.executable,
        "args": ["-P", "-m", "dot_bridge", "--config", "mcp", "mcp", "--tool-set=full"],
        "required": False,
        "enabled": False,
    }
    path = tmp_path / "config.toml"
    path.write_text(tomli_w.dumps({"mcp_servers": {"dot_bridge": entry}}))
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    assert install_mcp.setup_profile(tmp_path)["changed"]
    current = tomllib.loads(path.read_text())["mcp_servers"]["dot_bridge"]
    assert current["command"] == install_mcp.launcher_command()
    assert current["args"][2:7] == ["--config", "mcp", "mcp", "--tool-set", "full"]
    assert not current["enabled"] and not current["required"]


@pytest.mark.parametrize("custom_cwd", [False, True])
def test_s04_provider_migration_without_port(tmp_path, monkeypatch, custom_cwd):
    old = tmp_path / "gone"
    cwd = tmp_path / "work" if custom_cwd else old
    auth = dict(
        install_mcp.managed_auth(tmp_path),
        command=install_mcp.launcher_command(root=old),
        cwd=str(cwd),
        timeout_ms=12345,
    )
    provider = {"base_url": "http://127.0.0.1:19001/v1", "auth": auth, "request_max_retries": 7}
    data = {"model_provider": "dot_bridge", "model_providers": {"dot_bridge": provider}}
    config = tmp_path / "config.toml"
    original = tomli_w.dumps(data)
    config.write_text(original)
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    moves = hosts.checkout_moves({str(tmp_path): False}, install_mcp.project_root())
    assert len(moves) == 1 and moves[0]["source"] == str(old)
    assert "provider auth" in install_mcp.setup_profile(tmp_path, dry_run=True)["changes"]
    assert config.read_text() == original
    assert "provider auth" in install_mcp.setup_profile(tmp_path)["changes"]
    auth.update(command=install_mcp.launcher_command(), cwd=str(cwd if custom_cwd else install_mcp.project_root()))
    provider.update(stream_idle_timeout_ms=90000, stream_max_retries=6)
    assert tomllib.loads(config.read_text())["model_providers"]["dot_bridge"] == provider
    assert install_mcp.setup_profile(tmp_path)["status"] == "no change"


def test_s05_primary_unverified_and_other_document(tmp_path):
    row = dict(
        skill_installed=True,
        skill_current=False,
        skill_linked=True,
        skill_path=str(tmp_path / "link"),
        skill_link_target=str(tmp_path / "target"),
        skill_repair="repair",
        documents={"skills/dot-bridge/SKILL.md": {"status": "unverified"}, "AGENTS.md": {"status": "stale"}},
    )
    notes = hosts.skill_advisories({"codex": row})
    assert len(notes) == 2
    assert any("through link" in note and "target" in note and "repair" in note for note in notes)
    assert any("AGENTS.md" in note for note in notes)


def test_k02_compatible_cli_survives_repeat_and_explicit_choice(monkeypatch, tmp_path):
    old, private = str(tmp_path / "electron"), str(tmp_path / "private")
    candidates = [runtime_env.CodexCandidate(old, "electron"), runtime_env.CodexCandidate(private, "private")]
    monkeypatch.setattr(runtime_env, "codex_candidates", lambda *a, **kw: candidates)
    versions = {old: "0.1.0", private: post_install.CODEX}
    monkeypatch.setattr(runtime_env, "codex_binary_version", versions.get)
    monkeypatch.setattr(post_install, "codex_binary_version", versions.get)
    monkeypatch.setattr(post_install, "_provision_codex", lambda path: pytest.fail("unnecessary download"))
    for _ in range(2):
        assert runtime_env.find_codex_binary() == private
        plan = post_install.plan_codex(True)
        assert plan["action"] == "none"
        assert post_install._apply_codex(plan, as_json=False) == Path(private)
    candidates[0] = runtime_env.CodexCandidate(old, "explicit")
    assert runtime_env.find_codex_binary() == old


def test_k03_document_conflict_blocks_removal_then_repairs(tmp_path):
    install_mcp.update_codex_config(tmp_path)
    documentation.refresh(tmp_path)
    config = tmp_path / "config.toml"
    initial = config.read_bytes()
    skill = tmp_path / "skills/dot-bridge/SKILL.md"
    original = skill.read_bytes()
    skill.write_bytes(original + b"edit")
    for dry_run in (True, False):
        assert post_install.post_install(tmp_path, yes=True, dry_run=dry_run, uninstall=True) == 6
        assert skill.read_bytes() == original + b"edit" and config.read_bytes() == initial
        assert (tmp_path / "AGENTS.md").exists()
    skill.write_bytes(original)
    for _ in range(2):
        assert post_install.post_install(tmp_path, yes=True, dry_run=False, uninstall=True) == 0
        assert "mcp_servers" not in tomllib.loads(config.read_text())
        assert not skill.exists()


@pytest.mark.skipif(not shutil.which("sh"), reason="POSIX bootstrap requires sh")
def test_k01_shell_rejects_foreign_bin_before_preview(tmp_path):
    script = ROOT / "install.sh"
    uv = tmp_path / "uv"
    uv.write_text(
        """#!/bin/sh
case "$*" in
  --version) echo 'uv 0.12.0' ;;
  'tool dir --bin') echo "$PWD/foreign" ;;
  'tool dir') echo "$PWD/tools" ;;
  *) exit 2 ;;
esac
""",
        newline="\n",
    )
    uv.chmod(0o755)
    receipt = tmp_path / "tools/dot-bridge/uv-receipt.toml"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('[[tool.entrypoints]]\nname="dot_bridge"\ninstall-path="/another/bin/dot_bridge"\n')
    foreign = tmp_path / "foreign/dot_bridge"
    foreign.parent.mkdir()
    foreign.write_text("#!/bin/sh\ntouch invoked\n", newline="\n")
    foreign.chmod(0o755)
    shutil.copyfile(script, tmp_path / "install.sh")
    command = 'export XDG_DATA_HOME="$PWD" PATH="$PWD:$PATH"\nsh install.sh --uninstall --dry-run'
    result = subprocess.run(["sh", "-c", command], cwd=tmp_path, capture_output=True)
    assert result.returncode and not (tmp_path / "invoked").exists(), (result.stdout, result.stderr)
