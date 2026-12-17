# SPDX-License-Identifier: 0BSD
"""`dot_bridge claude` and `fleet` start a stopped gateway with an empty environment for its settings."""

import os
import subprocess
import sys

import pytest

from dot_bridge import gateway


def test_an_empty_environment_still_finds_the_home_folder(tmp_path):
    env = gateway.child_env(tmp_path, None, {})
    probe = subprocess.run(
        [sys.executable, "-I", "-c", "from pathlib import Path; print(Path.home())"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr
    assert os.path.isdir(probe.stdout.strip())
    assert any(key.upper() == "PATH" for key in env)


@pytest.mark.parametrize("environ", [{}, {"DOT_BRIDGE_DEFAULT_PLANE": "codex", "Path": "X"}])
def test_no_bridge_setting_leaks_into_the_child(tmp_path, monkeypatch, environ):
    monkeypatch.setenv("DOT_BRIDGE_DEFAULT_PLANE", "codex")
    env = gateway.child_env(tmp_path, None, environ)
    assert not [key for key in env if key.upper().startswith("DOT_BRIDGE_")]
    assert len({key.upper() for key in env}) == len(env)
    if environ:
        assert env["Path"] == "X"
