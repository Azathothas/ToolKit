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
Whenever exec is part of the mode, only kernel activity makes a cycle good: a
cycle whose ping succeeded but whose exec failed is a failed cycle (retried,
counted towards giving up). The ping's own health is tracked apart.

A supervisor watches one runtime: the endpoint NAME's session had when it
started. It stops by itself when that runtime is gone, when NAME's session
is removed or now names another runtime, after repeated failures, or after
--max-hours; `stop` asks it to exit through a stop file (which carries the
reason its own keepalive.stop records) and only force-terminates a process
whose start time still matches the one recorded, so a reused PID is never
killed. Every start and stop is in the ledger. State lives in <profile>/keepalive/<name>.json, its log beside it.

Nothing restarts a supervisor that dies with its machine session: a reboot,
a logoff (Windows), sleep or hibernation, `wsl --shutdown` or WSL's idle
shutdown, a closed SSH login without lingering (Linux). `ps` marks such a
runtime `keepaliveDead`, `doctor` warns, and `keepalive resume` restarts
every dead supervisor whose runtime still has a local session. A supervisor
that gave up after MAX_FAILURES bad cycles in a row (an outage, an expired
grant) is treated the same way: `ps` marks it `keepaliveStopped`, `doctor`
warns, and `resume` restarts it.

Timing: Colab reclaims a runtime 176-186 min (measured) after its kernel last
ran something. Cycles start every interval (at most MAX_INTERVAL); a failed
one is retried after RETRY_MINUTES, so one failed cycle leaves at most
MAX_INTERVAL + RETRY_MINUTES (90 min) between kernel executions, and even
MAX_FAILURES - 1 failed cycles in a row stay under 140 min.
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

MAX_FAILURES = 6
# Minutes between cycles at most, and before retrying a failed one (see the module docstring).
MAX_INTERVAL = 80.0
RETRY_MINUTES = 10.0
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


def same_process(pid: int | None, recorded: str | None) -> bool:
    """`pid` still runs the process whose start time was recorded (none recorded: the pid alone decides)."""
    started = process_started(pid)
    if started is None:
        return False
    return recorded in (None, "unknown") or started in ("unknown", recorded)


def _is_ours(state: dict) -> bool:
    return same_process(state.get("pid"), state.get("pidStarted"))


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


def ineffective(current: dict | None) -> str | None:
    """Why a running supervisor does not keep its runtime from being reclaimed, or None.

    "ping": it only pings, measured not to count. "interval": its interval is
    above MAX_INTERVAL (started before the cap), too long to make up a failed
    cycle. A measurement's supervisor does what the experiment asked: never.
    """
    if not current or current.get("state") != "running" or current.get("experiment"):
        return None
    if (current.get("effectiveMode") or current.get("mode")) == "ping":
        return "ping"
    if float(current.get("intervalMinutes") or 0) > MAX_INTERVAL:
        return "interval"
    return None


def watches(current: dict, sessions: dict) -> bool:
    """The supervisor is (or was) the one for NAME's current session, not for an earlier runtime of that name.

    One from before supervisors recorded their endpoint watches whatever NAME's session is.
    """
    session = sessions.get(current.get("name"))
    return session is not None and current.get("endpoint") in (None, session.endpoint)


def start(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float,
          experiment: str | None = None) -> dict:
    """Start NAME's supervisor for the runtime NAME's session names now.

    `experiment`: the measurement run that owns it (its mode and interval are the experiment's: never flagged).
    """
    from . import ledger
    from .runtimes import _local_sessions

    session = _local_sessions(profile).get(name)
    endpoint = session.endpoint if session else None
    current = status(profile, name)
    stale = current.get("state") == "running" and endpoint and current.get("endpoint") not in (None, endpoint)
    if current.get("state") == "running" and not stale:
        return {**current, "changed": False}
    if not 1 <= interval_minutes <= MAX_INTERVAL or not 0 < max_hours <= 168:
        raise GcError("bad_keepalive", f"Keep-alive needs 1-{MAX_INTERVAL:g} minute intervals and at most 168 hours.",
                      exit_code=2)
    from .colab import configured_backend

    if mode == "ping" and configured_backend(profile) == "public":
        raise GcError("bad_keepalive", "The public backend has no keep-alive route; use --mode exec or both.",
                      exit_code=2)
    if stale:
        # Left from an earlier runtime of this name: it would hold this one for its own --max-hours.
        stop(profile, name, reason="session replaced")
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    argv = [background_python(), "-m", "gcprofile", "-p", profile.name, "-q", "keepalive", "run", name,
            "--interval", str(interval_minutes), "--mode", mode, "--max-hours", str(max_hours)]
    if endpoint:
        argv += ["--endpoint", endpoint]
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
             "startedAt": iso(), "endpoint": endpoint, "intervalMinutes": interval_minutes, "mode": mode,
             "maxHours": max_hours, "pings": 0, "failures": 0, "experiment": experiment}
    state = {k: v for k, v in state.items() if v is not None}
    write_json(_state_path(profile, name), state)
    ledger.record("keepalive.start", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                  keepalivePid=process.pid, endpoint=endpoint, intervalMinutes=interval_minutes, mode=mode,
                  run=experiment)
    return {"name": name, **state, "changed": True}


def stop(profile: Profile, name: str, *, reason: str | None = None) -> dict:
    """Ask the supervisor to exit; terminate it only if it is provably ours and stuck.

    `reason` (e.g. "runtime released") is what the ledger records: the stop
    file carries it to the supervisor, and it is recorded here when the
    supervisor was dead or had to be terminated.
    """
    from . import ledger

    current = status(profile, name)
    if current.get("state") not in ("running", "dead"):
        return {"name": name, "state": current.get("state", "none"), "changed": False}
    terminated = False
    if current["state"] == "running":
        write_json(_stop_path(profile, name), {"at": iso(), "reason": reason})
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
    """Restart supervisors that died, or gave up after failures, while their runtime still has a local session
    (the same runtime: not a later one that took its name)."""
    from .runtimes import _local_sessions

    sessions = _local_sessions(profile)
    resumed = []
    for current in all_status(profile):
        name = current.get("name")
        if not (current.get("state") == "dead" or gave_up(current)) or not watches(current, sessions):
            continue
        # An interval above MAX_INTERVAL (from before the cap) would be refused: it never kept the runtime anyway.
        status_ = start(profile, name, interval_minutes=min(float(current.get("intervalMinutes") or 20), MAX_INTERVAL),
                        mode=current.get("mode") or "exec", max_hours=float(current.get("maxHours") or 24),
                        experiment=current.get("experiment"))
        resumed.append(status_)
    return resumed


# ---- the supervisor --------------------------------------------------------------------------

def run(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float,
        endpoint: str | None = None) -> int:
    """The supervisor loop (runs detached; output goes to the .log file).

    It keeps `endpoint` alive (none given: the runtime NAME's session names at the first cycle).
    """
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

    def requested_reason() -> str:
        # What `stop` was asked for (e.g. "session replaced"); a SIGTERM or an older stop file says no more.
        with contextlib.suppress(GcError):
            data = read_json(_stop_path(profile, name), default=None)
            if isinstance(data, dict) and isinstance(data.get("reason"), str) and data["reason"]:
                return data["reason"]
        return "requested"

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, lambda *_: signalled.__setitem__("flag", True))
    # A venv launcher may sit between `start` and this process: record the
    # pid that actually runs the loop, so status and stop act on it.
    launcher = (read_json(path, default={}) or {}).get("pid")
    update(pid=os.getpid(), pidStarted=process_started(os.getpid()),
           launcherPid=launcher if launcher != os.getpid() else None)
    log(f"keep-alive for {profile.name}/{name} ({endpoint or 'its session'}): every {interval_minutes:g} min, "
        f"mode={mode}, pid {os.getpid()}, console window: {console_attached()}")
    while True:
        if time.monotonic() >= deadline:
            reason = "max_hours"
            break
        if stop_requested():
            reason = requested_reason()
            break
        session = _local_sessions(profile).get(name)
        if session is None:
            reason = "session_removed"
            break
        if endpoint is None:
            endpoint = session.endpoint
            update(endpoint=endpoint)
        elif session.endpoint != endpoint:
            # NAME now names a new runtime: whether that one gets a keep-alive is its own up's call.
            reason = "session_replaced"
            break
        started = time.monotonic()
        kernel_ok = ping_ok = False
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
                        ping_ok = True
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
                    # Only on the runtime checked above: `up NAME` may have replaced it since.
                    result = kernel.execute(profile, name, "pass", timeout=120, prelude=False, history=False,
                                            endpoint=endpoint)
                    notes.append(f"exec exit {result.exit_code}")
                    if result.exit_code == 0:
                        fields["lastExecOkAt"] = iso()
                        kernel_ok = True
                except GcError as error:
                    if error.reason in ("kernel_busy", "exec_idle_timeout"):
                        notes.append("exec queued behind a running cell (kernel busy: alive)")
                        fields["lastExecOkAt"] = iso()
                        kernel.note_activity(profile, session.endpoint)  # a running cell is kernel activity
                        kernel_ok = True
                    elif error.reason in ("session_replaced", "runtime_gone"):
                        reason = error.reason  # runtime_gone: exec confirmed it and dropped the session
                        break
                    else:
                        raise
        except GcError as error:
            notes.append(f"error {error.reason}: {error.message}")
        except Exception as error:  # the supervisor must outlive one bad cycle
            notes.append(f"error {type(error).__name__}: {error}")
        # The ping alone does not keep a runtime: it makes a cycle good only when it is all this one sends.
        ok = ping_ok if effective_mode == "ping" else kernel_ok
        pings += 1
        failures = 0 if ok else failures + 1
        log("; ".join(notes) or "no signal sent")
        update(pings=pings, failures=failures, effectiveMode=effective_mode, **fields,
               **({"lastOkAt": iso()} if ok else {"lastErrorAt": iso()}))
        if failures >= MAX_FAILURES:
            reason = "too_many_failures"
            break
        # Paced from the cycle's start (a slow cycle does not stretch the gap); a failed one is retried soon.
        wake = started + (interval_minutes if ok else min(interval_minutes, RETRY_MINUTES)) * 60
        while time.monotonic() < min(wake, deadline) and not stop_requested():
            time.sleep(STOP_POLL)
    log(f"stopping: {reason}")
    update(state="stopped", stoppedAt=iso(), stopReason=reason)
    ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}", reason=reason)
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    return 0
