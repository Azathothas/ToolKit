"""A detached supervisor per runtime that keeps Colab from reclaiming it idle.

Two signals, either or both (`--mode`):
  exec - (the default) a no-op kernel execution, kept out of the kernel's
         history. Measured: Colab reclaims a runtime about 3 h after its
         last activity; a kernel execution is activity, and so is SSH
         through Colab's proxy (`gc_profile ssh`/`proxy`, which note it),
         while pings are not. SSH over a runtime's tailnet node, which never
         passes that proxy, is not (measured), nor is tailscaled's own traffic. A kernel busy with the
         user's own cell counts as alive.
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
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Profile, profile_dir
from .errors import GcError
from .fsutil import iso, locked, read_json, stamp, write_json

MAX_FAILURES = 6
# Minutes between cycles at most, and before retrying a failed one (see the module docstring).
MAX_INTERVAL = 80.0
RETRY_MINUTES = 10.0
# --drive-token: a token lasts an hour, so a cycle at most this often renews it in time, once it has less than
# DRIVE_TOKEN_MARGIN left (a margin wider than the interval plus a retried cycle).
DRIVE_TOKEN_MAX_INTERVAL = 30.0
DRIVE_TOKEN_MARGIN = timedelta(minutes=40)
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
SKIPPED = "skipped"                    # stop() left a process running that is not provably the supervisor
STARTING = "starting"                  # a start claimed the record and is spawning the supervisor
UNKNOWN = "unknown"                    # the record does not parse
LIVE = ("running", STARTING)           # states a supervisor may be (or be about to be) running in
WHILE_STARTING = "while_starting"      # stop() came while its start was still spawning it
RECORD_UNREADABLE = "record_unreadable"  # stop() found a record that does not parse (set aside)
START_FAILED = "start_failed"          # it exited before it said it started, or could not load its code
# Stop reasons that leave a runtime that is still up without the keep-alive it was given (ps, doctor, resume).
FAILED_STOPS = (TOO_MANY_FAILURES, START_FAILED)
# What a cycle imports inside functions besides gc_profile's own modules (tests/test_round16.py checks this
# against every import made inside a function): loaded with them when a supervisor starts, so a running one
# keeps the code it started with, whatever a pull (and the sync after it) changes under it. Best effort: a
# third-party package may still import a submodule of its own lazily, on first use, from what is installed
# then; after a pull and its sync, restart running supervisors (keepalive stop, then start).
CYCLE_IMPORTS = ("colab_cli.commands.execution", "colab_cli.contents", "colab_cli.runtime", "colab_cli.state",
                 "colab_cli.utils", "filelock", "google.auth.exceptions", "google.auth.transport.requests",
                 "google.oauth2.credentials", "jupyter_kernel_client", "requests")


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


def not_mine(current: dict | None, pid: int, token: str | None, *, stop_file: bool) -> str | None:
    """Why a supervisor (pid, spawn token) must not run for this record; None when it may.

    The record is not starting or running (a `stop` came first), a stop file waits, the record carries another
    start's spawn token, or another live supervisor already recorded itself.
    """
    if not isinstance(current, dict) or current.get("state") not in LIVE:
        return f"the record is {(current or {}).get('state') or 'gone'}"
    if stop_file:
        return "a stop file waits"
    if token is not None and current.get("spawnToken") not in (None, token):
        return "a later start owns the record"
    other = current.get("pid")
    if current.get("pidFrom") == "supervisor" and other not in (None, pid) \
            and same_process(other, current.get("pidStarted")):
        return f"supervisor {other} owns the record"
    return None


def record_self(profile: Profile, name: str, pid: int, started: str | None, token: str | None = None, *,
                loading: bool = False) -> dict | None:
    """The supervisor's own pid, merged into the record `start` wrote (state running): status and stop act on
    this process, not on a venv trampoline or WMI bootstrap in front of it. None (and nothing written) when the
    record is not this supervisor's to run (not_mine): it must exit. `loading`: it loads its code next
    (`codeLoaded: false` until it says it did), which `start` waits for too."""
    path = _state_path(profile, name)
    with locked(_lock_path(profile, name), timeout=RECORD_WAIT):
        try:
            current = read_json(path, default={}) or {}
        except GcError:
            return None
        if not_mine(current, pid, token, stop_file=_stop_path(profile, name).exists()):
            return None
        if current.get("pid") not in (None, pid):
            current.setdefault("launcherPid", current["pid"])
            current.setdefault("launcherStarted", current.get("pidStarted"))
        current.update(state="running", pid=pid, pidStarted=started, pidFrom="supervisor")
        if loading:
            current["codeLoaded"] = False
        write_json(path, current)
    return current


# ---- process identity (pid + start time, so a reused pid never matches) --------------------

def _windows_created(kernel, handle) -> str:
    """The start-time token of the process behind an open Windows handle."""
    import ctypes
    from ctypes import wintypes

    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(t) for t in times]):
        return "unknown"
    return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)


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
            return _windows_created(kernel, handle)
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


def _terminate(pid: int, started: str | None, *, force: bool = False) -> bool:
    """End the process that was recorded as (pid, start time). False, and nothing done, when `pid` is not
    provably that process: the start time was not recorded, cannot be read, or is another one. `force`: SIGKILL
    where there is one (Windows always ends it at once)."""
    if started in (None, "unknown"):
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = kernel.OpenProcess(0x1001, False, int(pid))  # PROCESS_TERMINATE, PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            # The same handle for the check and the end: a pid reused in between cannot redirect it.
            if _windows_created(kernel, handle) != started:
                return False
            return bool(kernel.TerminateProcess(wintypes.HANDLE(handle), 1))
        finally:
            kernel.CloseHandle(handle)
    if process_started(pid) != started:
        return False
    try:
        os.kill(int(pid), signal.SIGKILL if force else signal.SIGTERM)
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

def _starting_alive(data: dict) -> bool:
    """A `starting` record's start is still under way: the process that wrote it, or what it started, runs
    (a systemd service, which has no pid of its own here: while its unit is active or activating)."""
    return any(pid and same_process(pid, started) for pid, started in (
        (data.get("startingPid"), data.get("startingPidStarted")), (data.get("pid"), data.get("pidStarted")),
        (data.get("launcherPid"), data.get("launcherStarted")))) or _unit_up(data)


def _unit_up(data: dict | None) -> bool:
    """The record's systemd unit (`unit`, a SYSTEMD_SERVICE start) is active or activating."""
    unit = (data or {}).get("unit")
    if not unit:
        return False
    from .spawn import UNIT_UP, unit_state

    state = unit_state(unit)
    return state is not None and state["ActiveState"] in UNIT_UP


def status(profile: Profile, name: str | None) -> dict:
    """NAME's supervisor: its record, with `state` none, starting, running, stopped, dead (it says running or
    starting, and nothing of it runs) or unknown (a record that does not parse: `error` says why; a supervisor
    may still run)."""
    if not name:
        return {"state": "none"}
    try:
        data = read_json(_state_path(profile, name), default=None)
    except GcError as error:
        return {"name": name, "state": UNKNOWN, "error": error.as_dict()}
    if not isinstance(data, dict):
        return {"name": name, "state": "none"}
    if data.get("state") == "running" and not _is_ours(data):
        data["state"] = "dead"
    elif data.get("state") == STARTING and not _starting_alive(data):
        data["state"] = "dead"  # its start died before the supervisor ran
    if data.get("stopReason"):
        data["stopReason"] = stop_reason(data["stopReason"])  # an older file may say "runtime released"
    return {"name": name, **data}


def all_status(profile: Profile) -> list[dict]:
    """Every supervisor's status: one per state file (`NAME.json`), a damaged one as `unknown`. A dot-file (a
    temporary file, a handoff an earlier version left here) or a JSON file that is no supervisor record (no
    `state`) is none."""
    rows = []
    for path in sorted(_dir(profile).glob("*.json")):
        if path.name.startswith("."):
            continue
        row = status(profile, path.stem)  # a record that does not parse is listed, `unknown`
        if row.get("state") not in (None, "none"):
            rows.append(row)
    return rows


def gave_up(current: dict | None) -> bool:
    """The supervisor stopped by itself after repeated failures, or did not start (FAILED_STOPS: not asked to,
    not at --max-hours)."""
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
          experiment: str | None = None, deadline_at: datetime | None = None, release_at_end: bool = False,
          drive_token: bool = False) -> dict:
    """Start NAME's supervisor for the runtime NAME's session names now.

    `experiment`: the measurement run that owns it (its mode and interval are the experiment's: never flagged).
    `deadline_at`: when its --max-hours ends (resume carries the first start's forward); default now + max_hours.

    The check and the claim are one step under NAME's lock: a record that is starting or running is left as it
    is (a parallel start or resume gets it back unchanged); otherwise a `starting` record with a new spawn token
    is written, and the lock is let go for the spawn itself (up to a minute through WMI) so status and stop are
    never held up by it. The supervisor runs only while the record carries its token (record_self); a stop that
    came during the spawn leaves it nothing to run.
    """
    from . import ledger
    from .runtimes import _local_sessions

    if not 1 <= interval_minutes <= MAX_INTERVAL or not 0 < max_hours <= 168:
        raise GcError("bad_keepalive", f"Keep-alive needs 1-{MAX_INTERVAL:g} minute intervals and at most 168 hours.",
                      exit_code=2)
    if drive_token and (interval_minutes > DRIVE_TOKEN_MAX_INTERVAL or mode == "ping"):
        raise GcError("bad_keepalive", f"--drive-token needs an exec keep-alive at most every "
                      f"{DRIVE_TOKEN_MAX_INTERVAL:g} min: a token lasts an hour.", exit_code=2)
    from .colab import configured_backend

    if mode == "ping" and configured_backend(profile) == "public":
        raise GcError("bad_keepalive", "The public backend has no keep-alive route; use --mode exec or both.",
                      exit_code=2)
    session = _local_sessions(profile).get(name)
    endpoint = session.endpoint if session else None
    current = status(profile, name)
    if current.get("state") in LIVE and endpoint and current.get("endpoint") not in (None, endpoint):
        # Left from an earlier runtime of this name: it would hold this one for its own --max-hours.
        stop(profile, name, reason=SESSION_REPLACED)
    from .spawn import spawn_detached, sweep_handoffs

    token = uuid.uuid4().hex
    # -P: never import from the current directory (-m alone puts it first on sys.path); and the supervisor
    # runs in the profile's own directory, not wherever `start` was called from.
    argv = [background_python(), "-P", "-m", "gcprofile", "-p", profile.name, "-q", "keepalive", "run", name,
            "--interval", str(interval_minutes), "--mode", mode, "--max-hours", str(max_hours),
            "--spawn-token", token]
    if release_at_end:
        argv.append("--release-at-end")
    if drive_token:
        argv.append("--drive-token")
    if endpoint:
        argv += ["--endpoint", endpoint]
    deadline_at = deadline_at or datetime.now(timezone.utc) + timedelta(hours=max_hours)
    state = {"state": STARTING, "startedAt": iso(), "deadlineAt": iso(deadline_at), "endpoint": endpoint,
             "intervalMinutes": interval_minutes, "mode": mode, "maxHours": max_hours, "pings": 0, "failures": 0,
             "experiment": experiment, "spawnToken": token, "startingPid": os.getpid(),
             "releaseAtEnd": True if release_at_end else None, "driveToken": True if drive_token else None,
             "startingPidStarted": process_started(os.getpid())}
    state = {k: v for k, v in state.items() if v is not None}
    sweep_handoffs(_spawn_dir(profile), _dir(profile))  # handoffs whose bootstrap never ran (and older plaintext ones)
    sweep_damaged(_dir(profile))  # records set aside long ago (start and resume, not only stop)
    with locked(_lock_path(profile, name), timeout=RECORD_WAIT):
        current = status(profile, name)
        if current.get("state") in LIVE and current.get("endpoint") in (None, endpoint):
            return {**current, "changed": False}
        if current.get("state") == UNKNOWN:
            raise GcError("keepalive_record_unreadable", f"{_state_path(profile, name)} does not parse; a supervisor "
                          "may still run for it.", hint=f"gc_profile -p {profile.name} keepalive stop {name} (it "
                          "leaves a stop file any supervisor obeys, and sets the record aside), then start it again.")
        try:
            previous = _state_path(profile, name).read_bytes()
        except FileNotFoundError:
            previous = None
        with contextlib.suppress(FileNotFoundError):
            _stop_path(profile, name).unlink()
        write_json(_state_path(profile, name), state)
    try:
        # Detached and windowless, outside this process's job object (a closed terminal or an agent's
        # sandbox must not take the supervisor with it): see spawn.py for how, and `spawn` for which way.
        spawned = spawn_detached(argv, log_path=_log_path(profile, name), cwd=str(profile_dir(profile.name)),
                                 handoff_dir=_spawn_dir(profile), unit=f"gc-ka-{profile.name}-{name}-{token[:8]}",
                                 ready=lambda: _ready(profile, name, token))
    except BaseException:
        # Nothing started: the record goes back to what it was, if it is still this start's.
        with locked(_lock_path(profile, name), timeout=RECORD_WAIT):
            with contextlib.suppress(GcError):
                if (read_json(_state_path(profile, name), default={}) or {}).get("spawnToken") == token:
                    if previous is None:
                        _state_path(profile, name).unlink(missing_ok=True)
                    else:
                        from .fsutil import atomic_write

                        atomic_write(_state_path(profile, name), previous)
        raise
    pid = spawned["pid"]
    with locked(_lock_path(profile, name), timeout=RECORD_WAIT):
        current = read_json(_state_path(profile, name), default={}) or {}
        ours = current.get("spawnToken") == token
        # It recorded itself, then could not load its code (and stopped its record) while this start waited.
        unloaded = ours and not spawned.get("failed") and current.get("state") == "stopped" \
            and stop_reason(current.get("stopReason")) == START_FAILED
        if ours and (spawned.get("failed") or unloaded):
            if not unloaded:
                # It exited before it said it started: the record says stopped (a supervisor that still comes
                # up, through a WMI bootstrap that ended, finds it not its own and exits before its first cycle).
                current.update(state="stopped", stoppedAt=iso(), stopReason=START_FAILED, stopMethod=START_FAILED)
            current["spawn"] = spawned["path"]
            write_json(_state_path(profile, name), current)
            raise GcError("keepalive_start_failed", f"The keep-alive supervisor for '{name}' did not start: "
                          f"{spawned.get('failed') or 'it could not load its code'}.",
                          hint=f"Its log says why: {_log_path(profile, name)}",
                          details={"name": name, "spawn": spawned["path"]})
        recorded = current.get("pidFrom") == "supervisor"
        # Still silent, or still loading its code (a cold start): not a failure. The record stays `starting`,
        # live while the process that started it (or its unit) runs (status), until the supervisor records itself.
        slow = spawned.get("starting") if ours and not (recorded and current.get("codeLoaded") is not False) \
            else None
        warning = "; ".join(w for w in (spawned.get("warning"), slow) if w)
        fields: dict = {"spawn": spawned["path"], **({"unit": spawned["unit"]} if spawned.get("unit") else {}),
                        **({"spawnWarning": warning} if warning else {})}
        if ours and not recorded:
            # Until the supervisor records itself, the process that started it stands for it.
            fields.update(pid=pid, pidStarted=process_started(pid))
            if current.get("state") == STARTING and not slow:
                fields["state"] = "running"
        if ours and pid is not None and (pid != current.get("pid") or current.get("pidFrom") != "supervisor"):
            fields.update(launcherPid=pid, launcherStarted=fields.get("pidStarted") or process_started(pid))
        if ours:
            current.update(fields)
            write_json(_state_path(profile, name), current)
        superseded = not ours or current.get("state") == "stopped"
        if ours:
            # Under the record's lock, with the state just read: whatever stops the supervisor after this (the
            # supervisor itself, a stop) writes the record first, under this lock, and its keepalive.stop only
            # then, after this line.
            ledger.record("keepalive.start", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                          keepalivePid=pid, endpoint=endpoint, intervalMinutes=interval_minutes, mode=mode,
                          run=experiment, spawn=spawned["path"])
        if ours and superseded:
            # Stopped while it was being spawned, or by its own supervisor since: whoever stopped it may have
            # closed it in the ledger before the line above. Closed again after it (a second stop line closes
            # nothing more): a start is never left open. (A record a later start took is that start's to
            # record: a line here would close its keepalive.start, which has the same key.)
            ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                          reason=stop_reason(current.get("stopReason")) or REQUESTED, method=WHILE_STARTING)
    if warning:
        print(f"warn: keep-alive for '{name}': {warning}", file=sys.stderr)
    if superseded:
        return {"name": name, **{k: v for k, v in current.items() if k != "name"}, **fields, "changed": True,
                "superseded": True}
    return {"name": name, **current, "changed": True}


def load_cycle_code() -> None:
    """Import every gc_profile module and CYCLE_IMPORTS: what a cycle runs is then what was there at start."""
    import importlib
    import pkgutil

    package = __name__.rpartition(".")[0]
    for module in pkgutil.iter_modules(sys.modules[package].__path__):
        if module.name != "__main__":
            importlib.import_module(f"{package}.{module.name}")
    for module_name in CYCLE_IMPORTS:
        importlib.import_module(module_name)


def _ready(profile: Profile, name: str, token: str) -> bool:
    """The supervisor of this start (its spawn token) has recorded its own pid (record_self) and loaded its
    code (`codeLoaded` no longer false), or the record is no longer this start's to wait for (a stop or a later
    start took it, or the supervisor stopped it: it could not load its code)."""
    try:
        current = read_json(_state_path(profile, name), default={}) or {}
    except GcError:
        return False
    if current.get("spawnToken") != token or current.get("state") not in LIVE:
        return True
    return current.get("pidFrom") == "supervisor" and current.get("codeLoaded") is not False


def stop(profile: Profile, name: str, *, reason: str | None = None) -> dict:
    """Ask the supervisor to exit; terminate it only if it is provably ours and stuck.

    `reason` (one of the constants above, e.g. RUNTIME_RELEASED; an older
    spaced spelling is accepted) is the stop reason both the state file and
    the ledger record: the stop file carries it to the supervisor, which
    records it on its way out, and it is recorded here when the supervisor
    was dead or had to be terminated (`stopMethod` says which). Without one
    the reason is `requested`, or `dead` / `terminated`.

    A process whose start time the record lacks is not provably ours: it is waited for, never ended, and
    named in the answer's `skipped`. The stopped record makes a supervisor behind it exit by itself.

    The answer's `exited` says whether the supervisor's process is confirmed
    gone (and with it its kernel connection): `down` waits for that before it
    runs anything else on the kernel.
    """
    from . import ledger

    reason = stop_reason(reason)
    # Decided under NAME's lock, which a start holds while it claims the record and record_self while the
    # supervisor checks it: a starting or running record always gets its stop file, so a supervisor still
    # being spawned finds it (or the stopped record) and never runs a cycle.
    with locked(_lock_path(profile, name)):
        current = status(profile, name)
        if current.get("state") in (*LIVE, UNKNOWN):
            write_json(_stop_path(profile, name), {"at": iso(), "reason": reason})
        if current.get("state") == UNKNOWN:
            # The record does not parse: no pid to wait for. Set it aside and record the stop, so `start`
            # works again; the stop file stays for any supervisor still running (it checks every few
            # seconds, and exits), until a start claims the record.
            path = _state_path(profile, name)
            # Unique: two damaged records within one second must not overwrite each other.
            aside = path.with_name(f"{path.name}.damaged-{stamp()}-{uuid.uuid4().hex[:8]}")
            with contextlib.suppress(OSError):
                path.replace(aside)
            sweep_damaged(_dir(profile))
            write_json(path, {"state": "stopped", "stoppedAt": iso(), "stopReason": reason or REQUESTED,
                              "stopMethod": RECORD_UNREADABLE, "damagedRecord": aside.name})
    if current.get("state") == UNKNOWN:
        from . import ledger

        ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                      reason=reason or REQUESTED, method=RECORD_UNREADABLE)
        return {"name": name, "state": "stopped", "changed": True, "exited": None, "stopFile": True,
                "stopReason": reason or REQUESTED, "damagedRecord": aside.name, "error": current.get("error")}
    if current.get("state") not in ("running", STARTING, "dead"):
        return {"name": name, "state": current.get("state", "none"), "changed": False, "exited": True}
    terminated = False

    def record() -> dict:
        # Re-read each time: a supervisor that started only now records its own pid (record_self).
        try:
            data = read_json(_state_path(profile, name), default=None)
        except GcError:
            data = None
        return data if isinstance(data, dict) else current

    def alive() -> list[tuple[int, str | None]]:
        return _alive_processes(record())

    def running() -> bool:
        # A systemd service that has not recorded its pid yet is its unit.
        data = record()
        return bool(_alive_processes(data)) or _unit_up(data)

    def wait_for_exit() -> bool:
        deadline = time.monotonic() + STOP_WAIT
        while time.monotonic() < deadline and running():
            time.sleep(0.25)
        return not running()

    if current["state"] in LIVE:
        if not wait_for_exit():
            # The supervisor's own pid first: terminating only a trampoline or bootstrap in front of it
            # would leave it running. Its launcher too, until it has recorded itself; and its systemd unit.
            for pid, started in alive():
                terminated = _terminate(pid, started) or terminated
            if _unit_up(record()):
                from .spawn import stop_unit

                terminated = stop_unit(record()["unit"]) or terminated
            if not wait_for_exit():
                # One that recorded itself only while its launcher was being terminated; on POSIX, one still
                # in a cycle (an exec waits up to minutes; SIGTERM is handled between cycles): it is provably
                # ours, so end it now.
                for pid, started in alive():
                    terminated = _terminate(pid, started, force=True) or terminated
                wait_for_exit()
    exited: bool | None = not running()
    skipped = [{"pid": pid, "cause": "start_time_unverified"} for pid, started in alive()
               if started in (None, "unknown")]
    method = TERMINATED if terminated else SKIPPED if skipped else DEAD
    with locked(_lock_path(profile, name)):  # the supervisor may be writing its own stop right now
        final = read_json(_state_path(profile, name), default={}) or {}
        if final.get("state") == STARTING and not terminated and not final.get("spawn"):
            # Its spawn is still under way (or its start died): the supervisor, if it ever runs, finds this
            # record stopped and exits. The start records itself and this stop in the ledger once it returns.
            # (A start that has returned, `spawn` written, already recorded keepalive.start: closed here.)
            method = WHILE_STARTING
        recorded_here = final.get("state") != "stopped"
        if recorded_here:
            # The supervisor was dead or had to be terminated: record the stop here, with the same reason.
            final.update(state="stopped", stoppedAt=iso(), stopMethod=method,
                         stopReason=reason or (REQUESTED if method in (WHILE_STARTING, SKIPPED) else method))
            write_json(_state_path(profile, name), final)
    if recorded_here and method != WHILE_STARTING:
        ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                      reason=final["stopReason"], method=method)
    with contextlib.suppress(FileNotFoundError):
        _stop_path(profile, name).unlink()
    answer = {"name": name, "state": "stopped", "terminated": terminated, "exited": exited, "changed": True,
              "stopReason": stop_reason(final.get("stopReason"))}
    if skipped:
        answer["skipped"] = skipped
    if method == WHILE_STARTING:
        # Nothing of it ran yet to have exited: its supervisor, if it ever runs, finds the record stopped.
        answer.update(exited=None, method=WHILE_STARTING)
    return answer


# Records set aside as `NAME.json.damaged-STAMP-ID` are kept this long (days), for a look at what broke them.
DAMAGED_KEEP_DAYS = 30


def sweep_damaged(directory: Path, *, keep_days: float = DAMAGED_KEEP_DAYS) -> int:
    """Remove set-aside damaged records older than `keep_days`. Returns how many."""
    removed = 0
    cutoff = time.time() - keep_days * 86400
    try:
        found = list(Path(directory).glob("*.json.damaged-*"))
    except OSError:
        return 0
    for path in found:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            pass
    return removed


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


def _why_not_mine(profile: Profile, name: str, pid: int, token: str | None, *, running: bool = False) -> str | None:
    """Why NAME's record is not (or, `running`: no longer) this supervisor's to run; None when it is."""
    try:
        current = read_json(_state_path(profile, name), default=None)
    except GcError as error:
        # Once running, a damaged record is no takeover: `stop` leaves a stop file, which ends it.
        return None if running else f"its record does not parse ({error.message})"
    if not running:
        return not_mine(current, pid, token, stop_file=_stop_path(profile, name).exists()) or "unknown"
    state = current.get("state") if isinstance(current, dict) else None
    if state != "running":
        return f"the record is {state or 'gone'}"
    if current.get("pidFrom") == "supervisor" and current.get("pid") != pid:
        return f"supervisor {current.get('pid')} took over the record"
    if token is not None and current.get("spawnToken") not in (None, token):
        return "a later start owns the record"
    return None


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
                row = {"name": name, "resumed": False, "skipped": MAX_HOURS, "deadlineAt": iso(ends)}
                if current.get("releaseAtEnd") and current.get("state") == "dead":
                    # It died before its deadline and so never released the runtime it was told to: do it now.
                    from .output import Output
                    from .runtimes import release_by_name

                    row["release"] = release_by_name(profile, name, out or Output(quiet=True))
                rows.append(row)
                continue
            # An interval above MAX_INTERVAL (from before the cap) would be refused: it never kept the runtime.
            status_ = start(profile, name,
                            interval_minutes=min(float(current.get("intervalMinutes") or 20), MAX_INTERVAL),
                            mode=current.get("mode") or "exec",
                            max_hours=min(left, 168.0) if left is not None else float(current.get("maxHours") or 24),
                            experiment=current.get("experiment"), deadline_at=ends,
                            release_at_end=bool(current.get("releaseAtEnd")),
                            drive_token=bool(current.get("driveToken")))
            rows.append({**status_, "resumed": True})
        except GcError as error:
            rows.append({"name": name, "resumed": False, "error": error.as_dict()})
        except Exception as error:  # noqa: BLE001 (one broken supervisor must not cost the others theirs)
            rows.append({"name": name, "resumed": False,
                         "error": {"reason": "internal", "message": f"{type(error).__name__}: {error}"}})
    return rows


# ---- the supervisor --------------------------------------------------------------------------

def _refresh_drive_token(profile: Profile, name: str, fields: dict) -> str:
    """--drive-token: a fresh drive.file token on the runtime whenever the one there has less than
    DRIVE_TOKEN_MARGIN left (or none is known). Returns a note for the log; a failure is noted, never fatal."""
    try:
        current = read_json(_state_path(profile, name), default={}) or {}
    except GcError:
        current = {}
    from .ledger import parse_at

    at = parse_at(current.get("driveTokenExpiresAt"))
    if at is not None and at - datetime.now(timezone.utc) > DRIVE_TOKEN_MARGIN:
        return "drive token fresh"
    try:
        from .drive import push_token

        pushed = push_token(profile, name)
    except GcError as error:
        fields["lastDriveTokenErrorAt"] = iso()
        return f"drive token error {error.reason}: {error.message}"
    except Exception as error:  # noqa: BLE001 (the supervisor must outlive one bad cycle)
        fields["lastDriveTokenErrorAt"] = iso()
        return f"drive token error {type(error).__name__}: {error}"
    fields["driveTokenExpiresAt"] = pushed.get("expiresAt")
    return f"drive token renewed until {pushed.get('expiresAt')}"


def run(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float,
        endpoint: str | None = None, spawn_token: str | None = None, release_at_end: bool = False,
        drive_token: bool = False) -> int:
    """The supervisor loop (runs detached; output goes to the .log file).

    It keeps `endpoint` alive (none given: the runtime NAME's session names at the first cycle). It runs only
    while NAME's record is its own (record_self, with `spawn_token` from the start that spawned it), and checks
    that before every cycle: a record stopped, or taken by a later start, ends it without a word in the record.

    Each cycle asks Colab's listing about the runtime first, but acts only on a positive answer: one
    two signals agree is gone stops the supervisor (runtime_gone). A listing that cannot be read (an
    OAuth refresh or listing error, a changed schema, an empty listing the meter cannot confirm) is
    "unknown": the no-op still runs, on the stored proxy token if it cannot be refreshed, and only
    the no-op's own failure makes a failed cycle. A sessions.json that does not parse (nor its
    gc_profile's copy) is unknown too, never taken for NAME's removal: the no-op then runs through the listing's
    proxy URL and token for the bound endpoint (a good cycle if it runs), and a cycle that cannot send
    it is retried after RETRY_MINUTES without counting towards giving up.

    It records itself first, before it loads the code its cycles use (load_cycle_code): on a cold start
    (the first after a pull, compiling under a virus scan) that can take longer than `start` waits.
    """
    from .errors import redact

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
    me = (os.getpid(), process_started(os.getpid()))
    if record_self(profile, name, *me, token=spawn_token, loading=True) is None:
        log(f"not starting: {_why_not_mine(profile, name, me[0], spawn_token)}")
        return 0
    try:
        load_cycle_code()
    except Exception as error:  # noqa: BLE001 (a dependency a pull added, not synced yet: said, and recorded)
        log(f"stopping: {START_FAILED}: could not load its code ({type(error).__name__}: {error}); run any "
            "launcher once (it syncs), then keepalive start again")
        update(state="stopped", stoppedAt=iso(), stopReason=START_FAILED, stopMethod="supervisor")
        with contextlib.suppress(Exception):
            from . import ledger

            ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                          reason=START_FAILED)
        return 2
    update(codeLoaded=True)  # what `start` waits for (with its record): it has started
    from . import kernel, ledger
    from .colab import api_for
    from .compat import read_sessions
    from .runtimes import UNCONFIRMED, _liveness, _store, forget_gone, judge_gone, no_second_signal

    log(f"keep-alive for {profile.name}/{name} ({endpoint or 'its session'}): every {interval_minutes:g} min, "
        f"mode={mode}, pid {os.getpid()}, console window: {console_attached()}")
    while True:
        if time.monotonic() >= deadline:
            reason = MAX_HOURS
            break
        if stop_requested():
            reason = requested_reason()
            break
        why = _why_not_mine(profile, name, me[0], spawn_token, running=True)
        if why:
            log(f"exiting: {why}")
            return 0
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
            log("sessions.json (and gc_profile's copy of it) does not parse; " + note + ("" if ok else ": cycle unknown, retrying"))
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
                    listed = api.refresh_proxy(session.endpoint, url=session.url)
                    if listed is not None:
                        # Kept fresh without an exec (--mode ping): the proxy check needs a live token.
                        kernel.remember_proxy(_store(profile), name, session, listed)
                    else:
                        verdict = judge_gone(api, profile, _liveness(session))
                        gone = verdict is True
                        if verdict == UNCONFIRMED:
                            notes.append("missing (unconfirmed): listing lacks the runtime and the meter agrees, "
                                         "once; gone if a check at least 3 min later still misses it")
                        elif not gone:
                            notes.append("listing lacks the runtime but it still answers" if verdict is False
                                         else f"listing lacks the runtime and {no_second_signal(api)}")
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
            # A join whose key gc_profile did not mint stays open (here and at the exec below): the next ps, or a
            # down of this runtime, closes it and warns about it, once.
            forget_gone(profile, name, session.endpoint, note="seen by keep-alive", defer_unminted=True)
            break
        if effective_mode in ("exec", "both"):
            try:
                # Only on the runtime checked above: `up NAME` may have replaced it since.
                result = kernel.execute(profile, name, "pass", timeout=120, prelude=False, history=False,
                                        endpoint=endpoint, defer_unminted=True)
                notes.append(f"exec exit {result.exit_code}")
                if result.exit_code == 0:
                    fields["lastExecOkAt"] = iso()
                    kernel_ok = True
                    if drive_token:
                        notes.append(_refresh_drive_token(profile, name, fields))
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
    if reason == MAX_HOURS and release_at_end:
        # Cost control: past --max-hours the runtime would bill on, idle, until Colab's reclaim about 3 h later.
        # The record says stopped first, so the release's own keep-alive stop finds nothing to wait for.
        from .output import Output
        from .runtimes import release_by_name

        log(f"--release-at-end: releasing {name}")
        released = release_by_name(profile, name, Output(quiet=True))
        log(f"release: {redact(released)}")
        update(releasedAtEnd=released.get("released"), releaseAtEndAt=iso())
    return 0
