# SPDX-License-Identifier: 0BSD
"""Cross-platform `codex exec-server` Local Work executor wrapper & process supervisor.

Implements the `CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH` interception topology cleanly on
Windows (Win32 Job Object `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` + verified tree cleanup)
and POSIX (`PR_SET_PDEATHSIG` on Linux + process-group `SIGTERM`/`SIGKILL`):

  cloud harness <-> codex exec-server forward --connect ws://127.0.0.1:<proxy>
                <-> ExecWsProxy (records redacted JSONL + optional policy guardrails)
                <-> codex exec-server --listen ws://127.0.0.1:0

All non-intercepted `codex` invocations (and invocations already containing `forward`
or `--listen`) pass straight through to the real `codex` binary with a self-recursion
guard. On POSIX the pass-through replaces this process (`os.execve`) so signals, stdio and
the exit status belong to codex itself; Windows has no exec, so it runs codex as a child.

The `--listen` executor always gets `--concurrent-requests` (desktop value, else 32), and
the `start` event records a SHA-256 fingerprint of `--environment-id`, never the id itself.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import ctypes
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .windows_console import takeover_options, terminal_options
from .errors import ValidationError, redact_text
from .exec_proxy import ExecWsProxy, short_hash
from .exec_recorder import ExecPolicyGuard, default_exec_log_dir
from .runtime_env import codex_child_env, find_codex_binary, terminate_process_tree

_WS_URL_RE = re.compile(r"(wss?://(?:127\.0\.0\.1|localhost|\[::1\]):\d+(?:/[^\s]*)?)", re.IGNORECASE)

# The desktop pipelines up to this many requests; codex's own default may be lower.
DEFAULT_CONCURRENT_REQUESTS = "32"


def _flag_value(args: list[str], flag: str) -> str | None:
    """Return the value of `flag` given as `--flag value` or `--flag=value` (last one wins)."""
    found: str | None = None
    for i, tok in enumerate(args):
        if tok == flag and i + 1 < len(args):
            found = args[i + 1]
        elif tok.startswith(flag + "="):
            found = tok[len(flag) + 1 :]
    return found


def ensure_concurrent_requests(listen_args: list[str]) -> list[str]:
    """Return `listen_args` with `--concurrent-requests 32` appended when the desktop omitted it."""
    if _flag_value(listen_args, "--concurrent-requests") is not None:
        return list(listen_args)
    return [*listen_args, "--concurrent-requests", DEFAULT_CONCURRENT_REQUESTS]


def wrapper_start_info(listen_args: list[str], forward_args: list[str]) -> dict[str, Any]:
    """Describe this executor registration for the `start` event without exposing the environment id."""
    env_id = _flag_value(forward_args, "--environment-id")
    remote = _flag_value(forward_args, "--remote")
    return {
        "role": "wrapper",
        "environment_hash": short_hash(env_id) if env_id else None,
        "remote": redact_text(remote) if remote else None,
        "concurrent_requests": _flag_value(listen_args, "--concurrent-requests"),
        "wrapper_pid": os.getpid(),
    }


def passthrough_exec(real_codex: str, argv: list[str], env: dict[str, str], *, posix: bool | None = None) -> int:
    """Hand a non-intercepted invocation to the real codex.

    POSIX: `os.execve` replaces this process and never returns. Windows: run as a child and
    return its exit code.
    """
    use_exec = (os.name != "nt") if posix is None else posix
    if use_exec:
        sys.stdout.flush()
        sys.stderr.flush()
        os.execve(real_codex, [real_codex, *argv], env)
    res = subprocess.run([real_codex, *argv], env=env, check=False, **takeover_options())
    return int(res.returncode)


def should_intercept_exec_server(argv: list[str]) -> bool:
    """Return True only for Desktop Local Work `exec-server --remote ...` invocations (never `forward`/`--listen`)."""
    if "exec-server" not in argv:
        return False
    idx = argv.index("exec-server")
    rest = argv[idx + 1 :]
    if any(tok in ("forward", "--listen") or tok.startswith("--listen=") for tok in rest):
        return False
    has_remote = any(tok == "--remote" or tok.startswith("--remote=") for tok in rest)
    return has_remote


def split_exec_server_args(argv: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Split `[prefix...] exec-server [args...]` into (prefix, listen_extra, forward_extra)."""
    idx = argv.index("exec-server")
    prefix = list(argv[:idx])
    rest = list(argv[idx + 1 :])

    listen_args: list[str] = []
    forward_args: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        # `--remote`, `--remote-transport`, `--environment-id` belong to `forward`.
        if tok in ("--remote", "--remote-transport", "--environment-id"):
            forward_args.append(tok)
            if i + 1 < len(rest):
                forward_args.append(rest[i + 1])
                i += 2
                continue
        elif tok.startswith(("--remote=", "--remote-transport=", "--environment-id=")):
            forward_args.append(tok)
        elif tok == "--concurrent-requests":
            listen_args.append(tok)
            if i + 1 < len(rest):
                listen_args.append(rest[i + 1])
                i += 2
                continue
        elif tok.startswith("--concurrent-requests="):
            listen_args.append(tok)
        else:
            forward_args.append(tok)
        i += 1
    return prefix, listen_args, forward_args


def format_wiring_instructions(
    *,
    listen_port: int = 18427,
    upstream_port: int = 18428,
    remote_url: str = "https://chatgpt.com/backend-api/codex/exec-server",
    environment_id: str = "ENV_ID",
    read_only_fs: bool = False,
    read_only_mode: str | None = None,
) -> str:
    """Return exact stock `codex exec-server` + `dot_bridge exec proxy` wiring commands."""
    ro_flag = " --read-only-fs" if read_only_fs else ""
    if read_only_fs and read_only_mode:
        # The printed command must reproduce the guard the caller asked for, not the default mode.
        ro_flag += f" --read-only-mode {read_only_mode}"
    lines = [
        "# Terminal 1: stock Codex exec-server listener (executes local commands)",
        f"codex exec-server --listen ws://127.0.0.1:{upstream_port}",
        "",
        "# Terminal 2: dot_bridge loopback recording proxy",
        f"dot_bridge exec proxy --listen 127.0.0.1:{listen_port} --upstream ws://127.0.0.1:{upstream_port}{ro_flag}",
        "",
        "# Terminal 3: stock Codex exec-server forwarder (registers PC with cloud)",
        f"codex exec-server forward --remote {remote_url} --environment-id {environment_id} --connect ws://127.0.0.1:{listen_port}",
        "",
        "# Or automatic Desktop integration (set before launching ChatGPT Desktop):",
        "#   CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH=<path-to-dot_executor-launcher>",
    ]
    return "\n".join(lines)


class _Win32JobGuard:
    """Bind child processes to parent lifetime via Win32 Job Object (`KILL_ON_JOB_CLOSE`)."""

    def __init__(self) -> None:
        self._handle: int = 0
        if os.name != "nt":
            return
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            k32.SetInformationJobObject.restype = ctypes.c_int
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int
            self._k32 = k32
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return

            class _IoCounters(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rt", "wt", "ot")]

            class _BasicLimits(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _ExtendedLimits(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimits),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _ExtendedLimits()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(ctypes.c_void_p(job), 9, ctypes.byref(info), ctypes.sizeof(info))
            if ok:
                self._handle = int(job)
            else:
                k32.CloseHandle(ctypes.c_void_p(job))
        except Exception:
            self._handle = 0

    def assign(self, proc: subprocess.Popen[Any]) -> None:
        if os.name != "nt" or not self._handle:
            return
        try:
            handle = getattr(proc, "_handle", None)
            if handle:
                self._k32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), ctypes.c_void_p(int(handle)))
        except Exception:
            pass

    def close(self) -> None:
        if os.name == "nt" and self._handle:
            try:
                self._k32.CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:
                pass
            self._handle = 0


def _linux_pdeathsig_preexec() -> Any:
    if sys.platform != "linux":
        return None

    def _set_pdeath() -> None:
        try:
            libc = ctypes.CDLL("libc.so.6")
            libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG = 1
        except Exception:
            pass

    return _set_pdeath


def _parse_bound_ws_url(
    stream: Any,
    *,
    timeout: float = 30.0,
    proc: subprocess.Popen[Any] | None = None,
) -> str:
    """Read lines from `codex exec-server --listen` stdout until `ws://...` appears, relaying extra lines to stderr."""
    found: list[str] = []
    ready = threading.Event()
    eof_reached = threading.Event()

    def _pump() -> None:
        try:
            for line in stream:
                text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
                if not ready.is_set():
                    m = _WS_URL_RE.search(text)
                    if m:
                        found.append(m.group(1))
                        ready.set()
                        continue
                sys.stderr.write(text)
                sys.stderr.flush()
        except Exception:
            pass
        finally:
            eof_reached.set()
            ready.set()

    t = threading.Thread(target=_pump, name="dot-bridge-exec-stdout", daemon=True)
    t.start()
    ready.wait(timeout=timeout)
    if not found:
        if eof_reached.is_set():
            rc = proc.poll() if proc is not None else None
            if rc is not None:
                raise RuntimeError(f"exec-server --listen exited early with code {rc} before binding ws:// address.")
            raise RuntimeError("exec-server --listen closed stdout before binding ws:// address.")
        raise TimeoutError(f"Timed out after {timeout:.0f}s waiting for exec-server --listen ws:// address.")
    return found[0]


def run_exec_wrapper(
    argv: list[str],
    *,
    codex_bin: str | None = None,
    codex_home: Path | None = None,
    log_dir: Path | None = None,
    policy: ExecPolicyGuard | None = None,
    avoid_paths: set[Path] | None = None,
) -> int:
    """Run the `CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH` wrapper or transparent pass-through."""
    real_codex = find_codex_binary(
        explicit=codex_bin,
        avoid_paths=avoid_paths,
        reject_batch_shims=(os.name == "nt"),
    )
    if not real_codex:
        raise ValidationError("Could not locate real `codex` binary (set DOT_BRIDGE_CODEX_BIN or add codex to PATH).")

    child_env = codex_child_env()
    if codex_home is not None:
        child_env["CODEX_HOME"] = str(codex_home)
    child_env["CODEX_APP_RUNTIME_CLI_PATH"] = real_codex

    # Non-intercepted invocations pass straight through unchanged.
    if not should_intercept_exec_server(argv):
        return passthrough_exec(real_codex, argv, child_env)

    exit_on_stdin_close = (child_env.pop("CODEX_EXEC_SERVER_EXIT_ON_STDIN_CLOSE", "") or "").strip().lower() == "true"
    prefix, listen_extra, forward_extra = split_exec_server_args(argv)
    listen_extra = ensure_concurrent_requests(listen_extra)
    effective_log_dir = log_dir or default_exec_log_dir(codex_home)

    job = _Win32JobGuard()
    popen_extra: dict[str, Any] = {}
    if os.name != "nt":
        popen_extra["start_new_session"] = True
        preexec = _linux_pdeathsig_preexec()
        if preexec is not None:
            popen_extra["preexec_fn"] = preexec

    listen_cmd = [real_codex, *prefix, "exec-server", "--listen", "ws://127.0.0.1:0", *listen_extra]
    listen_proc: subprocess.Popen[Any] | None = None
    forward_proc: subprocess.Popen[Any] | None = None
    proxy: ExecWsProxy | None = None
    stop_ev = threading.Event()

    def _watch_stdin() -> None:
        try:
            while not stop_ev.is_set():
                chunk = sys.stdin.buffer.read(1)
                if not chunk:
                    stop_ev.set()
                    return
        except Exception:
            stop_ev.set()

    try:
        listen_proc = subprocess.Popen(
            listen_cmd,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            **popen_extra,
            **terminal_options(),
        )
        job.assign(listen_proc)
        assert listen_proc.stdout is not None
        upstream_url = _parse_bound_ws_url(listen_proc.stdout, timeout=30.0, proc=listen_proc)

        proxy = ExecWsProxy(
            upstream_url=upstream_url,
            listen_host="127.0.0.1",
            listen_port=0,
            log_dir=effective_log_dir,
            policy=policy,
            start_info=wrapper_start_info(listen_extra, forward_extra),
        )
        proxy_url = proxy.start_background(timeout=10.0)

        forward_cmd = [real_codex, *prefix, "exec-server", "forward", "--connect", proxy_url, *forward_extra]
        forward_proc = subprocess.Popen(
            forward_cmd,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=sys.stdout,
            stderr=sys.stderr,
            **popen_extra,
            **terminal_options(),
        )
        job.assign(forward_proc)

        # Started after both Popen calls so `preexec_fn` forks one thread fewer; an earlier EOF is seen on first read.
        if exit_on_stdin_close:
            threading.Thread(target=_watch_stdin, name="dot-bridge-stdin-eof", daemon=True).start()

        while not stop_ev.is_set():
            if proxy.stopped.is_set():
                if stop_ev.is_set() or proxy.failure_category is None:
                    return 0
                print(
                    f"The exec proxy stopped ({proxy.failure_category}). Run dot_bridge exec wrap again.",
                    file=sys.stderr,
                )
                return 1
            lrc = listen_proc.poll()
            frc = forward_proc.poll()
            if lrc is not None or frc is not None:
                return int(frc if frc is not None else lrc)
            time.sleep(0.1)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        stop_ev.set()
        for proc in (forward_proc, listen_proc):
            if proc is not None and proc.poll() is None:
                terminate_process_tree(proc)
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
        if proxy is not None:
            proxy.stop(timeout=3.0)
        job.close()
