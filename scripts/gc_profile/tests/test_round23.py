"""Audit round 23 (Y1 = round 23, finding 1), offline."""

import json
import os

import pytest

from gcprofile import cli, keepalive, kernel, ledger, runtimes
from gcprofile.errors import GcError

from test_lifecycle import Clock, FakeApi, colab, created, fake_kernel, profile, session, supervise  # noqa: F401
from test_round12 import _official_store, official_cli, signed_in  # noqa: F401
from test_round19 import _lifetime
from test_round21 import NotFound, joined, leaves, open_joins


def ps_says_it_once(run_cli, endpoint):
    """The next ps closes the join left open and says it, in its JSON; the one after says nothing."""
    code, _, err, data = run_cli("ps", json_out=True)
    assert code == 0 and [w["endpoint"] for w in data["tailnetWarnings"]] == [endpoint]
    assert "admin console" in data["tailnetWarnings"][0]["tailnetWarning"] and err.count("admin console") == 1
    assert leaves(endpoint)[-1]["reason"] == "runtime_ended_node_unverified" and not open_joins()
    _, _, err, data = run_cli("ps", json_out=True)
    assert data["tailnetWarnings"] == [] and "admin console" not in err


# ---- Y1: a keep-alive leaves a join whose key gc_profile did not mint open, at its exec too --------------------------

def test_a_keepalive_listing_check_leaves_a_file_join_for_ps(colab, run_cli, monkeypatch, capsys):  # Y1
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    state, calls = supervise(monkeypatch)
    assert state["stopReason"] == "runtime_gone" and calls == []
    assert open_joins() == {"m-s-1"} and "admin console" not in capsys.readouterr().err
    ps_says_it_once(run_cli, "m-s-1")


def test_a_keepalive_exec_that_finds_the_runtime_gone_leaves_a_file_join_for_ps(colab, run_cli, monkeypatch,
                                                                                capsys):  # Y1
    colab["alpha"] = api = FakeApi("m-s-1", proxy=False)  # listed at the listing check...
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")

    def reclaimed_meanwhile(runtime, code, hook):  # ...gone by the exec: the kernel 404s, its proxy too
        api.live.clear()
        raise NotFound()

    fake_kernel(monkeypatch, reclaimed_meanwhile)
    monkeypatch.setattr(kernel, "_status", lambda error: 404)
    clock = Clock()
    monkeypatch.setattr(keepalive.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(keepalive.time, "sleep", clock.sleep)
    monkeypatch.setattr(keepalive.signal, "signal", lambda *a: None)
    keepalive._merge(profile(), "dev", state="starting", startingPid=os.getpid(),
                     startingPidStarted=keepalive.process_started(os.getpid()))
    keepalive.run(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1, endpoint="m-s-1")
    assert keepalive.status(profile(), "dev")["stopReason"] == "runtime_gone"
    assert [e["note"] for e in ledger.entries() if e["event"] == "runtime.gone"] == ["confirmed gone at exec"]
    assert open_joins() == {"m-s-1"} and "admin console" not in capsys.readouterr().err
    ps_says_it_once(run_cli, "m-s-1")


def test_an_exec_with_defer_unminted_leaves_the_join_and_says_nothing(colab, monkeypatch, capsys):  # Y1
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    joined("m-s-1", "file")

    def gone(runtime, code, hook):
        raise NotFound()

    fake_kernel(monkeypatch, gone)
    monkeypatch.setattr(kernel, "_status", lambda error: 404)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "x", defer_unminted=True)
    assert caught.value.reason == "runtime_gone" and not caught.value.details
    assert open_joins() == {"m-s-1"} and "admin console" not in capsys.readouterr().err


# ---- Y3: up, measure lifetime and a pass-through ---------------------------------------------------------------------

def test_up_that_finds_an_earlier_runtime_gone_carries_its_tailnet_warning(colab, run_cli):  # Y3
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    code, _, err, data = run_cli("up", "dev", json_out=True)
    assert code == 0 and data["changed"] is True and data["endpoint"] == "m-s-new0"
    (warning,) = data["tailnetWarnings"]
    assert warning["name"] == "dev" and warning["endpoint"] == "m-s-1" and "admin console" in warning["tailnetWarning"]
    assert err.count("admin console") == 1 and not open_joins()


def test_up_that_then_fails_keeps_the_tailnet_warning_in_its_error(colab, run_cli):  # Y3
    colab["alpha"] = api = FakeApi(proxy=False)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")

    def refused(*a, **k):
        raise GcError("too_many_assignments", "no more")

    api.assign = refused
    code, _, _, data = run_cli("up", "dev", json_out=True)
    assert code != 0 and data["error"]["reason"] == "too_many_assignments"
    assert [w["endpoint"] for w in data["error"]["details"]["tailnetWarnings"]] == ["m-s-1"]


def test_up_without_a_tailnet_warning_has_no_such_key(colab, run_cli):  # Y3
    code, _, _, data = run_cli("up", "dev", json_out=True)
    assert code == 0 and "tailnetWarnings" not in data


def test_a_lifetime_reclaim_puts_the_tailnet_warning_in_the_manifest_and_answer(colab, run_cli, monkeypatch,
                                                                                tmp_path):  # Y3
    joined("m-s-new0", "file", name=None)  # the endpoint measure lifetime's assign gets from the fake
    code, data, _ = _lifetime(monkeypatch, run_cli, tmp_path, colab["alpha"], lambda t: t >= 110)
    assert code == 0 and data["reclaimed"] is True and "admin console" in data["tailnetWarning"]
    manifest = json.loads((tmp_path / data["run"] / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["tailnetWarning"] == data["tailnetWarning"] and not open_joins()


def test_a_session_a_passthrough_dropped_leaves_a_file_join_for_ps(colab, signed_in, monkeypatch, capsys,
                                                                   run_cli):  # Y3
    colab["alpha"] = FakeApi("m-s-2", proxy=False)
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    created("m-s-1", name="dev")
    created("m-s-2", name="w2")
    joined("m-s-1", "file")
    official_cli(monkeypatch, lambda argv: _official_store().remove("dev"))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert "dev" not in runtimes._local_sessions(profile())  # confirmed gone, dropped
    assert open_joins() == {"m-s-1"} and "admin console" not in capsys.readouterr().err
    ps_says_it_once(run_cli, "m-s-1")


# ---- Y4: ps's tailnetWarnings survive a later failure of that profile's check ----------------------------------------

def test_ps_keeps_the_tailnet_warnings_said_before_a_later_failure(colab, run_cli):  # Y4
    colab["alpha"] = api = FakeApi()
    created("m-s-1", name="old")
    joined("m-s-1", "file", name="old")
    ledger.record("runtime.release", profile="alpha", name="old", endpoint="m-s-1", key="m-s-1")
    session("dev", "m-s-2")  # not listed: its check fails after the join above was closed

    def broken(*a, **k):
        raise GcError("proxy_check_failed", "the proxy check broke")

    api.proxy_alive = broken
    code, _, err, data = run_cli("ps", "--all", json_out=True)
    assert data["partial"] is True and [p["profile"] for p in data["problems"]] == ["alpha"]
    assert [(w["profile"], w["name"], w["endpoint"]) for w in data["tailnetWarnings"]] == [("alpha", "old", "m-s-1")]
    assert err.count("admin console") == 1 and not open_joins()


# ---- Y6: down --forget's warning names the runtime's endpoint, as every other path's does ----------------------------

def test_down_forget_prefixes_its_tailnet_warning_with_the_endpoint(colab, run_cli):  # Y6
    colab["alpha"] = FakeApi(backend="public")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    joined("m-s-1", "file")
    code, _, err, _ = run_cli("down", "dev", "--forget", json_out=True)
    assert code == 0 and "warn: m-s-1: Its tailnet node gc-m-s-1" in err
