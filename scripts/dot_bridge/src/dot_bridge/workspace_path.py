# SPDX-License-Identifier: 0BSD
# workspace_path.py
import errno
import re
import stat
from pathlib import Path

_INVALID = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_RESERVED = re.compile("CON|PRN|AUX|NUL|CLOCK\\$|CONIN\\$|CONOUT\\$|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3]")


def _check_name(name: str) -> None:
    if (
        not name
        or name.startswith(".")
        or name.endswith((" ", "."))
        or _INVALID.search(name)
        or _RESERVED.fullmatch(name.partition(".")[0].rstrip(" ").upper())
    ):
        raise ValueError("Invalid workspace path component")


def _check_node(node: Path, *, directory: bool, create: bool = False, ancestor: bool = False) -> None:
    try:
        info = node.lstat()
    except FileNotFoundError:
        if create and not directory:
            return
        raise

    attrs = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Links and reparse points are forbidden")
    if not ancestor and (
        attrs & stat.FILE_ATTRIBUTE_HIDDEN or getattr(info, "st_flags", 0) & getattr(stat, "UF_HIDDEN", 0)
    ):
        raise ValueError("Hidden entries are forbidden")

    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "Not a directory", str(node))
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Expected a regular file with exactly one link")


def checked_path(root: Path, path: str, *, directory: bool = False, create: bool = False) -> Path:
    if not isinstance(path, str):
        raise TypeError("Workspace path must be a string")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Workspace path must be encodable as UTF-8") from exc

    parts = [] if directory and path == "." else path.split("/")
    for part in parts:
        _check_name(part)

    node = root.absolute()
    for parent in reversed(node.parents):
        _check_node(parent, directory=True, ancestor=True)
    if node.name:
        _check_name(node.name)
    _check_node(node, directory=True)

    for index, part in enumerate(parts, 1):
        node = node / part
        final = index == len(parts)
        _check_node(node, directory=directory or not final, create=create and final)

    return node
