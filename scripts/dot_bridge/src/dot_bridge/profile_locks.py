# SPDX-License-Identifier: 0BSD
"""Preserve FileLock's native protocol, singleton settings and lazy creation."""

import errno
import sys
from pathlib import Path

from filelock import FileLock as NativeFileLock

from .profile_paths import creation_mode, make_directory


if sys.platform.startswith("linux"):

    class _ProfileLockMeta(type(NativeFileLock)):
        def __call__(cls, lock_file, timeout=-1, mode=-1, *args, **kwargs):
            # FileLock's metaclass chooses the singleton before calling __init__.
            mode = creation_mode(Path(lock_file), mode)
            return super().__call__(lock_file, timeout, mode, *args, **kwargs)

    class FileLock(NativeFileLock, metaclass=_ProfileLockMeta):
        def acquire(self, *args, **kwargs):
            parent = Path(self.lock_file).parent
            if creation_mode(parent, None, directory=True) is not None and not parent.is_dir():
                make_directory(parent, parents=True, exist_ok=True)
            return super().acquire(*args, **kwargs)

        def _apply_explicit_mode(self, fd):
            # filelock applies explicit modes to a newly created inode only.
            try:
                super()._apply_explicit_mode(fd)
            except OSError as exc:
                if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP):
                    raise
else:
    FileLock = NativeFileLock
