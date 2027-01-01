# SPDX-License-Identifier: 0BSD
"""Windows handles used by the local and bundled copy receivers."""

import ctypes
import msvcrt
import os
from ctypes import wintypes
from pathlib import Path

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
create = kernel.CreateFileW
create.argtypes = (
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
)
create.restype = wintypes.HANDLE
final_name = kernel.GetFinalPathNameByHandleW
final_name.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
final_name.restype = wintypes.DWORD
close = kernel.CloseHandle
close.argtypes = (wintypes.HANDLE,)
close.restype = wintypes.BOOL


set_file_time = kernel.SetFileTime
set_file_time.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 3
set_file_time.restype = wintypes.BOOL


def set_link_times(path, times):
    """Open the reparse point itself, including when it names a directory."""

    def filetime(ns):
        ticks = ns // 100 + 116444736000000000  # 100 ns intervals since 1601.
        if not 0 <= ticks < 1 << 63:
            raise OverflowError("Time outside Windows file time range")
        return wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)

    access, modified = map(filetime, times)
    # FILE_WRITE_ATTRIBUTES, OPEN_EXISTING, OPEN_REPARSE_POINT | BACKUP_SEMANTICS.
    handle = create(str(path), 0x100, 3, None, 3, 0x00200000 | 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not set_file_time(handle, None, ctypes.byref(access), ctypes.byref(modified)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close(handle)


control = kernel.DeviceIoControl
control.argtypes = (
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    wintypes.LPVOID,
)
control.restype = wintypes.BOOL


def set_sparse(fd):
    """Enable holes before extending the staged file. FAT and some network volumes cannot store them."""
    returned = wintypes.DWORD()
    if control(msvcrt.get_osfhandle(fd), 0x900C4, None, 0, None, 0, ctypes.byref(returned), None):  # FSCTL_SET_SPARSE
        return True
    error = ctypes.get_last_error()
    if error in (1, 50):  # ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED
        return False
    raise ctypes.WinError(error)


def check_path(fd, path):
    handle = msvcrt.get_osfhandle(fd)
    size = final_name(handle, None, 0, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    length = final_name(handle, buffer, size, 0)
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= size:
        raise OSError("Destination handle path changed during copy")
    actual = buffer.value
    expected = str(path)
    if not expected.startswith("\\\\?\\"):
        expected = "\\\\?\\UNC\\" + expected[2:] if expected.startswith("\\\\") else "\\\\?\\" + expected
    # Compare case exactly so case-sensitive NTFS directories also fail closed.
    if actual != expected:
        raise OSError(f"Unexpected destination handle path for {str(path)!r}")


def open_fd(path: Path, flags, *, directory=False, share_delete=False, metadata=False, keep_atime=False):
    # FILE_FLAG_OPEN_REPARSE_POINT opens a link itself. BACKUP_SEMANTICS permits directories.
    attributes = 0x00200000 | (0x02000000 if directory else 0)
    # Include FILE_LIST_DIRECTORY so the directory open participates in sharing
    # checks. Without FILE_SHARE_DELETE nobody can rename or replace a held parent.
    # A rename into a folder opens that folder for writing, so FILE_SHARE_WRITE stays.
    access = 0x81 if directory else 0x80000000
    if flags & os.O_RDWR:
        access |= 0x40000000
    sharing = 3
    if metadata:
        # Permit changing attributes even on a read-only file. Pin its name and
        # exclude data writers from the final comparison through the update.
        access |= 0x100  # FILE_WRITE_ATTRIBUTES
        attributes |= 0x80000000  # FILE_FLAG_WRITE_THROUGH
        sharing = 1
    if keep_atime:
        access |= 0x100  # SetFileTime suppresses access-time updates on this handle.
    if share_delete:
        sharing |= 4
    disposition = 3  # OPEN_EXISTING
    if flags & os.O_EXCL:
        disposition = 1  # CREATE_NEW
    elif flags & os.O_CREAT:
        disposition = 4  # OPEN_ALWAYS
    handle = create(str(path), access, sharing, None, disposition, attributes, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (flags & os.O_RDWR))
    except BaseException:
        close(handle)
        raise
    try:
        check_path(fd, path)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_comparison(path):
    fd = open_fd(path, os.O_RDONLY, keep_atime=True)
    keep = wintypes.FILETIME(0xFFFFFFFF, 0xFFFFFFFF)
    if set_file_time(msvcrt.get_osfhandle(fd), None, ctypes.byref(keep), None):
        return fd
    os.close(fd)
    return None


def owned_by_user(fd):
    """Check the owner of the held file against TokenUser and TokenOwner, the owner of what this process makes."""
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer, ref = ctypes.c_void_p, ctypes.byref
    token, owner, descriptor = pointer(), pointer(), pointer()
    if not advapi.OpenProcessToken(pointer(-1), 0x0008, ref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        names = []
        for kind in (1, 4):
            size = wintypes.DWORD()
            advapi.GetTokenInformation(token, kind, None, 0, ref(size))
            names.append(ctypes.create_string_buffer(size.value))
            if not advapi.GetTokenInformation(token, kind, names[-1], size, ref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
        handle = pointer(msvcrt.get_osfhandle(fd))
        error = advapi.GetSecurityInfo(handle, 1, 1, ref(owner), None, None, None, ref(descriptor))
        if error:
            raise ctypes.WinError(error)
        try:
            sids = [ctypes.cast(name, ctypes.POINTER(pointer))[0] for name in names]
            return any(advapi.EqualSid(owner, pointer(sid)) for sid in sids)
        finally:
            kernel.LocalFree(descriptor)
    finally:
        close(token)


class BasicInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_longlong) for name in ("created", "accessed", "written", "changed")] + [
        ("attributes", wintypes.DWORD)
    ]


def change_time(fd):
    """NT change time, including writes that subsequently restore LastWriteTime."""
    info = BasicInfo()
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    if kernel.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
        return info.changed or None
    return None


def update_attributes(fd, info, mode, times):
    """Set ordinary attributes and times together on the verified write-through handle."""
    update = BasicInfo()
    if times and list(times) != [info.st_atime_ns, info.st_mtime_ns]:
        ticks = [ns // 100 + 116444736000000000 for ns in times]
        if not all(0 <= t < 1 << 63 for t in ticks):
            raise OverflowError("Time outside Windows file time range")
        update.accessed, update.written = ticks
    if mode is not None and bool(mode & 0o200) != bool(info.st_mode & 0o200):
        # SetFileInformationByHandle preserves filesystem-managed attributes.
        attrs = info.st_file_attributes & (0x1 | 0x2 | 0x4 | 0x20 | 0x100 | 0x1000 | 0x2000)
        attrs = attrs & ~1 if mode & 0o200 else attrs | 1
        update.attributes = attrs or 0x80
    if update.accessed or update.written or update.attributes:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
        if not kernel.SetFileInformationByHandle(handle, 0, ctypes.byref(update), ctypes.sizeof(update)):
            raise ctypes.WinError(ctypes.get_last_error())
