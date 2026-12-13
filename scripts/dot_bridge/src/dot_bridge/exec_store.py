# SPDX-License-Identifier: 0BSD
"""Streaming log reader, thread aggregator, watcher, and process killer for Plane 3 exec-recorder.

Fixes all known `dot-recorder` store/watch/procs bugs:
- Streaming bounded reads (caps memory per command & per file)
- Preserves multi-thread session poisoning (does NOT misattribute unthreaded fs/* events to the first thread)
- Proper `file://` URI decoding on Windows & POSIX + shell wrapper unwrapping (`sh -c`, `pwsh -Command`, `cmd /c`)
- Clean midnight UTC file rotation and `--json` output on `watch`
- Cross-platform `find_and_kill_dot_processes`: Linux `/proc/<pid>/environ` + Windows Win32 PEB env inspection,
  self/parent PID exclusion, process-tree termination, and `--dry-run` support

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import collections
import ctypes
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .errors import ValidationError, redact_text
from .exec_recorder import EXEC_LOG_PREFIX, EXEC_LOG_SUFFIX, decode_file_uri
from .runtime_env import terminate_process_tree

MAX_EVENTS_PER_READ = 25_000
MAX_COMMAND_OUTPUT_CHARS = 32 * 1024


def render_argv(argv: list[str] | None) -> str:
    """Format an exec argv cleanly, unwrapping common shell wrappers (`sh -c`, `pwsh -Command`, `cmd /c`)."""
    if not argv:
        return ""
    if len(argv) >= 3:
        head = Path(argv[0]).name.lower()
        flag = argv[1].lower()
        if head in ("sh", "bash", "zsh", "dash", "sh.exe", "bash.exe") and flag in ("-c", "-lc"):
            return argv[2]
        if head in ("pwsh", "pwsh.exe", "powershell", "powershell.exe") and flag in ("-command", "-c"):
            return " ".join(argv[2:])
        if head in ("cmd", "cmd.exe") and flag in ("/c", "/k"):
            return " ".join(argv[2:])
    return " ".join(argv)


def iter_exec_events(
    log_dir: Path,
    *,
    days: int = 3,
    max_events: int = MAX_EVENTS_PER_READ,
) -> list[dict[str, Any]]:
    """Stream bounded events from the most recent `days` daily JSONL files (oldest -> newest)."""
    base = log_dir.expanduser().resolve()
    if not base.is_dir():
        return []
    today = dt.datetime.now(dt.UTC).date()
    day_count = max(1, min(int(days), 30))
    paths = [
        base / f"{EXEC_LOG_PREFIX}{(today - dt.timedelta(days=offset)).isoformat()}{EXEC_LOG_SUFFIX}"
        for offset in range(day_count - 1, -1, -1)
    ]
    ring: collections.deque[dict[str, Any]] = collections.deque(maxlen=max(1, max_events))
    for path in paths:
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw_line in handle:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        ring.append(obj)
        except OSError:
            continue
    return list(ring)


def _compute_session_thread_map(events: list[dict[str, Any]]) -> dict[str, str | None]:
    """Map session -> single thread_id, poisoning to None when >1 thread shares a session (fixes store.rs bug #5)."""
    mapping: dict[str, str | None] = {}
    for ev in events:
        sess = ev.get("session")
        thr = ev.get("thread")
        if not isinstance(sess, str) or not sess or not isinstance(thr, str) or not thr:
            continue
        if sess not in mapping:
            mapping[sess] = thr
        elif mapping[sess] is not None and mapping[sess] != thr:
            mapping[sess] = None
    return mapping


def _event_thread(ev: dict[str, Any], session_threads: dict[str, str | None]) -> str | None:
    thr = ev.get("thread")
    if isinstance(thr, str) and thr:
        return thr
    sess = ev.get("session")
    if isinstance(sess, str) and sess in session_threads:
        return session_threads[sess]
    return None


def summarize_agents(log_dir: Path, *, days: int = 3) -> dict[str, Any]:
    """Aggregate per-thread execution activity (commands, running count, fs writes, denied ops)."""
    events = iter_exec_events(log_dir, days=days)
    session_threads = _compute_session_thread_map(events)
    threads: dict[str, dict[str, Any]] = {}
    running_procs: dict[str, set[str]] = {}

    def _ensure(tid: str) -> dict[str, Any]:
        if tid not in threads:
            threads[tid] = {
                "thread_id": tid,
                "commands": 0,
                "running": 0,
                "fs_events": 0,
                "http_events": 0,
                "denied_events": 0,
                "last_ts": "",
                "last_command": None,
            }
            running_procs[tid] = set()
        return threads[tid]

    for ev in events:
        tid = _event_thread(ev, session_threads)
        if not tid:
            continue
        rec = _ensure(tid)
        ts = str(ev.get("ts") or "")
        if ts > rec["last_ts"]:
            rec["last_ts"] = ts
        kind = ev.get("kind")
        proc = str(ev.get("process") or "")
        if kind == "exec":
            rec["commands"] += 1
            rec["last_command"] = render_argv(ev.get("argv")) or rec["last_command"]
            if proc:
                running_procs[tid].add(proc)
        elif kind == "exit":
            if proc:
                running_procs[tid].discard(proc)
        elif kind == "fs":
            rec["fs_events"] += 1
        elif kind == "http":
            rec["http_events"] += 1
        elif kind == "denied":
            rec["denied_events"] += 1

    out_list: list[dict[str, Any]] = []
    for tid, rec in threads.items():
        rec["running"] = len(running_procs[tid])
        out_list.append(rec)
    out_list.sort(key=lambda r: r["last_ts"], reverse=True)
    return {"days": days, "count": len(out_list), "agents": out_list}


def get_agent_activity(
    log_dir: Path,
    thread_id: str,
    *,
    limit: int = 50,
    days: int = 3,
) -> dict[str, Any]:
    """Return recent commands, fs ops, http calls, and exits for one thread_id."""
    tid_clean = (thread_id or "").strip()
    if not tid_clean:
        raise ValidationError("thread_id is required.")
    events = iter_exec_events(log_dir, days=days)
    session_threads = _compute_session_thread_map(events)
    items: list[dict[str, Any]] = []
    for ev in events:
        if _event_thread(ev, session_threads) != tid_clean:
            continue
        kind = ev.get("kind")
        if kind in ("output", "stdin"):
            continue
        entry: dict[str, Any] = {
            "ts": ev.get("ts"),
            "kind": kind,
            "process": ev.get("process"),
            "tool_call": ev.get("tool_call"),
        }
        if kind == "exec":
            entry["command"] = render_argv(ev.get("argv"))
            entry["cwd"] = decode_file_uri(ev.get("cwd"))
        elif kind == "exit":
            entry["exit_code"] = ev.get("exit_code")
        elif kind == "fs":
            entry["method"] = ev.get("method")
            entry["path"] = ev.get("path")
            entry["bytes"] = ev.get("bytes")
        elif kind == "http":
            entry["http_method"] = ev.get("http_method")
            entry["url"] = ev.get("url")
        elif kind in ("error", "denied"):
            entry["error"] = ev.get("error") or ev.get("deny_reason")
        items.append({k: v for k, v in entry.items() if v is not None})
    lim = max(1, min(int(limit), 500))
    return {"thread_id": tid_clean, "total": len(items), "events": items[-lim:]}


def get_command_output(
    log_dir: Path,
    tool_call_id: str,
    *,
    days: int = 3,
    max_chars: int = MAX_COMMAND_OUTPUT_CHARS,
) -> dict[str, Any]:
    """Reconstruct bounded redacted command output and exit status for one tool_call_id (or process_id)."""
    target = (tool_call_id or "").strip()
    if not target:
        raise ValidationError("tool_call_id is required.")
    events = iter_exec_events(log_dir, days=days)
    command: str | None = None
    cwd: str | None = None
    thread_id: str | None = None
    exit_code: int | None = None
    exited = False
    stdout_buf: list[str] = []
    stderr_buf: list[str] = []
    out_chars = 0
    truncated = False
    cap = max(256, min(int(max_chars), 256 * 1024))

    for ev in events:
        if ev.get("tool_call") != target and ev.get("process") != target:
            continue
        kind = ev.get("kind")
        if kind == "exec":
            command = render_argv(ev.get("argv")) or command
            cwd = decode_file_uri(ev.get("cwd")) or cwd
            thread_id = str(ev.get("thread") or "") or thread_id
        elif kind == "output":
            text = str(ev.get("text") or "")
            if not text:
                continue
            if out_chars + len(text) > cap:
                rem = max(0, cap - out_chars)
                text = text[:rem]
                truncated = True
            if text:
                if str(ev.get("stream") or "stdout") == "stderr":
                    stderr_buf.append(text)
                else:
                    stdout_buf.append(text)
                out_chars += len(text)
        elif kind == "exit":
            exited = True
            exit_code = ev.get("exit_code")

    return {
        "tool_call_id": target,
        "thread_id": thread_id,
        "command": command,
        "cwd": cwd,
        "exited": exited,
        "exit_code": exit_code,
        "stdout": "".join(stdout_buf),
        "stderr": "".join(stderr_buf),
        "truncated": truncated,
    }


def watch_exec_events(
    log_dir: Path,
    *,
    show_output: bool = False,
    show_all: bool = False,
    as_json: bool = False,
    timeout_seconds: float | None = None,
    max_events: int | None = None,
    out_stream: Any = None,
) -> int:
    """Live tail of daily `exec-events-YYYY-MM-DD.jsonl` with midnight UTC rotation and clean exit."""
    stream = out_stream or sys.stdout
    base = log_dir.expanduser().resolve()
    deadline = (time.monotonic() + timeout_seconds) if timeout_seconds is not None else None
    cur_date: dt.date | None = None
    cur_handle: Any = None
    emitted = 0

    def _open_today(*, seek_end: bool) -> None:
        nonlocal cur_date, cur_handle
        today = dt.datetime.now(dt.UTC).date()
        if cur_date == today and cur_handle is not None:
            return
        if cur_handle is not None:
            try:
                cur_handle.close()
            except OSError:
                pass
            cur_handle = None
        cur_date = today
        path = base / f"{EXEC_LOG_PREFIX}{today.isoformat()}{EXEC_LOG_SUFFIX}"
        if path.is_file():
            cur_handle = path.open("r", encoding="utf-8", errors="replace")
            if seek_end:
                cur_handle.seek(0, os.SEEK_END)

    try:
        _open_today(seek_end=not show_all)
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            if max_events is not None and emitted >= max_events:
                return 0
            today = dt.datetime.now(dt.UTC).date()
            if cur_date != today or cur_handle is None:
                _open_today(seek_end=False if cur_date is not None and cur_date != today else not show_all)
            if cur_handle is None:
                time.sleep(0.15)
                continue
            pos = cur_handle.tell()
            line = cur_handle.readline()
            if not line:
                time.sleep(0.1)
                continue
            if not line.endswith("\n"):
                # Partial line still being written; rewind and retry cleanly.
                cur_handle.seek(pos)
                time.sleep(0.05)
                continue
            try:
                ev = json.loads(line.strip())
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("kind") or "")
            if kind == "output" and not show_output:
                continue
            if as_json:
                stream.write(json.dumps(ev, ensure_ascii=False) + "\n")
            else:
                ts = str(ev.get("ts") or "")
                summary = (
                    render_argv(ev.get("argv"))
                    if kind == "exec"
                    else str(
                        ev.get("summary_redacted") or ev.get("text") or ev.get("error") or ev.get("exit_code") or ""
                    )
                )
                stream.write(f"[{ts}] {kind} thread={ev.get('thread') or '-'} {summary[:200]}\n")
            stream.flush()
            emitted += 1
    except KeyboardInterrupt:
        return 0
    finally:
        if cur_handle is not None:
            try:
                cur_handle.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Cross-platform process discovery & termination (`CODEX_THREAD_ID` / `CODEX_TOOL_CALL_ID`)
# ---------------------------------------------------------------------------


def _scan_linux_proc_env(thread_id: str, tool_call_id: str | None, excluded_pids: set[int]) -> list[int]:
    matched: list[int] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return matched
    t_needle = f"CODEX_THREAD_ID={thread_id}".encode()
    c_needle = f"CODEX_TOOL_CALL_ID={tool_call_id}".encode() if tool_call_id else None
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in excluded_pids:
            continue
        try:
            raw = (entry / "environ").read_bytes()
        except OSError:
            continue
        parts = raw.split(b"\x00")
        if t_needle in parts and (c_needle is None or c_needle in parts):
            matched.append(pid)
    return matched


def _read_windows_process_env(pid: int) -> dict[str, str] | None:
    """Best-effort Win32 PEB environment block read for a same-user 64-bit process."""
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    k32.ReadProcessMemory.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    k32.ReadProcessMemory.restype = ctypes.c_int
    ntdll.NtQueryInformationProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, 0, int(pid))
    if not handle:
        return None
    h_void = ctypes.c_void_p(handle)
    try:

        class _Pbi(ctypes.Structure):
            _fields_ = [
                ("ExitStatus", ctypes.c_long),
                ("PebBaseAddress", ctypes.c_uint64),
                ("AffinityMask", ctypes.c_uint64),
                ("BasePriority", ctypes.c_long),
                ("UniqueProcessId", ctypes.c_uint64),
                ("InheritedFromUniqueProcessId", ctypes.c_uint64),
            ]

        pbi = _Pbi()
        ret_len = ctypes.c_uint32(0)
        status = ntdll.NtQueryInformationProcess(
            h_void, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)
        )
        if status != 0 or not pbi.PebBaseAddress:
            return None

        def _read_u64(addr: int) -> int | None:
            buf = ctypes.c_uint64(0)
            read = ctypes.c_size_t(0)
            ok = k32.ReadProcessMemory(h_void, ctypes.c_void_p(addr), ctypes.byref(buf), 8, ctypes.byref(read))
            return buf.value if ok and read.value == 8 else None

        # On 64-bit Windows: PEB+0x20=ProcessParameters; +0x80=Environment; +0x3F0=EnvironmentSize.
        proc_params = _read_u64(pbi.PebBaseAddress + 0x20)
        if not proc_params:
            return None
        env_ptr = _read_u64(proc_params + 0x80)
        raw_env_size = _read_u64(proc_params + 0x3F0) or 0
        if not env_ptr:
            return None
        # Never clamp UP past a smaller EnvironmentSize allocation (avoids unmapped-page ERROR_PARTIAL_COPY).
        to_read = min(int(raw_env_size), 256 * 1024) if raw_env_size > 0 else 4096
        if to_read < 4:
            return None
        raw_buf = ctypes.create_string_buffer(to_read)
        read = ctypes.c_size_t(0)
        ok = k32.ReadProcessMemory(h_void, ctypes.c_void_p(env_ptr), raw_buf, to_read, ctypes.byref(read))
        if not ok or read.value < 4:
            return None
        text = raw_buf.raw[: read.value].decode("utf-16-le", errors="ignore")
        env_map: dict[str, str] = {}
        for entry in text.split("\x00"):
            if not entry:
                break
            if "=" in entry:
                k, v = entry.split("=", 1)
                if k:
                    env_map[k] = v
        return env_map
    except Exception:
        return None
    finally:
        k32.CloseHandle(h_void)


def _scan_windows_proc_env(thread_id: str, tool_call_id: str | None, excluded_pids: set[int]) -> list[int]:
    if os.name != "nt":
        return []
    matched: list[int] = []
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.EnumProcesses.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
        psapi.EnumProcesses.restype = ctypes.c_int
        pids = (ctypes.c_uint32 * 4096)()
        needed = ctypes.c_uint32(0)
        if not psapi.EnumProcesses(ctypes.byref(pids), ctypes.sizeof(pids), ctypes.byref(needed)):
            return []
        count = needed.value // ctypes.sizeof(ctypes.c_uint32)
        for i in range(count):
            pid = int(pids[i])
            if pid <= 4 or pid in excluded_pids:
                continue
            env_map = _read_windows_process_env(pid)
            if not env_map:
                continue
            if env_map.get("CODEX_THREAD_ID") == thread_id and (
                tool_call_id is None or env_map.get("CODEX_TOOL_CALL_ID") == tool_call_id
            ):
                matched.append(pid)
    except Exception:
        return matched
    return matched


def find_and_kill_dot_processes(
    thread_id: str,
    *,
    tool_call_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Find (and optionally tree-terminate) local child processes tagged with CODEX_THREAD_ID."""
    tid = (thread_id or "").strip()
    if not tid:
        raise ValidationError("thread_id is required.")
    tcid = (tool_call_id or "").strip() or None
    excluded = {os.getpid()}
    ppid = getattr(os, "getppid", None)
    if callable(ppid):
        try:
            excluded.add(int(ppid()))
        except OSError:
            pass

    if os.name == "nt":
        pids = _scan_windows_proc_env(tid, tcid, excluded)
    else:
        pids = _scan_linux_proc_env(tid, tcid, excluded)

    killed: list[int] = []
    errors: list[str] = []
    if not dry_run:
        for pid in pids:
            try:
                terminate_process_tree(pid)
                killed.append(pid)
            except Exception as exc:
                errors.append(f"pid={pid}: {redact_text(str(exc))}")

    out: dict[str, Any] = {
        "thread_id": tid,
        "tool_call_id": tcid,
        "dry_run": bool(dry_run),
        "matched_pids": pids,
        "killed_pids": killed,
    }
    if errors:
        out["errors"] = errors
    return out
