"""Observe the modes at creation, including from a second process using the same home."""

import os
import shlex
import stat
import subprocess
import sys

import pytest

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
        assert any(shlex.join(["chmod", format(wanted, "o"), "--", str(path)]) in m for m in messages)
    assert mode(lock) == 0o644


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
