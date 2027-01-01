# SPDX-License-Identifier: 0BSD
"""Run on a Linux lease. What changed outside /workspace since the lease began, by content."""

import collections
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

MOST = 2000
BIG = 256 * 10**6  # A larger file is reported even when size and time match. Its content is not read.
ARCHIVE = 2 * 10**9
# State of the bridge, of one machine or of a cache. Everything else counts, and content decides on the other side.
# The PC adds the one list of what the bridge makes there (guest_kit/save_rules.py, OWN_HOME).
HOME = {".cache", ".npm/_cacache", ".npm/_logs", ".cargo/registry", ".cargo/git"}
HOME |= {".local/state/dot-bridge", ".local/share/containers"}
ETC = {"machine-id", "hostname", "hosts", "resolv.conf", "mtab", "ld.so.cache", "adjtime", ".pwd.lock"}
# This script travels alone. test_only_installed_link_files_are_omitted checks these against guest_kit.trust.
LINK_UNIT = "/etc/systemd/system/dot-bridge-link.service"
INSTALLED = {
    "/usr/local/lib/dot-bridge-link": "7b339e0e6eb351b99d1519eb5ab9c6bcc85e53d615301b957c88736e70265996",  # PinnedSha256
    LINK_UNIT: "fb88e274208ee3c1dfd71bd7ff20fa8f64c9a98615a7804f0bccca30c7068220",  # PinnedSha256
    "/etc/systemd/system/multi-user.target.wants/dot-bridge-link.service": "link:" + LINK_UNIT.encode().hex(),
}
# Lines that differ on each machine without any work of the user. Every other line of these files is the user's.
OWN_LINES = {
    ".ssh/authorized_keys": rb"ssh-ed25519 [A-Za-z0-9+/=]+ dot-bridge-guest",  # And the PC's own keys: `own`.
    ".ssh/config": rb"Include dot-bridge-group\.conf",
}
OTHERS = ("/srv", "/opt", "/mnt", "/usr/local", "/root", "/var/spool/cron", "/var/www")
OTHERS += ("/var/lib/postgresql", "/var/lib/mysql", "/var/lib/redis")


def digest(path, own=()):
    """`own`: SHA-256 of the login keys that the PC made for its leases. Each lease has another one."""
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            return "link:" + os.fsencode(os.readlink(path)).hex()
        if not stat.S_ISREG(info.st_mode):
            return "special"
        if info.st_size > BIG:
            return f"size:{info.st_size}:{info.st_mtime_ns}"
        if pattern := OWN_LINES.get("/".join(path.parts[-2:])):
            lines = [line.strip() for line in path.read_bytes().splitlines()]
            lines = [n for n in lines if n and not re.fullmatch(pattern, n)]
            lines = [n for n in lines if hashlib.sha256(n).hexdigest() not in own]
            # The order of login keys says nothing. In a configuration the first match counts.
            lines = sorted(lines) if path.name == "authorized_keys" else lines
            return hashlib.sha256(b"\n".join(lines)).hexdigest()
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"


def began(home, lease):
    for key in (home / ".local/state/dot-bridge-cloud-worker/leases" / lease / "host",):
        try:
            return key.stat().st_mtime
        except OSError:
            pass
    try:
        return Path("/etc/ssh/ssh_host_ed25519_key").stat().st_mtime
    except OSError:
        return 0.0


def changed(roots, since, until):
    """`roots`: {folder: (relative names left out, the smallest size that counts)}."""
    found, complete = [], True

    alone = os.getuid() != 0 and shutil.which("sudo") is None

    def missed(error):
        nonlocal complete
        if isinstance(error, FileNotFoundError):
            return
        if alone and isinstance(error, PermissionError) and error.filename:
            # Ignore inaccessible platform directories, never the user's own write-only directory.
            try:
                if os.lstat(error.filename).st_uid != os.getuid():
                    return
            except OSError:
                pass
        complete = False

    for root, (omit, least) in roots.items():
        for folder, inner, names in os.walk(root, onerror=missed):
            if time.monotonic() > until:
                return found, False
            place = Path(folder)
            relative = place.relative_to(root)
            inner[:] = [n for n in inner if str(relative / n) not in omit and n not in ("node_modules", "__pycache__")]
            for name in [*names, *(n for n in inner if (place / n).is_symlink())]:
                path = place / name
                try:
                    info = path.lstat()
                except OSError as exc:
                    missed(exc)
                    continue
                if str(relative / name) in omit or info.st_size < least or name.startswith("ssh_host_"):
                    continue
                if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    if max(info.st_mtime, info.st_ctime) > since:
                        found.append(path)
    return found, complete


UNIT = re.compile(r"cloud-agent-[0-9a-f]{12}\.service")


def own_tailscaled(home, proc=Path("/proc")):
    """If the login user runs a tailscaled of his own, which keeps its identity in the same file as that of ~/.dtn. The one
    that the image of a guest runs as root keeps it elsewhere."""
    user, ours = str(home.stat().st_uid), (home / ".dtn").resolve()
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            status = (process / "status").read_text()
            if not re.search(r"(?m)^Name:\s*tailscaled", status) or not re.search(rf"(?m)^Uid:\s*{user}\s", status):
                continue
            if not Path(os.readlink(process / "exe")).is_relative_to(ours):
                return True
        except (FileNotFoundError, ProcessLookupError):
            continue  # It ended meanwhile.
        except OSError:
            return True  # Nobody can tell which one it is, so the file counts as the user's.
    return False


def of_the_enrollment(path, home):
    """Files that the enrollment writes beside ~/.dtn, under names that a user could take. Their content decides."""
    try:
        name = path.relative_to(home).as_posix()
    except ValueError:
        return False
    try:
        units = home / ".config/systemd/user"
        if path.parent in (units, units / "default.target.wants") and UNIT.fullmatch(path.name):
            unit = units / path.name
            if path != unit and Path(os.readlink(path)).name != path.name or unit.is_symlink():
                return False
            starts = re.findall(r"(?m)^\s*Exec\w+\s*=\s*(.*)$", unit.read_text()[:65536])
            return bool(starts) and all(re.search(r"/\.dtn/bridge\.sh(\s|\"|'|$)", line) for line in starts)
        if name == ".local/share/tailscale/tailscaled.log.conf":
            there = (home / ".dtn/bin/tailscale").exists() or any(home.glob(".dtn/releases/*/tailscale/tailscaled*"))
            return there and not own_tailscaled(home) and "PrivateID" in json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        pass
    return False


def ranked(paths, home):
    """Folders with few changes first. An installed program has thousands, and must not hide one note of the user."""
    depth = len(home.parts) + 1
    tops = {path: path.parts[: depth if path.is_relative_to(home) else 3] for path in paths}
    sizes = collections.Counter(tops.values())
    return sorted(paths, key=lambda path: (sizes[tops[path]] > 3, sizes[tops[path]], str(path)))


def stopped(home):
    """(names, complete) of containers that do not run. What was written in them is on this disk only."""
    found, complete = [], True
    # Root and the login user have independent Podman stores. Query only existing stores.
    stores = [("docker", None)]
    if (home / ".local/share/containers/storage").is_dir():
        stores.append(("podman", os.environ.get("SUDO_UID")))
    if os.getuid() == 0 and Path("/var/lib/containers/storage").is_dir():
        stores.append(("podman", None))
    for tool, user in stores:
        if not shutil.which(tool):
            if tool == "podman" or any(Path("/var/lib/docker/containers").glob("*")):
                complete = False
            continue
        states = ("exited", "created", "paused", "dead" if tool == "docker" else "stopped")
        filters = [word for state in states for word in ("--filter", "status=" + state)]
        argv = ["sudo", "-n", "-H", "-u", "#" + user, "--", tool] if user else [tool]
        try:
            done = subprocess.run(
                [*argv, "ps", "-a", *filters, "--format", "{{.Names}} ({{.Image}})"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                cwd="/",
            )
            found += [line for line in done.stdout.splitlines() if line]
            used = tool == "podman" or any(Path("/var/lib/docker/containers").glob("*"))
            complete = complete and (done.returncode == 0 or not used)
        except (OSError, subprocess.SubprocessError):
            complete = False
    return found[:50], complete


def main(verb, *args):
    import pwd  # The PC reads this file too, and Windows has no such module.

    owner = pwd.getpwuid(int(os.environ.get("SUDO_UID", os.getuid())))
    home = Path(owner.pw_dir)
    if verb == "stopped":
        return stopped(home)
    if verb == "list":
        roots = {
            home: (HOME | set(json.loads(args[1]) if args[1:] else ()), 0),
            Path("/etc"): (ETC, 0),
            Path("/tmp"): ((), 20 * 10**6),
        }
        roots.update({Path(name): ((), 0) for name in OTHERS})
        paths, complete = changed(roots, began(home, args[0]), time.monotonic() + 25)
        paths = [
            path
            for path in paths
            if not of_the_enrollment(path, home)
            and (str(path) not in INSTALLED or digest(path) != INSTALLED[str(path)])
        ]
        chosen = ranked(paths, home)[:MOST]
        containers, asked = stopped(home)
        own = json.loads(args[2]) if args[2:] else ()
        return dict(
            files={str(p): digest(p, own) for p in chosen},
            more=len(paths) - len(chosen),
            complete=complete and asked,
            home=str(home),
            stopped=containers,
        )
    if verb == "digests":
        own = json.loads(args[1]) if args[1:] else ()
        return {name: digest(Path(name), own) for name in json.loads(args[0])}
    if verb == "archive":
        names, first = json.loads(args[1]), args[2] == "first"
        target = home / ".cache/dot-bridge" / ("replace-" + args[0]) / "left.tar"
        if first:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
        size = sum(Path(name).lstat().st_size for name in names)
        if size + (0 if first else target.stat().st_size) > ARCHIVE:
            return None
        with os.fdopen(os.open(target, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as stream:
            with tarfile.open(fileobj=stream, mode="w" if first else "a") as tar:
                for name in names:
                    tar.add(name, recursive=False)
        for path in (target, target.parent):
            os.chown(path, owner.pw_uid, owner.pw_gid)
        return str(target)
    raise ValueError("Unknown step.")


if __name__ == "__main__":
    print(json.dumps(main(*sys.argv[1:])))
