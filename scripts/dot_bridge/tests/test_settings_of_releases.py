# SPDX-License-Identifier: 0BSD
"""Client files that released versions wrote themselves: install, update and uninstall of this version on them."""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import history
import pytest

from dot_bridge import client_entries, hosts, install_mcp
from dot_bridge.profiles import ProfileContext

CODEX = b"""# mine\r
model = "example"  # keep\r
\r
[mcp_servers.other]\r
command = 'other'\r
\r
[[skills]]\r
name = "J\xc3\xbcrgen"\r
"""
CLAUDE = (
    '{\n    "theme": "dark",\n    "mcpServers": {\n        "other": {"command": "J\u00fcrgen"}\n    }\n}\n'.encode()
)

# The old program writes both files in its own way. Only its launcher and the client program are stand-ins.
WRITE = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from dot_bridge import hosts, install_mcp
from dot_bridge.profiles import ProfileContext
assert hosts.__file__.startswith(sys.argv[1]), hosts.__file__
home, launcher, form = Path(sys.argv[2]), sys.argv[3], sys.argv[4]
for module in (hosts, install_mcp):
    if hasattr(module, "launcher_command"): module.launcher_command = lambda **_: launcher
hosts.CHECKOUT = {"root": sys.argv[1]} if form == "python" else {}
hosts.find_claude_cli = lambda *_: None
install_mcp.update_codex_config(home)
hosts.install_claude(ProfileContext("default", home, "test"), "claude-code", None, "user", None, False, False)
"""


@pytest.fixture(scope="module", params=["0.1.17", "0.1.20", "0.2.0"])
def release(request, tmp_path_factory):
    return history.unpack(tmp_path_factory.mktemp("release"), "dot-bridge-v" + request.param, "src") / "src"


@pytest.fixture
def person(release, isolated_env, monkeypatch, request):
    """A user whose files the old release wrote, with an installation that is somewhere else now."""
    monkeypatch.setattr(Path, "home", lambda: isolated_env)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for name in install_mcp._UV_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    home, claude = isolated_env / ".codex", isolated_env / ".claude.json"
    home.mkdir(exist_ok=True)
    (isolated_env / ".claude").mkdir(exist_ok=True)
    (home / "config.toml").write_bytes(CODEX)
    claude.write_bytes(CLAUDE)
    end = ".exe" if os.name == "nt" else ""
    old, new = isolated_env / "gone" / ("dot_bridge" + end), isolated_env / "bin" / ("dot_bridge" + end)
    new.parent.mkdir(exist_ok=True)
    new.touch(mode=0o755)
    form = getattr(request, "param", "path")
    written = {"wrapper": str(isolated_env / "gone" / "dot_bridge.ps1"), "name": "dot_bridge"}.get(form, str(old))
    env = {**os.environ, "HOME": str(isolated_env), "USERPROFILE": str(isolated_env), "CODEX_HOME": str(home)}
    argv = [sys.executable, "-B", "-c", WRITE, str(release), str(home), written, form]
    subprocess.run(argv, env=env, check=True, timeout=120, stdout=subprocess.DEVNULL)
    monkeypatch.setattr(hosts, "find_claude_cli", lambda *_: None)
    monkeypatch.setattr(client_entries.shutil, "which", lambda _: str(new))
    entry = tomllib.loads((home / "config.toml").read_text("utf-8"))["mcp_servers"]["dot_bridge"]
    assert entry["command"] == written and "mcp" in entry["args"]
    return home, claude, str(new)


def servers(home, claude):
    config = tomllib.loads((home / "config.toml").read_text("utf-8"))
    return config["mcp_servers"], json.loads(claude.read_text("utf-8"))["mcpServers"]


FORMS = pytest.mark.parametrize("person", ["path", "name", "wrapper", "python"], indirect=True)


@FORMS
@pytest.mark.parametrize("way", ["install", "update", "post-install"])
def test_the_entry_of_a_release_is_taken_over(person, way):
    """Its launcher is gone or was a PATH name. Nobody but the owner of the entry may be refused, and it is ours."""
    home, claude, launcher = person
    codex = dict(install={}, update=dict(preserve_settings=True)).get(way, dict(bootstrap=True))
    ctx = ProfileContext("default", home, "test")

    def run():
        done = install_mcp.update_codex_config(home, command=launcher, **codex)
        args = (ctx, "claude-code", None, "user", None, False, False)
        return done, hosts.install_claude(*args, command=launcher, existing_only=way == "update")

    run()
    for entries in servers(home, claude):
        entry = entries["dot_bridge"]
        assert entry["args"] == ["--codex-home", str(home.resolve()), "mcp"] and entry["command"] == launcher
        assert entries["other"]["command"] in ("other", "J\u00fcrgen")
    text = (home / "config.toml").read_bytes()
    assert b"\r\n" in text and b'model = "example"  # keep\r\n' in text and b'"J\xc3\xbcrgen"' in text
    assert not any(row["changed"] for row in run())


@FORMS
@pytest.mark.parametrize("taken_over", [False, True])
def test_the_uninstall_leaves_the_files_of_the_user(person, taken_over):
    home, claude, launcher = person
    ctx = ProfileContext("default", home, "test")
    if taken_over:
        install_mcp.update_codex_config(home, command=launcher)
        hosts.install_claude(ctx, "claude-code", None, "user", None, False, False, command=launcher)
    install_mcp.update_codex_config(home, command=launcher, uninstall=True)
    hosts.install_claude(ctx, "claude-code", None, "user", None, True, False, command=launcher)
    assert tomllib.loads((home / "config.toml").read_text("utf-8")) == tomllib.loads(CODEX.decode())
    assert (home / "config.toml").read_bytes().rstrip() == CODEX.rstrip()
    assert json.loads(claude.read_bytes()) == json.loads(CLAUDE)


@pytest.mark.parametrize("command", ["dot-bridge", "dot-bridge.exe", "folder"])
def test_the_second_name_of_the_program_is_ours(isolated_env, monkeypatch, command):
    """Each release installs dot_bridge and dot-bridge. An entry with the second one was refused as foreign."""
    home = isolated_env / ".codex"
    home.mkdir(exist_ok=True)
    launcher = isolated_env / "dot_bridge"
    launcher.touch()
    monkeypatch.setattr(client_entries.shutil, "which", lambda _: str(launcher))
    if command == "folder":
        command = str(isolated_env / "gone" / "dot-bridge")
    entry = {"command": command, "args": ["--codex-home", str(home), "mcp", "--tool-set", "agents"]}
    row, repaired = client_entries.examine(entry, str(launcher))
    assert row["action"] == "repair" if command != str(isolated_env / "gone" / "dot-bridge") else row["problem"]
    assert repaired is None or repaired["args"] == entry["args"][:3]
    (home / "config.toml").write_text(f"[mcp_servers.dot_bridge]\ncommand = {json.dumps(command)}\nargs = ['mcp']\n")
    install_mcp.update_codex_config(home, command=str(launcher), preserve_settings=True)
    assert tomllib.loads((home / "config.toml").read_text())["mcp_servers"]["dot_bridge"]["command"] == str(launcher)


def test_the_advice_at_the_uninstall_can_be_followed(isolated_env, monkeypatch):
    """An entry with the PATH name got the command of the installer, and that refused it."""
    monkeypatch.setattr(Path, "home", lambda: isolated_env)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(hosts, "find_claude_cli", lambda *_: None)
    monkeypatch.setattr(client_entries.shutil, "which", lambda _: None)
    home, claude = isolated_env / ".codex", isolated_env / ".claude.json"
    for folder in (home, isolated_env / ".claude"):
        folder.mkdir(exist_ok=True)
    entry = {"command": "dot_bridge", "args": ["--codex-home", str(home), "mcp"]}
    claude.write_text(json.dumps({"mcpServers": {"dot_bridge": entry}}))
    (line,) = client_entries.still_connected(home, str(isolated_env / "dot_bridge"))
    assert "install-mcp --target claude-code --uninstall`" in line
    ctx = ProfileContext("default", home, "test")
    hosts.install_claude(ctx, "claude-code", None, "user", None, True, False)
    assert "dot_bridge" not in json.loads(claude.read_text())["mcpServers"]
    claude.write_text(json.dumps({"mcpServers": {"dot_bridge": {"command": "dot_bridge", "args": ["mcp"]}}}))
    (line,) = client_entries.still_connected(home, str(isolated_env / "dot_bridge"))
    assert line.endswith("Remove that entry.")  # It names no home, so no command of ours removes it.
