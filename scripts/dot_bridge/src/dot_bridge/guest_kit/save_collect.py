# SPDX-License-Identifier: 0BSD
"""Collection on the lease. This module also runs as a standalone program."""

import base64
import functools
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import zlib

FILE_LIMIT = 128 * 1024 * 1024
TOTAL_LIMIT = 256 * 1024 * 1024
BLOCK = 512 * 1024
# Exact paths that the bridge or the platform keeps for this one machine. Some hold its keys, and they change all the time.
RUNTIME = (".dtn", ".dtn-k", ".dtn-tailbridge", ".local/state/browser", ".codex/auth.json", ".codex/tmp")
RUNTIME += (".local/state/dot-bridge-cloud-worker", ".local/share/dot-bridge-cloud-worker")
RUNTIME_WORK = (".dot-bridge-lease", ".dot-bridge-setup.json", ".dot-bridge-setup", "compute-guest-in")
# The installation of a machine puts files here. What nobody changed since came with the machine. Elsewhere, and in doubt,
# a file is the user's.
BROUGHT = (
    *(".local/opt", ".local/bin", ".local/share", ".cargo", ".rustup", ".npm", ".agents", ".pki", ".codex"),
    *(".config", ".docker", ".gitconfig", ".bashrc", ".profile", ".bash_logout"),
)
# The place and the name of what Git makes in a repository without a work folder: made_by_git().
GIT_FORM = re.compile(
    r"(([A-Z]+_)*HEAD|AUTO_MERGE|MERGE_(MODE|MSG|AUTOSTASH|RR)|SQUASH_MSG|(COMMIT|TAG)_EDITMSG|BISECT_(LOG|START|NAMES|TERMS|RUN|EXPECTED_REV|ANCESTORS_OK)|config(\.worktree)?|index|sharedindex\.\w+|packed-refs"
    r"|shallow|gc\.(log|pid)|commondir|gitdir|locked|objects/([0-9a-f]{2}/[0-9a-f]{38,62}|pack/(multi-pack-index|pack-[0-9a-f]{40}([0-9a-f]{24})?\.(pack|idx|rev|bitmap|keep|promisor|mtimes))"
    r"|info/(packs|(http-)?alternates|commit-graph(s/(commit-graph-chain|graph-[0-9a-f]{40}([0-9a-f]{24})?\.graph))?))|refs/.+|logs/(HEAD|refs/.+)|hooks/[^/]+|info/refs"
    r"|(rebase-merge|rebase-apply|sequencer|rr-cache|reftable|lfs/objects)/.+)(\.lock)?"
)
GIT_LINE = re.compile(rb"ref: |[0-9a-f]{40}([0-9a-f]{24})?(\s|$)")
CHANGED = "changed while it was read"
SAVE, NAME, IGNORE = "save", "name", "ignore"
BROUGHT_BY = "came with the machine"
# Package caches. The other folders that a tool makes again from saved files: remade().
AGAIN = "can be made again"
CACHES = (".cache", ".npm/_cacache", ".npm/_logs", ".npm/_npx", "go/pkg", ".cargo/registry", ".cargo/git")
PYTHON_PROJECT = ("requirements*.txt", "requirements*.in", "pyproject.toml", "uv.lock", "Pipfile", "Pipfile.lock")
# Beside the home and /workspace: where a user with sudo puts data. /etc, /usr and the packages of the system are not here.
PLACES = ("/srv", "/opt", "/mnt", "/media", "/root", "/home", "/usr/local", "/var/www", "/var/tmp", "/tmp")
# What is new in a folder named tmp and belongs to the login user is saved, after everything else.
PLACES += ("/var/lib/postgresql", "/var/lib/mysql", "/var/lib/redis", "/var/lib/mongodb")
SYSTEM = (
    "bin boot dev etc home lib lib32 lib64 libx32 lost+found media mnt opt proc root run sbin snap srv sys tmp usr var"
)
OUTSIDE = "outside the saved folders"
SETUP = re.compile(r"/opt/dot-bridge-cloud-worker/.*|/root/\.ssh/authorized_keys")
# These are ours only with the content that the setup of this guest gave them. The PC knows it (OURS).
CERTIFICATE = re.compile(r"/usr/local/share/ca-certificates/(compute-proxy|podos-vm-seed-([0-9A-F]{32}))\.crt")
LINK = "/usr/local/lib/dot-bridge-link"
OURS = {"certificate": None, "link": None}
TREE = ""  # A test puts the places of a guest below a folder of its own.
TEMPORARY = re.compile(
    r"\.?dot-bridge-(save|kit|cw)[-.]\w+(\.check)?|\.dtn-id-helper|codex-(browser-use|daemon-\d+|environment-executor\.log)"
    r"|codex-bwrap-synthetic-mount-targets-\d+|caas-prefix-transfer-server\.log|\.dotnet|sites-preview-relay(\.lock)?"
    r"|hsperfdata_\w+|node-compile-cache|snap-private-tmp|systemd-private-[0-9a-f]{32}-.*|\.(X11|ICE|XIM|font)-unix"
    r"|pytest-of-\w+"
)
LEFT = "files of the platform and locks"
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


SECRET_SETTING = re.compile(r"token|secret|passw|private|extraheader|api-?key|cookie|auth$", re.I)


def secret_setting(key, value):
    """If a Git setting can hold a password or a token."""
    if SECRET_SETTING.search(key) or re.search(r"authorization|bearer |basic ", value, re.I):
        return True
    scheme, found, rest = value.partition("://")
    login = (rest.split("/", 1)[0] if found else value).rpartition("@")[0]
    if found and scheme.lower() in ("http", "https"):
        return bool(login) or "?" in rest  # A token can stand in place of the name.
    return ":" in login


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
        if getattr(node, "name", None) in names or (
            isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in names
        ):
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


def given_key(path):
    """If this file of ~/.ssh is what the start of a guest made: it gives the same login keys to root and this account."""
    if not path.stat().st_size:
        return True
    if path.name != "authorized_keys":
        return False
    try:
        given = subprocess.run(ROOT_KEYS, stdin=subprocess.DEVNULL, capture_output=True).stdout.splitlines()
        return all(line in given for line in path.read_bytes().splitlines() if line.strip())
    except OSError:
        return False  # Without sudo nobody can tell, so the file is named.


def installed(name):
    """If the setup of the bridge or the guest image made this file outside of the home, and nobody changed it."""
    path = name.removeprefix(TREE)
    if SETUP.fullmatch(path):
        return True
    found = CERTIFICATE.fullmatch(path)
    if not found and path != LINK or os.path.islink(name):
        return False
    try:
        with open(name, "rb") as stream:
            data = stream.read(1 << 20)
        if not found:
            return hashlib.sha256(data).hexdigest() == OURS["link"]
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(data.decode("ascii"))).hexdigest()
    except (OSError, ValueError):
        return False
    return digest == OURS["certificate"] and found[2] in (None, digest[-32:].upper())


def fresh_repository(folder):
    """{place: content} of what this version of Git puts into each new repository and never changes again."""
    made = folder / "fresh"
    subprocess.run(["git", "init", "-q", "--bare", str(made)], stdin=subprocess.DEVNULL, capture_output=True)
    names = [path for path in made.rglob("*") if path.is_file() and path.name not in ("HEAD", "config")]
    found = {path.relative_to(made).as_posix(): path.read_bytes() for path in names}
    shutil.rmtree(made, ignore_errors=True)
    return found


@functools.lru_cache(None)
def store_of(folder):
    """If this folder below `worktrees` or `modules` is what Git keeps there for a worktree or a submodule."""
    if (folder / "gitdir").is_file() and (folder / "commondir").is_file():
        return True
    try:
        parts = all((folder / name).exists() for name in ("HEAD", "objects", "refs"))
        return parts and "worktree = " in (folder / "config").read_text(errors="replace")
    except OSError:
        return False


def made_by_git(scan, path):
    """If Git made this file for a repository without a work folder: by its place, its name, its kind and, where people
    use such names too, its content. All else that lies there is the user's, for example app/logs/run.txt."""
    base = next((top for top in path.parents if top in scan["bares"]), None)
    if not base:
        return False
    parts = path.relative_to(base).parts
    while parts[0] in ("worktrees", "modules"):
        depth = next((n for n in range(2, len(parts)) if store_of(base.joinpath(*parts[:n]))), 0)
        if not depth:
            return False
        base, parts = base.joinpath(*parts[:depth]), parts[depth:]
    name = "/".join(parts)
    if scan["fresh"] is None:
        scan["fresh"] = fresh_repository(scan["stage"])
    try:
        if path.is_symlink() or not path.is_file():
            return parts[0] == "hooks" and len(parts) == 2 and path.is_symlink()  # Kept with the other hooks.
        if name in scan["fresh"]:
            expected = scan["fresh"][name]
            with path.open("rb") as stream:
                return stream.read(len(expected) + 1) == expected
        if name.endswith(".sample") or not GIT_FORM.fullmatch(name):
            return False
        if name == "info/refs":
            with path.open("rb") as stream:
                return all(
                    re.fullmatch(rb"[0-9a-f]{40}([0-9a-f]{24})?\trefs/[^\s]+\n", line)
                    for line in iter(lambda: stream.readline(4096), b"")
                )
        if parts[0] not in ("refs", "logs") and not name.endswith("HEAD"):
            return True
        with path.open("rb") as stream:
            line = stream.read(100)
        return not line or bool(GIT_LINE.match(line))
    except OSError:
        return False


def job_files():
    """What the running jobs of this lease have open for writing: that they write on is no reason to keep the machine."""
    found = set()
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if b"DOT_BRIDGE_JOB=" in (process / "environ").read_bytes():
                for item in (process / "fd").iterdir():
                    flags = re.search(r"flags:\s*(\d+)", (process / "fdinfo" / item.name).read_text())
                    if flags and int(flags[1], 8) & os.O_ACCMODE:
                        found.add(os.readlink(item))
        except OSError:
            continue
    return sorted(name for name in found if name.startswith("/"))


def beside_roots(scan):
    """(places that are only named, folders for temporary files, which are saved)."""
    places = json.loads(sys.argv[6]) if len(sys.argv) > 6 else [] if len(sys.argv) > 4 else None
    if places is None:
        known = {*SYSTEM.split(), scan["work"].name}
        places = [*PLACES, *(str(top) for top in Path("/").iterdir() if top.is_dir() and top.name not in known)]
    places = [Path(place) for place in places if not os.path.islink(place)]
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


def newer(scan, places, since, *tests):
    """The command that finds files of these places which changed after a moment."""
    # find takes the name as a pattern: data* would hide data-of-last-week.
    names = [re.sub(r"([*?\[\]\\])", r"\\\1", str(top)) for top in (*scan["roots"], *scan["extra"])]
    pruned = [part for name in names for part in ("-path", name, "-prune", "-o")]
    when = f"@{since // 10**9}.{since % 10**9:09d}"
    return [*scan["sudo"], "find", *map(str, places), *pruned, "!", "-type", "d", "-newerct", when, *tests]


def outside(scan, places, start, until):
    """Rows for files that a user made beside the saved folders since the start of the lease. They are never saved."""
    root = scan["sudo"]
    rows, last = {}, min(until, time.monotonic() + 30)
    for place in map(str, places):
        if not os.path.isdir(place):
            continue
        argv = [*newer(scan, [place], start), "-printf", "%s %p\\0"]
        try:
            left = max(1, last - time.monotonic())
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=left)
        except (OSError, subprocess.TimeoutExpired):
            rows[place, "could not be read"] = [True, []]
            continue
        if done.returncode and root:  # Without sudo the user has nothing in a folder that he cannot read.
            rows[place, "could not be read"] = [True, []]
        for entry in filter(None, done.stdout.split(b"\0")):
            size, _, name = os.fsdecode(entry).partition(" ")
            first = name[len(place) :].lstrip("/").split("/")[0]
            ours = installed(name)
            row = rows.setdefault((place + "/" + first, "platform state" if ours else OUTSIDE), [False, []])
            row[0] = row[0] or not ours and int(size) > 0
            row[1].append((name, int(size)))
    out = []
    for (path, reason), (partial, files) in rows.items():
        if 0 < len(files) <= 10:  # A few files are named, more are summed by their folder.
            out += [
                dict(path=name, reason=reason, partial=partial and size > 0, files=1, bytes=size)
                for name, size in files
            ]
        else:
            total = sum(size for _, size in files)
            out.append(dict(path=path, reason=reason, partial=partial, files=len(files), bytes=total))
    return out


def inside(path, places):
    return next((place for place in places if path == place or place in path.parents), None)


def secret_path(scan, path):
    """If a part of a path has the name of a credential, below the folder that the save begins with."""
    if inside(path, scan["closed"]):
        return True  # The link that led here has the name of a credential.
    root = inside(path, (scan["home"] / JOBS, *scan["roots"], *scan["temporary"]))
    # What a link leads to is judged by its whole path: nobody chose a folder there as one to be saved.
    parts = path.relative_to(root).parts if root else path.parts
    if root == scan["home"] / JOBS:
        parts = parts[1:]  # The name of a job says nothing about its files.
    text = "/" + "/".join(parts).lower()
    known = ("/.docker/config.json", "/.config/gh/hosts.yml", "/.claude.json")
    if not scan["credentials"] and (text.endswith(known) or "/gcloud/" in text or "/.azure/" in text):
        return True
    return any(scan["secret"](part) for part in parts)


def runtime(scan, path):
    """(the exact path that holds it, why) for state of the bridge or the platform."""
    home, work, shm = scan["home"], scan["work"], scan["shm"]
    if top := below(path, home, RUNTIME) or below(path, work, RUNTIME_WORK):
        return top, "platform state"
    if path.parent == shm and re.fullmatch(r"libpod_(rootless_)?lock(_\d+)?", path.name):
        return path, "platform state"
    desktop = shm / "codex-orbit-desktop"
    if (path == desktop or desktop in path.parents) and desktop.is_dir():
        return desktop, "platform state"
    if (temp := inside(path, scan["temporary"])) and path != temp:
        if TEMPORARY.fullmatch(path.relative_to(temp).parts[0]):
            return temp / path.relative_to(temp).parts[0], LEFT
    return None


def verdict(scan, path, info, repo=False):
    """The one rule for every path of the machine: (SAVE, NAME or IGNORE, the reason, the path that the receipt names).

    What is new or changed is the user's and is saved. NAME needs a decision: the machine stays. IGNORE needs none, and
    each reason of it is here. `repo`: Git told about this file, so only its name and its kind count."""
    home, mode = scan["home"], info.st_mode if info else 0
    if not repo and (found := runtime(scan, path)):
        return IGNORE, found[1], found[0]
    if output := inside(path, scan["declared"]):
        return IGNORE, "declared output", output
    if stat.S_ISDIR(mode):
        return (IGNORE, AGAIN, path) if remade(path, home) else (SAVE, None, path)
    if stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode):
        return IGNORE, "special file", path  # It has no content.
    if info and not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
        return NAME, "special file", path
    if info and not repo:
        temp = inside(path, scan["temporary"])
        if info.st_ctime_ns <= scan["start"] and (
            top := temp or below(path, home, BROUGHT) or inside(path, scan["extra"])
        ):
            return IGNORE, BROUGHT_BY, top
        if top := below(path, home, CARGO_LOCKS):
            return IGNORE, AGAIN, top
        if temp and not info.st_size and path.suffix in (".lock", ".lck", ".pid"):
            return IGNORE, LEFT, temp
        if temp and info.st_uid != os.getuid():
            return NAME if info.st_size else IGNORE, OUTSIDE, path
        if path.parent == home / ".ssh" and stat.S_ISREG(mode) and given_key(path):
            return IGNORE, "platform state", path
    return (NAME, "credential", path) if secret_path(scan, path) else (SAVE, None, path)


def survey(scan, until):
    """Walk the saved folders. Each file gets its verdict, and each folder that is left out is searched for repositories."""
    home, observed, entries, skip = scan["home"], scan["observations"], scan["directory_entries"], scan["skip"]
    start = scan["start"] = machine_start(scan)
    places, temporary = beside_roots(scan)
    extra, told, bares = scan["extra"], scan["told"], scan["bares"] = [], [], {}
    scan["fresh"] = None
    scan["closed"] = []
    scan["temporary"] = temporary
    counts, loose, empty, left = {}, [], [], set()

    def note(path, reason, partial, info=None):
        row = counts.setdefault((path, reason), [False, 0, 0])
        row[:] = row[0] or partial, row[1] + 1, row[2] + (info.st_size if info else 0)

    def new(path):
        """If anything in it is newer than the lease."""
        try:
            for folder, names, files in os.walk(path):
                if any(os.lstat(os.path.join(folder, name)).st_ctime_ns > start for name in files):
                    return True
        except OSError:
            return True
        return False

    def total(folder):
        files = size = 0
        for name, _, names in os.walk(folder):
            if time.monotonic() > until:
                return
            for item in names:
                try:
                    size += os.lstat(os.path.join(name, item)).st_size
                    files += 1
                except OSError:
                    pass
        return files, size

    def follow(path):
        """What a link leads to outside of the saved folders is walked once, like a folder of its own."""
        target = Path(os.path.realpath(path))
        if secret_path(scan, path):
            scan["closed"].append(target)
        if inside(target, (*scan["roots"], *temporary, *extra)) or target.parts[1:2] in (("proc",), ("sys",), ("dev",)):
            return
        try:
            info = target.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            skip(path, "link to something that is " + (exc.strerror or "unreadable"), True)
            return
        if any(target in root.parents for root in (*scan["roots"], *temporary)):
            skip(path, "link to a folder that holds the saved ones", True)
        elif stat.S_ISDIR(info.st_mode):
            extra.append(target)
            stack.append((target, info.st_dev, "save"))
        elif info.st_ctime_ns > start:
            extra.append(target)
            action, reason, top = verdict(scan, target, info)
            if action == SAVE:
                loose.append(target)
            else:
                note(top, reason, action == NAME, info)

    stack = [(root, root.stat().st_dev, "save") for root in [*scan["roots"], *temporary] if root.is_dir()][::-1]
    limit = min(until, scan["until"])
    while stack:
        folder, device, mode = stack.pop()
        temp = inside(folder, temporary)
        if time.monotonic() > limit:
            for rest, _, _ in [(folder, 0, 0), *stack]:
                skip(rest, "not looked at, because the time for the look was over", True)
            break
        home_of = next((top for top in (folder, *folder.parents) if top in bares), None) if bares else None
        inner = folder.relative_to(home_of).parts if home_of else ()
        fanout = len(inner) == 2 and inner[0] == "objects" and re.fullmatch("[0-9a-f]{2}", inner[1])
        try:
            info = folder.lstat()
            loose_objects = False
            if fanout:
                with os.scandir(folder) as contents:
                    items = list(contents)
                names = sorted(item.name for item in items)
                loose_objects = all(
                    re.fullmatch("[0-9a-f]{38}([0-9a-f]{24})?", item.name) and item.is_file(follow_symlinks=False)
                    for item in items
                )
            else:
                names = sorted(os.listdir(folder))
        except OSError as exc:
            try:
                old = folder.lstat().st_ctime_ns <= start and (temp or below(folder, home, BROUGHT))
            except OSError:
                old = temp  # It was temporary.
            if not old:
                skip(folder, exc.strerror or "unreadable", True)
            continue
        if mode != "search" and not temp:
            observed[str(folder)], entries[str(folder)] = signature(info), names
        if loose_objects:
            note(folder, "Git metadata", False)
            continue
        bare = {"HEAD", "objects", "refs"} <= set(names) and not (inner and store_of(folder))
        if bare or ".git" in names:
            scan["check"](folder, bare)
        if bare:  # Worktrees, notes and data can lie beside what Git makes here, and below each of its folders.
            bares[folder] = True
        elif ".git" in names:
            mode = "git" if mode == "save" else mode
        ours = inner and inner[0] in (
            "objects",
            "refs",
            "branches",
            "hooks",
            "info",
            "logs",
            "worktrees",
            "modules",
            "lfs",
        )
        if not names and not ours and mode != "search" and folder not in (*scan["roots"], *temporary):
            if info.st_ctime_ns > start or not (temp or below(folder, home, BROUGHT) or inside(folder, extra)):
                empty.append(folder)
        for name in names:
            path = folder / name
            if name == ".git":
                if mode == "git":
                    note(path, "Git metadata", False)
                continue
            if path in scan["roots"] or path in temporary:
                continue
            try:
                info = path.lstat()
            except OSError as exc:
                if not temp:
                    skip(path, exc.strerror or "unreadable", True)
                continue
            if not stat.S_ISDIR(info.st_mode):
                action = IGNORE
                if mode != "search" and (home_of or bare) and made_by_git(scan, path):
                    note(path, "Git metadata", False, info)
                    continue
                if mode == "git":
                    told.append(path)
                    action = SAVE
                elif mode == "save":
                    action, reason, top = verdict(scan, path, info)
                    if action == SAVE:
                        loose.append(path)
                    else:
                        note(top, reason, action == NAME, info)
                        if reason == BROUGHT_BY and not temp or below(path, home, (".ssh",)):
                            observed[str(path)] = signature(info)
                if stat.S_ISLNK(info.st_mode) and (action == SAVE or info.st_ctime_ns > start):
                    follow(path)
                continue
            if bare and mode == "search" and name == "objects":
                continue
            if info.st_dev != device:
                skip(path, "another file system", True)
                continue
            below_it = mode
            if mode != "search":
                action, reason, top = verdict(scan, path, info)
                if action == IGNORE:
                    below_it = "search"
                    left.add(path)
                    row = counts.setdefault((top, reason), [False, 0, 0])
                    row[1:] = map(sum, zip(row[1:], total(path) or (0, 0)))
                    if reason in (LEFT, "declared output"):
                        continue
            stack.append((path, device, below_it))
    while scan["queue"]:
        scan["check"](*scan["queue"].pop())

    def watch(repo):
        """The last look has to notice work that begins in a repository which is left out as clean."""
        for folder, inner, files in os.walk(repo):
            inner[:] = [name for name in inner if not (name == "objects" and folder.endswith(".git"))]
            entries[folder] = sorted(inner + files)
            for name in ("", *files):
                item = os.path.join(folder, name) if name else folder
                observed[item] = signature(os.lstat(item))

    def own(found, path):
        """If a repository in a folder that is left out has anything that its tool or its remote cannot give again."""
        if found.get("problem"):
            return True
        cargo = inside(path, (home / ".cargo/git",))
        if cargo and not found["stashes"] and set(found["files"]) <= {".cargo-ok"} and found["uncommitted"] < 2:
            commit = scan["run"](path, "rev-parse", "-q", "--verify", "HEAD").strip()
            if not found["unpushed"] or commit.startswith(path.name) or path.parent == cargo / "db":
                return False  # Cargo checks a commit out into a folder of its name and leaves this mark.
        if own_work(found):
            return path.parent != home / ".cache/uv/git-v0/db"
        bare = not (path / ".git").exists()
        ignored = "" if bare else scan["run"](path, "ls-files", "-oiz", "--exclude-standard")
        return any(not inside_remade((path / name).parent, (path,), home) for name in ignored.split("\0") if name)

    kept = []
    for found in scan["repos"]:
        path = Path(found["path"])
        temp = inside(path, temporary)
        if (top := temp or below(path, home, BROUGHT) or inside(path, extra)) and not new(path):
            note(top, BROUGHT_BY, False)
            continue
        if temp or inside(path, left):
            try:
                if not own(found, path):
                    if temp and not inside(path, left):
                        counts[path, AGAIN] = [False, *(total(path) or (0, 0))]
                    watch(path)
                    continue
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass  # Nobody knows, so it is collected.
        kept.append(found)
    rows = [
        dict(path=str(path), reason=reason, partial=partial, **({"files": files, "bytes": size} if files else {}))
        for (path, reason), (partial, files, size) in counts.items()
    ]
    scan["skipped"] += rows + outside(scan, places, start, until) + stopped(home)
    scan["loose"], scan["lost"], scan["empty_dirs"] = loose, kept, empty
    # What the last look finds in places that nobody watches file by file.
    since = scan["began"]
    names = "|".join(re.escape(str(top)) for top in temporary)
    scan["looks"] = [
        [[*newer(scan, places, since), "-print0"], SETUP.pattern],
        [
            [*newer(scan, temporary, since, "-type", "f", "-user", str(os.getuid())), "-print0"],
            rf"({names})/({TEMPORARY.pattern})(/.*)?|.*\.(lock|lck|pid)",
        ],
        [["find", *map(str, scan["roots"]), "-name", ".git", "-newerct", f"@{since / 1e9:.6f}", "-print0"], r"(?!)"],
    ]
    if not temporary:
        del scan["looks"][1]
    if not places:
        del scan["looks"][0]
    scan["calm"] = [r".*\.log(\.\d+)?", job_files(), rf"{re.escape(str(home / JOBS))}/.*", {}]


class Collection:
    def __init__(self, directory, scan, until):
        self.directory = directory
        self.scan = scan
        self.until = until
        self.total = 0
        self.known = {}
        self.sizes = set()
        self.untracked, self.ignored, self.looked = [], [], set()
        self.hardlinks, self.tracked = {}, set()
        self.manifest = dict(
            version=1, roots=list(map(str, scan["roots"])), repositories=[], files=[], skipped=scan["skipped"]
        )
        self.manifest.update(temporary=list(map(str, scan["temporary"])), links=[])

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

    def calm(self, path):
        """A log, or a file of a running job: it is saved as it was, and what is added later is no lost work."""
        pattern, names, jobs = self.scan["calm"][:3]
        return bool(re.fullmatch(rf"{pattern}|{jobs}", str(path))) or str(path) in names

    def owned(self, path):
        """If Git keeps this for a repository without a work folder, which is collected by itself."""
        return made_by_git(self.scan, path)

    def omit(self, path, reason, partial=True, size=None):
        row = dict(path=str(path), reason=reason, partial=partial)
        self.scan["skipped"].append({**row, **({} if size is None else {"files": 1, "bytes": size})})

    def extra(self, repo, name, value, mode=0o600):
        """Something of a repository that is kept as a file to read. Nothing of it runs on the computer of the user."""
        path = f"patches/{self.location(repo)}/.saved/{name}"
        self.manifest["files"].append(dict(path=path, mode=mode, **self.artifact(value)))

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
            # A link stays a link. The walk has followed it to what lies there.
            self.scan["observations"][str(path)] = signature(before)
            self.manifest["links"].append(dict(path=self.location(path), target=target))
            return
        if signature(before) != signature(path.lstat()):
            raise ValueError("changed during read")
        self.scan["observations"][str(path)] = signature(before)
        self.manifest["files"].append(
            dict(path=self.location(path), mode=0o777, type="symlink", **self.artifact(os.fsencode(target)))
        )

    def exclusion(self, path):
        """(reason, if it is partial) for a path that Git told about, or None."""
        try:
            info = path.lstat()
        except OSError:
            info = None
        action, reason, _ = verdict(self.scan, path, info, repo=True)
        return None if action == SAVE else (reason, action == NAME)

    def file(self, path, *, replace_tracked=False, repo=True):
        size = None
        try:
            if repo and (why := self.exclusion(path)):
                self.omit(path, *why)
                return
            if not repo and secret_path(self.scan, path):  # A second link can have told so after the walk.
                self.omit(path, "credential", True, path.lstat().st_size)
                return
            self.remaining()
            with parent_directory(path) as parent:
                before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISLNK(before.st_mode):
                    self.link(path, parent, before)
                    return
                if not stat.S_ISREG(before.st_mode):
                    self.omit(path, "special file")
                    return
                size = before.st_size
                if size > FILE_LIMIT:
                    raise ValueError("one-file size limit")
                if self.total + size > TOTAL_LIMIT and size not in self.sizes:
                    raise ValueError("total size limit")
                with os.fdopen(
                    os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent), "rb"
                ) as source:
                    same = signature(before) == signature(os.fstat(source.fileno()))
                    value = source.read(size)
                    same = same and len(value) == size and signature(before) == signature(path.lstat())
            self.scan["observations"][str(path)] = signature(before)
            if not same:
                self.omit(path, CHANGED, not self.calm(path), len(value))
            if before.st_blocks * 512 < before.st_size:
                self.omit(path, "sparse file restored densely", False)
            row = dict(path=self.location(path), mode=before.st_mode & 0o777, **self.artifact(value))
            if re.fullmatch(self.scan["calm"][0], str(path)):
                self.scan["calm"][3][str(path)] = row["sha256"]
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
        for entry in git("for-each-ref", "--format=%(refname) %(objectname)").splitlines():
            ref, _, oid = os.fsdecode(entry).partition(" ")
            if ref != "refs/stash" and not ref.startswith(("refs/heads/", "refs/tags/", "refs/remotes/")):
                row["refs"]["refs/rescue/" + ref.removeprefix("refs/")] = oid
        for ref, oid in list(row["refs"].items()):
            if (
                ref.startswith(("refs/tags/", "refs/rescue/"))
                and isolated("cat-file", "-t", oid + "^{}").strip() != b"commit"
            ):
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
                reason = "credential" if secret_path(self.scan, repo / name) else None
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
            self.omit(repo / ".git", "linked worktree restored independently", False)
        elif (repo / ".git").is_file() and self.git(repo, "rev-parse", "--show-superproject-working-tree").strip():
            self.omit(repo / ".git", "submodule restored independently", False)
        defaults = {
            "core.repositoryformatversion",
            "core.filemode",
            "core.bare",
            "core.logallrefupdates",
            "extensions.objectformat",
        }
        row["settings"], others = [], []
        for entry in filter(None, self.git(repo, "config", "--local", "--list", "-z").split(b"\0")):
            key, _, value = os.fsdecode(entry).partition("\n")
            if safe_setting(key, value):
                row["settings"].append([key, value])
            elif secret_setting(key, value) and not self.scan["credentials"]:
                # Never include such a value in the inventory.
                self.omit(common / "config", "local Git settings")
            elif key not in defaults:
                others.append(entry)
        if others:  # They can run programs, so the restore does not put them into force.
            self.extra(repo, "git-config", b"\0".join(others) + b"\0")
        for hook in (common / "hooks").glob("*"):
            if hook.is_symlink():
                path = f"patches/{self.location(repo)}/.saved/hooks/{hook.name}"
                self.manifest["links"].append(dict(path=path, target=os.readlink(hook)))
            elif hook.is_file() and not hook.name.endswith(".sample"):
                self.extra(repo, "hooks/" + hook.name, hook.read_bytes(), 0o600)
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
            if item in self.looked or self.owned(item):
                continue  # Git names an untracked folder with only ignored files, and then each of them again.
            self.looked.add(item)
            try:
                if item.is_symlink() or not item.is_dir():
                    self.ignored.append(item)
                elif not self.exclusion(item):  # Else the walk named it.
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
            path = repo / os.fsdecode(name)
            if name and not name.endswith(b"/") and not self.inside_remade(path.parent, repo) and not self.owned(path):
                self.untracked.append(path)
        self.tracked.update(str(repo / os.fsdecode(name)) for name in git("ls-files", "-z").split(b"\0") if name)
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
                    self.omit(repo / name, *why)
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
                            self.omit(path, "sparse file restored densely", False)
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
                if secret_path(self.scan, repo):
                    self.omit(repo, "credential")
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
        told = ((self.untracked, 0, 0), (self.ignored, 2, 2), (self.scan["loose"], 0, 4))
        for found, least, most in told:
            for path in found:
                if path in taken:
                    continue
                taken.add(path)
                try:
                    size = path.lstat().st_size
                except OSError:
                    size = 0  # file() says what is wrong with it.
                rank = self.order(path)
                waiting.append(
                    (rank if rank >= 3 else min(max(rank, least), most), size, str(path), found is not told[2][0])
                )
        # The small files first, so that one large one never costs a thousand others their place.
        for _, _, path, repo in sorted(waiting):
            self.file(Path(path), repo=repo)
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
        # The walk has seen every file. One that Git did not list and nothing else covers must not go without a word.
        saved = {row["path"] for row in (*self.manifest["files"], *self.manifest["links"])}
        covered = {row["path"] for row in self.manifest["skipped"]}
        for path in self.scan["told"]:
            if str(path) in self.tracked or self.location(path) in saved:
                continue
            if covered.isdisjoint(map(str, (path, *path.parents))) and os.path.lexists(path):
                self.omit(path, "not listed by Git", True, path.lstat().st_size)
        named = {}  # The walk and Git both meet an untracked file of a repository.
        for row in self.manifest["skipped"]:
            named.setdefault((row["path"], row["reason"], row["partial"]), {}).update(row)
        self.manifest["skipped"] = list(named.values())
        return self.manifest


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
    scope["stage"] = directory
    scope["began"] = directory.lstat().st_ctime_ns
    sudo = shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
    scope["sudo"] = ["sudo", "-n"] if sudo else []
    began = time.monotonic()
    exec(scanner, scope)
    survey(scope, until)
    looked = time.monotonic()
    manifest = Collection(directory, scope, until).collect()
    (directory / "observed").write_text(
        json.dumps([scope["observations"], scope["directory_entries"], scope["looks"], scope["calm"]])
    )
    for i, group in enumerate(small_groups(manifest)):
        with (directory / ("pack-" + str(i))).open("wb") as pack:
            for digest, _, _ in group:
                pack.write((directory / digest).read_bytes())
        manifest["packed"] = True
    data = json.dumps(manifest, sort_keys=True).encode()
    (directory / "manifest").write_bytes(data)
    receipt = dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    receipt["seconds"] = {"look": round(looked - began, 1), "read": round(time.monotonic() - looked, 1)}
    if len(data) <= 64 * 1024:
        receipt["inventory"] = data.decode("ascii")
    elif len(packed := base64.b64encode(zlib.compress(data))) <= 64 * 1024:
        receipt["packed"] = packed.decode("ascii")  # One login less than to fetch it.
    print(json.dumps(receipt))
