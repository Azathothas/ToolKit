"""The processes on this machine, to find (and end) the ones a test left running.

Only ever used on processes whose command line names a pytest temporary
directory (see conftest.py): never on anything else the machine runs.
"""

import os
import subprocess
import sys
import time


def processes() -> list[tuple[int, int, str]]:
    """(pid, parent pid, command line) of every process this user can see; "" when its command line can't be read."""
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
                    parent = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            found.append((int(name), parent, line))
        return found
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=30).stdout
    found = []
    for row in out.splitlines():
        parts = row.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            found.append((int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else ""))
    return found


def _windows() -> list[tuple[int, int, str]]:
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
    ntdll.NtQueryInformationProcess.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                                ctypes.POINTER(wintypes.ULONG))
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    class UnicodeString(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]

    def command_line(pid: int) -> str:
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.ULONG(0)
            ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(size))  # ProcessCommandLineInformation
            if not size.value:
                return ""
            buffer = ctypes.create_string_buffer(size.value)
            if ntdll.NtQueryInformationProcess(handle, 60, buffer, size, ctypes.byref(size)) != 0:
                return ""
            text = UnicodeString.from_buffer(buffer)
            return ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ""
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
            found.append((pid, entry.th32ParentProcessID, command_line(pid) if pid else ""))
            ok = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def _normal(text: str) -> str:
    return text.replace("\\", "/").casefold()


def ancestors(pid: int, table: list[tuple[int, int, str]]) -> set[int]:
    parents = {p: parent for p, parent, _ in table}
    seen = set()
    while pid in parents and pid not in seen:
        seen.add(pid)
        pid = parents[pid]
    return seen


def started_under(directory, table=None) -> list[tuple[int, int, str]]:
    """Processes whose command line names `directory` (any slash, any case), with their descendants; never
    this process or one of its ancestors (a shell that ran pytest with --basetemp names it too)."""
    table = processes() if table is None else table
    needle = _normal(str(directory))
    mine = ancestors(os.getpid(), table)
    picked = {pid for pid, _parent, line in table if pid not in mine and needle in _normal(line)}
    grew = True
    while grew:
        grew = False
        for pid, parent, _line in table:
            if parent in picked and pid not in picked and pid not in mine:
                picked.add(pid)
                grew = True
    return [row for row in table if row[0] in picked]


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
