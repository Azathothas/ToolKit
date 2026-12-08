"""Audit round 12 (M1 = round 12, finding 1), offline.

Helpers come from the lifecycle tests: a fake Colab behind every code path. The official CLI is stood in for
by a function in place of upstream._call (the process it would run), which uses the official CLI's own plain
StateStore on the profile's sessions.json, as the real one does: SessionsGuard runs around it for real.
"""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from gcprofile import cli, compat, ledger, runtimes, upstream
from gcprofile.config import sessions_path
from gcprofile.errors import GcError
from gcprofile.sessionstore import legacy_union, merge, store_class

from test_lifecycle import FakeApi, colab, created, events, listing, profile, session  # noqa: F401


def _gc(who="alpha") -> Path:
    return sessions_path(who).with_name("sessions.gc.json")


def _gc_data(who="alpha") -> dict:
    return json.loads(_gc(who).read_text(encoding="utf-8"))


def _plain(who="alpha") -> dict:
    return json.loads(sessions_path(who).read_text(encoding="utf-8"))


def _names(who="alpha") -> set:
    return set(runtimes._local_sessions(profile(who)))


def _official_store(who="alpha"):
    from colab_cli.state import StateStore

    return StateStore(str(sessions_path(who)))


def _entry(name, endpoint, token="T", expires="2026-12-08T12:00:00Z"):
    return {"name": name, "token": token, "url": f"https://{endpoint}.colab.dev", "endpoint": endpoint,
            "token_expires_at": expires}


def _official_add(name, endpoint, who="alpha", token="T"):
    """What the official CLI writes for a session it creates (or refreshes), through its own plain store."""
    from colab_cli.state import SessionState

    current = _official_store(who).get(name)
    if current is not None and current.endpoint == endpoint:
        current.token = token
        _official_store(who).add(current)
    else:
        _official_store(who).add(SessionState(**_entry(name, endpoint, token)))


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    monkeypatch.setattr(runtimes, "ssh_key", lambda p: Path("id_ed25519"))


def official_cli(monkeypatch, body):
    """upstream._call stood in by `body(argv)`; returns the list of argv it ran with."""
    ran = []

    def call(p, argv, on_start=None):
        ran.append(list(argv))
        return body(argv) or 0

    monkeypatch.setattr(upstream, "_call", call)
    return ran


# ---- the merge itself -----------------------------------------------------------------------------------------

def test_merge_takes_the_official_clis_changes_onto_gc_profiles_newer_ones():
    a, b = _entry("a", "m-a"), _entry("b", "m-b")
    # Only the official CLI changed: its add, refresh and removal (witnessed) are taken.
    refreshed = {**a, "token": "T2"}
    assert merge({"a": a}, {"a": a}, {"a": refreshed, "b": b}, removals=True) == {"a": refreshed, "b": b}
    assert merge({"a": a, "b": b}, {"a": a, "b": b}, {"a": a}, removals=True) == {"a": a}
    assert merge({"a": a, "b": b}, {"a": a, "b": b}, {"a": a}, removals=False) == {"a": a, "b": b}  # no witness
    # gc_profile changed meanwhile: its write stands.
    w2 = _entry("w2", "m-w2")
    assert merge({"a": a}, {"a": a, "w2": w2}, {"a": refreshed}, removals=True) == {"a": refreshed, "w2": w2}
    assert merge({"a": a, "b": b}, {"a": a}, {"a": a, "b": {**b, "token": "T9"}}, removals=True) == {"a": a}
    # gc_profile replaced the runtime behind a name: a refresh of the old one does not bring it back.
    replaced = _entry("a", "m-a2")
    assert merge({"a": a}, {"a": replaced}, {"a": refreshed}, removals=True) == {"a": replaced}
    # ... nor does the official CLI's removal of the old one remove the new one.
    assert merge({"a": a}, {"a": replaced}, {}, removals=True) == {"a": replaced}
    # A name gc_profile released comes back only as a new runtime (the official CLI's auto-create).
    assert merge({"a": a}, {}, {"a": refreshed}, removals=True) == {}
    assert merge({"a": a}, {}, {"a": replaced}, removals=True) == {"a": replaced}
    # Both refreshed the same runtime's token: the fresher one.
    later = {**a, "token": "T3", "token_expires_at": "2026-12-08T13:00:00Z"}
    assert merge({"a": a}, {"a": later}, {"a": refreshed}, removals=True) == {"a": later}


def test_legacy_files_read_as_their_union():
    a, b = _entry("a", "m-a"), _entry("b", "m-b")
    assert legacy_union({"a": a}, {"a": a, "b": b}) == {"a": a, "b": b}
    fresher = {**a, "token": "T2", "token_expires_at": "2026-12-09T00:00:00Z"}
    assert legacy_union({"a": fresher}, {"a": a}) == {"a": fresher}
    assert legacy_union({"a": _entry("a", "m-old")}, {"a": a}) == {"a": a}  # another runtime: the backup's


# ---- M2: the auditor's demonstration, and files from before the generation --------------------------------------

@pytest.mark.parametrize("backup_newer", [True, False], ids=["backup-newer", "backup-older"])
def test_a_legacy_backup_with_more_sessions_survives_a_passthrough(colab, signed_in, monkeypatch, backup_newer):  # M2
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    a, b = _entry("a", "m-a"), _entry("b", "m-b")
    path.write_text(json.dumps({"a": a}, indent=2), encoding="utf-8")
    Path(str(path) + ".bak").write_text(json.dumps({"a": a, "b": b}, indent=2), encoding="utf-8")
    now = time.time()
    os.utime(Path(str(path) + ".bak"), (now + 60, now + 60) if backup_newer else (now - 60, now - 60))
    seen = []
    official_cli(monkeypatch, lambda argv: seen.append(set(_official_store().list())))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert seen == [{"a", "b"}]  # the official CLI was handed both
    assert _names() == {"a", "b"} and set(_plain()) == {"a", "b"}
    assert _gc_data()["generation"] == 1 and set(_gc_data()["sessions"]) == {"a", "b"}
    assert not Path(str(path) + ".bak").exists()  # read into generation 1, never read again


def test_files_with_no_generation_still_read(colab):  # M2: backward compatibility
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"a": _entry("a", "m-a")}), encoding="utf-8")
    assert _names() == {"a"} and not _gc().exists()  # a read writes nothing
    path.write_text('{"a": {"na', encoding="utf-8")
    Path(str(path) + ".bak").write_text(json.dumps({"a": _entry("a", "m-a")}), encoding="utf-8")
    assert _names() == {"a"}  # a torn main file: its backup
    session("w2", "m-s-2")
    assert set(_gc_data()["sessions"]) == {"a", "w2"} and set(_plain()) == {"a", "w2"}


# ---- M14: no mtime decides anything ----------------------------------------------------------------------------

@pytest.mark.parametrize("clock", ["identical", "backwards", "forwards"])
def test_mtimes_decide_nothing(colab, clock):  # M14
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    _official_add("gpu", "m-g-1")  # the official CLI's own add, after gc_profile's last write
    files = [sessions_path("alpha"), _gc()]
    now = time.time()
    stamps = {"identical": [now, now],
              "backwards": [now - 3600, now + 3600],  # a clock stepped back: the newer write looks older
              "forwards": [now + 3600, now - 3600]}[clock]
    for path, stamp in zip(files, stamps):
        os.utime(path, (stamp, stamp))
    assert _names() == {"dev", "w2", "gpu"}
    runtimes._store(profile()).remove("w2")
    for path, stamp in zip(files, stamps):
        os.utime(path, (stamp, stamp))
    assert _names() == {"dev", "gpu"} and set(_plain()) == {"dev", "gpu"}


# ---- a kill between any two writes -------------------------------------------------------------------------------

class Killed(BaseException):
    pass


@pytest.mark.parametrize("step", [1, 2, 3], ids=["before-own-copy", "before-plain", "before-own-copy-again"])
@pytest.mark.parametrize("change", ["add", "remove"])
def test_a_write_killed_between_any_two_steps_loses_nothing(colab, monkeypatch, step, change):  # M7
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    cls = store_class()
    real_gc, real_plain = cls._write_gc, cls._write_plain
    count = {"n": 0}

    def counting(real):
        def write(self, data):
            count["n"] += 1
            if count["n"] == step:
                raise Killed
            return real(self, data)
        return write

    monkeypatch.setattr(cls, "_write_gc", counting(real_gc))
    monkeypatch.setattr(cls, "_write_plain", counting(real_plain))
    with pytest.raises(Killed):
        if change == "add":
            session("w3", "m-s-3")
        else:
            runtimes._store(profile()).remove("w2")
    monkeypatch.setattr(cls, "_write_gc", real_gc)
    monkeypatch.setattr(cls, "_write_plain", real_plain)
    done = step > 1  # once gc_profile's copy is written, the write counts as made
    expected = ({"dev", "w2", "w3"} if change == "add" else {"dev"}) if done else {"dev", "w2"}
    assert _names() == expected
    # The official CLI, run now, reads (and keeps) the same; the next write finishes the mirror.
    seen = []
    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    official_cli(monkeypatch, lambda argv: seen.append(set(_official_store().list())))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert seen == [expected] and _names() == expected and set(_plain()) == expected
    assert "base" not in _gc_data()


@pytest.mark.parametrize("step", [1, 2, 3])
def test_a_kill_after_the_official_cli_ran_keeps_its_change_and_ours(colab, signed_in, monkeypatch, step):  # M7
    session("dev", "m-s-1")
    cls = store_class()
    real_gc, real_plain = cls._write_gc, cls._write_plain
    count = {"n": None}

    def counting(real):
        def write(self, data):
            if count["n"] is not None:
                count["n"] += 1
                if count["n"] == step:
                    raise Killed
            return real(self, data)
        return write

    def body(argv):
        session("w2", "m-s-2")  # a parallel up, meanwhile
        _official_add("gpu", "m-g-1")
        count["n"] = 0  # the guard's own writes after the run are the ones killed

    monkeypatch.setattr(cls, "_write_gc", counting(real_gc))
    monkeypatch.setattr(cls, "_write_plain", counting(real_plain))
    official_cli(monkeypatch, body)
    with pytest.raises(Killed):
        cli.main(["colab", "--", "exec", "-s", "gpu", "print(1)"])
    monkeypatch.setattr(cls, "_write_gc", real_gc)
    monkeypatch.setattr(cls, "_write_plain", real_plain)
    assert _names() == {"dev", "w2", "gpu"}  # its journal is left: its witness still counts
    session("w3", "m-s-3")
    assert _names() == {"dev", "w2", "gpu", "w3"} and set(_plain()) == {"dev", "w2", "gpu", "w3"}


# ---- M7: a parallel up or down during a long pass-through ------------------------------------------------------

def test_a_parallel_up_and_down_during_a_long_passthrough_are_kept(colab, signed_in, monkeypatch):  # M7
    session("dev", "m-s-1")
    session("old", "m-s-0")

    def body(argv):
        _official_add("dev", "m-s-1", token="T-refreshed")  # the official CLI refreshes dev's token
        created("m-s-2")                                     # a parallel `up` (which records its runtime)
        session("w2", "m-s-2")
        runtimes._store(profile()).remove("old")             # a parallel `down`
        _official_add("gpu", "m-g-1")                        # the official CLI creates one more
        _official_add("dev", "m-s-1", token="T-again")       # and refreshes again

    official_cli(monkeypatch, body)
    assert cli.main(["colab", "--", "exec", "-s", "gpu", "print(1)"]) == 0
    sessions = runtimes._local_sessions(profile())
    assert set(sessions) == {"dev", "w2", "gpu"} and sessions["dev"].token == "T-again"
    assert set(_plain()) == {"dev", "w2", "gpu"} and _gc_data()["generation"] >= 4
    assert [e["endpoint"] for e in events("runtime.create") if e.get("purpose") == "colab"] == ["m-g-1"]


def test_the_official_clis_removal_of_the_last_session_is_kept_over_a_parallel_up(colab, signed_in,
                                                                                   monkeypatch):  # M7, L2
    session("dev", "m-s-1")

    def body(argv):
        session("w2", "m-s-2")  # a parallel `up` while `colab stop` runs
        _official_store().remove("dev")

    official_cli(monkeypatch, body)
    assert cli.main(["colab", "--", "stop", "-s", "dev"]) == 0
    assert _names() == {"w2"} and set(_plain()) == {"w2"}
    official_cli(monkeypatch, lambda argv: _official_store().remove("w2"))
    assert cli.main(["colab", "--", "stop", "-s", "w2"]) == 0
    assert _names() == set() and _plain() == {} and _gc_data()["sessions"] == {}


def test_a_removal_with_no_official_cli_to_explain_it_is_not_taken(colab):  # M7: removals need a witness
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    data = _plain()
    del data["w2"]
    sessions_path("alpha").write_text(json.dumps(data), encoding="utf-8")
    assert _names() == {"dev", "w2"}
    # A journal left by a pass-through whose gc_profile was killed is a witness until it is merged.
    journal = sessions_path("alpha").with_name("sessions.passthroughs") / "dead.json"
    journal.parent.mkdir(exist_ok=True)
    journal.write_text(json.dumps({"id": "dead", "pid": 999999, "pidStarted": "1", "words": ["stop"]}),
                       encoding="utf-8")
    assert _names() == {"dev"}
    session("w3", "m-s-3")
    assert _names() == {"dev", "w3"} and not journal.exists()  # merged, then swept


# ---- a torn file after the official CLI ---------------------------------------------------------------------------

def test_a_torn_file_after_the_official_cli_is_no_change(colab, signed_in, monkeypatch, capsys):  # M7
    session("dev", "m-s-1")
    official_cli(monkeypatch, lambda argv: sessions_path("alpha").write_text("", encoding="utf-8") or 1)
    cli.main(["colab", "--", "exec", "-s", "dev", "print(1)"])
    assert _names() == {"dev"} and set(_plain()) == {"dev"}
    assert "was cut short" in capsys.readouterr().err


@pytest.mark.parametrize("listed", [False, True], ids=["confirmed-gone", "still-listed"])
def test_a_torn_file_after_colab_stop_drops_only_what_colab_confirms_gone(colab, signed_in, monkeypatch,
                                                                          capsys, listed):  # M7
    colab["alpha"] = FakeApi(*(["m-s-1", "m-s-2"] if listed else ["m-s-2"]), proxy=False)
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    official_cli(monkeypatch, lambda argv: sessions_path("alpha").write_text("", encoding="utf-8") or 1)
    cli.main(["colab", "--", "stop", "-s", "dev"])
    assert _names() == ({"dev", "w2"} if listed else {"w2"})
    assert bool(events("runtime.gone")) is not listed
    if listed:
        assert "kept dev" in capsys.readouterr().err


# ---- M1: every pass-through goes through the guard ----------------------------------------------------------------

@pytest.mark.parametrize("command", ["ssh", "proxy"])
def test_ssh_and_proxy_with_a_torn_main_file_find_their_session(colab, signed_in, monkeypatch, command):  # M1, M7
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    sessions_path("alpha").write_text('{"dev": {"na', encoding="utf-8")
    auto_created = []

    def body(argv):
        # The official CLI's ssh: a session it does not find is created (a new runtime, outside the ledger).
        if _official_store().get("dev") is None:
            auto_created.append(argv)
            _official_add("dev", "m-s-auto")

    ran = official_cli(monkeypatch, body)
    assert cli.main([command, "dev"]) == 0
    assert ran and auto_created == [] and runtimes._local_sessions(profile())["dev"].endpoint == "m-s-1"


@pytest.mark.parametrize("command", ["ssh", "proxy"])
def test_ssh_and_proxy_refuse_while_no_copy_parses(colab, signed_in, monkeypatch, capsys, command):  # M1
    session("dev", "m-s-1")
    for path in (sessions_path("alpha"), _gc()):
        path.write_text("{", encoding="utf-8")
    ran = official_cli(monkeypatch, lambda argv: None)
    assert cli.main(["--json", command, "dev"]) == 1 and ran == []
    captured = capsys.readouterr()
    assert "sessions_unreadable" in captured.out or "does not parse" in captured.err  # proxy: stderr only


def test_a_runtime_ssh_creates_is_recorded_in_the_ledger(colab, signed_in, monkeypatch):  # M1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    official_cli(monkeypatch, lambda argv: _official_add("dev2", "m-s-9"))
    assert cli.main(["ssh", "dev"]) == 0
    entry = events("runtime.create")[-1]
    assert entry["endpoint"] == "m-s-9" and entry["purpose"] == "colab" and "colab ssh" in entry["note"]
    assert "m-s-9" in {i["endpoint"] for i in ledger.open_items()}


def test_every_passthrough_is_journalled_while_it_runs(colab, signed_in, monkeypatch):  # M1
    session("dev", "m-s-1")
    journals = sessions_path("alpha").with_name("sessions.passthroughs")
    during = []
    official_cli(monkeypatch, lambda argv: during.append([json.loads(p.read_text()) for p in journals.glob("*.json")]))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert len(during[0]) == 1 and during[0][0]["pid"] == os.getpid() and during[0][0]["words"] == ["sessions"]
    assert during[0][0]["generation"] == _gc_data()["generation"]
    assert list(journals.glob("*.json")) == []


def test_the_unreadable_store_is_never_written_over(colab):
    session("dev", "m-s-1")
    for path in (sessions_path("alpha"), _gc()):
        path.write_text("{", encoding="utf-8")
    assert compat.read_sessions(runtimes._store(profile())) is None
    with pytest.raises(GcError) as caught:
        session("w2", "m-s-2")
    assert caught.value.reason == "sessions_unreadable"
    assert sessions_path("alpha").read_text(encoding="utf-8") == "{" and _gc().read_text(encoding="utf-8") == "{"


# ---- M3: start, stop and resume during a slow spawn ---------------------------------------------------------------

def _spawn_token(argv):
    return argv[argv.index("--spawn-token") + 1]


def test_a_stop_during_a_slow_spawn_leaves_nothing_to_run(colab, monkeypatch):  # M3
    from gcprofile import keepalive, spawn

    session("dev", "m-s-1")
    seen = {}

    def slow_spawn(argv, **kwargs):
        # While the supervisor is being spawned (through WMI: up to a minute), status and stop act at once.
        seen["status"] = keepalive.status(profile(), "dev")["state"]
        seen["stop"] = keepalive.stop(profile(), "dev", reason="requested")
        seen["token"] = _spawn_token(argv)
        return {"pid": os.getpid(), "path": "wmi"}

    monkeypatch.setattr(spawn, "spawn_detached", slow_spawn)
    result = keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert seen["status"] == "starting" and seen["stop"]["changed"] is True
    assert result["superseded"] is True and keepalive.status(profile(), "dev")["state"] == "stopped"
    # The supervisor it spawned finds the record not its own and never runs a cycle.
    assert keepalive.record_self(profile(), "dev", 4000001, "t", token=seen["token"]) is None
    assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]  # its start is closed too


def test_a_resume_or_start_during_a_slow_spawn_starts_no_second_supervisor(colab, monkeypatch):  # M3
    from gcprofile import keepalive, spawn

    session("dev", "m-s-1")
    spawns, seen = [], {}

    def slow_spawn(argv, **kwargs):
        spawns.append(argv)
        if len(spawns) == 1:
            seen["resumed"] = keepalive.resume(profile())
            seen["again"] = keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
        return {"pid": os.getpid(), "path": "detached"}

    monkeypatch.setattr(spawn, "spawn_detached", slow_spawn)
    keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert len(spawns) == 1 and seen["resumed"] == []
    assert seen["again"]["changed"] is False and seen["again"]["state"] == "starting"
    record = keepalive.status(profile(), "dev")
    assert record["state"] == "running" and record["spawnToken"] == _spawn_token(spawns[0])
    assert keepalive.record_self(profile(), "dev", os.getpid(), keepalive.process_started(os.getpid()),
                                 token="another-start") is None
    assert keepalive.record_self(profile(), "dev", os.getpid(), keepalive.process_started(os.getpid()),
                                 token=record["spawnToken"])["pidFrom"] == "supervisor"


def test_a_start_that_died_mid_spawn_reads_as_dead(colab):  # M3
    from gcprofile import keepalive

    keepalive._merge(profile(), "dev", state="starting", startingPid=2 ** 30, startingPidStarted="1",
                     spawnToken="x")
    assert keepalive.status(profile(), "dev")["state"] == "dead"


@pytest.mark.parametrize("takeover", ["later-pid", "later-start", "stopped"])
def test_a_supervisor_checks_every_cycle_that_the_record_is_still_its_own(colab, monkeypatch, takeover):  # M3
    from gcprofile import kernel, keepalive

    from test_lifecycle import supervise

    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    other = os.getppid()  # a live process that is not this one

    def first_cycle():
        fields = {"later-pid": {"pid": other, "pidStarted": keepalive.process_started(other), "pidFrom": "supervisor"},
                  "later-start": {"spawnToken": "a-later-start"},
                  "stopped": {"state": "stopped", "stopReason": "requested"}}[takeover]
        keepalive._merge(profile(), "dev", **fields)
        return kernel.ExecResult(0)

    keepalive._merge(profile(), "dev", state="starting", startingPid=os.getpid(),
                     startingPidStarted=keepalive.process_started(os.getpid()), spawnToken="mine")
    monkeypatch.setattr(keepalive, "run", _with_token(keepalive.run, "mine"))
    state, calls = supervise(monkeypatch, mode="exec", max_hours=2, executes=first_cycle)
    assert len(calls) == 1 and not events("keepalive.stop")  # one cycle, then it exits without a word
    if takeover == "stopped":
        assert state["state"] == "stopped" and state["stopReason"] == "requested"
    else:
        assert "stopReason" not in state and state["state"] == "running"
        assert state["pid"] == (other if takeover == "later-pid" else os.getpid())


def _with_token(run, token):
    def wrapped(*args, **kwargs):
        return run(*args, spawn_token=token, **kwargs)
    return wrapped


# ---- M8: a keep-alive record that does not parse ------------------------------------------------------------------

def _corrupt_record(name="dev"):
    from gcprofile import keepalive

    keepalive._state_path(profile(), name).write_text('{"state": "running", "pid', encoding="utf-8")


def test_a_corrupt_record_is_listed_and_down_still_releases(colab, run_cli):  # M8
    from gcprofile import keepalive
    from gcprofile.cli import _refuse_if_busy

    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    _corrupt_record()
    rows = keepalive.all_status(profile())
    assert [(r["name"], r["state"]) for r in rows] == [("dev", "unknown")] and rows[0]["error"]["reason"]
    code, out, _, _ = run_cli("keepalive", "status")
    assert code == 0 and "unknown" in out
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert any(c["check"] == "keepalive alpha/dev" and "does not parse" in c["detail"] for c in data["checks"])
    with pytest.raises(GcError) as caught:
        keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert caught.value.reason == "keepalive_record_unreadable"
    runtimes._store(profile()).remove("dev")
    with pytest.raises(GcError) as caught:
        _refuse_if_busy(profile(), "remove")  # no session, but a supervisor may still run for the record
    assert caught.value.reason == "profile_busy"
    session("dev", "m-s-1")
    code, _, _, data = run_cli("down", "dev", json_out=True)
    assert code == 0 and colab["alpha"].unassigned == ["m-s-1"]
    assert keepalive._stop_path(profile(), "dev").exists()  # for any supervisor still running
    record = keepalive.status(profile(), "dev")
    assert record["state"] == "stopped" and record["stopMethod"] == "record_unreadable"
    assert (keepalive._dir(profile()) / record["damagedRecord"]).exists()  # set aside, not lost
    assert events("keepalive.stop")[-1]["method"] == "record_unreadable"


# ---- M9: the spawn path, visible ------------------------------------------------------------------------------------

def test_the_spawn_path_shows_in_status_the_resume_log_and_doctor(colab, run_cli, monkeypatch):  # M9
    from gcprofile import keepalive, spawn
    from gcprofile.config import data_dir

    session("dev", "m-s-1")
    keepalive._merge(profile(), "dev", state="running", pid=2 ** 30, endpoint="m-s-1", intervalMinutes=20,
                     mode="exec", startedAt="2026-12-08T00:00:00Z", maxHours=48)
    warning = "could not leave this process's job (no breakaway, WMI failed: OSError: blocked); ..."
    monkeypatch.setattr(spawn, "spawn_detached",
                        lambda argv, **k: {"pid": os.getpid(), "path": "in_job", "warning": warning})
    code, _, _, _ = run_cli("keepalive", "resume", json_out=True)
    assert code == 0
    log = (data_dir() / "resume.log").read_text(encoding="utf-8")
    assert "spawn in_job" in log and "warning: could not leave" in log
    code, out, _, _ = run_cli("keepalive", "status")
    assert "SPAWN" in out and "in_job" in out
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert any(c["check"] == "keepalive alpha/dev" and "in_job" in c["detail"] for c in data["checks"])


def test_the_bootstrap_logs_its_job(tmp_path):  # M9
    import sys

    from gcprofile import spawn

    log = tmp_path / "dev.log"
    sealed = spawn.write_handoff(tmp_path / "spawn", {"argv": [sys.executable, "-c", "pass"], "env": dict(os.environ),
                                                      "log": str(log), "cwd": str(tmp_path)})
    assert spawn._bootstrap(str(sealed), str(log)) == 0
    text = log.read_text(encoding="utf-8")
    assert "spawn bootstrap: pid" in text and ("in a job:" in text or "job: n/a" in text)


# ---- M10: POSIX supervisors in a systemd user scope -------------------------------------------------------------------

FAKE_SYSTEMD_RUN = r'''
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_SYSTEMD_MARKER"], "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")
if os.environ.get("FAKE_SYSTEMD_FAIL"):
    sys.stderr.write("Failed to connect to bus: No medium found\n")
    sys.exit(1)
sys.exit(subprocess.call(args[args.index("--") + 1:]))
'''


@pytest.mark.parametrize("works", [True, False], ids=["scope", "no-user-bus"])
def test_a_posix_spawn_goes_through_systemd_run_when_it_works(tmp_path, works):  # M10
    import sys

    from gcprofile import spawn

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fake_systemd_run.py").write_text(FAKE_SYSTEMD_RUN, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "systemd-run.cmd").write_bytes(f'@"{sys.executable}" "%~dp0fake_systemd_run.py" %*\r\n'.encode())
    script = bin_dir / "systemd-run"
    script.write_bytes(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / "fake_systemd_run.py"}" "$@"\n'.encode())
    script.chmod(0o755)
    marker, ran = tmp_path / "systemd-run.jsonl", tmp_path / "ran.txt"
    job = tmp_path / "job.py"
    job.write_text(f"open({str(ran)!r}, 'a').write('ran\\n')\n", encoding="utf-8")
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "FAKE_SYSTEMD_MARKER": str(marker)}
    if not works:
        env["FAKE_SYSTEMD_FAIL"] = "1"
    log = tmp_path / "dev.log"
    result = spawn._spawn_posix([sys.executable, str(job)], log,
                                {"stdin": subprocess.DEVNULL, "close_fds": True, "env": env, "cwd": str(tmp_path)})
    deadline = time.monotonic() + 60
    while not ran.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    assert json.loads(marker.read_text(encoding="utf-8").splitlines()[0])[:4] == ["--user", "--scope", "--quiet", "--"]
    assert ran.read_text() == "ran\n"  # once, either way
    assert result["path"] == ("systemd_scope" if works else "detached")
    if not works:
        assert "starting in a new session instead" in log.read_text(encoding="utf-8")


# ---- M12: one environment policy -------------------------------------------------------------------------------------

def test_the_spawn_allowlist_never_passes_what_profile_env_scrubs():  # M12
    from gcprofile import spawn

    env = {"PATH": "p", "CLOUDSDK_CONFIG": "c", "PYTHON_KEYRING_BACKEND": "k", "GC_PROFILE_DIR": "d",
           "COLAB_CLI_PUBLIC_API": "1", "KEYRING_PROPERTY_X": "x", "GOOGLE_APPLICATION_CREDENTIALS": "g",
           "GC_PROFILES_CONFIG": "cfg", "COLAB_CLI_REQUEST_TIMEOUT": "5", "WEBSOCKET_CLIENT_CA_BUNDLE": "w",
           "NIX_SSL_CERT_FILE": "n", "PYTHONNOUSERSITE": "1", "PYTHONHOME": "h"}
    allowed = spawn.allowed_env(env)
    assert set(allowed) == {"PATH", "GC_PROFILES_CONFIG", "COLAB_CLI_REQUEST_TIMEOUT", "WEBSOCKET_CLIENT_CA_BUNDLE",
                            "NIX_SSL_CERT_FILE", "PYTHONNOUSERSITE", "PYTHONHOME"}
    assert not any(upstream.scrubbed(key) for key in allowed)


# ---- M13: one tailscale.leave record -----------------------------------------------------------------------------------

def test_tailscale_down_and_down_write_the_same_leave_record(colab, run_cli, monkeypatch):  # M13
    from gcprofile import kernel, tailscale
    from gcprofile.output import Output

    session("dev", "m-s-1")
    guest = 'GCP_RESULT {"ok": true, "socket": "/run/ts.sock", "socketExists": true, "daemons": 1, "exit": 0}\n'
    monkeypatch.setattr(runtimes, "_exec_capture", lambda *a, **k: kernel.ExecResult(0, guest))

    def join():
        ledger.record("tailscale.join", profile="alpha", name="dev", endpoint="m-s-1", key="ts/m-s-1",
                      hostname="gc-alpha-dev", socket="/run/ts.sock", keySource="file")

    join()
    code, _, _, _ = run_cli("tailscale", "down", "dev", json_out=True)
    assert code == 0
    join()
    tailscale.leave_before_release(profile(), "dev", "m-s-1", Output(quiet=True))
    first, second = events("tailscale.leave")[-2:]
    volatile = {"at", "pid", "pidStarted", "note"}
    assert set(first) - volatile == set(second) - volatile
    for record in (first, second):
        assert record["ok"] is True and record["socket"] == "/run/ts.sock" and record["daemons"] == 1
        assert record["attempts"] and record["hostname"] == "gc-alpha-dev" and "reason" not in record
    assert first["note"] == "left (tailscale down)" and second["note"] == "left (before release)"


# ---- M4: the leftover check reaches only this pytest run's processes ---------------------------------------------------

def test_the_leftover_check_matches_a_path_and_never_an_older_process(tmp_path):  # M4
    import procutil

    me = os.getpid()
    base = str(tmp_path / "pytest-12")
    table = [
        (me, 1, "pytest", 1000),
        (10, me, f"python {base}/test_a0/x.py", 1001),          # picked: names the directory
        (11, 10, "child of 10", 1002),                           # picked: a descendant created after it
        (12, 10, "pid 10's earlier owner's child", 990),         # a stale parent pid: created before 10
        (13, me, f"python {base}3/test_a0/x.py", 1003),          # pytest-123: another directory
        (14, 1, f"supervisor {base}/test_a0", 500),              # created before this pytest run
        (15, me, f'python "{base}"', 1004),                      # the directory itself, quoted
        (16, me, f"python {base}", None),                        # creation time unknown: never picked
    ]
    assert sorted(pid for pid, _parent, _line in procutil.started_under(base, table)) == [10, 11, 15]
    assert procutil.names(base, f"{base}/x") and procutil.names(base, base) and not procutil.names(base, base + "3")
