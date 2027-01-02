# SPDX-License-Identifier: 0BSD
"""File protocol shared by the two copy endpoints. Bounded requests describe multiple independently verified pieces."""

import contextlib
import errno
import functools
import hashlib
import itertools
import json
import os
import re
import secrets
import stat
import struct
import tempfile
import threading
import time
import zlib
from collections import deque
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from pathlib import Path

if __package__:
    from . import copy_space
    from .copy_policy import STATE_DIRS, machine_state, pid_or_port
else:
    import copy_space
    from copy_policy import STATE_DIRS, machine_state, pid_or_port


PIECE = 1 << 20
REQUEST = struct.Struct("!IQ32s")
VERIFY = (1 << 64) - 1
WHOLE = VERIFY - 1
DESCRIBE = WHOLE - 1
ZERO_PAGE = bytes(4096)
SMALL_FILE = 64 << 10
LENGTH = struct.Struct("!I")
MAX_REQUESTS = 512
WINDOW = 32  # Pieces in flight across all streams.
SAMPLE = 32 << 10
POSITION = threading.Lock()  # Where a file has only one position for all threads.


def stamp(st):
    if os.name == "nt":
        # An open file and its path report different ctimes, and only the path knows that .exe means executable.
        return st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_birthtime_ns
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def redirects(info):
    # Windows name-surrogate reparse tags include both symlinks and junctions.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & 0x20000000)


def replacement_archive(path, operation, *, source=False):
    if not operation:
        return False
    expected = Path.home() / ".cache" / "dot-bridge" / ("replace-" + operation)
    if (
        not re.fullmatch("[a-f0-9]{24}", operation)
        or path.parent != expected
        or path.resolve() != path
        or not (re.fullmatch(r"[a-f0-9]{64}\.tar", path.name) or source and path.name == "left.tar")
    ):
        raise ValueError("Unexpected replacement archive path.")
    directory = expected.stat()
    if directory.st_mode & 0o077 or directory.st_uid != os.getuid():
        raise ValueError("The replacement archive directory is not private.")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != directory.st_uid:
            raise ValueError("Unexpected replacement archive file.")
    return True


def state_identities(root, skipped, state_directory):
    """Index known machine files by identity without opening their contents."""
    home = Path.home()
    locations = {root.parent, home, home / ".ssh", home / "relay", Path(tempfile.gettempdir())}
    protected = set(skipped)
    if state_directory:
        protected.add(Path(state_directory))
    for setting, default in (("CODEX_HOME", ".codex"), ("CLAUDE_CONFIG_DIR", ".claude")):
        protected.add(home / default / ".dot_bridge")
        if profile := os.environ.get(setting):
            protected.add(Path(profile) / ".dot_bridge")
    for setting, default in (
        ("XDG_CACHE_HOME", ".cache"),
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_STATE_HOME", ".local/state"),
        ("XDG_DATA_HOME", ".local/share"),
    ):
        locations.add(home / default)
        if setting == "XDG_STATE_HOME":
            locations.add(Path(os.environ.get(setting) or home / default) / "ssh")
        if custom := os.environ.get(setting):
            protected.update(Path(custom) / name for name in STATE_DIRS)
    if os.name == "nt":
        if program_data := os.environ.get("PROGRAMDATA"):
            locations.add(Path(program_data) / "ssh")
    else:
        locations.update(map(Path, ("/etc/ssh", "/opt", "/workspace", "/workspace/lease/in", "/tmp", "/var/tmp")))
    identities = set()
    unreadable = False
    for folder in locations:
        try:
            protected.update(path for path in folder.iterdir() if machine_state(path) or pid_or_port(path.name))
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            unreadable = True

    pending = list(protected)
    directories = set()
    while pending:
        path = pending.pop()
        try:
            info = skipped.get(path) or path.lstat()
            if redirects(info):
                info = path.stat()
                # A directory link inside state can refer back to the user's work tree.
                if path not in protected and stat.S_ISDIR(info.st_mode):
                    continue
            key = info.st_dev, info.st_ino
            if stat.S_ISDIR(info.st_mode) and key not in directories:
                if path in protected and pid_or_port(path.name) and not machine_state(path):
                    continue
                directories.add(key)
                pending.extend(path.iterdir())
            elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                identities.add(key)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            unreadable = True
    return identities, unreadable


def inventory(
    root, metadata=None, omitted=None, omitted_state=None, warnings=None, state_directory=None, *, replacement=None
):
    rows = []
    metadata = {} if metadata is None else metadata
    omitted = [] if omitted is None else omitted
    omitted_state = [] if omitted_state is None else omitted_state
    skipped = {}
    inodes = {}
    link_names = {}
    root = root.absolute()
    resolved_root = root.resolve()
    if not replacement_archive(root, replacement, source=True) and machine_state(resolved_root):
        raise ValueError("Source is machine state. Choose a work file or folder.")

    def visit(path, parts):
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and pid_or_port(path.name):
            if not parts:
                raise ValueError("Source is a machine PID or port file. Choose a work file.")
            skipped[path] = info
            omitted_state.append("/".join(parts))
            return
        size = None if directory else info.st_size
        details = {"mode": info.st_mode & 0o777, "times": [info.st_atime_ns, info.st_mtime_ns]}
        if redirects(info):
            if not parts or not stat.S_ISLNK(info.st_mode):
                raise ValueError(f"Expected a regular file or directory: {str(path)!r}")
            try:
                target = path.resolve(strict=True)
                relative = target.relative_to(resolved_root)
                if machine_state(target) or (pid_or_port(target.name) and target.is_file()):
                    raise ValueError
            except (ValueError, RuntimeError, OSError):
                omitted.append("/".join(parts))
                return
            details["symlink"] = list(relative.parts)
            # Preserve links to other internal links when both names are in the manifest.
            direct = Path(os.path.normpath(path.parent / path.readlink()))
            if direct.is_relative_to(root) and direct.resolve() == target:
                link_names[tuple(parts)] = direct.relative_to(root).parts
            size = 0
            directory = False
        elif not directory and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file or directory: {str(path)!r}")
        elif not directory and info.st_nlink > 1:
            if not info.st_ino:
                raise ValueError(
                    f"Cannot identify the hard-linked source {str(path)!r}. Copy from a filesystem that reports file identities."
                )
            aliases = inodes.setdefault((info.st_dev, info.st_ino), [])
            if aliases:
                details["hardlink"] = aliases[0][0]
                size = 0
            aliases.append((len(rows), info.st_nlink))
        if parts or directory:
            metadata[str(len(rows))] = details
        if size and (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_SPARSE_FILE
            or (hasattr(info, "st_blocks") and info.st_blocks * 512 < size)
        ):
            metadata.setdefault(str(len(rows)), {})["sparse"] = True
        rows.append((parts, size, stamp(info)))
        if directory:
            for child in sorted(path.iterdir()):
                if machine_state(child):
                    skipped[child] = None
                    omitted_state.append("/".join([*parts, child.name]))
                else:
                    visit(child, [*parts, child.name])

    visit(root, [])
    excluded = set()
    if inodes:
        protected, unreadable = state_identities(resolved_root, skipped, state_directory)
        for key, aliases in inodes.items():
            if key in protected or (unreadable and len(aliases) != aliases[0][1]):
                excluded.update(index for index, _ in aliases)
        if unreadable and excluded and warnings is not None:
            warnings["state_unreadable"] = True
        if 0 in excluded:
            if unreadable:
                raise ValueError("Cannot check machine state for this hard link. Restore access and repeat the copy.")
            raise ValueError("Source is a hard link to machine state. Choose a work file.")
    if excluded:
        hidden = {tuple(rows[index][0]) for index in excluded}
        excluded.update(int(index) for index, detail in metadata.items() if tuple(detail.get("symlink", ())) in hidden)
        kept = {}
        numbers = {}
        for index, (parts, _, _) in enumerate(rows):
            if index in excluded:
                omitted.append("/".join(parts))
                continue
            new = numbers[index] = len(numbers)
            detail = metadata[str(index)]
            if "hardlink" in detail:
                detail["hardlink"] = numbers[detail["hardlink"]]
            kept[str(new)] = detail
        metadata.clear()
        metadata.update(kept)
        rows = [row for index, row in enumerate(rows) if index not in excluded]
    names = {tuple(parts) for parts, _, _ in rows}
    for index, (parts, _, _) in enumerate(rows):
        direct = link_names.get(tuple(parts))
        if direct in names:
            detail = metadata[str(index)]
            if tuple(detail["symlink"]) != direct:
                detail["link_name"] = list(direct)
    return rows


@functools.lru_cache(maxsize=8)
def zero_hash(size):
    return hashlib.sha256(bytes(size)).digest()


def read_at(file, offset, size):
    if hasattr(os, "pread"):
        data = os.pread(file.fileno(), size, offset)
        while 0 < len(data) < size and (more := os.pread(file.fileno(), size - len(data), offset + len(data))):
            data += more
        return data
    with POSITION:
        file.seek(offset)
        return file.read(size)


def write_at(file, offset, data):
    if hasattr(os, "pwrite"):
        return os.pwrite(file.fileno(), data, offset)
    with POSITION:
        file.seek(offset)
        return file.write(data)


def piece(file, offset, size):
    # A cached digest for a filesystem hole avoids reading gigabytes of zeros.
    if hasattr(os, "SEEK_DATA"):
        try:
            if os.lseek(file.fileno(), offset, os.SEEK_DATA) >= offset + size:
                return zero_hash(size), b""
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                return zero_hash(size), b""
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
    data = read_at(file, offset, size)
    if len(data) != size:
        raise OSError("Short read during copy")
    digest = hashlib.sha256(data).digest()
    return digest, b"" if digest == zero_hash(size) else data


def store(file, offset, content, digest, *, sparse=False):
    """Write a piece supplied with its expected digest."""
    store_checked(file, offset, content, sparse=sparse)
    if hashlib.sha256(content).digest() != digest:
        raise OSError("The target gave back other bytes than were written")


def store_checked(file, offset, content, *, sparse=False):
    """Write the checked bytes and compare the readback. On an empty sparse range, leave whole zero pages unallocated."""

    def write(start, end):
        if write_at(file, offset + start, content[start:end]) != end - start:
            raise OSError("Short write during copy")

    start = 0
    if sparse:
        for at in range(0, len(content), len(ZERO_PAGE)):
            if content[at : at + len(ZERO_PAGE)] == ZERO_PAGE:
                if at > start:
                    write(start, at)
                start = at + len(ZERO_PAGE)
    if start < len(content):
        write(start, len(content))
    if read_at(file, offset, len(content)) != content:
        raise OSError("The target gave back other bytes than were written")


def squeezed(data):
    """The piece deflated if that is worth it. It is then shorter than its piece, and so the other end knows it."""
    sample = data[:SAMPLE]
    if len(zlib.compress(sample, 1)) * 10 > len(sample) * 9:
        return data
    short = zlib.compress(data, 1)
    return short if len(short) < len(data) else data


class Sums:
    """The digest of each piece of a copy. Both ends keep their own, and one digest over all of them closes the copy."""

    def __init__(self, sizes):
        self.sizes = sizes
        self.files = {}
        self.described = {}
        self.lock = threading.Lock()

    def put(self, index, offset, digest):
        with self.lock:
            if index not in self.files:
                self.files[index] = bytearray(32 * -(-self.sizes[index] // PIECE))
            known = self.files[index]
            at = 32 * (offset // PIECE)
            known[at : at + 32] = digest

    def total(self):
        whole = hashlib.sha256()
        for index, size in enumerate(self.sizes):
            if size:
                whole.update(self.files.get(index, b"missing"))
        return whole.digest()


def describe_range(file, size, unit, sparse, start, stop, progress=None):
    digests = bytearray()
    allocated = 0
    previous = -1
    for offset in range(start, stop, PIECE):
        if progress is not None:
            progress()
        digest, data = piece(file, offset, min(PIECE, size - offset))
        digests.extend(digest)
        if unit and data:
            stride = len(ZERO_PAGE) if sparse else len(data)
            for page in range(0, len(data), stride):
                if sparse and data[page : page + stride] == ZERO_PAGE:
                    continue
                first = max(previous + 1, (offset + page) // unit)
                last = (offset + min(len(data), page + stride) - 1) // unit
                if last >= first:
                    allocated += (last - first + 1) * unit
                    previous = last
    return digests, allocated


def file_description(file, size, unit=0, sparse=False, progress=None):
    """Piece hashes and allocation. Independent positional reads can check a large file in parallel."""
    span = 8 * PIECE
    if size < 4 * span or (unit and PIECE % unit):
        return describe_range(file, size, unit, sparse, 0, size, progress)
    if not hasattr(os, "pread"):
        digests = bytearray()
        allocated = 0
        for start in range(0, size, span):
            hashes, used = describe_range(file, size, unit, sparse, start, min(start + span, size))
            digests.extend(hashes)
            allocated += used
            if progress is not None:
                progress()
        return digests, allocated
    digests = bytearray()
    allocated = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        # Keep the tasks and their read buffers bounded even for a very large sparse file.
        for start in range(0, size, 4 * span):
            ranges = [
                pool.submit(describe_range, file, size, unit, sparse, at, min(at + span, size))
                for at in range(start, min(start + 4 * span, size), span)
            ]
            for task in ranges:
                hashes, used = task.result()
                digests.extend(hashes)
                allocated += used
            if progress is not None:
                progress()
    return digests, allocated


def serve(channel, root, rows, sums=None, squeeze=False):
    """Answer the requests of one connection. `sums` is shared by all connections of the copy."""
    sums = sums or Sums([size for _, size, _ in rows])
    last_comparison = time.monotonic()

    def comparing():
        nonlocal last_comparison
        now = time.monotonic()
        if now - last_comparison > 2:
            channel.send(b"\x00")
            last_comparison = now

    with contextlib.ExitStack() as opened:
        current = None
        while batch := channel.recv():
            if len(batch) > MAX_REQUESTS * REQUEST.size:
                raise ValueError("Too many piece requests")
            packed = bytearray()
            for index, offset, previous in REQUEST.iter_unpack(batch):
                parts, size, expected = rows[index]
                path = root.joinpath(*parts)
                observed = path.lstat()
                if stamp(observed) != expected:
                    raise OSError(f"Source changed during copy: {str(path)!r}")
                if offset == VERIFY:
                    if index == 0:
                        for names, _, original in rows[1:]:
                            if stamp(root.joinpath(*names).lstat()) != original:
                                raise OSError("Source tree changed during copy")
                        if previous != sums.total():
                            raise OSError("The two ends do not have the same checksum of the whole copy")
                    channel.send(b"verified")
                    continue
                if offset == DESCRIBE:
                    if size is None or not stat.S_ISREG(observed.st_mode) or redirects(observed):
                        raise ValueError("Invalid file comparison")
                    with path.open("rb", buffering=0) as inspected:
                        unit, sparse = struct.unpack_from("!I?", previous)
                        fd = inspected.fileno()
                        opened_info = os.fstat(fd)
                        if stamp(opened_info) != expected:
                            raise OSError("Source changed before comparison")
                        token = change_token(fd, opened_info)
                        digests, allocated = file_description(inspected, size, unit, sparse, comparing)
                        after = os.fstat(fd)
                        if stamp(after) != expected or change_token(fd, after) != token:
                            raise OSError("Source changed during comparison")
                    with sums.lock:
                        sums.files[index] = digests
                        if token is not None:
                            sums.described[index] = token
                    packed.extend(hashlib.sha256(digests).digest())
                    if unit:
                        packed.extend(struct.pack("!Q", allocated))
                    continue
                whole = offset == WHOLE
                if whole:
                    if size is None or not 0 < size <= SMALL_FILE:
                        raise ValueError("Invalid small file request")
                    offset = 0
                if size is None or offset >= size or offset % PIECE:
                    raise ValueError("Invalid piece request")
                if current != index:
                    opened.close()
                    file = opened.enter_context(path.open("rb", buffering=0))
                    current = index
                cached = sums.described.get(index)
                at = 32 * (offset // PIECE)
                if cached is not None and bytes(sums.files[index][at : at + 32]) == previous:
                    after = os.fstat(file.fileno())
                    if stamp(after) != expected or change_token(file.fileno(), after) != cached:
                        raise OSError("Source changed during copy")
                    digest, data = previous, b""
                else:
                    digest, data = piece(file, offset, min(PIECE, size - offset))
                    after = os.fstat(file.fileno())
                    if stamp(after) != expected or (
                        cached is not None and change_token(file.fileno(), after) != cached
                    ):
                        raise OSError(f"Source changed during read: {str(path)!r}")
                if whole and stamp(path.lstat()) != expected:
                    raise OSError(f"Source changed during read: {str(path)!r}")
                sums.put(index, offset, digest)
                if digest == previous:
                    data = b""
                reply = digest + (squeezed(data) if squeeze and data else data)
                if whole:
                    if len(packed) + LENGTH.size + len(reply) > PIECE:
                        raise ValueError("Oversized small file batch")
                    packed.extend(LENGTH.pack(len(reply)))
                    packed.extend(reply)
                else:
                    channel.send(reply)
            if packed:
                channel.send(packed)


def checked_piece(reply, length, prior, saved):
    digest, data = bytes(reply[:32]), reply[32:]
    if len(digest) != 32:
        raise OSError("Incomplete piece digest")
    sent = len(data)
    if data:
        if sent < length:
            try:
                data = zlib.decompressobj().decompress(data, length + 1)
            except zlib.error:
                raise OSError("Piece SHA-256 mismatch") from None
        if len(data) != length or hashlib.sha256(data).digest() != digest:
            raise OSError("Piece SHA-256 mismatch")
    elif digest != prior and digest != zero_hash(length):
        raise OSError("Missing piece data")
    content = data or (saved if digest == prior else b"")
    return digest, content, sent


def lock(file):
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        raise OSError(
            "Another copy writes to this target now. It can also be an earlier copy whose PC lost its connection. Wait "
            "until it has ended, or choose another target"
        ) from None


if os.name == "nt":
    if __package__:
        from . import copy_windows
    else:
        import copy_windows


class Directory:
    """Operations on single names in a held destination directory."""

    def __init__(self, path, fd):
        self.path = path
        self.fd = fd

    def at(self, name):
        return self.path / name if os.name == "nt" else name

    @property
    def dir_fd(self):
        return None if os.name == "nt" else self.fd

    def stat(self, name):
        return os.stat(self.at(name), dir_fd=self.dir_fd, follow_symlinks=False)

    def existing(self, name):
        try:
            return self.stat(name)
        except FileNotFoundError:
            return None

    def links_to_directory(self, name):
        try:
            return stat.S_ISDIR(os.stat(self.at(name), dir_fd=self.dir_fd).st_mode)
        except FileNotFoundError:
            return False

    def mkdir(self, name):
        try:
            os.mkdir(self.at(name), 0o700, dir_fd=self.dir_fd)
        except FileExistsError:
            return False
        except OSError as exc:  # The name alone, which can be one of ours, does not say where.
            raise type(exc)(exc.errno, exc.strerror, str(self.path)) from None
        return True

    def unlink(self, name):
        os.unlink(self.at(name), dir_fd=self.dir_fd)

    def open(self, name, flags, *, share_delete=False):
        if os.name == "nt":
            return copy_windows.open_fd(self.at(name), flags, share_delete=share_delete)
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.fd)

    @contextlib.contextmanager
    def subdir(self, name):
        path = self.path / name
        if os.name == "nt":
            fd = copy_windows.open_fd(path, 0, directory=True)
        else:
            flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
            try:
                fd = os.open(name, flags, dir_fd=self.fd)
            except OSError as exc:
                raise type(exc)(exc.errno, exc.strerror, str(path)) from None
        try:
            if os.name == "nt":
                info = path.lstat()
                if redirects(info) or not stat.S_ISDIR(info.st_mode):
                    raise OSError("Symlink or junction in destination tree")
            yield Directory(path, fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def parent_of(path):
    path = path.absolute()
    with contextlib.ExitStack() as stack:
        anchor = Path(path.anchor)
        directory = stack.enter_context(Directory(anchor, None).subdir(path.anchor))
        for name in path.parent.parts[1:]:
            directory = stack.enter_context(directory.subdir(name))
        yield directory, path.name or "."


@contextlib.contextmanager
def staging(target):
    with parent_of(target) as (parent, name), stage_at(parent, name) as file:
        yield file


def staging_name(name):
    return ".dot-bridge-copy-" + hashlib.sha256(os.fsencode(name)).hexdigest()[:32]


@contextlib.contextmanager
def stage_at(parent, name, on_publish=None, notice=None, metadata=None, *, link_changes=None):
    original = parent.existing(name)
    if original and not (stat.S_ISREG(original.st_mode) or stat.S_ISLNK(original.st_mode)):
        raise OSError("Expected a regular file at the destination")
    dirname = staging_name(name)
    created = parent.mkdir(dirname)

    def remove_directory(info):
        with contextlib.suppress(OSError):
            if os.path.samestat(info, parent.stat(dirname)):
                os.rmdir(parent.at(dirname), dir_fd=parent.dir_fd)

    with contextlib.ExitStack() as cleanup, parent.subdir(dirname) as folder:
        info = os.fstat(folder.fd)
        if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise OSError("Unsafe copy staging directory")
        if created:
            cleanup.callback(remove_directory, info)
        with staged_file(name, folder, created, notice) as (file, remove):
            if remove and not created:
                cleanup.callback(remove_directory, info)
            yield file
            if metadata and "mode" in metadata and os.name == "nt":
                # Pin the name against replacement while the Windows path-based setters use it.
                fd = folder.open("data", os.O_RDWR)
                try:
                    if not os.path.samestat(os.fstat(fd), os.fstat(file.fileno())):
                        raise OSError("Staged file changed during copy")
                    apply_metadata(fd, folder.path / "data", metadata)
                finally:
                    os.close(fd)
            elif metadata and "mode" in metadata:
                apply_metadata(file.fileno(), folder.path / "data", metadata)
            elif os.name != "nt":
                os.fchmod(file.fileno(), 0o600)
            os.fsync(file.fileno())
            current = parent.existing(name)
            if (current and stamp(current)) != (original and stamp(original)):
                raise OSError("Destination changed during copy")
            if not os.path.samestat(os.fstat(file.fileno()), folder.stat("data")):
                raise OSError("Staged file changed during copy")
            if os.name == "nt":
                copy_windows.check_path(file.fileno(), folder.path / "data")
            old_fd = None
            if link_changes is not None and current and current.st_nlink > 1:
                with contextlib.suppress(OSError):
                    old_fd = parent.open(name, getattr(os, "O_PATH", os.O_RDONLY))
                    cleanup.callback(os.close, old_fd)
            os.replace(folder.at("data"), parent.at(name), src_dir_fd=folder.dir_fd, dst_dir_fd=parent.dir_fd)
            if old_fd is not None:
                after = os.fstat(old_fd)
                # Replacing a sibling name changes ctime on the original inode.
                if stamp(after)[:-1] == stamp(current)[:-1] and after.st_nlink == current.st_nlink - 1:
                    link_changes[stamp(current), current.st_nlink] = (stamp(after), after.st_nlink)
            if os.name == "nt":
                copy_windows.check_path(file.fileno(), parent.path / name)
            if on_publish is not None:
                on_publish(os.fstat(file.fileno()))


def staging_conflict(path):
    return OSError(f"Destination staging name is already in use: {path}. Choose a different destination.")


@contextlib.contextmanager
def private_file(folder, entry, flags):
    try:
        fd = folder.open(entry, os.O_RDWR | flags, share_delete=True)
    except (FileNotFoundError, FileExistsError):
        raise
    except OSError as exc:
        raise OSError(f"Cannot open copy staging file {folder.path / entry}: {exc}") from exc
    with os.fdopen(fd, "r+b", buffering=0) as file:
        info = os.fstat(fd)
        current = folder.stat(entry)
        if redirects(current) or not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, current):
            raise staging_conflict(folder.path / entry)
        yield file


def owned(file):
    if os.name == "nt":
        return copy_windows.owned_by_user(file.fileno())
    return os.fstat(file.fileno()).st_uid == os.getuid()


@contextlib.contextmanager
def guard(name, folder, created, notice):
    marker = b"dot_bridge compute copy v1\n" + os.fsencode(name)
    keep = marker + b"\x00keep directory"
    path = folder.path / "lock"
    # Bind the temporary name to this directory, including when it was renamed.
    directory = os.fstat(folder.fd)
    pending = f".marker-{directory.st_dev:x}-{directory.st_ino:x}"

    def hold(file, entry):
        try:
            lock(file)
        except OSError as exc:
            raise OSError(f"{exc}: {folder.path / entry}") from exc
        info = os.fstat(file.fileno())
        current = folder.existing(entry)
        if current is None or not os.path.samestat(info, current):
            raise staging_conflict(folder.path / entry)
        return info

    if folder.existing("lock") is not None:
        with private_file(folder, "lock", 0) as file:
            info = hold(file, "lock")
            stored = file.read(len(keep) + 1)
            if stored in (marker, keep):
                if info.st_nlink != 1:
                    # A kill between link and unlink left both names on the same complete marker.
                    alias = folder.existing(pending)
                    if info.st_nlink != 2 or not alias or not os.path.samestat(info, alias) or not owned(file):
                        raise staging_conflict(path)
                    folder.unlink(pending)
                yield stored == marker
                remove_guard(folder)
                return
            if stored or info.st_nlink != 1 or not owned(file) or folder.existing("data") is not None:
                raise staging_conflict(path)
            # All legacy receivers take this same lock before using the data file.
            folder.unlink("lock")
        if notice is not None:
            notice(f"Recovered an empty copy lock at {path}")

    if folder.existing("data") is not None:
        raise staging_conflict(folder.path / "data")
    with contextlib.ExitStack() as stack:
        try:
            file = stack.enter_context(private_file(folder, pending, os.O_CREAT | os.O_EXCL))
            fresh = True
        except FileExistsError:
            file = stack.enter_context(private_file(folder, pending, 0))
            fresh = False
        info = hold(file, pending)
        stored = file.read(len(keep) + 1)
        if info.st_nlink != 1 or (not fresh and not owned(file)) or not keep.startswith(stored):
            raise staging_conflict(folder.path / pending)
        # If the creator died before recording whether it made the directory, preserve it.
        stored = marker if created else keep
        try:
            file.seek(0)
            if file.write(stored) != len(stored):
                raise OSError("Short write of copy staging marker")
            os.fsync(file.fileno())
            if os.name == "nt":
                os.rename(folder.at(pending), folder.at("lock"))  # Exclusive on Windows.
            else:
                os.link(pending, "lock", src_dir_fd=folder.fd, dst_dir_fd=folder.fd, follow_symlinks=False)
        except FileExistsError:
            folder.unlink(pending)
            raise staging_conflict(path) from None
        except BaseException:
            folder.unlink(pending)
            raise
        if os.name != "nt":
            folder.unlink(pending)
        yield stored == marker
        remove_guard(folder)


def remove_guard(folder):
    if os.name == "nt":
        # An older peer can have opened the guard without FILE_SHARE_DELETE.
        with contextlib.suppress(PermissionError):
            folder.unlink("lock")
    else:
        folder.unlink("lock")


@contextlib.contextmanager
def staged_file(name, folder, created, notice):
    with guard(name, folder, created, notice) as remove:
        with private_file(folder, "data", os.O_CREAT) as file:
            if os.fstat(file.fileno()).st_nlink != 1:
                raise staging_conflict(folder.path / "data")
            yield file, remove


def windows_reserved(name):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(name)
    return Path(name).is_reserved()


def child(root, parts):
    path = root
    for name in parts:
        if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name or "\x00" in name:
            raise ValueError("Invalid source path component")
        if os.name == "nt" and (name.endswith((" ", ".")) or ":" in name or windows_reserved(name)):
            raise ValueError("Source name cannot be represented on Windows")
        path = path / name
    return path


def apply_metadata(fd, path, metadata):
    if os.name == "nt":
        os.utime(path, ns=tuple(metadata["times"]))
        os.chmod(path, metadata["mode"] & 0o777)
    else:
        os.fchmod(fd, metadata["mode"] & 0o777)
        os.utime(fd, ns=tuple(metadata["times"]))


def metadata_allowed(fd, info):
    if os.name == "nt":
        return copy_windows.owned_by_user(fd)
    if info.st_uid != os.geteuid() and os.geteuid() != 0:
        return False
    # A freshly staged file would have no explicit ACL or file capabilities.
    if hasattr(os, "listxattr"):
        try:
            return not any(a in ("system.posix_acl_access", "security.capability") for a in os.listxattr(fd))
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.ENOTSUP):
                return False
    return True


def change_token(fd, info):
    # On Windows st_ctime is the birth time. Query the change time of the actual handle.
    return copy_windows.change_time(fd) if os.name == "nt" else info.st_ctime_ns


class MatchChanged(Exception):
    """Keep the resumable stage intact when the compared inode changed."""


def install_matching_metadata(parent, leaf, before, token, detail, link_count):
    if before.st_nlink != link_count:
        return None
    dirname = staging_name(leaf)
    if parent.existing(dirname) is None:
        return update_matching_inode(parent, leaf, before, token, detail, link_count)

    # Respect a live receiver's lock. An abandoned, authenticated stage may be
    # retired only after its destination has been verified and updated.
    try:
        with parent.subdir(dirname) as folder:
            directory = os.fstat(folder.fd)
            if os.name != "nt" and (directory.st_uid != os.getuid() or directory.st_mode & 0o077):
                raise OSError("Unsafe copy staging directory")
            with guard(leaf, folder, False, None) as remove, contextlib.ExitStack() as held:
                partial = folder.existing("data")
                if partial is not None:
                    file = held.enter_context(private_file(folder, "data", 0))
                    if partial.st_nlink != 1 or not os.path.samestat(partial, os.fstat(file.fileno())):
                        raise staging_conflict(folder.path / "data")
                result = update_matching_inode(parent, leaf, before, token, detail, link_count)
                if result is None:
                    raise MatchChanged
                if partial is not None:
                    if not os.path.samestat(partial, folder.stat("data")):
                        raise staging_conflict(folder.path / "data")
                    folder.unlink("data")
        if remove:
            with contextlib.suppress(OSError):
                if os.path.samestat(directory, parent.stat(dirname)):
                    os.rmdir(parent.at(dirname), dir_fd=parent.dir_fd)
        return result
    except MatchChanged:
        return None


def update_matching_inode(parent, leaf, before, token, detail, link_count):
    """Change the verified inode only while the name still identifies it."""
    try:
        if os.name == "nt":
            fd = copy_windows.open_fd(parent.at(leaf), os.O_RDONLY, metadata=True)
        else:
            fd = parent.open(leaf, os.O_RDONLY)
    except FileNotFoundError as exc:
        raise OSError("Destination changed during copy. Check the destination and repeat the copy.") from exc
    except PermissionError:
        return None
    try:
        info = os.fstat(fd)
        named = parent.existing(leaf)
        if (
            named is None
            or stamp(named) != stamp(before)
            or stamp(info) != stamp(before)
            or (token is not None and change_token(fd, info) != token)
        ):
            raise OSError("Destination changed during copy. Check the destination and repeat the copy.")
        if info.st_nlink != link_count or token is None or not metadata_allowed(fd, info):
            return None
        mode = detail.get("mode", 0o600) & 0o777
        times = detail.get("times")
        if os.name == "nt":
            copy_windows.update_attributes(fd, info, detail.get("mode"), times)
        else:
            changed = False
            directory = os.fstat(parent.fd)
            gid = directory.st_gid if directory.st_mode & stat.S_ISGID else os.getegid()
            if (info.st_uid, info.st_gid) != (os.geteuid(), gid):
                os.fchown(fd, os.geteuid(), gid)
                changed = True
            if times and list(times) != [info.st_atime_ns, info.st_mtime_ns]:
                os.utime(fd, ns=tuple(times))
                changed = True
            if stat.S_IMODE(info.st_mode) != mode:
                os.fchmod(fd, mode)
                changed = True
            if changed:
                os.fsync(fd)
        after = os.fstat(fd)
        named = parent.existing(leaf)
        if named is None or stamp(named) != stamp(after):
            raise OSError("Destination changed during copy. Check the destination and repeat the copy.")
        return after
    except PermissionError:
        return None
    finally:
        os.close(fd)


def receive(channels, target, manifest, event, *, replacement=None):
    archive = replacement_archive(target, replacement)
    if not archive and machine_state(target.absolute()):
        raise ValueError("Destination is machine state. Choose a work file or folder.")
    rows = manifest["entries"]
    tree = rows[0][1] is None
    if rows[0][0] or (not tree and len(rows) != 1) or (archive and tree):
        raise ValueError("Invalid source manifest root")
    with contextlib.ExitStack() as stack:
        parent, name = stack.enter_context(parent_of(target))
        info = parent.existing(name)
        existing_tree = tree and info is not None
        if info and redirects(info):
            # A link to a directory used to be rejected before appending the source name.
            if tree or stat.S_ISDIR(info.st_mode) or parent.links_to_directory(name):
                raise OSError("Symlink or junction in destination tree")
        if existing_tree or (info and stat.S_ISDIR(info.st_mode)):
            parent = stack.enter_context(parent.subdir(name))
            name = "." if tree else child(Path(), [manifest["name"]]).name
        receive_at(
            channels,
            parent,
            name,
            rows,
            event,
            existing_tree=existing_tree,
            metadata=manifest.get("metadata"),
            archive=target if archive else None,
            describe=manifest.get("piece_inventory") is True,
            new_tree=stack if tree and not existing_tree else None,
        )


def destination_files(directory, progress):
    """Count leaf entries, including links. Reopen children without following links if a name changes mid-scan."""
    total = 0
    with contextlib.ExitStack() as stack:
        location = directory.path
        if os.name != "nt":
            # An O_PATH descriptor anchors lookup but cannot enumerate a directory.
            location = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=directory.fd)
            stack.callback(os.close, location)
        entries = stack.enter_context(os.scandir(location))
        for number, item in enumerate(entries):
            if number % 512 == 0:
                progress()
            if item.is_dir(follow_symlinks=False) and not (
                os.name == "nt" and redirects(item.stat(follow_symlinks=False))
            ):
                with directory.subdir(item.name) as subdir:
                    total += destination_files(subdir, progress)
            else:
                total += 1
    return total


def receive_at(
    channels,
    root,
    name,
    rows,
    event,
    *,
    existing_tree=False,
    metadata=None,
    archive=None,
    describe=False,
    new_tree=None,
):
    """Fetch all files over all channels. Each channel takes the next piece of work as soon as it is free, so many files
    of a middle size are as fast as one large file."""
    metadata = metadata or {}
    entries = {}
    paths = []
    links = {}
    destination_root = root.path / name if new_tree is not None else root.path
    for index, (parts, size) in enumerate(rows):
        relative = child(Path(), parts)
        paths.append(relative.parts)
        destination = destination_root / relative if parts else root.path / name
        if (destination != archive and machine_state(destination)) or (
            size is not None and pid_or_port(destination.name)
        ):
            raise ValueError("Destination is machine state. Choose a work file or folder.")
        if tuple(parts) in entries:
            raise ValueError("Duplicate source entry")
        entries[tuple(parts)] = index
        detail = metadata.get(str(index), {})
        if "symlink" in detail or "hardlink" in detail:
            if not parts or size != 0:
                raise ValueError("Invalid link entry")
            links[index] = detail
    for index, detail in links.items():
        if "symlink" in detail:
            child(Path(), detail["symlink"])
            source = entries.get(tuple(detail["symlink"]))
            if "link_name" in detail:
                child(Path(), detail["link_name"])
                if tuple(detail["link_name"]) not in entries:
                    raise ValueError("Invalid link name")
        else:
            source = detail["hardlink"]
            if type(source) is not int or not 0 <= source < index or rows[source][1] is None or source in links:
                raise ValueError("Invalid hard link source")
        if source is None or (source in links and "symlink" in links[source]):
            raise ValueError("Invalid link target")
    total = sum(size or 0 for _, size in rows)
    done = moved = 0
    started = last = time.monotonic()
    mutex = threading.Lock()  # The counters, `published` and the reports.
    turn = threading.Condition()  # Work and notification of a released stage.
    # Two names of one file can only meet on Windows. There one publication sees the one before.
    gate = threading.Lock() if os.name == "nt" else contextlib.nullcontext()
    sums = Sums([size for _, size in rows])
    failed = threading.Event()

    denied_links = {}
    denied_directory_times = 0
    expanded_sparse_files = 0
    extra_files = 0
    count_error = None

    def progress(final=False):
        nonlocal last
        now = time.monotonic()
        if final or now - last >= 0.4:
            report = {"bytes": done, "total": total, "sent": moved, "rate": moved / max(0.001, now - started)}
            if final:
                report["published"] = True
                report["destination_path"] = str(root.path / name)
                if denied_links:
                    report["omitted_links"] = list(denied_links.values())
                if expanded_sparse_files:
                    report["expanded_sparse_files"] = expanded_sparse_files
                if extra_files:
                    report["extra_files"] = extra_files
                if count_error:
                    report["extra_files_error"] = count_error
                if denied_directory_times:
                    warning = (
                        f"Permission to set directory timestamps was denied ({denied_directory_times} affected). "
                        "Copy into a new directory you own to preserve those times."
                    )
                    report["directory_time_warning"] = warning
                    event({"notice": warning})
            event(report)
            last = now

    def notice(text):
        with mutex:
            event({"notice": text})

    def count(length, sent):
        nonlocal done, moved
        with mutex:
            done += length
            moved += sent
            progress()

    # Actual filesystem identity also catches Unicode and short-name aliases.
    published = set()
    receipts = [None] * len(rows)

    def identity(info):
        if not info.st_ino:
            raise OSError("Cannot verify destination file identity")
        return info.st_dev, info.st_ino

    def distinct(current):
        with mutex:
            if current and identity(current) in published:
                raise OSError("Two source entries have the same destination")

    def receipt(info):
        return identity(info) if stat.S_ISDIR(info.st_mode) else stamp(info)

    def publish(index, info):
        with mutex:
            published.add(identity(info))
            receipts[index] = receipt(info)
            progress()

    @contextlib.contextmanager
    def entry(parts):
        names = paths[entries[tuple(parts)]]
        if len(names) <= 1:
            yield root, names[0] if names else name
        else:
            with contextlib.ExitStack() as parents:
                parent = root
                for component in names[:-1]:
                    parent = parents.enter_context(parent.subdir(component))
                yield parent, names[-1]

    def pinned_entries(items, index_of):
        """Share handles among siblings, rechecking every ancestor name before using the pinned parent."""
        for names, siblings in itertools.groupby(items, key=lambda item: paths[index_of(item)][:-1]):
            with contextlib.ExitStack() as held:
                parent = root
                chain = []
                for component in names:
                    directory = held.enter_context(parent.subdir(component))
                    chain.append((parent, component, os.fstat(directory.fd)))
                    parent = directory
                for item in siblings:
                    for ancestor, component, opened in chain:
                        if not os.path.samestat(opened, ancestor.stat(component)):
                            raise OSError("Destination directory changed during copy")
                    parts = paths[index_of(item)]
                    yield item, parent, parts[-1] if parts else name

    @contextlib.contextmanager
    def open_basis(parent, leaf, current, size, *, planning=False):
        fd = None
        if current and not redirects(current) and stat.S_ISREG(current.st_mode) and current.st_size == size:
            try:
                if planning and os.name == "nt":
                    fd = copy_windows.open_comparison(parent.at(leaf))
                elif hasattr(os, "O_NOATIME") and (current.st_uid == os.geteuid() or os.geteuid() == 0):
                    try:
                        fd = parent.open(leaf, os.O_RDONLY | os.O_NOATIME)
                    except OSError as exc:
                        if exc.errno not in (errno.EPERM, errno.EINVAL, errno.ENOTSUP):
                            raise
                if fd is None and not planning:
                    fd = parent.open(leaf, os.O_RDONLY)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.EACCES, errno.ELOOP, errno.EPERM):
                    raise
        if fd is None:
            yield None
        else:
            try:
                if stamp(os.fstat(fd)) != stamp(current):
                    yield None
                else:
                    with os.fdopen(fd, "rb", buffering=0, closefd=False) as basis:
                        yield basis
            finally:
                os.close(fd)

    def size_file(file, index):
        nonlocal expanded_sparse_files
        if os.name == "nt" and metadata.get(str(index), {}).get("sparse"):
            if not copy_windows.set_sparse(file.fileno()):
                with mutex:
                    expanded_sparse_files += 1
        file.truncate(rows[index][1])

    anonymous_files = hasattr(os, "O_TMPFILE")

    def publish_new(parent, leaf, index, content):
        """An anonymous file needs no crash recovery marker. Linking it never replaces a concurrent edit."""
        nonlocal anonymous_files
        if not anonymous_files or parent.existing(staging_name(leaf)) is not None:
            return False
        try:
            fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=parent.fd)
        except OSError:
            anonymous_files = False
            return False
        with os.fdopen(fd, "r+b", buffering=0) as file:
            detail = metadata.get(str(index), {})
            size_file(file, index)
            if content:
                store_checked(file, 0, content, sparse=detail.get("sparse"))
            if "mode" in detail:
                apply_metadata(fd, None, detail)
            else:
                os.fchmod(fd, 0o600)
            os.fsync(fd)
            try:
                os.link(f"/proc/self/fd/{fd}", leaf, dst_dir_fd=parent.fd)
            except FileExistsError:
                raise OSError("Destination changed during copy") from None
            except OSError:
                # A filesystem may allow anonymous files but not linking them, or procfs may be unavailable.
                anonymous_files = False
                if parent.existing(leaf) is not None:
                    raise OSError("Destination changed during copy") from None
                return False
            publish(index, os.fstat(fd))
            return True

    link_changes = {}
    link_lock = threading.Lock()

    class SmallFiles:
        """Up to 512 files in one request and one answer."""

        def __init__(self, indexes):
            self.pending = []
            self.request = bytearray()
            for index in indexes:
                parts, size = rows[index]
                if tuple(parts[:-1]) in new_folders:
                    prior = zero_hash(size)
                    self.request.extend(REQUEST.pack(index, WHOLE, prior))
                    self.pending.append((index, None, prior, b"", None))
                    continue
                with entry(parts) as (parent, leaf):
                    current = parent.existing(leaf)
                    token = None
                    prior, saved = zero_hash(size), b""
                    with open_basis(parent, leaf, current, size) as basis:
                        if basis is not None:
                            fd = basis.fileno()
                            token = change_token(fd, current)
                            try:
                                prior, saved = piece(basis, 0, size)
                            except OSError:
                                after = os.fstat(fd)
                                if stamp(after) == stamp(current) and change_token(fd, after) == token:
                                    raise
                                token = None
                            after = os.fstat(fd)
                            if stamp(after) != stamp(current) or change_token(fd, after) != token:
                                prior, saved, token = zero_hash(size), b"", None
                    self.request.extend(REQUEST.pack(index, WHOLE, prior))
                    self.pending.append((index, current, prior, saved, token))

        def finish(self, channel):
            replies = memoryview(channel.recv())
            groups = {}
            for index, before, prior, saved, token in self.pending:
                parts, size = rows[index]
                if len(replies) < LENGTH.size:
                    raise OSError("Missing small file reply")
                length = LENGTH.unpack_from(replies)[0]
                if not 32 <= length <= min(len(replies) - LENGTH.size, size + 32):
                    raise OSError("Invalid small file reply length")
                digest, content, sent = checked_piece(replies[LENGTH.size : LENGTH.size + length], size, prior, saved)
                replies = replies[LENGTH.size + length :]
                item = (index, before, token, prior, digest, content, sent)
                if writers is None:
                    self.install([item])
                else:
                    groups.setdefault(tuple(parts[:-1]), []).append(item)
            if replies:
                raise OSError("Unexpected extra small file reply")
            if len(groups) == 1:
                self.install(next(iter(groups.values())))
            elif groups:
                # Directory identities were checked at publication. Keep siblings
                # in manifest order, including names a filesystem treats as aliases.
                for complete in writers.map(self.install, groups.values()):
                    pass
            if order_needed:
                with turn:
                    unpublished.remove(self)
                    turn.notify_all()

        def install(self, items):
            for item, parent, leaf in pinned_entries(items, lambda item: item[0]):
                index, before, token, prior, digest, content, sent = item
                if failed.is_set():
                    return
                size = rows[index][1]
                shared = os.name != "nt" and before and before.st_nlink > 1
                with link_lock if shared else gate:
                    current = parent.existing(leaf)
                    distinct(current)
                    if (current and stamp(current)) != (before and stamp(before)):
                        expected = start = (stamp(before), before.st_nlink) if shared else None
                        while expected in link_changes:
                            expected = link_changes[expected]
                        if current is None or expected != (stamp(current), current.st_nlink):
                            raise OSError("Destination changed during copy")
                        link_changes[start] = expected
                    reused = None
                    if (
                        current
                        and before
                        and stamp(current) == stamp(before)
                        and stat.S_ISREG(current.st_mode)
                        and not redirects(current)
                        and current.st_size == size
                        and digest == prior
                    ):
                        reused = install_matching_metadata(
                            parent,
                            leaf,
                            current,
                            token,
                            metadata.get(str(index), {}),
                            verified_link_count(index, current),
                        )
                    if reused is not None:
                        publish(index, reused)
                    elif current is not None or not publish_new(parent, leaf, index, content):
                        with stage_at(
                            parent,
                            leaf,
                            lambda info: publish(index, info),
                            notice,
                            metadata.get(str(index)),
                            link_changes=link_changes if shared else None,
                        ) as file:
                            file.truncate(0)
                            size_file(file, index)
                            if content:
                                store_checked(file, 0, content, sparse=metadata.get(str(index), {}).get("sparse"))
                    sums.put(index, 0, digest)
                count(size, sent)

    class File:
        """A file in pieces. The channel that brings its last piece also asks for its verification."""

        def __init__(self, index):
            self.index = index
            self.parts, self.size = rows[index]
            self.left = -(-self.size // PIECE)
            self.offsets = iter(range(0, self.size, PIECE))
            self.stack = contextlib.ExitStack()
            with self.stack as stack:
                parent, leaf = stack.enter_context(entry(self.parts))
                current = parent.existing(leaf)
                distinct(current)
                self.file = stack.enter_context(
                    stage_at(parent, leaf, lambda info: publish(index, info), notice, metadata.get(str(index)))
                )
                self.basis = stack.enter_context(open_basis(parent, leaf, current, self.size))
                self.blank = os.fstat(self.file.fileno()).st_size == 0
                self.readers = None
                if self.basis is not None and self.size >= 32 * PIECE and len(channels) == 1 and hasattr(os, "pread"):
                    self.readers = stack.enter_context(ThreadPoolExecutor(max_workers=4))
                size_file(self.file, index)
                self.stack = stack.pop_all()

    class Pieces:
        def __init__(self, file, offsets):
            self.file = file
            self.pending = []
            self.request = bytearray()

            def inspect(offset):
                length = min(PIECE, file.size - offset)
                staged = zero_hash(length) if file.blank else piece(file.file, offset, length)[0]
                prior, saved = staged, b""
                if file.basis is not None and staged == zero_hash(length):
                    prior, saved = piece(file.basis, offset, length)
                return offset, length, staged, prior, saved

            self.pending = list(file.readers.map(inspect, offsets)) if file.readers else [inspect(at) for at in offsets]
            for offset, _, _, prior, _ in self.pending:
                self.request.extend(REQUEST.pack(file.index, offset, prior))

        def finish_piece(self, pending, reply):
            file = self.file
            offset, length, staged, prior, saved = pending
            digest, content, sent = checked_piece(reply, length, prior, saved)
            if file.blank and digest == staged:
                staged, _ = piece(file.file, offset, length)
            if digest != staged:
                empty_sparse = metadata.get(str(file.index), {}).get("sparse") and staged == zero_hash(length)
                store_checked(file.file, offset, content or bytes(length), sparse=empty_sparse)
            sums.put(file.index, offset, digest)
            count(length, sent)

        def finish(self, channel):
            file = self.file
            if file.readers is None:
                for pending in self.pending:
                    self.finish_piece(pending, channel.recv())
            else:
                # Each bounded request covers disjoint offsets. Verify all readbacks
                # before acknowledging the batch, exactly as on separate streams.
                writes = [file.readers.submit(self.finish_piece, pending, channel.recv()) for pending in self.pending]
                for written in writes:
                    written.result()
            with turn:
                file.left -= len(self.pending)
                return None if file.left else Verification(file)

    class Verification:
        def __init__(self, file):
            self.file = file
            digest = bytes(32) if file.index else sums.total()
            self.request = REQUEST.pack(file.index, VERIFY, digest)

        def finish(self, channel):
            if channel.recv() != b"verified":
                raise OSError("Source verification failed")
            with gate:
                self.file.stack.close()
                with turn:
                    unpublished.remove(self.file)
                    if order_needed:
                        turn.notify_all()

    folders, small, large = [], [], deque()
    for index, (_, size) in enumerate(rows):
        if index in links:
            continue
        if size is None:
            folders.append(index)
        elif index and 0 < size <= SMALL_FILE:
            small.append(index)
        else:
            large.append(index)
    aliases = {}
    for index, detail in links.items():
        if "hardlink" in detail:
            aliases.setdefault(detail["hardlink"], []).append(index)

    def verified_link_count(index, current):
        if current.st_nlink == 1:
            return 1
        count = 1
        for alias in aliases.get(index, ()):
            try:
                with entry(rows[alias][0]) as (parent, leaf):
                    other = parent.existing(leaf)
                    if other is not None and os.path.samestat(current, other):
                        count += 1
            except FileNotFoundError:
                continue
        return count

    compared = set()

    def inspect_files(regular, room):
        """Send one bounded batch, then hash local candidates while the source reads its files."""
        unit = room.block if room is not None else 0
        indexes = iter(regular)
        while batch := list(itertools.islice(indexes, MAX_REQUESTS)):
            request = bytearray()
            for index in batch:
                sparse = bool(metadata.get(str(index), {}).get("sparse"))
                request.extend(REQUEST.pack(index, DESCRIBE, struct.pack("!I?", unit, sparse)))
            channel = channels[0]
            channel.send(request)
            local = {}
            uncertain = set()
            for index in batch:
                current = regular[index]
                if current is not None and verified_link_count(index, current) == current.st_nlink:
                    parts, size = rows[index]
                    if not stat.S_ISREG(current.st_mode) or redirects(current) or current.st_size != size:
                        continue
                    with (
                        entry(parts) as (parent, leaf),
                        open_basis(parent, leaf, current, size, planning=bool(unit)) as basis,
                    ):
                        if basis is None:
                            uncertain.add(index)
                        elif metadata_allowed(basis.fileno(), current):
                            fd = basis.fileno()
                            token = change_token(fd, current)
                            try:
                                digests, _ = file_description(basis, size, progress=progress)
                            except OSError:
                                if stamp(os.fstat(fd)) == stamp(current) and change_token(fd, os.fstat(fd)) == token:
                                    raise
                                uncertain.add(index)
                                continue
                            after = os.fstat(fd)
                            if (
                                token is not None
                                and stamp(after) == stamp(current)
                                and change_token(fd, after) == token
                            ):
                                local[index] = current, token, digests
                            else:
                                uncertain.add(index)
            response = channel.recv()
            while response == b"\x00":
                progress()
                response = channel.recv()
            width = 40 if unit else 32
            if len(response) != width * len(batch):
                raise OSError("Invalid source comparison")
            for at, index in enumerate(batch):
                pos = at * width
                match = local.get(index)
                if match is not None and hashlib.sha256(match[2]).digest() != response[pos : pos + 32]:
                    match = None
                data = struct.unpack_from("!Q", response, pos + 32)[0] if unit else None
                if unit and os.name == "nt":
                    size = rows[index][1]
                    if metadata.get(str(index), {}).get("sparse") and room.sparse is None:
                        data = None
                    elif not metadata.get(str(index), {}).get("sparse") or not room.sparse:
                        data = (size + unit - 1) // unit * unit
                if index in uncertain:
                    data = None
                else:
                    compared.add(index)
                yield index, match, data

    def use_match(index, match):
        before, token, digests = match
        if index == 0:
            sums.files[index] = digests
            channels[0].send(REQUEST.pack(0, VERIFY, sums.total()))
            if channels[0].recv() != b"verified":
                raise OSError("Source verification failed")
        with entry(rows[index][0]) as (parent, leaf):
            distinct(before)
            installed = install_matching_metadata(
                parent, leaf, before, token, metadata.get(str(index), {}), verified_link_count(index, before)
            )
            if installed is None:
                return False
            sums.files[index] = digests
            publish(index, installed)
            count(rows[index][1], 0)
            return True

    matches, order_needed = {}, []
    if describe:
        matches, order_needed = copy_space.plan(
            root,
            rows,
            folders,
            links,
            entry,
            new_tree is not None,
            total,
            inspect_files,
            staging_name,
            SMALL_FILE if anonymous_files else 0,
            progress,
        )
    if new_tree is not None:
        if not root.mkdir(name):
            raise OSError("Destination appeared during copy. Check the destination and repeat the copy.")
        root = new_tree.enter_context(root.subdir(name))
        name = "."

    existing_folders = set()
    new_folders = set()
    for index in folders:
        parts = rows[index][0]
        if not parts:
            if existing_tree:
                existing_folders.add(index)
            else:
                new_folders.add(())
            publish(index, os.fstat(root.fd))
            continue
        with entry(parts) as (parent, leaf):
            current = parent.existing(leaf)
            distinct(current)
            if current is None and parent.mkdir(leaf):
                new_folders.add(tuple(parts))
            else:
                existing_folders.add(index)
            with parent.subdir(leaf) as directory:
                publish(index, os.fstat(directory.fd))

    batches, most, amount = deque(), MAX_REQUESTS, PIECE
    if len(channels) > 1:
        most = max(32, min(MAX_REQUESTS, -(-len(small) // (2 * len(channels)))))
    for index in small:
        size = rows[index][1] + 32 + LENGTH.size
        if amount + size > PIECE or len(batches[-1]) == most:
            batches.append([])
            amount = 0
        batches[-1].append(index)
        amount += size
    if not describe and batches and len(batches[-1]) == 1:
        large.appendleft(batches.pop()[0])

    if describe and (existing_tree or rows[0][1] is not None):
        candidates = {}
        for index in large:
            if index not in compared:
                parts, size = rows[index]
                with entry(parts) as (parent, leaf):
                    current = parent.existing(leaf)
                    if current and stat.S_ISREG(current.st_mode) and not redirects(current) and current.st_size == size:
                        candidates[index] = current
        matches.update((i, match) for i, match, _ in inspect_files(candidates, None) if match is not None)
    if matches:
        reused = {i for i, match in matches.items() if use_match(i, match)}
        large = deque(i for i in large if i not in reused)
        batches = deque(remaining for batch in batches if (remaining := [i for i in batch if i not in reused]))

    if order_needed:
        # Keep all streams available for the pieces of one file, but wait for its
        # verified publication to release the old allocation before starting the next.
        rest = set(large).union(i for batch in batches for i in batch)
        ordered = [i for i in order_needed if i in rest]
        large = deque(ordered + sorted(rest.difference(ordered)))
        batches.clear()

    unpublished = []
    current = None
    # Two requests under way on each channel fill the time that an answer needs. One channel asks for a whole window.
    depth = 1 if len(channels) == 1 else 2
    share = max(2, WINDOW // len(channels))
    depth, share = getattr(channels[0], "request_window", (depth, share))
    left = sum(-(-rows[index][1] // PIECE) for index in large)

    def order(file):
        """The next pieces of a file. Towards the end the orders get small, so that no slow channel is left alone with a
        large one while the others have nothing to do."""
        nonlocal left
        most = share if len(channels) == 1 else max(1, min(share, left // (3 * len(channels))))
        offsets = list(itertools.islice(file.offsets, most))
        left -= len(offsets)
        return offsets

    def take(idle):
        nonlocal current
        with turn:
            if batches:
                indexes = batches.popleft()
            else:
                while not (offsets := order(current) if current else []):
                    if not large or failed.is_set():
                        return None
                    if order_needed and unpublished:
                        if not idle:
                            return None
                        turn.wait()
                        continue
                    index = large.popleft()
                    if order_needed and index and 0 < rows[index][1] <= SMALL_FILE:
                        batch = SmallFiles([index])
                        unpublished.append(batch)
                        return batch
                    current = File(index)
                    unpublished.append(current)
                    if current.size == 0:
                        return Verification(current)
                file, indexes = current, None
        return SmallFiles(indexes) if indexes else Pieces(file, offsets)

    def lane(channel):
        under_way = deque()
        try:
            while not failed.is_set():
                while len(under_way) < depth and (work := take(not under_way)):
                    channel.send(work.request)
                    under_way.append(work)
                if not under_way:
                    return
                if after := under_way.popleft().finish(channel):
                    channel.send(after.request)
                    under_way.append(after)
        except BaseException:
            failed.set()
            with turn:
                turn.notify_all()
            raise

    writers = None
    if len(channels) == 1 and len(small) >= MAX_REQUESTS and len(folders) > 1 and not order_needed and os.name != "nt":
        writers = ThreadPoolExecutor(max_workers=4)
    pool = ThreadPoolExecutor(max_workers=len(channels))
    try:
        lanes = [pool.submit(lane, channel) for channel in channels]
        for ended in wait(lanes, return_when=FIRST_EXCEPTION).done:
            ended.result()
    except BaseException as exc:
        wait(lanes, timeout=5)  # A channel that is silent must not hold back the reason.
        for work in unpublished:
            if isinstance(work, File):
                with contextlib.suppress(OSError, ValueError):
                    work.stack.__exit__(type(exc), exc, exc.__traceback__)
        raise
    finally:
        pool.shutdown(wait=False)
        if writers is not None:
            writers.shutdown(wait=True, cancel_futures=True)
    if rows[0][1] is None:
        channels[0].send(REQUEST.pack(0, VERIFY, sums.total()))
        if channels[0].recv() != b"verified":
            raise OSError("Source tree verification failed")
    for index, detail in sorted(links.items(), key=lambda pair: "symlink" in pair[1]):
        parts = rows[index][0]
        with entry(parts) as (parent, leaf):
            current = parent.existing(leaf)
            if "hardlink" in detail and current is not None and receipt(current) == receipts[detail["hardlink"]]:
                receipts[index] = receipt(current)
                continue
            distinct(current)
            temp = ".dot-bridge-link-" + secrets.token_hex(16)
            if "symlink" in detail:
                target = child(root.path, detail.get("link_name", detail["symlink"]))
                relative = os.path.relpath(target, parent.path)
                directory = rows[entries[tuple(detail["symlink"])]][1] is None
                try:
                    os.symlink(relative, parent.at(temp), target_is_directory=directory, dir_fd=parent.dir_fd)
                except OSError as exc:
                    if getattr(exc, "winerror", None) != 1314:  # ERROR_PRIVILEGE_NOT_HELD
                        raise
                    denied_links[index] = "/".join(parts)
                    continue
            else:
                source = detail["hardlink"]
                with entry(rows[source][0]) as (origin, original):
                    if receipt(origin.stat(original)) != receipts[source]:
                        raise OSError("Hard link source changed during copy")
                    if os.name == "nt":
                        os.link(origin.at(original), parent.at(temp))
                    else:
                        os.link(original, temp, src_dir_fd=origin.fd, dst_dir_fd=parent.fd, follow_symlinks=False)
            try:
                after = parent.existing(leaf)
                if (after and stamp(after)) != (current and stamp(current)):
                    raise OSError("Destination changed during copy")
                if "hardlink" in detail and stamp(parent.stat(temp))[:-1] != receipts[source][:-1]:
                    raise OSError("Hard link source changed during copy")
                if "symlink" in detail:
                    if os.name == "nt":
                        # Some volumes allow creating a link but deny changes to its attributes.
                        with contextlib.suppress(OSError, OverflowError):
                            copy_windows.set_link_times(parent.at(temp), detail["times"])
                    else:
                        os.utime(temp, ns=tuple(detail["times"]), dir_fd=parent.fd, follow_symlinks=False)
                os.replace(parent.at(temp), parent.at(leaf), src_dir_fd=parent.dir_fd, dst_dir_fd=parent.dir_fd)
                info = parent.stat(leaf)
                publish(index, info)
                if "hardlink" in detail:
                    receipts[source] = receipt(info)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    parent.unlink(temp)
    # Creating each hard link changes the inode ctime for every name.
    for index, detail in links.items():
        if "hardlink" in detail:
            receipts[index] = receipts[detail["hardlink"]]
    if existing_tree:
        try:
            # Subtract only published names. A file at a denied link name remains an extra.
            # Counting also handles case-insensitive names. The receipt checks identities below.
            published_files = sum(size is not None for _, size in rows) - len(denied_links)
            extra_files = max(0, destination_files(root, progress) - published_files)
        except (OSError, RecursionError) as exc:
            # The user can copy into a writable directory without permission to list every existing subtree.
            count_error = f"Could not count additional destination files: {exc}"
    # A tree can take minutes to finish after its first file was published.
    # Check its names from the requested root before issuing the receipt.
    with parent_of(root.path) as (ancestor, leaf):
        if identity(ancestor.stat(leaf)) != identity(os.fstat(root.fd)):
            raise OSError("Destination changed during copy. Check the destination and repeat the copy.")
    for index, parent, leaf in pinned_entries(range(len(rows)), lambda index: index):
        if index in denied_links:
            continue
        if receipt(parent.stat(leaf)) != receipts[index]:
            raise OSError("Destination changed during copy. Check the destination and repeat the copy.")
        progress()
    for index in reversed(folders):
        if detail := metadata.get(str(index)):
            with entry(rows[index][0]) as (parent, leaf):
                with parent.subdir(leaf) as directory:
                    if receipt(os.fstat(directory.fd)) != receipts[index]:
                        raise OSError("Destination directory changed during copy")
                    if os.name == "nt":
                        apply_metadata(directory.fd, directory.path, detail)
                    elif index in existing_folders:
                        # A writable directory need only grant search permission for a merge.
                        try:
                            os.utime(".", ns=tuple(detail["times"]), dir_fd=directory.fd)
                        except PermissionError:
                            # A shared directory can grant file creation while only its owner may set explicit times.
                            denied_directory_times += 1
                    else:
                        fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=directory.fd)
                        try:
                            apply_metadata(fd, directory.path, detail)
                        finally:
                            os.close(fd)
    for channel in channels:
        channel.send(b"")
    progress(True)


def message(value):
    print(json.dumps(value), flush=True)
