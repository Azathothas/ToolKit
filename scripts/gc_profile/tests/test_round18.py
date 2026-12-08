"""Audit round 18 (T1 = round 18, finding 1), offline. The launcher side of T4 is in test_launchers.py."""

import os
import threading

import pytest

from gcprofile import cli, kernel, keepalive, ledger, runtimes, spawn, throttle
from gcprofile.output import ENV_SYNC_FAILED

from test_lifecycle import FakeApi, colab, created, events, listing, profile, session, supervise  # noqa: F401
from test_round12 import official_cli, signed_in  # noqa: F401
from test_round13 import _stand_in


def _open_runtimes():
    return {i["endpoint"] for i in ledger.open_items() if i["event"] == "runtime.create"}


# ---- T1: a proxy that answers is alive; the listing and the meter are one service ----------------------------------

def test_a_listing_and_meter_glitch_does_not_end_a_live_keepalive(colab, monkeypatch):  # T1
    """Colab's listing lacks the runtime and its meter counts nothing (one service, one glitch), yet the runtime's
    own proxy answers: not gone, so the keep-alive goes on and nothing is recorded gone."""
    colab["alpha"] = FakeApi(meter=0, proxy=True)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    state, calls = supervise(monkeypatch, mode="exec", max_hours=1)
    assert state["stopReason"] == "max_hours" and len(calls) == 3
    assert not events("runtime.gone") and "m-s-1" in _open_runtimes()
    assert "dev" in runtimes._local_sessions(profile())


def test_ps_keeps_an_answering_runtime_the_listing_and_meter_both_miss(colab, run_cli):  # T1
    colab["alpha"] = FakeApi(meter=0, proxy=True)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    code, _, err, _ = run_cli("ps", json_out=True)
    assert code == 0 and "still answers; kept" in err
    assert "dev" in runtimes._local_sessions(profile()) and not events("runtime.gone")


def test_a_release_of_our_own_is_verified_while_the_proxy_lingers(colab):  # T1
    """Right after gc_profile's own unassign, the listing and the meter are enough: the proxy answering 200 for
    another minute or two does not make `down` report the release unverified."""
    api = FakeApi(meter=0, proxy=True)
    lingering = {"endpoint": "m-s-1", "url": "https://m-s-1.colab.dev", "token": "T", "wait": 0}
    assert runtimes.verify_gone(api, released=True, **lingering) is True
    assert runtimes.verify_gone(api, released=None, **lingering) is True  # its unassign route answered 404
    api.meter = 1  # the meter still counts it (a listing that lags): not yet
    assert runtimes.verify_gone(api, released=None, **lingering) is None
    # down end to end: unassigned, gone from the listing, counted by nobody, its proxy still answering.
    colab["alpha"] = FakeApi("m-s-1", proxy=True)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    result = runtimes.release_tracked(colab["alpha"], profile(), "m-s-1", name="dev",
                                      state=runtimes._local_sessions(profile())["dev"])
    assert result["verifiedGone"] is True and result["error"] is None and events("runtime.release")


def test_released_endpoints_honour_a_later_create(colab, run_cli):  # T1
    records = [{"event": "runtime.gone", "endpoint": "m-s-1"}, {"event": "runtime.release", "endpoint": "m-s-2"},
               {"event": "runtime.create", "endpoint": "m-s-1"}, {"event": "runtime.create", "endpoint": "m-s-3"},
               {"event": "runtime.gone", "endpoint": "m-s-3"}]
    assert ledger.released_endpoints(records) == {"m-s-2", "m-s-3"}
    assert set(ledger.ended(records)) == {"m-s-2", "m-s-3"} == set(runtimes._ended(records))
    # A runtime seen gone by mistake, then adopted: ps --repair restores its session again.
    colab["alpha"] = FakeApi("m-s-1")
    created("m-s-1", name="dev")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1")
    created("m-s-1", name="dev", purpose="adopt")
    code, _, err, _ = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and "dev" in runtimes._local_sessions(profile()), err


# ---- T2: the meter is the tunnel's ---------------------------------------------------------------------------------

def test_on_the_public_backend_the_meter_is_no_signal(colab, run_cli):  # T2
    api = FakeApi(meter=0, proxy=None, backend="public")
    assert api.meter_agrees(0) is None
    assert api.confirm_gone(endpoint="m-s-1") is None  # no proxy to ask, and the tunnel's meter says nothing
    api.proxy = True
    assert api.confirm_gone(endpoint="m-s-1", url="https://m-s-1.colab.dev", token="T") is False
    assert runtimes.verify_gone(api, endpoint="m-s-1", released=None, url="https://m-s-1.colab.dev", token="T",
                                wait=0) is None
    api.proxy = False
    assert api.confirm_gone(endpoint="m-s-1", url="https://m-s-1.colab.dev", token="T") is True
    tunnel = FakeApi(meter=0)
    assert tunnel.meter_agrees(0) is True and tunnel.confirm_gone(endpoint="m-s-1") is True
    # ps: a ledger runtime with no session, not listed, and a meter of another backend: kept open.
    colab["alpha"] = FakeApi(meter=0, backend="public")
    created("m-s-9", name="w9")
    code, _, err, _ = run_cli("ps", json_out=True)
    assert code == 0 and "m-s-9" in _open_runtimes() and "no second signal exists on the public backend" in err


# ---- T3, T7: a reconciled session's assignment time is unknown; the activity has a source --------------------------

def test_a_reconciled_session_has_no_creation_time(colab, run_cli):  # T3, T7
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")  # a session the ledger has no runtime.create for: recorded by ps, reconciled
    _, _, _, data = run_cli("ps", json_out=True)
    record = events("runtime.create")[-1]
    assert record["purpose"] == "reconciled" and "assignedAt" in record and record["assignedAt"] is None
    row = data["runtimes"][0]
    assert row["createdAt"] is None and row["ageMinutes"] is None and row["age"] is None
    assert row["expectedReclaimAt"] is None and row["lastActivityAt"] is None
    kernel.note_activity(profile(), "m-s-1", source="ssh")
    _, _, _, data = run_cli("ps", json_out=True)
    row = data["runtimes"][0]
    at = ledger.parse_at(row["lastActivityAt"])
    assert row["createdAt"] is None and row["lastActivitySource"] == "ssh"
    assert row["lastKernelActivityAt"] == row["lastActivityAt"]  # the deprecated alias
    assert ledger.parse_at(row["expectedReclaimAt"]) == at + runtimes.IDLE_RECLAIM


def test_timing_reports_the_activity_and_its_source(colab, run_cli):  # T7
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    _, _, _, data = run_cli("ps", json_out=True)
    row = data["runtimes"][0]
    assert row["createdAt"] is not None and row["lastActivityAt"] is None and row["lastActivitySource"] is None
    assert ledger.parse_at(row["expectedReclaimAt"]) == ledger.parse_at(row["createdAt"]) + runtimes.IDLE_RECLAIM
    kernel.note_activity(profile(), "m-s-1")
    assert kernel.activity(profile(), "m-s-1")[1] == "kernel"
    row = run_cli("ps", json_out=True)[3]["runtimes"][0]
    assert row["lastActivitySource"] == "kernel" and row["lastKernelActivityAt"] == row["lastActivityAt"]
    # A file from before sources were recorded: its time, no source.
    kernel._activity_path(profile(), "m-s-1").write_text("2030-01-01T00:00:00Z", encoding="ascii")
    assert kernel.activity(profile(), "m-s-1") == ("2030-01-01T00:00:00Z", None)
    timing = runtimes._timing(None, "2030-01-01T00:00:00Z", None)
    assert timing["expectedReclaimAt"] == "2030-01-01T02:55:00Z" and timing["lastActivitySource"] is None


# ---- T4: the launchers' failed sync reaches gc_profile, which reports it in its own contract ------------------------

def test_a_failed_sync_is_a_warning_in_the_json_answer(two_profiles, monkeypatch, run_cli):  # T4
    monkeypatch.setenv("GC_PROFILE_ENV_SYNC_FAILED", "1")
    code, _, err, data = run_cli("version", json_out=True)
    assert code == 0 and data["warnings"] == [ENV_SYNC_FAILED]
    assert "GC_PROFILE_ENV_SYNC_FAILED" not in os.environ  # no child inherits it
    assert "env_sync_failed" not in err  # the launcher said it on stderr already
    monkeypatch.setenv("GC_PROFILE_ENV_SYNC_FAILED", "1")
    code, out, err, _ = run_cli("version")
    assert code == 0 and "env_sync_failed" not in out + err
    monkeypatch.setenv("GC_PROFILE_ENV_SYNC_FAILED", "1")
    code, _, _, data = run_cli("-p", "nobody", "ps", json_out=True)  # an error answer carries it too
    assert code != 0 and data["ok"] is False and data["warnings"] == [ENV_SYNC_FAILED]
    code, _, _, data = run_cli("version", json_out=True)
    assert "warnings" not in data


def test_a_failed_sync_comes_first_among_a_commands_own_warnings(colab, monkeypatch, run_cli):  # T4
    colab["alpha"].listing_error = runtimes.GcError("network", "down")
    monkeypatch.setenv("GC_PROFILE_ENV_SYNC_FAILED", "1")
    code, _, _, data = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and data["warnings"][0] == ENV_SYNC_FAILED and len(data["warnings"]) == 2


# ---- T5: an SSH session that never connected notes no activity ------------------------------------------------------

@pytest.mark.parametrize("command, failed", [("ssh", 255), ("proxy", 1), ("proxy", 2)])
def test_an_ssh_session_that_never_connected_notes_nothing(colab, signed_in, monkeypatch, command, failed):  # T5
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    official_cli(monkeypatch, lambda argv: failed)
    assert cli.main([command, "dev"]) == failed
    assert kernel._raw_activity(profile(), "m-s-1") is None  # no file was there, none is left
    kernel._activity_path(profile(), "m-s-1").write_text("2030-01-01T00:00:00Z kernel", encoding="ascii")
    assert cli.main([command, "dev"]) == failed
    assert kernel._raw_activity(profile(), "m-s-1") == "2030-01-01T00:00:00Z kernel"  # put back as it was


@pytest.mark.parametrize("command, code", [("ssh", 0), ("ssh", 3), ("proxy", 0), ("proxy", 130)])
def test_an_ssh_session_that_connected_notes_its_source(colab, signed_in, monkeypatch, command, code):  # T5, T7
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    seen = []
    official_cli(monkeypatch, lambda argv: seen.append(kernel.activity(profile(), "m-s-1")) or code)
    assert cli.main([command, "dev"]) == code
    assert seen[0][1] == command  # noted as it started
    when, source = kernel.activity(profile(), "m-s-1")
    assert when is not None and source == command  # and as it ended (a remote exit code, a SIGHUP's 130)


def test_activity_noted_meanwhile_is_not_taken_back(colab, signed_in, monkeypatch):  # T5
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")

    def exec_meanwhile(argv):
        kernel._activity_path(profile(), "m-s-1").write_text("2030-01-01T00:00:00Z kernel", encoding="ascii")
        return 255

    official_cli(monkeypatch, exec_meanwhile)
    assert cli.main(["ssh", "dev"]) == 255
    assert kernel._raw_activity(profile(), "m-s-1") == "2030-01-01T00:00:00Z kernel"


# ---- T6: keepalive.start is never left open after its supervisor stopped ---------------------------------------------

def test_a_supervisor_that_stops_while_its_start_records_it_leaves_no_open_start(colab, monkeypatch):  # T6
    """The supervisor stops (its runtime gone) right after `start` read its record and before its keepalive.start
    line: that line used to come after the supervisor's keepalive.stop, and stayed open for good."""
    session("dev", "m-s-1")
    monkeypatch.setattr(spawn, "spawn_detached", lambda argv, **kwargs: {"pid": os.getpid(), "path": "detached"})
    real_record = ledger.record
    stopper: list = []

    def supervisor_stops():
        keepalive._merge(profile(), "dev", state="stopped", stopReason=keepalive.RUNTIME_GONE, stopMethod="supervisor")
        real_record("keepalive.stop", profile="alpha", name="dev", key="alpha/dev", reason=keepalive.RUNTIME_GONE)

    def record(event, **fields):
        if event == "keepalive.start" and not stopper:
            stopper.append(threading.Thread(target=supervisor_stops))
            stopper[0].start()
            stopper[0].join(timeout=1.0)  # it cannot finish while `start` holds the record's lock
        return real_record(event, **fields)

    monkeypatch.setattr(ledger, "record", record)
    keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    stopper[0].join(timeout=30)
    assert not stopper[0].is_alive()
    kinds = [e["event"] for e in ledger.entries() if e["event"].startswith("keepalive.")]
    assert kinds == ["keepalive.start", "keepalive.stop"]
    assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]


def test_a_supervisor_stopped_before_start_records_it_is_closed_by_start(colab, monkeypatch):  # T6
    session("dev", "m-s-1")

    def spawn_and_stop(argv, **kwargs):  # it ran, recorded itself and stopped before `start` got its lock back
        token = argv[argv.index("--spawn-token") + 1]
        keepalive.record_self(profile(), "dev", os.getpid(), keepalive.process_started(os.getpid()), token=token)
        keepalive._merge(profile(), "dev", state="stopped", stopReason=keepalive.RUNTIME_GONE, stopMethod="supervisor")
        ledger.record("keepalive.stop", profile="alpha", name="dev", key="alpha/dev", reason=keepalive.RUNTIME_GONE)
        return {"pid": os.getpid(), "path": "detached"}

    monkeypatch.setattr(spawn, "spawn_detached", spawn_and_stop)
    result = keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert result["superseded"] is True
    assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]


# ---- T8: systemctl show for a unit the manager does not know -----------------------------------------------------

# `systemctl --user show -p ActiveState,Result,ExecMainStatus,LoadState -- UNIT` for a unit the manager has no
# record of (one --collect unloaded once it ended): exit 0, LoadState=not-found, ActiveState=inactive, and the
# service properties at their defaults. Reconstructed from systemd's documented behaviour (systemctl(1): show
# prints the properties of a unit that is not loaded too, LoadState=not-found), not captured on a live host: the
# properties come in systemd's own order (the Service interface's, then the Unit's), not the order asked for.
SHOW_NOT_FOUND = "Result=success\nExecMainStatus=0\nLoadState=not-found\nActiveState=inactive\n"

FAKE_SHOW = r'''
import os, sys
assert sys.argv[1:4] == ["--user", "show", "-p"], sys.argv
sys.stdout.write(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "show.txt")).read())
'''


def test_systemctl_show_of_an_unknown_unit_reads_as_ended(tmp_path, monkeypatch):  # T8
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stand_in(bin_dir, "systemctl", FAKE_SHOW)
    (bin_dir / "show.txt").write_text(SHOW_NOT_FOUND, encoding="ascii")
    env = {**os.environ, "PATH": str(bin_dir)}
    state = spawn.unit_state("gc-ka-alpha-dev-0123abcd", env)
    assert state == {"ActiveState": "inactive", "Result": "success", "LoadState": "not-found"}
    assert state["ActiveState"] not in spawn.UNIT_UP  # ended, with no exit code to report
    monkeypatch.setenv("PATH", str(bin_dir))
    assert keepalive._unit_up({"unit": "gc-ka-alpha-dev-0123abcd"}) is False


# ---- T9: ps does not reconcile a session a running `colab new` will record itself ----------------------------------

def test_ps_leaves_a_session_to_the_colab_new_that_holds_the_assign_lock(colab, run_cli):  # T9
    colab["alpha"] = FakeApi("m-s-7")
    session("fresh", "m-s-7")  # what a `colab new` still running has written (its guard records it as it ends)
    with throttle.assign_lock(profile()):
        code, _, _, _ = run_cli("ps", json_out=True)
        assert code == 0 and not events("runtime.create")
    assert not throttle.assign_busy(profile())
    run_cli("ps", json_out=True)
    assert [e["purpose"] for e in events("runtime.create")] == ["reconciled"]
