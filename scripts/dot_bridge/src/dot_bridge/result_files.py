# SPDX-License-Identifier: 0BSD
"""Write a worker's answer, or the files it emitted, into an allowed local folder.

`worker_result(save_to=...)` writes the full answer to one file; `worker_result(extract_files=true)` parses
`=== FILE: relative/path ===` blocks (or ```` ```lang path=relative/path ```` fences) and writes each
file. Both keep the text out of the caller's context.

Rules, checked before anything is written:

* every path is relative to the allowed root (the MCP server's working directory, or `mcp
  --result-root DIR`); absolute paths, drive letters, UNC paths, `..`, empty components, control and
  Windows-invalid characters, reserved device names, `.git` components and 8.3 short-name aliases
  (`GIT~1`) are refused; an existing component that resolves to `.git` is refused too;
* no component under the root may be a symlink, junction or other reparse point, and the resolved parent
  must stay inside the root (checked again after the folders are created and after the write);
* an existing file is never replaced unless `overwrite=true` (and never when it is a link); a replaced
  file keeps its mode;
* extraction is all or nothing for validation: one bad path, a duplicate, or a file that is also another
  file's folder (`a` and `a/b`, case-insensitively) refuses the whole set;
* every file is written to a temporary name and moved into place, with cleanup restricted to its own temporary file.

Parsing splits on `\\n` only (a `\\r\\n` file keeps its `\\r`; U+2028, form feeds and the like stay content),
recognises markers without backtracking regexes, and refuses answers over MAX_PARSE_CHARS.

Extraction also reports half-open character spans in the original answer.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
from collections import Counter
from contextlib import ExitStack, contextmanager, suppress
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from .profile_paths import creation_mode
from .errors import ValidationError
from .workspace_path import _INVALID, _RESERVED

# Combined UTF-8 content of FILE blocks returned to an HTTP client.
MAX_RESULT_FILE_BYTES = 1024 * 1024

MAX_FILES = 200
MAX_PATH_CHARS = 400
# An answer larger than this is not parsed for FILE blocks (save_to still writes it whole).
MAX_PARSE_CHARS = 32 * 1024 * 1024
# Limit marker parsing independently of the answer size.
MAX_MARKER_CHARS = MAX_PATH_CHARS + 64
# Workers also write ```file name="a.txt" and ```file:a.txt.
# Colon labels and ```file c.txt count only when they fill the info string.
FENCE_PLAIN = re.compile(r"""file[ \t]+([^\s=`'"]+)""", re.IGNORECASE)
FENCE_FILE_NAME = re.compile(r"^((?:[A-Za-z0-9_+.#-]+[ \t]+)?)file[ \t]+name[ \t]*=[ \t]*", re.IGNORECASE)
FENCE_COLON = re.compile(
    r"(?:(?P<tag>[A-Za-z0-9_+.#-]+)[ \t]+)?(?:file|path|filename):[ \t]*(?P<path>\"[^\"]+\"|'[^']+'|[^\s\"'`]+)",
    re.IGNORECASE,
)
FENCE_OPEN = re.compile(r"^(?P<fence>`{3,}+|~{3,}+)(?P<info>.*)$")
FENCE_LABEL = re.compile(r"(?:^|\s)(?:path|file|filename)\s*=", re.I)
FENCE_COLON_LABEL = re.compile(r"^(?:[\w+.#-]+[ \t]+)?(?:file|path|filename)\s*:\s*", re.I)
FENCE_PLAIN_LABEL = re.compile(r"^file[ \t]+", re.I)
FENCE_PATH = re.compile(
    r"""(?:(?P<tag>[^\s='"`]+)\s+)?(?:path|file|filename)\s*=\s*"""
    r"""(?:"([^"]+)"|'([^']+)'|((?!(?:path|file|filename)=)[^\s'"`]+))"""
)
# The shape of a DOS 8.3 short name (`GIT~1`, `PROGRA~2.TXT`): such a component can alias any long name.
# `=== END FILE (no final newline) ===` drops the LF that separates the content from the marker line.
NO_FINAL_NEWLINE = re.compile(r"\(\s*no\s+final\s+newline\s*\)\Z", re.IGNORECASE)
SHORT_NAME = re.compile(r"^[^~]{1,8}~[0-9]+(\.[^.]{0,3})?$")


def _umask() -> int:
    if sys.platform == "win32":
        return 0
    old = os.umask(0)
    os.umask(old)
    return old


NEW_FILE_MODE = 0o666 & ~_umask()


class ResultFileError(ValidationError):
    code = "result_file_refused"


def _collision(name: str) -> ResultFileError:
    return ResultFileError(
        f"{name!r} exists. Choose another dest or pass overwrite=true to replace it.", details={"written": []}
    )


def _is_link(info: os.stat_result) -> bool:
    attrs = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def checked_root(path: Path) -> Path:
    """Recheck at use time so a workspace replaced by a link cannot redirect a later call."""
    try:
        for part in (path, *path.parents):
            if part.name.lower() == ".git" or _is_link(part.lstat()):
                raise ResultFileError("Workspace roots cannot contain links or .git.")
        if not path.is_dir():
            raise ResultFileError("The workspace root is not a directory.")
        if path.resolve(strict=True) != path:
            raise ResultFileError("The workspace root changed during resolution.")
        return path
    except (ValueError, RuntimeError, OSError) as exc:
        raise ResultFileError("The workspace root is unavailable.") from exc


def check_relative(path: Any) -> list[str]:
    """The components of a safe relative path, or ResultFileError."""
    if not isinstance(path, str) or not path.strip():
        raise ResultFileError("A file path is required.")
    raw = path
    if len(raw) > MAX_PATH_CHARS:
        raise ResultFileError("The file path is too long.")
    if raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw) or raw.startswith("~"):
        raise ResultFileError(f"Absolute paths are refused: {raw[:80]!r}. Use a path relative to the result root.")
    parts = raw.replace("\\", "/").split("/")
    for part in parts:
        if part in ("", "."):
            raise ResultFileError(f"Empty or '.' path components are refused: {raw[:80]!r}.")
        if part == "..":
            raise ResultFileError(f"'..' is refused: {raw[:80]!r}. Use a path relative to the result root.")
        if part.lower() == ".git":
            raise ResultFileError(f"Writing into .git is refused: {raw[:80]!r}.")
        if SHORT_NAME.match(part):
            raise ResultFileError(f"8.3 short-name components are refused (they alias other names): {part[:60]!r}.")
        if (
            part.endswith((" ", "."))
            or _INVALID.search(part)
            or _RESERVED.fullmatch(part.partition(".")[0].rstrip(" ").upper())
        ):
            raise ResultFileError(f"Invalid or reserved file name {part[:60]!r}.")
    return parts


def _parts(rel: str, base: str | None) -> list[str]:
    return (check_relative(base) if base not in (None, "", ".") else []) + check_relative(rel)


def _validated_names(files: list[tuple[str, str | bytes]], base: str | None) -> list[str]:
    if not files:
        raise ResultFileError(
            "No files found in the answer. Ask the worker to emit '=== FILE: relative/path ===' blocks."
        )
    if len(files) > MAX_FILES:
        raise ResultFileError(f"At most {MAX_FILES} files per call.")
    names = ["/".join(_parts(rel, base)) for rel, _ in files]
    _check_conflicts([(name, f"files[{i}]") for i, name in enumerate(names)])
    return names


def _check_conflicts(entries: list[tuple[str, str]], *, argument: str = "files") -> None:
    """Check normalised paths while both sources are still available."""

    def conflict(first: tuple[str, str], second: tuple[str, str], reason: str) -> None:
        (path, source), (other, origin) = first, second
        if "save_to" in (source, origin):
            advice = "Call worker_result with a separate save_to path."
        elif argument == "extract_files":
            if source == origin:
                advice = "Call worker_send to request distinct paths."
            else:
                advice = "Call worker_result separately for each assignment."
        elif argument == "export_artifacts":
            advice = "Call worker_result without export_artifacts to inspect the original paths."
        else:
            advice = f"Call worker_result with distinct {argument} paths."
        raise ResultFileError(f"{reason}. {source} {path!r} conflicts with {origin} {other!r}. {advice}")

    seen = {}
    for path, source in entries:
        key = path.casefold()
        if key in seen:
            reason = "A path appears twice" if argument == "files" else "Duplicate path"
            conflict(seen[key], (path, source), reason)
        seen[key] = path, source
    for key, entry in seen.items():
        parts = key.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix in seen:
                conflict(seen[prefix], entry, "A path serves as both a file and a folder")


def _expected_paths(paths: list[str]) -> list[str]:
    names = ["/".join(check_relative(path)) for path in paths]
    _check_conflicts([(path, f"expected_files[{i}]") for i, path in enumerate(names)], argument="expected_files")
    return names


def check_extraction_paths(files, spans, args) -> None:
    """Keep the caller's paths distinct from each assignment's emitted paths."""
    entries = [
        ("/".join(_parts(path, args.get("dest"))), f"extract_files from assignment {span['name']!r}")
        for (path, _), span in zip(files, spans, strict=True)
    ]
    if save := args.get("save_to"):
        entries.append(("/".join(check_relative(save)), "save_to"))
    if len(entries) > MAX_FILES:
        raise ResultFileError(f"At most {MAX_FILES} files per call.")
    _check_conflicts(entries, argument="extract_files")
    if expected := args.get("expected_files"):
        _expected_paths(expected)


def _metadata(name: str, data: bytes) -> dict[str, Any]:
    return {"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def check_inline_size(files):
    remaining = MAX_RESULT_FILE_BYTES
    for _, content in files:
        remaining -= len(content if isinstance(content, bytes) else content.encode("utf-8"))
        if remaining < 0:
            raise ResultFileError("Extracted files exceed 1 MiB. Request one assignment or page the answer.")


def client_files(files: list[tuple[str, str | bytes]], base: str | None = None) -> list[dict[str, Any]]:
    """Return a complete, bounded set without consulting the server's filesystem."""
    names = _validated_names(files, base)
    check_inline_size(files)
    result = []
    for name, (_, content) in zip(names, files, strict=True):
        data = content if isinstance(content, bytes) else content.encode("utf-8")
        if isinstance(content, bytes):
            result.append(
                {**_metadata(name, data), "encoding": "base64", "content": base64.b64encode(data).decode("ascii")}
            )
        else:
            result.append({**_metadata(name, data), "content": content})
    return result


def _same_object(expected: os.stat_result, actual: os.stat_result) -> bool:
    return bool(expected.st_ino) and not _is_link(actual) and os.path.samestat(expected, actual)


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel.CreateFileW
    _create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _create_file.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _set_info = _kernel.SetFileInformationByHandle
    _set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _set_info.restype = wintypes.BOOL

    def _windows_open(path: Path, *, directory=False, create=False) -> int:
        # Open the component itself, including reparse points. Deny delete
        # sharing (rename) and write sharing (in-place reparse changes).
        flags = 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
        access = 0x80  # FILE_READ_ATTRIBUTES
        if directory:
            # Windows excludes metadata-only opens from share checks.
            access |= 0x20  # FILE_TRAVERSE
            flags |= 0x02000000  # FILE_FLAG_BACKUP_SEMANTICS
        elif create:
            access |= 0x40000000 | 0x10000  # GENERIC_WRITE | DELETE
        else:
            access |= 0x80000000  # GENERIC_READ
        handle = _create_file(str(path), access, 1, None, 1 if create else 3, flags, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_WRONLY if create else os.O_RDONLY))
        except BaseException:
            _kernel.CloseHandle(handle)
            raise

    class _RenameInfo(ctypes.Structure):
        _fields_ = [
            ("replace", wintypes.BOOL),
            ("root", wintypes.HANDLE),
            ("size", wintypes.DWORD),
            ("name", wintypes.WCHAR * 1),
        ]

    _ntdll = ctypes.WinDLL("ntdll")
    _rename = _ntdll.NtSetInformationFile
    _rename.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.LPVOID, wintypes.ULONG, ctypes.c_int]
    _rename.restype = wintypes.LONG
    _ntdll.RtlNtStatusToDosError.argtypes = [wintypes.LONG]
    _ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG

    def _windows_publish(fd: int, leaf: str, overwrite: bool) -> None:
        # Native FileRenameInformation with a null root and a single component
        # renames within the source directory. The Win32 wrapper expands a
        # relative name against the process working directory.
        if check_relative(leaf) != [leaf]:
            raise ResultFileError("Expected a single destination file name.")
        name = leaf.encode("utf-16-le")
        buf = ctypes.create_string_buffer(ctypes.sizeof(_RenameInfo) + len(name))
        info = _RenameInfo.from_buffer(buf)
        info.replace = overwrite
        info.size = len(name)
        ctypes.memmove(ctypes.addressof(buf) + _RenameInfo.name.offset, name, len(name))
        io_status = (ctypes.c_void_p * 2)()
        status = _rename(msvcrt.get_osfhandle(fd), io_status, buf, len(buf), 10)
        if status < 0:
            raise ctypes.WinError(_ntdll.RtlNtStatusToDosError(status))

    def _windows_discard(fd: int) -> None:
        # FileDispositionInfo deletes only the file opened by this operation.
        delete = wintypes.BOOL(True)
        if not _set_info(msvcrt.get_osfhandle(fd), 4, ctypes.byref(delete), ctypes.sizeof(delete)):
            raise ctypes.WinError(ctypes.get_last_error())


@dataclass
class _PinnedParent:
    path: Path
    fd: int
    chain: list[tuple[Path, os.stat_result]]

    def verify(self) -> None:
        for path, expected in self.chain:
            if not _same_object(expected, path.lstat()):
                raise ResultFileError("A directory changed during file access.")

    def inspect(self, leaf: str) -> os.stat_result:
        if sys.platform == "win32":
            return (self.path / leaf).lstat()
        return os.stat(leaf, dir_fd=self.fd, follow_symlinks=False)

    def open_file(self, leaf: str, *, create: bool = False) -> int:
        self.verify()
        if sys.platform == "win32":
            return _windows_open(self.path / leaf, create=create)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL if create else os.O_RDONLY | os.O_NONBLOCK
        return os.open(leaf, flags | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)

    def verify_file(self, leaf: str, fd: int, expected: os.stat_result, *, single_link=False) -> None:
        opened = os.fstat(fd)
        current = self.inspect(leaf)
        if single_link and any(
            not stat.S_ISREG(info.st_mode) or getattr(info, "st_nlink", None) != 1
            for info in (expected, opened, current)
        ):
            raise ResultFileError("Expected a single-link regular file.")
        if not stat.S_ISREG(opened.st_mode) or not _same_object(expected, opened):
            raise ResultFileError("The opened file differs from the checked regular file.")
        if not _same_object(opened, current):
            raise ResultFileError("A file changed during access.")
        self.verify()

    @contextmanager
    def stage(self, leaf: str, data: bytes | BinaryIO, overwrite: bool, mode: int | None = 0o600):
        """Keep the temporary file and its directory pinned until commit or cleanup."""
        try:
            previous = self.inspect(leaf)
        except FileNotFoundError:
            previous = None
        if previous is not None and (not overwrite or _is_link(previous) or not stat.S_ISREG(previous.st_mode)):
            raise ResultFileError(f"Cannot replace {leaf!r}. Check the file and overwrite option.")
        temp = ".dot-bridge-" + secrets.token_hex(16)
        fd = self.open_file(temp, create=True)
        published = False
        try:
            created = os.fstat(fd)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                if hasattr(data, "read"):
                    shutil.copyfileobj(data, stream)
                else:
                    stream.write(data)
                stream.flush()
                os.fsync(fd)
            if sys.platform != "win32":
                os.fchmod(
                    fd,
                    mode or (stat.S_IMODE(previous.st_mode) if previous else creation_mode(self.path, NEW_FILE_MODE)),
                )

            def publish():
                nonlocal published
                if previous and not _same_object(previous, self.inspect(leaf)):
                    raise ResultFileError("The overwrite target changed during export.")
                self.verify_file(temp, fd, created)
                if sys.platform == "win32":
                    _windows_publish(fd, leaf, previous is not None)
                elif previous:
                    os.replace(temp, leaf, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                else:
                    os.link(temp, leaf, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
                published = True
                self.verify_file(leaf, fd, created)

            yield publish, lambda: published
        finally:
            try:
                if sys.platform == "win32":
                    if not published:
                        _windows_discard(fd)
                elif not published or previous is None:
                    with suppress(FileNotFoundError):
                        if _same_object(os.fstat(fd), self.inspect(temp)):
                            os.unlink(temp, dir_fd=self.fd)
            finally:
                os.close(fd)


@contextmanager
def pinned_parent(root: Path, directories: list[str], root_info: os.stat_result, *, create=False):
    """Hold every directory from the volume root until the operation and cleanup finish."""
    windows = sys.platform == "win32"
    if not windows and not (
        os.name == "posix"
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and {os.open, os.mkdir, os.stat, os.link, os.rename, os.unlink} <= os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
        and os.link in os.supports_follow_symlinks
    ):
        raise ResultFileError("This platform cannot pin file transfers safely.")
    chain = []
    parent = root.joinpath(*directories)
    fd = None
    with ExitStack() as handles:
        for path in [*reversed(parent.parents), parent]:
            try:
                expected = path.lstat()
            except FileNotFoundError:
                if not create or path == root or not path.is_relative_to(root):
                    raise
                _PinnedParent(path.parent, fd, chain).verify()
                from .profile_paths import make_directory

                make_directory(path, dir_fd=None if windows else fd)
                expected = path.lstat()
            if _is_link(expected):
                raise ResultFileError("Links are refused in directory components.")
            if not stat.S_ISDIR(expected.st_mode):
                raise ResultFileError("A path component is not a folder.")
            if path == root and not _same_object(root_info, expected):
                raise ResultFileError("The workspace root changed.")
            if windows:
                # A short-lived handle on an ancestor can conflict with the directory pin.
                # Retry only that open, with the same sharing rules and identity check.
                for attempt in range(3):
                    try:
                        fd = _windows_open(path, directory=True)
                        break
                    except PermissionError as exc:
                        if getattr(exc, "winerror", None) != 32 or attempt == 2:  # ERROR_SHARING_VIOLATION
                            raise
                        time.sleep(0.01 * (attempt + 1))
            else:
                flags = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", os.O_RDONLY)
                fd = os.open(path.name if fd is not None else path.anchor, flags, dir_fd=fd)
            handles.callback(os.close, fd)
            if not _same_object(expected, os.fstat(fd)):
                raise ResultFileError("A directory changed while opening it.")
            chain.append((path, expected))
        pinned = _PinnedParent(parent, fd, chain)
        pinned.verify()
        yield pinned


class ResultWriter:
    """Writes inside one root folder. The root must exist and is resolved once."""

    def __init__(self, root: Path) -> None:
        try:
            self.root = checked_root(Path(root).expanduser().absolute())
            self._root_info = self.root.lstat()
        except (OSError, RuntimeError) as exc:
            raise ResultFileError("The result root does not exist.") from exc
        self._staged = {}
        if not self.root.is_dir():
            raise ResultFileError("The result root is not a folder.")

    def _inside(self, path: Path) -> bool:
        try:
            return os.path.commonpath([str(self.root), str(path)]) == str(self.root)
        except ValueError:
            return False

    def _not_git(self, node: Path, shown: str) -> None:
        """An existing component may be another spelling of `.git` (an 8.3 alias, a case variant)."""
        try:
            real = node.resolve(strict=True)
        except (OSError, RuntimeError):
            return
        try:
            rel = real.relative_to(self.root)
        except ValueError as exc:
            raise ResultFileError("The path leaves the result root.") from exc
        if any(p.lower() == ".git" for p in rel.parts):
            raise ResultFileError(f"Writing into .git is refused: {shown!r}.")

    def target(
        self, rel: str, base: str | None = None, *, overwrite: bool = False, directory: bool = False
    ) -> tuple[str, Path]:
        """(normalised relative path, absolute target) after every check that needs no write."""
        parts = _parts(rel, base)
        node = self.root
        for index, part in enumerate(parts):
            node = node / part
            final = index == len(parts) - 1
            shown = "/".join(parts[: index + 1])
            try:
                info = node.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ResultFileError(f"Cannot inspect {shown!r}.") from exc
            if _is_link(info):
                raise ResultFileError(f"Links are refused: {shown!r}.")
            self._not_git(node, shown)
            if (directory or not final) and not stat.S_ISDIR(info.st_mode):
                raise ResultFileError(f"{shown!r} is not a folder.")
            if final and not directory:
                if not stat.S_ISREG(info.st_mode):
                    raise ResultFileError(f"{'/'.join(parts)!r} exists and is not a regular file.")
                if not overwrite:
                    raise _collision("/".join(parts))
        if not self._inside(node.parent.resolve()):
            raise ResultFileError("The path leaves the result root.")
        return "/".join(parts), node

    def write(self, rel: str, data: bytes, *, base: str | None = None, overwrite: bool = False) -> dict[str, Any]:
        name, node = self.target(rel, base, overwrite=overwrite)
        try:
            if name in self._staged:
                publish, _ = self._staged[name]
                publish()
            else:
                with (
                    pinned_parent(self.root, name.split("/")[:-1], self._root_info, create=True) as parent,
                    parent.stage(node.name, data, overwrite, mode=None) as (publish, _),
                ):
                    publish()
        except FileExistsError as exc:
            raise _collision(name) from exc
        except FileNotFoundError as exc:
            raise ResultFileError("The destination changed during export.") from exc
        return _metadata(name, data)

    def write_many(
        self, files: list[tuple[str, str | bytes]], *, base: str | None = None, overwrite: bool = False
    ) -> list[dict[str, Any]]:
        names = _validated_names(files, base)
        # Check every target on disk before starting the first write.
        for rel, _ in files:
            self.target(rel, base, overwrite=overwrite)
        try:
            encoded = [(rel, body if isinstance(body, bytes) else body.encode("utf-8")) for rel, body in files]
        except UnicodeEncodeError as exc:
            raise ResultFileError("A file body is invalid UTF-8.") from exc
        # Arbitrary targets can span directories and volumes. Stage the entire set,
        # then switch each name atomically. Keep progress even if final verification fails.
        batch = copy(self)
        batch._staged = {}
        written = []
        try:
            with ExitStack() as stack:
                parents = {}
                for name, (_, data) in zip(names, encoded, strict=True):
                    folder, _, leaf = name.rpartition("/")
                    if folder not in parents:
                        parents[folder] = stack.enter_context(
                            pinned_parent(self.root, name.split("/")[:-1], self._root_info, create=True)
                        )
                    batch._staged[name] = stack.enter_context(parents[folder].stage(leaf, data, overwrite, mode=None))
                for rel, data in encoded:
                    written.append(batch.write(rel, data, base=base, overwrite=overwrite))
        except (OSError, ResultFileError) as exc:
            committed = [
                _metadata(name, data)
                for name, (_, data) in zip(names, encoded, strict=True)
                if name in batch._staged and batch._staged[name][1]()
            ]
            if not committed and isinstance(exc, ResultFileError):
                raise
            raise ResultFileError(
                f"Publication stopped after {len(committed)} of {len(files)} files ({type(exc).__name__}). "
                "Check the destination before repeating worker_result.",
                details={"written": committed, "status": "partial_failure" if committed else "failed"},
            ) from exc
        return written


# --- parsing ---


def _bare(line: str) -> str:
    return line.strip(" \t\r")


def _marker_body(line: str) -> str | None:
    """The text between `===...` runs on a marker line, or None. Linear: no regex backtracking."""
    if len(line) > MAX_MARKER_CHARS:
        return None
    core = _bare(line)
    if len(core) < 6 or not core.startswith("===") or not core.endswith("==="):
        return None
    inner = core.strip("=")
    if len(core) - len(core.lstrip("=")) < 3 or len(core) - len(core.rstrip("=")) < 3:
        return None
    return inner.strip(" \t")


def _marker_path(value: str) -> str:
    value = value.strip(" \t")
    if value and value[0] in "`'\"":
        if len(value) < 2 or value[-1] != value[0]:
            raise ResultFileError("Unmatched quote in FILE path.")
        if value[0] in value[1:-1]:
            raise ResultFileError("Unmatched quote in FILE path.")
        return value[1:-1]
    if value and value[-1] in "`'\"":
        raise ResultFileError("Unmatched quote in FILE path.")
    return value


def _quoted_path(label: str) -> str | None:
    """The path that a damaged label most likely names."""
    return label.strip("`'\"").removesuffix(" (base64)").strip("`'\"") or None


def file_marker(line: str) -> str | None:
    """The path of a `=== FILE: path ===` line, else None."""
    body = _marker_body(line)
    if body is None or not body.startswith(("FILE:", "FILE (base64):")):
        return None
    path = _marker_path(body.split(":", 1)[1])
    return path or None


def _end_parts(body: str) -> tuple[str | None, bool] | None:
    """(path text or None, no final newline) for an END FILE marker body, else None."""
    head, no_eol = body, False
    if found := NO_FINAL_NEWLINE.search(body):
        head, no_eol = body[: found.start()].rstrip(" \t"), True
    upper = head.upper()
    if upper == "END FILE":
        return None, no_eol
    if upper.startswith("END FILE:"):
        return head[9:], no_eol
    return None


def end_marker(line: str) -> bool:
    """`=== END FILE ===` or `=== END FILE: path ===`, each optionally ending `(no final newline)`."""
    body = _marker_body(line)
    return body is not None and _end_parts(body) is not None


def _closes(line: str, fence: str) -> bool:
    bare = _bare(line)
    return bool(bare) and set(bare) == {fence[0]} and len(bare) >= len(fence)


@dataclass(frozen=True)
class FileBlock:
    path: str
    content: str | bytes
    start: int
    end: int
    source_turn: int | None = None


# Only formats with a stable header. This checks the container, not its contents.
_SIGNATURES = {
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"),
    "webp": (b"RIFF",),
    "bmp": (b"BM",),
    "ico": (b"\0\0\1\0",),
    "tiff": (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+"),
    "pdf": (b"%PDF-",),
    "zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
    "gz": (b"\x1f\x8b",),
    "7z": (b"7z\xbc\xaf\x27\x1c",),
    "bz2": (b"BZh",),
    "xz": (b"\xfd7zXZ\0",),
    "zst": (b"\x28\xb5\x2f\xfd",),
    "rar": (b"Rar!\x1a\x07\0", b"Rar!\x1a\x07\x01\0"),
    "wasm": (b"\0asm",),
    "wav": (b"RIFF", b"RF64", b"RIFX"),
    "mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xe3", b"\xff\xfa", b"\xff\xf2", b"\xff\xe2"),
    "mp4": (b"ftyp",),
    "webm": (b"\x1aE\xdf\xa3",),
    "ogg": (b"OggS",),
    "flac": (b"fLaC",),
}
_ALIASES = {
    "apng": "png",
    "jpeg": "jpg",
    "jpe": "jpg",
    "jfif": "jpg",
    "tif": "tiff",
    "tgz": "gz",
    "m4a": "mp4",
    **dict.fromkeys(("docx", "xlsx", "pptx", "odt", "ods", "odp", "epub", "jar", "whl"), "zip"),
}


def validation_scope(files):
    """Describe only checks actually performed. Decoding base64 does not validate pixels."""
    for path, _ in files:
        ext = Path(path).suffix[1:].lower()
        if _ALIASES.get(ext, ext) in _SIGNATURES:
            return "signatures_only"
    return "block_format"


def _check_signature(path: str, body: str | bytes) -> None:
    suffix = Path(path).suffix[1:].lower()
    kind = _ALIASES.get(suffix, suffix)
    if kind not in _SIGNATURES:
        return
    header = body[:12] if isinstance(body, bytes) else body[:12].encode("utf-8")
    offset = 4 if kind == "mp4" else 0
    subtype = {"webp": b"WEBP", "wav": b"WAVE"}.get(kind)
    if header.startswith(_SIGNATURES[kind], offset) and (subtype is None or header[8:12] == subtype):
        return
    raise ResultFileError(
        f"{path!r} lacks the {kind.upper()} signature. "
        f"Call worker_send to request valid bytes in '=== FILE: {path} (base64) ==='.",
        code="file_type_mismatch",
    )


def _literal_help(path: str | None) -> str:
    return f"For literal examples, call worker_send to request base64 under '=== FILE: {path or 'x'} (base64) ==='."


def _fence_path(info):
    """Return the path, encoding and diagnostic for a labelled fence."""
    info = FENCE_FILE_NAME.sub(r"\1filename=", info.strip(), count=1)
    if colon := FENCE_COLON.fullmatch(info):
        info = f"{colon['tag'] or ''} path={colon['path']}".strip()
    elif FENCE_COLON_LABEL.fullmatch(info):
        return info, False, "A file fence needs a nonempty path after the colon."
    elif plain := FENCE_PLAIN.fullmatch(info):
        info = "path=" + plain[1]
    elif re.fullmatch(r"""file[ \t]+[^\s=:'"`]+(?:[ \t]+[^\s=:'"`]+)+""", info, re.I):
        # The legacy shorthand consumes exactly one word. Extra plain words mark an ordinary fence.
        return None, False, None
    label = FENCE_LABEL.search(info) or FENCE_COLON_LABEL.match(info) or FENCE_PLAIN_LABEL.match(info)
    if not label:
        return None, False, None
    found = FENCE_PATH.fullmatch(info)
    if found:
        path = next(g for g in found.groups()[1:] if g)
        if path.strip():
            return path, (found["tag"] or "").casefold() == "base64", None
    name = info[label.end() :].strip().strip("`'\"") or None
    return name, False, "A file fence needs exactly one complete, nonempty path label."


def _complete_blocks(text, pos, stop):
    """Where each complete FILE block from pos on ends, by the position of its opening line.

    A marker without its own END line opens nothing. pos is outside every fence."""
    ends, stack, names = {}, [], Counter()
    fence = None
    while pos < stop:
        start = pos
        end = text.find("\n", pos)
        pos = len(text) if end < 0 else end + 1
        bare = _bare(text[start:pos].removesuffix("\n"))
        if fence:
            if _closes(bare, fence):
                fence = None
            continue
        if opened := FENCE_OPEN.match(bare):
            fence = opened["fence"]
            continue
        marker = _marker_body(bare)
        if marker is None:
            continue
        if marker.startswith(("FILE:", "FILE (base64):")):
            name = _quoted_path(marker.split(":", 1)[1].strip())
            stack.append((start, name))
            names[name] += 1
        elif stack and (closing := _end_parts(marker)):
            name = stack[-1][1] if closing[0] is None else _quoted_path(closing[0].strip())
            while names[name]:
                start, opener = stack.pop()
                names[opener] -= 1
                if opener == name:
                    ends[start] = pos
                    break
    return ends


def file_block_spans(text: str, *, incomplete=None, diagnostics=None, declared=None):
    """Yield clean top-level blocks. Once damaged, a frame cannot publish a span.

    With declared paths, a marker for any other path is quoted text: it opens no frame and reports no issue.
    A complete block for another path is quoted as a whole, so an example inside it is not the declared file."""

    def issue(path, message):
        if declared is not None and path not in declared:
            return
        if incomplete is None:
            raise ResultFileError(message)
        incomplete.append(path)
        if diagnostics is not None and not diagnostics:
            diagnostics.append(message)

    # A plain Markdown wrapper can enclose the whole answer, including literal fences in FILE bodies.
    trimmed_end = len(text.rstrip(" \t\r\n"))
    final_start = text.rfind("\n", 0, trimmed_end) + 1
    final_fence = _bare(text[final_start:trimmed_end])
    if not re.fullmatch(r"`{3,}|~{3,}", final_fence):
        final_fence = ""
    parse_end = len(text)
    frames = []
    fence = path = None
    binary = publish = False
    start = pos = lineno = 0
    others = None
    while pos < parse_end:
        line_start = pos
        end = text.find("\n", pos)
        pos = len(text) if end < 0 else end + 1
        bare = _bare(text[line_start:pos].removesuffix("\n"))
        lineno += 1
        if fence:
            if _closes(bare, fence):
                if not frames and publish:
                    yield path, binary, start, line_start
                fence = None
                if not frames:
                    path = None
                    publish = False
            elif frames and publish:
                marker = _marker_body(bare)
                if marker and marker.startswith(("FILE:", "FILE (base64):")):
                    issue(
                        frames[0],
                        f"Missing END FILE for {frames[0]!r} before a literal FILE marker. " + _literal_help(frames[0]),
                    )
                    publish = False
            continue
        if opened := FENCE_OPEN.match(bare):
            fence = opened["fence"]
            if not frames:
                path, binary, error = _fence_path(opened["info"])
                publish = path is not None and not error
                if (
                    not path
                    and not error
                    and re.fullmatch(r"[\w+.#-]*", opened["info"].strip())
                    and final_fence.startswith(fence)
                    and line_start < final_start
                    and re.match(r"[ \t\r\n]*={2,}\s*file\b", text[pos : pos + MAX_MARKER_CHARS], re.I)
                ):
                    parse_end = final_start
                    fence = None
                if error:
                    issue(path, error)
                start = pos
            continue

        marker = _marker_body(bare)
        if marker is not None and marker.startswith(("FILE:", "FILE (base64):")):
            label = marker.split(":", 1)[1].strip()
            if declared is not None and not frames and _quoted_path(label) not in declared:
                if others is None:
                    others = _complete_blocks(text, line_start, parse_end)
                after = others.get(line_start, pos)
                lineno += text.count("\n", pos, after)
                pos = after
                continue
            if frames and publish:
                issue(
                    frames[0],
                    f"Missing END FILE for {frames[0]!r} before the next FILE marker. " + _literal_help(frames[0]),
                )
            publish = not frames
            try:
                path = _marker_path(label)
                binary = marker.startswith("FILE (base64):")
                if path.endswith(" (base64)"):
                    if binary:
                        raise ResultFileError("Duplicate base64 tag. Call worker_send to request one tag.")
                    path = path.removesuffix(" (base64)")
                    binary = True
                if not path:
                    raise ResultFileError("A FILE marker needs a path.")
            except ResultFileError as error:
                path = _quoted_path(label)
                issue(path, str(error))
                publish = False
            else:
                if not publish:
                    issue(path, f"Nested FILE marker for {path!r}.")
            frames.append(path)
            start = pos
            continue

        closing = None if marker is None else _end_parts(marker)
        if closing is not None:
            if not frames:
                issue(closing[0], "Unexpected END FILE without a FILE marker. " + _literal_help(None))
                continue
            named, no_eol = closing
            try:
                matches = named is None or _marker_path(named) == frames[-1]
                if not matches and no_eol and _marker_path(marker.split(":", 1)[1]) == frames[-1]:
                    matches, no_eol = True, False
            except ResultFileError:
                matches = False
            if not matches:
                issue(frames[-1], f"END FILE does not match {frames[-1]!r}. " + _literal_help(frames[-1]))
                publish = False
                continue
            path = frames.pop()
            if not frames and publish:
                stop = line_start - int(no_eol and line_start > start)
                yield path, binary, start, stop
            path = None
            publish = False
            continue

        if re.match(r"^={2,}\s*(?:file\b|end\s*file\b|end\s*=)", bare, re.I):
            message = f"Malformed or overlong FILE marker on line {lineno}: {bare[:80]!r}. " + _literal_help(path)
            if frames and publish:
                issue(frames[0], message)
            publish = False
            opener = re.match(r"^=+\s*file\b(?:\s*:\s*(.*?)\s*=*$)?", bare, re.I)
            if opener:
                name = _quoted_path(opener[1] or "")
                if declared is not None and not frames and name not in declared:
                    continue
                issue(name, message)
                frames.append(name)
            elif not frames:
                issue(None, message)
    if frames:
        issue(frames[0], f"Missing END FILE for {frames[0]!r}. Extraction requires complete blocks.")
    elif fence and publish:
        issue(path, f"Unterminated file fence for {path!r}. Extraction requires complete blocks.")


def file_blocks(
    text: str, *, input_image=None, attachment=None, incomplete=None, diagnostics=None, declared=None
) -> list[FileBlock]:
    """Extract and validate the bytes within the parser's complete spans, for declared paths only when given."""
    if len(text) > MAX_PARSE_CHARS:
        raise ResultFileError(f"The answer is over {MAX_PARSE_CHARS} characters. Request a smaller answer or page it.")
    blocks = []
    for path, binary, start, stop in file_block_spans(
        text, incomplete=incomplete, diagnostics=diagnostics, declared=declared
    ):
        if declared is not None and path not in declared:
            continue
        if len(blocks) >= MAX_FILES:
            raise ResultFileError(f"At most {MAX_FILES} files per call.")
        body = text[start:stop]
        source_turn = None
        if attachment and (copy := re.fullmatch(r"@input ([^\r\n]+)(?:\r?\n)?", body)):
            body = attachment(copy[1], binary)
            if isinstance(body, tuple):
                body, source_turn = body
            binary = False
        elif binary and input_image and body.startswith("@input "):
            body = input_image(body[7:].rstrip("\r\n"))
            binary = False
        if binary:
            try:
                body = base64.b64decode(body.replace("\r", "").replace("\n", ""), validate=True)
            except ValueError as exc:
                raise ResultFileError(
                    f"Invalid base64 for {path!r}. Call worker_send to request the complete encoded file."
                ) from exc
            binary = False
        _check_signature(path, body)
        blocks.append(FileBlock(path, body, start, stop, source_turn))
    return blocks


def extract_files(text: str) -> list[tuple[str, str | bytes]]:
    """Return complete (path, content) pairs."""
    return [(block.path, block.content) for block in file_blocks(text)]


# Run in the managed Linux guest. Open every component relative to the previous
# directory descriptor. The digest and bytes come from the very same file.
CAPTURE_SINGLE_KIB = 512
CAPTURE_MULTI_KIB = 736

_CAPTURE = """
import base64, hashlib, os, stat, sys
offset, chunk, path, cap = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], int(sys.argv[4])
flags = os.O_RDONLY | os.O_NOFOLLOW
parent = os.open('/workspace', flags | os.O_DIRECTORY)
*folders, leaf = path.split('/')
try:
    for name in folders:
        parent = os.open(name, flags | os.O_DIRECTORY, dir_fd=parent)
    fd = os.open(leaf, flags | os.O_NONBLOCK, dir_fd=parent)
except FileNotFoundError:
    sys.exit(44)
st = os.fstat(fd)
if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > cap:
    sys.exit(1)
with os.fdopen(fd, 'rb') as f:
    data = f.read(cap+1)
    after = os.fstat(fd)
if len(data) != st.st_size or st.st_ctime_ns != after.st_ctime_ns:
    sys.exit(1)
print(hashlib.sha256(data).hexdigest()+":"+str(st.st_mtime_ns), base64.b64encode(data[offset:offset+chunk]).decode())
"""


def capture_outputs(session, paths, *, missing=None, observed=None, commit=None, attempting=None, used=0):
    from .cloud_env import EnvService
    from .media import MAX_FILE_BYTES, MAX_TOTAL_BYTES, decode_base64

    pool = session.pool
    binding = session.binding()
    target = pool._managed_target(session)
    if not target:
        raise ResultFileError("No verified container for output.")
    if observed and paths and not attempting:
        observed(paths[0], 0, None)
    service = EnvService(pool.asb)
    remaining = MAX_TOTAL_BYTES - used
    lock = threading.Lock()

    def fetch(path):
        nonlocal remaining
        name = "/".join(check_relative(path))
        with lock:
            if attempting:
                attempting(name)
            cap = min(MAX_FILE_BYTES, remaining)
        # Keep each ExecuteCommand below the guest's output limit. Each
        # chunk carries the digest of the entire file, so replacement or
        # truncation between reads fails verification.
        # Multi-file captures amortize RPC overhead while leaving room for the digest and
        # base64 expansion under the guest's 1 MiB response limit.
        chunk = (CAPTURE_MULTI_KIB if len(paths) > 1 else CAPTURE_SINGLE_KIB) * 1024
        data = bytearray()
        expected = None
        while True:
            res = service.execute(
                target,
                ["/usr/bin/python3", "-I", "-S", "-c", _CAPTURE, str(len(data)), str(chunk), name, str(cap)],
                cwd="/workspace",
                output_bytes_cap=4 * ((chunk + 2) // 3) + 100,
            )
            # Only ENOENT on the first read means the declared file is absent.
            # Disappearance during a chunked transfer still fails verification.
            if res["exit_code"] == 44 and expected is None and missing is not None:
                with lock:
                    missing.append(name)
                    if observed:
                        observed(name, 0, None)
                return None
            header, sep, encoded = res["stdout"].rstrip("\r\n").partition(" ")
            sha, _, stamp = header.partition(":")
            if res["exit_code"] != 0 or not sep or not sha:
                raise ResultFileError("Cannot safely capture managed output.")
            part = decode_base64(encoded) if encoded else b""
            if expected is None:
                expected = header
            if header != expected or len(part) > chunk or len(data) + len(part) > cap:
                raise ResultFileError("Managed output digest or length mismatch.")
            with lock:
                if len(part) > remaining:
                    raise ResultFileError("Managed outputs exceed the total byte limit.")
                remaining -= len(part)
                data.extend(part)
                if observed:
                    if stamp:
                        observed(name, len(data), sha, int(stamp))
                    else:
                        observed(name, len(data), sha)
            if hashlib.sha256(data).hexdigest() == sha:
                break
            if len(part) < chunk or len(data) >= cap:
                raise ResultFileError("Managed output digest or length mismatch.")
        return name, bytes(data)

    results = []

    def deliver(item):
        if item is None:
            return
        if not commit:
            results.append(item)
            return
        if pool._managed_target(session) != target or session.binding() != binding:
            raise ResultFileError("Output target changed.")
        with lock:
            commit(*item)

    # Establish a durable resume point before overlapping the remaining reads.
    pending = list(paths)
    if commit and pending:
        deliver(fetch(pending.pop(0)))
    if len(pending) < 2:
        for path in pending:
            deliver(fetch(path))
    else:
        from concurrent.futures import ThreadPoolExecutor
        from contextvars import copy_context

        with ThreadPoolExecutor(max_workers=3) as executor:
            tasks = [executor.submit(copy_context().run, fetch, path) for path in pending]
            # Publish in declaration order so a crash cannot reorder the durable checkpoints.
            failure = None
            for task in tasks:
                if error := task.exception():
                    failure = failure or error
                else:
                    deliver(task.result())
            if failure:
                raise failure
    if pool._managed_target(session) != target or session.binding() != binding:
        raise ResultFileError("Output target changed.")
    return results


def blob_path(root, generation, turn, item):
    # Never interpolate a worker name, assignment, path or artifact ID into the filename.
    prefix = hashlib.sha256(generation.encode()).hexdigest()[:32]
    key = json.dumps([turn, item], sort_keys=True).encode()
    marker = "-input" if item.get("attachment") else ""
    return root / f"{prefix}{marker}-{hashlib.sha256(key).hexdigest()}.blob"


class TurnArtifacts:
    """Private turn storage. Only published agent records survive session shutdown."""

    def __init__(self, session, home, *, has_multiple_roots=lambda: False):
        from .artifacts import ArtifactStore

        self.lock = threading.Lock()
        self.store = ArtifactStore()
        self.session = session
        self.account = str(home)
        self.has_multiple_roots = has_multiple_roots
        self.root = Path(home) / ".dot_bridge" / "agents"
        self.entries = {}

    def _blob(self, generation, turn, item):
        return blob_path(self.root, generation, turn, item)

    def persist(self, generation, turn, item, data):
        from .fileio import atomic_write_bytes

        if len(data) != item["bytes"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ResultFileError("Workspace bytes changed. Call worker_result for the original turn.")
        path = self._blob(generation, turn, item)
        atomic_write_bytes(path, data, private=True)
        self.read({"generation_id": generation, "turn": turn}, item)

    def available(self, generation, turn, item):
        try:
            self.read({"generation_id": generation, "turn": turn}, item)
        except ResultFileError:
            return False
        return True

    def verified(self, generation, turn, state):
        """A manifest is a promise. Recheck the actual files before reporting delivery."""
        return {
            path: item
            for path, item in state.get("items", {}).items()
            if path in state["paths"] and item["path"] == path and self.available(generation, turn, item)
        }

    @staticmethod
    def unpinned_history(row, turn, member, state, missing):
        """A legacy path list proves names only. A subsequent admission can replace the bytes."""
        newer = any(int(n) > turn and member in targets for n, targets in row.get("inflight", {}).items())
        if not newer:
            newer = any(
                t["turn"] > turn
                and t.get("follow_up") != "dropped"
                and t.get("error_code") != "not_submitted"
                and member in (t.get("helpers") or row["helpers"])
                for t in row["turns"]
            )
        return [p for p in missing if p not in state.get("digests", {})] if newer else []

    def capture(self, row, helper, session, state, publish):
        """Resume a checkpoint. Never substitute newer workspace content for a known digest."""
        from .analytics import _utc_now_iso

        generation, turn = row["id"], row["turn"]
        saved = self.verified(generation, turn, state)
        pending = [p for p in state["paths"] if p not in saved]
        unknown = self.unpinned_history(row, turn, helper, state, pending)
        if unknown:
            pending = [p for p in pending if p not in unknown]
            if not pending:
                state.update(active=False, files_done=len(saved))
                publish(state)
                return list(saved.values()), unknown
        state.pop("changed_outputs", None)
        inspected = []
        started = time.monotonic()
        prior = state.get("transfer_ms", 0)
        attempts = state.setdefault("attempts", {})
        for path in pending:
            entry = attempts.setdefault(path, dict(cause="not_tried", tries=0, last_try=None))
            if entry.get("cause") == "missing_in_workspace":
                entry["cause"] = "transfer_failed"

        def report(**fields):
            state.update(fields, reported_s=time.time(), transfer_ms=prior + int((time.monotonic() - started) * 1000))
            state["files_done"] = len(saved)
            publish(state)

        def attempting(path):
            # Checkpoint before the first chunk, including a read interrupted by owner loss.
            entry = attempts[path]
            entry.update(tries=entry["tries"] + 1, last_try=_utc_now_iso())
            entry["cause"] = "transfer_failed"
            report(current_file=path, current_bytes=0, workspace_reachable=True)

        def observed(path, size, digest, mtime_ns=None):
            pins = state.setdefault("digests", {})
            if mtime_ns is not None:
                state.setdefault("mtimes_ns", {}).setdefault(path, mtime_ns)
                state.setdefault("observed_ns", {}).setdefault(path, time.time_ns())
            attempts[path]["cause"] = "missing_in_workspace" if digest is None else "transfer_failed"
            if digest:
                pins.setdefault(path, digest)
            report(
                current_file=path,
                current_bytes=size,
                last_remote_observation=_utc_now_iso(),
                workspace_reachable=True,
            )

        def commit(path, data):
            if state["digests"][path] != hashlib.sha256(data).hexdigest():
                # Other paths may still match. Leave this one pending without replacing the original pin.
                state.setdefault("changed_outputs", []).append(path)
                return
            item = state.get("items", {}).get(path)
            if item:
                item = dict(item, durable=True)
                self.persist(generation, turn, item, data)
            else:
                (item,) = self.collect(row, helper, [], [(path, data)], inspected=inspected)
            saved[path] = state.setdefault("items", {})[path] = item
            attempts[path].pop("cause", None)
            report(
                current_file=next(iter(pending[pending.index(path) + 1 :]), None),
                current_bytes=0,
                last_durable_checkpoint=dict(path=path, sha256=item["sha256"], at=_utc_now_iso()),
            )

        report(active=True, current_bytes=0, current_file=pending[0] if pending else None, workspace_reachable=None)
        try:
            capture_outputs(
                session(),
                pending,
                missing=[],
                attempting=attempting,
                observed=observed,
                commit=commit,
                used=sum(item["bytes"] for item in saved.values()),
            )
            state.pop("capture_error", None)
        except Exception as exc:
            # The answer is final. A transfer failure must never trigger model retry or retirement.
            state["capture_error"] = getattr(exc, "code", "result_file_refused")
            if state["workspace_reachable"] is None or state["capture_error"] in (
                "cloud_env_offline",
                "cloud_env_expired",
                "environment_unverified",
                "upstream_unavailable",
                "asb_rpc_error",
                "worker_lost",
            ):
                state["workspace_reachable"] = False
        if state.get("capture_error") in ("worker_lost", "cloud_env_expired"):
            for path in pending:
                if path not in saved and attempts[path].get("cause") != "missing_in_workspace":
                    attempts[path]["cause"] = "workspace_gone"
        report(active=False, current_file=None, current_bytes=0, finished_at=_utc_now_iso())
        return [saved[p] for p in state["paths"] if p in saved], [p for p in state["paths"] if p not in saved]

    def scope(self, generation, turn, helper):
        return self.store.scope(f"{self.session}:{generation}:{turn}:{helper}", self.account)

    def collect(self, row, helper, images, outputs=(), *, inspected=None):
        from .artifacts import TTL_SECONDS
        from .media import MediaError, binary_part, validate_parts

        generation, turn = row["id"], row["turn"]
        scope = self.scope(generation, turn, helper)
        items = []
        for image in images:
            metadata = image["artifact"]
            record = scope.get(metadata["id"], purpose="generated")
            if metadata["sha256"] != record.sha256:
                raise ResultFileError("Generated image digest mismatch.")
            items.append((record.id + "-" + record.metadata()["filename"], record.data, record.mime))
        if inspected is None:
            inspected = []
        for name, data in outputs:
            mime = "application/octet-stream"
            if data:
                try:
                    part = binary_part(data)
                except MediaError as exc:
                    if exc.code != "unsupported_media":
                        raise
                else:
                    inspected.append(part)
                    mime = part.mime
            items.append((name, data, mime))
        validate_parts(inspected)
        manifest = []
        with self.lock:
            now = time.monotonic()
            self.entries = {k: v for k, v in self.entries.items() if v[0] > now}
            total = sum(len(v[-1]) for v in self.entries.values()) + sum(len(data) for _, data, _ in items)
            durable = (row.get("environment") or {}).get("mode") == "managed"
            if not durable and (total > 128 * 1024 * 1024 or len(self.entries) + len(items) > 256):
                raise ResultFileError("Artifact cache full. Close finished workers.")
            for index, (path, data, mime) in enumerate(items):
                entry = dict(
                    id=secrets.token_hex(16),
                    path=path,
                    bytes=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                    mimeType=mime,
                    assignment=helper,
                )
                if durable:
                    if index < len(images):
                        entry["generated"] = True
                    entry["durable"] = True
                    entry["available"] = True
                    self.persist(generation, turn, entry, data)
                else:
                    self.entries[entry["id"]] = (now + TTL_SECONDS, generation, turn, entry.copy(), data)
                manifest.append(entry)
        return manifest

    def read(self, page, item):
        if turns := page.get("member_turns"):
            page = dict(page, turn=turns[item["assignment"]])
        if item.get("durable"):
            path = self._blob(page["generation_id"], page["turn"], item)
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and not _is_link(info) and info.st_size == item["bytes"]:
                    data = path.read_bytes()
                    if len(data) == item["bytes"] and hashlib.sha256(data).hexdigest() == item["sha256"]:
                        return data
            except OSError:
                pass
            raise ResultFileError(
                "The saved file is missing or corrupt. Call worker_result with turn and export_artifacts=true."
            )
        with self.lock:
            found = self.entries.get(item["id"])
            if (
                not found
                or found[0] <= time.monotonic()
                or found[1:4] != (page["generation_id"], page["turn"], item)
                or hashlib.sha256(found[-1]).hexdigest() != item["sha256"]
            ):
                raise ResultFileError(
                    "Artifact unavailable in this session or expired. "
                    "Call worker_result in the original session or ask the worker to recreate the file with "
                    "worker_send."
                )
            return found[-1]

    def drop(self, generation=None):
        with self.lock:
            self.entries = {k: v for k, v in self.entries.items() if generation and v[1] != generation}
            if generation:
                prefix = hashlib.sha256(generation.encode()).hexdigest()[:32]
                for pattern in (f"{prefix}-*.blob", f".{prefix}-*.blob.*.tmp"):
                    for path in self.root.glob(pattern):
                        with suppress(OSError):
                            path.unlink()
        if not generation:
            self.store.close()

    @staticmethod
    def export_plan(page, *, strip_prefix=None, expected_files=None, require_match=True):
        """Resolve and validate the entire manifest before reading blobs or writing destinations."""
        files = []
        batch = bool(page.get("assignments"))
        prefix = "/".join(check_relative(strip_prefix)) + "/" if strip_prefix is not None else None
        matched = False
        for item in page.get("artifacts", []):
            path = "/".join(check_relative(item["path"]))
            if prefix and path.startswith(prefix):
                path = path.removeprefix(prefix)
                matched = True
            if batch:
                path = item["assignment"] + "/" + path
            files.append((path, item))
        found = [path for path, _ in files]
        _check_conflicts(
            [(path, f"export_artifacts[{i}]") for i, path in enumerate(found)], argument="export_artifacts"
        )
        if expected_files is not None:
            # Compare the names the caller will receive, before applying the destination.
            expected = _expected_paths(expected_files)
            absent = page.get("missing_outputs") or []
            if absent or sorted(expected) != sorted(found):
                missing = sorted(set(expected) - set(found))[:20]
                extra = sorted(set(found) - set(expected))[:20]
                raise ResultFileError(
                    f"Artifacts do not match expected_files (missing {missing}, extra {extra}, "
                    f"missing outputs {absent[:20]}). The bridge wrote nothing. "
                    "Call worker_result without export_artifacts to inspect the available paths."
                )
        if not files:
            raise ResultFileError(
                (
                    "Use extract_files=true for this answer. "
                    if "extract_files" in page.get("delivery_modes", ())
                    else "Read this answer with worker_result. "
                )
                + "This turn has no artifacts to export. export_artifacts writes managed /workspace checkpoints "
                "(declare them with outputs=[paths] on an environment=managed worker) and generated images. "
                "For '=== FILE: path ===' blocks in the answer, use extract_files=true."
            )
        if prefix and not matched and require_match:
            raise ResultFileError("No artifact uses that folder. Call worker_result with a matching strip_prefix.")
        return files

    def export(self, page, writer, base, overwrite, *, strip_prefix=None, expected_files=None, plan=None):
        if plan is None:
            plan = TurnArtifacts.export_plan(page, strip_prefix=strip_prefix, expected_files=expected_files)
        files = [(path, self.read(page, item)) for path, item in plan]
        return writer.write_many(files, base=base, overwrite=overwrite)
