# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import sys
import tomllib
import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="This program runs on the machine, which is Linux.")
def test_read_only_inventory(tmp_path):
    from dot_bridge.compute_spec_export import inspect_program, render

    token = "ghp_" + "Q" * 30
    env = dict(os.environ, HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM="1")

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True, capture_output=True)

    git("init", "-b", "main")
    git("remote", "add", "origin", "https://example.invalid/o/r")
    git("config", "--global", "user.name", "Example")
    (tmp_path / ".bashrc").write_text(token)
    result = subprocess.run(
        [sys.executable, "-c", inspect_program(), json.dumps([str(tmp_path)]), "0"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert token not in result.stdout
    text = render({"guest_options": {"size": "2v4g8d"}, "ttl_seconds": 60}, json.loads(result.stdout), [])
    data = tomllib.loads(text)
    assert data["machine"]["size"] == "2v4g8d" and data["machine"]["ttl"] == "60s"
    assert data["repo"] == [dict(path=str(tmp_path), url="https://example.invalid/o/r", ref="main")]
    assert data["git"] == {"name": "Example"} and "# User file: ~/.bashrc" in text
    assert token not in text


def test_sensitive_remote_not_exported():
    from dot_bridge.compute_spec_export import render

    url = "https://user:private@example.invalid/r"
    text = render({}, dict(repo=[dict(url=url, path="/workspace/r", ref="main")], comments=[]), [])
    assert "private" not in text and "repo" not in tomllib.loads(text)


def test_installed_packages_after_allocation_only(tmp_path, monkeypatch):
    import datetime
    import gzip
    from dot_bridge import compute_spec_inventory as probe

    with gzip.open(tmp_path / "history.log.1.gz", "wt") as f:
        f.write(
            "Start-Date: 2026-01-01  00:00:00\nInstall: base:amd64 (1)\n"
            "Start-Date: 2026-02-01  00:00:00\nInstall: after:amd64 (2), removed:amd64 (1)\n"
        )
    monkeypatch.setattr(probe, "Path", lambda unused: tmp_path)
    monkeypatch.setattr(
        probe, "read", lambda *args: "base:amd64 install ok installed\nafter:amd64 install ok installed"
    )
    assert probe.additions(datetime.datetime(2026, 1, 15).timestamp()) == ["after:amd64"]
