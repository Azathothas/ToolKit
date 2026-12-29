# SPDX-License-Identifier: 0BSD
"""Bounded private records of final service decisions."""

import logging
import re
import time


from .profile_locks import FileLock
from .errors import BridgeError, PolicyRefusal
from .fileio import _ensure_private_dir, atomic_write_bytes

log = logging.getLogger(__name__)
MARKER_TTL = 7 * 86400
MARKER_LIMIT = 4096
_FILTER_BYTES = 128 * 1024


def _bits(path):
    # Four independent portions of the existing SHA-256 digest index the overflow filter.
    for offset in range(0, 64, 16):
        yield divmod(int(path.name[offset : offset + 16], 16) % (8 * _FILTER_BYTES), 8)


def _recent(path, cutoff):
    try:
        return path.stat().st_mtime > cutoff
    except FileNotFoundError:
        return False


class RefusalMarkers:
    def __init__(self, root, unsaved):
        self.root = root
        self.unsaved = unsaved

    def _possible(self, paths, now):
        if self.unsaved.get(self.root, 0) > now - MARKER_TTL:
            return True
        epoch = int(now // MARKER_TTL)
        for period in (epoch, epoch - 1):
            path = self.root / f"overflow-{period}"
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                continue
            if len(data) != _FILTER_BYTES or any(all(data[i] & (1 << bit) for i, bit in _bits(p)) for p in paths):
                return True
        return False

    def known(self, paths):
        now = time.time()
        try:
            return any(_recent(p, now - MARKER_TTL) for p in paths) or self._possible(paths, now)
        except OSError:
            return True

    def check(self, path, *, legacy=None):
        now = time.time()
        try:
            if _recent(path, now - MARKER_TTL):
                raise PolicyRefusal(replayed=True)
            if not (legacy and _recent(legacy, now - MARKER_TTL)) and not self._possible(
                [path, legacy] if legacy else [path], now
            ):
                return
        except OSError:
            pass
        # A compacted or unreadable marker can withhold a repeat but cannot establish a service reason.
        raise BridgeError("Cannot verify the prior decision. Check the original result.", code="conversation_conflict")

    def remember(self, paths):
        try:
            _ensure_private_dir(self.root)
            with FileLock(str(self.root.with_suffix(".lock")), mode=0o600):
                for path in paths:
                    path.touch(mode=0o600)
                self._prune()
            return True
        except OSError:
            self.unsaved[self.root] = time.time()
            log.warning("Cannot persist a refusal marker")
            return False

    def prune(self):
        if self.root.is_dir():
            with FileLock(str(self.root.with_suffix(".lock")), mode=0o600):
                self._prune()

    def _prune(self):
        now = time.time()
        epoch = int(now // MARKER_TTL)
        recent = []
        for path in self.root.iterdir():
            if re.fullmatch(r"[a-f0-9]{64}", path.name):
                stamp = path.stat().st_mtime
                if stamp > now - MARKER_TTL:
                    recent.append((stamp, path))
                else:
                    path.unlink()
            elif re.fullmatch(r"overflow-[0-9]+", path.name) and (
                path.name not in (f"overflow-{epoch}", f"overflow-{epoch - 1}") or not _recent(path, now - MARKER_TTL)
            ):
                path.unlink()
        if len(recent) <= MARKER_LIMIT:
            return
        excess = sorted(recent)[:-MARKER_LIMIT]
        overflow = self.root / f"overflow-{epoch}"
        try:
            bits = bytearray(overflow.read_bytes())
        except FileNotFoundError:
            bits = bytearray(_FILTER_BYTES)
        if len(bits) != _FILTER_BYTES:
            raise OSError("Invalid overflow filter")
        for _, path in excess:
            for index, bit in _bits(path):
                bits[index] |= 1 << bit
        # Publish the fallback first so concurrent lookups and process death cannot reopen evicted keys.
        atomic_write_bytes(overflow, bits, private=True)
        for _, path in excess:
            path.unlink()
