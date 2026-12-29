# SPDX-License-Identifier: 0BSD
"""Optional PC executable. Release keys are linux-x86_64, windows-x86_64, etc.
Each entry has version (without v), sha256 and url of the uncompressed executable.
"""

import hashlib
import json
import os
import platform
import re
import subprocess
from pathlib import Path

import httpx
from filelock import FileLock

from .fileio import _ensure_private_dir, atomic_write_bytes

EXE = "podssh.exe" if os.name == "nt" else "podssh"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def pin():
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(arch, arch)
    return json.loads(Path(__file__).with_name("podssh.json").read_bytes()).get(f"{platform.system().lower()}-{arch}")


def download(url):
    with httpx.stream("GET", url, timeout=15) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > 128 << 20:
                raise ValueError("Oversized SSH client")
        return bytes(data)


def install(home):
    """Keep older generations usable. A missing installed file may be quarantined: never fetch it again."""
    try:
        entry = pin()
        if not entry:
            return None
        version, digest, url = (entry[k] for k in ("version", "sha256", "url"))
        if not (
            re.fullmatch(r"[0-9][\w.-]{0,63}", version)
            and re.fullmatch("[a-f0-9]{64}", digest)
            and url.startswith("https://")
        ):
            return None
        root = home.resolve() / ".dot_bridge" / "podssh"
        _ensure_private_dir(root.parent)
        _ensure_private_dir(root)
        folder = root / f"{version}-{digest}"
        _ensure_private_dir(folder)
        exe = folder / EXE
        marker = folder / "installed"
        if not marker.exists():
            with FileLock(str(root / "install.lock"), timeout=20, mode=0o600):
                if not exe.exists():
                    if marker.exists():
                        return None
                    data = download(url)
                    if hashlib.sha256(data).hexdigest() != digest:
                        return None
                    atomic_write_bytes(exe, data, mode=0o700, require_private=True)
                if not marker.exists():
                    atomic_write_bytes(marker, b"", require_private=True)
        with exe.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return None
        check = subprocess.run(
            [str(exe), "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5, creationflags=HIDDEN
        )
        if check.returncode == 0 and check.stdout.split()[:2] == [b"podssh", version.encode()]:
            return exe
    except (OSError, ValueError, AttributeError, KeyError, TypeError, httpx.HTTPError, subprocess.SubprocessError):
        pass
    return None
