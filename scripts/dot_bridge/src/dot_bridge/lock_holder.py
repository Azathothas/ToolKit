# SPDX-License-Identifier: 0BSD
"""Say which program holds a lock file, since when it runs, and what to do then."""

import os
import re
import time
from pathlib import Path


def _posix_holders(path):
    """The kernel's own list. It has no process number for a holder outside this container."""
    try:
        row = os.stat(path)
        listed = Path("/proc/locks").read_text(encoding="ascii", errors="replace")
    except OSError:
        return []
    where = f"{os.major(row.st_dev):02x}:{os.minor(row.st_dev):02x}:{row.st_ino}"
    found = []
    for line in listed.splitlines():
        words = line.split()
        # A line with an arrow is a program that waits for the lock.
        if len(words) > 5 and words[1] != "->" and words[5] == where and words[4].isdigit() and int(words[4]):
            found.append(int(words[4]))
    return found


def _windows_holders(path):
    """The Restart Manager knows the programs that have a file open. It starts and stops nothing here."""
    import ctypes
    from ctypes import wintypes

    class Process(ctypes.Structure):
        _fields_ = [("pid", wintypes.DWORD), ("started", wintypes.FILETIME)]

    class Info(ctypes.Structure):
        _fields_ = [
            ("process", Process),
            ("app", wintypes.WCHAR * 256),
            ("service", wintypes.WCHAR * 64),
            ("type", wintypes.DWORD),
            ("status", wintypes.DWORD),
            ("session", wintypes.DWORD),
            ("restartable", wintypes.BOOL),
        ]

    manager = ctypes.WinDLL("rstrtmgr")
    session = wintypes.DWORD()
    if manager.RmStartSession(ctypes.byref(session), 0, ctypes.create_unicode_buffer(33)):
        return []
    try:
        files = (wintypes.LPCWSTR * 1)(str(path))
        if manager.RmRegisterResources(session, 1, files, 0, None, 0, None):
            return []
        needed, count, reason = wintypes.UINT(), wintypes.UINT(8), wintypes.DWORD()
        rows = (Info * 8)()
        if manager.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), rows, ctypes.byref(reason)):
            return []
        return [row.process.pid for row in rows[: count.value]]
    finally:
        manager.RmEndSession(session)


def _command(words):
    """The program and its commands. Paths, values and options can be private, so they stay out."""
    if not words:
        return "unknown program"
    program = Path(words[0]).name
    for index, word in enumerate(words):
        if re.fullmatch(r"dot_bridge(?:\.[a-z_]+)?", word) or Path(word).stem in ("dot_bridge", "dot-bridge"):
            name = word if word.startswith("dot_bridge.") else "dot_bridge"
            parts, skip = [], False
            for part in words[index + 1 :]:
                if skip:
                    skip = False
                elif part in ("--codex-home", "--profile", "--config"):
                    skip = True
                elif part.startswith("-"):
                    continue
                elif re.fullmatch(r"[a-z][a-z-]{1,19}", part) and len(parts) < 2:
                    parts.append(part)
                else:
                    break
            return " ".join([name, *parts])
    return program


def holders(path):
    """One line for each process that has this lock, or an empty list when the system does not tell."""
    import psutil

    try:
        pids = _windows_holders(path) if os.name == "nt" else _posix_holders(path)
    except (OSError, AttributeError, ValueError):
        return []
    lines = []
    for pid in dict.fromkeys(pids):
        if pid == os.getpid():
            lines.append("this program itself, in another task")
            continue
        try:
            proc = psutil.Process(pid)
            since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(proc.create_time()))
            lines.append(f"{_command(proc.cmdline())} (process {pid}, running since {since})")
        except (psutil.Error, OSError):
            continue
    return lines


def refusal(path):
    """The sentence for a lock that stayed taken: what, who, and the next step."""
    found = holders(path)
    who = f"It is held by {' and '.join(found)}." if found else "The system does not name its holder."
    return f"Another operation holds {Path(path).name}. {who} When that one is done, check the status and repeat the command."


def error(exc, *, http=False):
    """The refusal for a FileLock timeout that no caller has explained. A remote caller learns no local program."""
    from .errors import BridgeError

    if http:
        text = "Another operation holds a lock of this profile. Repeat the call when that one is done."
    elif work := getattr(exc, "work", None):
        from .compute_record import describe

        text = f"The lease is busy: {describe(work)}. Repeat the command when that one is done."
    else:
        text = refusal(exc.lock_file)
    return BridgeError(text, code="busy")
