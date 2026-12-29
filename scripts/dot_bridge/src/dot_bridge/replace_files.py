# SPDX-License-Identifier: 0BSD
"""Run on a Linux lease. Stage a verified workspace tree and publish it without overwriting a competing tree."""

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


def stamp(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns, info.st_mtime_ns


class Changed(ValueError):
    """Somebody wrote while it was read. The next look can be whole."""


def unchanged(observed):
    try:
        same = all(stamp(path) == before for path, before in observed.items())
    except FileNotFoundError:
        same = False
    if not same:
        raise Changed("The source changed during inspection.")


class Unmovable(ValueError):
    """An entry that a copy cannot carry over. The person has to know which one."""

    def __init__(self, path, why):
        super().__init__(f"{path} {why}")
        self.path, self.why = str(path), why


def named(uid, gid):
    try:
        import grp
        import pwd
    except ImportError:  # A test on Windows. A lease has both.
        return f"{uid}:{gid}"
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = str(uid)
    try:
        return user + ":" + grp.getgrgid(gid).gr_name
    except KeyError:
        return f"{user}:{gid}"


def survey(root, exclude=(), *, whole=True):
    """Every entry that a copy would not bring over as it is: {"owner", "count", "entries", "tops", "services"}. No content is read.

    The new machine unpacks as the login user, so another owner or group can never arrive. `whole`: `root` is the
    workspace, else one entry of it. Below a folder with another owner the entries are counted and not listed, but the folder of a
    service is: Docker makes the folders above the data of a database as root, and a chown of those would break it."""
    me = os.getuid(), os.getgid()
    entries, tops, services, count, sizes = [], [], [], 0, {}
    stack = (
        [(p, False) for p in sorted(root.iterdir(), reverse=True) if p.name not in exclude]
        if whole
        else [(root, False)]
    )
    while stack:
        path, inside = stack.pop()
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue  # The sums tell about a change of that moment.
        folder, link = stat.S_ISDIR(info.st_mode), stat.S_ISLNK(info.st_mode)
        if whole and stat.S_ISREG(info.st_mode):
            name = path.relative_to(root).parts[0]
            sizes[name] = sizes.get(name, 0) + info.st_size
        why = []
        if not (folder or link or stat.S_ISREG(info.st_mode)):
            why.append(("special", "is a socket, a pipe or a device"))
        if not link and info.st_mode & 0o7000:
            why.append(("bits", "has a setuid, setgid or sticky bit"))
        try:
            if os.listxattr(path, follow_symlinks=False):
                why.append(("lists", "has an access list or extended attributes"))
        except OSError:
            pass  # The file system knows none, or the entry is gone.
        foreign = (info.st_uid, info.st_gid) != me
        if foreign:
            # A program of its own user, such as a database in a container, needs its owner. Root's files mostly do not.
            kind = "owner" if info.st_uid in (0, me[0]) else "service"
            why.append((kind, "belongs to " + named(info.st_uid, info.st_gid)))
            if kind == "service" and inside != kind:
                services.append(str(path))
                inside = False
        elif (
            folder
            and not os.access(path, os.R_OK | os.X_OK)
            or stat.S_ISREG(info.st_mode)
            and not os.access(path, os.R_OK)
        ):
            why.append(("unreadable", "cannot be read"))
        elif folder and (path.parent == root if whole else path == root) and not os.access(path, os.W_OK):
            why.append(("fixed", "is a read-only folder directly in /workspace, which cannot be put in place"))
        if why:
            count += 1
            if not inside or any(kind not in ("owner", "service") for kind, _ in why):
                entries.append(
                    dict(path=str(path), kinds=[kind for kind, _ in why], why=" and ".join(text for _, text in why))
                )
            top = str(path if not whole else root / path.relative_to(root).parts[0])
            if foreign and kind == "owner" and top not in tops:
                tops.append(top)
        if folder:
            try:
                below = kind if foreign else inside
                stack += [(child, below) for child in sorted(path.iterdir(), reverse=True)]
            except OSError:
                pass  # Named above: such a folder has another owner or cannot be read.
    disk = shutil.disk_usage(root)
    return dict(
        size=sum(sizes.values()),
        largest=max(sizes.items(), key=lambda item: item[1], default=("", 0)),
        disk=[disk.total, disk.free],
        owner=named(*me),
        count=count,
        entries=entries[:20],
        listed=len(entries),
        tops=tops[:20],
        services=services[:200],
        services_left=len(services[200:]),
    )


def digest(root, observed=None, *, ignored=()):
    """Content, mode and owner of a tree. A symbolic link counts by its text and is never followed. Names of one file
    that are hard links count as files of their own, which is what the copy makes of them."""
    local = observed is None
    if local:
        observed = {}
    result = hashlib.sha256()

    def visit(path):
        info = path.lstat()
        observed[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns, info.st_mtime_ns)
        directory, link = stat.S_ISDIR(info.st_mode), stat.S_ISLNK(info.st_mode)
        if not (directory or link or stat.S_ISREG(info.st_mode)):
            raise Unmovable(path, "is a socket, a pipe or a device")
        if info.st_mode & 0o7000 or os.listxattr(path, follow_symlinks=False):
            raise Unmovable(path, "has special permissions")
        content = "link:" + os.fsencode(os.readlink(path)).hex() if link else ""
        if not directory and not link:
            with path.open("rb") as stream:
                content = hashlib.file_digest(stream, "sha256").hexdigest()
        entry = [str(path.relative_to(root)), info.st_mode, info.st_uid, info.st_gid, content]
        result.update(json.dumps(entry).encode() + b"\n")
        if directory:
            for child in sorted(path.iterdir()):
                if child not in ignored:
                    visit(child)

    visit(root)
    if local:
        unchanged(observed)
    return result.hexdigest()


def inventory(root, exclude=(), selected=(), *, additions=()):
    ignored = {root / relative for relative in additions}
    observed = {root: stamp(root)}
    entries = {
        p.name: digest(p, observed, ignored=ignored)
        for p in sorted(root.iterdir())
        if p not in ignored and p.name not in exclude and (not selected or p.name in selected)
    }
    unchanged(observed)
    return entries


class Archive(tarfile.TarFile):
    def gettarinfo(self, *args, **kwargs):
        self.inodes.clear()  # Else a second hard link has no content of its own in the archive.
        return super().gettarinfo(*args, **kwargs)


def pack(root, archive, expected):
    if found := survey(root, whole=False)["entries"]:
        raise Unmovable(found[0]["path"], found[0]["why"])
    if digest(root) != expected:
        raise Changed("The source changed before copy.")
    with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
        staging = Path(folder) / "archive"
        with Archive.open(staging, mode="w") as tar:
            tar.add(root, arcname="tree")
        os.replace(staging, archive)


def publish(tree, target):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(tree), -100, os.fsencode(target), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def empty_outputs(path):
    return path.name == "outputs" and not path.is_symlink() and path.is_dir() and not any(path.iterdir())


def install(target, archive, expected):
    placeholder = empty_outputs(target)
    if not placeholder and os.path.lexists(target):
        if digest(target) != expected:
            raise ValueError("Destination conflict. Both trees were kept.")
        return
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        links = []
        with tarfile.open(archive, mode="r:") as tar:

            def checked(member, destination):
                path = PurePosixPath(member.name)
                if (
                    not path.parts
                    or path.parts[0] != "tree"
                    or ".." in path.parts
                    or not (member.isfile() or member.isdir() or member.issym())
                    or member.mode & 0o7000
                ):
                    raise ValueError("Unsupported archive entry.")
                if member.issym():
                    links.append(member)
                    return None
                safe = tarfile.data_filter(member, destination)
                return safe.replace(mode=member.mode & 0o777, uid=None, gid=None, uname=None, gname=None)

            tar.extractall(folder, filter=checked)
        # After every file, so none is ever written through a link, wherever it points.
        for member in links:
            place = Path(folder) / member.name
            times = place.parent.stat()
            mode = stat.S_IMODE(times.st_mode)
            if not mode & stat.S_IWUSR:  # The folder has its final mode already.
                os.chmod(place.parent, mode | stat.S_IWUSR)
            os.symlink(member.linkname, place)
            if not mode & stat.S_IWUSR:
                os.chmod(place.parent, mode)
            os.utime(place, (member.mtime, member.mtime), follow_symlinks=False)
            if place.parent != Path(folder):
                os.utime(place.parent, ns=(times.st_atime_ns, times.st_mtime_ns))
        tree = Path(folder) / "tree"
        if digest(tree) != expected:
            raise ValueError("The copied content or permissions changed.")
        if placeholder:
            # Admission creates this directory. Linux rename of a directory refuses
            # any nonempty destination, even a file created after our last check.
            if (
                not tree.is_dir()
                or not empty_outputs(target)
                or digest(target) != digest(tree, ignored=set(tree.iterdir()))
            ):
                raise ValueError("Destination conflict. Both trees were kept.")
            os.rename(tree, target)
        else:
            publish(tree, target)


def in_use(path, proc=Path("/proc")):
    """If a program that this user can look into works in the entry: its folder, its program or an open file."""
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            places = [process / "cwd", process / "exe", *(process / "fd").iterdir()]
        except OSError:
            continue
        for place in places:
            try:
                if Path(os.readlink(place)).is_relative_to(path):
                    return True
            except OSError:
                continue
    return False


def older(folder, name):
    """Where the earlier copy of an entry waits until the newer one has arrived."""
    return folder / ("older-" + hashlib.sha256(os.fsencode(name)).hexdigest()[:24])


def forget(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def back(root, folder, name):
    """Put a waiting entry back into the workspace, beside one that has its name by now. Returns the name it has there."""
    waiting = older(folder, name)
    if not os.path.lexists(waiting):
        return None
    free, number = name, 1
    while os.path.lexists(root / free):
        free, number = name + ".before-swap" + (f"-{number}" if number > 1 else ""), number + 1
    os.rename(waiting, root / free)
    return free


def aside(path, folder):
    """Rename what the setup of a new machine made, so that the entry of the source can take its place."""
    if in_use(path):
        return False
    number = 1
    while os.path.lexists(target := folder / f"setup-{number}"):
        number += 1
    os.rename(path, target)
    return True


def batch_folder(ident):
    folder = Path.home() / ".cache" / "dot-bridge" / ("replace-" + ident)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("The staging directory is not private.")
    return folder


def archive_stamp(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("Unexpected staging file.")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def remember_archive(path):
    receipt = path.with_suffix(".receipt")
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "receipt"
        temp.write_text(json.dumps(archive_stamp(path)))
        os.replace(temp, receipt)


def release_archive(path):
    receipt = path.with_suffix(".receipt")
    if os.path.lexists(path):
        if not receipt.is_file() or receipt.is_symlink() or json.loads(receipt.read_text()) != archive_stamp(path):
            raise ValueError("The staging file changed after verification.")
        path.unlink()
    receipt.unlink(missing_ok=True)


def git_receipt(root):
    """Check every repository against its own object database. Only reference digests leave the lease."""
    env = {"PATH": os.defpath, "LC_ALL": "C"}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
    )
    results = {}

    def unreadable(error):
        raise error

    for folder, dirs, files in os.walk(root, onerror=unreadable):
        place = Path(folder)
        marker = place / ".git"
        if ".git" in dirs:
            dirs.remove(".git")
            db = marker
        elif ".git" in files:
            line = marker.read_text().strip()
            if not line.startswith("gitdir: "):
                raise ValueError("Invalid repository link.")
            db = (place / line[8:]).resolve()
        elif "HEAD" in files and {"refs", "objects"} <= set(dirs):
            db = place
            dirs.clear()
        else:
            continue
        if (
            not db.resolve().is_relative_to(root.resolve())
            or not db.is_dir()
            or any(
                (db / key).exists()
                for key in ("commondir", "worktrees", "objects/info/alternates", "objects/info/http-alternates")
            )
        ):
            raise ValueError("A repository depends on another worktree or object database.")
        git = [
            shutil.which("git") or "git",
            "--no-replace-objects",
            "--git-dir=" + str(db),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
        ]
        subprocess.run(
            [*git, "fsck", "--full", "--no-dangling"],
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
        refs = subprocess.check_output(
            [*git, "for-each-ref", "--format=%(refname) %(objectname)"], env=env, stderr=subprocess.DEVNULL, timeout=30
        )
        results[place.relative_to(root).as_posix()] = hashlib.sha256(refs).hexdigest()
    return results


def first_missing(root, relative):
    """A trial may create an output directory which never belonged to the source tree."""
    path = root
    for part in PurePosixPath(relative).parts:
        if part in ("/", ".", ".."):
            raise ValueError("Invalid trial output path.")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path.relative_to(root).as_posix()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("Trial output has a linked source path.")
    return None


NESTED_MOUNT = 42  # Only the PC reads it, never a user.
CANNOT_MOVE = 43  # The same. The path and the reason stand in the output.
CHANGED = 44  # The same.

# The bridge keeps these for one machine (guest_kit/save_rules.py, RUNTIME_WORK). Two machines never have the same.
OWN = (".dot-bridge-lease", ".dot-bridge-setup.json", ".dot-bridge-setup", "compute-guest-in")


class NestedMount(ValueError):
    pass


def main(verb, ident, disk_kind, disk, *args):
    if not re.fullmatch("[a-f0-9]{24}", ident):
        raise ValueError("Invalid replacement identity.")
    root = Path("/workspace")
    marker = Path("/etc/machine-id") if disk_kind == "machine_id" else root / ".dot-bridge-lease"
    if marker.is_symlink() or marker.read_text().strip() != disk or not disk:
        raise ValueError("Disk identity changed.")
    # A bind mount can have the same device number as the files it hides.
    if verb in ("survey", "inventory", "recovered", "pack", "install"):
        mounts = Path("/proc/self/mountinfo").read_bytes().splitlines()
        if not mounts or any(len(line.split()) < 6 for line in mounts):
            raise ValueError("Incomplete mount inventory.")
        if root.is_symlink() or any(line.split()[4].startswith(b"/workspace/") for line in mounts):
            raise NestedMount("A workspace mount or redirect can hide local files.")
    if verb == "survey":
        return survey(root, OWN)
    if verb == "empty_outputs":
        return empty_outputs(root / "outputs")
    if verb == "repos":
        return git_receipt(root)
    if verb == "inventory":
        if args:
            if any(Path(n).name != n or n in ("", ".", "..", ".dot-bridge-lease") for n in args):
                raise ValueError("Invalid trial input.")
            return inventory(root, selected=args)
        return inventory(root, exclude=OWN)
    if verb == "recovered":
        if any(not n or n.startswith("/") or ".." in PurePosixPath(n).parts for n in args):
            raise ValueError("Invalid trial output.")
        return inventory(root, exclude=OWN, additions=args)
    if verb == "missing":
        return first_missing(root, args[0])
    if verb == "expect":
        path = root / args[0]
        if root not in path.resolve().parents or not path.is_file():
            raise ValueError("Expected trial output is missing.")
        return digest(path)
    if verb == "setup":
        directory = root / ".dot-bridge-setup" / args[0]
        if not re.fullmatch("[a-f0-9]{64}", args[0]) or directory.is_symlink() or directory.parent.is_symlink():
            raise ValueError("Invalid setup directory.")
        paths = list(directory.iterdir())
        if len(paths) != 1 or paths[0].is_symlink() or not paths[0].is_file():
            raise ValueError("Cannot identify the original setup script.")
        return str(paths[0])
    if verb in ("aside", "forget", "back"):
        # With sudo on a guest: a setup can make folders as root, and only root moves those.
        import pwd

        home = Path(pwd.getpwuid(int(os.environ.get("SUDO_UID", os.getuid()))).pw_dir)
        folder = home / ".cache" / "dot-bridge" / ("replace-" + ident)  # The step before made it, as the login user.
        if Path(args[0]).name != args[0] or args[0] in ("", ".", "..", *OWN) or not folder.is_dir():
            raise ValueError("Invalid workspace entry.")
        waiting = older(folder, args[0])
        if verb == "back":
            return back(root, folder, args[0])
        if verb == "forget":
            forget(waiting)
            return True
        if args[1:] != ("own",):
            return aside(root / args[0], folder)
        # An earlier copy of the replacement itself. The source can end before the newer one is here, so it waits.
        if in_use(root / args[0]):
            return False
        forget(waiting)  # Of a try before that. The entry itself is newer.
        os.rename(root / args[0], waiting)
        return True
    name, expected = args
    if Path(name).name != name or name in ("", ".", "..") or not re.fullmatch("[a-f0-9]{64}", expected):
        raise ValueError("Invalid workspace entry.")
    archive = batch_folder(ident) / (expected + ".tar")
    if verb == "pack":
        pack(root / name, archive, expected)
        remember_archive(archive)
    elif verb == "install":
        remember_archive(archive)
        install(root / name, archive, expected)
    elif verb == "release":
        release_archive(archive)
    elif verb != "stage":
        raise ValueError("Unknown replacement step.")
    return str(archive)


if __name__ == "__main__":
    try:
        print(json.dumps(main(*sys.argv[1:])))
    except NestedMount:
        sys.exit(NESTED_MOUNT)
    except Unmovable as exc:
        print(json.dumps({"path": exc.path, "why": exc.why}))
        sys.exit(CANNOT_MOVE)
    except (Changed, FileNotFoundError):  # A file that went away between two looks is such a change.
        sys.exit(CHANGED if sys.argv[1] in ("inventory", "pack") else 1)
    except (ValueError, OSError, tarfile.TarError, subprocess.SubprocessError):
        sys.exit(1)
