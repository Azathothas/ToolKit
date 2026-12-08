"""The processes on this machine, to find (and end) the ones a test left running.

Only ever used on processes this pytest run started, and it cannot reach any other (round 12, M4):

  * a process is picked only when its command line names the directory as a path: the directory followed by a
    path separator, a quote, a space or the end (pytest-12 never matches pytest-123);
  * a descendant is picked only when its creation time is at or after its parent's (a parent pid that was
    reused by a later process is not a parent);
  * nothing created before this pytest process itself is ever picked: the machine's other processes (a real
    keep-alive supervisor, an ssh loop) were all running before it, so none can match, whatever they name;
  * a process whose creation time cannot be read is never picked.
"""

import os
import re
import subprocess
import sys
import time


def processes() -> list[tuple[int, int, str, int | None]]:
    """(pid, parent pid, command line, creation time) of every process this user can see; "" when its command line
    can't be read, None when its creation time can't. Creation times compare only with each other."""
    if sys.platform == "win32":
        return _windows()
    if os.path.isdir("/proc"):
        found = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/cmdline", "rb") as f:
                    line = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
                with open(f"/proc/{name}/stat") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                parent, created = int(fields[1]), int(fields[19])  # ppid; starttime (ticks since boot)
            except (OSError, ValueError, IndexError):
                continue
            found.append((int(name), parent, line, created))
        return found
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,etime=,command="], capture_output=True, text=True,
                         timeout=30).stdout
    now = int(time.time())
    found = []
    for row in out.splitlines():
        parts = row.split(None, 3)
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            found.append((int(parts[0]), int(parts[1]), parts[3] if len(parts) > 3 else "",
                          _since(parts[2], now)))
    return found


def _since(etime: str, now: int) -> int | None:
    """ps's elapsed time ([[dd-]hh:]mm:ss) as a start time in seconds; None when it does not parse."""
    match = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)", etime.strip())
    if not match:
        return None
    days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    return now - (((days * 24 + hours) * 60 + minutes) * 60 + seconds)


def _windows() -> list[tuple[int, int, str, int | None]]:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
    ntdll.NtQueryInformationProcess.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                                ctypes.POINTER(wintypes.ULONG))
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    class UnicodeString(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]

    def details(pid: int) -> tuple[str, int | None]:
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return "", None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            created = None
            if kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            size = wintypes.ULONG(0)
            ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(size))  # ProcessCommandLineInformation
            if not size.value:
                return "", created
            buffer = ctypes.create_string_buffer(size.value)
            if ntdll.NtQueryInformationProcess(handle, 60, buffer, size, ctypes.byref(size)) != 0:
                return "", created
            text = UnicodeString.from_buffer(buffer)
            return (ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ""), created
        finally:
            kernel.CloseHandle(handle)

    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return []
    found = []
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            pid = entry.th32ProcessID
            line, created = details(pid) if pid else ("", None)
            found.append((pid, entry.th32ParentProcessID, line, created))
            ok = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def _normal(text: str) -> str:
    return text.replace("\\", "/").casefold()


def names(directory, line: str) -> bool:
    """`line` names `directory` as a path: followed by a separator, a quote, a space or the end."""
    needle = _normal(str(directory)).rstrip("/")
    return re.search(re.escape(needle) + r"(?=[/\"'\s]|$)", _normal(line)) is not None


def ancestors(pid: int, table) -> set[int]:
    parents = {row[0]: row[1] for row in table}
    seen = set()
    while pid in parents and pid not in seen:
        seen.add(pid)
        pid = parents[pid]
    return seen


def _created(table) -> dict:
    return {row[0]: (row[3] if len(row) > 3 else None) for row in table}


def started_under(directory, table=None) -> list[tuple[int, int, str]]:
    """Processes this pytest run started whose command line names `directory` (any slash, any case), with
    their descendants, as (pid, parent pid, command line); never this process or one of its ancestors (a shell
    that ran pytest with --basetemp names it too), never one created before this process (see the module
    docstring)."""
    table = processes() if table is None else table
    created = _created(table)
    mine = ancestors(os.getpid(), table)
    floor = created.get(os.getpid())
    if floor is None:
        return []  # this process's own creation time is unknown: nothing can be told apart, so nothing is picked

    def eligible(pid: int) -> bool:
        return pid not in mine and created.get(pid) is not None and created[pid] >= floor

    picked = {row[0] for row in table if eligible(row[0]) and names(directory, row[2])}
    grew = True
    while grew:
        grew = False
        for row in table:
            pid, parent = row[0], row[1]
            if parent in picked and pid not in picked and eligible(pid) and created[pid] >= created[parent]:
                picked.add(pid)
                grew = True
    return [(row[0], row[1], row[2]) for row in table if row[0] in picked]


def terminate_under(directory) -> list[tuple[int, int, str]]:
    """End the processes started_under(directory); returns them.

    On Windows each is opened first, and only then is the list taken again: an open handle keeps its pid
    from being reused, so a process that ended meanwhile is never mistaken for another that got its pid.
    """
    found = started_under(directory)
    if not found:
        return []
    if sys.platform != "win32":
        import signal

        for pid, _parent, _line in started_under(directory):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        return found
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handles = {}
    try:
        for pid, _parent, _line in found:
            handle = kernel.OpenProcess(0x0001 | 0x1000, False, pid)  # PROCESS_TERMINATE | QUERY_LIMITED
            if handle:
                handles[pid] = handle
        still = {pid for pid, _parent, _line in started_under(directory)}
        for pid, handle in handles.items():
            if pid in still:
                kernel.TerminateProcess(handle, 1)
    finally:
        for handle in handles.values():
            kernel.CloseHandle(handle)
    return found


def leftovers(directory, *, grace: float = 10.0) -> list[tuple[int, int, str]]:
    """Processes started under `directory` still running after `grace` seconds (each ends its own way: a
    stand-in exits once its parent's pipe closes). All of them are ended before this returns them."""
    deadline = time.monotonic() + grace
    found = started_under(directory)
    while found and time.monotonic() < deadline:
        time.sleep(0.25)
        found = started_under(directory)
    return terminate_under(directory) if found else []
