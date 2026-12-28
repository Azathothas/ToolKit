# SPDX-License-Identifier: 0BSD
"""Another process replaces a state file, as 0.1.19 does, while this release reads it. No read may fail or say that
the file is broken. Windows refuses a reader for a part of a millisecond while a file is replaced."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from dot_bridge import container_lock, dot_limits, env_access, fileio, gateway, hosts, install_mcp, worker_plane
from dot_bridge.errors import BridgeError

HANDLE = "env-" + "1" * 32
SECONDS = float(os.environ.get("DOT_BRIDGE_STRESS_SECONDS", "3"))

# What an old release does: a file beside it, then os.replace. It also reads with a plain open.
REPLACER = """
import os, sys, time
path, end = sys.argv[1], time.monotonic() + float(sys.argv[2])
data = open(path, "rb").read()
print("ready", flush=True)
n = 0
new = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.x1.tmp")  # As every release names it.
while time.monotonic() < end:
    with open(new, "wb") as f:
        f.write(data)
    try:
        os.replace(new, path)
        n += 1
    except PermissionError:
        pass
    try:
        with open(path, "rb") as f:
            f.read()
    except PermissionError:
        pass
print(n)
"""


def lease_list(home):
    manager = env_access.Environments(home, None, None)
    manager.path.parent.mkdir(parents=True)
    manager._store(HANDLE, dict(mode="draft", state="running"))
    return manager.path, lambda: list(manager.records()) == [HANDLE]


def worker_registry(home):
    registry = worker_plane.WorkerRegistry(home / ".dot_bridge" / "workers")
    registry.path.parent.mkdir(parents=True, exist_ok=True)
    registry.path.write_text(
        json.dumps({"schema_version": worker_plane.REGISTRY_SCHEMA_VERSION, "workers": {"a" * 64: {"status": "idle"}}})
    )
    before = registry.load(repair=False)
    return registry.path, lambda: registry.load(repair=False) == before


def gateway_record(home):
    path = home / ".dot_bridge" / "managed.json"
    path.write_text(json.dumps(dict(instance="a" * 32, mode="worker", pid=1, port=18990)))
    return path, lambda: gateway._read_record(path)["port"] == 18990


def gateway_settings(home):
    path = home / ".dot_bridge" / "gateway-settings.json"
    path.write_text(json.dumps(dict(mode="worker", port=18990)))
    return path, lambda: gateway._saved_settings(home)["port"] == 18990


def reservation(home):
    slot = container_lock.ContainerLock(home / "slot", durable=True)
    slot.acquire(client="env", session=HANDLE, worker=HANDLE)
    return slot.path, lambda: slot.owns(HANDLE)


def account_limits(home):
    # An unreadable store counts as empty, so a limit was forgotten for a moment and no error told it.
    path = home / ".dot_bridge" / "limits.json"
    path.write_text(json.dumps({"version": 1, "accounts": {"one": {"reset_at": "later"}}}))
    return path, lambda: dot_limits._read(path) == {"one": {"reset_at": "later"}}


def client_file(home):
    path = home / ".claude.json"
    path.write_text(json.dumps({"mcpServers": {"dot_bridge": {"command": "x"}}}))
    return path, lambda: "dot_bridge" in hosts._config(path)["mcpServers"]


def client_config(home):
    path = home / "config.toml"
    path.write_text("[mcp_servers.dot_bridge]\ncommand = 'x'\n")
    return path, lambda: "dot_bridge" in install_mcp._read_config_text(path)[0]


@pytest.mark.parametrize(
    "kind",
    [
        lease_list,
        worker_registry,
        gateway_record,
        gateway_settings,
        reservation,
        account_limits,
        client_file,
        client_config,
    ],
    ids=lambda kind: kind.__name__,
)
def test_a_file_that_is_replaced_again_and_again_reads_well(tmp_path, kind):
    home = tmp_path / "home"
    (home / ".dot_bridge").mkdir(parents=True)
    path, read = kind(home)
    assert read()
    argv = [sys.executable, "-c", REPLACER, str(path), str(SECONDS)]
    errors, reads = [], 0
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as other:
        assert other.stdout.readline().strip() == "ready"
        while other.poll() is None:
            reads += 1
            try:
                assert read()
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}"[:200])
        replaced = int(other.stdout.read())
    assert replaced > 5 and reads > 20
    assert not errors, (len(errors), reads, replaced, sorted(set(errors))[:3])


@pytest.mark.skipif(os.name != "nt", reason="Windows takes the name away")
def test_a_missing_file_is_missing_at_once_unless_it_is_being_replaced(tmp_path):
    path, new = tmp_path / "a.json", tmp_path / ".a.json.x1.tmp"

    def missing():
        since = time.monotonic()
        with pytest.raises(FileNotFoundError):
            fileio.read_shared(path)
        return time.monotonic() - since

    assert missing() < 0.5
    new.write_text("new")
    os.utime(new, (1, 1))  # A writer died here long ago.
    assert missing() < 0.5
    os.utime(new)
    later = threading.Timer(0.6, new.rename, [path])
    later.start()
    assert fileio.read_shared(path) == "new"
    later.join()


HOLDER = """
import sys, time
from filelock import FileLock
with FileLock(sys.argv[1]):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
    if len(sys.argv) > 3:
        open(sys.argv[3], "w").write("{}")
"""


def first_lease(home):
    manager = env_access.Environments(home, None, None)
    manager.path.parent.mkdir(parents=True)
    return manager


def test_the_first_lease_that_another_process_is_storing_is_waited_for(tmp_path):
    """There is a lock and no list yet. After one second this was called a broken registry with a word on backups."""
    manager = first_lease(tmp_path / "home")
    argv = [sys.executable, "-c", HOLDER, str(manager.lock.lock_file), "3", str(manager.path)]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as other:
        assert other.stdout.readline().strip() == "held"
        assert manager.records() == {}
        other.wait(timeout=30)


def test_a_list_that_stays_busy_is_called_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(env_access, "FIRST_STORE_S", 1, raising=False)
    manager = first_lease(tmp_path / "home")
    argv = [sys.executable, "-c", HOLDER, str(manager.lock.lock_file), "20"]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as other:
        assert other.stdout.readline().strip() == "held"
        with pytest.raises(BridgeError) as refused:
            manager.records()
        other.kill()
    assert refused.value.code == "busy" and "backup" not in str(refused.value)
    assert "running since" in str(refused.value)


def test_a_broken_list_is_still_called_broken(tmp_path, monkeypatch):
    monkeypatch.setattr(env_access, "REGISTRY_READ_WAIT_S", 0)
    manager = first_lease(tmp_path / "home")
    manager.path.write_text("{")
    with pytest.raises(BridgeError, match="verified backup") as refused:
        manager.records()
    assert refused.value.code == "invalid_registry"


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")
def test_a_program_that_never_lets_go_is_not_a_broken_list(tmp_path, monkeypatch):
    import _winapi

    monkeypatch.setattr(env_access, "REGISTRY_READ_WAIT_S", 0)
    path, _ = lease_list(tmp_path / "home")
    manager = env_access.Environments(tmp_path / "home", None, None)
    handle = _winapi.CreateFile(str(path), 0x80000000, 0, 0, 3, 0, 0)  # It shares nothing.
    try:
        with pytest.raises(BridgeError) as refused:
            manager.records()
    finally:
        _winapi.CloseHandle(handle)
    assert refused.value.code == "busy" and "backup" not in str(refused.value) and path.name in str(refused.value)
    # No right to read is something else, and it lasts.
    subprocess.run(["icacls", str(path), "/deny", "*S-1-1-0:(R)"], check=True, capture_output=True)
    try:
        with pytest.raises(BridgeError, match="Check read access") as refused:
            manager.records()
        assert refused.value.code == "invalid_registry"
    finally:
        subprocess.run(["icacls", str(path), "/remove:d", "*S-1-1-0"], check=True, capture_output=True)


@pytest.mark.skipif(sys.platform == "win32", reason="Only Windows has a replacement gap")
def test_missing_file_is_opened_once(tmp_path, monkeypatch):
    attempts = []
    original = fileio.open_shared

    def observed(path):
        attempts.append(path)
        return original(path)

    path = tmp_path / "absent"
    monkeypatch.setattr(fileio, "open_shared", observed)
    with pytest.raises(FileNotFoundError):
        fileio.read_shared(path)
    assert attempts == [path]


@pytest.mark.parametrize(
    "names, expected",
    [
        ([], False),
        ([".a.json.more.x1.tmp"], False),
        ([".A.JSON.x1.tmp"], True),
        ([".a.json.old.tmp", ".a.json.new.tmp"], True),
    ],
)
def test_replacement_search_filters_on_disk(tmp_path, monkeypatch, names, expected):
    import ctypes
    from types import SimpleNamespace
    from unittest.mock import Mock

    path = tmp_path / "a.json"
    for name in names:
        (tmp_path / name).touch()
        if "old" in name:
            os.utime(tmp_path / name, (1, 1))

    # Exercise the same native search on Windows. Elsewhere model its
    # case-insensitive results and check that no full listing is requested.
    searches = []
    if sys.platform != "win32":
        from ctypes import wintypes

        rows = iter(names)

        def advance(handle, data):
            name = next(rows, None)
            if not name:
                return False
            data._obj.cFileName = name
            return True

        def first(pattern, data):
            searches.append(pattern)
            return 42 if advance(None, data) else wintypes.HANDLE(-1).value

        kernel = SimpleNamespace(FindFirstFileW=Mock(side_effect=first), FindNextFileW=advance, FindClose=Mock())
        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
        monkeypatch.setattr(fileio, "sys", SimpleNamespace(platform="win32"))
    assert fileio._being_replaced(path) is expected
    if sys.platform != "win32":
        assert searches == [str(tmp_path / ".a.json.*.tmp")]
        assert kernel.FindClose.call_count == bool(names)
