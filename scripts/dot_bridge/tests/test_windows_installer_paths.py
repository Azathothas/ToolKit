# SPDX-License-Identifier: 0BSD
"""The Windows installer with a user name outside ASCII."""

import json
import os
import subprocess
import sys

import pytest
from test_install_layout import ROOT, ask, windows

# The first name is in the code page of Western Europe, but not at the same place in the one of the console.
NAMES = ["J\u00fcrgen M\u00fcller", "\u0141ukasz \u5c71\u7530"]


@pytest.fixture
def user(tmp_path, request):
    """A Windows user with this name, whose folders are all in the test."""
    home, places = tmp_path / request.param, {}
    for name, folder in dict(
        USERPROFILE="", HOME="", LOCALAPPDATA="local", APPDATA="roaming", CODEX_HOME="codex", TEMP="temp", TMP="temp"
    ).items():
        (home / folder).mkdir(parents=True, exist_ok=True)
        places[name] = str(home / folder)
    places.update(UV_OFFLINE="1", UV_CACHE_DIR=ask("uv", "cache", "dir"))
    places.update(UV_PYTHON_INSTALL_DIR=ask("uv", "python", "dir"), CLAUDE_CONFIG_DIR=str(home / "claude"))
    places.update(UV_TOOL_DIR=str(home / "tools"), UV_TOOL_BIN_DIR=str(home / "bin"))
    places["CG_PROFILES_CONFIG"] = str(home / "profiles.json")
    places["PATH"] = str(home / "bin") + os.pathsep + os.environ["PATH"]
    dropped = ("PYTHONPATH", "PYTHONHOME", "PYTHONUTF8", "PYTHONIOENCODING", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
    env = {k: v for k, v in os.environ.items() if k not in dropped} | places

    def run(*argv, expected=(0,)):
        done = subprocess.run(argv, env=env, cwd=home, capture_output=True, encoding="utf-8", errors="replace")
        assert done.returncode in expected, (argv, done.returncode, done.stdout[-1500:], done.stderr[-1500:])
        return done.stdout

    return home, run


def installer(*flags):
    shell = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
    return [*shell, ROOT / "install.ps1", *flags, "-Yes"]


@windows
@pytest.mark.parametrize("user", NAMES, indirect=True, ids=["western", "other"])
def test_the_installer_reads_a_folder_outside_ascii(user):
    home, run = user
    bridge = home / "bin/dot_bridge.exe"
    run("uv", "tool", "install", "--python", sys.executable, ROOT)
    base = (home / "tools/dot-bridge/uv-receipt.toml").read_bytes()
    run(*installer("-Source", ROOT), expected=(0, 10))
    # Before, it saw no installation there, and uv replaced the folder below the programs that run.
    assert (home / "tools/.dot-bridge-active").is_file()
    assert (home / "tools/dot-bridge/uv-receipt.toml").read_bytes() == base
    assert json.loads(run(bridge, "version", "--json"))["launcher"] == str(bridge)
