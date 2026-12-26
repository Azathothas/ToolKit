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


def open_fd(path: Path, flags, *, directory=False, share_delete=False):
    # FILE_FLAG_OPEN_REPARSE_POINT opens a link itself. BACKUP_SEMANTICS permits directories.
    attributes = 0x00200000 | (0x02000000 if directory else 0)
    # Include FILE_LIST_DIRECTORY so the directory open participates in sharing
    # checks. Without FILE_SHARE_DELETE nobody can rename or replace a held parent.
    # A rename into a folder opens that folder for writing, so FILE_SHARE_WRITE stays.
    access = 0x81 if directory else 0x80000000
    if flags & os.O_RDWR:
        access |= 0x40000000
    sharing = 3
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
