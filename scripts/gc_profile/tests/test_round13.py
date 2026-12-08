"""Audit round 13 (N1 = round 13, finding 1), offline.

The official CLI is stood in for as in test_round12.py: its own plain StateStore on the profile's sessions.json,
inside a real SessionsGuard (or a journal opened by begin_passthrough, as the guard does).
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
from gcprofile.sessionstore import merge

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

def test_a_refresh_written_back_after_down_and_up_keeps_the_new_runtime(colab):  # N1, scenario A
    session("x", "m-e1")
    journal = _store().begin_passthrough(["ssh", "-s", "x"], require=True)  # a long pass-through
    stale = _official_store().get("x")       # the official CLI's get_session: read, then a network refresh...
    _store().remove_if("x", "m-e1")           # gc_profile down x (releases m-e1)
    session("x", "m-e2")                      # gc_profile up x: a new runtime under the name
    stale.token = "T-refreshed"
    _official_store().add(stale)              # ...and its write-back of the old x
    assert _endpoints() == {"x": "m-e2"}
    _store().end_passthrough(journal)
    assert _endpoints() == {"x": "m-e2"} and json.loads(sessions_path("alpha").read_text())["x"]["endpoint"] == "m-e2"
    assert "m-e1" in _gc_data()["tombstones"]


def test_a_write_back_after_down_does_not_bring_the_session_back(colab):  # N1, scenario B
    session("dev", "m-s-1")
    journal = _store().begin_passthrough(["status"], require=False)
    session("y", "m-f1")                      # a parallel up, after the official CLI was handed its sessions
    stale = _official_store().get("y")
    _store().remove_if("y", "m-f1")           # gc_profile down y
    _official_store().add(stale)              # the official CLI writes y back
    assert _endpoints() == {"dev": "m-s-1"}
    _store().end_passthrough(journal)
    assert _endpoints() == {"dev": "m-s-1"} and set(_plain()) == {"dev"}


def test_a_prune_by_name_after_a_replacement_keeps_the_new_runtime(colab):  # N1, scenario C
    session("z", "m-g1")
    journal = _store().begin_passthrough(["sessions"], require=False)
    _official_store().list()                  # sync_sessions reads, asks Colab...
    _store().remove_if("z", "m-g1")
    session("z", "m-g2")                      # gc_profile replaced z meanwhile
    _official_store().remove("z")             # ...and prunes the old z, by name
    assert _endpoints() == {"z": "m-g2"}
    _store().end_passthrough(journal)
    assert _endpoints() == {"z": "m-g2"}


def test_the_official_clis_own_changes_to_what_it_was_handed_are_still_taken(colab):  # N1
    session("a", "m-a")
    session("b", "m-b")
    journal = _store().begin_passthrough(["stop", "-s", "a"], require=False)
    _official_store().remove("a")                    # it stops a, which it was handed
    _official_store().add(_state("b", "m-b2"))       # and replaces b (a new runtime under a handed name)
    _official_store().add(_state("c", "m-c"))        # and creates c
    _store().end_passthrough(journal)
    assert _endpoints() == {"b": "m-b2", "c": "m-c"}
    # Without any journal, a name's runtime is never changed or removed from outside gc_profile.
    _official_store().add(_state("b", "m-b3"))
    _official_store().remove("c")
    assert _endpoints() == {"b": "m-b2", "c": "m-c"}


def test_the_merge_takes_no_tombstoned_endpoint_and_changes_only_witnessed_entries():  # N1
    a, a2 = _entry("a", "m-a"), _entry("a", "m-a2")
    assert merge({"a": a2}, {"a": a2}, {"a": a}, removals=True, tombstones={"m-a"}) == {"a": a2}
    assert merge({}, {}, {"a": a}, removals=True, tombstones={"m-a"}) == {}
    assert merge({}, {}, {"a": a}, removals=True, tombstones={"m-other"}) == {"a": a}
    handed = {("a", "m-a")}
    witness = lambda name, endpoint: (name, endpoint) in handed  # noqa: E731
    assert merge({"a": a}, {"a": a}, {}, removals=True, witness=witness) == {}
    assert merge({"a": a2}, {"a": a2}, {}, removals=True, witness=witness) == {"a": a2}
    assert merge({"a": a}, {"a": a}, {"a": a2}, removals=True, witness=witness) == {"a": a2}
    assert merge({"a": a2}, {"a": a2}, {"a": a}, removals=True, witness=witness) == {"a": a2}
    assert merge({"a": a}, {"a": a}, {"a": a2}, removals=False) == {"a": a}  # no journal: never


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
    # And the filter itself, should a tombstoned endpoint ever reach a session gc_profile did not write.
    data = _gc_data()
    data["sessions"]["y"] = _entry("y", "m-f1")
    _gc().write_text(json.dumps(data), encoding="utf-8")
    assert runtimes.ledger_new_sessions(profile(), {"m-s-1"}, "sessions") == []


def test_tombstones_expire_and_are_bounded(colab, monkeypatch):  # N1
    from gcprofile.sessionstore import prune_tombstones

    now = datetime.now(timezone.utc)
    old = fsutil.iso(now - timedelta(days=8))
    assert prune_tombstones({"m-old": old, "m-new": fsutil.iso(now)}) == {"m-new": fsutil.iso(now)}
    many = {f"m-{i}": fsutil.iso(now - timedelta(seconds=i)) for i in range(sessionstore.TOMBSTONE_MAX + 5)}
    kept = prune_tombstones(many)
    assert len(kept) == sessionstore.TOMBSTONE_MAX and "m-0" in kept and f"m-{sessionstore.TOMBSTONE_MAX}" not in kept
    # In the store: an expired tombstone is dropped at the next write, and its endpoint is no longer refused.
    session("x", "m-e1")
    _store().remove_if("x", "m-e1")
    data = _gc_data()
    data["tombstones"]["m-e1"] = old
    _gc().write_text(json.dumps(data), encoding="utf-8")
    session("w2", "m-s-2")
    assert "m-e1" not in _gc_data().get("tombstones", {})
    # gc_profile's own write of an endpoint (adopt) lifts its tombstone.
    _store().remove_if("w2", "m-s-2")
    assert "m-s-2" in _gc_data()["tombstones"]
    session("w2", "m-s-2")
    assert "m-s-2" not in _gc_data().get("tombstones", {})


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
        return True

    colab["alpha"].confirm_gone = gone
    run_cli("ps", json_out=True)
    assert stopped == [] and _endpoints() == {"dev": "m-s-2"}
    # Bound to the gone runtime (or to none, while NAME still names it): stopped (a dead one: a live one
    # watching it is its owner, which records the end itself).
    session("w2", "m-s-3")
    session("w3", "m-s-4")
    colab["alpha"].confirm_gone = lambda **kwargs: True
    monkeypatch.setattr(keepalive, "status", lambda p, name: {"name": name, "state": "dead", "endpoint":
                                                                {"w2": "m-s-3", "dev": "m-s-2"}.get(name)})
    colab["alpha"].live = [listing("m-s-2")]
    run_cli("ps", json_out=True)
    assert sorted(stopped) == [("w2", keepalive.RUNTIME_GONE), ("w3", keepalive.RUNTIME_GONE)]
    assert runtimes.stop_bound_supervisor(profile(), "dev", "m-s-9", reason="x") is None


# ---- N3: a systemd scope only where it outlives a logout better than a new session ---------------------------------

FAKE_SYSTEMD_RUN = r'''
import json, os, subprocess, sys, time
args = sys.argv[1:]
with open(os.environ["FAKE_SYSTEMD_MARKER"], "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")
time.sleep(float(os.environ.get("FAKE_SYSTEMD_DELAY") or 0))
if os.environ.get("FAKE_SYSTEMD_FAIL"):
    sys.stderr.write("Failed to connect to bus: No medium found\n")
    sys.exit(1)
sys.exit(subprocess.call(args[args.index("--") + 1:]))
'''

FAKE_LOGINCTL = r'''
import os, sys
args = sys.argv[1:]
if args[:1] == ["show-user"]:
    print("Linger=" + os.environ.get("FAKE_LINGER", "no"))
elif args[:1] == ["show-session"] and os.environ.get("FAKE_KILL"):
    print("KillUserProcesses=" + os.environ["FAKE_KILL"])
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
def systemd(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stand_in(bin_dir, "systemd-run", FAKE_SYSTEMD_RUN)
    _stand_in(bin_dir, "loginctl", FAKE_LOGINCTL)
    conf = tmp_path / "logind.conf"
    monkeypatch.setattr("gcprofile.spawn.LOGIND_CONF", (str(conf),))
    monkeypatch.setattr("gcprofile.spawn.LOGIND_CONF_DIRS", ())
    return {"bin": bin_dir, "conf": conf, "marker": tmp_path / "systemd-run.jsonl"}


def _spawn(tmp_path, systemd, *, exit_code=0, ready=None, **fake):
    from gcprofile import spawn

    ran = tmp_path / "ran.txt"
    job = tmp_path / "job.py"
    job.write_text(f"open({str(ran)!r}, 'a').write('ran\\n')\nraise SystemExit({exit_code})\n", encoding="utf-8")
    env = {**os.environ, "PATH": str(systemd["bin"]) + os.pathsep + os.environ["PATH"],
           "FAKE_SYSTEMD_MARKER": str(systemd["marker"]), **fake}
    log = tmp_path / "dev.log"
    result = spawn._spawn_posix([sys.executable, str(job)], log,
                                {"stdin": subprocess.DEVNULL, "close_fds": True, "env": env, "cwd": str(tmp_path)},
                                ready=ready)
    deadline = time.monotonic() + 60
    while not ran.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    calls = [json.loads(line) for line in systemd["marker"].read_text(encoding="utf-8").splitlines()] \
        if systemd["marker"].exists() else []
    return result, ran.read_text() if ran.exists() else "", calls, log.read_text(encoding="utf-8")


@pytest.mark.parametrize("linger, kill, conf, path", [
    ("yes", "no", "", "systemd_scope"),            # lingering: the user manager outlives every logout
    ("no", "yes", "", "systemd_scope"),            # logind kills the session's processes anyway
    ("no", None, "KillUserProcesses=yes\n", "systemd_scope"),  # loginctl cannot say: logind.conf does
    ("no", "no", "", "detached"),                  # the default: a new session outlives a logout, a scope not
    ("no", None, "#KillUserProcesses=yes\n", "detached"),
], ids=["linger", "kill-user-processes", "kill-from-logind-conf", "default", "commented-out"])
def test_a_posix_spawn_takes_a_scope_only_where_it_outlives_a_logout(tmp_path, systemd, linger, kill, conf,
                                                                     path):  # N3, N11
    systemd["conf"].write_text(conf, encoding="utf-8")
    fake = {"FAKE_LINGER": linger, **({"FAKE_KILL": kill} if kill else {})}
    result, ran, calls, log = _spawn(tmp_path, systemd, **fake)
    assert result["path"] == path and ran == "ran\n"  # once, either way
    if path == "systemd_scope":
        assert [c[:4] for c in calls] == [["--user", "--scope", "--quiet", "--"]] * 2  # the probe, then the job
    else:
        assert calls == [] and "not in a systemd scope" in log


@pytest.mark.parametrize("delay", ["0", "1.5"], ids=["early", "late"])
def test_a_failing_systemd_run_falls_back_to_a_new_session_however_late(tmp_path, systemd, delay):  # N3
    result, ran, calls, log = _spawn(tmp_path, systemd, FAKE_LINGER="yes", FAKE_SYSTEMD_FAIL="1",
                                     FAKE_SYSTEMD_DELAY=delay)
    assert result["path"] == "detached" and ran == "ran\n" and len(calls) == 1  # the probe only
    assert "starting in a new session instead" in log


def test_a_supervisor_that_exits_by_itself_in_its_scope_is_not_started_twice(tmp_path, systemd):  # N3
    result, ran, calls, log = _spawn(tmp_path, systemd, exit_code=3, ready=lambda: False, FAKE_LINGER="yes")
    assert result["path"] == "systemd_scope" and ran == "ran\n" and len(calls) == 2
    assert "exited (code 3) before it said it started" in result["warning"]
    readied = []
    result, _ran, _calls, _log = _spawn(tmp_path, systemd, ready=lambda: readied.append(1) or True, FAKE_LINGER="yes")
    assert result["path"] == "systemd_scope" and "warning" not in result and readied


def test_the_spawn_allowlist_passes_the_user_bus():  # N3
    from gcprofile import spawn

    env = spawn.allowed_env({"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
                             "XDG_RUNTIME_DIR": "/run/user/1000"})
    assert set(env) == {"DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"}


@pytest.mark.parametrize("linger, kill, state", [("no", "no", "warn"), ("no", "yes", "warn"), ("yes", "no", "ok")])
def test_doctor_says_whether_supervisors_outlive_a_logout(tmp_path, systemd, monkeypatch, run_cli, two_profiles,
                                                          linger, kill, state):  # N3
    monkeypatch.setattr("gcprofile.doctor.platform.system", lambda: "Linux")
    monkeypatch.setenv("PATH", str(systemd["bin"]) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_LINGER", linger)
    monkeypatch.setenv("FAKE_KILL", kill)
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in data["checks"] if c["check"] == "logout")
    assert check["state"] == state
    if linger == "no" and kill == "no":
        assert "survive logout via setsid unless KillUserProcesses=yes" in check["detail"]


# ---- N4 / N7: the backup of an older gc_profile -----------------------------------------------------------------

@pytest.mark.parametrize("backup_newer", [True, False], ids=["backup-newer", "backup-older"])
def test_a_migration_takes_the_backups_runtime_only_when_it_is_newer(colab, backup_newer):  # N4
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = Path(str(path) + ".bak")
    path.write_text(json.dumps({"a": _entry("a", "m-live")}), encoding="utf-8")
    backup.write_text(json.dumps({"a": _entry("a", "m-stopped"), "b": _entry("b", "m-b")}), encoding="utf-8")
    now = time.time()
    os.utime(backup, (now + 60, now + 60) if backup_newer else (now - 60, now - 60))
    assert _endpoints() == ({"a": "m-stopped", "b": "m-b"} if backup_newer else {"a": "m-live"})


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


@pytest.mark.parametrize("backup_newer", [True, False], ids=["backup-newer", "backup-older"])
def test_a_damaged_own_copy_consults_the_backup_only_when_it_is_newer(colab, backup_newer):  # N7
    session("a", "m-a")
    _gc().write_text("{", encoding="utf-8")
    backup = Path(str(sessions_path("alpha")) + ".bak")
    backup.write_text(json.dumps({"a": _entry("a", "m-a"), "b": _entry("b", "m-b")}), encoding="utf-8")
    now = time.time()
    os.utime(backup, (now + 60, now + 60) if backup_newer else (now - 60, now - 60))
    assert _names() == ({"a", "b"} if backup_newer else {"a"})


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


def test_a_write_whose_last_step_is_refused_is_still_made(colab, monkeypatch, capsys):  # N5
    session("dev", "m-s-1")
    monkeypatch.setattr(sessionstore, "WRITE_RETRY_SECONDS", 0.2)
    real = os.replace
    seen = {"n": 0}

    def replace(source, target, *args, **kwargs):
        if str(target).endswith("sessions.gc.json"):
            seen["n"] += 1
            if seen["n"] > 1:  # step 1 lands; step 3 (the copy without `base`) is refused
                raise PermissionError(13, "held open")
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    session("w2", "m-s-2")  # no error: the change is made
    monkeypatch.setattr(os, "replace", real)
    assert "base" in _gc_data() and _names() == {"dev", "w2"} and "could not write" in capsys.readouterr().err.lower()
    session("w3", "m-s-3")
    assert "base" not in _gc_data() and _names() == {"dev", "w2", "w3"}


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

    def broken(self, journal):
        raise PermissionError(13, "held open")

    monkeypatch.setattr(sessionstore.store_class(), "end_passthrough", broken)
    assert cli.main(["colab", "--", "sessions"]) == 3
    assert "could not reconcile" in capsys.readouterr().err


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


# ---- N12: the generation never goes back --------------------------------------------------------------------------

def test_a_damaged_own_copy_never_sets_the_generation_back(colab):  # N12
    for index in range(5):
        session(f"w{index}", f"m-s-{index}")
    journal = _store().begin_passthrough(["sessions"], require=False)
    handed = journal["generation"]
    _gc().write_text("{", encoding="utf-8")
    session("w9", "m-s-9")
    assert _gc_data()["generation"] == handed + 1
    _store().end_passthrough(journal)


# ---- N13: journals keep no arguments; leftover temporary files go ------------------------------------------------

def test_a_journal_keeps_only_the_command_word(colab):  # N13
    journal = _store().begin_passthrough(["--auth", "adc", "exec", "-s", "dev", "token='ya29.secret'"],
                                         require=False)
    stored = json.loads((sessions_path("alpha").with_name("sessions.passthroughs")
                         / f"{journal['id']}.json").read_text(encoding="utf-8"))
    assert stored["command"] == "exec" and stored["mayAssign"] is True and stored["remover"] is False
    assert "secret" not in json.dumps(stored) and "words" not in stored
    _store().end_passthrough(journal)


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

def test_doctor_reports_the_session_stores_state(colab, run_cli):  # N14
    session("dev", "m-s-1")
    journals = sessions_path("alpha").with_name("sessions.passthroughs")
    journals.mkdir(exist_ok=True)
    (journals / "dead.json").write_text(json.dumps({"id": "dead", "pid": 2 ** 30, "pidStarted": "1"}),
                                        encoding="utf-8")
    data = _gc_data()
    data["base"] = data["sessions"]
    _gc().write_text(json.dumps(data), encoding="utf-8")
    _, _, _, doctor = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in doctor["checks"] if c["check"] == "session store alpha")
    assert check["state"] == "warn" and "source gc, generation" in check["detail"]
    assert "1 journal(s)" in check["detail"] and "base pending" in check["detail"]
    session("w2", "m-s-2")
    _, _, _, doctor = run_cli("doctor", "--offline", json_out=True)
    check = next(c for c in doctor["checks"] if c["check"] == "session store alpha")
    assert check["state"] == "ok"


def test_doctor_finds_uv_where_the_sh_launcher_does(tmp_path, monkeypatch):  # N14
    from gcprofile import doctor

    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    uv = home / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    uv.write_bytes(b"#!/bin/sh\n")
    uv.chmod(0o755)
    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **k: None)
    monkeypatch.setenv("HOME", str(home))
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
