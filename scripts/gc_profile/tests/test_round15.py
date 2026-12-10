"""Audit round 15 (Q1 = round 15, finding 1), offline."""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from gcprofile import cli, fsutil, keepalive, ledger, runtimes, sessionstore, spawn
from gcprofile.config import ledger_path, sessions_path
from gcprofile.errors import GcError
from gcprofile.sessionstore import absorb

from test_lifecycle import FakeApi, colab, created, events, listing, profile, session  # noqa: F401
from test_round12 import _entry, _gc, _official_store, official_cli, signed_in  # noqa: F401
from test_round14 import _endpoints, _full, _state, _store


# ---- Q1: `colab new -s NAME` / `run -s NAME` with a NAME the profile has --------------------------------------------

@pytest.mark.parametrize("words", [["new", "-s", "dev"], ["start", "--session=DEV"], ["run", "x.py", "-s", "dev"]],
                         ids=["new", "start-case", "run"])
def test_a_new_runtime_under_a_name_the_profile_has_is_refused(colab, signed_in, monkeypatch, run_cli, words):  # Q1
    session("dev", "m-s-1")
    ran = official_cli(monkeypatch, lambda argv: None)
    monkeypatch.setattr("gcprofile.upstream._tee", lambda p, argv, env: ran.append(argv) or (0, ""))
    code, out, _, _ = run_cli("--json", "colab", "--", *words)
    data = json.loads(out)
    assert code == 1 and data["error"]["reason"] == "session_exists" and "'dev'" in data["error"]["message"]
    assert ran == [] and colab["alpha"].assigned == []
    official_cli(monkeypatch, lambda argv: None)
    assert cli.main(["colab", "--", "new", "-s", "w2"]) == 0  # a free name goes ahead


def test_a_passthrough_says_which_new_runtime_it_renamed(colab, signed_in, monkeypatch, capsys):  # Q1
    colab["alpha"] = FakeApi("m-b")
    session("b", "m-b")
    guards = []
    real = runtimes._store

    def store(p):  # keep the guard's answer: what end_passthrough returned
        found = real(p)
        end = found.end_passthrough
        found.end_passthrough = lambda handed: guards.append(end(handed)) or guards[-1]
        return found

    monkeypatch.setattr(runtimes, "_store", store)
    official_cli(monkeypatch, lambda argv: _official_store().add(_state("b", "m-b2")))  # a parallel pick of "b"
    assert cli.main(["colab", "--", "run", "x.py"]) == 0
    assert _endpoints() == {"b": "m-b", "a-mb2": "m-b2"}
    assert guards[-1]["renamed"] == {"b": "a-mb2"}
    err = capsys.readouterr().err
    assert "info: the official CLI named a new runtime 'b'" in err and "'a-mb2' (m-b2)" in err


# ---- Q2: a Windows start waits for the supervisor to record itself -----------------------------------------------

CRASH = [sys.executable, "-c", "raise SystemExit(3)"]
LATE = "import sys, time; time.sleep(1.5); open(sys.argv[1], 'w').write('ok')"


def _windows_path(monkeypatch, path):
    """spawn_detached down `path` with real children: detached (in no job), breakaway (Popen without the
    flags, which a job may refuse here), or WMI (stood in by a plain Popen; conftest refuses real WMI)."""
    children = []
    real = subprocess.Popen

    def popen(argv, **kwargs):
        kwargs["creationflags"] &= ~(subprocess.CREATE_BREAKAWAY_FROM_JOB | spawn._SUSPENDED)
        children.append(real(argv, **kwargs))
        return children[-1]

    if path == "breakaway":
        monkeypatch.setattr(spawn, "in_job", lambda: True)
        monkeypatch.setattr(spawn.subprocess, "Popen", popen)
        monkeypatch.setattr(spawn, "_in_any_job", lambda p: False)
        monkeypatch.setattr(spawn, "_resume", lambda p: None)
    elif path == "wmi":
        monkeypatch.setattr(spawn, "in_job", lambda: True)
        monkeypatch.setattr(spawn, "_in_any_job", lambda p: True)  # a silent, partial breakaway: killed, then WMI

        def wmi(argv, **kwargs):
            children.append(real(argv, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW))
            return children[-1].pid

        monkeypatch.setattr(spawn, "_wmi_spawn", wmi)
    return children


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows spawn paths")
@pytest.mark.parametrize("path", ["detached", "breakaway", "wmi"])
def test_a_windows_start_fails_when_the_process_exits_before_it_says_it_started(monkeypatch, tmp_path, path):  # Q2
    children = _windows_path(monkeypatch, path)
    result = spawn.spawn_detached(CRASH, log_path=tmp_path / "x.log", ready=lambda: False)
    assert result["path"] == path and "exited" in result["failed"]
    if path != "wmi":  # a WMI bootstrap's code is not the command's
        assert "code 3" in result["failed"]
    for child in children:
        child.wait(30)


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows spawn paths")
@pytest.mark.parametrize("path", ["detached", "breakaway", "wmi"])
def test_a_windows_start_waits_for_a_late_ready(monkeypatch, tmp_path, path):  # Q2
    children = _windows_path(monkeypatch, path)
    marker = tmp_path / "ready"
    result = spawn.spawn_detached([sys.executable, "-c", LATE, str(marker)], log_path=tmp_path / "x.log",
                                  ready=marker.exists)
    assert result["path"] == path and "failed" not in result and marker.exists()
    for child in children:
        child.wait(30)


STAND_IN_MAIN = r'''
import json, os, sys, time
argv = sys.argv[1:]
token = argv[argv.index("--spawn-token") + 1]
time.sleep(1.5)  # late, well within spawn.READY_SECONDS
path = os.environ["GC_PROFILE_TEST_RECORD"]
with open(path, encoding="utf-8") as handle:
    record = json.load(handle)
if record.get("spawnToken") == token:  # what record_self writes
    record.update(state="running", pid=os.getpid(), pidFrom="supervisor")
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.replace(path + ".tmp", path)
open(os.environ["GC_PROFILE_TEST_DONE"], "w").write("done")
'''


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows spawn paths")
@pytest.mark.parametrize("kind", ["crashes-at-import", "records-late"])
def test_keepalive_start_on_windows_waits_for_the_supervisor(colab, monkeypatch, tmp_path, run_cli, kind):  # Q2
    """A stand-in `gcprofile` package first on PYTHONPATH (the allowlisted environment passes it) is what
    the supervisor's `python -P -m gcprofile ...` runs."""
    stand_in = tmp_path / "stand-in" / "gcprofile"
    stand_in.mkdir(parents=True)
    done = tmp_path / "done"
    if kind == "crashes-at-import":
        (stand_in / "__init__.py").write_text("raise ImportError('a stand-in broken at import')\n", encoding="utf-8")
    else:
        (stand_in / "__init__.py").write_text("", encoding="utf-8")
        (stand_in / "__main__.py").write_text(STAND_IN_MAIN, encoding="utf-8")
    session("dev", "m-s-1")
    monkeypatch.setattr(keepalive, "background_python", lambda: sys.executable)
    monkeypatch.setenv("PYTHONPATH", str(stand_in.parent))
    monkeypatch.setenv("GC_PROFILE_TEST_RECORD", str(keepalive._state_path(profile(), "dev")))
    monkeypatch.setenv("GC_PROFILE_TEST_DONE", str(done))
    code, _, _, data = run_cli("keepalive", "start", "dev", json_out=True)
    record = json.loads(keepalive._state_path(profile(), "dev").read_text(encoding="utf-8"))
    if kind == "crashes-at-import":
        assert code == 1 and data["error"]["reason"] == "keepalive_start_failed"
        assert "exited (code 1)" in data["error"]["message"]
        assert record["state"] == "stopped" and record["stopReason"] == keepalive.START_FAILED
        assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]
        assert "a stand-in broken at import" in keepalive._log_path(profile(), "dev").read_text(encoding="utf-8")
    else:
        assert code == 0 and data["ok"] is True and done.exists()  # it returned only once the record said so
        assert record["pidFrom"] == "supervisor"
        deadline = time.monotonic() + 30
        while keepalive.process_started(record["pid"]) and time.monotonic() < deadline:
            time.sleep(0.1)  # the stand-in ends by itself


# ---- Q3: one torn line never hides the ledger -------------------------------------------------------------------

def test_a_torn_non_ascii_line_hides_only_itself(isolated):  # Q3
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    whole = json.dumps({"event": "runtime.create", "endpoint": "m-1", "note": "caf\u00e9"}, ensure_ascii=False)
    torn = json.dumps({"event": "runtime.create", "endpoint": "m-2", "note": "caf\u00e9"}, ensure_ascii=False)
    torn = torn.encode("utf-8")[:torn.encode("utf-8").index("\u00e9".encode("utf-8")) + 1]  # cut inside the e-acute
    path.write_bytes(whole.encode("utf-8") + b"\n" + torn)  # what an older version left, killed mid-append
    ledger.record("runtime.create", profile="alpha", endpoint="m-3", key="m-3", note="\u4e2d\u6587")
    ledger.record("runtime.create", profile="alpha", endpoint="m-4", key="m-4")
    # The append after the tear starts a line of its own (round 16, R2): only the torn line is lost.
    assert [e["endpoint"] for e in ledger.entries()] == ["m-1", "m-3", "m-4"]
    assert path.read_bytes().split(b"\n")[-2].isascii()  # written ASCII-only now: no tear splits a character
    assert fsutil.read_jsonl(path)[0]["note"] == "caf\u00e9"


# ---- Q4: a ledger that cannot be read never breaks a read of the sessions -----------------------------------------

def test_an_unreadable_ledger_takes_nothing_new_and_warns_once(colab, monkeypatch, capsys):  # Q4
    session("dev", "m-s-1")
    _official_store().add(_state("new", "m-n"))

    def unreadable(records=None):
        raise PermissionError(13, "held open")

    monkeypatch.setattr(sessionstore, "_WARNED", [])
    with monkeypatch.context() as patched:  # never monkeypatch.undo(): it would drop the test's isolation too
        patched.setattr(ledger, "released_endpoints", unreadable)
        assert _endpoints() == {"dev": "m-s-1"} and _endpoints() == {"dev": "m-s-1"}  # the safe direction
    assert capsys.readouterr().err.count("warn: could not read the ledger") == 1
    assert _endpoints() == {"dev": "m-s-1", "new": "m-n"}  # readable again: taken


# ---- Q5: the one-time import by repair's rule ----------------------------------------------------------------------

def test_the_one_time_import_leaves_released_runtimes_out_and_names_each_once(colab):  # Q5
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"a": _entry("a", "m-a"), "b": _entry("b", "m-b"), "B": _entry("B", "m-c")}),
                    encoding="utf-8")
    ledger.record("runtime.release", profile="alpha", name="a", endpoint="m-a", key="m-a")
    assert _endpoints() == {"b": "m-b", "a-mc": "m-c"}
    session("w2", "m-s-2")
    assert _endpoints() == {"b": "m-b", "a-mc": "m-c", "w2": "m-s-2"}


# ---- Q6 / Q7: ps --repair and adopt never duplicate or bring back --------------------------------------------------

def test_ps_repair_restores_only_runtimes_with_no_session_unreleased_and_this_profiles(colab, run_cli):  # Q6
    colab["alpha"].live = [listing("m-s-1"), listing("m-s-2"), listing("m-s-3"), listing("m-s-4")]
    session("x", "m-s-1")
    created("m-s-1", name="dev")       # already named x: never a second session
    created("m-s-2", name="w2")
    ledger.record("runtime.release", profile="alpha", name="w2", endpoint="m-s-2", key="m-s-2")  # released
    created("m-s-3", who="beta", name="b3")  # another profile's record
    created("m-s-4", name="w4")       # this one is restored
    code, _, _, data = run_cli("ps", "--repair", json_out=True)
    # Round 27 (AC1): m-s-2 is still listed, so its release record was wrong: ps reopens it (`relisted`), and
    # then it is a runtime with no session like m-s-4.
    assert [r["endpoint"] for r in data["relisted"]] == ["m-s-2"]
    assert code == 0 and _endpoints() == {"x": "m-s-1", "w2": "m-s-2", "w4": "m-s-4"}


def test_adopt_refuses_a_runtime_that_has_a_session_under_another_name(colab, run_cli):  # Q6
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    code, _, _, data = run_cli("adopt", "m-s-1", "--name", "other", json_out=True)
    assert code == 1 and data["error"]["reason"] == "session_exists" and "'dev'" in data["error"]["message"]
    assert "down dev" in data["error"]["hint"] and _endpoints() == {"dev": "m-s-1"}


def test_adopt_records_the_backend_the_runtime_was_created_on(colab, run_cli):  # Q7
    colab["alpha"].live = [listing("m-s-9"), listing("m-s-8")]
    ledger.record("runtime.create", profile="alpha", endpoint="m-s-9", key="m-s-9", backend="public",
                  purpose="passthrough", unconfirmed=True)
    assert run_cli("adopt", "m-s-9", "--name", "found", json_out=True)[0] == 0
    assert run_cli("adopt", "m-s-8", "--name", "other", json_out=True)[0] == 0  # none earlier: the profile's
    assert {e["endpoint"]: e["backend"] for e in events("runtime.create") if e.get("purpose") == "adopt"} == {
        "m-s-9": "public", "m-s-8": "tunnel"}


# ---- Q8: ps --repair repairs the local file without Colab ----------------------------------------------------------

def test_ps_repair_repairs_the_local_file_when_colab_cannot_be_listed(colab, run_cli):  # Q8
    session("dev", "m-s-1")
    _gc().write_text("{", encoding="utf-8")
    colab["alpha"] = GcError("colab_unavailable", "Colab did not answer.")
    code, _, err, data = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and data["ok"] is True
    assert "aside" in err and "restoring lost ones from the ledger needs the listing and was skipped" in err
    assert _endpoints() == {"dev": "m-s-1"}  # rebuilt from sessions.json
    colab["alpha"] = GcError("colab_unavailable", "Colab did not answer.")
    code, _, _, data = run_cli("ps", json_out=True)  # without --repair the listing's failure is the answer
    assert code == 1


# ---- Q11: the official CLI's token only when it is later and still ahead ----------------------------------------

def test_absorb_keeps_gc_profiles_token_on_a_tie_unknown_or_past_expiry():  # Q11
    ahead = fsutil.iso(datetime.now(timezone.utc) + timedelta(hours=1))
    past = fsutil.iso(datetime.now(timezone.utc) - timedelta(hours=1))
    unknown = _full("a", "m-a", token="OURS", token_expires_at=None)
    mine = _full("a", "m-a", token="OURS", token_expires_at=ahead)
    none = set
    assert absorb({"a": unknown}, {"a": _full("a", "m-a", token="OLD", token_expires_at=past)}, none)["a"][
        "token"] == "OURS"
    assert absorb({"a": mine}, {"a": _full("a", "m-a", token="TIE", token_expires_at=ahead)}, none)["a"][
        "token"] == "OURS"
    assert absorb({"a": unknown}, {"a": _full("a", "m-a", token="NEW", token_expires_at=ahead)}, none)["a"][
        "token"] == "NEW"


# ---- Q14: every set-aside copy kept, for 30 days -----------------------------------------------------------------

def test_each_repair_keeps_its_own_damaged_copy_for_30_days(colab):  # Q14
    session("dev", "m-s-1")
    for text in ("{first", "{second"):
        _gc().write_text(text, encoding="utf-8")
        assert "aside" in _store().repair()
    kept = sorted(p.read_text(encoding="utf-8") for p in _gc().parent.glob("sessions.gc.json.damaged-*"))
    assert kept == ["{first", "{second"]
    old = _gc().with_name("sessions.gc.json.damaged")  # round 14's name
    old.write_text("{", encoding="utf-8")
    month = time.time() - 31 * 86400
    os.utime(old, (month, month))
    session("w2", "m-s-2")  # any write sweeps
    assert not old.exists() and len(list(_gc().parent.glob("sessions.gc.json.damaged-*"))) == 2
    assert all(".damaged-" in name for name in _store().diagnose()["leftovers"])


# ---- Q15: what is unreadable, said as it is -----------------------------------------------------------------------

def test_a_torn_plain_file_before_the_import_is_not_called_gc_profiles_copy(colab):  # Q15
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"a": {"na', encoding="utf-8")
    with pytest.raises(GcError) as caught:
        session("w2", "m-s-2")
    assert "sessions.json does not parse" in caught.value.message and "gc_profile's copy" not in caught.value.message
    _gc().write_text("{", encoding="utf-8")
    with pytest.raises(GcError) as caught:
        session("w2", "m-s-2")
    assert "gc_profile's copy of the sessions" in caught.value.message


# ---- Q16: help words decided by the parser -----------------------------------------------------------------------

def test_help_words_are_read_by_the_parser_and_never_skip_the_guard(colab, signed_in, monkeypatch, run_cli):  # Q16
    ran = official_cli(monkeypatch, lambda argv: None)
    _gc().parent.mkdir(parents=True, exist_ok=True)
    _gc().write_text("{", encoding="utf-8")  # unreadable: a command that may assign is refused
    code, out, _, _ = run_cli("--json", "colab", "--", "run", "version")  # a script named "version"
    data = json.loads(out)
    assert code == 1 and data["error"]["reason"] == "sessions_unreadable" and ran == []
    code, _, err, _ = run_cli("colab", "--", "-h", "--config", "other.json")  # help or not: refused
    assert code == 2 and "cannot be given to the official CLI" in err and ran == []
    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: pytest.fail("help needs no sign-in"))
    for words in (["new", "-h"], ["help", "new"], ["--help"], ["version"]):
        assert run_cli("colab", "--", *words)[0] == 0
    assert ran == [["new", "-h"], ["help", "new"], ["--help"], ["version"]]
