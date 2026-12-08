"""Native NTFS opens, identity and ACL operations for winstate."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import re
from uuid import UUID


class NativeError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class _UnicodeString(c.Structure):
    _fields_ = [('length', w.USHORT), ('maximum_length', w.USHORT), ('buffer', w.LPWSTR)]


class _ObjectAttributes(c.Structure):
    _fields_ = [('length', w.ULONG), ('root_directory', w.HANDLE),
                ('object_name', c.POINTER(_UnicodeString)), ('attributes', w.ULONG),
                ('security_descriptor', w.LPVOID), ('security_qos', w.LPVOID)]


class _IoStatus(c.Structure):
    _fields_ = [('status_or_pointer', w.LPVOID), ('information', c.c_size_t)]


class _FileInfo(c.Structure):
    _fields_ = [('attributes', w.DWORD), ('created', w.FILETIME), ('accessed', w.FILETIME),
                ('written', w.FILETIME), ('volume_serial', w.DWORD), ('size_high', w.DWORD),
                ('size_low', w.DWORD), ('links', w.DWORD), ('index_high', w.DWORD),
                ('index_low', w.DWORD)]


class _AclSize(c.Structure):
    _fields_ = [('ace_count', w.DWORD), ('bytes_in_use', w.DWORD), ('bytes_free', w.DWORD)]


class _AllowAce(c.Structure):
    _fields_ = [('kind', w.BYTE), ('flags', w.BYTE), ('size', w.WORD), ('mask', w.DWORD)]


def _api(dll, name, result, *args):
    fn = getattr(c.WinDLL(dll, use_last_error=True), name)
    fn.restype = result
    fn.argtypes = args
    return fn


_kernel = 'kernel32'
_advapi = 'advapi32'
_nt = 'ntdll'
_ptr = c.POINTER
_close = _api(_kernel, 'CloseHandle', w.BOOL, w.HANDLE)
_free = _api(_kernel, 'LocalFree', w.HLOCAL, w.HLOCAL)
_current_process = _api(_kernel, 'GetCurrentProcess', w.HANDLE)
_current_thread = _api(_kernel, 'GetCurrentThread', w.HANDLE)
_open_token = _api(_advapi, 'OpenProcessToken', w.BOOL, w.HANDLE, w.DWORD, _ptr(w.HANDLE))
_open_thread_token = _api(_advapi, 'OpenThreadToken', w.BOOL, w.HANDLE, w.DWORD, w.BOOL,
                          _ptr(w.HANDLE))
_get_token = _api(_advapi, 'GetTokenInformation', w.BOOL, w.HANDLE, w.DWORD, w.LPVOID,
                  w.DWORD, _ptr(w.DWORD))
_string_sid = _api(_advapi, 'ConvertSidToStringSidW', w.BOOL, w.LPVOID, _ptr(w.LPWSTR))
_make_sd = _api(_advapi, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', w.BOOL,
                w.LPCWSTR, w.DWORD, _ptr(w.LPVOID), _ptr(w.DWORD))
_get_security = _api(_advapi, 'GetSecurityInfo', w.DWORD, w.HANDLE, w.DWORD, w.DWORD,
                     _ptr(w.LPVOID), _ptr(w.LPVOID), _ptr(w.LPVOID), _ptr(w.LPVOID), _ptr(w.LPVOID))
_sd_control = _api(_advapi, 'GetSecurityDescriptorControl', w.BOOL, w.LPVOID,
                   _ptr(w.WORD), _ptr(w.DWORD))
_get_acl_info = _api(_advapi, 'GetAclInformation', w.BOOL, w.LPVOID, w.LPVOID, w.DWORD, w.DWORD)
_get_ace = _api(_advapi, 'GetAce', w.BOOL, w.LPVOID, w.DWORD, _ptr(w.LPVOID))
_known_folder = _api('shell32', 'SHGetKnownFolderPath', w.LONG, w.LPVOID, w.DWORD,
                     w.HANDLE, _ptr(w.LPWSTR))
_co_free = _api('ole32', 'CoTaskMemFree', None, w.LPVOID)
_query_dos_device = _api(_kernel, 'QueryDosDeviceW', w.DWORD, w.LPCWSTR, w.LPWSTR, w.DWORD)
_final_name = _api(_kernel, 'GetFinalPathNameByHandleW', w.DWORD, w.HANDLE,
                   w.LPWSTR, w.DWORD, w.DWORD)
_volume_mounts = _api(_kernel, 'GetVolumePathNamesForVolumeNameW', w.BOOL, w.LPCWSTR,
                      w.LPWSTR, w.DWORD, _ptr(w.DWORD))
_file_info = _api(_kernel, 'GetFileInformationByHandle', w.BOOL, w.HANDLE, _ptr(_FileInfo))
_volume_info = _api(_kernel, 'GetVolumeInformationByHandleW', w.BOOL, w.HANDLE, w.LPWSTR,
                    w.DWORD, _ptr(w.DWORD), _ptr(w.DWORD), _ptr(w.DWORD), w.LPWSTR, w.DWORD)
_nt_open = _api(_nt, 'NtCreateFile', w.LONG, _ptr(w.HANDLE), w.DWORD, _ptr(_ObjectAttributes),
                _ptr(_IoStatus), w.LPVOID, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.LPVOID, w.ULONG)
_nt_list = _api(_nt, 'NtQueryDirectoryFile', w.LONG, w.HANDLE, w.HANDLE, w.LPVOID, w.LPVOID,
                _ptr(_IoStatus), w.LPVOID, w.ULONG, w.DWORD, w.BOOLEAN, w.LPVOID, w.BOOLEAN)
_nt_volume = _api(_nt, 'NtQueryVolumeInformationFile', w.LONG, w.HANDLE, _ptr(_IoStatus),
                  w.LPVOID, w.ULONG, w.DWORD)
_to_dos_error = _api(_nt, 'RtlNtStatusToDosError', w.ULONG, w.LONG)


_REPARSE = 0x400
_FILE_ALL_ACCESS = 0x1F01FF
_TRUSTED_SYSTEM = frozenset(('S-1-5-18', 'S-1-5-32-544'))


def _require(ok):
    if not ok:
        raise NativeError(c.get_last_error())


def local_app_data():
    folder = c.create_string_buffer(UUID('f1b32785-6fba-4fcf-9d55-7b8e7f157091').bytes_le)
    path = w.LPWSTR()
    try:
        # KF_FLAG_DONT_VERIFY does not traverse the live profile or create a folder.
        result = _known_folder(folder, 0x4000, None, c.byref(path))
        if result != 0 or not path:
            raise NativeError(result)
        return path.value
    finally:
        _co_free(c.cast(path, w.LPVOID))


def _sid_text(sid):
    result = w.LPWSTR()
    _require(sid and _string_sid(sid, c.byref(result)))
    try:
        return result.value
    finally:
        _free(c.cast(result, w.HLOCAL))


def current_user():
    token = w.HANDLE()
    if _open_thread_token(_current_thread(), 8, True, c.byref(token)):
        _close(token)
        raise NativeError(1349)  # ERROR_BAD_TOKEN_TYPE: no impersonated access.
    if c.get_last_error() != 1008:  # ERROR_NO_TOKEN
        raise NativeError(c.get_last_error())
    _require(_open_token(_current_process(), 8, c.byref(token)))  # TOKEN_QUERY
    try:
        needed = w.DWORD()
        if _get_token(token, 1, None, 0, c.byref(needed)) or c.get_last_error() != 122:
            raise NativeError(c.get_last_error())
        data = c.create_string_buffer(needed.value)
        _require(_get_token(token, 1, data, len(data), c.byref(needed)))  # TokenUser
        return _sid_text(w.LPVOID.from_buffer(data).value)
    finally:
        _close(token)


def disk_device(drive):
    names = c.create_unicode_buffer(32768)
    _require(_query_dos_device(drive, names, len(names)))
    if not re.fullmatch(r'\\Device\\HarddiskVolume[0-9]+', names.value):
        return None
    return names.value


@contextmanager
def private_directory_sd(user):
    acl = ''.join(f'(A;OICI;FA;;;{sid})' for sid in sorted(_TRUSTED_SYSTEM | {user}))
    sd = w.LPVOID()
    _require(_make_sd(f'O:{user}D:P{acl}', 1, c.byref(sd), None))
    try:
        yield sd
    finally:
        _free(sd)


@contextmanager
def open_path(parent, name, *, directory, create_sd=None):
    # File-list/read-data access participates in NT sharing. READ_CONTROL and
    # attributes alone would not make our lack of FILE_SHARE_DELETE effective.
    read_access = 0x00120081  # SYNCHRONIZE | READ_CONTROL | FILE_READ_ATTRIBUTES | read/list
    options = 0x00200020 | (1 if directory else 0x40)
    utf16_length = len(name.encode('utf-16-le'))
    object_name = _UnicodeString(utf16_length, utf16_length + 2, name)
    attributes = _ObjectAttributes(c.sizeof(_ObjectAttributes), parent, c.pointer(object_name),
                                   0x1040, create_sd, None)  # OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE
    handle = w.HANDLE()
    io = _IoStatus()
    status = _nt_open(c.byref(handle), read_access, c.byref(attributes), c.byref(io), None,
                      0x80, 1, 2 if create_sd else 1, options, None, 0)
    if status < 0:
        if status & 0xFFFFFFFF == 0xC000050B:  # STATUS_REPARSE_POINT_ENCOUNTERED
            raise NativeError(4395)
        raise NativeError(_to_dos_error(status))
    try:
        yield handle
    finally:
        _close(handle)


def information(handle):
    info = _FileInfo()
    _require(_file_info(handle, c.byref(info)))
    return info


def is_reparse(info):
    return bool(info.attributes & _REPARSE)


def fixed_ntfs(handle):
    device = (w.ULONG * 2)()  # FILE_FS_DEVICE_INFORMATION
    io = _IoStatus()
    status = _nt_volume(handle, c.byref(io), device, c.sizeof(device), 4)
    if status != 0:
        raise NativeError(_to_dos_error(status))
    if io.information != c.sizeof(device):
        raise NativeError(13)
    device_type, characteristics = device
    # FILE_DEVICE_DISK, without FILE_REMOVABLE_MEDIA or FILE_REMOTE_DEVICE.
    if device_type != 7 or characteristics & 0x11:
        return False
    filesystem = c.create_unicode_buffer(32)
    _require(_volume_info(handle, None, 0, None, None, None, filesystem, len(filesystem)))
    return filesystem.value == 'NTFS'


def _path_by_handle(handle, volume_format):
    name = c.create_unicode_buffer(32768)
    length = _final_name(handle, name, len(name), volume_format)
    _require(length != 0)
    if length >= len(name):
        raise NativeError(206)
    return name.value


def final_name(handle):
    return _path_by_handle(handle, 2)  # VOLUME_NAME_NT | FILE_NAME_NORMALIZED


def mount_paths(volume_root):
    volume_guid = _path_by_handle(volume_root, 1)  # VOLUME_NAME_GUID
    paths = c.create_unicode_buffer(32768)
    needed = w.DWORD()
    _require(_volume_mounts(volume_guid, paths, len(paths), c.byref(needed)))
    if not 0 < needed.value <= len(paths):
        raise NativeError(13)
    return paths[:needed.value].split('\0')


def is_private(handle, user, *, directory):
    owner = w.LPVOID()
    dacl = w.LPVOID()
    sd = w.LPVOID()
    status = _get_security(handle, 1, 5, c.byref(owner), None, c.byref(dacl), None, c.byref(sd))
    try:
        if status:
            raise NativeError(status)
        trusted = _TRUSTED_SYSTEM | {user}
        if not dacl or not owner or _sid_text(owner) not in trusted:
            return False
        if directory:
            control = w.WORD()
            revision = w.DWORD()
            _require(_sd_control(sd, c.byref(control), c.byref(revision)))
            if not control.value & 0x1000:  # SE_DACL_PROTECTED
                return False
        size = _AclSize()
        _require(_get_acl_info(dacl, c.byref(size), c.sizeof(size), 2))  # AclSizeInformation
        durable_grant = False
        for index in range(size.ace_count):
            address = w.LPVOID()
            _require(_get_ace(dacl, index, c.byref(address)))
            ace = _AllowAce.from_address(address.value)
            # Only ordinary allow ACEs. No placeholders, inherit-only entries,
            # conditional/object ACEs, or unknown principals, even on children.
            if ace.kind != 0 or ace.size < 16 or ace.flags & ~0x13:
                return False
            trustee = _sid_text(address.value + c.sizeof(_AllowAce))
            if trustee not in trusted:
                return False
            inherits_to_both = ace.flags & 3 == 3  # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
            if trustee == user and ace.mask == _FILE_ALL_ACCESS:
                durable_grant |= not directory or inherits_to_both
        return durable_grant
    finally:
        if sd:
            _free(sd)


def has_entries(handle):
    # FileNamesInformation, one entry per call. An empty NTFS directory can
    # report '.' and '..', but anything else is enough to refuse initialization.
    data = c.create_string_buffer(1024)
    io = _IoStatus()
    for index in range(3):
        status = _nt_list(handle, None, None, None, c.byref(io), data, len(data),
                          12, True, None, index == 0)
        if status & 0xFFFFFFFF == 0x80000006:  # STATUS_NO_MORE_FILES
            return False
        if status != 0:
            raise NativeError(_to_dos_error(status))
        name_bytes = w.ULONG.from_buffer(data, 8).value
        if name_bytes == 0 or name_bytes % 2 or 12 + name_bytes > io.information:
            raise NativeError(13)  # ERROR_INVALID_DATA
        if data[12:12 + name_bytes] not in (b'.\0', b'.\0.\0'):
            return True
    raise NativeError(13)
