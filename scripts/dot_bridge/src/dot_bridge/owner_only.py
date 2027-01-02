# SPDX-License-Identifier: 0BSD
"""Whether somebody else on this computer can change a file or folder, for a program that has to start fast.

`fileio.restrict_to_owner` gives the rights. This only looks, with the standard library and little of it. Nobody can
keep something from the administrators, so they are not somebody else."""

import os
import stat

NAME_OF_ANOTHER = 0x20000000  # The reparse tags of symbolic links and junctions have it. Cloud placeholders do not.


def shared(path):
    """Return True for links and paths that another user can read or change."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & NAME_OF_ANOTHER:
        return True
    if os.name == "nt":
        return _on_windows(path, 0xFFFFFFFF)
    return info.st_uid not in (0, os.getuid()) or bool(info.st_mode & 0o077)


def owned_by_user(path):
    """Whether the file is this user's. On Windows the new files of some administrators belong to their group."""
    if os.name == "nt":
        return not _on_windows(path, None)
    return path.stat().st_uid == os.geteuid()


def _on_windows(path, rights):
    import ctypes

    pointer, ref = ctypes.c_void_p, ctypes.byref
    advapi32, kernel32 = ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
    token, me, maker = pointer(), ctypes.create_string_buffer(256), ctypes.create_string_buffer(256)
    if not advapi32.OpenProcessToken(pointer(-1), 0x8, ref(token)):  # This process, TOKEN_QUERY
        raise PermissionError("Windows does not say who runs this process.")
    try:
        for kind, name in ((1, me), (4, maker)):  # TokenUser, TokenOwner: the owner of what this process makes
            if not advapi32.GetTokenInformation(token, kind, name, len(name), ref(ctypes.c_ulong())):
                raise PermissionError("Windows does not say who runs this process.")
    finally:
        kernel32.CloseHandle(token)
    user = ctypes.cast(me, ctypes.POINTER(pointer))[0]

    def ours(sid):
        # WinLocalSystemSid, WinBuiltinAdministratorsSid, WinCreatorOwnerRightsSid: the owner, who is looked at first.
        known = (22, 26, 71)
        same = advapi32.EqualSid(pointer(sid), pointer(user))
        return same or any(advapi32.IsWellKnownSid(pointer(sid), kind) for kind in known)

    what = ctypes.c_wchar_p(os.fspath(path))
    owner, entries, found, entry = pointer(), pointer(), pointer(), pointer()
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    flags = 0x1 if rights is None else 0x1 | 0x4
    if advapi32.GetNamedSecurityInfoW(
        what, 1, flags, ref(owner), None, ref(entries) if rights is not None else None, None, ref(found)
    ):
        raise PermissionError("Windows does not show the rights.")
    try:
        if rights is None:
            new = ctypes.cast(maker, ctypes.POINTER(pointer))[0]
            return not any(advapi32.EqualSid(owner, pointer(sid)) for sid in (user, new))
        if not entries or not ours(owner.value):  # Without a list everybody can do everything.
            return True
        for index in range(ctypes.cast(entries, ctypes.POINTER(ctypes.c_ushort))[2]):
            if not advapi32.GetAce(entries, index, ref(entry)):
                return True
            kind, flags = ctypes.string_at(entry, 2)
            if kind == 1 or flags & 0x8:  # It denies, or it counts only for what is made inside.
                continue
            given = int.from_bytes(ctypes.string_at(entry.value + 4, 4), "little")
            if kind != 0 or given & rights and not ours(entry.value + 8):
                return True
        return False
    finally:
        kernel32.LocalFree(found)
