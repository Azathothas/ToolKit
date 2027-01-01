# SPDX-License-Identifier: 0BSD
"""Optional PC executable. Release keys are linux-x86_64, windows-x86_64, etc.
Each entry has version (without v), PinnedSha256 and url of the uncompressed executable.
"""

import hashlib
import json
import os
import platform
import re
import subprocess
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

import httpx
from filelock import FileLock, Timeout

from .windows_console import NO_WINDOW
from .fileio import _ensure_private_dir, atomic_write_bytes

EXE = "podssh.exe" if os.name == "nt" else "podssh"
DOWNLOAD_SECONDS = 600
KEEP_S = 24 * 3600
VERSION = re.compile(r"[0-9][\w.-]{0,63}-[a-f0-9]{64}")


def pin():
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(arch, arch)
    return json.loads(Path(__file__).with_name("podssh.json").read_bytes()).get(f"{platform.system().lower()}-{arch}")


class Telling:
    """What an installation says while it runs, and why there is no client after it."""

    def __init__(self, say=None):
        self.say = say or (lambda text: None)
        self.reason = "the client is not usable"


_TOLD = ContextVar("podssh_told", default=None)


@contextmanager
def telling(say=None):
    told = Telling(say)
    reset = _TOLD.set(told)
    try:
        yield told
    finally:
        _TOLD.reset(reset)


def none(reason):
    if told := _TOLD.get():
        told.reason = reason


class DownloadDeadline(TimeoutError):
    pass


def download(url):
    import asyncio

    deadline = time.monotonic() + DOWNLOAD_SECONDS
    told = _TOLD.get() or Telling()

    async def fetch():
        try:
            async with (
                asyncio.timeout(max(0, deadline - time.monotonic())),
                httpx.AsyncClient(timeout=15, follow_redirects=True) as client,
                client.stream("GET", url) as response,
            ):
                response.raise_for_status()
                size = response.headers.get("content-length", "")
                large = f" ({int(size) / 1e6:.0f} MB)" if size.isdecimal() else ""
                told.say(
                    f"Downloading podssh{large}, the SSH client for leased machines. This happens once for each version."
                )
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if time.monotonic() >= deadline:
                        raise DownloadDeadline
                    data.extend(chunk)
                    if len(data) > 128 << 20:
                        raise ValueError("Oversized SSH client")
                if time.monotonic() >= deadline:
                    raise DownloadDeadline
                return bytes(data)
        except TimeoutError as exc:
            raise DownloadDeadline from exc

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(fetch())
    # The synchronous installer is also callable from an event loop.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(asyncio.run, fetch()).result()


def forget_old(root, folder):
    """Remove versions that nobody has used for a day and no process uses now.

    Two releases of the bridge can share a profile, each with its own client. A day keeps them from removing and
    downloading it in turn."""
    now = time.time()
    with os.scandir(root) as entries:
        old = [
            Path(entry)
            for entry in entries
            if VERSION.fullmatch(entry.name) and entry.name != folder.name and now - used(Path(entry)) > KEEP_S
        ]
    if not old:
        return
    with FileLock(str(root / "install.lock"), timeout=0, mode=0o600):
        try:
            active = json.loads((root / "active.json").read_bytes())["version"]
        except FileNotFoundError:
            active = None
        for one in old:
            if active is None or Path(active).parent != one:
                # Windows refuses the first step while the program runs, and then nothing has changed.
                for name in (EXE, "installed"):
                    (one / name).unlink(missing_ok=True)
                one.rmdir()


def used(folder):
    marker = folder / "installed"
    try:
        return (marker if marker.exists() else folder).stat().st_mtime
    except OSError:
        return time.time()


def install(home):
    """Keep older generations usable. A missing installed file may be quarantined: never fetch it again."""
    try:
        entry = pin()
        if not entry:
            return none("this release brings no client for this computer")
        version, digest, url = (entry[k] for k in ("version", "PinnedSha256", "url"))
        if not (
            re.fullmatch(r"[0-9][\w.-]{0,63}", version)
            and re.fullmatch("[a-f0-9]{64}", digest)
            and url.startswith("https://")
        ):
            return none("this release names its client in a wrong way")
        root = home.resolve() / ".dot_bridge" / "podssh"
        _ensure_private_dir(root.parent)
        _ensure_private_dir(root)
        folder = root / f"{version}-{digest}"
        _ensure_private_dir(folder)
        exe = folder / EXE
        marker = folder / "installed"
        gone = f"the client was removed or changed, perhaps by a virus scanner. To download it again, delete {folder}"
        if not marker.exists():
            with FileLock(str(root / "install.lock"), timeout=20, mode=0o600):
                if not exe.exists():
                    if marker.exists():
                        return none(gone)
                    begun = time.monotonic()
                    data = download(url)
                    if hashlib.sha256(data).hexdigest() != digest:
                        return none("the download has another checksum than this release names")
                    atomic_write_bytes(exe, data, mode=0o700, require_private=True)
                    if told := _TOLD.get():
                        told.say(f"Installed podssh {version} in {time.monotonic() - begun:.0f} s.")
                if not marker.exists():
                    atomic_write_bytes(marker, b"", require_private=True)
        if not exe.exists():
            return none(gone)
        with exe.open("rb") as stream:
            # The checksum of 59 MB and a start take 60 ms, so a file that has not changed since is not checked again.
            # The folder belongs to the user alone, and the marker holds nothing until the client has started once.
            info = os.fstat(stream.fileno())
            same = json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]).encode()
            known = marker.read_bytes() == same
            if not known and hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return none(gone)
        if not known:
            check = subprocess.run(
                [str(exe), "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                creationflags=NO_WINDOW,
            )
            known = check.returncode == 0 and check.stdout.split()[:2] == [b"podssh", version.encode()]
            if known:
                atomic_write_bytes(marker, same, require_private=True)
        if known:
            with suppress(OSError, ValueError, KeyError, TypeError):
                if time.time() - used(folder) > 3600:
                    os.utime(marker)
                forget_old(root, folder)
            return exe
        none("the client does not start")
    except Timeout:
        none("another command still installs the client")
    except DownloadDeadline:
        none("the download exceeded 10 minutes. Retry on a faster connection")
    except httpx.HTTPError as exc:
        none(f"the download failed ({type(exc).__name__})")
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        none(f"the client could not be installed or started ({type(exc).__name__})")
    return None
