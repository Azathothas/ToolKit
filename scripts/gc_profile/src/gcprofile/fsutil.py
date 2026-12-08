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
    """Append one JSON object per line under an exclusive lock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=False) + "\n"
    with locked(path.with_name(path.name + ".lock")):
        with open(path, "a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())


def read_jsonl(path: Path) -> list[dict]:
    records: list[dict] = []
    try:
        with open(path, encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    # A torn last line from a crash must not hide the history.
                    continue
                if isinstance(value, dict):
                    records.append(value)
    except FileNotFoundError:
        pass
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
