# SPDX-License-Identifier: 0BSD
"""File protocol shared by the two copy endpoints. Bounded requests describe multiple independently verified pieces."""

import contextlib
import errno
import functools
import hashlib
import itertools
import json
import os
import stat
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PIECE = 1 << 20
REQUEST = struct.Struct("!IQ32s")
VERIFY = (1 << 64) - 1
WHOLE = VERIFY - 1
SMALL_FILE = 64 << 10
LENGTH = struct.Struct("!I")
MAX_REQUESTS = 512
WINDOW = 32  # Pieces in flight across all streams.


def stamp(st):
    if os.name == "nt":
        # An open file and its path report different ctimes, and only the path knows that .exe means executable.
        return st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_birthtime_ns
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def redirects(info):
    # Windows name-surrogate reparse tags include both symlinks and junctions.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & 0x20000000)


def inventory(root):
    rows = []

    def visit(path, parts):
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if redirects(info) or (not directory and not stat.S_ISREG(info.st_mode)):
            raise ValueError(f"Expected a regular file or directory: {str(path)!r}")
        rows.append((parts, None if directory else info.st_size, stamp(info)))
        if directory:
            for child in sorted(path.iterdir()):
                visit(child, [*parts, child.name])

    visit(root, [])
    return rows


@functools.lru_cache(maxsize=8)
def zero_hash(size):
    return hashlib.sha256(bytes(size)).digest()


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
    file.seek(offset)
    data = file.read(size)
    if len(data) != size:
        raise OSError("Short read during copy")
    digest = hashlib.sha256(data).digest()
    return digest, b"" if digest == zero_hash(size) else data


def serve(channel, root, rows):
    with contextlib.ExitStack() as opened:
        current = None
        while batch := channel.recv():
            if len(batch) > MAX_REQUESTS * REQUEST.size:
                raise ValueError("Too many piece requests")
            packed = bytearray()
            for index, offset, previous in REQUEST.iter_unpack(batch):
                parts, size, expected = rows[index]
                path = root.joinpath(*parts)
                if stamp(path.lstat()) != expected:
                    raise OSError(f"Source changed during copy: {str(path)!r}")
                if offset == VERIFY:
                    if index == 0 and size is None:
                        for names, _, original in rows[1:]:
                            if stamp(root.joinpath(*names).lstat()) != original:
                                raise OSError("Source tree changed during copy")
                    channel.send(b"verified")
                    continue
                whole = offset == WHOLE
                if whole:
                    if size is None or not 0 < size <= SMALL_FILE:
                        raise ValueError("Invalid small file request")
                    offset = 0
                if current != index:
                    opened.close()
                    file = opened.enter_context(path.open("rb", buffering=0))
                    current = index
                if size is None or offset >= size or offset % PIECE:
                    raise ValueError("Invalid piece request")
                digest, data = piece(file, offset, min(PIECE, size - offset))
                if stamp(os.fstat(file.fileno())) != expected:
                    raise OSError(f"Source changed during read: {str(path)!r}")
                if whole and stamp(path.lstat()) != expected:
                    raise OSError(f"Source changed during read: {str(path)!r}")
                reply = digest + (b"" if digest == previous else data)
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
    digest, data = reply[:32], reply[32:]
    if len(digest) != 32:
        raise OSError("Incomplete piece digest")
    if data:
        if len(data) != length or hashlib.sha256(data).digest() != digest:
            raise OSError("Piece SHA-256 mismatch")
    elif digest != prior and digest != zero_hash(length):
        raise OSError("Missing piece data")
    content = data or (saved if digest == prior else b"")
    return digest, content, len(data)


def lock(file):
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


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
            fd = os.open(name, getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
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
def stage_at(parent, name):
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
        with staged_file(name, folder, created) as (file, remove):
            if remove and not created:
                cleanup.callback(remove_directory, info)
            yield file
            if os.name != "nt":
                os.fchmod(file.fileno(), 0o600)
            os.fsync(file.fileno())
            current = parent.existing(name)
            if (current and stamp(current)) != (original and stamp(original)):
                raise OSError("Destination changed during copy")
            if not os.path.samestat(os.fstat(file.fileno()), folder.stat("data")):
                raise OSError("Staged file changed during copy")
            if os.name == "nt":
                copy_windows.check_path(file.fileno(), folder.path / "data")
            os.replace(folder.at("data"), parent.at(name), src_dir_fd=folder.dir_fd, dst_dir_fd=parent.dir_fd)
            if os.name == "nt":
                copy_windows.check_path(file.fileno(), parent.path / name)


@contextlib.contextmanager
def staged_file(name, folder, created):
    def private(entry, flags=os.O_CREAT):
        fd = folder.open(entry, os.O_RDWR | flags, share_delete=(entry == "data"))
        file = os.fdopen(fd, "r+b", buffering=0)
        try:
            st = os.fstat(fd)
            entry_stat = folder.stat(entry)
            if (
                redirects(entry_stat)
                or not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or not os.path.samestat(st, entry_stat)
            ):
                raise OSError("Unsafe copy staging file")
        except BaseException:
            file.close()
            raise
        return file

    try:
        guard_file = private("lock", os.O_CREAT | os.O_EXCL)
        fresh = True
    except FileExistsError:
        guard_file = private("lock", 0)
        fresh = False
    with guard_file as held:
        lock(held)
        if not os.path.samestat(folder.stat("lock"), os.fstat(held.fileno())):
            raise OSError("Concurrent copy to destination")
        marker = b"dot_bridge compute copy v1\n" + os.fsencode(name)
        keep_dir = marker + b"\x00keep directory"
        stored = held.read(len(keep_dir) + 1)
        if fresh:
            try:
                if folder.existing("data") is not None:
                    raise OSError("Destination staging name is already in use")
                stored = marker if created else keep_dir
                if held.write(stored) != len(stored):
                    raise OSError("Short write of copy staging marker")
                os.fsync(held.fileno())
            except OSError:
                # This attempt created the guard and has not opened any data file.
                held.close()
                folder.unlink("lock")
                raise
        elif stored not in (marker, keep_dir):
            raise OSError("Destination staging name is already in use")
        with private("data") as file:
            yield file, stored == marker
        if os.name != "nt":
            folder.unlink("lock")
    if os.name == "nt":
        with contextlib.suppress(PermissionError, FileNotFoundError):
            folder.unlink("lock")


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


def receive(channels, target, manifest, event):
    rows = manifest["entries"]
    tree = rows[0][1] is None
    if rows[0][0] or (not tree and len(rows) != 1):
        raise ValueError("Invalid source manifest root")
    with contextlib.ExitStack() as stack:
        parent, name = stack.enter_context(parent_of(target))
        if tree:
            parent.mkdir(name)
        info = parent.existing(name)
        if info and redirects(info):
            # A link to a directory used to be rejected before appending the source name.
            if tree or stat.S_ISDIR(info.st_mode) or parent.links_to_directory(name):
                raise OSError("Symlink or junction in destination tree")
        if tree or (info and stat.S_ISDIR(info.st_mode)):
            parent = stack.enter_context(parent.subdir(name))
            name = "." if tree else child(Path(), [manifest["name"]]).name
        receive_at(channels, parent, name, rows, event)


def receive_at(channels, root, name, rows, event):
    total = sum(size or 0 for _, size in rows)
    done = moved = 0
    started = last = time.monotonic()
    mutex = threading.Lock()

    def progress(final=False):
        nonlocal last
        now = time.monotonic()
        if final or now - last >= 0.4:
            report = {"bytes": done, "total": total, "sent": moved, "rate": moved / max(0.001, now - started)}
            if final:
                report["published"] = True
            event(report)
            last = now

    # Actual filesystem identity also catches Unicode and short-name aliases.
    published = set()

    def identity(info):
        if not info.st_ino:
            raise OSError("Cannot verify destination file identity")
        return info.st_dev, info.st_ino

    @contextlib.contextmanager
    def entry(parts):
        relative = child(Path(), parts)
        with contextlib.ExitStack() as parents:
            parent = root
            for component in relative.parts[:-1]:
                parent = parents.enter_context(parent.subdir(component))
            yield parent, relative.name or name

    def small_end(start):
        end = start
        amount = 0
        while end < min(len(rows), start + MAX_REQUESTS):
            size = rows[end][1]
            if not size or size > SMALL_FILE or amount + size + 32 + LENGTH.size > PIECE:
                break
            amount += size + 32 + LENGTH.size
            end += 1
        return end

    @contextlib.contextmanager
    def open_basis(parent, leaf, current, size):
        if current and not redirects(current) and stat.S_ISREG(current.st_mode) and current.st_size == size:
            with os.fdopen(parent.open(leaf, os.O_RDONLY), "rb", buffering=0) as basis:
                if stamp(os.fstat(basis.fileno())) != stamp(current):
                    raise OSError("Destination changed during copy")
                yield basis
        else:
            yield None

    def small_files(start, end):
        nonlocal done, moved
        pending = []
        request = bytearray()
        for index in range(start, end):
            parts, size = rows[index]
            with entry(parts) as (parent, leaf):
                current = parent.existing(leaf)
                prior, saved = zero_hash(size), b""
                with open_basis(parent, leaf, current, size) as basis:
                    if basis is not None:
                        prior, saved = piece(basis, 0, size)
                        if stamp(os.fstat(basis.fileno())) != stamp(current):
                            raise OSError("Destination changed during copy")
                request.extend(REQUEST.pack(index, WHOLE, prior))
                pending.append((parts, size, current, prior, saved))
        channel = channels[0]
        channel.send(request)
        replies = memoryview(channel.recv())
        for parts, size, before, prior, saved in pending:
            if len(replies) < LENGTH.size:
                raise OSError("Missing small file reply")
            length = LENGTH.unpack_from(replies)[0]
            if not 32 <= length <= min(len(replies) - LENGTH.size, size + 32):
                raise OSError("Invalid small file reply length")
            digest, content, sent = checked_piece(replies[LENGTH.size : LENGTH.size + length], size, prior, saved)
            replies = replies[LENGTH.size + length :]
            with entry(parts) as (parent, leaf):
                current = parent.existing(leaf)
                if current and identity(current) in published:
                    raise OSError("Two source entries have the same destination")
                if (current and stamp(current)) != (before and stamp(before)):
                    raise OSError("Destination changed during copy")
                if (
                    current
                    and stat.S_ISREG(current.st_mode)
                    and not redirects(current)
                    and current.st_size == size
                    and current.st_nlink == 1
                    and digest == prior
                    and (os.name == "nt" or (stat.S_IMODE(current.st_mode) == 0o600 and current.st_uid == os.getuid()))
                    and parent.existing(staging_name(leaf)) is None
                ):
                    result = identity(current)
                else:
                    with stage_at(parent, leaf) as file:
                        result = identity(os.fstat(file.fileno()))
                        file.truncate(0)
                        if content and file.write(content) != size:
                            raise OSError("Short write during copy")
                        file.truncate(size)
                published.add(result)
            moved += sent
            done += size
            progress()
        if replies:
            raise OSError("Unexpected extra small file reply")

    with ThreadPoolExecutor(max_workers=len(channels)) as pool:
        next_file = 0
        for index, (parts, size) in enumerate(rows):
            if index < next_file:
                continue
            next_file = small_end(index)
            if next_file - index >= 2:
                small_files(index, next_file)
                continue
            with entry(parts) as (parent, leaf), contextlib.ExitStack() as stack:
                current = parent.existing(leaf)
                if current and identity(current) in published:
                    raise OSError("Two source entries have the same destination")
                if size is None:
                    parent.mkdir(leaf)
                    with parent.subdir(leaf) as directory:
                        published.add(identity(os.fstat(directory.fd)))
                    progress()
                    continue
                file = stack.enter_context(stage_at(parent, leaf))
                result = identity(os.fstat(file.fileno()))
                basis = stack.enter_context(open_basis(parent, leaf, current, size))
                file.truncate(size)
                offsets = iter(range(0, size, PIECE))

                def stripe(channel):
                    nonlocal done, moved
                    while True:
                        with mutex:
                            batch = list(itertools.islice(offsets, max(1, WINDOW // len(channels))))
                            if not batch:
                                return
                            pending = []
                            request = bytearray()
                            for offset in batch:
                                length = min(PIECE, size - offset)
                                staged, _ = piece(file, offset, length)
                                prior, saved = staged, b""
                                if basis is not None and staged == zero_hash(length):
                                    prior, saved = piece(basis, offset, length)
                                request.extend(REQUEST.pack(index, offset, prior))
                                pending.append((offset, length, staged, prior, saved))
                        channel.send(request)
                        for offset, length, staged, prior, saved in pending:
                            digest, content, sent = checked_piece(channel.recv(), length, prior, saved)
                            with mutex:
                                if digest != staged:
                                    file.seek(offset)
                                    if file.write(content or bytes(length)) != length:
                                        raise OSError("Short write during copy")
                                done += length
                                moved += sent
                                progress()

                list(pool.map(stripe, channels))
                channels[0].send(REQUEST.pack(index, VERIFY, bytes(32)))
                if channels[0].recv() != b"verified":
                    raise OSError("Source verification failed")
            published.add(result)
            progress()
    if rows[0][1] is None:
        channels[0].send(REQUEST.pack(0, VERIFY, bytes(32)))
        if channels[0].recv() != b"verified":
            raise OSError("Source tree verification failed")
    for channel in channels:
        channel.send(b"")
    progress(True)


def message(value):
    print(json.dumps(value), flush=True)
