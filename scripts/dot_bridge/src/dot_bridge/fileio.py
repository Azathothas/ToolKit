# SPDX-License-Identifier: 0BSD
"""One atomic write path and one private-file path for every file the bridge owns.

`atomic_replace` is the only rename: on Windows a reader, an indexer or Defender that
holds the target without FILE_SHARE_DELETE makes `os.replace` fail with a sharing
violation (WinError 5, 32 or 33) for a moment, so it retries those, bounded. Any other
error, and every error on POSIX, is raised at once. Code that also runs without this package
has its own short loop: upgrade_install.rename, user_scheduler.atomic and documentation.reconcile.

`restrict_to_owner` is what chmod 0600 means on Windows, where chmod only toggles the
read-only bit: a protected DACL that grants the current user alone full control, so
nothing inherited from the folder (Users, CodexSandboxUsers) can read the file.
"""

from __future__ import annotations

import errno
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import TypeVar

from .profile_paths import creation_mode, make_directory, restrict_profile_directory

log = logging.getLogger("dot_bridge.fileio")

# About 3 s. State files are written under locks such as team.lock, where other sessions wait at most 5 s.
REPLACE_ATTEMPTS = 11
# About 30 s, for the journal of a build that takes minutes. A virus scanner can hold a new file for many seconds,
# and nobody else waits for this write.
JOURNAL_ATTEMPTS = 35
REPLACE_BACKOFF_SECONDS = 0.05
# 0.75 s for a read. One call can read many records under team.lock, and a replacement takes milliseconds.
READ_ATTEMPTS = 6
# A file that is being replaced on Windows is waited for at most this long.
REPLACED_S = 3
# ERROR_ACCESS_DENIED (a pending delete or an open handle), ERROR_SHARING_VIOLATION,
# ERROR_LOCK_VIOLATION: all transient while another process holds the file.
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})


def _transient(exc: OSError) -> bool:
    if os.name != "nt":
        return False
    # open() goes through the C runtime, which reports each of these as EACCES without the Windows code.
    code = getattr(exc, "winerror", None)
    return code in _TRANSIENT_WINERRORS or (code is None and exc.errno == errno.EACCES)


_T = TypeVar("_T")


def retry_sharing_violation(
    operation: Callable[[], _T], *, attempts: int = REPLACE_ATTEMPTS, deadline: float | None = None
) -> _T:
    """Retry only transient Windows sharing errors while the caller retains ownership."""
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return operation()
        except OSError as exc:
            if attempt >= attempts or not _transient(exc):
                raise
            delay = REPLACE_BACKOFF_SECONDS * attempt
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                delay = min(delay, remaining)
            time.sleep(delay)


def open_shared(path: Path) -> int:
    """A descriptor for reading that lets others replace the file meanwhile.

    open() on Windows does not share deletion. Several programs that read one file again and again then keep its
    writer out until that gives up."""
    if sys.platform != "win32":
        return os.open(path, os.O_RDONLY)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    sys.audit("open", str(path), None, os.O_RDONLY)  # As os.open does: a hook that watches files sees this one too.
    # GENERIC_READ; read, write and delete sharing; OPEN_EXISTING.
    handle = kernel.CreateFileW(str(path), wintypes.DWORD(0x80000000), 7, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        code = ctypes.get_last_error()
        raise OSError(None, ctypes.FormatError(code).strip(), str(path), code)
    return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)


def read_shared_bytes(path: Path, *, deadline: float | None = None) -> bytes:
    """The contents of a file that another process may replace at this moment."""

    def read() -> bytes:
        descriptor = open_shared(path)
        try:
            stream = open(descriptor, "rb")
        except OSError:  # A folder has this name. open() leaves a descriptor that it was given open.
            os.close(descriptor)
            raise
        with stream:
            return stream.read()

    if sys.platform != "win32":
        return read()

    end = time.monotonic() + REPLACED_S
    if deadline is not None:
        end = min(end, deadline)
    replaced = True
    while True:
        try:
            return retry_sharing_violation(read, attempts=READ_ATTEMPTS, deadline=deadline)
        except FileNotFoundError:
            # Without a writer one more read decides: it can have finished between the read and the question.
            if not replaced or time.monotonic() >= end:
                raise
            replaced = _being_replaced(path)
        if replaced:
            time.sleep(min(0.01, max(0, end - time.monotonic())))


def _being_replaced(path: Path) -> bool:
    """A fresh temporary file of atomic_write_bytes lies beside it. All releases use this name.

    On a busy Windows a file has no name for up to 0.7 seconds (measured) while os.replace runs. Only this file tells
    that from a file that does not exist. One that a dead writer left is old."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    # Let the filesystem filter names instead of enumerating every sibling
    # in Python for every absent receipt. The search respects volume casing.
    path = Path(path)
    prefix = f".{path.name}."
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FindFirstFileW.restype = wintypes.HANDLE
    entry = wintypes.WIN32_FIND_DATAW()
    pattern = str(path.parent / (prefix + "*.tmp"))
    handle = kernel.FindFirstFileW(pattern, ctypes.byref(entry))
    if handle == wintypes.HANDLE(-1).value:
        return False
    try:
        while True:
            name = entry.cFileName
            # mkstemp adds one undotted token. A writer of a longer
            # filename with the same prefix must not delay this reader.
            token = name[len(prefix) : -4]
            if token and "." not in token and not entry.dwFileAttributes & 0x10:
                try:
                    if abs(time.time() - (path.parent / name).stat().st_mtime) < 2 * REPLACED_S:
                        return True
                except OSError:
                    pass  # One writer finished. Another may still be replacing it.
            if not kernel.FindNextFileW(wintypes.HANDLE(handle), ctypes.byref(entry)):
                return False
    finally:
        kernel.FindClose(wintypes.HANDLE(handle))


def read_shared(path: Path, encoding: str = "utf-8", *, deadline: float | None = None) -> str:
    """The text of such a file, with the line ends of Path.read_text."""
    return read_shared_bytes(path, deadline=deadline).decode(encoding).replace("\r\n", "\n").replace("\r", "\n")


def in_use(exc: BaseException) -> bool:
    """Windows says that another program has the file. "Access denied" is not that: it can be a missing right."""
    return getattr(exc, "winerror", None) in (32, 33)


def _replace_open(src: Path | str, dst: Path | str) -> bool:
    """Replace a file that readers have open with delete sharing (open_shared). They keep the old contents.

    os.replace refuses that on some builds of Windows (error 5 on build 20348). The rename with POSIX semantics does
    it, as in upgrade_install.publish. False: a reader without delete sharing has the file, or an old file system."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    class Rename(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    handle = kernel.CreateFileW(str(src), 0x10000, 7, None, 3, 0, None)  # DELETE access, all sharing.
    if handle == wintypes.HANDLE(-1).value:
        return False
    try:
        name = os.path.abspath(dst).encode("utf-16le")
        buf = ctypes.create_string_buffer(max(ctypes.sizeof(Rename), Rename.FileName.offset + len(name) + 2))
        info = Rename.from_buffer(buf)
        info.Flags = 3  # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS
        info.FileNameLength = len(name)
        ctypes.memmove(ctypes.addressof(buf) + Rename.FileName.offset, name, len(name))
        return bool(kernel.SetFileInformationByHandle(wintypes.HANDLE(handle), 22, buf, len(buf)))
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def _half_row(fd: int, path: Path) -> bool:
    """Called under the append lock. Rotation can change which generation has this name."""
    if not os.fstat(fd).st_size:
        return False
    for candidate in (path, _access_archive(path)):
        if candidate is None:
            continue
        with suppress(OSError):
            reader = open_shared(candidate)
            try:
                if os.path.sameopenfile(reader, fd):
                    os.lseek(reader, -1, os.SEEK_END)
                    return os.read(reader, 1) != b"\n"
            finally:
                os.close(reader)
    return True  # A separator preserves the new row even if this generation cannot be read.


def append_shared(path: Path, data: bytes) -> None:
    """Append one row to a file that other processes append to at the same time.

    Windows opens a file for "append" by going to the end and then writing. Two processes then write to the same
    place, and one row covers the other without an error. Only a handle with nothing but the append right lets the
    system choose the end and write in one step, as O_APPEND does elsewhere."""
    if os.name != "nt":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    else:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR,
            *[wintypes.DWORD] * 2,
            ctypes.c_void_p,
            *[wintypes.DWORD] * 2,
            wintypes.HANDLE,
        ]
        create.restype = wintypes.HANDLE
        append, synchronize, share_all, open_always, normal = 0x4, 0x100000, 0x7, 4, 0x80
        handle = create(str(path), append | synchronize, share_all, None, open_always, normal, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    try:
        import stat

        with ExitStack() as held:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode):
                # The check and append must agree even if another writer runs out of space.
                if os.name == "nt":
                    import hashlib

                    key = (
                        f"{info.st_dev:x}-{info.st_ino:x}"
                        if info.st_ino
                        else hashlib.sha256(os.fsencode(os.path.normcase(path.resolve()))).hexdigest()
                    )
                    held.enter_context(_windows_mutex("append-" + key))
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX)  # Released by close, including on process exit.
                if _half_row(fd, path):
                    data = b"\n" + data
            if os.write(fd, data) != len(data):
                raise OSError(errno.ENOSPC, "Short append", str(path))
    finally:
        os.close(fd)


ACCESS_ROTATE_BYTES = 32 * 1024 * 1024


def _access_archive(path: Path) -> Path | None:
    # Custom log files retain their caller's rotation policy.
    if path.name == "gateway-access.jsonl" and path.parent.name == ".dot_bridge" and not path.is_symlink():
        return path.with_name(path.name + ".previous")
    return None


def append_access(path: Path, data: bytes) -> None:
    from filelock import Timeout
    from .profile_locks import FileLock

    archive = _access_archive(path)
    if archive:
        # An append during rotation still addresses the retained generation through its open handle.
        with suppress(OSError, Timeout):
            if path.stat().st_size >= ACCESS_ROTATE_BYTES:
                with FileLock(str(path) + ".rotate.lock", timeout=0):
                    if path.stat().st_size >= ACCESS_ROTATE_BYTES:
                        atomic_replace(path, archive, attempts=1)
    append_shared(path, data)


def access_lines(path: Path, *, limit: int | None = None):
    """Read both retained generations in order, optionally just the last limit bytes."""
    archive = _access_archive(path)
    with ExitStack() as opened:
        streams = []
        for name in (path, archive):
            if name is not None:
                with suppress(FileNotFoundError):
                    stream = opened.enter_context(name.open("rb"))
                    # Rotation between the two opens can return the same generation twice.
                    if not streams or not os.path.sameopenfile(stream.fileno(), streams[0].fileno()):
                        streams.append(stream)
        if not streams:
            raise FileNotFoundError(path)
        if limit is None:
            for stream in reversed(streams):
                yield from stream
        else:
            tails = []
            for stream in streams:
                size = stream.seek(0, os.SEEK_END)
                take = min(size, limit)
                stream.seek(size - take)
                tails.append(stream.read(take))
                limit -= take
            for tail in reversed(tails):
                yield from tail.splitlines(keepends=True)


_settled: ContextVar[bool] = ContextVar("settled_writes", default=False)


@contextmanager
def settled():
    """Writes in here are on the disk with their names when they return.

    A write forces only its content. Until its rename is on the disk as well, a power cut can bring back what the name
    held before. What must be known after an outage, like a submission, needs both."""
    token = _settled.set(True)
    try:
        yield
    finally:
        _settled.reset(token)


def atomic_replace(
    src: Path | str,
    dst: Path | str,
    *,
    attempts: int = REPLACE_ATTEMPTS,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """os.replace that rides out a Windows sharing violation, at most `attempts` tries (~3 s).

    Within `settled()` it returns only when the new name is on the disk.
    """
    settle = _settled.get()

    denied = []

    def replace():
        if before_replace is not None:
            before_replace()
        try:
            if settle and os.name == "nt":
                _move_through(src, dst)
            else:
                os.replace(src, dst)
        except OSError as exc:
            denied.append(exc)
            # The first refusal is mostly a reader that is gone a moment later.
            if len(denied) < 2 or getattr(exc, "winerror", None) != 5 or not _replace_open(src, dst):
                raise

    retry_sharing_violation(replace, attempts=attempts)
    if settle and os.name != "nt":
        _force_folder(Path(dst).parent)


def _move_through(src, dst):
    """MoveFileExW with MOVEFILE_REPLACE_EXISTING and MOVEFILE_WRITE_THROUGH: it "does not return until the file is
    actually moved on the disk" (Microsoft). `os.replace` does not ask for that."""
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel.MoveFileExW(ctypes.c_wchar_p(str(src)), ctypes.c_wchar_p(str(dst)), 0x1 | 0x8):
        raise ctypes.WinError(ctypes.get_last_error())


def _force_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        # Some file systems cannot force a folder, and say so with one of these. They keep working as before.
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    private: bool = False,
    mode: int | None = None,
    attempts: int = REPLACE_ATTEMPTS,
    before_replace: Callable[[], None] | None = None,
    require_private: bool = False,
) -> bool | None:
    """Write via a temp file in the same folder, then `atomic_replace`.

    `private` restricts the file to its owner before it becomes visible under its name
    (returns whether that took effect; None when not asked). `require_private` enforces
    that restriction before writing any bytes and aborts on failure. `mode` is a POSIX mode for
    the temp file, so an executable shim is never visible without its x bit.
    """
    make_directory(path.parent, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    restricted: bool | None = None
    try:
        with os.fdopen(fd, "wb") as handle:
            if require_private:
                restricted = restrict_to_owner(tmp_path)
                if not restricted:
                    raise PermissionError("Could not set owner-only permissions.")
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None and os.name != "nt":
            os.chmod(tmp_path, mode)
        if private and not require_private:
            restricted = restrict_to_owner(tmp_path)
        atomic_replace(tmp_path, path, attempts=attempts, before_replace=before_replace)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass  # a temp file we could not remove is harmless; the target is intact
    return restricted


def atomic_write_text(
    path: Path,
    text: str,
    *,
    private: bool = False,
    mode: int | None = None,
    before_replace: Callable[[], None] | None = None,
) -> bool | None:
    """UTF-8 `atomic_write_bytes`. Newlines are written exactly as given."""
    return atomic_write_bytes(path, text.encode("utf-8"), private=private, mode=mode, before_replace=before_replace)


def restrict_to_owner(path: Path) -> bool:
    """Make `path` readable and writable by the current user only. True when applied.

    POSIX: mode 0600 (0700 for a folder). Windows: a protected DACL with one ACE for the
    current user (folders: inherited by new children). False means the file system does
    not support it (FAT, some network shares); the caller reports that, never ignores it.
    """
    if os.name != "nt":
        import stat

        try:
            info = path.stat()
            directory = stat.S_ISDIR(info.st_mode)
            if directory and creation_mode(path, None, directory=True) is not None:
                # Only callers that require an owner-only directory authorize this repair.
                return restrict_profile_directory(path, info)
            os.chmod(path, 0o700 if directory else 0o600)
        except OSError:
            return False
        return True
    try:
        _windows_owner_only(path, directory=path.is_dir())
    except OSError:
        return False
    return True


_private_lock = threading.Lock()
# Folders already made owner-only by this process (one DACL write per folder, not one per file write).
MAX_PRIVATE_PATHS = 4096
_private_dirs: set[str] = set()
_warned_paths: set[str] = set()


def _warn_not_private(path: Path) -> None:
    """Once per remembered path: the file system refused owner-only permissions (FAT, some network shares)."""
    key = str(path)
    with _private_lock:
        if key in _warned_paths:
            return
        if len(_warned_paths) >= MAX_PRIVATE_PATHS:
            _warned_paths.pop()
        _warned_paths.add(key)
    log.warning("could not restrict %s to its owner; other local users may read it", path)


def _chmod_private(path: Path) -> None:
    """Owner-only permissions (POSIX 0600/0700, a protected owner-only DACL on Windows)."""
    if not restrict_to_owner(path):
        _warn_not_private(path)


def make_profile_home(home: Path) -> None:
    """Create a missing profile home for its owner only. Codex writes databases there with the mode of the umask.

    On Windows a new folder takes the permissions of the user's folder above it.
    """
    if not home.is_dir():
        home.mkdir(mode=0o700 if os.name == "posix" else 0o777, parents=True, exist_ok=True)


def _ensure_private_dir(path: Path) -> None:
    """Create `path` and remember its owner-only permissions; files created in it inherit that on Windows."""
    if ".dot_bridge" in path.parts:
        make_profile_home(Path(*path.parts[: path.parts.index(".dot_bridge")]))
    make_directory(path, parents=True, exist_ok=True)
    if creation_mode(path, None, directory=True) is not None:
        return
    key = str(path.resolve())
    with _private_lock:
        if key in _private_dirs:
            return
    _chmod_private(path)
    with _private_lock:
        if len(_private_dirs) >= MAX_PRIVATE_PATHS and key not in _private_dirs:
            _private_dirs.pop()
        _private_dirs.add(key)


def _current_user_sid() -> str:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser; sizes the buffer
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER.User.Sid
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.CloseHandle(token)


def _windows_owner_only(path: Path, *, directory: bool) -> None:
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    # P: protected (nothing inherited from the folder); FA: full access; OICI: inherited by children.
    sddl = f"D:P(A;{'OICI' if directory else ''};FA;;;{_current_user_sid()})"
    descriptor = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        # SE_FILE_OBJECT = 1; DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        rc = advapi32.SetNamedSecurityInfoW(str(path), 1, 0x00000004 | 0x80000000, None, None, dacl, None)
        if rc != 0:
            raise ctypes.WinError(rc)
    finally:
        kernel32.LocalFree(descriptor)


@contextmanager
def _settings_directory_lock(target):
    """On POSIX a directory can be locked without creating a file in it."""
    import fcntl

    from filelock import Timeout

    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        until = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise Timeout(str(target)) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


@contextmanager
def _windows_mutex(name):
    """A named writer lock released by the OS when its holder exits."""
    import ctypes
    from ctypes import wintypes

    from filelock import Timeout

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None, False, "Global\\dot-bridge-" + name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = kernel.WaitForSingleObject(handle, 10_000)
        if result == 258:  # WAIT_TIMEOUT
            raise Timeout(name)
        if result not in (0, 128):  # A dead writer releases its abandoned mutex to the waiter.
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


class SettingsFile:
    """Pin a settings destination while leaving locks and backup names at the client path."""

    def __init__(self, path: Path):
        self.path = path
        self.target = self.resolve()

    def resolve(self):
        from .errors import ValidationError
        from .owner_only import owned_by_user

        if not self.path.is_symlink():
            return self.path
        try:
            target = self.path.resolve(strict=True)
            if target.is_file() and owned_by_user(target):
                return target
        except (OSError, RuntimeError) as exc:
            raise ValidationError(
                f"Cannot resolve settings link {self.path}. Check its target before retrying."
            ) from exc
        raise ValidationError(f"Settings link {self.path} needs a regular file owned by you. Check its target.")

    @contextmanager
    def writer(self):
        """One writer for the file at a time, also when several clients reach it through links.

        Keep the per-user lock for installations that already use it. Take the destination lock last so writers with
        different homes still coordinate. Neither lock creates a file in the destination folder."""
        import hashlib

        from filelock import Timeout

        from .errors import ValidationError
        from .profile_locks import FileLock
        from .profile_paths import make_directory

        with ExitStack() as held:
            key = hashlib.sha256(os.fsencode(os.path.normcase(self.target.resolve()))).hexdigest()
            try:
                folder = Path.home() / ".dot_bridge" / "settings"
                make_directory(folder, mode=0o700, parents=True, exist_ok=True)
                held.enter_context(FileLock(str(folder / f"{key}.lock"), timeout=10, mode=0o600))
            except Timeout:
                raise
            except (OSError, RuntimeError):
                pass  # The destination guard below must then serialize the entire write.
            try:
                if os.name == "nt":
                    held.enter_context(_windows_mutex("settings-" + key))
                else:
                    make_directory(self.target.parent, parents=True, exist_ok=True)
                    held.enter_context(_settings_directory_lock(self.target))
            except Timeout:
                raise
            except OSError as exc:
                raise ValidationError(
                    f"Cannot lock settings for {self.path}. Check access to the settings folder and retry."
                ) from exc
            if self.target != self.resolve():
                raise ValidationError(f"Configuration changed during repair. Review {self.path} and retry.")
            yield

    def check(self, original, *, mode=None):
        import stat

        from .errors import ValidationError

        if self.target != self.resolve():
            raise ValidationError(f"Configuration changed during repair. Review {self.path} and retry.")
        try:
            current = read_shared_bytes(self.target)
        except FileNotFoundError:
            current = None
        if current != original or (mode is not None and stat.S_IMODE(self.target.stat().st_mode) != mode):
            raise ValidationError(f"Configuration changed during repair. Review {self.path} and retry.")

    def write(self, data: bytes, original: bytes | None):
        import stat

        self.check(original)
        mode = stat.S_IMODE(self.target.stat().st_mode) if original is not None else None
        try:
            atomic_write_bytes(self.target, data, mode=mode, before_replace=lambda: self.check(original, mode=mode))
        except PermissionError as exc:
            if in_use(exc):
                raise
            from .errors import ValidationError

            raise ValidationError(
                f"Permission denied writing {self.target}. Check write access to the file and its folder."
            ) from exc
