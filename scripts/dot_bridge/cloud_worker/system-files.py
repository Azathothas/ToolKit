"""Record persistent system writes during a root bake and inspect them at admission."""

import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

RECORD = Path("/var/lib/dot-bridge-cloud-worker/system-files.json")
# Kernel interfaces, external mounts and transient package-manager data.
# Userland files have their own inventory, including custom skill and instruction paths.
EXCLUDE = set(
    map(
        Path,
        (
            "/dev",
            "/proc",
            "/sys",
            "/run",
            "/tmp",
            "/mnt",
            "/media",
            "/home",
            "/var/tmp",
            "/var/cache",
            "/var/log",
            "/var/lib/apt/lists",
        ),
    )
)


def snapshot(home):
    files = {}

    def walk_error(exc):
        if not isinstance(exc, FileNotFoundError):
            raise exc

    for base, dirs, names in os.walk("/", onerror=walk_error):
        base = Path(base)
        dirs[:] = [d for d in dirs if base / d not in EXCLUDE and base / d != home]
        for name in dirs + names:
            path = base / name
            try:
                s = path.lstat()
            except FileNotFoundError:
                continue
            attrs = [s.st_mode, s.st_uid, s.st_gid]
            if stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode):
                attrs += [s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]
            elif not stat.S_ISDIR(s.st_mode):
                continue
            files[str(path)] = attrs
    return files


def trusted(path):
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise ValueError("Unsafe privileged inventory path")


def recorded():
    trusted(RECORD)
    if not stat.S_ISREG(RECORD.lstat().st_mode):
        raise ValueError("Invalid system inventory record")
    return json.loads(RECORD.read_bytes())


def finish(before, home):
    now = snapshot(home)
    paths = set(recorded()) if RECORD.exists() else set()
    previous = json.loads(before.read_bytes())
    paths.update(name for name, attrs in now.items() if previous.get(name) != attrs)
    # link_tools keeps links from an earlier bake. Include their lexical names even
    # on the first migration to a recorded inventory.
    for alias in Path("/usr/local/bin").glob("*"):
        if alias.is_symlink() and Path(os.readlink(alias)).parent == home / ".local/bin":
            paths.add(str(alias))
    paths.intersection_update(now)
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    trusted(RECORD.parent)
    with tempfile.NamedTemporaryFile(dir=RECORD.parent, mode="w", delete=False) as output:
        json.dump(sorted(paths), output)
        os.fchmod(output.fileno(), 0o644)
    os.replace(output.name, RECORD)


def describe(path):
    info = path.lstat()
    link = os.readlink(path) if path.is_symlink() else None
    target = path.resolve()
    digest = None
    try:
        target_mode = target.stat().st_mode
    except FileNotFoundError:
        if link is None:
            raise
        target_mode = 0
    if stat.S_ISREG(target_mode):
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return [str(target), digest, str(path), link, info.st_mode, info.st_uid, info.st_gid]


def inspect(protected):
    paths = set(recorded()) | {str(RECORD)}
    if protected:
        requested = set(json.load(sys.stdin))
        if not requested <= paths:
            raise ValueError("Unrecorded privileged path")
        paths = requested
    files, denied = {}, []
    for name in sorted(paths):
        path = Path(name)
        if protected:
            # Never follow an agent-controlled path with elevated permissions.
            trusted(path)
        try:
            files[name] = describe(path)
        except PermissionError:
            if protected:
                raise
            denied.append(name)
    print(json.dumps([files, denied]))


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "before":
        os.umask(0o077)
        Path(sys.argv[2]).write_text(json.dumps(snapshot(Path(sys.argv[3]))))
    elif mode == "after":
        finish(Path(sys.argv[2]), Path(sys.argv[3]))
    elif mode in ("inspect", "protected"):
        inspect(mode == "protected")
    else:
        sys.exit("unknown inventory operation")
