# SPDX-License-Identifier: 0BSD
"""Creation modes for local profile state. Never change an existing inode's permissions."""


def creation_mode(path, ordinary, *, directory=False):
    import sys

    if sys.platform.startswith("linux") and ".dot_bridge" in path.absolute().parts:
        return 0o700 if directory else 0o600
    return ordinary


def make_directory(path, mode=0o777, *, parents=False, exist_ok=False):
    """Path.mkdir with private intermediate directories inside a Linux profile."""
    wanted = creation_mode(path, None, directory=True)
    if wanted is None:
        return path.mkdir(mode=mode, parents=parents, exist_ok=exist_ok)
    import errno
    import os
    import stat

    try:
        path.mkdir(mode=wanted)
    except FileNotFoundError:
        if not parents:
            raise
        make_directory(path.parent, parents=True, exist_ok=True)
        return make_directory(path, mode, exist_ok=exist_ok)
    except FileExistsError:
        if exist_ok and path.is_dir():
            return
        raise
    # Only the successful creator can restore owner bits removed by a restrictive umask.
    if stat.S_IMODE(path.lstat().st_mode) != wanted:
        try:
            os.chmod(path, wanted, follow_symlinks=False)
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES):
                raise
