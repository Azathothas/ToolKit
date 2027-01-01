# SPDX-License-Identifier: 0BSD
"""Read a lease as its login user. The client sends this module on standard input."""

from collections import defaultdict
import fnmatch
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import time
import errno

if __package__:
    from .compute_clone_identity import IdentityScan, listening_sockets, runtime_name
    from .compute_clone_sparse import file_checksum


def program():
    directory = Path(__file__).parent
    return b"\n".join(
        (directory / name).read_bytes()
        for name in ("compute_clone_identity.py", "compute_clone_sparse.py", "compute_clone_guest.py")
    )


PLACES = (
    "/workspace",
    "/home",
    "/root",
    "/etc",
    "/opt",
    "/usr/local",
    "/srv",
    "/data",
    "/mnt",
    "/media",
    "/var/www",
    "/var/spool/cron",
)
SYSTEM = ("/etc/", "/usr/local/", "/opt/")
BASELINE = "No fresh-image inventory is available. Installed package checksums cover only some system files."


LOGIN_TOOLS = {"pip", "npm", "brew", "cargo", "uv", "podman"}


def login_command(argv, settings=None):
    """Ask the original login about its own packages and services during a root filesystem survey."""
    if (
        getattr(os, "geteuid", lambda: -1)() == 0
        and (user := os.environ.get("SUDO_USER"))
        and (uid := os.environ.get("SUDO_UID", "")).isdecimal()
        and (argv[0] in LOGIN_TOOLS or tuple(argv[:2]) == ("systemctl", "--user"))
    ):
        return [
            "sudo",
            "-n",
            "-i",
            "-u",
            user,
            "--",
            "env",
            f"XDG_RUNTIME_DIR=/run/user/{uid}",
            *(f"{k}={v}" for k, v in (settings or {}).items()),
            *argv,
        ]
    return argv


def query(*args):
    settings = dict(
        LC_ALL="C",
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        PIP_NO_CACHE_DIR="1",
        HOMEBREW_NO_AUTO_UPDATE="1",
        HOMEBREW_NO_ANALYTICS="1",
        PYTHONDONTWRITEBYTECODE="1",
        npm_config_update_notifier="false",
        npm_config_logs_max="0",
    )
    env = dict(os.environ, **settings)
    command = login_command(args, settings)
    optional = args[0] in LOGIN_TOOLS or args[0] in {"snap", "systemctl", "docker"}
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=12,
            cwd="/",
            env=env,
        )
        if result.returncode == 127 and optional and command != args:
            # sudo could start the login shell while this optional executable is absent from its PATH.
            check = [*command[: -len(args)], "sh", "-c", 'command -v "$1" >/dev/null || exit 44', "_", args[0]]
            if subprocess.run(check, stdin=subprocess.DEVNULL, capture_output=True, timeout=12).returncode == 44:
                return ""
        if result.returncode and args[0] == "systemctl" and "list-unit-files" in args:
            # A login without a user bus can still inspect the enabled links directly on disk.
            result = subprocess.run(
                [*command[: -len(args)], args[0], "--root=/", *args[1:]],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=12,
                env=env,
            )
    except FileNotFoundError:
        return "" if optional and command == args else None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else None


def observed(packages):
    return {(tool, row["name"], row["version"]) for tool, rows in packages.items() for row in rows}


def packages(ask, unknown):
    installed = ask("dpkg-query", "-W", "-f=${binary:Package}\\t${Version}\\t${db:Status-Abbrev}\\n")
    manual = set(ask("apt-mark", "showmanual").splitlines())
    apt = []
    for line in installed.splitlines():
        fields = line.split("\t")
        if (
            len(fields) == 3
            and fields[2].startswith("ii")
            and any(n in manual for n in (fields[0], fields[0].split(":")[0]))
        ):
            apt.append(fields[:2])

    def read_json(tool, *args):
        value = ask(tool, *args)
        try:
            return json.loads(value) if value else None
        except ValueError:
            unknown.add(tool + " metadata")
            return None

    report = read_json("pip", "inspect", "--local")
    if isinstance(report, dict) and isinstance(report.get("installed"), list):
        pip = [
            r["metadata"]
            for r in report["installed"]
            if isinstance(r, dict) and r.get("requested") is True and isinstance(r.get("metadata"), dict)
        ]
    else:
        pip = read_json("pip", "list", "--not-required", "--format=json") or []
        if pip:
            unknown.add("pip manual requests inferred from top-level packages")
    npm = read_json("npm", "list", "--global", "--depth=0", "--json")
    deps = npm.get("dependencies", {}) if isinstance(npm, dict) else {}
    rows = {
        "apt": apt,
        "pip": [(p.get("name"), p.get("version")) for p in pip if isinstance(p, dict)],
        "npm": [(n, p.get("version")) for n, p in deps.items() if isinstance(p, dict)]
        if isinstance(deps, dict)
        else [],
    }
    for tool, args in (("uv", ("tool", "list")), ("cargo", ("install", "--list"))):
        rows[tool] = re.findall(r"(?m)^([\w.-]+) v([^\s:]+)", ask(tool, *args))
    brew = read_json("brew", "info", "--json=v2", "--installed")
    if isinstance(brew, dict) and isinstance(brew.get("formulae"), list):
        rows["brew"] = [
            (f.get("name"), v.get("version"))
            for f in brew["formulae"]
            if isinstance(f, dict)
            for v in f.get("installed", [])
            if isinstance(v, dict) and v.get("installed_on_request") is True
        ]
        rows["brew"].extend((f.get("token"), f.get("installed")) for f in brew.get("casks", []) if isinstance(f, dict))
    else:
        rows["brew"] = [
            (fields[0], v)
            for line in ask("brew", "list", "--versions").splitlines()
            if len(fields := line.split()) >= 2
            for v in fields[1:]
        ]
        if rows["brew"]:
            unknown.add("brew manual requests unavailable")
    snaps = [line.split() for line in ask("snap", "list").splitlines()[1:] if len(line.split()) >= 3]
    rows["snap"] = [parts[:2] for parts in snaps]
    result = {
        tool: [
            {"name": name, "version": version}
            for name, version in sorted((n, v) for n, v in items if isinstance(n, str) and isinstance(v, str))
            if re.fullmatch(r"[@\w.+:/-]+", name) and re.fullmatch(r"[\w.+:~-]+", version)
        ]
        for tool, items in rows.items()
    }
    revisions = {parts[0]: parts[2] for parts in snaps if re.fullmatch(r"[1-9][0-9]*", parts[2])}
    for snap in result["snap"]:
        if snap["name"] in revisions:
            snap["revision"] = revisions[snap["name"]]
    return result


def apt_image_changes(root, installed, unknown):
    """Compare requested apt packages with the receipt written when the guest image was built."""
    receipt = root / "etc/dot-bridge-guest-packages"
    if not receipt.exists():
        return None
    versions = defaultdict(set)
    try:
        if receipt.resolve() != root.resolve() / "etc/dot-bridge-guest-packages" or not receipt.is_file():
            raise ValueError
        with receipt.open(encoding="utf-8") as stream:
            for line in stream:
                name, version = line.split()
                if not re.fullmatch(r"[a-z0-9][a-z0-9.+-]*", name) or not re.fullmatch(r"[A-Za-z0-9.+:~-]+", version):
                    raise ValueError
                versions[name].add(version)
    except (OSError, ValueError):
        unknown.add("guest image package receipt unreadable")
        return None
    return [
        dict(pkg, image_versions=sorted(versions[pkg["name"].partition(":")[0]]))
        for pkg in installed
        if pkg["version"] not in versions[pkg["name"].partition(":")[0]]
    ]


def volume_sizes(root, engine, options, names, ask, mounts):
    """Logical file bytes. An unreadable volume has an unknown size."""
    sizes = dict.fromkeys(names)

    def missed(exc):
        raise exc

    for at in range(0, len(names), 64):
        batch = [name for name in names[at : at + 64] if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)]
        if not batch:
            continue
        listing = ask(engine, *options, "volume", "inspect", "--format", "{{.Name}}\t{{.Mountpoint}}", *batch)
        for line in listing.splitlines():
            name, tab, place = line.partition("\t")
            if not tab or name not in batch or not place.startswith("/") or ".." in place.split("/"):
                continue
            path = root / place[1:]
            try:
                if not path.is_dir() or path.resolve() != root.resolve() / place[1:]:
                    continue
                if any(m == place or m.startswith(place + "/") for m in mounts):
                    continue
                total = 0
                for folder, _, files in os.walk(path, onerror=missed):
                    for leaf in files:
                        info = (Path(folder) / leaf).lstat()
                        if stat.S_ISREG(info.st_mode):
                            total += info.st_size
                sizes[name] = total
            except OSError:
                pass
    return sizes


def package_files(root, unknown):
    folder = root / "var/lib/dpkg/info"
    owned, sums = set(), {}
    try:
        lists = list(folder.glob("*.list"))
        if not lists:
            unknown.add("dpkg ownership database")
        for path in lists:
            owned.update(n for n in path.read_text(errors="replace").splitlines() if n.startswith(SYSTEM))
        for path in folder.glob("*.md5sums"):
            for line in path.read_text(errors="replace").splitlines():
                digest, _, name = line.partition("  ")
                if (name := "/" + name).startswith(SYSTEM):
                    sums[name] = digest
        status = root / "var/lib/dpkg/status"
        if status.exists():
            for name, digest in re.findall(r"(?m)^ (/[^\n]+) ([a-f0-9]{32})$", status.read_text(errors="replace")):
                sums[name] = digest
    except OSError:
        unknown.add("dpkg ownership database")
    return owned, sums


def accounts(root, name, unknown):
    rows = []
    try:
        for line in (root / "etc" / name).read_text(errors="replace").splitlines():
            fields = line.split(":")
            if name == "passwd":
                rows.append(dict(name=fields[0], uid=int(fields[2]), gid=int(fields[3]), home=fields[5]))
            else:
                rows.append(dict(name=fields[0], gid=int(fields[2]), members=list(filter(None, fields[3].split(",")))))
    except (OSError, ValueError, IndexError):
        unknown.add(name)
    return rows


# State whose identity belongs to one disk or one network enrollment.
IDENTITY = (
    "/etc/machine-id",
    "/etc/hostid",
    "/etc/machine-info",
    "/etc/wireguard",
    "/etc/sysconfig/network",
    "/etc/sysconfig/network-scripts",
    "/etc/dhcpcd.conf",
    "/var/lib/dbus/machine-id",
    "/etc/hostname",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/etc/network",
    "/etc/netplan",
    "/etc/NetworkManager",
    "/etc/systemd/network",
    "/etc/dhcp",
    "/var/lib/dhcp",
    "/var/lib/NetworkManager",
    "/var/lib/tailscale",
    "/etc/tailscale",
    "/etc/ssh/ssh_host_*",
    "/etc/docker/key.json",
    "/etc/udev/rules.d/*net*",
)
LOCAL_STATE = {
    ".dtn",
    ".dtn-k",
    ".dtn-tailbridge",
    ".dot-bridge-lease",
    ".dot-bridge-setup",
    ".dot-bridge-setup.json",
    "compute-guest-in",
    "dot-bridge-cloud-worker",
    "dot-bridge-enrollments",
    "dot-bridge-shares",
    "dot-bridge-group",
    "dot-bridge-group.conf",
    "tailscaled.state",
}
CREDENTIAL = (
    ".env",
    ".env.*",
    "*.env",
    ".envrc",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.kdbx",
    "*.keystore",
    "*token*",
    "*credential*",
    "*secret*",
    "*password*",
    "auth",
    "auth.*",
    "auth_*",
    "auth-*",
    "id_*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".gitconfig",
    ".ssh",
    ".codex",
    ".gnupg",
    ".aws",
    ".kube",
    "cookies*",
    "*_history",
    ".pki",
    "*.gpg",
    "*.ovpn",
    "*.tfstate",
    "shadow.*",
    ".azure",
    "gcloud",
    "keyrings",
    "shadow",
    "shadow-",
    "gshadow",
    "gshadow-",
)
IDENTITY_REASON = "machine identity excluded"
TRANSFER_REASON = "private transfer artifact excluded"
# A previous transfer can contain unscreened state, command arguments and logs.
TRANSFER_ARTIFACTS = {
    "home.tar.zst",
    "home.tar.zst.sha256",
    "processes.txt",
    "pack.log",
    "facts.txt",
    "sha256.txt",
    "tar.err",
    "sha.err",
}


@functools.lru_cache(maxsize=8192)
def credential_name(name):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in CREDENTIAL)


def mount_points(root, unknown):
    mounts = {}
    try:
        for line in (root / "proc/self/mountinfo").read_bytes().splitlines():
            fields = line.split()

            def decode(value):
                return os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), value))

            separator = fields.index(b"-", 6)
            if len(fields) < separator + 4:
                raise ValueError
            mounts[decode(fields[4])] = (fields[2], decode(fields[3]), os.fsdecode(fields[separator + 1]))
    except (ValueError, OSError):
        unknown.add("mount boundaries unavailable")
    return mounts


def strictest(reasons):
    return next(
        (
            policy
            for policy in (IDENTITY_REASON, TRANSFER_REASON, "destination login preserved", "secret")
            if policy in reasons
        ),
        None,
    )


PROBE_BYTES = 16 << 10
PRIVATE_HEADER = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
LOGIN_FIELD = re.compile(
    rb'"(?:access_token|refresh_token|client_secret|private_key|api_key|password)"\s*:\s*"[^"\s]', re.I
)
LOGIN_ASSIGNMENT = re.compile(
    rb"(?mi)^\s*(?:export\s+)?(?:AWS_SECRET_ACCESS_KEY|[A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|REFRESH_TOKEN))\s*=\s*[^\s#$]"
)


def credential_prefix(data):
    prefix = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    return bool(
        PRIVATE_HEADER.match(prefix)
        or prefix.startswith(b"{")
        and LOGIN_FIELD.search(prefix)
        or b"\0" not in prefix
        and LOGIN_ASSIGNMENT.search(prefix)
    )


def regular_stream(path, info):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    stream = os.fdopen(fd, "rb")
    if not os.path.samestat(info, os.fstat(fd)):
        stream.close()
        raise OSError("file changed")
    return stream


def protected(name):
    parts = name.lower().split("/")
    if (
        runtime_name(name)
        or any(fnmatch.fnmatchcase(name, p) or name.startswith(p + "/") for p in IDENTITY)
        or LOCAL_STATE.intersection(parts)
    ):
        return IDENTITY_REASON
    if parts[-1] in TRANSFER_ARTIFACTS and parts[-2:-1] == ["xfer"]:
        return TRANSFER_REASON
    if name.endswith(("/.ssh/authorized_keys", "/.ssh/authorized_keys2")):
        return "destination login preserved"
    if any(
        fragment in name + "/"
        for fragment in ("/.local/share/tailscale/", "/.config/tailscale/", "/.local/state/tailscale/")
    ):
        return IDENTITY_REASON
    if (
        "/.config/gh/" in name + "/"
        or name.endswith(("/.git/config", "/.git/config.worktree", "/.gitmodules", "/.docker/config.json"))
        or any(credential_name(n) for n in parts)
    ):
        return "secret"


def managed_tree(name):
    parts = name.split("/")
    if {"site-packages", "dist-packages", "node_modules", "Cellar", "Caskroom"}.intersection(parts) or any(
        path in name + "/"
        for path in ("/.cargo/bin/", "/.cargo/registry/", "/.cargo/git/", "/.rustup/", "/.local/share/uv/tools/")
    ):
        return "restore through the package manager"
    if "/.local/share/containers/storage/" in name + "/":
        return "container storage needs an application backup"
    if name in {"/etc/passwd", "/etc/passwd-", "/etc/group", "/etc/group-"}:
        return "recreate accounts on the destination"
    return None


def disposition(path, info, name, owned, sums, unknown):
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        return "special file"
    if name.startswith(SYSTEM):
        if name not in owned:
            return "ownership unknown" if "dpkg ownership database" in unknown else "unowned by dpkg"
        if name in sums and stat.S_ISREG(info.st_mode):
            try:
                with regular_stream(path, info) as stream:
                    digest = hashlib.file_digest(stream, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
                return "differs from installed package" if digest != sums[name] else None
            except OSError:
                unknown.add(name)
        return "installed package has no verified checksum"
    return "present on source"


TAKE = {
    "installed package has no verified checksum",
    "present on source",
    "unowned by dpkg",
    "differs from installed package",
    "secret included by request",
}
# Account databases are rebuilt through account management on the reserved destination.
ACCOUNTS = {
    "/etc/passwd",
    "/etc/passwd-",
    "/etc/group",
    "/etc/group-",
    "/etc/shadow",
    "/etc/shadow-",
    "/etc/gshadow",
    "/etc/gshadow-",
}


def writer_paths(pid, selected, aliases):
    written = set()
    for fd in (pid / "fd").iterdir():
        try:
            name = os.readlink(fd)
            if aliases and name.startswith("/") and name not in selected:
                info = fd.stat()
                name = aliases.get((info.st_dev, info.st_ino))
            if name in selected:
                for line in (pid / "fdinfo" / fd.name).read_text().splitlines():
                    if line.startswith("flags:") and int(line.split()[1], 8) & os.O_ACCMODE:
                        written.add(name)
        except FileNotFoundError:
            continue
    try:
        with (pid / "maps").open(errors="replace") as mappings:
            for line in mappings:
                fields = line.rstrip("\n").split(maxsplit=5)
                if len(fields) != 6 or fields[1][1:2] != "w" or not fields[1].endswith("s"):
                    continue
                name = fields[5]
                if aliases and name not in selected and hasattr(os, "makedev"):
                    major, minor = fields[3].split(":")
                    device = os.makedev(int(major, 16), int(minor, 16))
                    name = aliases.get((device, int(fields[4])))
                if name in selected:
                    written.add(name)
    except FileNotFoundError:
        pass
    return written


def writers(root, rows, unknown, linked):
    selected = {
        r["path"]
        for r in rows
        if r["reason"] in TAKE
        and r["path"] not in ACCOUNTS
        and not r.get("plain_limit")
        and not managed_tree(r["path"])
        and r["kind"] == "file"
    }
    if not selected:
        return
    aliases = {key: name for key, names in linked.items() for name, _, _ in names if name in selected}
    pending = list((root / "proc").glob("[0-9]*"))
    for attempt in range(4):
        again = []
        for pid in pending:
            try:
                program = os.path.basename(os.readlink(pid / "exe"))
            except OSError:
                # Identity inspection reports inaccessible processes separately.
                continue
            try:
                paths = writer_paths(pid, selected, aliases)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ESRCH):
                    again.append(pid)
                    if attempt == 3:
                        unknown.add("writer inspection inaccessible for " + pid.name)
                continue
            if paths:
                again.append(pid)
                if attempt == 3:
                    unknown.update(f"{program} ({pid.name}) writing {path}" for path in paths)
        if not again or attempt == 3:
            return
        pending = again
        time.sleep(0.1)


def process_files(root, unknown, identity):
    found = []
    try:
        listen = listening_sockets(root / "proc/net")
        pending = list((root / "proc").iterdir())
        retries = defaultdict(int)
        for pid in pending:
            if not pid.name.isdecimal():
                continue
            try:
                program = os.path.basename(os.readlink(pid / "exe"))
                names = {}
                sockets = set()
                for fd in (pid / "fd").iterdir():
                    try:
                        target = os.readlink(fd)
                    except FileNotFoundError:
                        continue
                    if target.startswith("socket:["):
                        sockets.add(target[8:-1])
                    if target.startswith("/"):
                        try:
                            size = fd.stat().st_size
                        except OSError:
                            size = None
                        names[target] = size
                identity.process(pid, program, names, sockets, listen)
                if names:
                    found.append(
                        dict(
                            pid=int(pid.name),
                            program=program,
                            files=[dict(path=p, bytes=names[p]) for p in sorted(names)],
                        )
                    )
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno != errno.ESRCH and pid.exists():
                    if retries[pid] < 3:
                        retries[pid] += 1
                        pending.append(pid)
                    else:
                        unknown.add("process identity inaccessible for " + pid.name)
    except OSError:
        unknown.add("running programs and open files")
    return found


def login_ids():
    uid = getattr(os, "geteuid", lambda: None)()
    groups = set(getattr(os, "getgroups", list)())
    groups.add(getattr(os, "getegid", lambda: None)())
    return uid, groups


def owner_limit(info, uid, groups):
    if uid is None:
        return "login ownership unknown"
    if info.st_uid != uid:
        return "requires another owner"
    if info.st_gid not in groups:
        return "requires another group"
    return None


def inventory(root, *, run=query, privileged=False, with_secrets=False, compare=False, host_pins=(), unit_states=False):
    unknown = {BASELINE}
    mounts = mount_points(root, unknown)

    def ask(*args):
        value = run(*args)
        if value is None:
            unknown.add(" ".join(args[:2]))
        return value or ""

    owned, sums = package_files(root, unknown)
    users = accounts(root, "passwd", unknown)
    places = [*PLACES, "/var/lib/tailscale", "/var/lib/dhcp", "/var/lib/NetworkManager", "/var/lib/dbus"]
    initial_places = len(places)
    identity = IdentityScan(root, [(u["name"], u["home"]) for u in users], host_pins)
    processes = process_files(root, unknown, identity)
    linked = defaultdict(list)
    protected_targets = {}
    uid, groups = login_ids()
    for user in users:
        home = user["home"]
        if (
            1000 <= user["uid"] < 65534
            and home.startswith("/")
            and ".." not in home.split("/")
            and home != "/"
            and not any(home == p or home.startswith(p + "/") for p in places)
            and (root / home[1:]).is_dir()
        ):
            places.append(home)
    rows, crons = [], []
    logical = defaultdict(int)
    root_sizes = {}
    allocated = set()
    volumes = {}
    user_roots = {"/home", "/root", "/workspace", *places[initial_places:]}

    def excluded_mount(name, place):
        if name not in mounts:
            return False
        device, origin, kind = mounts[name]
        reason = "user files"
        if place not in user_roots or kind in {
            "proc",
            "sysfs",
            "devpts",
            "devtmpfs",
            "cgroup",
            "cgroup2",
            "securityfs",
            "debugfs",
            "tracefs",
            "autofs",
            "configfs",
            "mqueue",
            "bpf",
            "nsfs",
            "fusectl",
        }:
            reason = "system or external mount"
        else:
            for parent in PurePosixPath(name).parents:
                ancestor = parent.as_posix()
                if ancestor not in mounts:
                    continue
                dev, base, _ = mounts[ancestor]
                if dev == device and (
                    base == origin
                    or PurePosixPath(origin) in PurePosixPath(base).parents
                    or (
                        PurePosixPath(origin).is_relative_to(base)
                        and PurePosixPath(name).is_relative_to(parent / PurePosixPath(origin).relative_to(base))
                    )
                ):
                    reason = "recursive bind"
                    break
            if reason == "user files" and origin != "/" and name != "/workspace":
                reason = "external bind or subvolume"
        volumes[name] = dict(
            path=name, filesystem=kind, followed=reason == "user files", reason=reason, logical_bytes=0
        )
        return not volumes[name]["followed"]

    for place in places:
        top = root / place[1:]
        if top.resolve() != root.resolve() / place[1:]:
            unknown.add(place)
            continue
        if excluded_mount(place, place):
            rows.append(dict(path=place, bytes=0, kind="directory", reason="external mount excluded"))
            continue
        if not top.exists():
            continue

        total = root_sizes[place] = dict(files=0, logical_bytes=0, allocated_bytes=0)

        def missed(exc):
            unknown.add("/" + Path(exc.filename).relative_to(root).as_posix())

        for parent, dirs, files in os.walk(top, onerror=missed):
            base = Path(parent)
            if base.resolve() != root.resolve() / base.relative_to(root):
                missed(OSError(1, "redirect", str(base)))
                dirs.clear()
                continue
            for leaf in sorted([*files, *dirs]):
                path = base / leaf
                name = "/" + path.relative_to(root).as_posix()
                try:
                    info = path.lstat()
                    metadata = dict(owner=info.st_uid, group=info.st_gid, mode=stat.S_IMODE(info.st_mode))
                    if stat.S_ISREG(info.st_mode):
                        metadata["allocated_bytes"] = info.st_blocks * 512 if hasattr(info, "st_blocks") else None
                    if not privileged and (limit := owner_limit(info, uid, groups)):
                        metadata["plain_limit"] = limit
                    policy = protected(name) or managed_tree(name)
                    if identity.owned(name) or stat.S_ISSOCK(info.st_mode):
                        policy = IDENTITY_REASON
                    if stat.S_ISREG(info.st_mode) and (not policy or policy in ("secret", IDENTITY_REASON)):
                        try:
                            with regular_stream(path, info) as stream:
                                prefix = stream.read(PROBE_BYTES)
                            identity.inspect_file(name, prefix)
                            if identity.owned(name):
                                policy = IDENTITY_REASON
                            elif not policy and credential_prefix(prefix):
                                policy = "secret"
                        except OSError:
                            unknown.add(name)
                            policy = policy or "unreadable file excluded"
                    if stat.S_ISLNK(info.st_mode) and policy in (
                        IDENTITY_REASON,
                        TRANSFER_REASON,
                        "secret",
                        "destination login preserved",
                    ):
                        try:
                            target = path.resolve(strict=True).relative_to(root)
                        except (RuntimeError, ValueError, OSError):
                            unknown.add(name)
                        else:
                            target = "/" + target.as_posix().lstrip("/")
                            protected_targets[target] = strictest((policy, protected_targets.get(target)))
                    if leaf == "dot-bridge-clone" and base.name == ".cache":
                        policy = "private clone staging excluded"
                        if leaf in dirs:
                            dirs.remove(leaf)
                    if excluded_mount(name, place):
                        policy = "external mount excluded"
                        if leaf in dirs:
                            dirs.remove(leaf)
                    if stat.S_ISDIR(info.st_mode):
                        if policy == "secret" and name in owned:
                            policy = None  # Each child gets its own credential check.
                        if compare or policy or not name.startswith(SYSTEM) or name not in owned:
                            rows.append(
                                dict(
                                    **metadata,
                                    path=name,
                                    kind="directory",
                                    bytes=0,
                                    reason=policy
                                    or (
                                        "ownership unknown"
                                        if name.startswith(SYSTEM) and "dpkg ownership database" in unknown
                                        else "present on source"
                                    ),
                                )
                            )
                        continue
                    if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                        total["files"] += 1
                        inode = info.st_dev, info.st_ino
                        if inode not in allocated:
                            total["logical_bytes"] += info.st_size
                            if hasattr(info, "st_blocks"):
                                total["allocated_bytes"] += info.st_blocks * 512
                            else:
                                total["allocated_bytes"] = None
                            if info.st_nlink > 1:
                                allocated.add(inode)
                        parent = base
                        volume = volumes.get(name)
                        while parent != top:
                            folder = "/" + parent.relative_to(root).as_posix()
                            if not volume:
                                volume = volumes.get(folder)
                            logical[folder] += info.st_size
                            parent = parent.parent
                        if volume or (volume := volumes.get(place)):
                            volume["logical_bytes"] += info.st_size
                    reason = policy or disposition(path, info, name, owned, sums, unknown)
                    if policy == "secret" and name in owned and name in sums:
                        if disposition(path, info, name, owned, sums, unknown) is None:
                            reason = policy = None
                    if info.st_nlink > 1 and stat.S_ISREG(info.st_mode):
                        linked[info.st_dev, info.st_ino].append((name, policy, info.st_nlink))
                    if reason or compare:
                        rows.append(
                            dict(
                                **metadata,
                                path=name,
                                bytes=info.st_size,
                                reason=reason or "matches installed package",
                                kind="link" if stat.S_ISLNK(info.st_mode) else "file",
                            )
                        )
                    if name.startswith(("/etc/cron.", "/var/spool/cron/")) or name == "/etc/crontab":
                        crons.append(name)
                except OSError as exc:
                    missed(exc)
    listed = {row["path"] for row in rows}
    for name in sorted(identity.paths - listed):
        if name.startswith(("/dev/", "/proc/", "/sys/")):
            continue
        try:
            info = (root / name[1:]).lstat()
        except OSError:
            unknown.add(name)
            continue
        rows.append(
            dict(
                path=name,
                bytes=info.st_size,
                reason=IDENTITY_REASON,
                kind="directory" if stat.S_ISDIR(info.st_mode) else "file",
            )
        )
    identity.finish()
    overrides = {row["path"]: IDENTITY_REASON for row in rows if identity.owned(row["path"])}
    if protected_targets:
        for row in rows:
            name = row["path"]
            candidate = name
            policies = [overrides.get(name, row["reason"])]
            while candidate:
                policies.append(protected_targets.get(candidate))
                candidate = candidate.rpartition("/")[0]
            if reason := strictest(policies):
                overrides[name] = reason
    for aliases in linked.values():
        policies = {overrides.get(name, policy) for name, policy, _ in aliases}
        if IDENTITY_REASON in policies:
            reason = IDENTITY_REASON
        elif TRANSFER_REASON in policies:
            reason = TRANSFER_REASON
        elif "destination login preserved" in policies:
            reason = "destination login preserved"
        elif "secret" in policies:
            reason = "secret"
        else:
            if len(aliases) < aliases[0][2] and any(name.startswith("/workspace/") for name, _, _ in aliases):
                workspace = root_sizes["/workspace"]
                workspace["external_links"] = workspace.get("external_links", 0) + 1
            continue
        overrides.update((name, reason) for name, _, _ in aliases)
    secret_files = 0
    for row in rows:
        if row["kind"] == "directory":
            row["bytes"] = logical[row["path"]]
        reason = overrides.get(row["path"], row["reason"])
        if reason == "secret":
            secret_files += row["kind"] != "directory"
            reason = "secret included by request" if with_secrets else "secret excluded"
        row["reason"] = reason
    if compare:
        for row in rows:
            if row["reason"] in (
                IDENTITY_REASON,
                TRANSFER_REASON,
                "destination login preserved",
                "secret excluded",
                "secret included by request",
                "private clone staging excluded",
                "external mount excluded",
                "special file",
                "unreadable file excluded",
            ):
                continue
            path = root / row["path"][1:]
            try:
                initial = path.lstat()
                if stat.S_ISREG(initial.st_mode):
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                    with os.fdopen(os.open(path, flags), "rb") as stream:
                        if not os.path.samestat(initial, os.fstat(stream.fileno())):
                            raise OSError
                        contents = file_checksum(stream, initial)
                elif stat.S_ISLNK(initial.st_mode):
                    contents = os.readlink(path)
                elif stat.S_ISDIR(initial.st_mode):
                    contents = None
                else:
                    continue
                attrs = []
                if hasattr(os, "listxattr"):
                    for key in sorted(os.listxattr(path, follow_symlinks=False)):
                        attrs.append((key, hashlib.sha256(os.getxattr(path, key, follow_symlinks=False)).hexdigest()))
                aliases = linked.get((initial.st_dev, initial.st_ino), ())
                features = [
                    contents,
                    initial.st_mode,
                    initial.st_uid,
                    initial.st_gid,
                    attrs,
                    sorted(item[0] for item in aliases) if len(aliases) > 1 else [],
                ]
                now = path.lstat()
                if not os.path.samestat(initial, now) or now.st_ctime_ns != initial.st_ctime_ns:
                    raise OSError
                row["fingerprint"] = hashlib.sha256(json.dumps(features).encode("ascii")).hexdigest()
            except OSError:
                unknown.add(row["path"])
    units = set()
    enabled = []
    for options in [(), ("--user",)]:
        for line in ask(
            "systemctl", *options, "list-unit-files", "--state=enabled,enabled-runtime", "--no-legend", "--no-pager"
        ).splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] in ("enabled", "enabled-runtime"):
                units.add(parts[0])
                if unit_states:
                    enabled.append(["user" if options else "system", parts[1], parts[0]])
    containers = {}
    volume_bytes = {}
    login_uid = int(os.environ.get("SUDO_UID") or 0) if uid == 0 else uid
    engines = ["docker", "podman"]
    system_store = root / "var/lib/containers/storage"
    if uid == 0 and login_uid != 0 and system_store.is_dir():
        engines.append("podman_root")
    for engine in engines:
        tool = engine
        containers[engine] = {"containers": [], "images": [], "volumes": []}
        opts = []
        if engine == "docker":
            sockets = [root / "run/docker.sock", root / "var/run/docker.sock"]
            if hasattr(os, "geteuid"):
                sockets.append(root / f"run/user/{os.geteuid()}/docker.sock")
            sock = next((p for p in sockets if p.is_socket()), None)
            if not sock:
                if (root / "var/lib/docker").exists():
                    unknown.add("docker store without a running local socket")
                continue
            opts = ["--host", "unix://" + sock.as_posix()]
        elif engine == "podman_root":
            # query() runs bare podman as the original login. Inspect this store as root.
            tool, opts, stores = "env", ["podman", "--remote=false"], [system_store]
        else:
            # Listing a previously unused Podman store creates it. Probe only an existing login store.
            homes = [root / user["home"].lstrip("/") for user in users if user["uid"] == login_uid]
            stores = [home / ".local/share/containers/storage" for home in homes]
            if login_uid == 0:
                stores.append(system_store)
            if not any(store.is_dir() for store in stores):
                continue
            opts = ["--remote=false"]
        complete = True
        for key, args, fmt in [
            ("containers", ("ps", "-a", "--size"), "{{.ID}} {{.Names}} {{.Image}} {{.Size}}"),
            ("images", ("images", "--no-trunc"), "{{.ID}} {{.Repository}}:{{.Tag}} {{.Size}}"),
            ("volumes", ("volume", "ls"), "{{.Name}}"),
        ]:
            if engine != "docker" and key == "containers":
                args = (*args, "--external")  # Include working containers created by other storage users.
            data = run(tool, *opts, *args, "--format", fmt)
            if data is None:
                complete = False
                unknown.add(" ".join((engine, *opts, *args)[:2]))
            containers[engine][key] = (data or "").splitlines()
        if (
            engine != "docker"
            and complete
            and not containers[engine]["containers"]
            and not containers[engine]["volumes"]
        ):
            graph = ask(tool, *opts, "info", "--format", "{{.Store.GraphRoot}}").strip()
            if graph in {"/" + store.relative_to(root).as_posix() for store in stores}:
                if containers[engine]["images"]:
                    containers[engine]["graph"] = graph
                    volume_bytes[engine] = {}
                    continue
                for row in rows:
                    if row["reason"] == "container storage needs an application backup" and (
                        row["path"] + "/"
                    ).startswith(graph + "/"):
                        row["reason"] = "empty container storage excluded"
            elif engine == "podman_root":
                unknown.add("root container storage without a matching graph root")
        volume_bytes[engine] = volume_sizes(root, tool, opts, containers[engine]["volumes"], ask, mounts)
    writers(root, rows, unknown, linked)
    installed = packages(ask, unknown)
    apt_changes = (
        apt_image_changes(root, installed["apt"], unknown)
        if "apt-mark showmanual" not in unknown and "dpkg-query -W" not in unknown
        else None
    )
    return dict(
        schema="compute-clone-inventory/1",
        privileged=privileged,
        volume_sizes=volume_bytes,
        apt_image_changes=apt_changes,
        secret_files=secret_files,
        files=sorted(rows, key=lambda r: r["path"]),
        users=users,
        groups=accounts(root, "group", unknown),
        scope=sorted(places),
        root_sizes=root_sizes,
        mounts=sorted(volumes.values(), key=lambda row: row["path"]),
        runtime="Running processes, open file descriptors and mounted volumes need an application restart or backup.",
        outside_scope="Other filesystem locations and external mounts need a separate inventory.",
        packages=installed,
        package_scope="Package tools report this login's active environments. Lists can include image packages and dependencies.",
        units=sorted(units),
        **({"enabled_units": sorted(enabled)} if unit_states else {}),
        crontabs=sorted(crons),
        containers=containers,
        processes=processes,
        unknown=sorted(unknown),
        access="The destination needs root to preserve system ownership."
        if privileged
        else "Only paths writable by the destination login can be restored.",
    )


if __name__ == "__main__":
    print(
        json.dumps(
            inventory(
                Path("/"),
                with_secrets="--with-secrets" in sys.argv[1:],
                compare="--compare" in sys.argv[1:],
                host_pins=[arg for arg in sys.argv[1:] if arg.startswith("SHA256:")],
                privileged=getattr(os, "geteuid", lambda: 1)() == 0,
            )
        )
    )
