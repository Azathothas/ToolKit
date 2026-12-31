# SPDX-License-Identifier: 0BSD
import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest

from dot_bridge import gateway, install_mcp
from dot_bridge.cli import main
from dot_bridge.profile_locks import FileLock


def managed_record(home):
    root = home / ".dot_bridge"
    root.mkdir()
    (root / "managed.json").write_text(json.dumps(dict(mode="worker", instance="a" * 32, port=24862)))
    return root


def test_preview_preserves_existing_lease_and_never_creates_one(tmp_path):
    root = managed_record(tmp_path)
    lease = root / "gateway.owner"
    for content in (None, b"unsupervised", b""):
        if content is not None:
            lease.write_bytes(content)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}
        assert gateway.managed_owner(tmp_path) == {"running": False}
        with gateway.provider_port(tmp_path, 24862, dry_run=True):
            pass
        assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}
    with FileLock(lease):
        assert gateway.managed_owner(tmp_path)["running"]


@pytest.mark.parametrize("change", ["provider", "replacement", "unused"])
def test_conditional_cleanup_revalidates_inside_lifecycle_lock(tmp_path, change, monkeypatch, capsys):
    root = managed_record(tmp_path)
    original_read = gateway._read_record
    reads = 0

    def read(path):
        nonlocal reads
        record = original_read(path)
        reads += 1
        if reads == 1:
            if change == "replacement":
                path.write_text(json.dumps({**record, "instance": "b" * 32}))
            if change == "provider":
                (tmp_path / "config.toml").write_text(
                    'model_provider = "dot_bridge"\n[model_providers.dot_bridge]\nbase_url = "http://127.0.0.1:24862/v1"\n'
                )
        else:
            assert FileLock(root / "setup.lock", is_singleton=True, timeout=10).is_locked
            assert (root / "gateway.lock").exists()
        return record

    monkeypatch.setattr(gateway, "_read_record", read)
    stop = Mock()
    monkeypatch.setattr(gateway, "_stop_managed", stop)
    with FileLock(root / "gateway.owner"):
        assert main(["--codex-home", str(tmp_path), "gateway", "stop", "--if-unused", "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
    assert reads == 2
    assert result["stopped"] is (change == "unused")
    if change == "unused":
        stop.assert_called_once()
    else:
        stop.assert_not_called()
        assert ("ownership changed" if change == "replacement" else "active provider") in result["warning"]


@pytest.mark.parametrize("custom", [True, False])
@pytest.mark.parametrize("args", [[], ["mcp", "--tool-set", "workers"]])
def test_checkout_move_migrates_only_launcher_cwd(tmp_path, monkeypatch, custom, args):
    old = tmp_path / "gone checkout"
    cwd = tmp_path / "workspace" if custom else old
    path = tmp_path / "config.toml"
    command = install_mcp.launcher_command(root=old)
    text = (
        f"[mcp_servers.dot_bridge]\ncommand = {json.dumps(command)}\n"
        f"cwd = {json.dumps(str(cwd))}\nargs = {json.dumps(args)}\nrequired = false\n"
    )
    path.write_text(text)
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    assert install_mcp.setup_profile(tmp_path, dry_run=True)["changed"]
    assert path.read_text() == text
    assert install_mcp.setup_profile(tmp_path)["changed"]
    entry = tomllib.loads(path.read_text())["mcp_servers"]["dot_bridge"]
    assert install_mcp.public_command(entry)[0] == install_mcp.launcher_command()
    assert Path(entry["cwd"]) == (cwd if custom else install_mcp.project_root())
    assert not entry["required"]
    assert not install_mcp.setup_profile(tmp_path)["changed"]


@pytest.mark.skipif(not shutil.which("pwsh") or not shutil.which("uv"), reason="PowerShell launcher needs pwsh and uv")
def test_powershell_preview_leaves_unsynced_environment_alone(tmp_path):
    checkout = install_mcp.project_root()
    env_dir = tmp_path / "unsynced"
    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(env_dir), UV_OFFLINE="1")
    launcher = checkout / "dot_bridge.ps1"
    home = tmp_path / "fixture"
    home.mkdir()
    for args in (
        ["install", "--dest", str(tmp_path / "bin"), "--dry-run"],
        ["setup-profile", "--dry-run"],
        ["gateway", "status", "--owner-only"],
    ):
        proc = subprocess.run(
            ["pwsh", "-NoProfile", "-File", str(launcher), "--codex-home", str(home), *args, "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)
        assert not (tmp_path / "bin").exists()
        assert not list(home.iterdir())
        if args[0] == "install":
            assert not env_dir.exists()
            env_dir.mkdir()
            (env_dir / "sentinel").write_text("untouched")
        else:
            assert list(env_dir.iterdir()) == [env_dir / "sentinel"]
            assert (env_dir / "sentinel").read_text() == "untouched"
