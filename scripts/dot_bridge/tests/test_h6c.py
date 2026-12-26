# SPDX-License-Identifier: 0BSD
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import test_h6_update

from dot_bridge import upgrade_install, user_scheduler

layout = test_h6_update.layout


def test_two_locked_aliases(layout, monkeypatch):
    root, bins = layout
    stage = root.with_name(".dot-bridge-rollback")
    publish = upgrade_install.publish

    def swap(source, target):
        if source.name in {"new-dot_bridge.exe", "dot-bridge.exe"}:
            raise PermissionError(13, "sharing violation")
        publish(source, target)

    def install(candidate, private_bin):
        candidate.mkdir(parents=True)
        private_bin.mkdir()
        for name in upgrade_install.NAMES:
            (private_bin / name).write_bytes(b"new")

    monkeypatch.setattr(upgrade_install, "publish", swap)
    with pytest.raises(OSError, match="publication_deferred"):
        upgrade_install.replace(root, bins, install, lambda *_: None)
    record = json.loads((stage / "pending.json").read_bytes())
    assert set(record["blocked"]) == {"dot_bridge.exe", "dot-bridge.exe"}
    assert (bins / "cg_profile.exe").read_text() == "cg_profile.exe"
    monkeypatch.setattr(upgrade_install, "publish", publish)
    upgrade_install.recover(root, bins)
    assert not stage.exists()
    assert all((bins / name).read_text() == name for name in upgrade_install.NAMES)


@pytest.mark.parametrize("failure", [PermissionError("busy"), subprocess.TimeoutExpired("version", 30)])
def test_transient_keeps_registration(tmp_path, monkeypatch, failure):
    exe = tmp_path / "dot_bridge.exe"
    exe.touch()
    monkeypatch.setattr(user_scheduler, "state_dir", lambda _: tmp_path)
    spec = dict(name=user_scheduler.user_id(tmp_path), home=str(tmp_path), launcher=str(exe))
    (tmp_path / "receipt.json").write_text(json.dumps(spec))

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(subprocess, "run", fail)
    monkeypatch.setattr(user_scheduler, "disable", lambda _: pytest.fail("removed registration"))
    assert user_scheduler.check(tmp_path, exe) == 1


def test_grace_starts_at_deselection(layout):
    root, bins = layout

    def install(candidate, private_bin):
        candidate.mkdir(parents=True)
        private_bin.mkdir()
        for name in upgrade_install.NAMES:
            (private_bin / name).write_bytes(b"new")

    upgrade_install.replace(root, bins, install, lambda *_: None)
    upgrade_install.retire(root, bins)
    assert (root / "Lib/held").read_bytes() == b"working"


def test_failed_deletion_restores_files_and_retries(tmp_path, monkeypatch):
    folder = tmp_path / "environment"
    tomb = tmp_path / "environment.retired"
    folder.mkdir()
    (folder / "first.py").write_bytes(b"first")
    (folder / "second.py").write_bytes(b"second")
    remove = upgrade_install.shutil.rmtree

    def locked(directory):
        if directory == tomb / "deleting":
            (directory / "first.py").unlink()
            raise PermissionError("sharing violation")
        remove(directory)

    monkeypatch.setattr(upgrade_install.shutil, "rmtree", locked)
    with pytest.raises(PermissionError):
        upgrade_install.remove_environment(folder, tomb)
    assert (folder / "first.py").read_bytes() == b"first"
    assert (folder / "second.py").read_bytes() == b"second"
    monkeypatch.setattr(upgrade_install.shutil, "rmtree", remove)
    upgrade_install.remove_environment(folder, tomb)
    assert not folder.exists() and not tomb.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows keeps loaded files")
def test_a_library_that_another_program_loaded_does_not_keep_the_old_version(tmp_path):
    """uv links the files of all its environments to one cache, so the bridge itself had the old files loaded."""
    folder, cache = tmp_path / "environment", tmp_path / "cache.pyd"
    (folder / "Lib").mkdir(parents=True)
    shutil.copy2(next(Path(sys.base_prefix, "DLLs").glob("_queue*.pyd")), cache)
    os.link(cache, folder / "Lib/one.pyd")
    os.link(cache, folder / "Lib/two.pyd")
    code = "import ctypes, sys; ctypes.WinDLL(sys.argv[1]); print('loaded', flush=True); input(); print('still here')"
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    with subprocess.Popen([sys.executable, "-c", code, str(cache)], **pipes) as program:
        assert program.stdout.readline() == "loaded\n"
        upgrade_install.remove_environment(folder, tmp_path / "environment.retired")
        assert sorted(p.name for p in tmp_path.iterdir()) == ["cache.pyd"]
        assert program.communicate("\n", timeout=30)[0] == "still here\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")
def test_a_file_that_a_program_holds_keeps_the_whole_environment(tmp_path):
    folder = tmp_path / "environment"
    folder.mkdir()
    (folder / "module.py").write_bytes(b"source")
    with (folder / "module.py").open("rb"), pytest.raises(PermissionError):  # Python opens without delete sharing.
        upgrade_install.remove_environment(folder, tmp_path / "environment.retired")
    assert (folder / "module.py").read_bytes() == b"source"


def test_process_inventory_includes_working_directory(tmp_path):
    with subprocess.Popen(
        [sys.executable, "-c", "import os, sys; print(os.getpid(), flush=True); sys.stdin.read()"],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        try:
            assert int(child.stdout.readline()) in upgrade_install.process_users(tmp_path)
        finally:
            child.communicate(timeout=10)


def test_locked_snapshot_keeps_complete_environment(tmp_path, monkeypatch):
    folder = tmp_path / "environment"
    tomb = tmp_path / "environment.retired"
    folder.mkdir()
    (folder / "module.py").write_bytes(b"source")
    unlink = Path.unlink

    def locked(path, *args, **kwargs):
        if path == tomb / "snapshot.tar":
            raise PermissionError("sharing violation")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    with pytest.raises(PermissionError):
        upgrade_install.remove_environment(folder, tomb)
    assert (folder / "module.py").read_bytes() == b"source"
