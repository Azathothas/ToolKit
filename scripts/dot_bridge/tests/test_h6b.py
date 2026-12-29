# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import test_h6_update
from filelock import FileLock

from dot_bridge import release_layout, updater, upgrade_install, user_scheduler

layout = test_h6_update.layout


def test_candidate_failure_keeps_old_environment(layout):
    root, bins = layout
    opened = []

    def install(candidate, private_bin):
        assert candidate != root and private_bin != bins
        assert (root / "Lib/held").read_bytes() == b"working"
        candidate.mkdir(parents=True)
        opened.append((candidate / "partial").open("wb"))
        raise ValueError("injected failure")

    try:
        with pytest.raises(ValueError, match="injected"):
            upgrade_install.replace(root, bins, install, lambda *_: pytest.fail("verified failed install"))
        upgrade_install.recover(root, bins)
        assert all((bins / n).read_text() == n for n in upgrade_install.NAMES)
    finally:
        for stream in opened:
            stream.close()


@pytest.mark.parametrize("torn", ["", "{", "null", "[]"])
def test_torn_owner_is_recoverable(layout, torn):
    root, bins = layout
    stage = root.with_name(".dot-bridge-rollback")
    stage.mkdir()
    (stage / "owner.json").write_text(torn)
    upgrade_install.recover(root, bins)
    assert not stage.exists()
    assert (root / "Lib/held").read_bytes() == b"working"


def test_backup_only_worker_blocks_update(tmp_path):
    registry = tmp_path / ".dot_bridge/workers"
    registry.mkdir(parents=True)
    owner = "a" * 32
    row = {"schema_version": 1, "workers": {"worker": {"status": "active", "owner": owner}}}
    (registry / "registry.json.bak").write_text(json.dumps(row))
    with FileLock(registry / (owner + ".owner")):
        assert updater.busy_workers(tmp_path)
    assert not (registry / "registry.json").exists()
    assert not (registry / "registry.lock").exists()


def test_broken_version_retires_registration_once(tmp_path, monkeypatch, capsys):
    exe = tmp_path / "dot_bridge.exe"
    exe.touch()
    receipt = tmp_path / "receipt.json"
    spec = dict(name=user_scheduler.user_id(tmp_path), home=str(tmp_path), launcher=str(exe))
    receipt.write_text(json.dumps(spec))
    monkeypatch.setattr(user_scheduler, "state_dir", lambda _: tmp_path)
    monkeypatch.setattr(user_scheduler, "disable", lambda _: receipt.unlink())
    calls = []

    def broken(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "ModuleNotFoundError: No module named dot_bridge")

    monkeypatch.setattr(subprocess, "run", broken)
    assert user_scheduler.check(tmp_path, exe) == 1
    assert calls == [[exe, "version", "--json"]]
    assert "reinstall" in capsys.readouterr().err
    clock = user_scheduler.time.time()
    monkeypatch.setattr(user_scheduler.time, "time", lambda: clock + 120)
    assert user_scheduler.check(tmp_path, exe) == 1 and receipt.exists()
    monkeypatch.setattr(user_scheduler.time, "time", lambda: clock + 1801)
    assert user_scheduler.check(tmp_path, exe) == 1 and not receipt.exists()
    capsys.readouterr()
    assert user_scheduler.check(tmp_path, exe) == 0
    assert not capsys.readouterr().err


@pytest.mark.parametrize("action", ["status", "check", "disable"])
def test_pinned_autostart_uses_stable_management(layout, monkeypatch, action):
    root, _ = layout
    versions = root / release_layout.VERSIONS
    tag = "dot-bridge-v0.1.13"
    (versions / tag).mkdir(parents=True)
    (versions / tag / "lease").touch()
    updater.point(versions, tag)
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "argv", ["dot_bridge", "--codex-home", str(root), "gateway", "autostart", action])
    monkeypatch.setattr(subprocess, "call", lambda *_a, **_k: pytest.fail("delegated to old release"))
    release_layout.forward("dot_bridge")


@pytest.mark.parametrize("action", ["enable", "status", "disable", "check"])
def test_selected_release_starts_the_scheduled_gateway(layout, monkeypatch, action):
    """The registration stays with the installation. The gateway of a scheduled check has the selected version."""
    root, bins = layout
    versions = root / release_layout.VERSIONS
    tag = "dot-bridge-v2.0.0"
    site = "Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages"
    package = versions / tag / "tools/dot-bridge" / site / "dot_bridge"
    package.mkdir(parents=True)
    (package / "autostart.py").touch()
    (versions / tag / "lease").touch()
    updater.point(versions, tag)
    argv = ["dot_bridge", "--codex-home", str(root), "gateway", "autostart", action, "--json"]
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(release_layout, "public_launcher", lambda _: bins / "dot_bridge.exe")
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda cmd: calls.append(list(map(str, cmd))) or 0)
    if action == "check":
        with pytest.raises(SystemExit) as code:
            release_layout.forward("dot_bridge")
        assert code.value.code == 0 and tag in calls[0][0] and calls[0][-len(argv) + 1 :] == argv[1:]
    else:
        release_layout.forward("dot_bridge")
        assert not calls


@pytest.mark.parametrize("words", [["later", "update"], ["gateway", "later", "autostart"]])
def test_a_command_of_a_later_release_reaches_it(layout, monkeypatch, capsys, words):
    """0.1.15 parsed each line with the word update itself, so it refused `configuration update` of 0.2.0."""
    root, bins = layout
    versions = root / release_layout.VERSIONS
    tag = "dot-bridge-v9.0.0"
    (versions / tag).mkdir(parents=True)
    (versions / tag / "lease").touch()
    updater.point(versions, tag)
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "argv", ["dot_bridge", *words])
    monkeypatch.setattr(release_layout, "public_launcher", lambda _: bins / "dot_bridge.exe")
    monkeypatch.setattr(subprocess, "call", lambda cmd: 7 if list(cmd)[-len(words) :] == words else 1)
    with pytest.raises(SystemExit) as code:
        release_layout.forward("dot_bridge")
    assert code.value.code == 7 and not capsys.readouterr().err


def test_an_old_first_installation_is_named_with_its_command(layout, monkeypatch):
    root, _ = layout
    new = "dot-bridge-v0.2.1"
    assert updater.old_base("dot-bridge-v0.2.0", new) is None
    assert "gateway autostart check" in updater.old_base("dot-bridge-v0.1.15", "dot-bridge-v0.1.20")["problem"]
    row = updater.old_base("dot-bridge-v0.1.15", new)
    assert "configuration update" in row["problem"] and new in row["command"]
    site = root / ("Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages")
    (site / "dot_bridge-0.1.15.dist-info").mkdir(parents=True)
    monkeypatch.setattr(updater, "__version__", "0.2.1")
    monkeypatch.setattr(sys, "prefix", str(root))
    assert updater.old_base_advice() is None
    monkeypatch.setattr(sys, "prefix", str(root / release_layout.VERSIONS / new / "tools/dot-bridge"))
    assert row["command"] in updater.old_base_advice()


@pytest.mark.skipif(os.name != "nt", reason="Windows bootstrap receipt fixture")
def test_old_config_writer_sees_public_identity(layout, tmp_path, monkeypatch):
    root, bins = layout
    versions = root / release_layout.VERSIONS
    tag = "dot-bridge-v0.1.13"
    package = versions / tag / "tools/dot-bridge"
    package.mkdir(parents=True)
    (versions / tag / "lease").touch()
    updater.point(versions, tag)
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "argv", ["dot_bridge", "post-install", "--yes", "--dry-run"])

    def selected_child(argv, **kwargs):
        assert str(bins / "dot_bridge.exe") in list(map(str, argv))
        return 0

    monkeypatch.setattr(subprocess, "call", selected_child)
    with pytest.raises(SystemExit) as exit_code:
        release_layout.forward("dot_bridge")
    assert exit_code.value.code == 0


def crash(tmp_path, transaction, boundary):
    env = dict(
        os.environ,
        CODEX_HOME=str(tmp_path / "home"),
        UV_TOOL_DIR=str(tmp_path / "tools"),
        UV_TOOL_BIN_DIR=str(tmp_path / "bin"),
    )
    result = subprocess.run(
        [sys.executable, Path(__file__).with_name("h6b_crash.py"), transaction, boundary, tmp_path],
        env=env,
        capture_output=True,
        timeout=45,
    )
    assert result.returncode == 42, result.stderr


@pytest.mark.parametrize(
    "boundary", ["owner.json", "plan.json", "verify", *sorted(upgrade_install.NAMES), ".dot-bridge-active"]
)
def test_process_exit_during_bootstrap(tmp_path, boundary):
    crash(tmp_path, "bootstrap", boundary)
    root, bins = tmp_path / "tools/dot-bridge", tmp_path / "bin"
    committed = boundary == ".dot-bridge-active"
    for _ in range(2):
        upgrade_install.recover(root, bins)
        assert (root / "Lib/held").read_bytes() == b"working"
        for name in upgrade_install.NAMES:
            assert (bins / name).read_bytes() == (b"new" if committed else name.encode())
    for marker in root.parent.glob(".dot-bridge-retire-*/inactive-since"):
        marker.write_text("1")
    upgrade_install.retire(root, bins)
    assert root.exists() != committed


@pytest.mark.parametrize("boundary", ["switch", "clients", "stop", "restart", "commit"])
def test_process_exit_during_gateway_update(tmp_path, monkeypatch, boundary):
    crash(tmp_path, "update", boundary)
    versions = tmp_path / "tool" / release_layout.VERSIONS
    home = tmp_path / "profile"
    stopped = home / "stopped"
    launcher = tmp_path / "dot_bridge.exe"
    row = dict(running=True, healthy=True, owned=True, instance="ours", running_version="1")
    monkeypatch.setattr(updater, "public_launcher", lambda _: launcher)
    monkeypatch.setattr(updater, "gateway_info", lambda *_: {"running": False} if stopped.exists() else row)
    monkeypatch.setattr(updater, "guarded_start_available", lambda *_: True)
    monkeypatch.setattr(updater, "start_checked", lambda *_: stopped.unlink())
    if boundary == "stop":
        assert stopped.exists()
        monkeypatch.setattr(updater, "busy_workers", lambda _: True)
        pending = updater.recover(versions)[str(home)]
        assert pending["restart_pending"] and str(launcher) in pending["then"]
        assert stopped.exists() and (versions / "previous").exists()
        monkeypatch.setattr(updater, "busy_workers", lambda _: False)
    assert not updater.recover(versions)
    assert not updater.recover(versions)
    assert not stopped.exists()
    assert (updater.selected(versions) is not None) == (boundary == "commit")
