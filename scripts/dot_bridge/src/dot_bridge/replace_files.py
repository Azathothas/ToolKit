# SPDX-License-Identifier: 0BSD
"""Run on a Linux lease. Stage a verified workspace tree and publish it without overwriting a competing tree."""

import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


def digest(root):
    result = hashlib.sha256()

    def visit(path):
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        if not (directory or stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            raise ValueError("A link or special file needs inspection.")
        if info.st_mode & 0o7000 or os.listxattr(path):
            raise ValueError("Special permissions need inspection.")
        content = ""
        if not directory:
            with path.open("rb") as stream:
                content = hashlib.file_digest(stream, "sha256").hexdigest()
        entry = [str(path.relative_to(root)), info.st_mode, content]
        result.update(json.dumps(entry).encode() + b"\n")
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)
        after = path.lstat()
        if (info.st_ino, info.st_ctime_ns) != (after.st_ino, after.st_ctime_ns):
            raise ValueError("The source changed during inspection.")

    visit(root)
    return result.hexdigest()


def inventory(root, exclude=()):
    return {p.name: digest(p) for p in sorted(root.iterdir()) if p.name not in exclude}


def pack(root, archive, expected):
    if digest(root) != expected:
        raise ValueError("The source changed before copy.")
    with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
        staging = Path(folder) / "archive"
        with tarfile.open(staging, mode="w") as tar:
            tar.add(root, arcname="tree")
        os.replace(staging, archive)


def publish(tree, target):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(tree), -100, os.fsencode(target), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def install(target, archive, expected):
    if os.path.lexists(target):
        if digest(target) != expected:
            raise ValueError("Destination conflict. Both trees were kept.")
        return
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        with tarfile.open(archive, mode="r:") as tar:
            for member in tar:
                path = PurePosixPath(member.name)
                if (
                    not path.parts
                    or path.parts[0] != "tree"
                    or ".." in path.parts
                    or not (member.isfile() or member.isdir())
                ):
                    raise ValueError("Unsupported archive entry.")
                tar.extract(member, folder, filter="tar")
        tree = Path(folder) / "tree"
        if digest(tree) != expected:
            raise ValueError("The copied content or permissions changed.")
        publish(tree, target)


def batch_folder(ident):
    folder = Path.home() / ".cache" / "dot-bridge" / ("replace-" + ident)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("The staging directory is not private.")
    return folder


def main(verb, ident, disk_kind, disk, *args):
    if not re.fullmatch("[a-f0-9]{24}", ident):
        raise ValueError("Invalid replacement identity.")
    root = Path("/workspace")
    marker = Path("/etc/machine-id") if disk_kind == "machine_id" else root / ".dot-bridge-lease"
    if marker.is_symlink() or marker.read_text().strip() != disk or not disk:
        raise ValueError("Disk identity changed.")
    if verb == "inventory":
        if args:
            if any(Path(n).name != n or n in ("", ".", "..", ".dot-bridge-lease") for n in args):
                raise ValueError("Invalid trial input.")
            return {p.name: digest(p) for p in root.iterdir() if p.name in args}
        return inventory(root, exclude=(".dot-bridge-lease",) if disk_kind == "workspace" else ())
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
    name, expected = args
    if Path(name).name != name or name in ("", ".", "..") or not re.fullmatch("[a-f0-9]{64}", expected):
        raise ValueError("Invalid workspace entry.")
    archive = batch_folder(ident) / (expected + ".tar")
    if verb == "pack":
        pack(root / name, archive, expected)
    elif verb == "install":
        install(root / name, archive, expected)
    elif verb != "stage":
        raise ValueError("Unknown replacement step.")
    return str(archive)


if __name__ == "__main__":
    try:
        print(json.dumps(main(*sys.argv[1:])))
    except (ValueError, OSError, tarfile.TarError):
        sys.exit(1)
