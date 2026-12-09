"""Audit round 21 (W1 = round 21, finding 1), offline."""

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gcprofile import cli, fsutil, keepalive, kernel, ledger, runtimes
from gcprofile.config import profile_dir
from gcprofile.errors import GcError

from test_lifecycle import (FakeApi, age_orphan_misses, ago, colab, created, events, fake_kernel, listing,  # noqa: F401
                            profile, session, supervise)
from test_round12 import _official_store, official_cli, signed_in  # noqa: F401
from test_round19 import _lifetime
from test_round20 import expired, missed

ROOT = Path(__file__).resolve().parents[1]


def joined(endpoint, source, name="dev"):
    ledger.record("tailscale.join", profile="alpha", name=name, endpoint=endpoint, key=f"ts/{endpoint}",
                  hostname=f"gc-{endpoint}", keySource=source)


def open_joins():
    return {i.get("endpoint") for i in ledger.open_items() if i.get("event") == "tailscale.join"}


def leaves(endpoint):
    return [e for e in events("tailscale.leave") if e["endpoint"] == endpoint]


# ---- W1: a runtime gone or released without a leave closes a minted key's join -------------------------------------

def test_a_lifetime_reclaim_goes_through_forget_gone(colab, run_cli, monkeypatch, tmp_path):  # W1
    joined("m-s-new0", "minted", name=None)  # the endpoint measure lifetime's assign gets from the fake
    code, data, _ = _lifetime(monkeypatch, run_cli, tmp_path, colab["alpha"], lambda t: t >= 110)
    assert code == 0 and data["reclaimed"] is True
    assert events("runtime.gone")[-1]["run"] == data["run"]
    assert leaves("m-s-new0")[-1]["reason"] == "runtime_gone" and not open_joins()
    assert not missed()


def test_a_release_closes_a_minted_join_and_warns_about_another(colab):  # W1
    colab["alpha"] = api = FakeApi("m-s-1", "m-s-2")
    created("m-s-1")
    created("m-s-2")
    joined("m-s-1", "minted", name=None)
    joined("m-s-2", "file", name=None)
    first = runtimes.release_tracked(api, profile(), "m-s-1", name=None)
    assert first["verifiedGone"] is True and "tailnetWarning" not in first
    assert leaves("m-s-1")[-1]["reason"] == "runtime_released"  # X5 (round 22)
    second = runtimes.release_tracked(api, profile(), "m-s-2", name=None)
    assert second["verifiedGone"] is True and "admin console" in second["tailnetWarning"]
    assert open_joins() == set()  # X1 (round 22): closed, the warning said once


def test_ps_closes_an_open_join_of_an_ended_runtime(colab, run_cli):  # W1
    for endpoint, source in (("m-s-1", "minted"), ("m-s-2", "file")):
        created(endpoint)
        joined(endpoint, source)
        ledger.record("runtime.release", profile="alpha", endpoint=endpoint, key=endpoint)
    created("m-s-3")
    joined("m-s-3", "minted")  # still running: its join stays
    colab["alpha"].live = [listing("m-s-3")]
    code, _, err, _ = run_cli("ps", json_out=True)
    assert code == 0 and leaves("m-s-1")[-1]["reason"] == "runtime_released"  # X5 (round 22)
    assert open_joins() == {"m-s-3"} and "gc-m-s-2" in err and "admin console" in err  # X1: closed, said once


def test_ps_no_prune_leaves_the_joins_alone(colab, run_cli):  # W1
    created("m-s-1")
    joined("m-s-1", "minted")
    ledger.record("runtime.gone", profile="alpha", endpoint="m-s-1", key="m-s-1")
    run_cli("ps", "--no-prune", json_out=True)
    assert open_joins() == {"m-s-1"}


def test_down_of_an_already_gone_runtime_closes_its_join(colab, run_cli):  # W1
    created("m-s-1", name="dev")
    joined("m-s-1", "minted")
    ledger.record("runtime.gone", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1")
    code, _, _, data = run_cli("down", "m-s-1", json_out=True)
    assert code == 0 and data["runtimes"][0]["alreadyGone"] is True and not open_joins()


# ---- W2: tailnet traffic is not activity ---------------------------------------------------------------------------

CLAIM = ("Traffic over the tailnet (SSH or otherwise) is not activity (measured): a worker reached only over the "
         "tailnet is reclaimed about 3 h after its last kernel execution; start it with `up NAME --keepalive` "
         "(exec mode).")


def test_the_docs_say_tailnet_traffic_is_not_activity():  # W2
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith("| `tailscale up"))
    assert CLAIM in row
    internals = (ROOT / "docs" / "internals.md").read_text(encoding="utf-8")
    section = internals.split("## Tailscale on a runtime (fleet workers)", 1)[1].split("\n## ", 1)[0]
    assert CLAIM in " ".join(section.split())


# ---- W3: down --forget records the proof a proxy 404 is -------------------------------------------------------------

def test_forget_after_a_proxy_404_is_verified(colab, run_cli):  # W3
    colab["alpha"] = FakeApi(proxy=False, backend="public")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    code, _, err, data = run_cli("down", "dev", "--forget", json_out=True)
    assert code == 0 and data["runtimes"][0]["verifiedGone"] is True and "WITHOUT proof" not in err
    gone = events("runtime.gone")[-1]
    assert gone["verified"] is True and gone["note"] == "down --forget: not listed, proxy answered 404"


def test_forget_without_an_answer_stays_unverified(colab, run_cli):  # W3
    colab["alpha"] = FakeApi(backend="public")  # its proxy cannot be asked
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    code, _, err, data = run_cli("down", "dev", "--forget", json_out=True)
    assert code == 0 and data["runtimes"][0]["verifiedGone"] is None and "WITHOUT proof" in err
    assert events("runtime.gone")[-1]["verified"] is False


# ---- W4: a refresh note never recreates an activity file a release dropped -----------------------------------------

def test_a_refresh_note_after_a_forget_does_not_recreate_the_file(colab, monkeypatch):  # W4
    endpoint = "m-s-1"
    kernel.note_activity(profile(), endpoint)
    real = fsutil.locked
    raced = []

    def racing(path, timeout=fsutil.LOCK_TIMEOUT):
        if not raced:  # the release drops the file between the refresh's look and its write
            raced.append(threading.Thread(target=kernel.forget_activity, args=(profile(), endpoint)))
            raced[0].start()
            raced[0].join(10)
        return real(path, timeout)

    monkeypatch.setattr(fsutil, "locked", racing)
    assert kernel.note_activity(profile(), endpoint, refresh=True) is None
    assert kernel.last_activity(profile(), endpoint) is None


# ---- W5: the supervisor's, the official CLI's and the kernel's gone checks wait for a second miss ------------------

def test_a_keepalive_cycle_notes_an_unconfirmed_miss_and_keeps_going(colab, monkeypatch, capsys):  # W5
    colab["alpha"] = FakeApi(meter=0)
    expired()
    state, calls = supervise(monkeypatch, mode="exec", max_hours=1)
    assert state["stopReason"] == "max_hours" and calls and not events("runtime.gone")
    assert "missing (unconfirmed)" in capsys.readouterr().out
    assert "dev" in runtimes._local_sessions(profile())
    age_orphan_misses()
    state, _ = supervise(monkeypatch, mode="exec", max_hours=1)
    assert state["stopReason"] == "runtime_gone" and events("runtime.gone")


def test_a_session_the_official_cli_pruned_waits_for_a_second_miss(colab, signed_in, monkeypatch):  # W5
    colab["alpha"] = FakeApi(meter=0)  # not listed, the meter agrees, the proxy cannot be asked
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    official_cli(monkeypatch, lambda argv: _official_store().remove("dev"))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert "dev" in runtimes._local_sessions(profile()) and not events("runtime.gone")
    age_orphan_misses()
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert "dev" not in runtimes._local_sessions(profile()) and events("runtime.gone")


class NotFound(Exception):
    status_code = 404


def _kernel_404(monkeypatch):
    def behaviour(runtime, code, hook):
        raise NotFound()

    fake_kernel(monkeypatch, behaviour)
    monkeypatch.setattr(kernel, "_status", lambda error: 404)


def test_a_kernel_404_with_a_proxy_404_is_runtime_gone(colab, monkeypatch):  # W5
    colab["alpha"] = FakeApi(proxy=False)
    _kernel_404(monkeypatch)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "x")
    assert caught.value.reason == "runtime_gone" and events("runtime.gone")[-1]["note"] == "confirmed gone at exec"


def test_a_kernel_404_while_listed_is_unreachable(colab, monkeypatch):  # W5
    colab["alpha"] = FakeApi("m-s-1")
    _kernel_404(monkeypatch)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "x")
    assert caught.value.reason == "kernel_unreachable" and not events("runtime.gone")


# ---- W8: after a kernel 401/404, one meter miss is gone_unconfirmed -------------------------------------------------

def test_a_kernel_404_with_one_meter_miss_is_gone_unconfirmed(colab, monkeypatch):  # W8
    colab["alpha"] = FakeApi(meter=0)
    _kernel_404(monkeypatch)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "x")
    assert caught.value.reason == "gone_unconfirmed" and "Retry in 3 min" in caught.value.hint
    assert not events("runtime.gone") and "m-s-1" in missed()


# ---- W6: forget_gone's warning about a join left open reaches someone ----------------------------------------------

def test_the_keepalive_leaves_a_file_join_to_the_next_ps(colab, monkeypatch, capsys, run_cli):  # W6, X1 (round 22)
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    joined("m-s-1", "file")
    state, _ = supervise(monkeypatch)
    assert state["stopReason"] == "runtime_gone" and "admin console" not in capsys.readouterr().out
    assert open_joins() == {"m-s-1"}  # nobody reads the keep-alive's log: the next ps says it, once
    code, _, err, data = run_cli("ps", json_out=True)
    assert "admin console" in err and "admin console" in data["tailnetWarnings"][0]["tailnetWarning"]
    assert not open_joins()


@pytest.mark.parametrize("source", ["minted", "file"])
def test_the_official_cli_guard_closes_a_minted_join_and_leaves_a_file_one_for_ps(colab, signed_in, monkeypatch,
                                                                                   capsys, source):  # W6, Y3
    """Round 23 (Y3): a pass-through has no JSON of its own, so a file key's join waits for the next ps."""
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    joined("m-s-1", source)
    official_cli(monkeypatch, lambda argv: _official_store().remove("dev"))
    assert cli.main(["colab", "--", "sessions"]) == 0
    assert "admin console" not in capsys.readouterr().err
    assert open_joins() == (set() if source == "minted" else {"m-s-1"})


# ---- W7, W10: a first miss from the future is no first miss; the old file goes -------------------------------------

def test_a_first_miss_from_the_future_is_replaced(colab, run_cli):  # W7
    colab["alpha"] = FakeApi(meter=0)
    created("m-s-orphan")
    ahead = fsutil.iso(datetime.now(timezone.utc) + timedelta(minutes=10))  # written before the clock moved back
    (profile_dir("alpha") / "missed.json").write_text(json.dumps({"m-s-orphan": ahead}), encoding="utf-8")
    run_cli("ps", json_out=True)
    assert ledger.parse_at(missed()["m-s-orphan"]) <= datetime.now(timezone.utc)


def test_the_round_19_first_miss_file_is_deleted(colab, run_cli):  # W10
    old = profile_dir("alpha") / "orphans-missed.json"
    old.write_text("{}", encoding="utf-8")
    run_cli("ps", json_out=True)
    assert not old.exists()


# ---- W9, W11: ps says what it keeps, in words and in JSON -----------------------------------------------------------

def test_ps_json_names_unconfirmed_and_gone_runtimes(colab, run_cli):  # W11, W9
    colab["alpha"] = FakeApi(meter=0)
    expired()                         # a session missing once, the meter agreeing
    created("m-s-orphan", name="w9")  # an open ledger runtime with no session
    code, _, err, data = run_cli("ps", json_out=True)
    assert code == 0 and data["runtimes"] == [] and data["gone"] == []
    assert "(and within 30 min)" in err
    unconfirmed = {u["endpoint"]: u for u in data["unconfirmed"]}
    assert set(unconfirmed) == {"m-s-1", "m-s-orphan"}
    for endpoint, name in (("m-s-1", "dev"), ("m-s-orphan", "w9")):
        item = unconfirmed[endpoint]
        assert item["profile"] == "alpha" and item["name"] == name and item["reason"] == "meter_once"
        assert item["firstMissAt"] == missed()[endpoint]
    age_orphan_misses()
    code, _, _, data = run_cli("ps", json_out=True)
    assert data["unconfirmed"] == [] and {g["endpoint"] for g in data["gone"]} == {"m-s-1", "m-s-orphan"}
    assert all(g["how"] == "gone" for g in data["gone"])
    code, _, _, data = run_cli("ps", json_out=True)  # gone before this check: the ledger has it
    assert data["unconfirmed"] == [] and data["gone"] == []


def test_ps_json_keeps_what_nothing_confirms(colab, run_cli):  # W11
    colab["alpha"] = FakeApi(meter="down")
    expired()
    created("m-s-orphan")
    _, _, _, data = run_cli("ps", json_out=True)
    assert {(u["endpoint"], u["reason"]) for u in data["unconfirmed"]} == {("m-s-1", "no_second_signal"),
                                                                          ("m-s-orphan", "no_second_signal")}
    colab["alpha"] = FakeApi(proxy=True)
    _, _, _, data = run_cli("ps", json_out=True)
    assert [(u["endpoint"], u["reason"]) for u in data["unconfirmed"] if u["name"] == "dev"] == \
        [("m-s-1", "still_answers")]
    _, _, _, data = run_cli("ps", "--no-prune", json_out=True)
    assert {(u["endpoint"], u["reason"]) for u in data["unconfirmed"]} == {("m-s-1", "not_checked"),
                                                                          ("m-s-orphan", "not_checked")}


def test_ps_json_reports_a_stale_session_of_a_released_runtime_as_gone(colab, run_cli):  # W11
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    ledger.record("runtime.release", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1")
    _, _, _, data = run_cli("ps", json_out=True)
    assert [(g["name"], g["how"]) for g in data["gone"]] == [("dev", "released")] and data["unconfirmed"] == []


def test_ps_json_names_what_a_live_owner_keeps(colab, run_cli):  # W11
    colab["alpha"].proxy = False  # all of them verifiably gone, but each watched by a live owner
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    keepalive._state_path(profile(), "dev").write_text(json.dumps({"state": "running", "pid": os.getpid()}))
    ledger.record("measure.start", profile="alpha", run="R1", key="R1", kind="lifetime")
    created("m-s-3", name="life2", run="R1", purpose="lifetime")  # recorded by this (live) process, no session
    _, _, _, data = run_cli("ps", json_out=True)
    owners = {u["endpoint"]: (u["reason"], u["owner"]) for u in data["unconfirmed"]}
    assert owners["m-s-1"][0] == owners["m-s-3"][0] == "owner" and set(owners) == {"m-s-1", "m-s-3"}
    assert "its keep-alive" in owners["m-s-1"][1] and "lifetime run R1" in owners["m-s-3"][1]
    _, _, _, data = run_cli("ps", "--no-prune", json_out=True)
    assert {u["endpoint"] for u in data["unconfirmed"]} == {"m-s-1", "m-s-3"}
