# SPDX-License-Identifier: 0BSD
import hashlib
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dot_bridge import podssh_package as package


def release(monkeypatch):
    data = b"test executable"
    pin = dict(version="1.1.0", PinnedSha256=hashlib.sha256(data).hexdigest(), url="https://invalid/podssh")
    monkeypatch.setattr(package, "pin", lambda: pin)
    published = pin["url"]

    def download(url):
        if url != published:
            response = package.httpx.Response(404, request=package.httpx.Request("GET", url))
            response.raise_for_status()
        return data

    monkeypatch.setattr(package, "download", download)
    monkeypatch.setattr(
        package.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, b"podssh 1.1.0 (build)")
    )
    return pin


def test_release_download_refuses_an_unknown_asset(tmp_path, monkeypatch):
    pin = release(monkeypatch)
    pin["url"] += "-missing"
    assert package.install(tmp_path) is None


def test_parallel_offline_and_quarantine(tmp_path, monkeypatch):
    home = tmp_path / "\u00fc space"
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
    pin["PinnedSha256"] = "0" * 64
    assert package.install(tmp_path) is None
    assert not (tmp_path / ".dot_bridge" / "podssh" / ("1.2.0-" + pin["PinnedSha256"]) / package.EXE).exists()


def test_upgrade_and_rollback(tmp_path, monkeypatch):
    pin = release(monkeypatch)
    first = package.install(tmp_path)
    pin["PinnedSha256"] = hashlib.sha256(b"second").hexdigest()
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

    home = tmp_path / "\u00fc space"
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


@pytest.fixture
def server(monkeypatch):
    """Its answer goes through the real download."""
    import threading
    from contextlib import asynccontextmanager
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    data = b"x" * 3_000_000
    asked = []

    class Answer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/moved":  # As the page of a release does.
                self.send_response(302)
                self.send_header("Location", "/podssh")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            asked.append(self.path)
            if self.path == "/headers":
                self.connection.sendall(b"HTTP/1.1 200 OK\r\nX-Incomplete: ")
                self.connection.settimeout(3)
                try:
                    self.connection.recv(1)  # Cancellation closes the connection before the headers complete.
                except TimeoutError:
                    self.connection.sendall(b"done\r\nContent-Length: 0\r\n\r\n")
                return
            self.send_response(200 if self.path == "/podssh" else 503)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    fetch = package.download
    pin = release(monkeypatch)
    pin["PinnedSha256"] = hashlib.sha256(data).hexdigest()
    with ThreadingHTTPServer(("127.0.0.1", 0), Answer) as service:
        threading.Thread(target=service.serve_forever, daemon=True).start()
        stream = package.httpx.AsyncClient.stream

        @asynccontextmanager
        async def local(client, method, url, **kwargs):  # The pin needs https. The words do not depend on it.
            async with stream(
                client, method, url.replace("https://invalid", f"http://127.0.0.1:{service.server_port}"), **kwargs
            ) as answer:
                yield answer

        monkeypatch.setattr(package.httpx.AsyncClient, "stream", local)
        monkeypatch.setattr(package, "download", fetch)
        yield pin, asked
        service.shutdown()


def test_first_installation_says_what_and_how_large_once(tmp_path, server):
    pin, asked = server
    said = []
    for _ in range(3):
        with package.telling(said.append):
            assert package.install(tmp_path)
    assert len(asked) == 1 and len(said) == 2
    assert said[0].startswith("Downloading podssh (3 MB)") and "once" in said[0]
    assert said[1].startswith("Installed podssh 1.1.0 in ")


def test_a_release_page_that_sends_the_download_on(tmp_path, server):
    pin, asked = server
    pin["url"] = "https://invalid/moved"
    assert package.install(tmp_path) and asked == ["/podssh"]


@pytest.mark.parametrize(
    ("system", "machine", "file"),
    [
        ("Windows", "AMD64", "x86_64-pc-windows-msvc.exe"),
        ("Windows", "ARM64", "aarch64-pc-windows-msvc.exe"),
        ("Linux", "x86_64", "x86_64-unknown-linux-musl"),
        ("Linux", "aarch64", "aarch64-unknown-linux-musl"),
        ("Darwin", "x86_64", "x86_64-apple-darwin"),
        ("Darwin", "arm64", "aarch64-apple-darwin"),
    ],
)
def test_this_release_names_one_client_for_each_computer(monkeypatch, system, machine, file):
    """Reads the pins only. Nothing is downloaded."""
    monkeypatch.setattr(package.platform, "system", lambda: system)
    monkeypatch.setattr(package.platform, "machine", lambda: machine)
    pin = package.pin()
    assert set(pin) == {"version", "PinnedSha256", "url"}
    assert re.fullmatch(r"\d+\.\d+\.\d+(-[\w.]+)?", pin["version"])
    assert re.fullmatch("[0-9a-f]{64}", pin["PinnedSha256"])
    page = "https://github.com/PodUtils/podssh/releases/download/"
    assert pin["url"] == f"{page}v{pin['version']}/podssh-{file}"


def test_the_pins_are_of_one_release():
    pins = json.loads(Path(package.__file__).with_name("podssh.json").read_text(encoding="utf8"))
    assert len(pins) == len({pin["PinnedSha256"] for pin in pins.values()}) == 6
    assert {pin["version"] for pin in pins.values()} == {"1.1.0-beta.5"}


def test_reason_for_no_client(tmp_path, server, monkeypatch):
    pin, asked = server

    def why():
        with package.telling() as told:
            assert package.install(tmp_path) is None
        return told.reason

    pin["url"] = "https://invalid/broken"
    assert why() == "the download failed (HTTPStatusError)"
    pin["url"], right = "https://invalid/podssh", pin["PinnedSha256"]
    pin["PinnedSha256"] = "0" * 64
    assert "checksum" in why()
    pin["PinnedSha256"] = right
    exe = package.install(tmp_path)
    exe.write_bytes(b"other")
    assert "changed" in why() and why().endswith(str(exe.parent))
    exe.unlink()
    assert "removed" in why()
    for path in (exe.parent / "installed", exe.parent):  # What the line tells the user to do.
        path.unlink() if path.is_file() else path.rmdir()
    monkeypatch.setattr(package.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, b""))
    assert "does not start" in why() and "does not start" in why()
    monkeypatch.setattr(package, "pin", lambda: None)
    assert "no client for this computer" in why()


def test_old_versions_go_when_nobody_uses_them(tmp_path, monkeypatch):
    import json
    import time

    pin = release(monkeypatch)
    old = package.install(tmp_path)
    pin["PinnedSha256"] = hashlib.sha256(b"second").hexdigest()
    monkeypatch.setattr(package, "download", lambda url: b"second")
    new = package.install(tmp_path)
    root = old.parents[1]
    other = root / "not-a-version"
    other.mkdir()
    assert old.exists(), "another release of the bridge can still use it today"
    past = time.time() - package.KEEP_S - 60
    os.utime(old.parent / "installed", (past, past))
    os.utime(other, (past, past))
    (root / "active.json").write_text(json.dumps({"version": str(old)}))
    package.install(tmp_path)
    assert old.exists(), "its mux still runs"
    (root / "active.json").unlink()
    if os.name == "nt":  # A running program cannot be removed. Then the version stays whole.
        with old.open("rb"):
            package.install(tmp_path)
            assert old.exists() and (old.parent / "installed").exists()
    assert package.install(tmp_path) == new
    assert not old.parent.exists() and new.exists() and other.exists()


def test_use_keeps_a_version_young(tmp_path, monkeypatch):
    import time

    release(monkeypatch)
    exe = package.install(tmp_path)
    marker = exe.parent / "installed"
    past = time.time() - package.KEEP_S - 60
    os.utime(marker, (past, past))
    assert package.install(tmp_path) == exe
    assert time.time() - marker.stat().st_mtime < 60


def test_an_unchanged_client_is_checked_once(tmp_path, monkeypatch):
    """The checksum and a start of the client cost each command 60 ms."""
    release(monkeypatch)
    run, started = package.subprocess.run, []
    monkeypatch.setattr(package.subprocess, "run", lambda *a, **kw: started.append(a) or run(*a, **kw))
    exe = package.install(tmp_path)
    assert package.install(tmp_path) == exe and len(started) == 1
    info = exe.stat()
    exe.write_bytes(b"best executable")  # As long as before.
    os.utime(exe, ns=(info.st_atime_ns, info.st_mtime_ns + 100))
    assert package.install(tmp_path) is None
    exe.write_bytes(b"test executable")
    # Windows can give this write the time of the first one, and then nothing tells the two files apart.
    os.utime(exe, ns=(info.st_atime_ns, info.st_mtime_ns + 200))
    assert package.install(tmp_path) == exe and len(started) == 2


def test_trickle_releases_install_lock(tmp_path, server, monkeypatch):
    from types import SimpleNamespace

    clock = [0]
    monkeypatch.setattr(package, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 0))
    original = package.httpx.Response.aiter_bytes

    async def slowly(response, *args, **kwargs):
        async for chunk in original(response, *args, **kwargs):
            for byte in chunk:
                clock[0] += 1
                yield bytes([byte])

    with monkeypatch.context() as patch:
        patch.setattr(package.httpx.Response, "aiter_bytes", slowly)
        with package.telling() as told:
            assert package.install(tmp_path) is None
        assert "10 minutes" in told.reason
        assert clock[0] == 600
    assert package.install(tmp_path).exists()


def test_download_deadline_while_receiving_headers(server, monkeypatch):
    pin, asked = server
    monkeypatch.setattr(package, "DOWNLOAD_SECONDS", 1)
    with pytest.raises(package.DownloadDeadline):
        package.download(pin["url"].replace("/podssh", "/headers"))
    assert asked == ["/headers"]


def test_download_from_running_event_loop(tmp_path, server):
    import asyncio

    async def install():
        return package.install(tmp_path)

    assert asyncio.run(install()).is_file()
