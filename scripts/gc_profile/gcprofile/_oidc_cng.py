import ctypes
from ctypes import wintypes
from functools import lru_cache
import os
import struct


_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
_BCRYPT_RSAPUBLIC_MAGIC = int.from_bytes(b'RSA1', 'little')
_BCRYPT_PAD_PKCS1 = 0x00000002
_STATUS_INVALID_SIGNATURE = 0xC000A000
_HANDLE = ctypes.c_void_p
_HANDLE_OUT = ctypes.POINTER(_HANDLE)
_BYTES = ctypes.c_char_p
_ULONG = wintypes.ULONG
_WIDE = wintypes.LPCWSTR


class CngUnavailable(Exception):
    pass


class _Pkcs1Padding(ctypes.Structure):
    _fields_ = [('algorithm', _WIDE)]


@lru_cache(maxsize=1)
def _library():
    if os.name != 'nt':
        raise CngUnavailable('Windows CNG signature verification is unavailable.')
    try:
        dll = ctypes.WinDLL('bcrypt.dll', winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
        functions = {
            'BCryptOpenAlgorithmProvider': (_HANDLE_OUT, _WIDE, _WIDE, _ULONG),
            'BCryptImportKeyPair': (_HANDLE, _HANDLE, _WIDE, _HANDLE_OUT, _BYTES, _ULONG, _ULONG),
            'BCryptVerifySignature': (_HANDLE, ctypes.POINTER(_Pkcs1Padding), _BYTES, _ULONG, _BYTES, _ULONG, _ULONG),
            'BCryptDestroyKey': (_HANDLE,),
            'BCryptCloseAlgorithmProvider': (_HANDLE, _ULONG),
        }
        for name, arguments in functions.items():
            function = getattr(dll, name)
            function.argtypes = arguments
            function.restype = ctypes.c_int32
        return dll
    except (OSError, AttributeError):
        raise CngUnavailable('Windows CNG signature verification is unavailable.') from None


def _check(status):
    if status != 0:
        raise CngUnavailable('Windows CNG signature verification is unavailable.')


def verify_rs256(modulus: bytes, exponent: bytes, digest: bytes, signature: bytes) -> bool:
    blob = struct.pack('<6I', _BCRYPT_RSAPUBLIC_MAGIC, len(modulus) * 8, len(exponent), len(modulus), 0, 0)
    blob += exponent + modulus
    dll = _library()
    algorithm = _HANDLE()
    key = _HANDLE()
    _check(dll.BCryptOpenAlgorithmProvider(ctypes.byref(algorithm), 'RSA', 'Microsoft Primitive Provider', 0))
    try:
        _check(dll.BCryptImportKeyPair(algorithm, None, 'RSAPUBLICBLOB', ctypes.byref(key), blob, len(blob), 0))
        try:
            padding = _Pkcs1Padding('SHA256')
            status = dll.BCryptVerifySignature(key, ctypes.byref(padding), digest, len(digest), signature,
                                               len(signature), _BCRYPT_PAD_PKCS1)
            if (status & 0xFFFFFFFF) == _STATUS_INVALID_SIGNATURE:
                return False
            _check(status)
            return True
        finally:
            _check(dll.BCryptDestroyKey(key))
    finally:
        _check(dll.BCryptCloseAlgorithmProvider(algorithm, 0))
