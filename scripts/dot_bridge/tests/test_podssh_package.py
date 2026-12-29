# SPDX-License-Identifier: 0BSD
import hashlib
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from dot_bridge import podssh_package as package


def release(monkeypatch):
    data = b"test executable"
    pin = dict(version="1.1.0", sha256=hashlib.sha256(data).hexdigest(), url="https://invalid/podssh")
    monkeypatch.setattr(package, "pin", lambda: pin)
    monkeypatch.setattr(package, "download", lambda url: data)
    monkeypatch.setattr(
        package.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, b"podssh 1.1.0 (build)")
    )
    return pin


def test_parallel_offline_and_quarantine(tmp_path, monkeypatch):
    home = tmp_path / "ü space"
    pin = release(monkeypatch)
    calls = []
    fetch = package.download
    monkeypatch.setattr(package, "download", lambda url: calls.append(url) or fetch(url))
    with ThreadPoolExecutor(4) as pool:
        paths = list(pool.map(package.install, [home] * 8))
    assert len(set(paths)) == 1 and calls == [pin["url"]]
    exe = paths[0]
    assert exe.read_bytes() == b"test executable"
    exe.unlink()
    assert package.install(home) is None and len(calls) == 1


def test_fail_closed(tmp_path, monkeypatch):
    pin = release(monkeypatch)
    pin["version"] = "1.2.0"
    assert package.install(tmp_path) is None
    pin["sha256"] = "0" * 64
    assert package.install(tmp_path) is None
    assert not (tmp_path / ".dot_bridge" / "podssh" / ("1.2.0-" + pin["sha256"]) / package.EXE).exists()


def test_upgrade_and_rollback(tmp_path, monkeypatch):
    pin = release(monkeypatch)
    first = package.install(tmp_path)
    pin["sha256"] = hashlib.sha256(b"second").hexdigest()
    monkeypatch.setattr(package, "download", lambda url: b"second")
    second = package.install(tmp_path)
    assert second != first and first.exists()
    release(monkeypatch)
    assert package.install(tmp_path) == first
    first.write_bytes(b"changed")
    assert package.install(tmp_path) is None


@pytest.mark.skipif(os.name != "nt", reason="requires Windows file sharing")
def test_windows_scanner_holds_executable(tmp_path, monkeypatch):
    import ctypes
    from ctypes import wintypes

    home = tmp_path / "ü space"
    release(monkeypatch)
    exe = package.install(home)
    assert exe is not None
    monkeypatch.setattr(package, "download", lambda url: pytest.fail("unexpected second download"))
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    held = kernel.CreateFileW(str(exe), wintypes.DWORD(0x80000000), 0, None, 3, 0, None)
    if held == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        assert package.install(home) is None
    finally:
        kernel.CloseHandle(held)
    assert package.install(home) == exe


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
@pytest.mark.parametrize("mask", [0o022, 0])
def test_private_install_lock(tmp_path, monkeypatch, mask):
    release(monkeypatch)
    previous = os.umask(mask)
    try:
        assert package.install(tmp_path) is not None
    finally:
        os.umask(previous)
    assert (tmp_path / ".dot_bridge" / "podssh" / "install.lock").stat().st_mode & 0o777 == 0o600
