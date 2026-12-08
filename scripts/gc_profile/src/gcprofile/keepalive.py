"""A detached supervisor per runtime that keeps Colab from reclaiming it idle.

Two signals, either or both (`--mode`):
  ping - GET /tun/m/<endpoint>/keep-alive/ (what the Colab web UI sends);
  exec - a one-line kernel execution, since the backend judges liveness by
         kernel activity and SSH or tunnel traffic alone does not count.

The supervisor stops by itself when the runtime is gone, after repeated
failures, or after --max-hours, and every start and stop is in the ledger.
State lives in <profile>/keepalive/<name>.json and its log beside it.
"""

from __future__ import annotations

import contextlib
import json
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


def _dir(profile: Profile) -> Path:
    path = profile_dir(profile.name) / "keepalive"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_path(profile: Profile, name: str) -> Path:
    return _dir(profile) / f"{name}.json"


def _log_path(profile: Profile, name: str) -> Path:
    return _dir(profile) / f"{name}.log"


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def status(profile: Profile, name: str | None) -> dict:
    if not name:
        return {"state": "none"}
    data = read_json(_state_path(profile, name), default=None)
    if not isinstance(data, dict):
        return {"name": name, "state": "none"}
    running = data.get("state") == "running" and _alive(data.get("pid"))
    if data.get("state") == "running" and not running:
        data["state"] = "dead"
    return {"name": name, **data}


def all_status(profile: Profile) -> list[dict]:
    return [status(profile, p.stem) for p in sorted(_dir(profile).glob("*.json"))]


def start(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float) -> dict:
    from . import ledger

    current = status(profile, name)
    if current.get("state") == "running":
        return {**current, "changed": False}
    if not 1 <= interval_minutes <= 240:
        raise GcError("bad_interval", "--interval must be between 1 and 240 minutes.", exit_code=2)
    argv = [sys.executable, "-m", "gcprofile", "-p", profile.name, "-q", "keepalive", "run", name,
            "--interval", str(interval_minutes), "--mode", mode, "--max-hours", str(max_hours)]
    log = open(_log_path(profile, name), "a", encoding="utf-8")
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "close_fds": True}
    if os.name == "nt":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.CREATE_NO_WINDOW)
        try:
            # Break away from the caller's job so closing the terminal (or an
            # agent's sandbox job) does not kill the supervisor.
            process = subprocess.Popen(argv, creationflags=flags | 0x01000000, **kwargs)
        except OSError:
            process = subprocess.Popen(argv, creationflags=flags, **kwargs)
    else:
        process = subprocess.Popen(argv, start_new_session=True, **kwargs)
    log.close()
    state = {"state": "running", "pid": process.pid, "startedAt": iso(), "intervalMinutes": interval_minutes,
             "mode": mode, "maxHours": max_hours, "pings": 0, "failures": 0}
    write_json(_state_path(profile, name), state)
    ledger.record("keepalive.start", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                  keepalivePid=process.pid, intervalMinutes=interval_minutes, mode=mode)
    return {"name": name, **state, "changed": True}


def stop(profile: Profile, name: str, *, quiet: bool = False) -> dict:
    from . import ledger

    current = status(profile, name)
    pid = current.get("pid")
    stopped = False
    if current.get("state") == "running" and pid:
        with contextlib.suppress(OSError):
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            else:
                os.kill(int(pid), signal.SIGTERM)
            stopped = True
    if current.get("state") in ("running", "dead"):
        current["state"] = "stopped"
        current["stoppedAt"] = iso()
        write_json(_state_path(profile, name), {k: v for k, v in current.items() if k != "name"})
        ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}",
                      reason="requested" if not quiet else "runtime released")
    return {"name": name, "state": current.get("state", "none"), "killed": stopped}


def _update(profile: Profile, name: str, **fields) -> None:
    path = _state_path(profile, name)
    data = read_json(path, default={}) or {}
    data.update(fields)
    write_json(path, data)


def run(profile: Profile, name: str, *, interval_minutes: float, mode: str, max_hours: float) -> int:
    """The supervisor loop (runs detached; output goes to the .log file)."""
    from . import kernel, ledger, oauth
    from .colab import ColabApi
    from .runtimes import _local_sessions

    deadline = time.monotonic() + max_hours * 3600
    failures = 0
    pings = 0
    reason = "max_hours"

    def log(message: str) -> None:
        print(f"{iso()} {message}", flush=True)

    stopping = {"flag": False}

    def on_signal(*_):
        stopping["flag"] = True

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, on_signal)
    log(f"keep-alive for {profile.name}/{name}: every {interval_minutes:g} min, mode={mode}")
    while time.monotonic() < deadline and not stopping["flag"]:
        state = _local_sessions(profile).get(name)
        if state is None:
            reason = "session_removed"
            break
        ok = False
        try:
            with ColabApi(oauth.load_credentials(profile)) as api:
                if not any(a.endpoint == state.endpoint for a in api.assignments()):
                    reason = "runtime_gone"
                    ledger.record("runtime.gone", profile=profile.name, name=name, endpoint=state.endpoint,
                                  key=state.endpoint, note="seen by keep-alive")
                    break
                if mode in ("ping", "both"):
                    code = api.keep_alive(state.endpoint)
                    log(f"ping {state.endpoint}: HTTP {code}")
                    ok = code < 400
            if mode in ("exec", "both"):
                result = kernel.execute(profile, name, "pass", timeout=120)
                log(f"exec: exit {result.exit_code}")
                ok = result.exit_code == 0 if mode == "exec" else (ok or result.exit_code == 0)
        except GcError as error:
            log(f"error: {error.reason}: {error.message}")
        except Exception as error:  # the supervisor must outlive one bad cycle
            log(f"error: {type(error).__name__}: {error}")
        pings += 1
        failures = 0 if ok else failures + 1
        _update(profile, name, pings=pings, failures=failures,
                **({"lastOkAt": iso()} if ok else {"lastErrorAt": iso()}))
        if failures >= MAX_FAILURES:
            reason = "too_many_failures"
            break
        slept = 0.0
        while slept < interval_minutes * 60 and not stopping["flag"]:
            time.sleep(min(5.0, interval_minutes * 60 - slept))
            slept += 5.0
    else:
        if stopping["flag"]:
            reason = "signal"
    log(f"stopping: {reason}")
    _update(profile, name, state="stopped", stoppedAt=iso(), stopReason=reason)
    if reason != "signal":
        ledger.record("keepalive.stop", profile=profile.name, name=name, key=f"{profile.name}/{name}", reason=reason)
    return 0
