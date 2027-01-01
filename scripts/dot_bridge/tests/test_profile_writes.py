"""Check every inode left by offline profile writers, including the first writer on a new profile."""

import json
import logging
import os
import stat

import pytest

from dot_bridge import (
    compute_maintenance,
    compute_save,
    delegate,
    faults,
    fleet,
    gateway,
    lease_space,
    machines,
    mcp_front,
    rpc_log,
    user_scheduler,
)
from dot_bridge.affinity import Affinity
from dot_bridge.cli import main
from dot_bridge.save_restore import prepare_restore


@pytest.mark.skipif(os.name != "posix", reason="Unix modes")
@pytest.mark.parametrize("mask", [0o022, 0o002, 0o000])
def test_profile_tree_after_local_commands(tmp_path, monkeypatch, mask):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(user_scheduler, "inspect", lambda spec: (False, False))
    home = tmp_path / "profile"
    home.mkdir()
    state = home / ".dot_bridge"
    previous = os.umask(mask)
    try:
        # The standalone scheduler can be the first writer after an installation.
        user_scheduler.tell(home, user_scheduler.LEASES, "fixture")
        assert main(["--codex-home", str(home), "compute", "autostart", "disable", "--json"]) == 0

        # Read the stop signal before normal cleanup removes it.
        def stopped(root, timeout):
            assert stat.S_IMODE((root / "stop-fixture").stat().st_mode) == 0o600
            return True

        monkeypatch.setattr(gateway, "_wait_inactive", stopped)
        gateway._stop_managed(state, {"instance": "fixture"})
        monkeypatch.setattr(machines, "outages", lambda home: {"fixture": "unreachable"})
        machines.wake_unreachable(home, "fixture")
        session = state / "fleet" / "fixture"
        fleet._atomic_write_json(session / "state.json", dict(name="fixture", status="stopped"))
        fleet.stop(session)
        compute_maintenance.look_soon(home, "fixture")
        lease_space.failed(home, "fixture")
        with faults.enabled(home, 0):
            faults.record("fixture", "fixture", "fixture")
        gate = delegate._shared_room_gate(state / "room-turn.lock")
        assert gate is not None
        gate.close()
        Affinity(state / "pools" / "fixture")
        mcp_front._save(state / "mcp-front" / "fixture.json", {})
        handler = rpc_log.SharedRotatingHandler(state / "logs" / "rpc.log")
        try:
            handler.emit(logging.makeLogRecord({"msg": "fixture"}))
            handler.doRollover()
            handler.emit(logging.makeLogRecord({"msg": "second"}))
        finally:
            handler.close()
        dest = state / "saves" / "fixture"
        compute_save.make_directory(dest, parents=True)
        manifest = dict(files=[], repositories=[], skipped=[])
        prepare_restore(dest, manifest, json.dumps(manifest).encode(), compute_save.atomic)
    finally:
        os.umask(previous)
    wrong = {}
    for path in (state, *state.rglob("*")):
        info = path.lstat()
        expected = 0o700 if stat.S_ISDIR(info.st_mode) or path == dest / "restore.sh" else 0o600
        actual = stat.S_IMODE(info.st_mode)
        if actual != expected:
            wrong[str(path.relative_to(home))] = oct(actual)
    assert not wrong, wrong


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL inheritance")
def test_first_profile_lock_blocks_inherited_users_acl(tmp_path):
    import subprocess

    from dot_bridge.profile_locks import FileLock

    profile = tmp_path / "profile"
    profile.mkdir()
    users = "S-1-5-32-545"
    subprocess.run(["icacls", str(profile), "/grant", f"*{users}:(OI)(CI)RX"], check=True, capture_output=True)
    path = profile / ".dot_bridge" / "env" / "first.lock"
    with FileLock(path):
        # Windows PowerShell cannot load Get-Acl with the module path of a newer PowerShell that started the tests.
        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        acl = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-Acl -LiteralPath $env:PROFILE_TEST_PATH).GetAccessRules("
                "$true,$true,[System.Security.Principal.SecurityIdentifier]).IdentityReference.Value",
            ],
            env={**env, "PROFILE_TEST_PATH": str(path)},
            capture_output=True,
            text=True,
            check=True,
        )
        identities = acl.stdout.splitlines()
        assert identities and users not in identities


@pytest.mark.skipif(os.name != "posix", reason="Unix modes")
def test_private_directory_repair_uses_only_the_profile_inode(tmp_path, monkeypatch):
    from dot_bridge.fileio import restrict_to_owner

    state = tmp_path / ".dot_bridge"
    state.mkdir()
    outside = tmp_path / "shared"
    outside.mkdir()
    legacy = outside / "nested"
    legacy.mkdir()
    legacy.chmod(0o755)
    (state / "linked").symlink_to(outside, target_is_directory=True)
    assert not restrict_to_owner(state / "linked" / "nested")
    assert stat.S_IMODE(legacy.stat().st_mode) == 0o755

    legacy.chmod(0o700)
    assert not restrict_to_owner(state / "linked" / "nested")

    private = state / "owned"
    private.mkdir()
    private.chmod(0o755)
    assert restrict_to_owner(private)
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    monkeypatch.setattr(os, "chmod", lambda *a, **kw: pytest.fail("repeated directory chmod"))
    assert restrict_to_owner(private)


@pytest.mark.skipif(os.name != "posix", reason="Unix modes")
def test_tls_staging_is_private_before_publication(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from pathlib import Path

    from dot_bridge import remote_mcp

    if not shutil.which("openssl"):
        pytest.skip("OpenSSL is required for local certificate generation")
    run = subprocess.run
    modes = {}

    def observe(*args, **kwargs):
        result = run(*args, **kwargs)
        if "cwd" in kwargs:
            for entry in Path(kwargs["cwd"]).iterdir():
                modes[entry.name] = stat.S_IMODE(entry.stat().st_mode)
        return result

    monkeypatch.setattr(subprocess, "run", observe)
    previous = os.umask(0o000)
    try:
        remote_mcp.prepare_tls(tmp_path / ".dot_bridge" / "tls")
    finally:
        os.umask(previous)
    assert {"req.cnf", "extensions", "server.pem"} <= modes.keys()
    assert set(modes.values()) == {0o600}, modes


def test_cache_write_after_profile_removal_leaves_home_absent(tmp_path):
    home = tmp_path / "removed"
    with pytest.raises(FileNotFoundError):
        mcp_front._save(home / ".dot_bridge" / "mcp-front" / "fixture.json", {})
    assert not home.exists()


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0, reason="Unix access checks")
def test_read_only_pool_keeps_its_typed_error(tmp_path):
    from dot_bridge.affinity import PoolError

    pool = tmp_path / ".dot_bridge" / "pools" / "fixture"
    pool.mkdir(parents=True)
    pool.chmod(0o500)
    try:
        with pytest.raises(PoolError):
            Affinity(pool)
    finally:
        pool.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="Unix modes")
def test_transfer_destinations_keep_their_distinct_creation_modes(tmp_path):
    from dot_bridge import compute_calls, env_access
    from dot_bridge.result_files import ResultWriter

    state = tmp_path / ".dot_bridge" / "exports"
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o775)
    shared.chmod(0o775)
    previous = os.umask(0o002)
    try:
        for folder, expected in ((state, 0o600), (shared, 0o664)):
            env_access._write_local(folder / "received", b"fixture", force=False)
            staged = compute_calls._Staged(folder / "copied")
            try:
                assert stat.S_IMODE(staged.path.stat().st_mode) == expected
                staged.write(b"fixture")
                staged.publish(folder / "copied", False)
            finally:
                staged.discard()
            assert stat.S_IMODE((folder / "received").stat().st_mode) == expected
        ResultWriter(state).write("result", b"fixture")
        assert stat.S_IMODE((state / "result").stat().st_mode) == 0o600
        assert stat.S_IMODE(shared.stat().st_mode) == 0o775
    finally:
        os.umask(previous)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs")
def test_doctor_names_legacy_windows_folder_once_and_its_command_closes_it(tmp_path):
    import subprocess
    from dot_bridge import doctor, fileio, owner_only

    folder = tmp_path / ".dot_bridge" / "old 'profile"
    folder.mkdir(parents=True)
    subprocess.run(["icacls", str(folder), "/grant", "*S-1-5-32-545:RX"], check=True, capture_output=True)
    fileio._ensure_private_dir(folder)
    assert owner_only.shared(folder)
    advice = [note for note in doctor.profile_permissions(tmp_path) if str(folder) in note]
    assert len(advice) == 1
    command = advice[0].split("Run in PowerShell: ", 1)[1]
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], check=True)
    assert not owner_only.shared(folder)


def test_legacy_windows_mkdir_never_inherits_the_parent(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import sys

    calls = []

    class Folder:
        def absolute(self):
            return self

        parts = (".dot_bridge",)

        def mkdir(self, mode):
            pytest.fail("legacy mkdir ignores mode")

    folder = Folder()
    with monkeypatch.context() as m:
        m.setattr(user_scheduler, "_windows_private_directory", calls.append, raising=False)
        m.setattr(sys, "version_info", (3, 11, 9))
        m.setitem(sys.modules, "os", SimpleNamespace(name="nt"))
        user_scheduler.make_directory(folder)
    assert calls == [folder]


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs")
def test_private_windows_creation_under_shared_folder(tmp_path):
    import subprocess
    from dot_bridge import owner_only

    parent = tmp_path / ".dot_bridge"
    parent.mkdir()
    subprocess.run(["icacls", str(parent), "/grant", "*S-1-5-32-545:(OI)(CI)RX"], check=True, capture_output=True)
    legacy = parent / "legacy"
    user_scheduler._windows_private_directory(legacy)
    nested = parent / "private" / "nested"
    user_scheduler.make_directory(nested, parents=True)
    for path in (legacy, nested.parent, nested):
        child = path / "file"
        child.touch()
        assert not owner_only.shared(path) and not owner_only.shared(child)
    user_scheduler.make_directory(parent, exist_ok=True)
    assert owner_only.shared(parent)


@pytest.mark.skipif(os.name != "posix", reason="Map a UNC filename onto a real local SQLite file")
def test_affinity_opens_a_database_with_a_unc_file_uri(tmp_path, monkeypatch):
    from pathlib import Path, PureWindowsPath

    # POSIX can open //tmp/... as a local filename. Give SQLite the URI pathlib emits for a Windows share.
    def unc_uri(path):
        return PureWindowsPath("//" + path.as_posix().lstrip("/")).as_uri()

    monkeypatch.setattr(Path, "as_uri", unc_uri)
    pool = tmp_path / "with # and %"
    store = Affinity(pool)
    with store.connected():
        store.note("member", code="server_busy")
    assert store.health("member").failures == 1
    assert (pool / "affinity.sqlite3").is_file()
