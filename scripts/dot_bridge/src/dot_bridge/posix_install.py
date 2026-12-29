# SPDX-License-Identifier: 0BSD
"""Ownership, reader leases and publication of POSIX uv installations. Also runs in the standalone installer."""

import fcntl
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from functools import cache
from pathlib import Path

NAMES = ("cg_profile", "dot-bridge", "dot_bridge")
TAG = re.compile(r"dot-bridge-v[0-9]+\.[0-9]+\.[0-9]+")
GENERATION = re.compile(r"release-[0-9a-f]{32}")


def anchor_for(root):
    while len(root.parents) >= 4 and root.parent.name == "tools" and root.parents[2].name == ".bridge-first":
        root = root.parents[3]
    return root


@cache
def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        if sys.platform == "darwin":
            probe = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"], capture_output=True, text=True)
            if probe.returncode == 0 and probe.stdout.strip():
                return probe.stdout.strip()
        import psutil

        return str(psutil.boot_time())


def owner_file(folder):
    return folder.with_name("." + folder.name + ".owner.json")


@contextmanager
def owned_directory(folder):
    """Publish the locked ownership record before the directory can become visible.

    The outside name also covers death between mkdir and link. The inside name is the
    normal release lease and stays usable by interpreters after a successful install.
    """
    import psutil

    record = dict(path=str(folder), pid=os.getpid(), started=psutil.Process().create_time(), boot=boot_id())
    marker = owner_file(folder)
    if folder.exists() or folder.is_symlink():
        raise FileExistsError(f"Installation directory already exists: {folder}")
    with marker.open("xb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        lock.write(json.dumps(record).encode())
        lock.flush()
        os.fsync(lock.fileno())
        folder.mkdir(mode=0o700)
        os.link(marker, folder / "lease")
        yield lock


def record_for(folder, stream):
    try:
        record = json.load(stream)
        if (
            record["path"] == str(folder)
            and type(record["pid"]) is int
            and record["pid"] > 0
            and type(record["started"]) in (int, float)
            and math.isfinite(record["started"])
            and record["started"] > 0
            and isinstance(record["boot"], str)
            and record["boot"]
        ):
            return record
    except (ValueError, TypeError, KeyError):
        pass
    return None


def has_owner(folder):
    marker = owner_file(folder)
    if marker.is_symlink() or not marker.is_file():
        return False
    try:
        with marker.open("rb") as stream:
            return record_for(folder, stream) is not None
    except FileNotFoundError:
        return False


def owner_gone(record):
    import psutil

    if record["boot"] != boot_id():
        return True
    try:
        proc = psutil.Process(record["pid"])
        return proc.create_time() != record["started"] or proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
    except psutil.AccessDenied:
        return False


def collect_one(folder, *, pivot=None, bins=None):
    marker = owner_file(folder)
    if folder.parent.resolve() != folder.parent or folder.is_symlink() or marker.is_symlink():
        return
    try:
        with marker.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            record = record_for(folder, lock)
            if not record or not owner_gone(record):
                return
            if pivot is not None and pivot.resolve().is_relative_to(folder):
                return
            lease = folder / "lease"
            if lease.is_symlink() or (lease.exists() and not os.path.samestat(lease.stat(), os.fstat(lock.fileno()))):
                return
            if bins is not None:
                for name in NAMES:
                    tmp = bins / ("." + folder.name + "-" + name)
                    if tmp.is_symlink() and tmp.readlink() == pivot / name:
                        tmp.unlink()
            if folder.exists():
                shutil.rmtree(folder)
            marker.unlink()
    except (FileNotFoundError, BlockingIOError):
        pass  # Already collected, or the creator, uv, or a running interpreter holds the lease.


def collect_first(anchor, bins=None):
    """Called with the anchor writer lock, so a generation cannot be published under the collector."""
    store = anchor / ".bridge-first"
    if store.is_symlink():
        return
    pivot = store / "commands"
    for marker in store.glob(".release-*.owner.json"):
        name = marker.name[1 : -len(".owner.json")]
        if GENERATION.fullmatch(name):
            collect_one(store / name, pivot=pivot, bins=bins)


def collect_versions(versions):
    if versions.is_symlink():
        return
    try:
        active = (versions / "current").read_text().strip()
    except FileNotFoundError:
        active = None
    for marker in versions.glob(".dot-bridge-v*.owner.json"):
        name = marker.name[1 : -len(".owner.json")]
        if TAG.fullmatch(name) and name != active:
            collect_one(versions / name)


def unmarked_version(folder):
    return (
        folder.is_dir()
        and not folder.is_symlink()
        and not has_owner(folder)
        and (owner_file(folder).exists() or not (folder / "lease").is_file() or (folder / "installing").exists())
    )


def removal_advice(folder):
    command = shlex.join(["rm", "-rf", "--", str(folder)])
    return f"Unowned staging directory {folder}. After its installer and clients exit, remove it with {command}"


def staging_advice(root):
    anchor = anchor_for(root)
    store = anchor / ".bridge-first"
    folders = set()
    if store.is_dir() and not store.is_symlink():
        active = (store / "commands").resolve()
        for folder in store.glob("release-*"):
            if (
                folder.is_dir()
                and not folder.is_symlink()
                and not active.is_relative_to(folder)
                and not has_owner(folder)
            ):
                folders.add(folder)
    for prefix in {anchor, root}:
        versions = prefix / ".bridge-versions"
        if versions.is_symlink():
            continue
        try:
            current = (versions / "current").read_text().strip()
        except FileNotFoundError:
            current = None
        folders.update(
            folder
            for folder in versions.glob("dot-bridge-v*")
            if folder.name != current and TAG.fullmatch(folder.name) and unmarked_version(folder)
        )
    return [removal_advice(folder) for folder in sorted(folders)]


def startup(anchor, bins, lease):
    """A private interpreter takes a reader lease even when it is started directly or detached."""
    if lease and not hasattr(sys, "_dot_bridge_first_lease"):
        lock = open(lease, "rb")
        fcntl.flock(lock, fcntl.LOCK_SH)
        sys._dot_bridge_first_lease = lock
    if "--dry-run" in sys.argv or not sys.argv or Path(sys.argv[0]).absolute() not in (Path(bins) / n for n in NAMES):
        return
    anchor = Path(anchor)
    try:
        with (anchor / "uv-receipt.toml").open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            collect_first(anchor, Path(bins))
            collect_versions(anchor / ".bridge-versions")
    except (ValueError, OSError, subprocess.SubprocessError):
        return  # A command still works when staging is busy or maintenance is unavailable.


def atomic_text(path, text):
    if path.is_symlink():
        raise ValueError(f"Refusing linked installation file {path}")
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(text.encode())
            f.flush()
            os.fsync(f.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def install_hook(prefix, anchor, bins, *, lease=None):
    sites = list(prefix.glob("lib/python*/site-packages"))
    if len(sites) != 1 or sites[0].resolve() != sites[0].absolute():
        raise ValueError(f"Cannot identify the package directory in {prefix}")
    site = sites[0]
    source = globals().get("STANDALONE_SOURCE") or Path(__file__).read_text(encoding="utf-8")
    atomic_text(site / "_dot_bridge_posix.py", source)
    hook = (
        f"import _dot_bridge_posix as m; m.startup({str(anchor)!r}, {str(bins)!r}, {str(lease) if lease else None!r})\n"
    )
    atomic_text(site / "_dot_bridge_posix.pth", hook)


def install_candidate(uv, source, candidate, private_bin, *, environment):
    folder = candidate.parents[1]
    with (folder / "lease").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        subprocess.run(
            [uv, "tool", "install", "--python", "3.13", source],
            check=True,
            env={**environment, "UV_TOOL_DIR": str(candidate.parent), "UV_TOOL_BIN_DIR": str(private_bin)},
            stdout=sys.stderr,
            pass_fds=(lock.fileno(),),
        )
