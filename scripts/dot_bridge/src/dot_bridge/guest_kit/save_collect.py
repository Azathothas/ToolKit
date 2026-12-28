# SPDX-License-Identifier: 0BSD
"""Collection on the lease. This module also runs as a standalone program."""

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zlib

FILE_LIMIT = 128 * 1024 * 1024
TOTAL_LIMIT = 256 * 1024 * 1024
BLOCK = 512 * 1024
# The bridge and the platform keep these. Some hold the keys of this machine, and none has a use on another one.
PLATFORM = (".dtn", ".dtn-tailbridge", ".local/state/browser")
# The installation of a machine puts files only here. Elsewhere every file counts as the user's, whatever its age.
BROUGHT = (
    *(".local/opt", ".local/bin", ".local/share", ".cargo", ".rustup", ".npm", ".agents", ".pki"),
    *(".config", ".docker", ".gitconfig", ".bashrc", ".profile", ".bash_logout"),
)
# Package caches. The other folders that a tool makes again from saved files: remade().
AGAIN = "can be made again"
CACHES = (".cache", ".npm/_cacache", ".npm/_logs", ".npm/_npx", "go/pkg", ".cargo/registry", ".cargo/git")
PYTHON_PROJECT = ("requirements*.txt", "requirements*.in", "pyproject.toml", "uv.lock", "Pipfile", "Pipfile.lock")
# What the walk says about parts of a folder that is left out as a whole. Any other word means that it could not look.
INSIDE = ("credential", "user configuration", "platform state", "Git metadata", "declared output", "dependency cache")
# Beside the home and /workspace: where a user with sudo puts data. /etc, /usr and the packages of the system are not here.
PLACES = ("/srv", "/opt", "/mnt", "/media", "/root", "/home", "/usr/local", "/var/www", "/var/tmp", "/tmp")
# What is new in a folder named tmp and belongs to the login user is saved, after everything else.
PLACES += ("/var/lib/postgresql", "/var/lib/mysql", "/var/lib/redis", "/var/lib/mongodb")
SYSTEM = (
    "bin boot dev etc home lib lib32 lib64 libx32 lost+found media mnt opt proc root run sbin snap srv sys tmp usr var"
)
OUTSIDE = "outside the saved folders"
SETUP = re.compile(
    r"/usr/local/(share/ca-certificates/compute-proxy\.crt|(lib|s?bin)/dot-bridge[^/]*)|/opt/dot-bridge-cloud-worker/.*"
    r"|/root/\.ssh/authorized_keys"
)
TEMPORARY = re.compile(
    r"\.?dot-bridge-.*|\.dtn-.*|codex-(browser-use|bwrap-.*|daemon-\d+|environment-executor\.log)|caas-.*\.log|\.dotnet"
    r"|sites-preview-relay.*|hsperfdata_.*|org\.chromium\..*|systemd-private-.*|snap-private-tmp|node-compile-cache"
    r"|\.(X\d+|X11|ICE|XIM|font)-.*|(ssh|tmux|pytest-of)-.*|(go-build|v8-compile-cache)\d*|uv-\w{16}\.lock|\.tmp\w{6}"
)
LEFT = "files of the platform, links, sockets and locks"
DOCKER = "/var/run/docker.sock"
CONTAINERS = ".local/share/containers/storage"
ROOT_KEYS = ("sudo", "-n", "cat", "/root/.ssh/authorized_keys")
CARGO_LOCKS = (".cargo/.package-cache", ".cargo/.package-cache-mutate", ".cargo/.global-cache")
JOBS = ".local/state/dot-bridge/jobs"
SETTING = re.compile(
    r"user\.(name|email)|init\.defaultbranch|fetch\.prune|pull\.(rebase|ff)|push\.(default|autosetupremote)"
    r"|branch\..+\.(remote|merge|rebase)|remote\..+\.(url|pushurl|fetch|tagopt)",
    re.I | re.S,
)


def safe_setting(key, value):
    """A Git setting that runs nothing and holds no password. The others are named, not saved."""
    if not SETTING.fullmatch(key):
        return False
    if not key.lower().endswith((".url", ".pushurl", ".remote")):
        return True
    scheme, found, rest = value.partition("://")
    if value.startswith("-") or "::" in value or re.search(r"[\x00-\x1f]", value):
        return False
    if not found:
        return ":" not in value.rpartition("@")[0]  # user@host:path, or a folder
    login = rest.split("/", 1)[0].rpartition("@")[0]
    if scheme.lower() in ("http", "https"):
        return not login and "?" not in rest  # A token can stand in place of the name.
    return scheme.lower() in ("ssh", "git", "file") and ":" not in login


def signature(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def parent_directory(path):
    """Keep lookup under real directories even if a directory is replaced during the read."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open("/", flags)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def below(path, root, names):
    """The first of these folders of `root` that is `path` or holds it."""
    path = str(path)
    for name in names:
        top = str(root / name)
        if path == top or path.startswith(top + "/"):
            return Path(top)
    return None


def remade(path, home):
    """AGAIN for a folder that a tool makes again from files that are saved. The file that says how has to be beside
    it. A general name, or a folder that nothing describes, can hold the only copy of something."""
    if not path.is_dir() or path.is_symlink():
        return None
    if (
        path.name in ("__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache")
        or (path.name == "node_modules" and (path.parent / "package.json").is_file())
        or (
            path.name in (".venv", "venv")
            and (path / "pyvenv.cfg").is_file()
            and any(True for name in PYTHON_PROJECT for _ in path.parent.glob(name))
        )
        or (path.name == "target" and (path.parent / "Cargo.toml").is_file())
        or any(path == home / name for name in CACHES)
    ):
        return AGAIN
    return None


def inside_remade(path, roots, home, seen={}):  # noqa: B006 - a memory of this one program
    """If the folder itself or one that holds it, up to its root, is made again by a tool."""
    key = path, tuple(roots)  # A repository inside node_modules is asked for itself: its own root ends the search.
    if key not in seen:
        seen[key] = bool(remade(path, home)) or (
            path not in roots and path != path.parent and inside_remade(path.parent, roots, home)
        )
    return seen[key]


def searched(path, roots, home):
    """If the walk looks into this folder only for repositories: a tool makes it again, or it lies in such a folder.

    The one rule for every search of a machine. A program that runs without this module takes search_source()."""
    return inside_remade(path, roots, home)


def own_work(found):
    """If a repository has something that no remote has: `found` is its row of the walk."""
    return any(found.get(key) for key in ("problem", "uncommitted", "unpushed", "stashes"))


def search_source():
    """The text of `searched` and `own_work` with all that they need, to stand before a program for a machine."""
    import ast

    text = Path(__file__).read_text(encoding="utf-8")
    names = {"AGAIN", "CACHES", "PYTHON_PROJECT", "remade", "inside_remade", "searched", "own_work"}
    parts = ["from pathlib import Path"]
    for node in ast.parse(text).body:
        if getattr(node, "name", None) in names or (isinstance(node, ast.Assign) and node.targets[0].id in names):
            parts.append(ast.get_source_segment(text, node))
    return "\n".join(parts) + "\n"


def machine_start(scan):
    """When the lease began, in ns by the machine's own clock: the oldest file that its first start left.

    A later one, for example of a new key, would make work of the user look older than the lease. 0: not known."""
    if not scan["since"]:
        return 0
    marks = []
    leases = scan["home"] / ".local/state/dot-bridge-cloud-worker/leases"
    hosts = list(leases.glob("*/host")) or [Path("/etc/ssh/ssh_host_ed25519_key")]
    for path in [*hosts, *leases.glob("*/authorized_keys"), scan["work"] / ".dot-bridge-lease"]:
        try:
            marks.append(path.lstat().st_mtime_ns)
        except OSError:
            pass
    return min(marks, default=0)


def user_keys(folder):
    """What the user put into ~/.ssh of a guest. Its start gives the same login keys to root and to this account, and an
    empty file holds nothing."""
    given = subprocess.run(ROOT_KEYS, stdin=subprocess.DEVNULL, capture_output=True).stdout.splitlines()
    found = []
    for item in sorted(folder.iterdir()):
        info = item.lstat()
        if stat.S_ISREG(info.st_mode):
            if not info.st_size:
                continue
            if item.name == "authorized_keys":
                lines = [line for line in item.read_bytes().splitlines() if line.strip()]
                if all(line in given for line in lines):
                    continue
        found.append((item, info))
    return found


def beside_roots(scan):
    """(places that are only named, folders for temporary files, which are saved)."""
    places = json.loads(sys.argv[6]) if len(sys.argv) > 6 else [] if len(sys.argv) > 4 else None
    if places is None:
        known = {*SYSTEM.split(), scan["work"].name}
        places = [*PLACES, *(str(top) for top in Path("/").iterdir() if top.is_dir() and top.name not in known)]
    places = [Path(place) for place in places if os.path.isdir(place) and not os.path.islink(place)]
    return [p for p in places if p.name != "tmp"], [p for p in places if p.name == "tmp"]


def stopped(home):
    """How many containers wait. Their files end with the machine, and only their user knows if that matters."""
    rows = []
    for tool, there in (("docker", os.path.exists(DOCKER)), ("podman", (home / CONTAINERS).is_dir())):
        if there and shutil.which(tool):
            argv = [tool, "ps", "-aq", "--filter", "status=exited", "--filter", "status=created"]
            try:
                done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if count := len(done.stdout.split()) if done.returncode == 0 else 0:
                rows.append(dict(path=f"{count} stopped {tool} containers", reason="never saved", partial=False))
    return rows


def outside(scan, places, start, until):
    """Rows for files that a user made beside the saved folders since the start of the lease. They are never saved."""
    sudo = shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
    root = ["sudo", "-n"] if sudo else []
    since = f"@{start // 10**9}.{start % 10**9:09d}"
    rows, last = {}, min(until, time.monotonic() + 30)
    for place in map(str, places):
        pruned = [part for top in scan["roots"] for part in ("-path", str(top), "-prune", "-o")]
        argv = [*root, "find", place, *pruned, "!", "-type", "d", "-newerct", since, "-printf", "%s %p\\0"]
        try:
            left = max(1, last - time.monotonic())
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=left)
        except (OSError, subprocess.TimeoutExpired):
            rows[place, "could not be read"] = [True, 0, 0]
            continue
        if done.returncode and root:  # Without sudo the user has nothing in a folder that he cannot read.
            rows[place, "could not be read"] = [True, 0, 0]
        for entry in filter(None, done.stdout.split(b"\0")):
            size, _, name = os.fsdecode(entry).partition(" ")
            first = name[len(place) :].lstrip("/").split("/")[0]
            if SETUP.fullmatch(name):
                key, partial = (place, "platform state"), False
            else:
                key, partial = (place + "/" + first, OUTSIDE), int(size) > 0
            row = rows.setdefault(key, [False, 0, 0])
            row[:] = row[0] or partial, row[1] + 1, row[2] + int(size)
    return [
        dict(path=path, reason=reason, partial=partial, files=files, bytes=size)
        for (path, reason), (partial, files, size) in rows.items()
    ]


def sort_out(scan, until):
    """Take out what is no work of the user: the platform's own state, caches, and what came with the machine.

    A file came with the machine if it is in a folder of BROUGHT and its ctime is not after the start of the lease.
    Writing, replacing, renaming and chmod all set the ctime to the present, and no program can set it back."""
    home, observed, entries = scan["home"], scan["observations"], scan["directory_entries"]
    start = machine_start(scan)
    brought, rows, noted = {}, [], set()
    places, temporary = beside_roots(scan)
    for place in temporary:
        scan["walk"](place, TEMPORARY.fullmatch)
    while scan["queue"]:
        scan["check"](*scan["queue"].pop())
    scan["temporary"] = temporary
    others = {}

    def temp(path):
        return next((place for place in temporary if path == place or place in path.parents), None)

    def leave(path, reason, info=None):
        """Something in a folder for temporary files that is not saved. The work of another account is named."""
        place = temp(path)
        foreign = reason == OUTSIDE
        top = place / path.relative_to(place).parts[0] if foreign else place
        row = others.setdefault((top, reason), [False, 0, 0])
        size = info.st_size if info else 0
        row[:] = row[0] or foreign and size > 0, row[1] + 1, row[2] + size

    def new(path):
        """If anything of it is newer than the lease."""
        try:
            if path.lstat().st_ctime_ns > start:
                return True
            for folder, _, names in os.walk(path):
                if any(os.lstat(os.path.join(folder, name)).st_ctime_ns > start for name in names):
                    return True
        except OSError:
            return True
        return False

    def note(top, path, info):
        if path in noted:
            return
        noted.add(path)
        count = brought.setdefault(top, [0, 0])
        count[0] += 1
        count[1] += info.st_size

    desktop = scan["shm"] / "codex-orbit-desktop"

    def platform(path):
        return below(path, home, PLATFORM) or (desktop.is_dir() and below(path, scan["shm"], (desktop.name,)))

    def cache(path):
        return below(path, home, CACHES)

    counting = time.monotonic() + 10

    def total(folder):
        """The sum of a folder that is not saved, or nothing if counting takes too long."""
        files = size = 0
        for name, _, names in os.walk(folder):
            if time.monotonic() > counting:
                return {}
            for item in names:
                try:
                    size += os.lstat(os.path.join(name, item)).st_size
                    files += 1
                except OSError:
                    pass
        return dict(files=files, bytes=size)

    def changed(path, top):
        """(files, bytes) that changed below a folder since the start, or None if that cannot be told."""
        seen, files, size, looked, stack = [], 0, 0, {}, [Path(path)]
        device, caches = home.stat().st_dev, not cache(path)  # A repository in a cache is asked for itself.
        try:
            while stack:
                item = stack.pop()
                if time.monotonic() > until:
                    return None
                if caches and item != Path(path) and (cache(item) or below(item, home, CARGO_LOCKS)):
                    continue
                info = item.lstat()
                if info.st_dev != device:
                    return None
                looked[str(item)] = info
                if stat.S_ISDIR(info.st_mode):
                    names = sorted(os.listdir(item))
                    seen.append((str(item), names))
                    stack += [item / name for name in names]
                elif info.st_ctime_ns > start:
                    files, size = files + 1, size + info.st_size
        except OSError:
            return None
        if not files:
            for name, info in looked.items():
                observed.setdefault(name, signature(info))
                if not stat.S_ISDIR(info.st_mode):
                    note(top, name, info)
            for name, names in seen:
                entries.setdefault(name, names)
        return files, size

    loose = []
    for path in scan["loose"]:
        if platform(path) or cache(path) or below(path, home, CARGO_LOCKS):
            continue
        if temp(path):
            try:
                info = path.lstat()
            except OSError:
                continue  # It was temporary.
            if info.st_ctime_ns <= start:
                continue
            if not stat.S_ISREG(info.st_mode) or (not info.st_size and path.suffix in (".lock", ".lck", ".pid")):
                leave(path, LEFT, info)
            elif info.st_uid != os.getuid():
                leave(path, OUTSIDE, info)
            else:
                loose.append(path)
            continue
        if start and (top := below(path, home, BROUGHT)):
            try:
                info = path.lstat()
                if info.st_ctime_ns <= start:
                    observed[str(path)] = signature(info)
                    note(top, str(path), info)
                    continue
            except OSError:
                pass
        loose.append(path)
    whole = {}  # folders of the platform that the walk met
    for path in [*scan["loose"], *(row["path"] for row in scan["skipped"])]:
        if top := platform(path):
            whole[top] = "platform state"
    folders = []
    for row in scan["skipped"]:
        path = Path(row["path"])
        if platform(path):
            continue
        if temp(path):
            if not new(path) or row["reason"] == "Git metadata" or "empty directory" in row["reason"]:
                continue
            if row["reason"] == "home or platform exclusion":
                leave(path, LEFT)
                continue
        if inside_remade(path.parent, scan["roots"], home) and (
            row["reason"] in (*INSIDE, AGAIN) or "empty directory" in row["reason"]
        ):
            continue  # The outer folder is named.
        if path.parent == scan["shm"] and row["reason"] == "home or platform exclusion":
            # The walk leaves out all that begins like the lock files of podman.
            if not re.fullmatch(r"libpod_(rootless_)?lock(_\d+)?", path.name):
                if path.is_dir():
                    row["partial"] = True
                else:
                    loose.append(path)
                    continue
        if path == home / ".ssh" and row["reason"] == "credential":
            try:
                keys = user_keys(path)
                observed.update((str(item), signature(item.lstat())) for item in path.iterdir())
                entries[str(path)] = sorted(os.listdir(path))
                for item, info in keys:
                    rows.append(dict(path=str(item), reason="credential", partial=True, files=1, bytes=info.st_size))
                if keys:
                    continue
                row.update(reason="platform state", partial=False)
            except OSError:
                pass
        if row["reason"] == "empty directory inside repository":
            folders.append(path)
            continue
        if path.parent == home / JOBS and row["reason"] == "credential":
            # The name of a job says nothing about its files.
            for folder, names, files in os.walk(path):
                observed[folder] = signature(os.lstat(folder))
                entries[folder] = sorted(names + files)
                loose += [Path(folder) / name for name in files]
            continue
        if start and not cache(path) and (top := below(path, home, BROUGHT)):
            if found := changed(path, top):
                if not found[0]:
                    continue
                row.update(files=found[0], bytes=found[1])
                if not found[1]:
                    row["partial"] = False  # Only empty files are new.
        if row["reason"] == AGAIN:
            row.update(total(path), partial=False)
        rows.append(row)
    repos, hidden = [], []
    for found in scan["lost"]:
        path = Path(found["path"])
        if platform(path):
            continue
        if temp(path) or searched(path, scan["roots"], home):
            # In a folder that is left out: one that has nothing of its own can be made again as well.
            if temp(path) and not new(path):
                continue
            if not own_work(found):
                if temp(path):
                    rows.append(dict(path=str(path), reason=AGAIN, partial=False, **total(path)))
                continue
            hidden.append(str(path))
        if start and (top := below(path, home, BROUGHT)) and (new := changed(path, top)) and not new[0]:
            continue
        repos.append(found)
    for path in scan["empty_dirs"]:
        if platform(path) or cache(path) or temp(path):
            continue
        try:
            if start and below(path, home, BROUGHT) and path.lstat().st_ctime_ns <= start:
                continue
        except OSError:
            pass
        folders.append(path)
    # The platform writes there all the time. That is no change of the user's work.
    for table in (observed, entries):
        for name in list(table):
            if any(name == repo or name.startswith(repo + "/") for repo in hidden):
                continue
            if platform(name) or cache(name) or temp(Path(name)) or searched(Path(name), scan["roots"], home):
                del table[name]
    rows += [dict(path=str(top), reason=reason, partial=False) for top, reason in whole.items()]
    rows += [
        dict(path=str(top), reason="came with the machine", partial=False, files=files, bytes=size)
        for top, (files, size) in brought.items()
    ]
    rows += outside(scan, places, start, until) + stopped(home)
    rows += [
        dict(path=str(path), reason=reason, partial=partial, files=files, bytes=size)
        for (path, reason), (partial, files, size) in others.items()
    ]
    scan["loose"][:], scan["skipped"][:], scan["lost"], scan["empty_dirs"][:] = loose, rows, repos, folders


class Collection:
    def __init__(self, directory, scan, until):
        self.directory = directory
        self.scan = scan
        self.until = until
        self.total = 0
        self.known = {}
        self.sizes = set()
        self.untracked, self.ignored, self.looked = [], [], set()
        self.hardlinks = {}
        self.manifest = dict(
            version=1, roots=list(map(str, scan["roots"])), repositories=[], files=[], skipped=scan["skipped"]
        )
        self.manifest["temporary"] = list(map(str, scan["temporary"]))

    def remaining(self):
        seconds = self.until - time.monotonic()
        if seconds <= 0:
            raise ValueError("time limit")
        return seconds

    def artifact(self, value):
        size = len(value)
        if size > FILE_LIMIT:
            raise ValueError("one-file size limit")
        whole = hashlib.sha256(value).hexdigest()
        if whole in self.known:  # A second copy costs nothing.
            return dict(self.known[whole])
        if self.total + size > TOTAL_LIMIT:
            raise ValueError("total size limit")
        self.total += size
        blocks = []
        for offset in range(0, size, BLOCK):
            block = value[offset : offset + BLOCK]
            digest = hashlib.sha256(block).hexdigest()
            path = self.directory / digest
            if not path.exists():
                path.write_bytes(block)
            blocks.append(digest)
        self.sizes.add(size)
        self.known[whole] = dict(bytes=size, sha256=whole, blocks=blocks)
        return dict(self.known[whole])

    def omit(self, path, reason, partial=False, size=None):
        self.scan["skip"](path, reason, partial)
        if size is not None:
            self.scan["skipped"][-1].update(files=1, bytes=size)

    def order(self, path):
        """What a size limit drops last: the work folder and repositories, then the home, then what Git ignores
        (2, set where it is found), then tools, then temporary files."""
        if any(path.is_relative_to(top) for top in (self.scan["shm"], *self.scan["temporary"])):
            return 4
        if path.is_relative_to(self.scan["work"]):
            return 0
        return 3 if below(path, self.scan["home"], BROUGHT) else 1

    def location(self, path):
        for root, label in zip((self.scan["work"], self.scan["home"], self.scan["shm"]), ("workspace", "home", "shm")):
            if path.is_relative_to(root):
                return str(Path(label) / path.relative_to(root))
        return str(Path("external") / path.relative_to("/"))

    def link(self, path, parent, before):
        target = os.readlink(path.name, dir_fd=parent)
        resolved = (path.parent / target).resolve()
        if os.path.isabs(target) or not any(
            path.is_relative_to(root) and resolved.is_relative_to(root) for root in self.scan["roots"]
        ):
            self.omit(path, "symbolic link outside saved tree")
            return
        if signature(before) != signature(path.lstat()):
            raise ValueError("changed during read")
        self.scan["observations"][str(path)] = signature(before)
        self.manifest["files"].append(
            dict(path=self.location(path), mode=0o777, type="symlink", **self.artifact(os.fsencode(target)))
        )

    def exclusion(self, path):
        if any(path == output or output in path.parents for output in self.scan["declared"]):
            return "declared output"
        jobs = self.scan["home"] / JOBS
        if path != jobs and path.is_relative_to(jobs):
            return self.scan["path_exclusion"](Path(*path.relative_to(jobs).parts[1:]))
        for root in (*self.scan["roots"], *self.scan["temporary"]):
            if path.is_relative_to(root):
                return self.scan["path_exclusion"](path.relative_to(root))
        return self.scan["path_exclusion"](path)

    def file(self, path, *, replace_tracked=False):
        size = None
        try:
            reason = self.exclusion(path)
            if reason:
                self.omit(path, reason)
                return
            self.remaining()
            with parent_directory(path) as parent:
                before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISLNK(before.st_mode):
                    self.link(path, parent, before)
                    return
                if not stat.S_ISREG(before.st_mode):
                    self.omit(path, "special file")
                    if stat.S_ISSOCK(before.st_mode) or stat.S_ISFIFO(before.st_mode):
                        self.scan["skipped"][-1]["partial"] = False  # It has no content.
                    return
                size = before.st_size
                if size > FILE_LIMIT:
                    raise ValueError("one-file size limit")
                if self.total + size > TOTAL_LIMIT and size not in self.sizes:
                    raise ValueError("total size limit")
                with os.fdopen(
                    os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent), "rb"
                ) as source:
                    if signature(before) != signature(os.fstat(source.fileno())):
                        raise ValueError("changed during read")
                    value = source.read(before.st_size + 1)
                    if len(value) != before.st_size or signature(before) != signature(path.lstat()):
                        raise ValueError("changed during read")
            self.scan["observations"][str(path)] = signature(before)
            if before.st_blocks * 512 < before.st_size:
                self.omit(path, "sparse file restored densely", True)
            row = dict(path=self.location(path), mode=before.st_mode & 0o777, **self.artifact(value))
            if replace_tracked:
                row["replace_tracked"] = self.location(replace_tracked)
            self.manifest["files"].append(row)
            if before.st_nlink > 1:
                self.hardlinks.setdefault((before.st_dev, before.st_ino), []).append((path, before, row))
        except (OSError, ValueError, RuntimeError) as exc:
            self.omit(path, str(exc), True, size)

    def git(self, repo, *args, env=None, output=None, data=None, optional=False):
        settings = [
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "pack.threads=1",
            "-c",
            "gc.auto=0",
        ]
        proc = subprocess.run(
            ["git", *settings, "-C", repo, *args],
            input=data or b"",
            stdout=output or subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=self.remaining(),
        )
        if optional and proc.returncode == 1:
            return b""
        if proc.returncode:
            raise ValueError("git " + args[0] + " failed")
        return proc.stdout

    def history(self, repo, scratch, row):
        def git(*args, **kw):
            return self.git(repo, *args, **kw)

        fmt = git("rev-parse", "--show-object-format").decode().strip()
        shadow = scratch / "history"
        self.git(scratch, "init", "--bare", "--template=", "--object-format=" + fmt, str(shadow))
        objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects")[:-1]
        # Use an environment variable so object directories with a newline also work.
        env = dict(os.environ, GIT_OBJECT_DIRECTORY=os.fsdecode(objects))

        def isolated(*args, **kw):
            return self.git(shadow, *args, env=env, **kw)

        shallow = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-path", "shallow")[:-1]))
        row["shallow"] = shallow.read_text().splitlines() if shallow.exists() else []
        if row["shallow"]:
            (shadow / "shallow").write_text("\n".join(row["shallow"]) + "\n")
        row["format"] = fmt
        row["head"] = git("rev-parse", "-q", "--verify", "HEAD", optional=True).decode().strip()
        row["branch"] = os.fsdecode(git("symbolic-ref", "-q", "HEAD", optional=True)).rstrip("\n")
        refs = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags", "refs/remotes")
        row["refs"] = dict(os.fsdecode(line).split(" ") for line in refs.splitlines())
        row["stashes"] = (
            git("reflog", "show", "--format=%H", "refs/stash").decode().splitlines()
            if git("for-each-ref", "refs/stash")
            else []
        )
        row["stash_messages"] = (
            [os.fsdecode(msg) for msg in git("reflog", "show", "--format=%gs", "refs/stash").split(b"\n")[:-1]]
            if row["stashes"]
            else []
        )
        extra = (
            git("rev-list", "--reflog", "--not", "--all", *row["stashes"], *([row["head"]] if row["head"] else []))
            .decode()
            .splitlines()
        )
        row["refs"].update({"refs/rescue/" + oid: oid for oid in extra})
        for ref, oid in list(row["refs"].items()):
            if ref.startswith("refs/tags/") and isolated("cat-file", "-t", oid + "^{}").strip() != b"commit":
                self.omit(str(repo) + " " + ref, "tag has no commit tree to inspect", True)
                del row["refs"][ref]
        tips = sorted(set(filter(None, [*row["refs"].values(), row["head"], *row["stashes"]])))
        row["bundles"] = []
        if not tips:
            return
        excluded = set()
        pointers = set()
        for tree in sorted(set(isolated("log", "--format=%T", *tips).splitlines())):
            matches = isolated(
                "grep",
                "-I",
                "-l",
                "-z",
                "--threads=1",
                "-e",
                r"^version https://git-lfs\.github\.com/spec/v1$",
                tree,
                optional=True,
            )
            for match in filter(None, matches.split(b"\0")):
                pointers.add(os.fsdecode(match.split(b":", 1)[1]))
            for entry in isolated("ls-tree", "-rzl", tree).split(b"\0"):
                if not entry:
                    continue
                header, raw = entry.split(b"\t", 1)
                name = os.fsdecode(raw)
                size = header.split()[-1]
                reason = self.scan["path_exclusion"](Path(name))
                if size.isdigit() and int(size) > FILE_LIMIT:
                    reason = "one-file size limit"
                if reason and name not in excluded:
                    self.omit(repo / name, reason + " in Git history", True)
                    excluded.add(name)
        for pointer in sorted(pointers):
            self.omit(repo / pointer, "LFS payload outside Git history", True)
        if excluded:
            raise ValueError("repository history contains excluded paths")
        # The base bundle makes the local-only bundle independently recoverable offline.
        local = git("rev-list", "--boundary", *tips, "--not", "--remotes").decode().splitlines()
        base = {line[1:] for line in local if line.startswith("-")}
        for tip in tips:
            if git("for-each-ref", "--count=1", "--contains", tip, "refs/remotes"):
                base.add(tip)
        if base:
            available = set(git("rev-list", *sorted(base)).splitlines())
            for entry in git("for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes").splitlines():
                ref, oid = entry.split(b" ")
                if oid in available:
                    row["refs"][os.fsdecode(ref)] = oid.decode()
        for kind, ids in (("base", sorted(base)), ("local", tips)):
            refs = []
            for oid in ids:
                name = f"refs/rescue/{kind}/{oid}"
                isolated("update-ref", name, oid)
                refs.append(name)
            if not refs or kind == "local" and set(tips) <= base:
                continue
            bundle = scratch / (kind + ".bundle")
            isolated(
                "bundle", "create", str(bundle), *refs, *(["--not", *sorted(base)] if kind == "local" and base else [])
            )
            if bundle.stat().st_size > FILE_LIMIT:
                raise ValueError("bundle size limit")
            row["bundles"].append(dict(kind=kind, **self.artifact(bundle.read_bytes())))

    def metadata(self, repo, row):
        common = Path(os.fsdecode(self.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")[:-1]))
        private = Path(os.fsdecode(self.git(repo, "rev-parse", "--absolute-git-dir")[:-1]))
        observed = self.scan["observations"]
        for root in {private, common}:
            for name in ("HEAD", "index", "packed-refs", "shallow", "config", "refs", "logs", "reftable"):
                path = root / name
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    observed.setdefault(str(path), None)
                    continue
                observed.setdefault(str(path), signature(info))
                if stat.S_ISDIR(info.st_mode):
                    directories = self.scan["directory_entries"]
                    directories.setdefault(str(path), os.listdir(path))
                    for child in path.rglob("*"):
                        child_info = child.lstat()
                        observed.setdefault(str(child), signature(child_info))
                        if stat.S_ISDIR(child_info.st_mode):
                            directories.setdefault(str(child), os.listdir(child))
        if private != common:
            self.omit(repo / ".git", "linked worktree restored independently", True)
        elif (repo / ".git").is_file() and self.git(repo, "rev-parse", "--show-superproject-working-tree").strip():
            self.omit(repo / ".git", "submodule restored independently", True)
        defaults = {
            "core.repositoryformatversion",
            "core.filemode",
            "core.bare",
            "core.logallrefupdates",
            "extensions.objectformat",
        }
        row["settings"], others = [], False
        for entry in filter(None, self.git(repo, "config", "--local", "--list", "-z").split(b"\0")):
            key, _, value = os.fsdecode(entry).partition("\n")
            if safe_setting(key, value):
                row["settings"].append([key, value])
            elif key not in defaults:
                others = True
        if others:
            # Config may contain credentials. Never include such a value in the inventory.
            self.omit(common / "config", "local Git settings", True)
        for hook in (common / "hooks").glob("*"):
            if not hook.name.endswith(".sample"):
                self.omit(hook, "Git hook", True)
        for name in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "BISECT_START",
            "rebase-merge",
            "rebase-apply",
            "sequencer",
        ):
            if (private / name).exists():
                self.omit(private / name, "unfinished Git operation", True)
        for ref in self.git(repo, "for-each-ref", "--format=%(refname)").splitlines():
            if ref != b"refs/stash" and not ref.startswith((b"refs/heads/", b"refs/tags/", b"refs/remotes/")):
                self.omit(str(repo) + " " + os.fsdecode(ref), "uncollected Git ref", True)

    def inside_remade(self, path, repo):
        return inside_remade(path, (repo,), self.scan["home"])

    def ignore(self, path, repo):
        """What Git ignores can be the only copy of something: a data set, results, a local setting."""
        if self.inside_remade(path, repo):
            return  # The walk named it.
        stack = [path]
        while stack:
            item = stack.pop()
            self.remaining()
            if item in self.looked:
                continue  # Git names an untracked folder with only ignored files, and then each of them again.
            self.looked.add(item)
            try:
                if item.is_symlink() or not item.is_dir():
                    self.ignored.append(item)
                elif why := self.exclusion(item):
                    self.omit(item, why)
                elif not remade(item, self.scan["home"]):
                    names = os.listdir(item)
                    # Another repository below this one is collected by itself.
                    if ".git" not in names and not {"HEAD", "objects", "refs"} <= set(names):
                        stack += [item / name for name in names]
            except OSError as exc:
                self.omit(item, exc.strerror or "unreadable", True)

    def changes(self, repo, scratch, row):
        index = Path(os.fsdecode(self.git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index")[:-1]))
        env = dict(os.environ, GIT_INDEX_FILE=str(scratch / "index"), GIT_LITERAL_PATHSPECS="1")
        index_before = signature(index.stat()) if index.exists() else None
        if index_before:
            shutil.copyfile(index, env["GIT_INDEX_FILE"])

        def git(*args, **kw):
            return self.git(repo, *args, env=env, **kw)

        for name in git("ls-files", "-oz", "--exclude-standard").split(b"\0"):
            if name and not name.endswith(b"/") and not self.inside_remade((repo / os.fsdecode(name)).parent, repo):
                self.untracked.append(repo / os.fsdecode(name))
        for name in git("ls-files", "-oiz", "--directory", "--exclude-standard").split(b"\0"):
            if name:
                self.ignore(repo / os.fsdecode(name), repo)

        if git("ls-files", "--unmerged", "-z"):
            # Patches cannot represent a multi-stage index. Keep the user's current working bytes.
            for raw in filter(None, git("ls-files", "-z", "--deduplicate").split(b"\0")):
                path = repo / os.fsdecode(raw)
                if os.path.lexists(path) and not path.is_dir():
                    self.file(path, replace_tracked=repo)
                else:
                    self.omit(path, "unmerged worktree deletion or directory", True)
            raise ValueError("unmerged index")
        flags = git("ls-files", "-vz").split(b"\0")
        for entry in flags:
            if entry and (entry[:1] == b"S" or entry[:1].islower()) and os.path.lexists(repo / os.fsdecode(entry[2:])):
                git("update-index", "--no-assume-unchanged", "--", entry[2:])
                git("update-index", "--no-skip-worktree", "--", entry[2:])
        for kind, extra in (("staged", ["--cached"]), ("unstaged", [])):
            options = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=dirty", *extra]
            names = git(*options, "--name-only", "-z").split(b"\0")
            allowed = []
            before = {}
            for name in filter(None, map(os.fsdecode, names)):
                why = self.exclusion(repo / name)
                if why:
                    self.omit(repo / name, why)
                else:
                    path = repo / name
                    info = path.lstat() if os.path.lexists(path) else None
                    if kind == "unstaged" and info and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                        # Archive the working inode only after checking all of its aliases.
                        continue
                    if kind == "unstaged" and info and info.st_size > FILE_LIMIT:
                        self.omit(path, "one-file size limit", True)
                        continue
                    if kind == "staged":
                        size = git("ls-files", "--stage", "--", name)
                        if size and not size.startswith(b"160000 "):
                            size = int(git("cat-file", "-s", size.split()[1]))
                            if size > FILE_LIMIT:
                                self.omit(path, "one-file size limit", True)
                                # An unstaged patch on top of this index would have a missing base.
                                raise ValueError("staged file exceeds size limit")
                    before[path] = signature(info) if info else None
                    allowed.append(name)
            if allowed:
                patch = scratch / kind
                with patch.open("wb") as out:
                    git(*options, "--binary", "--full-index", "--", *allowed, output=out)
                if patch.stat().st_size > FILE_LIMIT:
                    raise ValueError("patch size limit")
                for path, original in before.items():
                    if original != (signature(path.lstat()) if os.path.lexists(path) else None):
                        self.omit(path, "changed during read", True)
                        raise ValueError("worktree changed while collecting patches")
                row[kind] = self.artifact(patch.read_bytes())
        tracked = git("ls-files", "-z", "--deduplicate")
        attrs = git(
            "check-attr", "--stdin", "-z", "text", "eol", "filter", "ident", "working-tree-encoding", data=tracked
        ).split(b"\0")
        raw = {name for name, value in zip(attrs[0::3], attrs[2::3]) if value not in (b"unset", b"unspecified")}
        for entry in filter(None, git("ls-files", "--eol", "-z").split(b"\0")):
            info, name = entry.split(b"\t", 1)
            if info.split()[1] in (b"w/crlf", b"w/mixed"):
                raw.add(name)
        row["modes"] = {}
        for name in filter(None, tracked.split(b"\0")):
            path = repo / os.fsdecode(name)
            if not self.exclusion(path) and os.path.lexists(path):
                tracked_info = path.lstat()
                self.scan["observations"].setdefault(str(path), signature(tracked_info))
                mode = tracked_info.st_mode
                if stat.S_ISREG(mode):
                    if name in raw or tracked_info.st_nlink > 1:
                        self.file(path, replace_tracked=repo)
                    else:
                        if tracked_info.st_blocks * 512 < tracked_info.st_size:
                            self.omit(path, "sparse file restored densely", True)
                        row["modes"][os.fsdecode(name)] = mode & 0o777
        if index_before != (signature(index.stat()) if index.exists() else None):
            raise ValueError("index changed during read")
        if row.get("head", "") != git("rev-parse", "-q", "--verify", "HEAD", optional=True).decode().strip():
            raise ValueError("HEAD changed during read")

    @staticmethod
    def problem(exc):
        return "time limit" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)

    def collect(self):
        for found in sorted(self.scan["lost"], key=lambda found: self.order(Path(found["path"]))):
            repo = Path(found["path"])
            try:
                if why := self.exclusion(repo):
                    self.omit(repo, why)
                    continue
                if found.get("problem"):
                    raise ValueError(found["problem"])
                row = dict(
                    path=self.location(repo),
                    bare=self.git(repo, "rev-parse", "--is-bare-repository").strip() == b"true",
                )
                self.metadata(repo, row)
                with tempfile.TemporaryDirectory(dir=self.directory) as temporary:
                    scratch = Path(temporary)
                    history = True
                    try:
                        self.history(repo, scratch, row)
                    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                        self.omit(repo, "Git history: " + self.problem(exc), True)
                        history = False
                    if not row["bare"]:
                        try:
                            self.changes(repo, scratch, row)
                        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                            self.omit(repo, "worktree: " + self.problem(exc), True)
                if history:
                    self.manifest["repositories"].append(row)
                else:
                    if not row["bare"]:
                        captured = {item["path"] for item in self.manifest["files"]}
                        for name in filter(None, self.git(repo, "ls-files", "-z", "--deduplicate").split(b"\0")):
                            path = repo / os.fsdecode(name)
                            if self.location(path) not in captured and os.path.lexists(path) and not path.is_dir():
                                self.file(path)
                    for kind in ("staged", "unstaged"):
                        if kind in row:
                            path = "patches/" + row["path"] + "/" + kind + ".patch"
                            self.manifest["files"].append(dict(path=path, mode=0o600, **row[kind]))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                self.omit(repo, self.problem(exc), True)
        self.manifest["directories"] = []
        for path in self.scan["empty_dirs"]:
            try:
                with parent_directory(path) as parent:
                    info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError("directory changed during collection")
                self.manifest["directories"].append(dict(path=self.location(path), mode=info.st_mode & 0o777))
            except (OSError, ValueError) as exc:
                self.omit(path, str(exc), True)
        waiting, taken = [], set()
        for found, least, most in ((self.untracked, 0, 0), (self.ignored, 2, 2), (self.scan["loose"], 0, 4)):
            for path in found:
                if path in taken:
                    continue
                taken.add(path)
                try:
                    size = path.lstat().st_size
                except OSError:
                    size = 0  # file() says what is wrong with it.
                rank = self.order(path)
                waiting.append((rank if rank >= 3 else min(max(rank, least), most), size, str(path)))
        # The small files first, so that one large one never costs a thousand others their place.
        for _, _, path in sorted(waiting):
            self.file(Path(path))
        withheld = set()
        for group in self.hardlinks.values():
            first = group[0][2]
            if any(
                info.st_nlink != len(group)
                or signature(info) != signature(group[0][1])
                or row["sha256"] != first["sha256"]
                for _, info, row in group
            ):
                for path, _, row in group:
                    self.omit(path, "hard link with uncollected or changed aliases", True)
                    withheld.add(row["path"])
            else:
                for _, _, row in group[1:]:
                    row["hardlink"] = first["path"]
        self.manifest["files"] = [row for row in self.manifest["files"] if row["path"] not in withheld]
        named = {}  # The walk and Git both meet an untracked file of a repository.
        for row in self.manifest["skipped"]:
            named.setdefault((row["path"], row["reason"], row["partial"]), {}).update(row)
        self.manifest["skipped"] = list(named.values())
        return self.manifest


RECHECK = """
import hashlib, json, os, sys
path = sys.argv[1]
with open(path, "rb") as source:
    raw = source.read()
digest = hashlib.sha256(raw).hexdigest()
action = sys.argv[2] if len(sys.argv) == 3 else None
if action not in (None, "keep", digest):
    sys.exit(2)
observed, directories = json.loads(raw)
changed = set()
for name, old in observed.items():
    try:
        st = os.lstat(name)
        if old == [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]:
            continue
        if name in directories and os.path.isdir(name) and not os.path.islink(name):
            changed.update(os.path.join(name, child) for child in set(directories[name]) ^ set(os.listdir(name)))
    except FileNotFoundError:
        if old is None:
            continue
    except OSError:
        pass
    changed.add(name)
if changed:
    data = json.dumps(sorted(changed)).encode("ascii")
    if action == digest and len(data) > 16384:
        with open(path + ".changes", "wb") as out:
            out.write(data)
        print(json.dumps({"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}))
    else:
        print(data.decode("ascii"))
    sys.exit(1)
if action == "keep":
    directory = os.path.dirname(path) + ".check"
    os.mkdir(directory, mode=0o700)
    os.rename(path, os.path.join(directory, "observed"))
if action is not None:
    print(digest)
"""


def small_groups(manifest):
    sizes = {
        row["sha256"]: row["bytes"]
        for row in manifest["files"]
        if type(row["bytes"]) is int and 0 < row["bytes"] <= 4096
    }
    if len(sizes) < 32:
        return
    group = []
    offset = 0
    for digest, size in sizes.items():
        if offset + size > BLOCK:
            yield group
            group = []
            offset = 0
        group.append((digest, offset, size))
        offset += size
    yield group


def prepare(directory, scanner, credentials):
    import resource

    os.umask(0o077)
    directory.mkdir(mode=0o700)
    os.nice(15)
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], capture_output=True)
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_LIMIT, FILE_LIMIT))
    os.environ.update(
        GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1"
    )
    until = time.monotonic() + 290
    scope = dict(saving=True, credentials=credentials, observations={}, directory_entries={}, signature=signature)
    scope["remade"] = lambda path: remade(path, scope["home"])
    scope["searched"] = lambda path: searched(path, scope["roots"], scope["home"])
    began = time.monotonic()
    exec(scanner, scope)
    looked = time.monotonic()
    sort_out(scope, until)
    sorted_out = time.monotonic()
    manifest = Collection(directory, scope, until).collect()
    (directory / "observed").write_text(json.dumps([scope["observations"], scope["directory_entries"]]))
    for i, group in enumerate(small_groups(manifest)):
        with (directory / ("pack-" + str(i))).open("wb") as pack:
            for digest, _, _ in group:
                pack.write((directory / digest).read_bytes())
        manifest["packed"] = True
    data = json.dumps(manifest, sort_keys=True).encode()
    (directory / "manifest").write_bytes(data)
    receipt = dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    ends = began, looked, sorted_out, time.monotonic()
    receipt["seconds"] = dict(zip(("walk", "sort", "read"), (round(y - x, 1) for x, y in zip(ends, ends[1:]))))
    if len(data) <= 64 * 1024:
        receipt["inventory"] = data.decode("ascii")
    elif len(packed := base64.b64encode(zlib.compress(data))) <= 64 * 1024:
        receipt["packed"] = packed.decode("ascii")  # One login less than to fetch it.
    print(json.dumps(receipt))
