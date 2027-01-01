# SPDX-License-Identifier: 0BSD
"""Keep each user entry whole under its own name in /workspace on the source or the named winner.
Verify the incoming tree beside the destination. Publish in one rename. Only then discard the superseded tree.
"""

import ctypes
import errno
import hashlib
import json
import mmap
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath


# The PC includes the repository check in the guest script only for a repos request.
if __package__:
    from .replace_repos import git_receipt
elif sys.argv[1:2] == ["repos"] and "git_receipt" not in globals():
    from replace_repos import git_receipt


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


def privileged():
    return getattr(os, "geteuid", lambda: -1)() == 0 and "SUDO_UID" in os.environ


def login_uid():
    return int(os.environ["SUDO_UID"]) if privileged() and "SUDO_UID" in os.environ else os.getuid()


def attributes(path):
    return {
        key: os.getxattr(path, key, follow_symlinks=False).hex()
        for key in sorted(os.listxattr(path, follow_symlinks=False))
    }


def inspection_fd(path, flags):
    """Reading a user's file to verify a transfer should preserve its access time when the filesystem allows it."""
    noatime = getattr(os, "O_NOATIME", 0)
    if noatime:
        try:
            return os.open(path, flags | noatime)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EINVAL, errno.EOPNOTSUPP):
                raise
    return os.open(path, flags)


def check_flags(path, fd):
    if sys.platform != "linux":
        return
    import fcntl

    # FS_IOC_GETFLAGS encodes sizeof(long) but returns an int. Ignore storage details such as extents.
    try:
        raw = fcntl.ioctl(fd, 0x80006601 | (ctypes.sizeof(ctypes.c_long) << 16), bytes(4))
    except OSError as exc:
        if exc.errno in (errno.ENOTTY, errno.EOPNOTSUPP):
            return
        raise
    # User flags including journal data, no compression, verity, no-COW, DAX, project inheritance and case folding.
    # fscrypt exposes plaintext to a reader with the key. A tar entry cannot carry that encryption policy.
    flags = int.from_bytes(raw, sys.byteorder) & (0x6293C4FF | 0x800)
    if flags:
        raise Unmovable(path, f"has chattr flags (0x{flags:x}) the copy cannot preserve. Check them with lsattr -d")


def children(path, *, verify=False):
    if not hasattr(os, "O_NOATIME") or os.listdir not in os.supports_fd:
        return path.iterdir()
    fd = inspection_fd(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if verify:
            check_flags(path, fd)
        names = os.listdir(fd)
    finally:
        os.close(fd)
    return (path / name for name in names)


def survey(root, exclude=(), *, whole=True):
    """Every entry that a copy would not bring over as it is: {"owner", "count", "entries", "tops", "services"}. No content is read.

    Without passwordless sudo, files must be reproducible by the login user. `whole`: `root` is the
    workspace, else one entry of it. Below a folder with another owner the entries are counted and not listed, but the folder of a
    service is: Docker makes the folders above the data of a database as root, and a chown of those would break it."""
    if __package__:
        from .copy_policy import machine_state, pid_or_port
    elif "machine_state" in globals():
        machine_state, pid_or_port = globals()["machine_state"], globals()["pid_or_port"]
    else:
        from copy_policy import machine_state, pid_or_port

    elevated = privileged()
    me = os.getuid(), os.getgid()
    linked = {}
    entries, tops, services, count, sizes = [], [], [], 0, {}
    stack = (
        [(p, False) for p in sorted(children(root), reverse=True) if p.name not in exclude]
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
        if stat.S_ISREG(info.st_mode):
            top = path.relative_to(root).parts[0] if whole else root.name
            first = True
            if info.st_nlink > 1:
                key = top, info.st_dev, info.st_ino
                first = key not in linked
                linked[key] = linked.get(key, info.st_nlink) - 1
            if whole and first:
                sizes[top] = sizes.get(top, 0) + info.st_size
        why = []
        if machine_state(path) or not folder and pid_or_port(path.name):
            why.append(("machine_state", "is machine state excluded from file copies"))
        if not (folder or link or stat.S_ISREG(info.st_mode)):
            why.append(("special", "is a socket, a pipe or a device"))
        if not elevated and not link and info.st_mode & 0o7000:
            why.append(("bits", "has a setuid, setgid or sticky bit"))
        try:
            if not elevated and os.listxattr(path, follow_symlinks=False):
                why.append(("lists", "has an access list or extended attributes"))
        except OSError:
            pass  # The file system knows none, or the entry is gone.
        foreign = not elevated and (info.st_uid, info.st_gid) != me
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
        # The owner and access checks already explain entries that cannot be opened.
        if not why and sys.platform == "linux" and hasattr(os, "O_NOFOLLOW") and not link:
            try:
                fd = inspection_fd(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    check_flags(path, fd)
                finally:
                    os.close(fd)
            except Unmovable as exc:
                why.append(("flags", exc.why))
            except OSError:
                why.append(("flags", "could not be checked for chattr flags. Check it with lsattr -d"))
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
                stack += [(child, below) for child in sorted(children(path), reverse=True)]
            except OSError:
                pass  # Named above: such a folder has another owner or cannot be read.
    disk = shutil.disk_usage(root)
    return dict(
        writable_root=whole and os.access(root, os.W_OK | os.X_OK),
        size=sum(sizes.values()),
        external_links=sum(n > 0 for n in linked.values()),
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


def index_digest(data, database):
    """Ignore the cached ctime and mtime of Git index entries. Keep flags, paths, stages and extensions."""
    if data[:4] != b"DIRC" or len(data) < 12:
        return None
    version = int.from_bytes(data[4:8], "big")
    if version not in (2, 3, 4):
        return None
    # With index.skipHash the trailer is zero-filled. Ask Git for the OID width instead of guessing.
    if data[-20:] == bytes(20):
        try:
            fmt = subprocess.check_output(
                ["git", "--git-dir", str(database), "rev-parse", "--show-object-format"],
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            return None
        size = {b"sha1": 20, b"sha256": 32}.get(fmt)
        if not size or data[-size:] != bytes(size):
            return None
        payload = memoryview(data)[:-size]
    else:
        for algorithm in (hashlib.sha1, hashlib.sha256):
            size = algorithm().digest_size
            payload = memoryview(data)[:-size]
            if algorithm(payload).digest() == data[-size:]:
                break
        else:
            return None
    result = hashlib.sha256()
    pos = 12
    result.update(payload[:pos])
    for _ in range(int.from_bytes(data[8:12], "big")):
        start = pos
        flags = pos + 40 + size
        pos = flags + 2
        if pos > len(payload):
            return None
        if data[flags] & 0x40:
            pos += 2  # Extended flags.
        if version == 4:
            while pos < len(payload) and data[pos] & 0x80:
                pos += 1
            pos += 1  # Prefix compression length.
        end = data.find(b"\0", pos, len(payload))
        if end < 0:
            return None
        pos = end + 1
        if version < 4:
            pos += (start - pos) % 8
        if pos > len(payload):
            return None
        result.update(payload[start + 16 : pos])
    result.update(payload[pos:])
    return result.hexdigest()


def digest(root, observed=None, *, ignored=(), entries=None):
    """Verify contents, metadata and hard-link relationships. A symbolic link counts by its own text."""
    local = observed is None
    if local:
        observed = {}
    result = hashlib.sha256()
    links = {}

    def visit(path):
        info = path.lstat()
        observed[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns, info.st_mtime_ns)
        directory, link = stat.S_ISDIR(info.st_mode), stat.S_ISLNK(info.st_mode)
        if not (directory or link or stat.S_ISREG(info.st_mode)):
            raise Unmovable(path, "is a socket, a pipe or a device")
        attrs = attributes(path) if privileged() else {}
        if not privileged() and (info.st_mode & 0o7000 or os.listxattr(path, follow_symlinks=False)):
            raise Unmovable(path, "has special permissions")
        content = "link:" + os.fsencode(os.readlink(path)).hex() if link else ""
        index = None
        if not directory and not link:
            key = info.st_dev, info.st_ino
            if info.st_nlink > 1 and key in links:
                content = ["hardlink", links[key]]
            else:
                with open(path, "rb", opener=inspection_fd) as stream:
                    check_flags(path, stream.fileno())
                    if (
                        entries is not None
                        and info.st_size >= 32
                        and path.name == "index"
                        and (path.parent / "HEAD").is_file()
                        and (path.parent.name == ".git" or (path.parent / "objects").is_dir())
                    ):
                        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                            content = hashlib.sha256(data).hexdigest()
                            index = index_digest(data, path.parent)
                    else:
                        content = hashlib.file_digest(stream, "sha256").hexdigest()
                if info.st_nlink > 1:
                    links[key] = path.relative_to(root).as_posix()
        entry = [str(path.relative_to(root)), info.st_mode, info.st_uid, info.st_gid, content]
        if not directory:
            entry.append(info.st_mtime_ns)
        if attrs:
            entry.append(attrs)
        encoded = json.dumps(entry).encode()
        result.update(encoded + b"\n")
        if entries is not None:
            if index is not None:
                entry[4:6] = [["git-index", index]]  # Atomic index refresh also changes the index file's own mtime.
                encoded = json.dumps(entry).encode()
            entries[path.relative_to(root.parent).as_posix()] = hashlib.sha256(encoded).hexdigest()
        if directory:
            for child in sorted(children(path, verify=True)):
                if child not in ignored:
                    visit(child)

    visit(root)
    if local:
        unchanged(observed)
    return result.hexdigest()


def inventory(root, exclude=(), selected=(), *, additions=(), entries=None):
    ignored = {root / relative for relative in additions}
    observed = {root: stamp(root)}
    entries = {
        p.name: digest(p, observed, ignored=ignored, entries=entries)
        for p in sorted(children(root))
        if p not in ignored and p.name not in exclude and (not selected or p.name in selected)
    }
    unchanged(observed)
    return entries


def save_baseline(root, manifest, notice=None, proof=None):
    entries = {}
    files = inventory(root, exclude=OWN, entries=entries)
    if notice and files.get(MOVE_NOTICE) == notice:
        entries.pop(MOVE_NOTICE)
    encoded = write_receipt(manifest, entries)
    if proof == "receipt":
        return dict(files=files, manifest=hashlib.sha256(encoded).hexdigest())
    return files


def changed_paths(root, manifest, selected=(), notice=None):
    before = json.loads(manifest.read_text())
    after = {}
    files = inventory(root, exclude=OWN, selected=selected, entries=after)
    if notice and files.get(MOVE_NOTICE) == notice:
        after.pop(MOVE_NOTICE, None)
    return sorted(
        name
        for name in before.keys() | after.keys()
        if (not selected or name.split("/", 1)[0] in selected) and before.get(name) != after.get(name)
    )


def retirement_changes(root, manifest, expected, notice):
    """Compare this disk to the entry hashes verified at handover, including changes below a copied folder."""
    try:
        encoded = manifest.read_bytes()
    except OSError:
        encoded = None
    if encoded is None or hashlib.sha256(encoded).hexdigest() != expected:
        # Cache cleanup cannot erase the verified top-level hashes held on the operator's PC.
        return dict(files=inventory(root, exclude=OWN))
    before = json.loads(encoded)
    after = {}
    files = inventory(root, exclude=OWN, entries=after)
    if notice and files.get(MOVE_NOTICE) == notice:
        after.pop(MOVE_NOTICE, None)
        files.pop(MOVE_NOTICE)
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    tops = {name.split("/", 1)[0] for name in changed}
    sources = [name for name in changed if name in after]
    # Preserve a whole repository when a ref or a staged object changed. A folder can also cover many late files.
    if len(changed) > 3 or any(
        ".git" in name.split("/")
        or (name.split("/", 1)[0] + "/HEAD") in after
        or ("/" in name and (root / name).is_symlink())
        for name in sources
    ):
        sources = sorted({name.split("/", 1)[0] for name in sources})
    return dict(changed=changed, sources=sources, copied=sorted(files.keys() - tops))


class ExtentReader:
    """Present consecutive archive bytes from the allocated ranges of one sparse file."""

    def __init__(self, stream, extents):
        self.stream = stream
        self.extents = iter(extents)
        self.remaining = 0

    def read(self, size):
        chunks = []
        while size:
            if not self.remaining:
                extent = next(self.extents, None)
                if extent is None:
                    break
                offset, self.remaining = extent
                self.stream.seek(offset)
            count = min(self.remaining, size)
            data = self.stream.read(count)
            if len(data) != count:
                raise Changed("The source changed during copy.")
            chunks.append(data)
            self.remaining -= count
            size -= count
        return b"".join(chunks)


class Archive(tarfile.TarFile):
    def gettarinfo(self, name=None, arcname=None, fileobj=None):
        member = super().gettarinfo(name, arcname, fileobj)
        info = os.lstat(name)
        member.pax_headers.update(atime_ns=str(info.st_atime_ns), mtime_ns=str(info.st_mtime_ns))
        if privileged() and (attrs := attributes(name)):
            member.pax_headers["dot_bridge.xattrs"] = json.dumps(attrs)
        return member

    def addfile(self, member, fileobj=None):
        if fileobj is not None:
            info = os.fstat(fileobj.fileno())
            if getattr(info, "st_blocks", float("inf")) * 512 < member.size:
                if __package__:
                    from .compute_clone_sparse import data_extents as extents_of
                elif "data_extents" in globals():  # The inline guest program includes the extent reader.
                    extents_of = globals()["data_extents"]
                else:
                    from compute_clone_sparse import data_extents as extents_of

                extents = extents_of(fileobj, member.size)
                if extents is not None:
                    member.pax_headers["GNU.sparse.size"] = str(member.size)
                    member.pax_headers["GNU.sparse.map"] = ",".join(str(n) for pair in extents for n in pair) or "0,0"
                    member.size = sum(size for _, size in extents)
                    fileobj = ExtentReader(fileobj, extents)
        return super().addfile(member, fileobj)


def pack(root, archive, expected):
    if found := survey(root, whole=False)["entries"]:
        raise Unmovable(found[0]["path"], found[0]["why"])
    observed = {}
    if digest(root, observed) != expected:
        raise Changed("The source changed before copy.")
    with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
        staging = Path(folder) / "archive"
        try:
            with Archive.open(staging, mode="w") as tar:
                tar.add(root, arcname="tree")
        finally:
            unchanged(observed)
        if privileged():
            os.chown(staging, login_uid(), -1)
            staging.chmod(0o600)
        os.replace(staging, archive)


class DisplacedChanged(ValueError):
    def __init__(self, path):
        self.path = path
        super().__init__("Workspace changed during publication. Both entries were kept.")


class PublishRefused(OSError):
    """The filesystem could not publish the verified entry atomically."""


def publish(tree, target, exchange=False):
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise PublishRefused(errno.ENOSYS, "Atomic workspace publication is unavailable.")
    if rename(-100, os.fsencode(tree), -100, os.fsencode(target), 2 if exchange else 1):
        error = ctypes.get_errno()
        raise PublishRefused(error, os.strerror(error))


MOVE_NOTICE = "MOVED-TO-THE-NEW-MACHINE.txt"


def move_notice(root, destination):
    if not re.fullmatch(r"env-[a-f0-9]{32}", destination):
        raise ValueError("Invalid destination handle.")
    target = root / MOVE_NOTICE
    with tempfile.TemporaryDirectory(dir=root) as folder:
        ready = Path(folder) / "notice"
        ready.write_text(
            f"Replacement destination: dot_bridge compute ssh {destination}. Check compute list for the current name.\n",
            encoding="ascii",
        )
        ready.chmod(0o644)
        expected = digest(ready)
        try:
            os.link(ready, target)
        except FileExistsError:
            # The earlier notice has its original publication time.
            info = target.lstat()
            os.utime(ready, ns=(info.st_atime_ns, info.st_mtime_ns))
            expected = digest(ready)
            if digest(target) != expected:
                raise ValueError("The move notice name is occupied. Preserve the existing entry.")
        return expected


def empty_outputs(path):
    return path.name == "outputs" and not path.is_symlink() and path.is_dir() and not any(path.iterdir())


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable(path, text, *, owner=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        try:
            if owner is not None:
                os.fchown(stream.fileno(), owner, -1)
            stream.write(text.encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, path)
            sync_directory(path.parent)
        finally:
            Path(stream.name).unlink(missing_ok=True)


def exchange_state():
    # Never run code from a login-writable directory with sudo.
    if privileged():
        return Path("/var/lib/dot-bridge-exchange")
    return Path.home() / ".local/state/dot-bridge-cloud-worker/exchange"


@contextmanager
def exchange_lock(state):
    import fcntl  # Only the Linux installer and recovery program take this lock.

    fd = os.open(state, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("Unsafe exchange journal directory.")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def settled(intent, folder):
    # Make the chosen names durable before allowing any deletion.
    sync_directory(folder)
    sync_directory(folder.parent)
    intent.unlink()
    sync_directory(intent.parent)


def undo_pending(intent):
    """Undo an uncommitted exchange. Never delete an inode, even on an unrelated login."""
    if not intent.exists():
        return
    record = json.loads(intent.read_text())
    root = Path("/workspace")
    folder, name = record["folder"], record["name"]
    if (
        not re.fullmatch(r"dot-bridge-incoming-[a-z0-9_]+", folder)
        or not name
        or name in (".", "..", folder)
        or Path(name).name != name
        or list(stamp(root)[:2]) != record["root"]
    ):
        raise ValueError("The workspace changed during recovery.")
    folder = root / folder
    if list(stamp(folder)[:2]) != record["scratch"] or folder.is_symlink():
        raise ValueError("The incoming directory changed during recovery.")
    tree, target = folder / "tree", root / name
    # A save by rename can replace the old inode *inside* the exchange.
    # Only the arriving inode tells us which direction the call went.
    if list(stamp(target)[:2]) == record["incoming"]:
        publish(tree, target, True)
    elif list(stamp(tree)[:2]) != record["incoming"]:
        raise DisplacedChanged(tree)
    settled(intent, folder)


def recover():
    state = exchange_state()
    intent = state / "pending.json"
    if intent.exists():
        with exchange_lock(state):
            undo_pending(intent)


def supervised_install(target, archive, expected, previous):
    """Both processes inherit the lock. If either dies, the survivor still owns the exchange."""
    state = exchange_state()
    if not state.exists():
        missing = []
        parent = state
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        for path in missing:
            sync_directory(path.parent)
    with exchange_lock(state) as lock:
        if privileged():
            os.fchmod(lock, 0o711)  # The login must be able to test for pending.json even under umask 077.
        intent = state / "pending.json"
        undo_pending(intent)
        # The guest receives this file with python -IB -c. Leave the same recovery
        # code available across disconnects and reboots without a client or a network.
        program = sys.orig_argv[sys.orig_argv.index("-c") + 1] if sys.argv[0] == "-c" else Path(__file__).read_text()
        helper = state / "recover.py"
        if not helper.exists() or helper.read_text() != program:
            durable(helper, program)
        pid = os.fork()
        if pid:
            _, status = os.waitpid(pid, 0)
            undo_pending(intent)
            result = os.waitstatus_to_exitcode(status)
            sys.exit(result if result >= 0 else 1)
        install(target, archive, expected, previous, intent=intent)


def clear_incoming(target, archive, intent=None):
    receipt = archive.with_suffix(".incoming")
    if not os.path.lexists(receipt):
        return
    archive_stamp(receipt)
    name, entry, device, inode, expected, previous, *ready = json.loads(receipt.read_text())
    if not re.fullmatch(r"dot-bridge-incoming-[a-z0-9_]+", name) or entry != target.name or name == entry:
        raise ValueError("Unexpected incoming directory receipt.")
    folder = target.parent / name
    if os.path.lexists(folder):
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (device, inode):
            raise ValueError("Incoming directory changed. Its contents were kept.")
        tree = folder / "tree"
        if previous is not None:
            actual = digest(target) if os.path.lexists(target) else None
            if ready and os.path.lexists(tree) and ready == list(stamp(tree)[:2]):
                # Before publication, or after undo. The incoming inode may have
                # been public while both processes were dead.
                if intent is not None and intent.exists():
                    settled(intent, folder)
                if actual not in (previous, expected):
                    raise DisplacedChanged(target)
                if in_use(tree) or digest(tree) != expected:
                    raise DisplacedChanged(tree)
                tree.rename(folder / "discard")
            elif actual == expected and os.path.lexists(tree):
                if in_use(tree) or digest(tree) != previous:
                    if ready == list(stamp(target)[:2]):
                        # The arriving inode still has the verified source content. Restore
                        # the displaced save to its public name and keep both inodes.
                        publish(tree, target, True)
                        raise DisplacedChanged(target)
                    raise DisplacedChanged(tree)
                # A restart must distinguish partial deletion from a changed displaced entry.
                if intent is not None and intent.exists():
                    settled(intent, folder)
                tree.rename(folder / "discard")
            elif ready and os.path.lexists(tree):
                if intent is not None and intent.exists():
                    settled(intent, folder)
                # The incoming inode already moved. Matching old public bytes
                # cannot authorize removal of the entry displaced by the exchange.
                raise DisplacedChanged(tree)
            if actual not in (previous, expected):
                raise ValueError("Workspace changed during publication. Both entries were kept.")
        # The recorded directory is private scratch. An extracted directory can be read-only.
        for root, _, _ in os.walk(folder):
            os.chmod(root, 0o700, follow_symlinks=False)
        shutil.rmtree(folder)
    receipt.unlink()


def archive_time(place, member, *args, **kwargs):
    if os.utime in os.supports_follow_symlinks:
        os.utime(place, *args, follow_symlinks=False, **kwargs)
    elif not member.issym():
        os.utime(place, *args, **kwargs)


def install(target, archive, expected, previous=None, *, intent=None):
    clear_incoming(target, archive)
    placeholder = previous is None and empty_outputs(target)
    if not placeholder and os.path.lexists(target):
        existing = digest(target)
        if existing == expected:
            return
        if existing != previous:
            raise ValueError("Destination conflict. Both trees were kept.")
    folder = Path(tempfile.mkdtemp(dir=target.parent, prefix="dot-bridge-incoming-"))
    info = folder.stat()
    receipt = archive.with_suffix(".incoming")
    scratch = [folder.name, target.name, info.st_dev, info.st_ino, expected, previous]
    write_receipt(receipt, scratch)
    try:
        links, files, seen = [], [], {}
        with tarfile.open(archive, mode="r:") as tar:
            members = tar.getmembers()
            for member in members:
                path = PurePosixPath(member.name)
                if (
                    not path.parts
                    or path.parts[0] != "tree"
                    or ".." in path.parts
                    or path in seen
                    or not (member.isfile() or member.isdir() or member.issym() or member.islnk())
                    or not privileged()
                    and member.mode & 0o7000
                ):
                    raise ValueError("Unsupported archive entry.")
                if member.islnk():
                    original = seen.get(PurePosixPath(member.linkname))
                    if not original or not original.isfile():
                        raise ValueError("Invalid archive hard link.")
                seen[path] = member
                if privileged() and not (0 <= member.uid < 2**32 - 1 and 0 <= member.gid < 2**32 - 1):
                    raise ValueError("Unsupported numeric owner.")
                (links if member.issym() or member.islnk() else files).append(member)

            def checked(member, destination):
                safe = tarfile.data_filter(member, destination)
                return safe.replace(mode=member.mode & 0o777, uid=None, gid=None, uname=None, gname=None)

            tar.extractall(folder, members=files, filter=checked)
        # After every file, so none is ever written through a link, wherever it points.
        for member in links:
            place = Path(folder) / member.name
            if any(p.is_symlink() for p in place.parents if p.is_relative_to(folder)):
                raise ValueError("Linked archive parent.")
            times = place.parent.stat()
            mode = stat.S_IMODE(times.st_mode)
            if not mode & stat.S_IWUSR:  # The folder has its final mode already.
                os.chmod(place.parent, mode | stat.S_IWUSR)
            if member.islnk():
                os.link(Path(folder) / member.linkname, place, follow_symlinks=False)
            else:
                os.symlink(member.linkname, place)
            if not mode & stat.S_IWUSR:
                os.chmod(place.parent, mode)
            archive_time(place, member, (member.mtime, member.mtime))
            if place.parent != Path(folder):
                os.utime(place.parent, ns=(times.st_atime_ns, times.st_mtime_ns))
        for member in reversed(members if privileged() else ()):
            place = Path(folder) / member.name
            os.chown(place, member.uid, member.gid, follow_symlinks=False)
            if not member.issym():
                os.chmod(place, member.mode & 0o7777)
            attrs = json.loads(member.pax_headers.get("dot_bridge.xattrs", "{}"))
            for key in set(os.listxattr(place, follow_symlinks=False)) - attrs.keys():
                os.removexattr(place, key, follow_symlinks=False)
            for key, value in attrs.items():
                os.setxattr(place, key, bytes.fromhex(value), follow_symlinks=False)
        for member in reversed(members):
            if "mtime_ns" in member.pax_headers:
                times = (int(member.pax_headers["atime_ns"]), int(member.pax_headers["mtime_ns"]))
                archive_time(Path(folder) / member.name, member, ns=times)
        tree = Path(folder) / "tree"
        if digest(tree) != expected:
            raise ValueError("The copied content or permissions changed.")
        if previous is not None:
            incoming = stamp(tree)[:2]
            original = stamp(target)[:2]
            if intent is None:
                write_receipt(receipt, [*scratch, *incoming])
            else:
                durable(receipt, json.dumps([*scratch, *incoming]), owner=login_uid() if privileged() else None)
                sync_directory(folder)
                sync_directory(target.parent)
                durable(
                    intent,
                    json.dumps(
                        dict(
                            root=stamp(target.parent)[:2],
                            folder=folder.name,
                            scratch=stamp(folder)[:2],
                            name=target.name,
                            incoming=incoming,
                            original=original,
                            expected=expected,
                            previous=previous,
                        )
                    ),
                )
            if digest(target) != previous or in_use(target):
                raise ValueError("Destination conflict. Both trees were kept.")
            publish(tree, target, True)
        elif placeholder:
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
    finally:
        try:
            clear_incoming(target, archive, intent)
        finally:
            if intent is not None:
                undo_pending(intent)


def in_use(path, proc=Path("/proc")):
    """If a program that this user can look into works in the entry: its folder, its program or an open file."""
    mapped_path = os.fsencode(path).replace(b"\n", b"\\012")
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
        try:
            with (process / "maps").open("rb") as maps:
                for line in maps:
                    fields = line.rstrip(b"\n").split(maxsplit=5)
                    if len(fields) == 6 and fields[1][1:2] == b"w" and fields[1].endswith(b"s"):
                        if fields[5] == mapped_path or fields[5].startswith(mapped_path + b"/"):
                            return True
        except OSError:
            continue
    return False


def batch_folder(ident, *, create=True):
    home = Path.home()
    if privileged():
        import pwd  # Only the sudo process on a Linux guest.

        home = Path(pwd.getpwuid(login_uid()).pw_dir)
    folder = home / ".cache" / "dot-bridge" / ("replace-" + ident)
    if not create:
        return folder
    uid = login_uid()
    if privileged():
        os.seteuid(uid)
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        finally:
            os.seteuid(0)
    else:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != uid or folder.stat().st_mode & 0o077:
        raise ValueError("The staging directory is not private.")
    return folder


def archive_stamp(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != login_uid():
        raise ValueError("Unexpected staging file.")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def write_receipt(receipt, value):
    encoded = json.dumps(value).encode()
    with tempfile.TemporaryDirectory(dir=receipt.parent) as folder:
        temp = Path(folder) / "receipt"
        temp.write_bytes(encoded)
        if privileged():
            os.chown(temp, login_uid(), -1)
        os.replace(temp, receipt)
    return encoded


def remember_archive(path):
    write_receipt(path.with_suffix(".receipt"), archive_stamp(path))


def release_archive(path, target=None):
    if target is not None:
        clear_incoming(target, path)
    receipt = path.with_suffix(".receipt")
    if os.path.lexists(path):
        if not receipt.is_file() or receipt.is_symlink() or json.loads(receipt.read_text()) != archive_stamp(path):
            raise ValueError("The staging file changed after verification.")
        path.unlink()
    receipt.unlink(missing_ok=True)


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
PUBLISH_REFUSED = 45
DISPLACED_CHANGED = 46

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
    if verb in (
        "survey",
        "inventory",
        "recovered",
        "pack",
        "install",
        "release",
        "notice",
        "baseline",
        "changes",
        "retirement",
    ):
        mounts = Path("/proc/self/mountinfo").read_bytes().splitlines()
        if not mounts or any(len(line.split()) < 6 for line in mounts):
            raise ValueError("Incomplete mount inventory.")
        if root.is_symlink() or any(line.split()[4].startswith(b"/workspace/") for line in mounts):
            raise NestedMount("A workspace mount or redirect can hide local files.")
    if verb in ("baseline", "changes", "retirement"):
        folder = batch_folder(ident)
        manifest = folder / "handover-files.json"
        if verb == "baseline":
            return save_baseline(root, manifest, *args)
        if verb == "retirement":
            return retirement_changes(root, manifest, *args)
        changed = changed_paths(root, manifest, notice=args[0])
        report = folder / "changed-paths.json"
        write_receipt(report, changed)
        return dict(paths=changed[:5], total=len(changed))
    if verb == "notice":
        return move_notice(root, args[0])
    if verb == "survey":
        cache = batch_folder(ident, create=False)
        volume = next(path for path in (cache, *cache.parents) if path.exists())
        return dict(survey(root, OWN), archive_free=shutil.disk_usage(volume).free)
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
    name, expected, *prior = args
    if prior and (verb != "install" or len(prior) != 1 or not re.fullmatch("[a-f0-9]{64}", prior[0])):
        raise ValueError("Invalid prior digest.")
    if Path(name).name != name or name in ("", ".", "..") or not re.fullmatch("[a-f0-9]{64}", expected):
        raise ValueError("Invalid workspace entry.")
    archive = batch_folder(ident) / (expected + ".tar")
    if verb == "pack":
        pack(root / name, archive, expected)
        remember_archive(archive)
    elif verb == "install":
        remember_archive(archive)
        if prior:
            supervised_install(root / name, archive, expected, *prior)
        else:
            install(root / name, archive, expected)
    elif verb == "release":
        release_archive(archive, root / name)
    elif verb != "stage":
        raise ValueError("Unknown replacement step.")
    return str(archive)


if __name__ == "__main__":
    try:
        recover()
        if sys.argv[1:] != ["recover"]:
            print(json.dumps(main(*sys.argv[1:])))
    except DisplacedChanged as exc:
        print(json.dumps(str(exc.path)))
        sys.exit(DISPLACED_CHANGED)
    except PublishRefused as exc:
        print(json.dumps(errno.errorcode.get(exc.errno, "UNKNOWN")))
        sys.exit(PUBLISH_REFUSED)
    except NestedMount:
        sys.exit(NESTED_MOUNT)
    except Unmovable as exc:
        print(json.dumps({"path": exc.path, "why": exc.why}))
        sys.exit(CANNOT_MOVE)
    except (Changed, FileNotFoundError):  # A file that went away between two looks is such a change.
        sys.exit(CHANGED if sys.argv[1] in ("inventory", "pack") else 1)
    except (ValueError, OSError, tarfile.TarError, subprocess.SubprocessError):
        sys.exit(1)
