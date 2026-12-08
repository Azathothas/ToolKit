"""Handle-relative NTFS I/O for the isolated image proof."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w

from . import _winstate_native as nt


_METADATA = 0x00120080  # SYNCHRONIZE | READ_CONTROL | FILE_READ_ATTRIBUTES
_READ = _METADATA | 1  # FILE_READ_DATA or FILE_LIST_DIRECTORY
_STAGE_WRITE = 0x00010002  # DELETE (rename) | FILE_WRITE_DATA
_FILE_OPEN_MODES = {'read': (_READ, 1), 'identity': (_METADATA, 1),
                    'exclusive': (_READ, 0), 'stage': (_READ | _STAGE_WRITE, 0),
                    'append': (_READ | 0x0004, 1)}  # FILE_APPEND_DATA, share read


class _Rename(c.Structure):
    _fields_ = [('flags', w.DWORD), ('root', w.HANDLE), ('length', w.DWORD),
                ('leaf', w.WCHAR * 64)]


_read = nt._api('kernel32', 'ReadFile', w.BOOL, w.HANDLE, w.LPVOID,
                w.DWORD, c.POINTER(w.DWORD), w.LPVOID)
_write = nt._api('kernel32', 'WriteFile', w.BOOL, w.HANDLE, w.LPVOID,
                 w.DWORD, c.POINTER(w.DWORD), w.LPVOID)
_flush = nt._api('kernel32', 'FlushFileBuffers', w.BOOL, w.HANDLE)
_rename = nt._api('ntdll', 'NtSetInformationFile', w.LONG, w.HANDLE,
                  c.POINTER(nt._IoStatus), w.LPVOID, w.ULONG, w.DWORD)
_query = nt._api('ntdll', 'NtQueryInformationFile', w.LONG, w.HANDLE,
                 c.POINTER(nt._IoStatus), w.LPVOID, w.ULONG, w.DWORD)


def _check_status(status):
    if status != 0:
        if status & 0xffffffff == 0xc000050b:
            raise nt.NativeError(4395)  # STATUS_REPARSE_POINT_ENCOUNTERED
        raise nt.NativeError(nt._to_dos_error(status))


def _leaf(name):
    if not name or name in ('.', '..') or any(x in name for x in '\\/:\0'):
        raise nt.NativeError(123)  # ERROR_INVALID_NAME
    return name.encode('utf-16-le')


@contextmanager
def private_file_sd(user):
    acl = ''.join(f'(A;;FA;;;{sid})' for sid in sorted(nt._TRUSTED_SYSTEM | {user}))
    sd = w.LPVOID()
    nt._require(nt._make_sd(f'O:{user}D:P{acl}', 1, c.byref(sd), None))
    try:
        yield sd
    finally:
        nt._free(sd)


@contextmanager
def open_leaf(parent, name, *, directory=False, create_sd=None, mode='read'):
    create = create_sd is not None
    if create and not create_sd or not create and mode in ('stage', 'directory_stage'):
        raise ValueError('A staging handle requires a non-null creation descriptor.')
    if directory:
        if mode == 'read':
            access, share = _READ, 3  # A relative rename needs share-write on the target directory.
        elif mode == 'directory_stage':
            access, share = _READ | 0x00010000, 3  # DELETE is required to rename this newly created directory.
        else:
            raise ValueError('Directory handles use the dedicated sharing modes.')
    else:
        access, share = _FILE_OPEN_MODES[mode]
    length = len(_leaf(name))
    object_name = nt._UnicodeString(length, length + 2, name)
    attrs = nt._ObjectAttributes(c.sizeof(nt._ObjectAttributes), parent, c.pointer(object_name),
                                 0x1040, create_sd, None)  # OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE
    options = 0x00200020 | (1 if directory else 0x40)  # OPEN_REPARSE_POINT | synchronous
    handle, io = w.HANDLE(), nt._IoStatus()
    _check_status(nt._nt_open(c.byref(handle), access, c.byref(attrs), c.byref(io), None,
                              0x80, share, 2 if create else 1, options, None, 0))
    try:
        yield handle
    finally:
        nt._close(handle)


def entries(root, limit):
    names = set()
    data, io = c.create_string_buffer(1024), nt._IoStatus()
    for index in range(limit + 3):  # one entry per call, plus dot entries and EOF
        status = nt._nt_list(root, None, None, None, c.byref(io), data, len(data),
                             12, True, None, index == 0)  # FileNamesInformation
        if status & 0xffffffff == 0x80000006:  # STATUS_NO_MORE_FILES
            return names
        _check_status(status)
        length = w.ULONG.from_buffer(data, 8).value
        if not length or length % 2 or not 12 + length <= io.information <= len(data):
            raise nt.NativeError(13)
        try:
            name = data[12:12 + length].decode('utf-16-le')
        except UnicodeError:
            raise nt.NativeError(13) from None
        if name not in ('.', '..'):
            if name in names:
                raise nt.NativeError(13)
            names.add(name)
            if len(names) > limit:
                break
    raise OverflowError


def unnamed_data_only(handle, *, directory):
    # FILE_STREAM_INFORMATION: NextEntryOffset, StreamNameLength, two LARGE_INTEGERs, StreamName.
    buf, io = c.create_string_buffer(1024), nt._IoStatus()
    status = _query(handle, c.byref(io), buf, len(buf), 22)  # FileStreamInformation
    if status & 0xffffffff in (0x80000005, 0xc0000023):  # BUFFER_OVERFLOW / BUFFER_TOO_SMALL
        return False
    _check_status(status)
    if io.information == 0:
        return directory
    if not 24 <= io.information <= len(buf):
        raise nt.NativeError(13)
    name = '::$DATA'.encode('utf-16-le')
    next_offset = w.ULONG.from_buffer(buf).value
    length = w.ULONG.from_buffer(buf, 4).value
    return (next_offset == 0 and length == len(name) and 24 + length <= io.information
            and buf[24:24 + length] == name)


def read(handle, size):
    buffer = c.create_string_buffer(size)
    count = w.DWORD()
    nt._require(_read(handle, buffer, size, c.byref(count), None))
    if count.value != size:
        raise nt.NativeError(13)
    return buffer.raw


def write(handle, data):
    count = w.DWORD()
    nt._require(_write(handle, data, len(data), c.byref(count), None))
    if count.value != len(data):
        raise nt.NativeError(29)  # ERROR_WRITE_FAULT


def flush(handle):
    nt._require(_flush(handle))


def rename_new(root, source, destination):
    length = len(_leaf(destination))
    if length >= 128:
        raise nt.NativeError(123)
    info = _Rename(0, root, length, destination)  # No replace, including POSIX replacement.
    io = nt._IoStatus()
    _check_status(_rename(source, c.byref(io), c.byref(info), c.sizeof(info),
                          65))  # FileRenameInformationEx
