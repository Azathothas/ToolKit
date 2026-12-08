"""A detached supervisor per runtime that keeps Colab from reclaiming it idle.

Two signals, either or both (`--mode`):
  exec - (the default) a no-op kernel execution, kept out of the kernel's
         history. Measured: Colab reclaims a runtime about 3 h after its
         kernel last ran something, and pings do not count. That SSH
         traffic does not count either is an assumption, not measured yet.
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
every dead supervisor whose runtime still has a local session (a
measurement's only while that measurement still runs: `measurement_gone`). A supervisor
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Profile, profile_dir
from .errors import GcError
from .fsutil import iso, locked, read_json, write_json

MAX_FAILURES = 6
# Minutes between cycles at most, and before retrying a failed one (see the module docstring).
MAX_INTERVAL = 80.0
RETRY_MINUTES = 10.0
STOP_POLL = 2.0
STOP_WAIT = 15.0
# How long a starting supervisor waits for `start` to finish writing its record (a WMI start takes up to a minute).
RECORD_WAIT = 300.0
# Why a supervisor stopped: the state file's stopReason and the ledger's keepalive.stop reason, one
# spelling. Callers of stop() name theirs; the supervisor names the ones it finds by itself.
MAX_HOURS = "max_hours"                # --max-hours passed
REQUESTED = "requested"                # `keepalive stop`, a SIGTERM, or a stop file without a reason
SESSION_REMOVED = "session_removed"    # NAME's session is gone from a sessions.json that parses
SESSION_REPLACED = "session_replaced"  # NAME now names another runtime
RUNTIME_GONE = "runtime_gone"          # two signals agree Colab reclaimed it
RUNTIME_RELEASED = "runtime_released"  # `down`
MEASUREMENT_FINISHED = "measurement_finished"
MEASUREMENT_GONE = "measurement_gone"  # resume skips a measurement's supervisor whose measurement no longer runs
TOO_MANY_FAILURES = "too_many_failures"
PING_UNSUPPORTED = "ping_unsupported"
TERMINATED = "terminated"              # stop() had to terminate a stuck supervisor (no reason given)
DEAD = "dead"                          # stop() found it dead (no reason given)
# Stop reasons that leave a runtime that is still up without the keep-alive it was given.
FAILED_STOPS = (TOO_MANY_FAILURES,)


def stop_reason(reason: str | None) -> str | None:
    """One spelling for a stop reason: lower case, underscores. Older files and ledger lines say
    "runtime released" or "session replaced"; they read as the same reason."""
    if not isinstance(reason, str) or not reason.strip():
        return None
    return "_".join(reason.strip().lower().replace("-", " ").replace("_", " ").split())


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


def _lock_path(profile: Profile, name: str) -> Path:
    return _dir(profile) / f"{name}.json.lock"


def _spawn_dir(profile: Profile) -> Path:
    """Where a WMI start's sealed handoff files live: a directory of their own, never the state files'."""
    return profile_dir(profile.name) / "spawn"


def _merge(profile: Profile, name: str, timeout: float | None = None, **fields) -> dict:
    """Read-modify-write NAME's state file under its lock: `start` and the supervisor both write it."""
    path = _state_path(profile, name)
    with locked(_lock_path(profile, name), **({} if timeout is None else {"timeout": timeout})):
        current = read_json(path, default={}) or {}
        current.update(fields)
        write_json(path, current)
    return current


def record_self(profile: Profile, name: str, pid: int, started: str | None) -> dict:
    """The supervisor's own pid, merged into the record `start` wrote (waiting for `start` to finish it):
    status and stop act on this process, not on a venv trampoline or WMI bootstrap in front of it."""
    path = _state_path(profile, name)
    with locked(_lock_path(profile, name), timeout=RECORD_WAIT):
        current = read_json(path, default={}) or {}
        if current.get("pid") not in (None, pid):
            current.setdefault("launcherPid", current["pid"])
            current.setdefault("launcherStarted", current.get("pidStarted"))
        current.update(pid=pid, pidStarted=started, pidFrom="supervisor")
        write_json(path, current)
    return current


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
    from .spawn import background_python as interpreter

    return interpreter()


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
    if data.get("stopReason"):
        data["stopReason"] = stop_reason(data["stopReason"])  # an older file may say "runtime released"
    return {"name": name, **data}


def all_status(profile: Profile) -> list[dict]:
    """Every supervisor's status: one per state file (`NAME.json`). A dot-file (a temporary file, a handoff an
    earlier version left here) or a JSON file that is no supervisor record (no `state`) is none."""
    rows = []
    for path in sorted(_dir(profile).glob("*.json")):
        if path.name.startswith("."):
            continue
        try:
            row = status(profile, path.stem)
        except GcError:
            continue  # a torn file: `status NAME` says so
        if row.get("state") not in (None, "none"):
            rows.append(row)
    return rows


def gave_up(current: dict | None) -> bool:
    """The supervisor stopped by itself after repeated failures (not asked to, not at --max-hours)."""
    return (bool(current) and current.get("state") == "stopped"
            and stop_reason(current.get("stopReason")) in FAILED_STOPS)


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
          experiment: str | None = None, deadline_at: datetime | None = None) -> dict:
    """Start NAME's supervisor for the runtime NAME's session names now.

    `experiment`: the measurement run that owns it (its mode and interval are the experiment's: never flagged).
    `deadline_at`: when its --max-hours ends (resume carries the first start's forward); default now + max_hours.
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
        stop(profile, name, reason=SESSION_REPLACED)
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    # -P: never import from the current directory (-m alone puts it first on sys.path); and the supervisor
    # runs in the profile's own directory, not wherever `start` was called from.
    argv = [background_python(), "-P", "-m", "gcprofile", "-p", profile.name, "-q", "keepalive", "run", name,
            "--interval", str(interval_minutes), "--mode", mode, "--max-hours", str(max_hours)]
    if endpoint:
        argv += ["--endpoint", endpoint]
    from .spawn import spawn_detached, sweep_handoffs

    sweep_handoffs(_spawn_dir(profile), _dir(profile))  # handoffs whose bootstrap never ran (and older plaintext ones)
    deadline_at = deadline_at or datetime.now(timezone.utc) + timedelta(hours=max_hours)
    state = {"state": "running", "startedAt": iso(), "deadlineAt": iso(deadline_at), "endpoint": endpoint,
             "intervalMinutes": interval_minutes, "mode": mode, "maxHours": max_hours, "pings": 0, "failures": 0,
             "experiment": experiment}
    state = {k: v for k, v in state.items() if v is not None}
    # Under the state lock, held until the record is complete: the supervisor merges its own pid into it
    # (record_self) and so can only do that afterwards, never to be overwritten by this write.
    with locked(_lock_path(profile, name), timeout=RECORD_WAIT):
        try:
            previous = _state_path(profile, name).read_bytes()
        except FileNotFoundError:
            previous = None
        write_json(_state_path(profile, name), state)
        try:
            # Detached and windowless, outside this process's job object (a closed terminal or an agent's
            # sandbox must not take the supervisor with it): see spawn.py for how, and `spawn` for which way.
            spawned = spawn_detached(argv, log_path=_log_path(profile, name), cwd=str(profile_dir(profile.name)),
                                     handoff_dir=_spawn_dir(profile))
        except BaseException:
            # Nothing started: the record goes back to what it was (a pid-less "running" one would read as dead).
            if previous is None:
                _state_path(profile, name).unlink(missing_ok=True)
            else:
                from .fsutil import atomic_write

                atomic_write(_state_path(profile, name), previous)
            raise
        pid = spawned["pid"]
        current = read_json(_state_path(profile, name), default={}) or {}
        fields: dict = {"spawn": spawned["path"]}
        if current.get("pidFrom") != "supervisor":
            # Until the supervisor records itself, the process that started it stands for it.
            fields.update(pid=pid, pidStarted=process_started(pid))
        if pid != current.get("pid") or current.get("pidFrom") != "supervisor":
            fields.update(launcherPid=pid, launcherStarted=fields.get("pidStarted") or process_started(pid))
        current.update(fields)
        write_json(_state_path(profile, name), current)
    if spawned.get("warning"):
        print(f"warn: keep-alive for '{name}': {spawned['warning']}", file=sys.stderr)
    ledger.record("keepalive.start", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                  keepalivePid=pid, endpoint=endpoint, intervalMinutes=interval_minutes, mode=mode,
                  run=experiment, spawn=spawned["path"])
    return {"name": name, **current, "changed": True}


def stop(profile: Profile, name: str, *, reason: str | None = None) -> dict:
    """Ask the supervisor to exit; terminate it only if it is provably ours and stuck.

    `reason` (one of the constants above, e.g. RUNTIME_RELEASED; an older
    spaced spelling is accepted) is the stop reason both the state file and
    the ledger record: the stop file carries it to the supervisor, which
    records it on its way out, and it is recorded here when the supervisor
    was dead or had to be terminated (`stopMethod` says which). Without one
    the reason is `requested`, or `dead` / `terminated`.

    The answer's `exited` says whether the supervisor's process is confirmed
    gone (and with it its kernel connection): `down` waits for that before it
    runs anything else on the kernel.
    """
    from . import ledger

    reason = stop_reason(reason)
    current = status(profile, name)
    if current.get("state") not in ("running", "dead"):
        return {"name": name, "state": current.get("state", "none"), "changed": False, "exited": True}
    terminated = False

    def alive() -> list[tuple[int, str | None]]:
        # Re-read each time: a supervisor that started only now records its own pid (record_self).
        try:
            data = read_json(_state_path(profile, name), default=None)
        except GcError:
            data = None
        return _alive_processes(data if isinstance(data, dict) else current)

    def wait_for_exit() -> bool:
        deadline = time.monotonic() + STOP_WAIT
        while time.monotonic() < deadline and alive():
            time.sleep(0.25)
        return not alive()

    if current["state"] == "running":
        write_json(_stop_path(profile, name), {"at": iso(), "reason": reason})
        if not wait_for_exit():
            # The supervisor's own pid first: terminating only a trampoline or bootstrap in front of it
            # would leave it running. Its launcher too, until it has recorded itself.
            for pid, _started in alive():
                terminated = _terminate(pid) or terminated
            if not wait_for_exit():
                # One that recorded itself only while its launcher was being terminated; on POSIX, one still
                # in a cycle (an exec waits up to minutes; SIGTERM is handled between cycles): it is provably
                # ours, so end it now.
                for pid, _started in alive():
                    if os.name == "nt":
                        terminated = _terminate(pid) or terminated
                    else:
                        with contextlib.suppress(OSError):
                            os.kill(int(pid), signal.SIGKILL)
                wait_for_exit()
    exited = not alive()
    method = TERMINATED if terminated else DEAD
    with locked(_lock_path(profile, name)):  # the supervisor may be writing its own stop right now
        final = read_json(_state_path(profile, name), default={}) or {}
        recorded_here = final.get("state") != "stopped"
        if recorded_here:
            # The supervisor was dead or had to be terminated: record the stop here, with the same reason.
            final.update(state="stopped", stoppedAt=iso(), stopReason=reason or method, stopMethod=method)
            write_json(_state_path(profile, name), final)
    if recorded_here:
        ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                      reason=final["stopReason"], method=method)
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    return {"name": name, "state": "stopped", "terminated": terminated, "exited": exited, "changed": True,
            "stopReason": stop_reason(final.get("stopReason"))}


def _alive_processes(record: dict) -> list[tuple[int, str | None]]:
    """The supervisor's processes that still run, as (pid, start time): its own pid, and the process that
    started it (a venv trampoline, a WMI bootstrap) while it has not recorded its own yet."""
    found = []
    candidates = [(record.get("pid"), record.get("pidStarted"))]
    # The launcher only with its start time: a record from before this one kept its pid alone, which may
    # name another process by now.
    if record.get("pidFrom") != "supervisor" and record.get("launcherPid") and record.get("launcherStarted"):
        candidates.append((record.get("launcherPid"), record.get("launcherStarted")))
    for pid, started in candidates:
        if pid and (pid, started) not in found and same_process(pid, started):
            found.append((pid, started))
    return found


def deadline(current: dict) -> datetime | None:
    """When a supervisor's --max-hours ends: its recorded deadline, else its start plus its max hours."""
    from .ledger import parse_at

    at = parse_at(current.get("deadlineAt"))
    if at is None:
        started = parse_at(current.get("startedAt"))
        try:
            hours = float(current.get("maxHours") or 24)
        except (TypeError, ValueError):
            hours = 24.0
        at = started + timedelta(hours=hours) if started else None
    return at


def measurement_alive(run: str, records: list[dict] | None = None) -> bool:
    """The measurement run's own process still runs: its measure.start is open, was written on this host, and
    its pid still runs the process that wrote it (pid + start time, so a reused pid never counts)."""
    import socket

    from . import ledger

    for item in ledger.open_items(records):
        if item.get("event") == "measure.start" and item.get("run") == run:
            return item.get("host") == socket.gethostname() and same_process(item.get("pid"), item.get("pidStarted"))
    return False


def resume(profile: Profile, *, out=None) -> list[dict]:
    """Restart supervisors that died, or gave up after failures, while their runtime still has a local session
    (the same runtime: not a later one that took its name).

    Each runs until the deadline its first start was given (its --max-hours
    from then), not for a fresh --max-hours: one past it is recorded as
    stopped (max_hours) instead. One that cannot be started is reported with
    its `error`, and the rest are still resumed. Every row says `resumed`.

    A measurement's supervisor (`experiment`) is resumed only while that
    measurement's own process still runs: once it is gone nothing would ever
    release the runtime, and a keep-alive would keep it billing until the
    experiment's deadline. Such a row is `skipped: measurement_gone`, with a
    hint to release the runtime (`down`).
    """
    from . import ledger
    from .runtimes import _local_sessions

    sessions = _local_sessions(profile)
    records = ledger.entries()
    rows = []
    for current in all_status(profile):
        name = current.get("name")
        if not (current.get("state") == "dead" or gave_up(current)) or not watches(current, sessions):
            continue
        run_id = current.get("experiment")
        if run_id and not measurement_alive(run_id, records):
            rows.append({"name": name, "resumed": False, "skipped": MEASUREMENT_GONE, "run": run_id,
                         "hint": f"Its measurement run {run_id} is no longer running, so nothing would release the "
                                 f"runtime: release it with gc_profile -p {profile.name} down {name}"})
            continue
        try:
            ends = deadline(current)
            left = (ends - datetime.now(timezone.utc)).total_seconds() / 3600 if ends else None
            if left is not None and left <= 0:
                if current.get("state") == "dead":
                    stop(profile, name, reason=MAX_HOURS)  # it would have stopped by itself by now
                rows.append({"name": name, "resumed": False, "skipped": MAX_HOURS, "deadlineAt": iso(ends)})
                continue
            # An interval above MAX_INTERVAL (from before the cap) would be refused: it never kept the runtime.
            status_ = start(profile, name,
                            interval_minutes=min(float(current.get("intervalMinutes") or 20), MAX_INTERVAL),
                            mode=current.get("mode") or "exec",
                            max_hours=min(left, 168.0) if left is not None else float(current.get("maxHours") or 24),
                            experiment=current.get("experiment"), deadline_at=ends)
            rows.append({**status_, "resumed": True})
        except GcError as error:
            rows.append({"name": name, "resumed": False, "error": error.as_dict()})
        except Exception as error:  # noqa: BLE001 (one broken supervisor must not cost the others theirs)
            rows.append({"name": name, "resumed": False,
                         "error": {"reason": "internal", "message": f"{type(error).__name__}: {error}"}})
    return rows


# ---- the supervisor --------------------------------------------------------------------------

def run(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float,
        endpoint: str | None = None) -> int:
    """The supervisor loop (runs detached; output goes to the .log file).

    It keeps `endpoint` alive (none given: the runtime NAME's session names at the first cycle).

    Each cycle asks Colab's listing about the runtime first, but acts only on a positive answer: one
    two signals agree is gone stops the supervisor (runtime_gone). A listing that cannot be read (an
    OAuth refresh or listing error, a changed schema, an empty listing the meter cannot confirm) is
    "unknown": the no-op still runs, on the stored proxy token if it cannot be refreshed, and only
    the no-op's own failure makes a failed cycle. A sessions.json that does not parse (nor its
    backup) is unknown too, never taken for NAME's removal: the no-op then runs through the listing's
    proxy URL and token for the bound endpoint (a good cycle if it runs), and a cycle that cannot send
    it is retried after RETRY_MINUTES without counting towards giving up.
    """
    from . import kernel, ledger
    from .colab import api_for
    from .compat import read_sessions
    from .errors import redact
    from .runtimes import _store, forget_gone

    path = _state_path(profile, name)
    deadline = time.monotonic() + max_hours * 3600
    failures = pings = ping_failures = 0
    effective_mode = mode
    reason = MAX_HOURS
    signalled = {"flag": False}

    def log(message: str) -> None:
        print(f"{iso()} {redact(message)}", flush=True)

    def update(**fields) -> None:
        # Re-read each time, under the state lock: `start` and `stop` write this file too.
        _merge(profile, name, **fields)

    def stop_requested() -> bool:
        return signalled["flag"] or _stop_path(profile, name).exists()

    def requested_reason() -> str:
        # What `stop` was asked for (e.g. runtime_released); a SIGTERM or an older stop file says no more.
        with contextlib.suppress(GcError):
            data = read_json(_stop_path(profile, name), default=None)
            if isinstance(data, dict) and stop_reason(data.get("reason")):
                return stop_reason(data["reason"])
        return REQUESTED

    def pause_until(wake: float) -> None:
        while time.monotonic() < min(wake, deadline) and not stop_requested():
            time.sleep(STOP_POLL)

    def sessions_now() -> dict | None:
        try:
            return read_sessions(_store(profile))
        except Exception:  # noqa: BLE001 (a lock or I/O error: unknown, like a torn file)
            return None

    def without_sessions() -> tuple[bool, str]:
        """One cycle while no session can be read: (good, what happened). Needs the bound endpoint."""
        if endpoint is None:
            return False, "no endpoint bound yet: nothing sent"
        try:
            with api_for(profile) as api:
                live = api.refresh_proxy(endpoint)
                if effective_mode == "ping":
                    verdict = api.keep_alive(endpoint) if live is not None else "not listed"
                    return verdict == "ok", f"ping {verdict}"
            if live is None or not live.url or not live.token:
                return False, "the listing has no proxy URL and token for the runtime: no-op not sent"
            result = kernel.execute_direct(live.url, live.token, "pass", timeout=120)
        except GcError as error:
            if error.reason == "kernel_busy":  # queued behind a running cell: the kernel is alive
                kernel.note_activity(profile, endpoint)
                return True, "no-op through the listing's proxy queued behind a running cell (kernel busy: alive)"
            return False, f"no-op through the listing's proxy failed ({error.reason}: {error.message})"
        except Exception as error:  # noqa: BLE001 (the supervisor must outlive one bad cycle)
            return False, f"no-op through the listing's proxy failed ({type(error).__name__}: {error})"
        if result.exit_code == 0:
            kernel.note_activity(profile, endpoint)
        return result.exit_code == 0, f"no-op through the listing's proxy: exit {result.exit_code}"

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, lambda *_: signalled.__setitem__("flag", True))
    # A venv launcher (or a WMI bootstrap) may sit between `start` and this process: record the pid that
    # actually runs the loop, so status and stop act on it. It waits for `start` to finish its record.
    record_self(profile, name, os.getpid(), process_started(os.getpid()))
    log(f"keep-alive for {profile.name}/{name} ({endpoint or 'its session'}): every {interval_minutes:g} min, "
        f"mode={mode}, pid {os.getpid()}, console window: {console_attached()}")
    while True:
        if time.monotonic() >= deadline:
            reason = MAX_HOURS
            break
        if stop_requested():
            reason = requested_reason()
            break
        started = time.monotonic()
        sessions = sessions_now()
        if sessions is None:
            # Unknown, not "removed": a torn sessions.json must not end every supervisor of the profile.
            # The runtime still needs its kernel activity: the no-op goes through the listing's proxy URL
            # and token for the bound endpoint instead of the session's.
            ok, note = without_sessions()
            now = iso()
            if ok:
                pings, failures = pings + 1, 0
                outcome = {"lastOkAt": now, ("lastPingOkAt" if effective_mode == "ping" else "lastExecOkAt"): now}
            else:
                outcome = {"lastErrorAt": now}  # unknown: not counted towards giving up
            log("sessions.json (and its backup) does not parse; " + note + ("" if ok else ": cycle unknown, retrying"))
            update(sessionsUnreadableAt=now, pings=pings, failures=failures, **outcome)
            pause_until(started + (interval_minutes if ok else min(interval_minutes, RETRY_MINUTES)) * 60)
            continue
        session = sessions.get(name)
        if session is None:
            reason = SESSION_REMOVED
            break
        if endpoint is None:
            endpoint = session.endpoint
            update(endpoint=endpoint)
        elif session.endpoint != endpoint:
            # NAME now names a new runtime: whether that one gets a keep-alive is its own up's call.
            reason = SESSION_REPLACED
            break
        kernel_ok = ping_ok = gone = False
        notes = []
        fields: dict = {}
        try:
            with api_for(profile) as api:
                try:
                    if api.refresh_proxy(session.endpoint, url=session.url) is None:
                        verdict = api.confirm_gone(endpoint=session.endpoint, url=session.url, token=session.token,
                                                   expires=session.token_expires_at)
                        gone = bool(verdict)
                        if not gone:
                            notes.append("listing lacks the runtime but it still answers" if verdict is False
                                         else "listing lacks the runtime and the meter is unavailable")
                except GcError as error:
                    # Unknown, not a failed cycle: the stored token may still be good for the no-op.
                    notes.append(f"listing unknown ({error.reason}: {error.message})")
                    fields["lastListingErrorAt"] = iso()
                if not gone and effective_mode in ("ping", "both"):
                    try:
                        verdict = api.keep_alive(session.endpoint)
                    except GcError as error:
                        verdict = "unknown"
                        notes.append(f"ping error {error.reason}")
                    notes.append(f"ping {verdict}")
                    fields["pingStatus"] = verdict
                    if verdict == "unsupported":
                        # No keep-alive route on this backend: kernel activity is the only signal.
                        if effective_mode == "ping":
                            reason = PING_UNSUPPORTED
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
        except GcError as error:  # the grant itself (api_for): unknown as well
            notes.append(f"listing unknown ({error.reason}: {error.message})")
            fields["lastListingErrorAt"] = iso()
        except Exception as error:  # noqa: BLE001 (the supervisor must outlive one bad check)
            notes.append(f"listing unknown ({type(error).__name__}: {error})")
        if gone:
            # This supervisor owns the runtime's end (ps leaves it alone): record it and drop the
            # session, so `down NAME` reports it as already gone.
            reason = RUNTIME_GONE
            forget_gone(profile, name, session.endpoint, note="seen by keep-alive")
            break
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
                elif error.reason in (SESSION_REPLACED, RUNTIME_GONE):
                    reason = error.reason  # runtime_gone: exec confirmed it and dropped the session
                    break
                else:
                    notes.append(f"exec error {error.reason}: {error.message}")
            except Exception as error:  # noqa: BLE001 (the supervisor must outlive one bad cycle)
                notes.append(f"exec error {type(error).__name__}: {error}")
        # The ping alone does not keep a runtime: it makes a cycle good only when it is all this one sends.
        ok = ping_ok if effective_mode == "ping" else kernel_ok
        pings += 1
        failures = 0 if ok else failures + 1
        log("; ".join(notes) or "no signal sent")
        update(pings=pings, failures=failures, effectiveMode=effective_mode, **fields,
               **({"lastOkAt": iso()} if ok else {"lastErrorAt": iso()}))
        if failures >= MAX_FAILURES:
            reason = TOO_MANY_FAILURES
            break
        # Paced from the cycle's start (a slow cycle does not stretch the gap); a failed one is retried soon.
        pause_until(started + (interval_minutes if ok else min(interval_minutes, RETRY_MINUTES)) * 60)
    log(f"stopping: {reason}")
    update(state="stopped", stoppedAt=iso(), stopReason=reason, stopMethod="supervisor")
    ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}", reason=reason)
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    return 0
