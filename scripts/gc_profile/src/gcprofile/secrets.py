"""Per-profile secret storage: DPAPI-sealed files on Windows, 0600 files elsewhere.

Why not the OS keyring: the official CLI keeps ONE token under a fixed
keyring entry ("google-colab-cli", "oauth_token"), so a second account
overwrites the first. Each profile instead owns a `secrets/` directory, and
the keyring backend in `keyring_backend.py` points the official CLI at it.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import re
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path

from .errors import GcError
from .fsutil import atomic_write, ensure_private_dir

_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,80}\Z")
_MAX_SECRET = 256 * 1024


class SecretStore:
    def __init__(self, profile_root: Path):
        self.root = Path(profile_root) / "secrets"

    def _path(self, name: str) -> Path:
        if not _NAME.match(name):
            raise ValueError(f"bad secret name {name!r}")
        return self.root / (name + (".dpapi" if os.name == "nt" else ".secret"))

    def _entropy(self, name: str) -> bytes:
        # Bind each blob to its slot: a sealed file copied to another name or
        # profile fails to open instead of silently impersonating it.
        context = f"gc_profile/secret/v1\0{os.path.normcase(str(self.root.resolve()))}\0{name}"
        return hashlib.sha256(context.encode("utf-8")).digest()

    def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    def get(self, name: str) -> bytes | None:
        path = self._path(name)
        try:
            blob = path.read_bytes()
        except FileNotFoundError:
            return None
        if len(blob) > _MAX_SECRET * 2:
            raise GcError("secret_unreadable", f"{path} is implausibly large.")
        if os.name != "nt":
            return blob
        try:
            return bytes(_dpapi(bytearray(blob), self._entropy(name), decrypt=True))
        except DpapiError:
            raise GcError("secret_unreadable", f"{path} cannot be unsealed by this Windows user.",
                          hint="Secrets are bound to the Windows account that wrote them; sign in again.") from None

    def put(self, name: str, value: bytes) -> None:
        if len(value) > _MAX_SECRET:
            raise ValueError("secret too large")
        ensure_private_dir(self.root)
        try:
            payload = value if os.name != "nt" else bytes(_dpapi(bytearray(value), self._entropy(name), decrypt=False))
        except DpapiError as error:
            raise GcError("secret_unwritable", f"Windows DPAPI refused to seal {name}: {error}") from None
        atomic_write(self._path(name), payload, private=True)

    def delete(self, name: str) -> bool:
        try:
            self._path(name).unlink()
            return True
        except FileNotFoundError:
            return False

    def names(self) -> list[str]:
        if not self.root.is_dir():
            return []
        suffix = ".dpapi" if os.name == "nt" else ".secret"
        return sorted(p.name[: -len(suffix)] for p in self.root.iterdir() if p.name.endswith(suffix))


def seal(value: bytes, context: str) -> bytes:
    """`value` sealed for this user (DPAPI on Windows, bound to `context`); unchanged elsewhere, where the file
    holding it must be 0600 (fsutil's private=True). For short-lived files that are not a profile's secrets."""
    if os.name != "nt":
        return value
    try:
        return bytes(_dpapi(bytearray(value), _context_entropy(context), decrypt=False))
    except DpapiError as error:
        raise GcError("secret_unwritable", f"Windows DPAPI refused to seal {context}: {error}") from None


def unseal(blob: bytes, context: str) -> bytes:
    """What seal() sealed for the same `context` (a blob sealed for another context, or user, is refused)."""
    if os.name != "nt":
        return blob
    try:
        return bytes(_dpapi(bytearray(blob), _context_entropy(context), decrypt=True))
    except DpapiError:
        raise GcError("secret_unreadable", f"{context} cannot be unsealed by this Windows user.") from None


def _context_entropy(context: str) -> bytes:
    return hashlib.sha256(f"gc_profile/sealed/v1\0{context}".encode("utf-8")).digest()


# ---- DPAPI (CryptProtectData / CryptUnprotectData), salvaged from the first build --------

class DpapiError(Exception):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


@lru_cache(maxsize=1)
def _apis():
    if os.name != "nt":
        raise DpapiError("DPAPI is Windows-only")
    try:
        crypt = ctypes.WinDLL("crypt32.dll", winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32, use_last_error=True)
        kernel = ctypes.WinDLL("kernel32.dll", winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32, use_last_error=True)
    except OSError as error:
        raise DpapiError(str(error)) from None
    blob = ctypes.POINTER(_Blob)
    common = (blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob)
    protect = crypt.CryptProtectData
    protect.argtypes = (blob, wintypes.LPCWSTR) + common
    protect.restype = wintypes.BOOL
    unprotect = crypt.CryptUnprotectData
    unprotect.argtypes = (blob, ctypes.POINTER(wintypes.LPWSTR)) + common
    unprotect.restype = wintypes.BOOL
    free = kernel.LocalFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = ctypes.c_void_p
    return protect, unprotect, free


def _dpapi(data: bytearray, entropy: bytes, *, decrypt: bool) -> bytearray:
    if not data:
        raise DpapiError("empty input")
    protect, unprotect, free = _apis()
    source_buffer = (ctypes.c_ubyte * len(data)).from_buffer(data)
    entropy_buffer = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    source = _Blob(len(data), source_buffer)
    extra = _Blob(len(entropy), entropy_buffer)
    output = _Blob()
    function = unprotect if decrypt else protect
    ok = function(ctypes.byref(source), None, ctypes.byref(extra), None, None,
                  _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output))
    try:
        if not ok or not output.data:
            raise DpapiError(f"DPAPI {'unprotect' if decrypt else 'protect'} failed ({ctypes.get_last_error()})")
        return bytearray(ctypes.string_at(output.data, output.size))
    finally:
        if output.data:
            with contextlib.suppress(Exception):
                ctypes.memset(output.data, 0, output.size)
            free(output.data)
