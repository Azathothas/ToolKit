# SPDX-License-Identifier: 0BSD
"""The Windows installer keeps its generations outside uv's tools folder, which must hold only package names."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_h6_update

from dot_bridge import documentation, gateway, install_mcp, release_layout, update_clients, updater, upgrade_install

ROOT = Path(__file__).resolve().parents[1]
BUILD_HOME = Path.home()  # The profile fixture replaces HOME for each test.
layout = test_h6_update.layout
windows = pytest.mark.skipif(os.name != "nt", reason="Windows installer")
OLD = "1" * 32
REPAIR = update_clients.repair


def install(candidate, private_bin):
    candidate.mkdir(parents=True)
    private_bin.mkdir()
    for name in upgrade_install.NAMES:
        (private_bin / name).write_bytes(b"new")


def update(root, bins, *steps):
    upgrade_install.open_store(root, bins, root.parents[1] / "local")
    upgrade_install.replace(root, bins, *steps)


def ask(*argv, env=None):
    return subprocess.run(argv, check=True, capture_output=True, text=True, env=env).stdout.strip()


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


def test_the_reason_is_named_for_each_version_that_stays(earlier, monkeypatch):
    root, bins, folder = earlier
    update(root, bins, install, lambda *_: None)
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: [])
    ((reason, users, file),) = upgrade_install.retire(root, bins)
    assert reason.startswith("The previous version stays until 20") and (users, file) == ([], None)
    for marker in upgrade_install.store(root).glob(".dot-bridge-retire-*/inactive-since"):
        marker.write_text("1")
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: [7])
    ((reason, users, file),) = upgrade_install.retire(root, bins)
    assert "A running program uses the previous version in " in reason and users == [7]
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: [])
    remove = upgrade_install.remove_environment

    def locked(*_):
        raise PermissionError(13, "Access is denied", "held.pyd")

    monkeypatch.setattr(upgrade_install, "remove_environment", locked)
    assert upgrade_install.retire(root, bins) == [
        ("The previous version could not be removed: Access is denied held.pyd.", [], "held.pyd")
    ]
    monkeypatch.setattr(upgrade_install, "remove_environment", remove)
    assert upgrade_install.retire(root, bins) == []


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
def test_tools_folder_on_another_volume_keeps_the_generations_beside_it(earlier, tmp_path, monkeypatch):
    root, bins, _ = earlier
    data = Path("/dev/shm")
    if data.stat().st_dev == root.parent.stat().st_dev:
        pytest.skip("needs a second volume")
    mkdir = os.mkdir

    def local_mkdir(path, *args, **kwargs):
        assert Path(path).is_relative_to(tmp_path), f"Attempt to create a directory outside the test: {path}"
        return mkdir(path, *args, **kwargs)

    # Check against the real second device without creating even a temporary store on it.
    with monkeypatch.context() as guarded:
        guarded.setattr(os, "mkdir", local_mkdir)
        upgrade_install.open_store(root, bins, data)
    upgrade_install.replace(root, bins, install, lambda *_: None)
    assert upgrade_install.store(root).parent == root.parent.parent / "db"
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


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """A tool with a program that started before the last installation."""
    root = tmp_path / "tools/dot-bridge"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", root], check=True)
    python = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    code = "print('ready', flush=True); input()"
    program = subprocess.Popen([python, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert program.stdout.readline().strip() == "ready"
        (root / "uv-receipt.toml").touch()
        future = time.time() + 5
        os.utime(root / "uv-receipt.toml", (future, future))
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(sys, "prefix", str(root))
        monkeypatch.setattr(updater, "resolve_profile", lambda **_: SimpleNamespace(codex_home=home, discovered=[]))
        monkeypatch.setattr(updater, "gateway_info", lambda *_: {"running": False})
        monkeypatch.setattr(update_clients, "repair", lambda *_, **__: {})
        yield root, home, program
    finally:
        program.communicate("\n", timeout=30)


def test_installer_names_a_program_that_runs_the_previous_version(installed, capsys):
    root, _, program = installed
    launcher = root.parents[1] / "bin/dot_bridge"
    updater.leftovers(str(root.parent), str(launcher))
    (line,) = capsys.readouterr().out.splitlines()
    assert f"process {program.pid}" in line and f"(process {os.getpid()})" in line
    past = time.time() - 3600
    os.utime(root / "uv-receipt.toml", (past, past))
    updater.leftovers(str(root.parent), str(launcher))
    assert not capsys.readouterr().out


def test_installer_names_a_gateway_that_runs_the_previous_version(installed, monkeypatch, capsys):
    root, home, program = installed
    monkeypatch.setattr(updater, "older_processes", lambda _: {})
    row = dict(running=True, running_version="0.0.1+old")
    monkeypatch.setattr(updater, "gateway_info", lambda *_: row)
    updater.leftovers(str(root.parent), "dot_bridge")
    said, stop, start = capsys.readouterr().out.splitlines()
    assert str(home) in said and "0.0.1" in said
    for command, action in ((stop, "stop"), (start, "start")):
        assert "gateway" in command and action in command and str(home) in command
    row["running_version"] = gateway._code_version()
    updater.leftovers(str(root.parent), "dot_bridge")
    assert not capsys.readouterr().out
    assert program.poll() is None


@pytest.mark.parametrize("state", ["older", "current", "edited"])
def test_installer_names_the_command_for_older_skills(installed, monkeypatch, capsys, state):
    root, home, _ = installed
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home.parent))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home.parent / ".claude"))
    monkeypatch.setattr(updater, "older_processes", lambda _: {})
    monkeypatch.setattr(update_clients, "repair", REPAIR)
    # `repair` binds the launcher for the rest of its process. Undo that after this test.
    monkeypatch.setattr(install_mcp, "installed_command", install_mcp.installed_command)
    key = "skills/dot-bridge/SKILL.md"
    documents = documentation.bundle("codex")
    if state == "older":
        stamp = re.compile(r"(?m)^<!-- bridge-sha256: PinnedSha256=([a-f0-9]{64}) -->\n")
        text = documents[key] + "a line of an older release\n"
        digest = hashlib.sha256(stamp.sub("", text).encode()).hexdigest()
        documents[key] = text.replace(stamp.search(text)[1], digest)
    rows = documentation.reconcile(home, documents, documentation.LEGACY, documentation.LEGACY_HINT)
    path = Path(rows[key]["path"])
    if state == "edited":
        path.write_text("my own text")
    before = path.read_bytes()
    updater.leftovers(str(root.parent), "dot_bridge")
    out = capsys.readouterr().out
    assert (f"dot-bridge-v{updater.__version__}" in out) == (state == "older"), out
    assert "Could not check" not in out and path.read_bytes() == before


def test_failed_check_does_not_look_like_a_failed_installation(installed, monkeypatch, capsys):
    root, _, _ = installed

    def fail(*_, **__):
        raise RuntimeError("no access")

    monkeypatch.setattr(updater, "older_processes", fail)
    updater.leftovers(str(root.parent), "dot_bridge")
    assert capsys.readouterr().out == "Could not check what still uses the previous version: no access\n"


@pytest.mark.skipif(os.name == "nt", reason="install.sh")
def test_shell_installer_keeps_its_exit_code_and_names_a_client(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")}
    build_env = env | {"HOME": str(BUILD_HOME)}
    env["UV_CACHE_DIR"] = ask("uv", "cache", "dir", env=build_env)
    env["UV_PYTHON_INSTALL_DIR"] = ask("uv", "python", "dir", env=build_env)
    env.update(
        UV_OFFLINE="1",
        HOME=str(tmp_path / "user"),
        CODEX_HOME=str(tmp_path / "home"),
        UV_TOOL_DIR=str(tmp_path / "tools"),
        UV_TOOL_BIN_DIR=str(tmp_path / "bin"),
    )
    (tmp_path / "user").mkdir()
    (tmp_path / "home").mkdir()
    codex = tmp_path / "codex"
    codex.write_text("#!/bin/sh\necho codex-cli 99.0.0\n")
    codex.chmod(0o755)
    env["DOT_BRIDGE_CODEX_BIN"] = str(codex)
    options = dict(env=env, cwd=tmp_path, text=True)
    script = ["sh", ROOT / "install.sh", "--source", ROOT, "--yes"]
    first = subprocess.run(script, capture_output=True, **options)
    # A completed install with a missing sign-in exits 10. Check it before starting the client.
    assert first.returncode == 10, first.stderr[-900:]
    client = subprocess.Popen(
        [tmp_path / "bin/dot_bridge", "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options
    )
    try:
        client.stdin.write('{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        client.stdin.flush()
        assert json.loads(client.stdout.readline())["id"] == 1
        second = subprocess.run(script, capture_output=True, **options)
    finally:
        client.communicate(timeout=30)
    assert second.returncode == 10, second.stderr[-900:]
    assert "previous version" not in first.stdout
    assert f"dot_bridge process {client.pid}, started by" in second.stdout
    from dot_bridge.install_mcp import update_codex_provider_config

    # Another issue of doctor. The installation is complete, so its code differs from a failed one.
    update_codex_provider_config(tmp_path / "home", base_url="http://127.0.0.1:9/v1", set_default=True)
    third = subprocess.run(script, capture_output=True, **options)
    assert third.returncode == 13, (third.stdout[-900:], third.stderr[-900:])
    assert "The installation is complete: " in third.stdout and "(exit 5)" in third.stdout


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_the_uninstall_goes_on_where_uv_took_the_tools_folder_away(tmp_path, shell):
    """uv 0.12 removes that folder with its last tool, uv 0.14 leaves two files in it."""
    if not shutil.which(shell):
        pytest.skip(shell + " is not installed")
    text = (ROOT / "install.ps1").read_text(encoding="utf-8")
    after = text.split("& $uv tool uninstall dot-bridge", 1)[1].split("\n        exit 0\n", 1)[0]
    assert "[IO.File]::Delete" not in after and after.count("Remove-BridgeFile") == 4
    remove = re.search(r"(?ms)^function Remove-BridgeFile.*?^\}\n", text)[0]
    there = tmp_path / ".lock"
    there.write_text("")
    program = tmp_path / "remove.ps1"
    program.write_text(
        "$ErrorActionPreference = 'Stop'\n" + remove + "foreach ($path in $args) { Remove-BridgeFile $path }\n"
    )
    paths = [there, tmp_path / "missing", tmp_path / "no folder" / ".gitignore"]
    argv = [shell, "-NoProfile", "-NonInteractive", *(["-ExecutionPolicy", "Bypass"] if os.name == "nt" else [])]
    done = subprocess.run([*argv, "-File", program, *paths], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and not there.exists(), done.stderr


@windows
@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh.exe"])
def test_real_installer_repairs_uv_tool_list(tmp_path, shell, windows_installer):
    if not shutil.which(shell):
        pytest.skip(shell + " is not installed")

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

    script = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", windows_installer[0]]

    def installer(*flags, expected=(0,)):
        return run(*script, *flags, expected=expected)

    # What an earlier installer leaves after its first update.
    generation = tools / (".dot-bridge-install-" + OLD)
    run("uv", "tool", "install", "--python", sys.executable, ROOT, UV_TOOL_DIR=str(generation / "tools"))
    (tools / ".dot-bridge-active").write_text(OLD)
    assert run("uv", "tool", "list", expected=(0, 2)).stderr  # Since 0.14 uv leaves such a folder out and goes on.

    if shell == "powershell.exe":
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "pyproject.toml").write_text("[project]\nname = 'dot-bridge'\n")
        installer("-Source", broken, "-Yes", expected=(1,))
    else:
        # Older builds of Windows refuse to replace the launcher of a running client: the update stops. Build 26100 does
        # it, because the installer first gives the old file a second name: the update is complete, and only the setup
        # check has something left. The client goes on in both cases.
        client = subprocess.Popen(
            [bridge, "mcp", "--tool-set", "workers"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
        )

        def count():
            client.stdin.write('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}\n')
            client.stdin.flush()
            return len(json.loads(client.stdout.readline())["result"]["tools"])

        try:
            before, launcher = count(), bridge.read_bytes()
            said = installer("-Source", ROOT, "-Yes", expected=(1, 10))
            complete = said.returncode == 10
            assert (bridge.read_bytes() != launcher) == complete
            if complete:
                assert "The installation is complete" in said.stdout
                assert "still runs the previous version" in said.stdout
            else:
                assert "publication_deferred" in said.stderr
            assert count() == before
        finally:
            client.communicate(timeout=60)
        if complete:  # Nothing is left to finish. The first start after the client ended moves the old folder away.
            assert json.loads(run(bridge, "version", "--json").stdout)["version"]
            store = Path((tools / ".dot-bridge-store").read_text(encoding="utf-8"))
            assert not generation.exists() and (store / OLD).is_dir()
            installer("-Uninstall", "-Yes")
            assert not bridge.exists() and not store.exists()
            return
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
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, windows_installer[1]) as environment:
            assert winreg.QueryValueEx(environment, "Path") == (str(bins), winreg.REG_EXPAND_SZ)
        assert generation.is_dir()
    finally:
        out, _ = program.communicate("\n", timeout=60)
    assert out.strip() == "ok"
    assert json.loads(run(bridge, "version", "--json").stdout)["version"]
    assert not generation.exists()
    run("uv", "tool", "list")
    assert folders(tools) == []
    store = Path((tools / ".dot-bridge-store").read_text(encoding="utf-8"))
    assert "still use the previous version" in result.stdout
    assert f"dot_bridge process {program.pid}, started by" in result.stdout
    assert store.is_relative_to(user / "local") and (store / OLD).is_dir()
    # With a busy generation, refusal precedes detach. Once idle, explicit uninstall needs no grace period.
    with (store / OLD / "tools/dot-bridge/Lib/site-packages/dot_bridge/__init__.py").open("rb"):
        kept = installer("-Uninstall", "-Yes", expected=(12,))
        assert "still attached" in kept.stdout and bridge.exists()
    # This test has loaded libraries that the old version has too: uv links both to one file in its cache.
    installer("-Uninstall", "-Yes")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, windows_installer[1]) as environment:
        with pytest.raises(FileNotFoundError):
            winreg.QueryValueEx(environment, "Path")
    assert not bridge.exists() and not store.exists()
    assert not [p.name for p in tools.iterdir() if p.name.startswith(".dot-bridge")]


def test_uninstall_retires_only_idle_generations_before_detach(earlier, monkeypatch):
    root, bins, _ = earlier
    update(root, bins, install, lambda *_: None)
    active = upgrade_install.current(root)[1]
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: [7])
    assert upgrade_install.retire(root, bins, uninstall=True)[0][1] == [7]
    assert active.is_dir()
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: [])
    assert upgrade_install.retire(root, bins, uninstall=True) == []
    assert active.is_dir() and not (upgrade_install.store(root) / OLD).exists()
    assert not list(bins.glob(".dot-bridge-aside-*"))
    script = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert (
        script.index("Confirm-BridgeAction 'Detach")
        < script.index("Invoke-BridgeReplacement '--uninstall'")
        < script.index("& $bridge post-install --uninstall\n")
    )


def test_store_migration_leaves_unrelated_rollback_and_retirement_files(layout, tmp_path):
    root, bins = layout
    data = tmp_path / "local"
    data.mkdir()
    personal = root.parent / ".dot-bridge-rollback-notes"
    personal.write_text("user notes")
    folder = root.parent / ".dot-bridge-retire-personal"
    folder.mkdir()
    (folder / "settings").write_bytes(b"keep")
    upgrade_install.open_store(root, bins, data)
    upgrade_install.retire(root, bins, uninstall=True)
    assert personal.read_text() == "user notes"
    assert (folder / "settings").read_bytes() == b"keep"


def test_install_guide_identifies_both_new_windows_store_locations(layout, tmp_path, monkeypatch):
    root, _ = layout
    profile = tmp_path / "profile"
    local = profile / "AppData" / "Local"
    redirected = tmp_path / "data"
    local.mkdir(parents=True)
    redirected.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    guide = (ROOT / "README.md").read_text(encoding="utf-8").split("## Install\n", 1)[1].split("\n## ", 1)[0]
    for data, base, variable in ((local, profile, "%USERPROFILE%"), (redirected, redirected, "%LOCALAPPDATA%")):
        suffix = upgrade_install.store_parent(root, data).relative_to(base).as_posix()
        assert f"{variable}/{suffix}/" in guide
    assert upgrade_install.STORE_POINTER in guide and "uv tool dir" in guide


def test_install_guide_covers_the_inherited_module_path():
    guide = (ROOT / "README.md").read_text(encoding="utf-8").split("## Install\n", 1)[1].split("\n## ", 1)[0]
    line = next((line for line in guide.splitlines() if "PSModulePath" in line), "")
    assert all(word in line for word in ("Windows PowerShell 5.1", "prepends", "process"))


def test_python_floor_matches_path_walk_and_windows_birth_time():
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf8"))
    assert project["project"]["requires-python"] == lock["requires-python"] == ">=3.12"
