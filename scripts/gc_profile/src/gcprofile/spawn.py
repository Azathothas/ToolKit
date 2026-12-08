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
process group and terminal, and under systemd-logind's default
(KillUserProcesses=no) it outlives an SSH logout. A transient scope of the
user's own manager (`systemd-run --user --scope`, path SYSTEMD_SCOPE) lives
inside user@UID.service instead, which logind stops about 10 s after the
user's last session ends unless lingering is on: there it would die at a
logout that a new session survives. So the scope is used only when it is the
better home: lingering is on (`loginctl show-user $USER -p Linger`: yes, the
user manager runs with no session at all), or logind kills a session's
processes at logout anyway (KillUserProcesses=yes: from `loginctl
show-session -p KillUserProcesses`, the manager's own property, else from
logind.conf and its drop-ins). Otherwise, and without systemd-run, a new
session. Before the scope is used, a probe (`systemd-run --user --scope --
python -c ''`) must succeed within SCOPE_PROBE seconds (no user bus or
manager fails it, late or early); then the process itself is started in a
scope, and with `ready` (keepalive: the supervisor recorded itself) its
success is that, within SCOPE_READY seconds: a process that exits before it
is reported (`warning`), never started a second time.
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
SYSTEMD_SCOPE = "systemd_scope"  # POSIX: a transient scope of the user's systemd manager (survives a logout)
# How long the probe `systemd-run --user --scope` may take (seconds; its own D-Bus timeout is 25 s).
SCOPE_PROBE = 30.0
# How long a scope start waits for `ready` (the supervisor recorded itself), in seconds.
SCOPE_READY = 30.0
# How long one `loginctl` question may take (seconds).
LOGINCTL_TIMEOUT = 5.0
# logind's configuration, in the order it reads it (a later KillUserProcesses= wins).
LOGIND_CONF = ("/etc/systemd/logind.conf",)
LOGIND_CONF_DIRS = ("/usr/lib/systemd/logind.conf.d", "/usr/local/lib/systemd/logind.conf.d",
                    "/etc/systemd/logind.conf.d", "/run/systemd/logind.conf.d")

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
    # the user's systemd manager, for `systemd-run --user` (POSIX)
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
                   handoff_dir: Path | None = None, ready=None) -> dict:
    """Start `argv` with stdin closed and stdout/stderr appended to `log_path`, detached from this process.

    Returns {"pid": ..., "path": DETACHED | BREAKAWAY | WMI | IN_JOB} and, for IN_JOB, `warning`. The pid
    of a WMI start is the bootstrap's (it waits for the command): a supervisor records its own pid itself.
    DETACHED: this process is in no job; BREAKAWAY: it is, and the child left every one of them.
    `env` (default: this process's) is reduced to allowed_env() on every path. `cwd` (default: the log's
    directory) is where the process runs. `handoff_dir` (default: `spawn` beside the log) holds the WMI
    path's handoff file. `ready` (POSIX, a systemd scope): a callable that says the process has started
    (keepalive: the supervisor recorded itself), waited for within SCOPE_READY.
    """
    env = allowed_env(env)
    cwd = cwd or str(Path(log_path).parent)
    kwargs: dict = {"stdin": subprocess.DEVNULL, "close_fds": True, "env": env, "cwd": cwd}
    if os.name != "nt":
        return _spawn_posix(argv, log_path, kwargs, ready=ready)
    # No window, ever: pythonw.exe has no console, and CREATE_NO_WINDOW covers a console interpreter too -
    # including the one a venv's launcher (uv's python.exe trampoline) starts as its child, which under
    # DETACHED_PROCESS would get a brand-new visible console.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    if in_job() is False:
        with open(log_path, "a", encoding="utf-8") as log:
            process = subprocess.Popen(argv, creationflags=flags, stdout=log, stderr=log, **kwargs)
        return {"pid": process.pid, "path": DETACHED}
    with open(log_path, "a", encoding="utf-8") as log:
        try:
            process = subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB | _SUSPENDED,
                                       stdout=log, stderr=log, **kwargs)
        except OSError:
            process = None  # a job refuses breakaway (ERROR_ACCESS_DENIED)
    if process is not None:
        if _in_any_job(process) is False:
            _resume(process)
            return {"pid": process.pid, "path": BREAKAWAY}
        process.kill()  # still in one of this process's jobs (a silent, partial breakaway): it never ran
        process.wait()
    try:
        return {"pid": _wmi_spawn(argv, log_path=log_path, env=env, cwd=cwd,
                                  handoff_dir=handoff_dir or Path(log_path).parent / "spawn"), "path": WMI}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        why = f"{type(error).__name__}: {error}"
    with open(log_path, "a", encoding="utf-8") as log:
        process = subprocess.Popen(argv, creationflags=flags, stdout=log, stderr=log, **kwargs)
    return {"pid": process.pid, "path": IN_JOB,
            "warning": f"could not leave this process's job (no breakaway, WMI failed: {why}); the process "
                       "ends when that job does (a closed terminal, an agent's sandbox)"}


def _ask(argv: list[str], env: dict) -> str | None:
    """A short command's stdout, or None when it cannot run, fails or takes over LOGINCTL_TIMEOUT."""
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=LOGINCTL_TIMEOUT,
                                stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _property(text: str | None, name: str) -> bool | None:
    """`NAME=yes|no` in loginctl's show-* output (also as a bare --value line), as a bool."""
    for line in (text or "").splitlines():
        key, sep, value = line.strip().partition("=")
        value = value if sep else key
        if (key == name or not sep) and value.strip() in ("yes", "no"):
            return value.strip() == "yes"
    return None


def _logind_conf_kills() -> bool:
    """KillUserProcesses= from logind.conf and its drop-ins (the last one read wins); logind's default: no."""
    files = [Path(path) for path in LOGIND_CONF]
    for directory in LOGIND_CONF_DIRS:
        try:
            files += sorted(Path(directory).glob("*.conf"))
        except OSError:
            continue
    kills = False
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() == "KillUserProcesses":
                kills = value.strip().lower() in ("yes", "true", "on", "1")
    return kills


def logind_state(env: dict | None = None) -> dict:
    """{"loginctl": path or None, "linger": bool or None (unknown), "killUserProcesses": bool}: what decides
    whether a process outlives the user's logout (see the module docstring)."""
    env = dict(os.environ if env is None else env)
    loginctl = shutil.which("loginctl", path=env.get("PATH"))
    linger = kills = None
    if loginctl:
        user = env.get("USER") or env.get("LOGNAME")
        if not user:
            try:
                user = getpass.getuser()
            except Exception:  # noqa: BLE001 (no name: linger unknown)
                user = None
        if user:
            linger = _property(_ask([loginctl, "show-user", user, "-p", "Linger"], env), "Linger")
        # No session named: the properties of logind itself.
        kills = _property(_ask([loginctl, "show-session", "-p", "KillUserProcesses"], env), "KillUserProcesses")
    if kills is None:
        kills = _logind_conf_kills()
    return {"loginctl": loginctl, "linger": linger, "killUserProcesses": kills}


def _scope_wanted(env: dict) -> tuple[bool, str]:
    """Whether a systemd scope is a better home than a new session here, and why."""
    state = logind_state(env)
    if state["linger"]:
        return True, "lingering is on"
    if state["killUserProcesses"]:
        return True, "logind kills a session's processes at logout (KillUserProcesses=yes)"
    return False, ("lingering is off" if state["linger"] is False else "lingering unknown") + \
        " and KillUserProcesses=no: a new session outlives a logout, a scope would not"


def _scope_works(systemd_run: str, kwargs: dict, log) -> bool:
    """`systemd-run --user --scope` runs a trivial command here (a user bus and manager answer)."""
    probe = [systemd_run, "--user", "--scope", "--quiet", "--", sys.executable, "-I", "-c", ""]
    try:
        code = subprocess.run(probe, stdout=log, stderr=log, timeout=SCOPE_PROBE, **kwargs).returncode
    except subprocess.TimeoutExpired:
        code = "timeout"
    except OSError as error:
        code = type(error).__name__
    if code == 0:
        return True
    log.write(f"systemd-run --user --scope failed (exit {code}); starting in a new session instead\n")
    log.flush()
    return False


def _spawn_posix(argv: list[str], log_path: Path, kwargs: dict, systemd_run: str | None = None,
                 ready=None) -> dict:
    """POSIX: in a transient scope of the user's systemd manager when that outlives a logout better than a
    new session (lingering, or KillUserProcesses=yes) and works here, else in a new session. Both leave the
    caller's process group and terminal."""
    env = kwargs.get("env") or {}
    systemd_run = systemd_run or shutil.which("systemd-run", path=env.get("PATH"))
    with open(log_path, "a", encoding="utf-8") as log:
        if systemd_run:
            wanted, why = _scope_wanted(env)
            if not wanted:
                log.write(f"not in a systemd scope ({why}); starting in a new session\n")
                log.flush()
            elif _scope_works(systemd_run, kwargs, log):
                process = subprocess.Popen([systemd_run, "--user", "--scope", "--quiet", "--", *argv],
                                           start_new_session=True, stdout=log, stderr=log, **kwargs)
                answer = {"pid": process.pid, "path": SYSTEMD_SCOPE}
                if ready is not None:
                    problem = _await_ready(process, ready)
                    if problem:
                        log.write(f"{problem}\n")
                        log.flush()
                        answer["warning"] = problem
                return answer
        process = subprocess.Popen(argv, start_new_session=True, stdout=log, stderr=log, **kwargs)
    return {"pid": process.pid, "path": DETACHED}


def _await_ready(process, ready) -> str | None:
    """Wait until `ready()` (the process said it started), it exits, or SCOPE_READY passes; None when ready
    (or it ran and finished cleanly), else what happened. A process that ended is never started again: the
    scope worked (the probe said so), so its own exit is its answer."""
    deadline = time.monotonic() + SCOPE_READY
    while True:
        try:
            if ready():
                return None
        except Exception:  # noqa: BLE001 (a record being written: asked again)
            pass
        code = process.poll()
        if code is not None:
            if code == 0:
                return None
            return f"the process in the systemd scope exited (code {code}) before it said it started"
        if time.monotonic() >= deadline:
            return f"the process in the systemd scope did not say it started within {SCOPE_READY:g}s; it still runs"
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
