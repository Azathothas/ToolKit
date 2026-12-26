# SPDX-License-Identifier: 0BSD
"""File protocol shared by the two copy endpoints. Each channel carries one outstanding piece."""

import contextlib
import errno
import functools
import hashlib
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


def stamp(st):
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def redirects(info):
    # Windows name-surrogate reparse tags include both symlinks and junctions.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & 0x20000000)


def redirected_path(path):
    try:
        return redirects(path.lstat())
    except FileNotFoundError:
        return False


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
        while request := channel.recv():
            index, offset, previous = REQUEST.unpack(request)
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
            if current != index:
                opened.close()
                file = opened.enter_context(path.open("rb", buffering=0))
                current = index
            if size is None or offset >= size or offset % PIECE:
                raise ValueError("Invalid piece request")
            digest, data = piece(file, offset, min(PIECE, size - offset))
            if stamp(os.fstat(file.fileno())) != expected:
                raise OSError(f"Source changed during read: {str(path)!r}")
            channel.send(digest + (b"" if digest == previous else data))


def lock(file):
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextlib.contextmanager
def staging(target):
    def destination_stat():
        try:
            return target.lstat()
        except FileNotFoundError:
            return None

    original = destination_stat()
    if original and not (stat.S_ISREG(original.st_mode) or stat.S_ISLNK(original.st_mode)):
        raise OSError("Expected a regular file at the destination")
    tag = hashlib.sha256(os.fsencode(target.name)).hexdigest()[:32]
    folder = target.parent / (".dot-bridge-copy-" + tag)
    try:
        folder.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        created = False
    info = folder.lstat()
    if (
        redirects(info)
        or not stat.S_ISDIR(info.st_mode)
        or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
    ):
        raise OSError("Unsafe copy staging directory")
    guard, part = folder / "lock", folder / "data"

    def private(path, flags=os.O_CREAT):
        fd = os.open(path, os.O_RDWR | flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
        file = os.fdopen(fd, "r+b", buffering=0)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not os.path.samestat(st, path.lstat()):
            file.close()
            raise OSError("Unsafe copy staging file")
        return file

    try:
        guard_file = private(guard, os.O_CREAT | os.O_EXCL)
        fresh = True
    except FileExistsError:
        guard_file = private(guard, 0)
        fresh = False
    with guard_file as held:
        lock(held)
        if not os.path.samestat(guard.lstat(), os.fstat(held.fileno())):
            raise OSError("Concurrent copy to destination")
        marker = b"dot_bridge compute copy v1\n" + os.fsencode(target.name)
        keep_dir = marker + b"\x00keep directory"
        stored = held.read(len(keep_dir) + 1)
        if fresh:
            try:
                if part.exists():
                    raise OSError("Destination staging name is already in use")
                stored = marker if created else keep_dir
                if held.write(stored) != len(stored):
                    raise OSError("Short write of copy staging marker")
                os.fsync(held.fileno())
            except OSError:
                # This attempt created the guard and has not opened any data file.
                held.close()
                guard.unlink()
                if created:
                    with contextlib.suppress(OSError):
                        folder.rmdir()
                raise
        elif stored not in (marker, keep_dir):
            raise OSError("Destination staging name is already in use")
        with private(part) as file:
            yield file
            if os.name != "nt":
                os.fchmod(file.fileno(), 0o600)
            os.fsync(file.fileno())
        current = destination_stat()
        if (current and stamp(current)) != (original and stamp(original)):
            raise OSError("Destination changed during copy")
        os.replace(part, target)
        if os.name != "nt":
            guard.unlink()
    if os.name == "nt":
        with contextlib.suppress(PermissionError, FileNotFoundError):
            guard.unlink()
    if stored == marker:
        with contextlib.suppress(OSError):
            folder.rmdir()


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
        if redirected_path(path):
            raise OSError("Symlink in destination tree")
        path = path / name
    return path


def receive(channels, target, manifest, event):
    rows = manifest["entries"]
    if target.is_dir() and rows[0][1] is not None:
        target = child(target, [manifest["name"]])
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

    def identity(path):
        info = path.lstat()
        return (info.st_dev, info.st_ino) if info.st_ino else os.path.normcase(os.path.realpath(path))

    with ThreadPoolExecutor(max_workers=len(channels)) as pool:
        for index, (parts, size) in enumerate(rows):
            path = child(target, parts)
            if published:
                with contextlib.suppress(FileNotFoundError):
                    if identity(path) in published:
                        raise OSError("Two source entries have the same destination")
            if size is None:
                if redirected_path(path):
                    raise OSError("Symlink in destination tree")
                path.mkdir(mode=0o700, exist_ok=True)
                published.add(identity(path))
                progress()
                continue
            with contextlib.ExitStack() as stack:
                file = stack.enter_context(staging(path))
                # Already-published files of an interrupted tree can supply
                # matching pieces too. Never follow a destination symlink.
                basis = None
                if not redirected_path(path) and path.is_file() and path.stat().st_size == size:
                    basis = stack.enter_context(path.open("rb", buffering=0))
                file.truncate(size)
                offsets = iter(range(0, size, PIECE))

                def stripe(channel):
                    nonlocal done, moved
                    while True:
                        with mutex:
                            offset = next(offsets, None)
                            if offset is None:
                                return
                            length = min(PIECE, size - offset)
                            staged, _ = piece(file, offset, length)
                            prior, saved = staged, b""
                            if basis is not None and staged == zero_hash(length):
                                prior, saved = piece(basis, offset, length)
                        channel.send(REQUEST.pack(index, offset, prior))
                        reply = channel.recv()
                        digest, data = reply[:32], reply[32:]
                        if len(digest) != 32:
                            raise OSError("Incomplete piece digest")
                        if data:
                            if len(data) != length or hashlib.sha256(data).digest() != digest:
                                raise OSError("Piece SHA-256 mismatch")
                        elif digest != prior and digest != zero_hash(length):
                            raise OSError("Missing piece data")
                        with mutex:
                            if digest != staged:
                                file.seek(offset)
                                content = data or (saved if digest == prior else b"") or bytes(length)
                                if file.write(content) != length:
                                    raise OSError("Short write during copy")
                            done += length
                            moved += len(data)
                            progress()

                list(pool.map(stripe, channels))
                channels[0].send(REQUEST.pack(index, VERIFY, bytes(32)))
                if channels[0].recv() != b"verified":
                    raise OSError("Source verification failed")
            published.add(identity(path))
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
