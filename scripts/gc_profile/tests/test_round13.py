"""Audit round 13 (N1 = round 13, finding 1), offline.

The official CLI is stood in for as in test_round12.py: its own plain StateStore on the profile's sessions.json,
inside a real SessionsGuard.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gcprofile import cli, fsutil, kernel, keepalive, ledger, runtimes, sessionstore
from gcprofile.config import sessions_path
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, colab, created, events, listing, profile, session  # noqa: F401
from test_round12 import (_entry, _gc, _gc_data, _names, _official_store, _plain, official_cli,  # noqa: F401
                          signed_in)


def _store():
    return runtimes._store(profile())


def _endpoints() -> dict:
    return {name: state.endpoint for name, state in runtimes._local_sessions(profile()).items()}


def _state(name, endpoint, token="T"):
    from colab_cli.state import SessionState

    return SessionState(**_entry(name, endpoint, token))


# ---- N1: a stale write-back of the official CLI never resurrects a released runtime -------------------------------

def test_ledger_new_sessions_never_records_a_released_runtime_as_created(colab, signed_in, monkeypatch):  # N1
    session("dev", "m-s-1")

    def body(argv):
        created("m-f1", name="y")
        session("y", "m-f1")                   # a parallel up
        stale = _official_store().get("y")
        _store().remove_if("y", "m-f1")        # a parallel down
        ledger.record("runtime.release", profile="alpha", name="y", endpoint="m-f1", key="m-f1")
        _official_store().add(stale)           # the official CLI's stale write-back

    official_cli(monkeypatch, body)
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert _names() == {"dev"}
    assert not [e for e in events("runtime.create") if e.get("purpose") == "colab"]
    # And the filter itself, should a released endpoint ever reach a session gc_profile did not write.
    data = _gc_data()
    data["sessions"]["y"] = _entry("y", "m-f1")
    _gc().write_text(json.dumps(data), encoding="utf-8")
    assert runtimes.ledger_new_sessions(profile(), {"m-s-1"}, "sessions") == []


# ---- N2: ps stops a supervisor only when it is bound to the gone runtime ----------------------------------------

def test_ps_never_stops_the_supervisor_of_the_runtime_that_took_the_name(colab, run_cli, monkeypatch):  # N2
    colab["alpha"].live = []
    session("dev", "m-s-1")
    bound = {"endpoint": None}
    stopped = []
    monkeypatch.setattr(keepalive, "status", lambda p, name: {"name": name, "state": "running" if bound["endpoint"]
                                                                else "none", "endpoint": bound["endpoint"]})
    monkeypatch.setattr(keepalive, "stop", lambda p, name, reason=None: stopped.append((name, reason)) or {})

    def gone(**kwargs):
        # Between ps's read and its prune: `up dev` replaced the runtime, and its supervisor watches the new one.
        session("dev", "m-s-2")
        bound["endpoint"] = "m-s-2"
        return "proxy"

    colab["alpha"].gone_signal = gone
    run_cli("ps", json_out=True)
    assert stopped == [] and _endpoints() == {"dev": "m-s-2"}
    # Bound to the gone runtime (or to none, while NAME still names it): stopped (a dead one: a live one
    # watching it is its owner, which records the end itself).
    session("w2", "m-s-3")
    session("w3", "m-s-4")
    colab["alpha"].gone_signal = lambda **kwargs: "proxy"
    monkeypatch.setattr(keepalive, "status", lambda p, name: {"name": name, "state": "dead", "endpoint":
                                                                {"w2": "m-s-3", "dev": "m-s-2"}.get(name)})
    colab["alpha"].live = [listing("m-s-2")]
    run_cli("ps", json_out=True)
    assert sorted(stopped) == [("w2", keepalive.RUNTIME_GONE), ("w3", keepalive.RUNTIME_GONE)]
    assert runtimes.stop_bound_supervisor(profile(), "dev", "m-s-9", reason="x") is None


# ---- N3, round 14: a systemd user service only with lingering, else a new session ------------------------------

FAKE_SYSTEMD_RUN = r'''
import json, os, subprocess, sys, time
args = sys.argv[1:]
with open(os.environ["FAKE_SYSTEMD_MARKER"], "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")
time.sleep(float(os.environ.get("FAKE_SYSTEMD_DELAY") or 0))
if os.environ.get("FAKE_SYSTEMD_FAIL"):
    sys.stderr.write("Failed to connect to bus: No medium found\n")
    sys.exit(1)
# As the user manager would: the service gets only the variables named by --setenv, appends its output to the
# log, runs in its working directory, and systemd-run returns once it is started.
options = args[:args.index("--")]
env = {name: os.environ[name] for name in (o.split("=", 1)[1] for o in options if o.startswith("--setenv="))
       if name in os.environ}
log = next(o.split("append:", 1)[1] for o in options if o.startswith("--property=StandardOutput=append:"))
cwd = next(o.split("=", 1)[1] for o in options if o.startswith("--working-directory="))
with open(log, "a") as out:
    subprocess.Popen(args[args.index("--") + 1:], env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
'''

FAKE_LOGINCTL = r'''
import os, sys
args = sys.argv[1:]
if args[:1] == ["show-user"] and os.environ.get("FAKE_LINGER"):
    print("Linger=" + os.environ["FAKE_LINGER"])
else:
    sys.exit(1)
'''


def _stand_in(bin_dir: Path, name: str, source: str) -> None:
    """A stand-in command on PATH (a .cmd beside a POSIX script, so both kinds of host find it)."""
    (bin_dir / f"fake_{name}.py").write_text(source, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / f"{name}.cmd").write_bytes(f'@"{sys.executable}" "%~dp0fake_{name}.py" %*\r\n'.encode())
    script = bin_dir / name
    script.write_bytes(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / f"fake_{name}.py"}" "$@"\n'.encode())
    script.chmod(0o755)


@pytest.fixture
def systemd(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stand_in(bin_dir, "systemd-run", FAKE_SYSTEMD_RUN)
    _stand_in(bin_dir, "loginctl", FAKE_LOGINCTL)
    # A systemctl that cannot say (as where the user manager is not reached): a service's exit is unknown here,
    # on any host (round 17's stand-in answers for its units: tests/test_round17.py).
    _stand_in(bin_dir, "systemctl", "import sys; sys.exit(1)\n")
    return {"bin": bin_dir, "marker": tmp_path / "systemd-run.jsonl"}


UNIT = "gc-ka-alpha-dev-0123abcd"


def _spawn(tmp_path, systemd, *, exit_code=0, ready=None, unit=UNIT, **fake):
    from gcprofile import spawn

    ran = tmp_path / "ran.txt"
    job = tmp_path / "job.py"
    job.write_text(f"open({str(ran)!r}, 'a').write('ran\\n')\nraise SystemExit({exit_code})\n", encoding="utf-8")
    env = {**os.environ, "PATH": str(systemd["bin"]) + os.pathsep + os.environ["PATH"],
           "FAKE_SYSTEMD_MARKER": str(systemd["marker"]), **fake}
    log = tmp_path / "dev.log"
    result = spawn._spawn_posix([sys.executable, str(job)], log,
                                {"stdin": subprocess.DEVNULL, "close_fds": True, "env": env, "cwd": str(tmp_path)},
                                unit=unit, ready=ready)
    deadline = time.monotonic() + 60
    while not ran.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    calls = [json.loads(line) for line in systemd["marker"].read_text(encoding="utf-8").splitlines()] \
        if systemd["marker"].exists() else []
    return result, ran.read_text() if ran.exists() else "", calls, log.read_text(encoding="utf-8")


@pytest.mark.parametrize("linger, unit, path", [
    ("yes", UNIT, "systemd_service"),  # lingering: the user manager outlives every logout, KillUserProcesses=yes too
    ("no", UNIT, "detached"),          # without it the manager stops at the last logout: a new session
    (None, UNIT, "detached"),          # loginctl cannot say
    ("yes", None, "detached"),         # no unit named
], ids=["linger", "no-linger", "unknown", "no-unit"])
def test_a_posix_spawn_takes_a_service_only_with_lingering(tmp_path, systemd, linger, unit, path):  # round 14
    result, ran, calls, log = _spawn(tmp_path, systemd, unit=unit, **({"FAKE_LINGER": linger} if linger else {}))
    assert result["path"] == path and ran == "ran\n"  # once, either way
    if path == "detached":
        assert calls == []
        return
    [call] = calls
    assert call[:5] == ["--user", "--quiet", "--collect", f"--unit={UNIT}",
                        f"--property=StandardOutput=append:{tmp_path / 'dev.log'}"]
    assert result["pid"] is None  # the supervisor records its own
    # Its environment by name only: no value on a command line.
    setenv = [option for option in call if option.startswith("--setenv=")]
    assert "--setenv=FAKE_SYSTEMD_MARKER" in setenv and all(o.count("=") == 1 for o in setenv)


@pytest.mark.parametrize("delay", ["0", "1.5"], ids=["early", "late"])
def test_a_failing_systemd_run_falls_back_to_a_new_session_however_late(tmp_path, systemd, delay):  # N3
    result, ran, calls, log = _spawn(tmp_path, systemd, FAKE_LINGER="yes", FAKE_SYSTEMD_FAIL="1",
                                     FAKE_SYSTEMD_DELAY=delay)
    assert result["path"] == "detached" and ran == "ran\n" and len(calls) == 1
    assert "starting in a new session instead" in log


@pytest.mark.parametrize("linger", ["no", "yes"], ids=["new-session", "service"])
def test_a_supervisor_that_never_says_it_started_is_a_failed_start(tmp_path, systemd, monkeypatch, linger):  # O7
    from gcprofile import spawn

    monkeypatch.setattr(spawn, "READY_SECONDS", 2.0)
    result, ran, calls, _log = _spawn(tmp_path, systemd, exit_code=3, ready=lambda: False, FAKE_LINGER=linger)
    assert ran == "ran\n" and len(calls) == (1 if linger == "yes" else 0)  # never started a second time
    # A new session's exit is seen; a service's only through systemctl (round 17), which cannot say here: its
    # silence is no failure (round 16, R5), only a warning that it is still starting.
    if linger == "no":
        assert "exited (code 3)" in result["failed"]
    else:
        assert "failed" not in result and "still starting" in result["starting"]
    readied = []
    result, _ran, _calls, _log = _spawn(tmp_path, systemd, ready=lambda: readied.append(1) or True, FAKE_LINGER=linger)
    assert "failed" not in result and readied


def test_a_failed_supervisor_start_is_keepalive_start_failed(colab, monkeypatch, run_cli):  # O7
    from gcprofile import spawn

    session("dev", "m-s-1")
    monkeypatch.setattr(spawn, "spawn_detached", lambda argv, **kwargs: {
        "pid": 4000001, "path": "detached", "failed": "it exited (code 1) before it said it started"})
    code, _, _, data = run_cli("keepalive", "start", "dev", json_out=True)
    assert code == 1 and data["error"]["reason"] == "keepalive_start_failed"
    assert "dev.log" in data["error"]["hint"]
    state = keepalive.status(profile(), "dev")
    assert state["state"] == "stopped" and state["stopReason"] == keepalive.START_FAILED
    assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]


def test_the_spawn_allowlist_passes_the_user_bus():  # N3
    from gcprofile import spawn

    env = spawn.allowed_env({"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
                             "XDG_RUNTIME_DIR": "/run/user/1000"})
    assert set(env) == {"DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"}


@pytest.mark.parametrize("linger, state", [("no", "warn"), ("yes", "ok")])
def test_doctor_says_whether_supervisors_outlive_a_logout(tmp_path, systemd, monkeypatch, run_cli, two_profiles,
                                                          linger, state):  # N3, O13
    monkeypatch.setattr("gcprofile.doctor.platform.system", lambda: "Linux")
    monkeypatch.setenv("PATH", str(systemd["bin"]) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_LINGER", linger)
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in data["checks"] if c["check"] == "logout")
    assert check["state"] == state
    if linger == "no":
        assert "KillUserProcesses=no" in check["detail"] and "systemd's own default is yes" in check["detail"]


# ---- N4 / N7: the backup of an older gc_profile -----------------------------------------------------------------

def test_a_backup_an_older_gc_profile_recreates_is_removed_and_never_read(colab, run_cli):  # N7
    session("dev", "m-s-1")
    backup = Path(str(sessions_path("alpha")) + ".bak")
    backup.write_text(json.dumps({"dev": _entry("dev", "m-s-1"), "old": _entry("old", "m-old")}), encoding="utf-8")
    assert _names() == {"dev"}  # never read while sessions.gc.json parses
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in data["checks"] if c["check"] == "session store alpha")
    assert check["state"] == "warn" and "sessions.json.bak" in check["detail"]
    session("w2", "m-s-2")
    assert not backup.exists()  # the next write removes it, whatever the source


# ---- N5: a write of gc_profile's copy that Windows keeps refusing --------------------------------------------------

def _refuse_replacing(monkeypatch, times):
    """os.replace onto sessions.gc.json raises PermissionError `times` times (None: always)."""
    real = os.replace
    count = {"n": 0}

    def replace(source, target, *args, **kwargs):
        if str(target).endswith("sessions.gc.json") and (times is None or count["n"] < times):
            count["n"] += 1
            raise PermissionError(13, "The process cannot access the file because it is being used")
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return count


def test_a_long_held_own_copy_is_retried_past_the_rename_retries(colab, monkeypatch):  # N5
    session("dev", "m-s-1")
    count = _refuse_replacing(monkeypatch, 15)  # more than atomic_write's own ten tries
    session("w2", "m-s-2")
    assert count["n"] == 15 and _names() == {"dev", "w2"}


def test_a_write_refused_for_good_is_sessions_write_failed(colab, monkeypatch):  # N5
    session("dev", "m-s-1")
    monkeypatch.setattr(sessionstore, "WRITE_RETRY_SECONDS", 0.2)
    _refuse_replacing(monkeypatch, None)
    with pytest.raises(GcError) as caught:
        session("w2", "m-s-2")
    assert caught.value.reason == "sessions_write_failed"


def test_up_whose_session_cannot_be_saved_leaves_the_runtime_in_the_ledger_for_repair(colab, run_cli,
                                                                                       monkeypatch):  # N5
    monkeypatch.setattr(sessionstore, "WRITE_RETRY_SECONDS", 0.2)
    session("dev", "m-s-1")
    colab["alpha"].live = [listing("m-s-1")]
    real_replace, real_sleep = os.replace, time.sleep
    _refuse_replacing(monkeypatch, None)
    code, _, _, data = run_cli("up", "w2", json_out=True)
    monkeypatch.setattr(os, "replace", real_replace)
    monkeypatch.setattr(time, "sleep", real_sleep)
    endpoint = colab["alpha"].assigned[0]
    assert code == 1 and data["error"]["reason"] == "sessions_write_failed"
    assert "ps --repair" in data["error"]["hint"] and data["error"]["details"]["endpoint"] == endpoint
    assert any(i.get("endpoint") == endpoint and i.get("name") == "w2" for i in ledger.open_items())
    assert colab["alpha"].unassigned == [] and "w2" not in _names()
    code, _, _, data = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and _endpoints()["w2"] == endpoint


def test_a_guard_that_cannot_reconcile_keeps_the_official_clis_exit_code(colab, signed_in, monkeypatch, capsys):
    # N5
    session("dev", "m-s-1")
    official_cli(monkeypatch, lambda argv: 3)

    def broken(self, handed):
        raise PermissionError(13, "held open")

    monkeypatch.setattr(sessionstore.store_class(), "end_passthrough", broken)
    assert cli.main(["colab", "--", "sessions"]) == 3
    assert "could not read" in capsys.readouterr().err


# ---- N6: a release removes NAME only while it names that runtime -------------------------------------------------

def test_a_release_never_removes_the_runtime_that_took_the_name_meanwhile(colab, run_cli, monkeypatch):  # N6
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    real = runtimes.release_tracked

    def release(api, p, endpoint, **kwargs):
        result = real(api, p, endpoint, **kwargs)
        session("dev", "m-s-2")  # `up dev` (after a parallel prune) took the name while the release ran
        return result

    monkeypatch.setattr(runtimes, "release_tracked", release)
    code, _, _, _ = run_cli("down", "dev", json_out=True)
    assert code == 0 and _endpoints() == {"dev": "m-s-2"}
    assert _store().remove_if("dev", "m-s-1") is False and _endpoints() == {"dev": "m-s-2"}
    runtimes.forget_gone(profile(), "dev", "m-s-1", note="test")
    assert _endpoints() == {"dev": "m-s-2"}
    assert _store().remove_if("dev", "m-s-2") is True and _endpoints() == {}


def test_a_stale_session_update_lands_on_no_other_runtime_and_brings_none_back(colab):  # N6
    session("dev", "m-s-1")
    store = _store()
    session("dev", "m-s-2")  # replaced between the read and the write
    assert kernel._update(store, "dev", endpoint="m-s-1", token="T-old") is None
    assert runtimes._local_sessions(profile())["dev"].token == "T"
    _store().remove_if("dev", "m-s-2")
    assert kernel._update(store, "dev", endpoint="m-s-2", running=None) is None and _names() == set()


# ---- N8: a torn write after a command that may assign ------------------------------------------------------------

def test_a_runtime_started_by_a_cut_short_official_cli_is_recorded_unnamed(colab, signed_in, monkeypatch, capsys,
                                                                           run_cli):  # N8
    colab["alpha"].live = [listing("m-s-1"), listing("m-old")]
    session("dev", "m-s-1")
    session("old", "m-old")
    ledger.record("runtime.release", profile="alpha", name="old", endpoint="m-old", key="m-old")
    _store().remove_if("old", "m-old")  # released (Colab still lists it a moment longer)

    def body(argv):
        colab["alpha"].live.append(listing("m-s-9"))  # the runtime `colab run` got...
        sessions_path("alpha").write_text("", encoding="utf-8")  # ...and its write, cut short
        return 130

    official_cli(monkeypatch, body)
    assert cli.main(["colab", "--", "run", "x.py"]) == 130
    err = capsys.readouterr().err
    recorded = [e for e in events("runtime.create") if e.get("purpose") == "passthrough"]
    assert [e["endpoint"] for e in recorded] == ["m-s-9"] and recorded[0].get("name") is None
    assert recorded[0]["unconfirmed"] is True and "adopt" in err and "m-s-9" in err
    assert _names() == {"dev"}
    # `down --all` leaves it to `adopt` (a browser's runtime would look the same); naming it makes it ours.
    code, _, _, data = run_cli("down", "--all", json_out=True)
    assert "m-s-9" in data["skippedForeign"] and "m-s-9" not in colab["alpha"].unassigned


def test_a_cut_short_write_with_no_listing_only_warns(colab, signed_in, monkeypatch, capsys):  # N8
    session("dev", "m-s-1")
    colab["alpha"].listing_error = GcError("network", "offline")
    official_cli(monkeypatch, lambda argv: sessions_path("alpha").write_text("", encoding="utf-8") or 1)
    assert cli.main(["colab", "--", "run", "x.py"]) == 1
    assert "could not list" in capsys.readouterr().err
    assert not [e for e in events("runtime.create") if e.get("purpose") == "passthrough"]


# ---- N9: stop during a start ----------------------------------------------------------------------------------------

def test_a_stop_while_starting_says_nothing_exited_yet(colab, monkeypatch):  # N9
    from gcprofile import spawn

    session("dev", "m-s-1")
    seen = {}

    def slow_spawn(argv, **kwargs):
        seen["stop"] = keepalive.stop(profile(), "dev", reason="requested")
        return {"pid": os.getpid(), "path": "detached"}

    monkeypatch.setattr(spawn, "spawn_detached", slow_spawn)
    keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert seen["stop"]["exited"] is None and seen["stop"]["method"] == "while_starting"


# ---- N13: leftover temporary files go ------------------------------------------------------------------------

def test_leftover_temporary_session_files_are_swept(colab):  # N13
    session("dev", "m-s-1")
    folder = sessions_path("alpha").parent
    old, fresh = folder / ".sessions.gc.json.abc.tmp", folder / ".sessions.json.def.tmp"
    for path in (old, fresh):
        path.write_text('{"token": "T"}', encoding="utf-8")
    stale = time.time() - sessionstore.TEMP_MAX_AGE - 60
    os.utime(old, (stale, stale))
    _store().transact()
    assert not old.exists() and fresh.exists()


# ---- N14: doctor on the session store and uv ----------------------------------------------------------------------

def test_doctor_finds_uv_where_the_sh_launcher_does(tmp_path, monkeypatch):  # N14
    from gcprofile import doctor

    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    uv = home / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    uv.write_bytes(b"#!/bin/sh\n")
    uv.chmod(0o755)
    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **k: None)
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))  # no uv on PATH (find_tool looks there itself)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("XDG_BIN_HOME", raising=False)
    assert doctor.find_uv() == (str(uv), "fallback")
    check = next(c for c in doctor._host_checks() if c["check"] == "uv")
    assert check["state"] == "ok" and "not on PATH" in check["detail"]
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    (xdg / uv.name).write_bytes(b"#!/bin/sh\n")
    (xdg / uv.name).chmod(0o755)
    monkeypatch.setenv("XDG_BIN_HOME", str(xdg))
    assert doctor.find_uv() == (str(xdg / uv.name), "fallback")
    uv.unlink()
    (xdg / uv.name).unlink()
    assert doctor.find_uv() == (None, None)


# ---- N15: damaged records set aside never overwrite each other --------------------------------------------------

def test_damaged_records_set_aside_are_unique_and_swept_after_thirty_days(colab, monkeypatch):  # N15
    monkeypatch.setattr(keepalive, "stamp", lambda *a: "20261209T000000Z")  # the same second, twice
    folder = keepalive._dir(profile())
    old = folder / "gone.json.damaged-20261001T000000Z"
    old.write_text("{", encoding="utf-8")
    ancient = time.time() - 31 * 86400
    os.utime(old, (ancient, ancient))
    asides = []
    for content in ('{"state": "running", "pid', '{"state": "starting'):
        keepalive._state_path(profile(), "dev").write_text(content, encoding="utf-8")
        asides.append(keepalive.stop(profile(), "dev")["damagedRecord"])
    assert len(set(asides)) == 2
    assert [(folder / a).read_text(encoding="utf-8") for a in asides] == ['{"state": "running", "pid',
                                                                         '{"state": "starting']
    assert not old.exists()
