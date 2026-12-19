# SPDX-License-Identifier: 0BSD
"""I63: validate the selected Claude CLI before planning or changing local MCP settings."""

import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from dot_bridge import hosts
from dot_bridge.cli import main
from dot_bridge.errors import ValidationError


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("source", ["option", "path", "desktop"])
def test_local_rejects_text_executable(tmp_path, monkeypatch, capsys, source, preview):
    monkeypatch.chdir(tmp_path)
    bindir = tmp_path / "CLI folder"
    bindir.mkdir()
    fake = bindir / ("claude.exe" if os.name == "nt" else "claude")
    fake.write_text("plain text without an executable header")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) if source == "path" else "")
    if source == "desktop":
        monkeypatch.setattr(hosts, "claude_desktop_cli", lambda: str(fake))
    config = tmp_path / ".claude.json"
    config.write_text("{}")
    args = [
        "--codex-home",
        str(tmp_path),
        "install-mcp",
        "--target",
        "claude-code",
        "--scope",
        "local",
        "--claude-config-dir",
        str(tmp_path),
        "--json",
    ]
    if source == "option":
        args.extend(["--claude-cli", str(fake)])
    if preview:
        args.append("--dry-run")
    assert main(args) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["code"] == "validation_error"
    error = result["error"]
    assert os.path.normcase(str(fake)) in os.path.normcase(error)
    assert "cannot run" in error and "--claude-cli PATH" in error
    assert config.read_text() == "{}"
    assert not list(tmp_path.glob(".claude.json.dot_bridge-backup-*"))
    assert not (tmp_path / ".claude").exists()


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize("source", ["option", "path", "desktop"])
def test_invalid_candidate_never_runs(tmp_path, monkeypatch, missing, source):
    path = tmp_path / ("missing.exe" if missing else "claude.txt")
    if not missing:
        path.write_text("not executable")
        path.chmod(0o644)
    # Discovery can race with removal or a permissions change.
    monkeypatch.setattr(hosts.shutil, "which", lambda name: str(path) if source == "path" else None)
    if source == "desktop":
        monkeypatch.setattr(hosts, "claude_desktop_cli", lambda: str(path))
    run = Mock()
    monkeypatch.setattr(hosts.subprocess, "run", run)
    with pytest.raises(ValidationError) as exc:
        hosts.find_claude_cli(path if source == "option" else None)
    reason = "is not a file" if missing else "is not executable"
    assert str(path) in str(exc.value) and reason in str(exc.value)
    assert "--claude-cli PATH" in str(exc.value)
    run.assert_not_called()


@pytest.mark.parametrize("reason", ["timed out", "status 7", None])
def test_bounded_version_probe(tmp_path, monkeypatch, reason):
    path = tmp_path / "my claude.exe"
    # A loadable x64 image header, so the header check passes and the mocked probe decides.
    dos = bytearray(64)
    dos[:2] = b"MZ"
    dos[60:64] = (64).to_bytes(4, "little")
    path.write_bytes(bytes(dos) + b"PE\0\0" + (0x8664).to_bytes(2, "little") + bytes(64))
    path.chmod(0o755)
    command = [str(path.resolve()), "--version"]
    run = Mock(return_value=subprocess.CompletedProcess(command, 7 if reason else 0))
    if reason == "timed out":
        run.side_effect = subprocess.TimeoutExpired(command, 5)
    monkeypatch.setattr(hosts.subprocess, "run", run)
    if reason:
        with pytest.raises(ValidationError) as exc:
            hosts.find_claude_cli(path)
        assert all(part in str(exc.value) for part in (str(path), reason, "--claude-cli PATH"))
    else:
        assert hosts.find_claude_cli(path) == {"path": command[0], "source": "option"}
    run.assert_called_once()
    assert run.call_args.args == (command,)
    options = run.call_args.kwargs
    assert 0 < options["timeout"] <= 10
    assert not options.get("shell")
    assert options["stdin"] == subprocess.DEVNULL
