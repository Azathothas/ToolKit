# SPDX-License-Identifier: 0BSD
"""Report an unconfirmed analytics append without copying paths or OS error text into diagnostics."""

import errno
import logging
import os
import stat
import threading
from contextlib import suppress
from pathlib import Path


ACTIVE = "analytics.jsonl.fsync"
PREFIX = ACTIVE + "-"
CAUSES = frozenset(errno.errorcode.values()) | {"unknown"}

_warned = set()
_lock = threading.Lock()


def _finding(cause):
    if cause == "EDQUOT":
        action = "Free space in the profile's disk quota."
    elif cause == "EROFS":
        action = "Make the profile volume writable."
    elif cause == "ENOSPC":
        action = "Free space on the profile volume."
    else:
        action = "Check the profile volume for storage errors."
    return {
        "cause": cause,
        "message": f"Request ledger fsync failed ({cause}). Recent records may be lost after a crash. {action}",
    }


def _empty_file(info):
    return stat.S_ISREG(info.st_mode) and info.st_size == 0


def _markers(folder):
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.startswith(PREFIX) and (cause := entry.name[len(PREFIX) :]) in CAUSES:
                if _empty_file(entry.stat(follow_symlinks=False)):
                    yield folder / entry.name, cause


def current(home):
    folder = home / ".dot_bridge"
    active = folder / ACTIVE
    with suppress(OSError):
        if _empty_file(active.lstat()):
            for _, cause in _markers(folder):
                return _finding(cause)
            return _finding("unknown")
    return None


def failed(active, exc):
    cause = errno.errorcode.get(exc.errno, "unknown")
    key = (os.getpid(), cause)
    with _lock:
        first = key not in _warned
        _warned.add(key)
    if first:
        logging.getLogger(__name__).warning("%s", _finding(cause)["message"], extra={"bridge_safe": True})
    # The append lock serializes marker transitions. An empty entry needs no file data blocks.
    folder = active.parent
    marker = folder / (PREFIX + cause)
    with suppress(OSError):
        if os.access(active, os.F_OK):
            if not _empty_file(active.lstat()):
                return
        else:
            active.touch(mode=0o600, exist_ok=False)
        if marker.exists():
            return
        for previous, _ in _markers(folder):
            previous.replace(marker)
            return
        marker.touch(mode=0o600, exist_ok=False)


def sync(fd, ledger):
    active = ledger + ".fsync"
    try:
        os.fsync(fd)
    except OSError as exc:
        failed(Path(active), exc)
    else:
        # A fixed name keeps the healthy path independent of the number of profile files.
        if os.access(active, os.F_OK):
            with suppress(OSError):
                active = Path(active)
                if not _empty_file(active.lstat()):
                    return
                for path, _ in _markers(active.parent):
                    path.unlink(missing_ok=True)
                active.unlink(missing_ok=True)
