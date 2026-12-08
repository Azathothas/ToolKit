import ctypes
from ctypes import wintypes
from functools import lru_cache
import os


_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
_CRYPTPROTECT_UI_FORBIDDEN = 0x00000001
_BYTE = ctypes.c_ubyte
_BYTE_PTR = ctypes.POINTER(_BYTE)
_POINTER = ctypes.c_void_p


class DpapiUnavailable(Exception):
    pass


class DpapiRejected(Exception):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', _BYTE_PTR)]


_BLOB_PTR = ctypes.POINTER(_Blob)


def _signature(dll, name, arguments, result):
    function = getattr(dll, name)
    function.argtypes = arguments
    function.restype = result
    return function


@lru_cache(maxsize=1)
def _apis():
    if os.name != 'nt':
        raise DpapiUnavailable
    try:
        crypt = ctypes.WinDLL('crypt32.dll', winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
        kernel = ctypes.WinDLL('kernel32.dll', winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
        common = (_BLOB_PTR, _POINTER, _POINTER, wintypes.DWORD, _BLOB_PTR)
        protect = _signature(crypt, 'CryptProtectData', (_BLOB_PTR, wintypes.LPCWSTR) + common, wintypes.BOOL)
        unprotect = _signature(crypt, 'CryptUnprotectData', (_BLOB_PTR, ctypes.POINTER(wintypes.LPWSTR)) + common,
                               wintypes.BOOL)
        free = _signature(kernel, 'LocalFree', (_POINTER,), _POINTER)
        return protect, unprotect, free
    except (AttributeError, OSError):
        raise DpapiUnavailable from None


def transform(data: bytearray, entropy: bytes, *, decrypt: bool, output_limit: int) -> bytearray:
    if (type(data) is not bytearray or not 0 < len(data) <= 65_536
            or type(entropy) is not bytes or len(entropy) != 32 or type(decrypt) is not bool
            or type(output_limit) is not int or not 0 < output_limit <= 65_536):
        raise DpapiRejected
    protect, unprotect, free = _apis()
    source_buffer = (_BYTE * len(data)).from_buffer(data)
    entropy_buffer = (_BYTE * len(entropy)).from_buffer_copy(entropy)
    source = _Blob(len(data), source_buffer)
    additional = _Blob(len(entropy), entropy_buffer)
    output = _Blob()
    function = unprotect if decrypt else protect
    try:
        succeeded = function(ctypes.byref(source), None, ctypes.byref(additional), None, None,
                             _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output))
        if not succeeded or not output.data or not 0 < output.size <= output_limit:
            raise DpapiRejected
        return bytearray(ctypes.cast(output.data, ctypes.POINTER(_BYTE * output.size)).contents)
    finally:
        if output.data:
            if output.size:
                ctypes.memset(output.data, 0, min(output.size, 65_536))
            if free(output.data):
                raise DpapiUnavailable
