"""Start a windowless background process that outlives the one that started it.

On Windows, a process belongs to its creator's job objects, and many
launchers put everything they start in one (terminals, agents' sandboxes,
CI runners, Task Scheduler), often with "kill on job close": when that job
ends, so does every process in it. CREATE_BREAKAWAY_FROM_JOB is not enough:
a job without JOB_OBJECT_LIMIT_BREAKAWAY_OK refuses it, and in nested jobs it
fails silently - CreateProcess succeeds, and the child leaves only the inner
jobs that allow breakaway and stays in the first one that does not (tested:
tests/test_round10.py, K6). So the child is created suspended with the flag,
and resumed only if it is then in no job at all. Otherwise (and when the flag
is refused) it is terminated before it ran, and the process is created
through WMI (Win32_Process.Create) instead: WMI's provider host starts it,
outside every job of the caller (in a job of WMI's that allows breakaway and
kills nothing when it closes). Its environment would be the user's default one, so the real
command is started by a small bootstrap (`python -P -m gcprofile.spawn FILE LOG`)
that reads the caller's argv, environment and log path from a handoff file
(deleted as soon as it is read) and waits for the command. Only
when WMI fails too does the process stay in the caller's job ("in_job"),
which the answer says.

The handoff file lives in a directory of its own (the caller names it; never
the keep-alive state directory), sealed for this user (DPAPI on Windows,
0600 elsewhere), and holds only the allowlisted environment below, which
every path passes: what gc_profile, the official CLI, Windows and TLS need,
never the rest of the caller's (other tools' tokens and keys). A handoff
older than HANDOFF_MAX_AGE (its bootstrap never ran) is swept away. The
bootstrap writes its own failure to the log.

Every path keeps the process windowless: pythonw.exe, CREATE_NO_WINDOW, and
a hidden start-up window for WMI. The bootstrap logs whether it is in a job
and that job's limits. Where PowerShell runs in Constrained Language Mode, or
Defender's ASR rule "Block process creations originating from PSExec and WMI
commands" is on, the WMI path fails: the answer is then IN_JOB, with why.

On POSIX a new session (start_new_session, "setsid") leaves the caller's
process group and terminal, and outlives an SSH logout wherever logind keeps
a session's processes (KillUserProcesses=no: what distributions ship;
systemd's own compiled default is yes). When lingering is on (`loginctl
show-user $USER -p Linger`: the user's systemd manager runs with no session
at all) and the caller names a unit, the process is a transient service of
that manager instead (`systemd-run --user --unit=UNIT`, path
SYSTEMD_SERVICE), which outlives every logout, KillUserProcesses=yes
included; its output is appended to the log, and its environment (the
allowlist below) is passed by name, never on a command line. Without
lingering the user manager stops at the last logout, a service with it, so
a new session is used (and with KillUserProcesses=yes nothing outlives a
logout: doctor says so). A systemd-run that fails started nothing: a new
session then.

On every path, Windows and POSIX, with `ready` (keepalive: the supervisor
recorded itself), the start waits for that up to READY_SECONDS. A process
that exits first (for WMI: its bootstrap, which waits for it; for a
systemd service: its unit, which `systemctl --user show` then says is
inactive, failed or not loaded) is a failure (`failed`), never started a
second time. One still silent then is not: a
cold start (the first after a pull, compiling under a virus scan) can take
longer. The answer says `starting` instead, and the caller keeps waiting
for it in its own way.
"""

from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

# What spawn_detached() reports as `path`.
DETACHED = "detached"      # the caller is in no job (Windows), or a new session (POSIX)
BREAKAWAY = "breakaway"    # left the caller's job (it allows breakaway)
WMI = "wmi"                # created by WMI, outside every job of the caller
IN_JOB = "in_job"          # neither worked: it ends when the caller's job does
SYSTEMD_SERVICE = "systemd_service"  # POSIX: a transient service of the user's systemd manager (lingering)
# How long a start waits for `ready` (the supervisor recorded itself), and for systemd-run, in seconds.
READY_SECONDS = 30.0
# How long the `loginctl` question may take (seconds).
LOGINCTL_TIMEOUT = 5.0

_WMI_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$startup = New-CimInstance -Namespace root/cimv2 -ClassName Win32_ProcessStartup "
    "-Property @{ShowWindow = [uint16]0} -ClientOnly; "
    "$r = Invoke-CimMethod -Namespace root/cimv2 -ClassName Win32_Process -MethodName Create "
    "-Arguments @{CommandLine = $env:GC_PROFILE_SPAWN_COMMAND; CurrentDirectory = $env:GC_PROFILE_SPAWN_CWD; "
    "ProcessStartupInformation = $startup}; "
    "[Console]::Out.Write(\"$($r.ReturnValue) $($r.ProcessId)\")"
)


# The environment a detached process gets, on every path: names (compared in upper case) and prefixes.
ENV_NAMES = frozenset({
    # Windows itself, and where things are
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "OS", "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "COMPUTERNAME", "USERNAME", "USERDOMAIN",
    "TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ", "USER", "LOGNAME", "SHELL",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    # the user's systemd manager, for `systemd-run --user` and `loginctl` (POSIX)
    "DBUS_SESSION_BUS_ADDRESS",
    # the network: proxies and certificate stores
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "CURL_CA_BUNDLE", "WEBSOCKET_CLIENT_CA_BUNDLE", "NIX_SSL_CERT_FILE",
    # Python, gc_profile and the official CLI (never what upstream.profile_env scrubs: see allowed_env)
    "PYTHONPATH", "PYTHONHOME", "PYTHONNOUSERSITE", "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONSAFEPATH",
    "GOOGLE_CLOUD_QUOTA_PROJECT", "NO_COLOR",
})
ENV_PREFIXES = ("GC_PROFILE", "COLAB_CLI_")
# A handoff file whose bootstrap never read it (seconds): swept away by the next start.
HANDOFF_MAX_AGE = 300.0
HANDOFF_SUFFIX = ".handoff"


def allowed_env(env: dict | None = None) -> dict[str, str]:
    """`env` (default: this process's) reduced to ENV_NAMES and ENV_PREFIXES, less what upstream.profile_env
    scrubs (another tool's credentials or keyring, a profile directory): one policy for both."""
    from .upstream import scrubbed

    source = os.environ if env is None else env
    return {key: value for key, value in source.items()
            if (key.upper() in ENV_NAMES or key.upper().startswith(ENV_PREFIXES)) and not scrubbed(key)}


def background_python() -> str:
    """The interpreter for windowless background work: pythonw.exe on Windows."""
    if os.name == "nt":
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def in_job() -> bool | None:
    """Whether this process belongs to a job object (Windows); None elsewhere or when unknown."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    result = wintypes.BOOL()
    if not kernel.IsProcessInJob(wintypes.HANDLE(-1), None, ctypes.byref(result)):
        return None
    return bool(result.value)


_SUSPENDED = 0x4  # CREATE_SUSPENDED


def _in_any_job(process) -> bool | None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    result = wintypes.BOOL()
    if not kernel.IsProcessInJob(int(process._handle), None, ctypes.byref(result)):
        return None
    return bool(result.value)


def _resume(process) -> None:
    """Resume a process created suspended (Popen keeps no thread handle: NtResumeProcess)."""
    import ctypes
    from ctypes import wintypes

    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    status = ntdll.NtResumeProcess(int(process._handle))
    if status != 0:
        process.kill()
        raise OSError(f"NtResumeProcess failed (NTSTATUS {status & 0xFFFFFFFF:#x})")


def spawn_detached(argv: list[str], *, log_path: Path, env: dict | None = None, cwd: str | None = None,
                   handoff_dir: Path | None = None, unit: str | None = None, ready=None) -> dict:
    """Start `argv` with stdin closed and stdout/stderr appended to `log_path`, detached from this process.

    Returns {"pid": ..., "path": DETACHED | BREAKAWAY | WMI | IN_JOB | SYSTEMD_SERVICE}; for IN_JOB a
    `warning`, `failed` when the process exited before `ready` came, `starting` when `ready` had not come
    within READY_SECONDS (see the module docstring). The pid of a WMI
    start is the bootstrap's (it waits for the command), and a systemd service's is None (its answer names
    its `unit` instead): a supervisor records its own pid itself. DETACHED: this process is in no job;
    BREAKAWAY: it is, and the child left every one of them. `env` (default: this process's) is reduced to allowed_env() on every path. `cwd`
    (default: the log's directory) is where the process runs. `handoff_dir` (default: `spawn` beside the
    log) holds the WMI path's handoff file. `unit` (POSIX): the systemd unit name, used when lingering is
    on. `ready`: a callable that says the process has started (keepalive: the supervisor recorded
    itself), waited for within READY_SECONDS on every path.
    """
    env = allowed_env(env)
    cwd = cwd or str(Path(log_path).parent)
    kwargs: dict = {"stdin": subprocess.DEVNULL, "close_fds": True, "env": env, "cwd": cwd}
    if os.name != "nt":
        return _spawn_posix(argv, log_path, kwargs, unit=unit, ready=ready)
    # No window, ever: pythonw.exe has no console, and CREATE_NO_WINDOW covers a console interpreter too -
    # including the one a venv's launcher (uv's python.exe trampoline) starts as its child, which under
    # DETACHED_PROCESS would get a brand-new visible console.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    if in_job() is False:
        with open(log_path, "a", encoding="utf-8") as log:
            process = subprocess.Popen(argv, creationflags=flags, stdout=log, stderr=log, **kwargs)
        return _started({"pid": process.pid, "path": DETACHED}, ready, lambda: process.poll())
    with open(log_path, "a", encoding="utf-8") as log:
        try:
            process = subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB | _SUSPENDED,
                                       stdout=log, stderr=log, **kwargs)
        except OSError:
            process = None  # a job refuses breakaway (ERROR_ACCESS_DENIED)
    if process is not None:
        if _in_any_job(process) is False:
            _resume(process)
            return _started({"pid": process.pid, "path": BREAKAWAY}, ready, lambda: process.poll())
        process.kill()  # still in one of this process's jobs (a silent, partial breakaway): it never ran
        process.wait()
    try:
        pid = _wmi_spawn(argv, log_path=log_path, env=env, cwd=cwd,
                         handoff_dir=handoff_dir or Path(log_path).parent / "spawn")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        why = f"{type(error).__name__}: {error}"
    else:
        from .keepalive import process_started

        # The bootstrap waits for the command: it ending first is the command's end (its code is not ours).
        return _started({"pid": pid, "path": WMI}, ready, lambda: None if process_started(pid) else "unknown")
    with open(log_path, "a", encoding="utf-8") as log:
        process = subprocess.Popen(argv, creationflags=flags, stdout=log, stderr=log, **kwargs)
    return _started({"pid": process.pid, "path": IN_JOB,
                     "warning": f"could not leave this process's job (no breakaway, WMI failed: {why}); the "
                                "process ends when that job does (a closed terminal, an agent's sandbox)"},
                    ready, lambda: process.poll())


def lingering(env: dict | None = None) -> bool | None:
    """Whether the user's systemd manager runs with no session at all (`loginctl show-user USER -p Linger`);
    None when loginctl cannot say."""
    env = dict(os.environ if env is None else env)
    loginctl = shutil.which("loginctl", path=env.get("PATH"))
    user = env.get("USER") or env.get("LOGNAME")
    if not user:
        try:
            user = getpass.getuser()
        except Exception:  # noqa: BLE001 (no name: unknown)
            user = None
    if not loginctl or not user:
        return None
    try:
        result = subprocess.run([loginctl, "show-user", user, "-p", "Linger"], capture_output=True, text=True,
                                timeout=LOGINCTL_TIMEOUT, stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip().rpartition("=")[2] if result.returncode == 0 else ""
    return {"yes": True, "no": False}.get(value)


# A unit in one of these ActiveStates still runs (or is about to); inactive, failed or not loaded has ended.
UNIT_UP = ("active", "activating", "reloading", "deactivating")


def unit_state(unit: str | None, env: dict | None = None) -> dict | None:
    """A systemd user unit's ActiveState, Result and ExecMainStatus (`systemctl --user show`), None when
    systemctl cannot say. A unit the manager does not know (one --collect unloaded once it ended) reads as
    `inactive`, as systemctl shows it."""
    env = dict(os.environ if env is None else env)
    systemctl = shutil.which("systemctl", path=env.get("PATH")) if unit else None
    if not systemctl:
        return None
    try:
        result = subprocess.run([systemctl, "--user", "show", "-p", "ActiveState,Result,ExecMainStatus,LoadState",
                                 "--", unit], capture_output=True, text=True, timeout=LOGINCTL_TIMEOUT,
                                stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    fields = dict(line.partition("=")[::2] for line in result.stdout.splitlines() if "=" in line)
    if result.returncode != 0 or not fields.get("ActiveState"):
        return None
    if fields.get("LoadState") == "not-found":
        fields["ActiveState"] = "inactive"
    if fields.get("ExecMainStatus") in ("", "0"):
        fields.pop("ExecMainStatus", None)  # 0 is also what a unit that never ran shows: no code to report
    return fields


def stop_unit(unit: str, env: dict | None = None) -> bool:
    """`systemctl --user stop --no-block UNIT` (the stop job queued, not waited for: the caller watches the
    unit itself): whether it answered success."""
    env = dict(os.environ if env is None else env)
    systemctl = shutil.which("systemctl", path=env.get("PATH"))
    if not systemctl:
        return False
    try:
        return subprocess.run([systemctl, "--user", "stop", "--no-block", "--", unit], capture_output=True,
                              timeout=LOGINCTL_TIMEOUT, stdin=subprocess.DEVNULL, env=env).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _spawn_posix(argv: list[str], log_path: Path, kwargs: dict, *, unit: str | None = None, ready=None) -> dict:
    """POSIX: a transient systemd user service when lingering is on and `unit` is named, else a new session
    (see the module docstring). Both leave the caller's process group and terminal."""
    env = kwargs.get("env") or {}
    systemd_run = shutil.which("systemd-run", path=env.get("PATH")) if unit else None
    with open(log_path, "a", encoding="utf-8") as log:
        if systemd_run and lingering(env):
            command = [systemd_run, "--user", "--quiet", "--collect", f"--unit={unit}",
                       f"--property=StandardOutput=append:{log_path}", f"--property=StandardError=append:{log_path}",
                       f"--working-directory={kwargs['cwd']}", *(f"--setenv={key}" for key in sorted(env)),
                       "--", *argv]
            timed_out = False
            try:
                code = subprocess.run(command, stdout=log, stderr=log, timeout=READY_SECONDS, **kwargs).returncode
            except subprocess.TimeoutExpired:
                code, timed_out = 0, True  # it may have started the service: `ready` decides, nothing starts twice
            except OSError as error:
                code = type(error).__name__
            if code == 0:
                # A systemd-run that timed out may not have loaded the unit yet: only one seen up can end.
                seen = {"up": not timed_out}

                def exited():
                    state = unit_state(unit, env)
                    if state is None:
                        return None
                    if state["ActiveState"] in UNIT_UP:
                        seen["up"] = True
                        return None
                    if not seen["up"]:
                        return None
                    return state.get("ExecMainStatus") or f"unit {state['ActiveState']}"

                return _started({"pid": None, "path": SYSTEMD_SERVICE, "unit": unit}, ready, exited)
            log.write(f"systemd-run --user failed (exit {code}); starting in a new session instead\n")
            log.flush()
        process = subprocess.Popen(argv, start_new_session=True, stdout=log, stderr=log, **kwargs)
    return _started({"pid": process.pid, "path": DETACHED}, ready, lambda: process.poll())


def _started(answer: dict, ready, exited) -> dict:
    """`answer` once `ready()` (the process said it started); with `failed` when the process exited first, or
    with `starting` (a warning) when it is still silent after READY_SECONDS. `exited()`: the process's exit
    code once it ended (None while it runs, or when it cannot be told)."""
    if ready is None:
        return answer
    deadline = time.monotonic() + READY_SECONDS
    while True:
        try:
            if ready():
                return answer
        except Exception:  # noqa: BLE001 (a record being written: asked again)
            pass
        code = exited()
        if code is not None:
            return {**answer, "failed": f"it exited (code {code}) before it said it started"}
        if time.monotonic() >= deadline:
            return {**answer, "starting": f"it did not say it started within {READY_SECONDS:g}s: still starting"}
        time.sleep(0.1)


def write_handoff(directory: Path, payload: dict) -> Path:
    """A new handoff file in `directory`, sealed for this user (its name is part of the seal)."""
    from .fsutil import atomic_write, ensure_private_dir
    from .secrets import seal

    ensure_private_dir(Path(directory))
    path = Path(directory) / f"{uuid.uuid4().hex}{HANDOFF_SUFFIX}"
    atomic_write(path, seal(json.dumps(payload).encode("utf-8"), path.name), private=True)
    return path


def read_handoff(path: Path) -> dict:
    from .secrets import unseal

    path = Path(path)
    return json.loads(unseal(path.read_bytes(), path.name).decode("utf-8"))


def sweep_handoffs(*directories: Path, max_age: float = HANDOFF_MAX_AGE) -> int:
    """Remove handoff files older than `max_age` seconds (their bootstrap never ran), and the plaintext
    `.spawn-*.json` handoffs that earlier versions left beside a log. Returns how many."""
    removed = 0
    now = time.time()
    for directory in directories:
        directory = Path(directory)
        if not directory.is_dir():
            continue
        for path in [*directory.glob(f"*{HANDOFF_SUFFIX}"), *directory.glob(".spawn-*.json")]:
            try:
                if now - path.stat().st_mtime > max_age:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def _wmi_spawn(argv: list[str], *, log_path: Path, env: dict, cwd: str, handoff_dir: Path) -> int:
    """Create the bootstrap through WMI; returns its pid. The handoff file is sealed and short-lived."""
    sweep_handoffs(handoff_dir)
    handoff = write_handoff(handoff_dir, {"argv": list(argv), "env": allowed_env(env), "log": str(log_path),
                                          "cwd": cwd})
    # -P: the bootstrap runs in `cwd`, and -m alone would import a module planted there first.
    command = subprocess.list2cmdline([background_python(), "-P", "-m", "gcprofile.spawn", str(handoff),
                                       str(log_path)])
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / \
        "powershell.exe"
    try:
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                 "-Command", _WMI_SCRIPT],
                                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW, cwd=cwd,
                                env={**allowed_env(), "GC_PROFILE_SPAWN_COMMAND": command,
                                     "GC_PROFILE_SPAWN_CWD": cwd})
        code, _, pid = result.stdout.strip().partition(" ")
        if result.returncode != 0 or code != "0" or not pid.isdigit():
            raise OSError(f"Win32_Process.Create answered {result.stdout.strip() or result.returncode}: "
                          f"{result.stderr.strip()[-300:]}")
        return int(pid)
    except BaseException:
        handoff.unlink(missing_ok=True)
        raise


_LIMIT_FLAGS = {0x2000: "KILL_ON_JOB_CLOSE", 0x800: "BREAKAWAY_OK", 0x1000: "SILENT_BREAKAWAY_OK",
                0x400: "DIE_ON_UNHANDLED_EXCEPTION", 0x8: "ACTIVE_PROCESS", 0x100: "PROCESS_MEMORY",
                0x200: "JOB_MEMORY", 0x2: "JOB_TIME", 0x1: "WORKINGSET", 0x4: "PROCESS_TIME"}


def job_report() -> str:
    """This process's job membership and its job's limit flags, for the log (Windows; elsewhere "n/a")."""
    if os.name != "nt":
        return "job: n/a"
    import ctypes
    from ctypes import wintypes

    inside = in_job()
    if not inside:
        return f"in a job: {inside}"

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                 ctypes.POINTER(wintypes.DWORD))
    info = Basic()
    # No handle: the job this process is in (the innermost one, when nested). 2: JobObjectBasicLimitInformation.
    if not kernel.QueryInformationJobObject(None, 2, ctypes.byref(info), ctypes.sizeof(info), None):
        return f"in a job: True (limits unreadable: error {ctypes.get_last_error()})"
    names = [name for bit, name in _LIMIT_FLAGS.items() if info.LimitFlags & bit] or ["none"]
    return f"in a job: True, limits {info.LimitFlags:#x} ({', '.join(names)})"


def _bootstrap(path: str, log: str | None = None) -> int:
    """`python -P -m gcprofile.spawn FILE LOG`: start the handed-off command (outside the caller's job, as
    this process is) with the caller's (allowlisted) environment and log, then wait for it. Its own failure
    (an unreadable handoff, a command that cannot start) is written to LOG: it has no console to say it on."""
    try:
        handoff = Path(path)
        try:
            data = read_handoff(handoff)
        finally:
            handoff.unlink(missing_ok=True)
        log = data.get("log") or log
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        from .fsutil import iso

        with open(log, "a", encoding="utf-8") as stream:
            try:
                report = job_report()
            except Exception as error:  # noqa: BLE001 (a report, never a reason not to start)
                report = f"job: unknown ({type(error).__name__})"
            stream.write(f"{iso()} spawn bootstrap: pid {os.getpid()}, {report}\n")
            stream.flush()
            process = subprocess.Popen(data["argv"], env=data["env"], cwd=data.get("cwd"), stdin=subprocess.DEVNULL,
                                       stdout=stream, stderr=stream, close_fds=True, creationflags=flags)
        return process.wait()
    except BaseException as error:  # noqa: BLE001 (said in the log, whatever it is)
        if log:
            import traceback

            from .errors import redact
            from .fsutil import iso

            try:
                with open(log, "a", encoding="utf-8") as stream:
                    stream.write(f"{iso()} spawn bootstrap failed: {type(error).__name__}: {redact(str(error))}\n"
                                 + redact("".join(traceback.format_exception(error))))
            except OSError:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(_bootstrap(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
