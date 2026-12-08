"""A detached supervisor per runtime that keeps Colab from reclaiming it idle.

Two signals, either or both (`--mode`):
  exec - (the default) a no-op kernel execution, kept out of the kernel's
         history. Measured: Colab reclaims a runtime about 3 h after its
         kernel last ran something, and SSH traffic or pings do not count.
         A kernel busy with the user's own cell counts as alive.
  ping - GET /tun/m/<endpoint>/keep-alive/ (what the Colab web UI sends);
         measured: answered 200 every time, yet it alone did not delay
         reclaiming. Tunnel backend only: the public API has no such route,
         so there `both` runs on exec alone from the first cycle and `ping`
         is refused.

The supervisor stops by itself when the runtime is gone, after repeated
failures, or after --max-hours; `stop` asks it to exit through a stop file
and only force-terminates a process whose start time still matches the one
recorded, so a reused PID is never killed. Every start and stop is in the
ledger. State lives in <profile>/keepalive/<name>.json, its log beside it.

Nothing restarts a supervisor that dies with its machine session: a reboot,
a logoff (Windows), sleep or hibernation, `wsl --shutdown` or WSL's idle
shutdown, a closed SSH login without lingering (Linux). `ps` marks such a
runtime `keepaliveDead`, `doctor` warns, and `keepalive resume` restarts
every dead supervisor whose runtime still has a local session. A supervisor
that gave up after MAX_FAILURES bad cycles (an outage, an expired grant) is
treated the same way: `ps` marks it `keepaliveStopped`, `doctor` warns, and
`resume` restarts it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .config import Profile, profile_dir
from .errors import GcError
from .fsutil import iso, read_json, write_json

MAX_FAILURES = 4
# Minutes between cycles at most. Colab reclaims a runtime about 180 min after its kernel last ran
# something: an interval must stay well below that, so one failed cycle can still be made up.
MAX_INTERVAL = 120.0
STOP_POLL = 2.0
STOP_WAIT = 15.0
# Stop reasons that leave a runtime that is still up without the keep-alive it was given.
FAILED_STOPS = ("too_many_failures",)


def _dir(profile: Profile) -> Path:
    path = profile_dir(profile.name) / "keepalive"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_path(profile: Profile, name: str) -> Path:
    return _dir(profile) / f"{name}.json"


def _stop_path(profile: Profile, name: str) -> Path:
    return _dir(profile) / f"{name}.stop"


def _log_path(profile: Profile, name: str) -> Path:
    return _dir(profile) / f"{name}.log"


# ---- process identity (pid + start time, so a reused pid never matches) --------------------

def process_started(pid: int | None) -> str | None:
    """An opaque start-time token for a live pid, or None if it is not running."""
    if not pid:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = kernel.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                return "unknown"
            created = times[0]
            return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, PermissionError, OSError):
        return None
    try:
        # Field 22 of /proc/PID/stat is the start time in clock ticks since boot.
        stat = Path(f"/proc/{int(pid)}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        pass
    try:  # macOS/BSD: no /proc, ask ps for the start time
        started = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True,
                                 timeout=5).stdout.strip()
        return started or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _is_ours(state: dict) -> bool:
    started = process_started(state.get("pid"))
    if started is None:
        return False
    recorded = state.get("pidStarted")
    return recorded in (None, "unknown") or started in ("unknown", recorded)


def _terminate(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = kernel.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if not handle:
            return False
        try:
            return bool(kernel.TerminateProcess(handle, 1))
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except OSError:
        return False


def background_python() -> str:
    """The interpreter for windowless background work: pythonw.exe on Windows."""
    if os.name == "nt":
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def console_attached() -> bool | None:
    if os.name != "nt":
        return None
    import ctypes

    return bool(ctypes.windll.kernel32.GetConsoleWindow())


# ---- status / start / stop ----------------------------------------------------------------

def status(profile: Profile, name: str | None) -> dict:
    if not name:
        return {"state": "none"}
    data = read_json(_state_path(profile, name), default=None)
    if not isinstance(data, dict):
        return {"name": name, "state": "none"}
    if data.get("state") == "running" and not _is_ours(data):
        data["state"] = "dead"
    return {"name": name, **data}


def all_status(profile: Profile) -> list[dict]:
    return [status(profile, p.stem) for p in sorted(_dir(profile).glob("*.json"))]


def gave_up(current: dict | None) -> bool:
    """The supervisor stopped by itself after repeated failures (not asked to, not at --max-hours)."""
    return bool(current) and current.get("state") == "stopped" and current.get("stopReason") in FAILED_STOPS


def ping_only(current: dict | None) -> bool:
    """A running supervisor that only pings: measured not to keep Colab from reclaiming the runtime."""
    running = bool(current) and current.get("state") == "running"
    return running and (current.get("effectiveMode") or current.get("mode")) == "ping"


def start(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float) -> dict:
    from . import ledger

    current = status(profile, name)
    if current.get("state") == "running":
        return {**current, "changed": False}
    if not 1 <= interval_minutes <= MAX_INTERVAL or not 0 < max_hours <= 168:
        raise GcError("bad_keepalive", f"Keep-alive needs 1-{MAX_INTERVAL:g} minute intervals and at most 168 hours.",
                      exit_code=2)
    from .colab import configured_backend

    if mode == "ping" and configured_backend(profile) == "public":
        raise GcError("bad_keepalive", "The public backend has no keep-alive route; use --mode exec or both.",
                      exit_code=2)
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    argv = [background_python(), "-m", "gcprofile", "-p", profile.name, "-q", "keepalive", "run", name,
            "--interval", str(interval_minutes), "--mode", mode, "--max-hours", str(max_hours)]
    env = dict(os.environ)
    with open(_log_path(profile, name), "a", encoding="utf-8") as log:
        kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "close_fds": True, "env": env}
        if os.name == "nt":
            # No window, ever: pythonw.exe has no console, and CREATE_NO_WINDOW
            # covers a console interpreter too - including the one a venv's
            # launcher (uv's python.exe trampoline) starts as its child, which
            # under DETACHED_PROCESS would get a brand-new visible console.
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                # Break away from the caller's job so closing the terminal (or
                # an agent's sandbox job) does not take the supervisor with it.
                process = subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs)
            except OSError:
                process = subprocess.Popen(argv, creationflags=flags, **kwargs)
        else:
            process = subprocess.Popen(argv, start_new_session=True, **kwargs)
    state = {"state": "running", "pid": process.pid, "pidStarted": process_started(process.pid),
             "startedAt": iso(), "intervalMinutes": interval_minutes, "mode": mode, "maxHours": max_hours,
             "pings": 0, "failures": 0}
    write_json(_state_path(profile, name), state)
    ledger.record("keepalive.start", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                  keepalivePid=process.pid, intervalMinutes=interval_minutes, mode=mode)
    return {"name": name, **state, "changed": True}


def stop(profile: Profile, name: str, *, reason: str | None = None) -> dict:
    """Ask the supervisor to exit; terminate it only if it is provably ours and stuck.

    `reason` is what the ledger records when the stop is recorded here (the
    supervisor was dead or had to be terminated), e.g. "runtime released".
    """
    from . import ledger

    current = status(profile, name)
    if current.get("state") not in ("running", "dead"):
        return {"name": name, "state": current.get("state", "none"), "changed": False}
    terminated = False
    if current["state"] == "running":
        _stop_path(profile, name).write_text(iso(), encoding="utf-8")
        deadline = time.monotonic() + STOP_WAIT
        while time.monotonic() < deadline and _is_ours(current):
            time.sleep(0.25)
        if _is_ours(current):
            terminated = _terminate(current["pid"])
    final = read_json(_state_path(profile, name), default={}) or {}
    if final.get("state") != "stopped":
        # The supervisor was dead or had to be terminated: record the stop here.
        final.update(state="stopped", stoppedAt=iso(), stopReason="terminated" if terminated else "dead")
        write_json(_state_path(profile, name), final)
        ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                      reason=reason or final["stopReason"])
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    return {"name": name, "state": "stopped", "terminated": terminated, "changed": True}


def resume(profile: Profile, *, out=None) -> list[dict]:
    """Restart supervisors that died, or gave up after failures, while their runtime still has a local session."""
    from .runtimes import _local_sessions

    sessions = _local_sessions(profile)
    resumed = []
    for current in all_status(profile):
        name = current.get("name")
        if not (current.get("state") == "dead" or gave_up(current)) or name not in sessions:
            continue
        # An interval from before MAX_INTERVAL existed would be refused: it never kept the runtime anyway.
        status_ = start(profile, name, interval_minutes=min(float(current.get("intervalMinutes") or 20), MAX_INTERVAL),
                        mode=current.get("mode") or "both", max_hours=float(current.get("maxHours") or 24))
        resumed.append(status_)
    return resumed


# ---- the supervisor --------------------------------------------------------------------------

def run(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float) -> int:
    """The supervisor loop (runs detached; output goes to the .log file)."""
    from . import kernel, ledger
    from .colab import api_for
    from .runtimes import _local_sessions, forget_gone

    path = _state_path(profile, name)
    deadline = time.monotonic() + max_hours * 3600
    failures = pings = ping_failures = 0
    effective_mode = mode
    reason = "max_hours"
    signalled = {"flag": False}

    def log(message: str) -> None:
        print(f"{iso()} {message}", flush=True)

    def update(**fields) -> None:
        # Re-read each time: `start` writes the pid record right after spawning us.
        current = read_json(path, default={}) or {}
        current.update(fields)
        write_json(path, current)

    def stop_requested() -> bool:
        return signalled["flag"] or _stop_path(profile, name).exists()

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, lambda *_: signalled.__setitem__("flag", True))
    # A venv launcher may sit between `start` and this process: record the
    # pid that actually runs the loop, so status and stop act on it.
    launcher = (read_json(path, default={}) or {}).get("pid")
    update(pid=os.getpid(), pidStarted=process_started(os.getpid()),
           launcherPid=launcher if launcher != os.getpid() else None)
    log(f"keep-alive for {profile.name}/{name}: every {interval_minutes:g} min, mode={mode}, pid {os.getpid()}, "
        f"console window: {console_attached()}")
    while True:
        if time.monotonic() >= deadline:
            reason = "max_hours"
            break
        if stop_requested():
            reason = "requested"
            break
        session = _local_sessions(profile).get(name)
        if session is None:
            reason = "session_removed"
            break
        ok = False
        notes = []
        fields: dict = {}
        try:
            with api_for(profile) as api:
                if api.refresh_proxy(session.endpoint, url=session.url) is None:
                    gone = api.confirm_gone(endpoint=session.endpoint, url=session.url, token=session.token,
                                            expires=session.token_expires_at)
                    if gone:
                        # This supervisor owns the runtime's end (ps leaves it alone): record it and drop the
                        # session, so `down NAME` reports it as already gone.
                        reason = "runtime_gone"
                        forget_gone(profile, name, session.endpoint, note="seen by keep-alive")
                        break
                    notes.append("listing lacks the runtime but it still answers" if gone is False
                                 else "listing lacks the runtime and the meter is unavailable")
                if effective_mode in ("ping", "both"):
                    verdict = api.keep_alive(session.endpoint)
                    notes.append(f"ping {verdict}")
                    fields["pingStatus"] = verdict
                    if verdict == "unsupported":
                        # No keep-alive route on this backend: kernel activity is the only signal.
                        if effective_mode == "ping":
                            reason = "ping_unsupported"
                            break
                        effective_mode = "exec"
                        fields["degraded"] = f"no keep-alive route on the {api.backend} backend; exec only"
                        ledger.record("keepalive.degraded", profile=profile.name, name=name,
                                      key=f"{profile.name}/{name}", note=fields["degraded"])
                    elif verdict == "ok":
                        fields["lastPingOkAt"] = iso()
                        ping_failures = 0
                        ok = True
                    elif verdict != "unknown":
                        ping_failures += 1
                    if ping_failures >= MAX_FAILURES and effective_mode == "both":
                        # The route moved or vanished: keep going on kernel activity alone.
                        effective_mode = "exec"
                        fields["degraded"] = f"ping route failing ({verdict}); exec only"
                        ledger.record("keepalive.degraded", profile=profile.name, name=name,
                                      key=f"{profile.name}/{name}", note=fields["degraded"])
            if effective_mode in ("exec", "both"):
                try:
                    result = kernel.execute(profile, name, "pass", timeout=120, prelude=False, history=False)
                    notes.append(f"exec exit {result.exit_code}")
                    if result.exit_code == 0:
                        fields["lastExecOkAt"] = iso()
                        ok = True
                except GcError as error:
                    if error.reason in ("kernel_busy", "exec_idle_timeout"):
                        notes.append("exec queued behind a running cell (kernel busy: alive)")
                        fields["lastExecOkAt"] = iso()
                        kernel.note_activity(profile, session.endpoint)  # a running cell is kernel activity
                        ok = True
                    else:
                        raise
        except GcError as error:
            notes.append(f"error {error.reason}: {error.message}")
        except Exception as error:  # the supervisor must outlive one bad cycle
            notes.append(f"error {type(error).__name__}: {error}")
        pings += 1
        failures = 0 if ok else failures + 1
        log("; ".join(notes) or "no signal sent")
        update(pings=pings, failures=failures, effectiveMode=effective_mode, **fields,
               **({"lastOkAt": iso()} if ok else {"lastErrorAt": iso()}))
        if failures >= MAX_FAILURES:
            reason = "too_many_failures"
            break
        wake = time.monotonic() + interval_minutes * 60
        while time.monotonic() < min(wake, deadline) and not stop_requested():
            time.sleep(STOP_POLL)
    log(f"stopping: {reason}")
    update(state="stopped", stoppedAt=iso(), stopReason=reason)
    ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}", reason=reason)
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    return 0
