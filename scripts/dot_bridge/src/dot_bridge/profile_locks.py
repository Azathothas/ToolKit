# SPDX-License-Identifier: 0BSD
"""Preserve FileLock's native protocol, singleton settings and lazy creation."""

import errno
import os
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock as NativeFileLock
from filelock import SoftFileLock

from .profile_paths import creation_mode, make_directory


class _ProfileParent:
    def acquire(self, *args, **kwargs):
        parent = Path(self.lock_file).parent
        if creation_mode(parent, None, directory=True) is not None and not parent.is_dir():
            make_directory(parent, parents=True, exist_ok=True)
        return super().acquire(*args, **kwargs)


if os.name == "posix":

    class _ProfileLockMeta(type(NativeFileLock)):
        def __call__(cls, lock_file, timeout=-1, mode=-1, *args, **kwargs):
            # FileLock's metaclass chooses the singleton before calling __init__.
            mode = creation_mode(Path(lock_file), mode)
            return super().__call__(lock_file, timeout, mode, *args, **kwargs)

    class _CreationMode:
        def _apply_explicit_mode(self, fd):
            # filelock applies explicit modes to a newly created inode only.
            try:
                super()._apply_explicit_mode(fd)
            except OSError as exc:
                if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP):
                    raise

    class _ProfileSoftLock(_CreationMode, SoftFileLock):
        pass

    class FileLock(_ProfileParent, _CreationMode, NativeFileLock, metaclass=_ProfileLockMeta):
        @contextmanager
        def _soft_lock(self):
            if creation_mode(Path(self.lock_file), None) is None:
                with super()._soft_lock() as soft:
                    yield soft
                return
            # As in filelock's Unix fallback, the temporary view borrows the native
            # lock's context. Detach it before its finalizer can release our lock.
            soft = object.__new__(_ProfileSoftLock)
            soft.__dict__ = self.__dict__
            try:
                yield soft
            finally:
                soft.__dict__ = {}

else:

    class FileLock(_ProfileParent, NativeFileLock):
        pass
