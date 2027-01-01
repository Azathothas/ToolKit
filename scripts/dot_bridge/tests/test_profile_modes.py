"""Observe the modes at creation, including from a second process using the same home."""

import os
import shlex
import stat
import subprocess
import sys

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save_pc import pc  # noqa: F401

from dot_bridge import compute_autostart, doctor, fileio

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux profile modes")


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def ordinary_umask():
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.mark.parametrize("mask", ["022", "777"])
def test_lock_creator_and_contender(tmp_path, mask):
    script = """
import os, sys
from pathlib import Path
from dot_bridge.compute_autostart import lock
os.umask(int(sys.argv[2], 8))
with lock(Path(sys.argv[1])):
    print('held', flush=True)
    sys.stdin.readline()
"""
    root = tmp_path / ".dot_bridge"
    path = root / "env/autostart.lock"
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path), mask], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as child:
        try:
            assert child.stdout.readline().strip() == "held"
            assert [mode(p) for p in (root, path.parent, path)] == [0o700, 0o700, 0o600]
            from filelock import Timeout

            with pytest.raises(Timeout):
                compute_autostart.lock(tmp_path).acquire(timeout=0)
        finally:
            child.kill()
    with compute_autostart.lock(tmp_path):
        assert mode(path) == 0o600


@pytest.mark.parametrize("mask", [0o022, 0o002])
@pytest.mark.parametrize("command", ["post-install", "setup-profile", "install", "gateway configure --port 18999"])
def test_a_new_profile_home_is_private_from_its_creation(tmp_path, monkeypatch, capsys, command, mask):
    """Codex writes its databases there with the mode of the umask."""
    from pathlib import Path

    from dot_bridge import cli, post_install

    monkeypatch.setenv("HOME", str(tmp_path))
    client = tmp_path / "codex"
    client.write_text(f"#!/bin/sh\necho codex-cli {post_install.CODEX}\n")
    client.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    home = tmp_path / "between/new"
    first = []
    create = Path.mkdir

    def observe(path, *args, **options):
        create(path, *args, **options)
        if path == home:
            first.append(mode(path))

    monkeypatch.setattr(Path, "mkdir", observe)
    words = command.split()
    if command == "install":
        words += ["--dest", str(tmp_path / "bin")]
    previous = os.umask(mask)
    try:
        cli.main(["--codex-home", str(home), *words])
    finally:
        os.umask(previous)
    # mkdir calls itself again once it has made the folders above, so one creation can be seen twice.
    assert set(first) == {0o700} and mode(home) == 0o700, capsys.readouterr()
    assert mode(home.parent) == 0o777 & ~mask


def test_signed_out_doctor_names_open_folders_with_their_command(tmp_path, capsys):
    from dot_bridge.cli import main

    home = tmp_path / "profile"
    state = home / ".dot_bridge"
    state.mkdir(parents=True)
    for folder in (home, state):
        folder.chmod(0o755)
    assert main(["--codex-home", str(home), "doctor", "--local-only"]) == 1
    shown = capsys.readouterr().out
    for folder in (home, state):
        command = shlex.join(["chmod", "700", "--", str(folder)])
        assert any(line.endswith(command) for line in shown.splitlines()), shown
        assert mode(folder) == 0o755


def test_old_directory_stays_as_found_and_doctor_quotes_repair(tmp_path):
    root = tmp_path / ".dot_bridge"
    legacy = root / "old 'profile"
    legacy.mkdir(parents=True)
    legacy.chmod(0o755)
    lock = legacy / "old.lock"
    lock.touch()
    lock.chmod(0o644)
    fileio._ensure_private_dir(legacy)
    assert mode(legacy) == 0o755
    messages = doctor.profile_permissions(tmp_path)
    for path, wanted in [(legacy, 0o700), (lock, 0o600)]:
        assert sum(shlex.join(["chmod", format(wanted, "o"), "--", str(path)]) in m for m in messages) == 1
    assert mode(lock) == 0o644


@pytest.mark.parametrize("name", ["compute-spare.lock", "compute-spare.start"])
def test_doctor_reports_the_connection_helper_locks_of_022_and_024(tmp_path, name):
    folder = tmp_path / ".dot_bridge/env"
    folder.mkdir(parents=True)
    lock = folder / name
    lock.touch(mode=0o600)
    lock.chmod(0o644)
    repair = shlex.join(["chmod", "600", "--", str(lock)])
    assert any(repair in message for message in doctor.profile_permissions(tmp_path))
    lock.chmod(0o600)
    assert all(str(lock) not in message for message in doctor.profile_permissions(tmp_path))


def test_first_lock_without_directory_setup_waits_until_acquisition(tmp_path, ordinary_umask):
    from dot_bridge.profile_locks import FileLock

    path = tmp_path / ".dot_bridge/one/two/first.lock"
    guard = FileLock(path)
    assert not path.parent.exists()
    with guard:
        assert all(mode(folder) == 0o700 for folder in path.parents if folder.is_relative_to(tmp_path / ".dot_bridge"))
        assert mode(path) == 0o600


def test_lock_creation_on_filesystem_without_chmod(tmp_path, monkeypatch, ordinary_umask):
    import errno
    from dot_bridge.profile_locks import FileLock

    attempted = []

    def no_modes(fd, requested):
        attempted.append(requested)
        raise OSError(errno.EOPNOTSUPP, "unsupported")

    monkeypatch.setattr(os, "fchmod", no_modes)
    path = tmp_path / ".dot_bridge/env/sample.lock"
    with FileLock(path):
        assert mode(path) == 0o600
    assert attempted == [0o600]


def test_doctor_reports_existing_lock_at_normal_entry(tmp_path, capsys):
    from dot_bridge.cli import main
    import json

    root = tmp_path / ".dot_bridge"
    root.mkdir(mode=0o700)
    lock = root / "legacy.lock"
    lock.touch()
    lock.chmod(0o644)
    main(["--codex-home", str(tmp_path), "doctor", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert any(shlex.join(["chmod", "600", "--", str(lock)]) in msg for msg in report["advisories"])
    assert mode(lock) == 0o644


@pytest.mark.parametrize("stage", [".dot_bridge", "env", "held"])
def test_restart_after_creator_dies_at_each_stage(tmp_path, stage):
    script = """
import os, sys
from pathlib import Path
from dot_bridge.compute_autostart import lock
os.umask(0o022)
mkdir = Path.mkdir
def progress(name):
    if name == sys.argv[2]:
        print(name, flush=True)
        sys.stdin.readline()
def observe(path, *args, **kwargs):
    mkdir(path, *args, **kwargs)
    progress(path.name)
Path.mkdir = observe
with lock(Path(sys.argv[1])):
    progress("held")
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path), stage], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as owner:
        try:
            assert owner.stdout.readline().strip() == stage
        finally:
            owner.kill()
    with compute_autostart.lock(tmp_path):
        path = tmp_path / ".dot_bridge/env/autostart.lock"
        assert [mode(p) for p in (path.parent.parent, path.parent, path)] == [0o700, 0o700, 0o600]


def test_lock_fallback_on_mount_without_flock_or_chmod(tmp_path, monkeypatch):
    import errno
    import inspect
    import warnings
    from filelock import FileLock, Timeout

    def no_lock(*args):
        raise OSError(errno.ENOSYS, "flock unsupported")

    def no_mode(*args):
        raise OSError(errno.EOPNOTSUPP, "chmod unsupported")

    native = inspect.getmodule(FileLock._needs_soft_acquire)
    monkeypatch.setattr(native, "lock_fd_nonblocking", no_lock)
    monkeypatch.setattr(os, "fchmod", no_mode)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="flock not supported on this filesystem")
        with compute_autostart.lock(tmp_path):
            with pytest.raises(Timeout):
                compute_autostart.lock(tmp_path).acquire(timeout=0)
        with compute_autostart.lock(tmp_path):
            pass


USE = """
import os, sys, threading, time
from pathlib import Path
from dot_bridge.agents import AgentTeam
from dot_bridge.compute_fleet import Fleet
from dot_bridge.mcp_stdio import CallContext
from dot_bridge import compute_checkpoint, compute_keys, compute_save, events, fileio, gateway
from dot_bridge.affinity import Affinity
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.env_access import Environments
from dot_bridge.profile_locks import FileLock

home, handle = Path(sys.argv[1]), "env-" + sys.argv[3] * 32
os.umask(int(sys.argv[2], 8))
state = home / ".dot_bridge"
team = AgentTeam(home, lambda: None)
try:
    team.call("list", {}, CallContext(None, None, threading.Event(), lambda *args: None, None))
finally:
    team.close()
Fleet.new(home, "fixture", {}).save(state="done")
member = dict(alias=sys.argv[3], generation="g" * 32)
Environments(home, None, None)._store(handle, dict(mode="draft", state="running", created=time.time(), compute=member))
public = compute_keys.identity(home, handle)
compute_keys.pin(home, handle, handle, public)
names = [".dot_bridge", "compute-output", handle, "g" * 32]
with compute_checkpoint.pinned_parent(home.absolute(), names, home.lstat(), create=True) as folder:
    compute_checkpoint.require(compute_checkpoint.restrict_to_owner(folder.path), "Cannot protect checkpoint directory.")
compute_save.make_directory(state / "saves/mine", mode=0o700, parents=True, exist_ok=True)
compute_save.require(compute_save.restrict_to_owner(state / "saves/mine"), "Cannot protect save directory.")
AnalyticsLedger(home).record_turn(
    profile="default", plane="worker", status="completed", response_id=handle, usage={"total_tokens": 5}
)
gateway.claim_release(home)
events.publish(home, "machine.back", "dev")
events._flush(5)
Affinity(state / "pools" / "fixture")
with FileLock(str(state / "env/one.lock"), timeout=1, mode=0o600):
    pass
"""


@pytest.mark.parametrize("mask", ["022", "002", "000"])
def test_a_profile_works_under_the_usual_umasks(tmp_path, mask):
    """Our test machines had 077, where every folder is private by itself. A usual Linux has one of these."""

    def use(handle):
        done = subprocess.run([sys.executable, "-c", USE, str(tmp_path), mask, handle], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr

    state = tmp_path / ".dot_bridge"
    use("a")
    folders = [state, *(p for p in state.rglob("*") if p.is_dir())]
    assert len(folders) > 8 and {str(p.relative_to(tmp_path)): mode(p) for p in folders if mode(p) != 0o700} == {}
    files = [p for p in state.rglob("*") if p.is_file()]
    assert {str(p.relative_to(state)): mode(p) for p in files if mode(p) != 0o600} == {}
    assert {"agents", "env", "pools", "compute-fleets"} <= {p.name for p in folders}
    # A regular write alone cannot distinguish a legacy mode from an owner's deliberate sharing choice.
    between = [state / "compute-ssh", state / "compute-output", state / "pools"]
    for folder in between:
        folder.chmod(0o777 & ~int(mask, 8))
    use("a")
    use("b")
    assert {mode(folder) for folder in between} == {0o777 & ~int(mask, 8)}


def opened(folder):
    """As `git clone`, an unpacked zip file or `chmod -R` leaves a folder that the bridge had made private."""
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o755)
    return folder


@pytest.mark.parametrize("verb", ["checkpoint", "down"])
def test_an_opened_output_folder_stops_neither_the_copy_nor_the_end(lease, ordinary_umask, verb):  # noqa: F811
    """The lease lived on without a way to end it: each try stopped at a folder that chmod could repair."""
    from unittest.mock import Mock

    from test_compute_lifecycle import collection, zip_bytes

    from dot_bridge import compute_lifecycle

    collection(lease, zip_bytes())
    lease.m._wait = Mock(return_value={"phase": "deleted"})
    generation = lease.m.record(HANDLE)["compute"]["generation"]
    folder = opened(lease.m.home / ".dot_bridge/compute-output" / HANDLE / generation)
    report, code = compute_lifecycle.command(lease.m, verb, HANDLE)
    assert code == 0, report
    assert mode(folder) == 0o700 and list(folder.glob("checkpoint-*.zip"))


def test_an_opened_output_folder_takes_the_receipt_of_a_lost_machine(lease, monkeypatch, ordinary_umask):  # noqa: F811
    from dot_bridge import compute_checkpoint

    monkeypatch.setattr(compute_checkpoint, "local", lambda *args, **kwargs: None)
    row = lease.m.record(HANDLE)
    folder = opened(lease.m.home / ".dot_bridge/compute-output" / HANDLE / row["compute"]["generation"])
    compute_checkpoint.incomplete_final_copy(lease.m, HANDLE, row)
    assert mode(folder) == 0o700 and (folder / "retirement.json").is_file()


def test_an_opened_key_folder_takes_a_new_login(tmp_path, ordinary_umask):
    from dot_bridge import compute_keys

    public = compute_keys.identity(tmp_path, HANDLE)
    folder = opened(tmp_path / ".dot_bridge/compute-ssh" / f"{HANDLE}.dbr")
    (folder / "client").chmod(0o644)
    assert compute_keys.identity(tmp_path, HANDLE) == public
    assert [mode(folder), mode(folder / "client")] == [0o700, 0o600]


def test_an_opened_save_folder_takes_a_save(pc, ordinary_umask):  # noqa: F811
    from dot_bridge import compute_save

    folder = opened(pc.manager.home / ".dot_bridge/saves" / HANDLE)
    report, code = compute_save.save(pc.manager, HANDLE)
    assert code == 0, report
    assert mode(folder) == 0o700
    opened(folder)
    report, code = compute_save.save(pc.manager, HANDLE, credentials=True)
    assert code == 0, report
    assert mode(folder) == 0o700
