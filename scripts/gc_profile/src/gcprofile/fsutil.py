"""Small filesystem primitives: private directories, atomic writes, locks."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import filelock

from .errors import GcError

LOCK_TIMEOUT = 30.0


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime | None = None) -> str:
    """ISO-8601 UTC with a Z suffix and second precision, for humans and diffs."""
    return (moment or utcnow()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp(moment: datetime | None = None) -> str:
    """Compact UTC stamp for file and directory names (YYYYMMDDTHHMMSSZ)."""
    return (moment or utcnow()).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def no_window() -> int:
    """creationflags for a captured child: never pop a console window on Windows,
    even when gc_profile itself runs windowless (e.g. the keep-alive supervisor)."""
    import subprocess

    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


# Set (Windows), the current directory is no longer searched first for a program named without a path:
# cmd.exe, CreateProcess (a bare name given to subprocess) and shutil.which all honour it.
NO_CWD_EXE_SEARCH = "NoDefaultCurrentDirectoryInExePath"


def find_tool(name: str, *, kinds: tuple[str, ...] = (".exe", ".com")) -> str | None:
    """NAME's absolute path, found in PATH's absolute directories alone, or None. Never the current directory,
    which Windows (shutil.which included) searches first unless NO_CWD_EXE_SEARCH is set: a planted ssh.exe
    there would run. On Windows only a file of `kinds` (a program, by default), never what PATHEXT would take
    as well: a .cmd or .bat named ssh would run through cmd.exe, which parses every argument again."""
    import shutil

    if os.name == "nt":
        kind = os.path.splitext(name)[1]
        names = [name] if kind.lower() in kinds else [name + k for k in kinds]
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        if os.name == "nt":
            for candidate in names:
                if os.path.isfile(os.path.join(folder, candidate)):
                    return os.path.abspath(os.path.join(folder, candidate))
            continue
        found = shutil.which(os.path.join(folder, name))  # a path: searched in that folder alone
        if found:
            return os.path.abspath(found)
    return None


def ensure_private_dir(path: Path) -> Path:
    """Create a directory readable only by the current user (POSIX mode 0700).

    On Windows the directory inherits the user profile's ACL, which already
    excludes other non-admin users; secrets inside are DPAPI-sealed anyway.
    """
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
    return path


@contextlib.contextmanager
def atomic_stream(path: Path, *, private: bool = False) -> Iterator:
    """A binary file whose content replaces `path` only when the block completes.

    Readers see the old file or the new one, never a torn one; an exception
    inside the block leaves `path` untouched and removes the temporary file.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        if private and os.name != "nt":
            os.chmod(temp, 0o600)
        _replace_with_retry(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def atomic_write(path: Path, data: bytes, *, private: bool = False) -> None:
    """Write bytes so readers see the old file or the new one, never a torn one."""
    with atomic_stream(path, private=private) as stream:
        stream.write(data)


def _replace_with_retry(source: str, target: Path) -> None:
    # Antivirus and indexers briefly hold new files open on Windows; a short
    # retry turns a spurious PermissionError into a successful replace.
    import time

    for attempt in range(10):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05 * (attempt + 1))


def write_json(path: Path, value: Any, *, private: bool = False) -> None:
    text = json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    atomic_write(path, text.encode("utf-8"), private=private)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return default
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GcError("corrupt_file", f"{path} is not valid JSON: {error}",
                      hint="Fix or remove the file, then retry.") from None


def append_jsonl(path: Path, record: dict) -> None:
    """Append one JSON object per line under an exclusive lock. ASCII only (\\u escapes): a line cut short by
    a crash never ends inside a multi-byte character. A file that does not end in a newline (an append a crash
    cut short) gets one first: the record never joins the torn line, which read_jsonl then skips alone."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=False) + "\n").encode("ascii")
    with locked(path.with_name(path.name + ".lock")):
        with open(path, "a+b") as stream:  # every write lands at the end, wherever a read left the position
            size = stream.seek(0, os.SEEK_END)
            if size:
                stream.seek(size - 1)
                if stream.read(1) != b"\n":
                    line = b"\n" + line
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())


def read_jsonl(path: Path) -> list[dict]:
    """Every JSON object line of `path`, each read on its own: a torn line (a crash mid-append, even inside a
    multi-byte character an older version wrote) is skipped, never the history around it."""
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return []
    records: list[dict] = []
    for raw in data.split(b"\n"):  # LF only: a JSON string may hold U+2028 and the like unescaped
        try:
            value = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


@contextlib.contextmanager
def locked(lock_path: Path, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = filelock.FileLock(str(lock_path), timeout=timeout)
    try:
        with lock:
            yield
    except filelock.Timeout:
        raise GcError("lock_timeout", f"Another gc_profile process holds {lock_path} for over {timeout:.0f}s.",
                      hint="Wait for it to finish, or remove the lock file if no gc_profile is running.") from None
