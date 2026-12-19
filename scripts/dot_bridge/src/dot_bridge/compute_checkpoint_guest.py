"""Collect regular workspace files into a private, fixed-size multipart ZIP on a Linux guest."""

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import zipfile
from contextlib import ExitStack
from pathlib import Path

PART = 4 * 1024 * 1024
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def scan(workspace, declared, archive=None):
    manifest = {}

    def take(parent, name, rel):
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(before.st_mode):
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            try:
                if not os.path.samestat(before, os.fstat(fd)):
                    raise ValueError("Directory changed")
                for child in sorted(os.listdir(fd)):
                    take(fd, child, rel + "/" + child)
            finally:
                os.close(fd)
            return
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or rel in manifest:
            raise ValueError("Expected a unique regular file")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with ExitStack() as stack:
            source = stack.enter_context(os.fdopen(fd, "rb"))
            opened = os.fstat(fd)
            if not os.path.samestat(before, opened) or opened.st_nlink != 1:
                raise ValueError("File changed")
            target = stack.enter_context(archive.open(rel, "w", force_zip64=True)) if archive else None
            digest = hashlib.sha256()
            size = 0
            while chunk := source.read(PART):
                digest.update(chunk)
                size += len(chunk)
                if target:
                    target.write(chunk)
            after = os.fstat(fd)
            if size != opened.st_size or after.st_ctime_ns != opened.st_ctime_ns:
                raise ValueError("File changed during copy")
            manifest[rel] = [opened.st_dev, opened.st_ino, opened.st_ctime_ns, size, digest.hexdigest()]

    with ExitStack() as stack:
        root = os.open(workspace, DIR_FLAGS)
        stack.callback(os.close, root)
        for relative in declared:
            parts = relative.split("/")
            if any(part in ("", ".", "..") for part in parts):
                raise ValueError("Invalid output path")
            with ExitStack() as parents:
                parent = root
                for part in parts[:-1]:
                    parent = os.open(part, DIR_FLAGS, dir_fd=parent)
                    parents.callback(os.close, parent)
                take(parent, parts[-1], relative)
    return manifest


def collect(workspace, directory, declared):
    directory.mkdir(mode=0o700)
    try:
        archive = directory / "output.zip"
        with zipfile.ZipFile(archive, "x") as output:
            manifest = scan(workspace, declared, output)
        if scan(workspace, declared) != manifest:
            raise ValueError("Output set changed during collection")
        digest = hashlib.sha256()
        # The archive stays on disk until every part has been written.
        if shutil.disk_usage(directory).free < archive.stat().st_size:
            raise OSError(errno.ENOSPC, "Insufficient space for checkpoint parts")
        with archive.open("rb") as source:
            index = 0
            while data := source.read(PART):
                (directory / str(index)).write_bytes(data)
                digest.update(data)
                index += 1
        size = archive.stat().st_size
        archive.unlink()
        return {"bytes": size, "sha256": digest.hexdigest(), "files": len(manifest)}
    except BaseException:
        shutil.rmtree(directory)
        raise


def collect_once(workspace, directory, declared):
    """The token names one immutable collection, including after a lost reply."""
    import fcntl

    parent = os.open(directory.parent, DIR_FLAGS)
    try:
        fcntl.flock(parent, fcntl.LOCK_EX)
        try:
            stage = os.open(directory.name, DIR_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            pending = directory.with_name(directory.name + ".building")
            # The exclusive directory lock fences collectors for this token, including one whose reply was lost.
            if pending.exists():
                meta = pending.lstat()
                if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                    raise ValueError("invalid partial collection") from None
                shutil.rmtree(pending)
            info = collect(workspace, pending, declared)
            with (pending / "receipt.json").open("x") as stream:
                json.dump(info, stream)
                stream.flush()
                os.fsync(stream.fileno())
            pending.rename(directory)
            os.fsync(parent)
            return info
        try:
            fd = os.open("receipt.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=stage)
            with os.fdopen(fd) as stream:
                meta = os.fstat(fd)
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > 512:
                    raise ValueError("invalid collection receipt")
                return json.load(stream)
        finally:
            os.close(stage)
    finally:
        os.close(parent)


if __name__ == "__main__":
    token, paths, lease = sys.argv[1:]
    if not re.fullmatch("[a-f0-9]{32}", token) or not re.fullmatch("env-[a-f0-9]{32}", lease):
        raise ValueError("Invalid checkpoint attempt")
    # Staging lives in the lease's own state directory, never in /tmp or the platform's own state.
    leases = Path.home() / ".local/state/dot-bridge-cloud-worker/leases"
    (leases / lease).mkdir(mode=0o700, parents=True, exist_ok=True)
    print(json.dumps(collect_once("/workspace", leases / lease / ("checkpoint-" + token), json.loads(paths))))
