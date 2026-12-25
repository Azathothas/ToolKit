# SPDX-License-Identifier: 0BSD
"""The Windows installer keeps its generations outside uv's tools folder, which must hold only package names."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import test_h6_update

from dot_bridge import release_layout, upgrade_install

ROOT = Path(__file__).resolve().parents[1]
layout = test_h6_update.layout
windows = pytest.mark.skipif(os.name != "nt", reason="Windows installer")
OLD = "1" * 32


def install(candidate, private_bin):
    candidate.mkdir(parents=True)
    private_bin.mkdir()
    for name in upgrade_install.NAMES:
        (private_bin / name).write_bytes(b"new")


def update(root, bins, *steps):
    upgrade_install.open_store(root, bins, root.parents[1] / "local")
    upgrade_install.replace(root, bins, *steps)


def folders(tools):
    return sorted(p.name for p in tools.iterdir() if p.is_dir())


@pytest.fixture
def earlier(layout, tmp_path):
    """The tools folder that an earlier installer leaves behind."""
    root, bins = layout
    (tmp_path / "local").mkdir()
    folder = root.parent / (".dot-bridge-install-" + OLD)
    (folder / "tools").mkdir(parents=True)
    root.rename(folder / "tools/dot-bridge")
    (root.parent / ".dot-bridge-active").write_text(OLD)
    return root, bins, folder


def test_update_leaves_only_package_names_in_the_tools_folder(earlier, monkeypatch):
    root, bins, folder = earlier
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: False)
    seen = []

    def check(*_):
        # A `uv tool list` during the update must work as well as it did before.
        seen.append(folders(root.parent))

    update(root, bins, install, check)
    assert seen == [[folder.name]]
    upgrade_install.retire(root, bins)
    assert folders(root.parent) == []
    # The previous version keeps its grace period in the new place.
    assert (upgrade_install.store(root) / OLD / "tools/dot-bridge/Lib/held").read_bytes() == b"working"
    assert upgrade_install.current(root)[1].is_dir()


def test_previous_version_stays_in_place_while_a_program_uses_it(earlier, monkeypatch):
    root, bins, folder = earlier
    update(root, bins, install, lambda *_: None)
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: True)
    upgrade_install.retire(root, bins)
    assert (folder / "tools/dot-bridge/Lib/held").read_bytes() == b"working"
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: False)
    upgrade_install.retire(root, bins)
    assert not folder.exists()


def test_failed_update_keeps_the_previous_version_selected(earlier):
    root, bins, folder = earlier

    def fail(*_):
        raise ValueError("injected failure")

    with pytest.raises(ValueError, match="injected"):
        update(root, bins, install, fail)
    upgrade_install.recover(root, bins)
    assert upgrade_install.current(root) == (OLD, folder / "tools/dot-bridge")
    assert (folder / "tools/dot-bridge/Lib/held").read_bytes() == b"working"
    assert all((bins / name).read_text() == name for name in upgrade_install.NAMES)


@pytest.mark.skipif(not os.path.isdir("/dev/shm"), reason="needs a second volume")
def test_tools_folder_on_another_volume_keeps_the_generations_beside_it(earlier):
    root, bins, _ = earlier
    with tempfile.TemporaryDirectory(dir="/dev/shm") as data:
        if os.stat(data).st_dev == root.parent.stat().st_dev:
            pytest.skip("needs a second volume")
        upgrade_install.open_store(root, bins, data)
        assert os.listdir(data) == []
    upgrade_install.replace(root, bins, install, lambda *_: None)
    assert upgrade_install.store(root).parent == root.parent.parent / "DotBridge/installs"
    assert (upgrade_install.current(root)[1]).is_dir()


def test_transactions_of_an_earlier_installer_are_finished(earlier, monkeypatch):
    root, bins, folder = earlier
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: False)
    tools, owner = root.parent, json.dumps([str(root), str(bins)])
    failed = "2" * 32
    # An interrupted update, and a removal that stopped halfway.
    stage = tools / ".dot-bridge-rollback"
    stage.mkdir()
    (stage / "owner.json").write_text(owner)
    (stage / "plan.json").write_text(json.dumps({"old": OLD, "new": failed}))
    (tools / (".dot-bridge-install-" + failed)).mkdir()
    gone, by = "3" * 32, "4" * 32
    retiring = tools / (".dot-bridge-retire-" + by)
    retiring.mkdir()
    (retiring / "owner.json").write_text(owner)
    (retiring / "plan.json").write_text(json.dumps({"old": gone, "new": by}))
    (retiring / "committed").touch()
    (retiring / "inactive-since").write_text("1")
    tomb = tools / f".dot-bridge-install-{gone}.retired-{by}"
    (tomb / "deleting").mkdir(parents=True)

    upgrade_install.open_store(root, bins, root.parents[1] / "local")
    upgrade_install.recover(root, bins)
    upgrade_install.retire(root, bins)
    assert folders(tools) == [folder.name]  # Still the selected version.
    assert not list(upgrade_install.store(root).glob("*.retired-*"))
    assert upgrade_install.current(root)[0] == OLD


@windows
def test_launch_of_the_new_version_moves_the_previous_one(earlier, monkeypatch):
    root, bins, folder = earlier
    update(root, bins, install, lambda *_: None)
    active = upgrade_install.current(root)[1]
    monkeypatch.setattr(sys, "prefix", str(active))
    monkeypatch.setattr(sys, "argv", ["dot_bridge", "version"])
    monkeypatch.setattr(release_layout, "public_launcher", lambda _: bins / "dot_bridge.exe")
    release_layout.forward("dot_bridge")
    assert folders(root.parent) == []


@windows
@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh.exe"])
def test_real_installer_repairs_uv_tool_list(tmp_path, shell):
    if not shutil.which(shell):
        pytest.skip(shell + " is not installed")

    def ask(*argv):
        return subprocess.run(argv, check=True, capture_output=True, text=True).stdout.strip()

    user, tools, bins = tmp_path / "user", tmp_path / "tools", tmp_path / "bin"
    env = dict(
        os.environ,
        UV_OFFLINE="1",
        UV_CACHE_DIR=ask("uv", "cache", "dir"),
        UV_PYTHON_INSTALL_DIR=ask("uv", "python", "dir"),
        UV_TOOL_DIR=str(tools),
        UV_TOOL_BIN_DIR=str(bins),
        USERPROFILE=str(user),
        HOME=str(user),
        LOCALAPPDATA=str(user / "local"),
        APPDATA=str(user / "roaming"),
        CODEX_HOME=str(user / "home"),
        CLAUDE_CONFIG_DIR=str(user / "desktop"),
        CG_PROFILES_CONFIG=str(user / "profiles.json"),
        PATH=str(bins) + os.pathsep + os.environ["PATH"],
    )
    for name in ("PYTHONPATH", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME"):
        env.pop(name, None)
    (user / "local").mkdir(parents=True)
    (user / "home").mkdir()
    options = dict(cwd=tmp_path, capture_output=True, text=True, timeout=120)
    bridge = bins / "dot_bridge.exe"

    def run(*argv, expected=(0,), **changes):
        result = subprocess.run(argv, env=dict(env, **changes), **options)
        assert result.returncode in expected, (argv, result.returncode, result.stdout[-1500:], result.stderr[-1500:])
        return result

    script = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", ROOT / "install.ps1"]

    def installer(*flags, expected=(0,)):
        return run(*script, *flags, expected=expected)

    # What an earlier installer leaves after its first update.
    generation = tools / (".dot-bridge-install-" + OLD)
    run("uv", "tool", "install", "--python", sys.executable, ROOT, UV_TOOL_DIR=str(generation / "tools"))
    (tools / ".dot-bridge-active").write_text(OLD)
    assert run("uv", "tool", "list", expected=(2,)).stderr

    if shell == "powershell.exe":
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "pyproject.toml").write_text("[project]\nname = 'dot-bridge'\n")
        installer("-Source", broken, "-Yes", expected=(1,))
    else:
        # Windows cannot replace the launcher of a running client. The update stops and the client goes on.
        client = subprocess.Popen(
            [bridge, "mcp", "--tool-set", "agents"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
        )

        def count():
            client.stdin.write('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}\n')
            client.stdin.flush()
            return len(json.loads(client.stdout.readline())["result"]["tools"])

        try:
            before = count()
            assert "publication_deferred" in installer("-Source", ROOT, "-Yes", expected=(1,)).stderr
            assert count() == before
        finally:
            client.communicate(timeout=60)
    assert json.loads(run(bridge, "version", "--json").stdout)["version"]
    assert generation.is_dir()

    # A program that runs below the previous version can still import after the update.
    program = subprocess.Popen(
        [generation / "tools/dot-bridge/Scripts/python.exe", "-c", "input(); import dot_bridge.gateway; print('ok')"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        result = installer("-Source", ROOT, "-Yes", expected=(0, 10))
        assert generation.is_dir()
    finally:
        out, _ = program.communicate("\n", timeout=60)
    assert out.strip() == "ok"
    assert json.loads(run(bridge, "version", "--json").stdout)["version"]
    assert not generation.exists()
    run("uv", "tool", "list")
    assert folders(tools) == []
    store = Path((tools / ".dot-bridge-store").read_text())
    assert "still use the previous version" in result.stdout
    assert store.is_relative_to(user / "local") and (store / OLD).is_dir()
    for marker in store.glob(".dot-bridge-retire-*/inactive-since"):
        marker.write_text("1")
    installer("-Uninstall", "-Yes")
    assert not bridge.exists() and not store.exists()
    assert not [p.name for p in tools.iterdir() if p.name.startswith(".dot-bridge")]
