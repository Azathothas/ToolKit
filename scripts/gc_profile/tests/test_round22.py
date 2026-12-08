"""Audit round 22 (X1 = round 22, finding 1), offline."""

import json

import pytest

from gcprofile import kernel, ledger, runtimes
from gcprofile.config import profile_dir
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, ago, colab, created, profile, session  # noqa: F401
from test_round21 import _kernel_404, joined, leaves, open_joins


def ledger_open_joins(run_cli):
    _, _, _, data = run_cli("ledger", "--open", json_out=True)
    return [e for e in data["entries"] if e["event"] == "tailscale.join"]


# ---- X1: a join whose key gc_profile did not mint closes once its runtime ended, with one warning -------------------

def test_a_file_join_of_an_ended_runtime_warns_once_and_closes(colab, run_cli):  # X1
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    ledger.record("runtime.release", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1")
    errs = [run_cli("ps", json_out=True)[2] for _ in range(3)]
    assert ["admin console" in e for e in errs] == [True, False, False]
    assert leaves("m-s-1")[-1]["reason"] == "runtime_ended_node_unverified"
    assert ledger_open_joins(run_cli) == []
    code, _, err, data = run_cli("down", "m-s-1", json_out=True)  # already gone: nothing more to say
    assert code == 0 and "admin console" not in err and "tailnetWarning" not in data["runtimes"][0]


def test_a_file_join_of_a_released_runtime_closes_at_the_release(colab, run_cli):  # X1
    colab["alpha"] = api = FakeApi("m-s-1")
    created("m-s-1")
    joined("m-s-1", "file", name=None)
    result = runtimes.release_tracked(api, profile(), "m-s-1", name=None)
    assert "admin console" in result["tailnetWarning"] and not open_joins()
    _, _, err, _ = run_cli("ps", json_out=True)
    assert "admin console" not in err


# ---- X2: the "meter agrees" note is said once, and only when the meter agrees ----------------------------------------

@pytest.mark.parametrize("meter", ["down", 5])  # unavailable; disagreeing (more than listed)
def test_orphans_the_meter_does_not_confirm_get_no_meter_agrees_note(colab, run_cli, meter):  # X2
    colab["alpha"] = FakeApi(meter=meter)
    created("m-s-o1", name="a")
    created("m-s-o2", name="b")
    _, _, err, data = run_cli("ps", json_out=True)
    assert "the meter agrees" not in err and len(data["unconfirmed"]) == 2


def test_orphans_the_meter_agrees_on_once_get_one_note(colab, run_cli):  # X2
    colab["alpha"] = FakeApi(meter=0)
    created("m-s-o1", name="a")
    created("m-s-o2", name="b")
    _, _, err, _ = run_cli("ps", json_out=True)
    assert err.count("the meter agrees; closed once") == 1 and "2 ledger runtime(s)" in err


# ---- X3: --no-prune reports a session the ledger has as ended in `gone`, unpruned ------------------------------------

def test_no_prune_reports_a_released_session_as_gone_unpruned(colab, run_cli):  # X3
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    ledger.record("runtime.release", profile="alpha", name="dev", endpoint="m-s-1", key="m-s-1")
    code, _, _, data = run_cli("ps", "--no-prune", json_out=True)
    assert code == 0 and data["unconfirmed"] == []
    (gone,) = data["gone"]
    assert gone["how"] == "released" and gone["at"] and gone["pruned"] is False
    assert "dev" in runtimes._local_sessions(profile())  # left as is
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["gone"][0]["pruned"] is True and "dev" not in runtimes._local_sessions(profile())


# ---- X4: the admin-console warning reaches the JSON on every path -----------------------------------------------------

def test_down_already_gone_carries_the_tailnet_warning(colab, run_cli):  # X4
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    created("m-s-2", name="w2")
    joined("m-s-2", "file", name="w2")
    for endpoint in ("m-s-1", "m-s-2"):
        ledger.record("runtime.gone", profile="alpha", endpoint=endpoint, key=endpoint)
    code, _, err, data = run_cli("down", "m-s-1", json_out=True)
    assert code == 0 and "admin console" in data["runtimes"][0]["tailnetWarning"] and "gc-m-s-1" in err
    assert open_joins() == {"m-s-2"}  # another runtime's: for ps, which reports it
    _, _, _, data = run_cli("ps", json_out=True)
    assert [w["endpoint"] for w in data["tailnetWarnings"]] == ["m-s-2"]
    assert data["tailnetWarnings"][0]["name"] == "w2" and data["gone"] == []


def test_down_forget_carries_the_tailnet_warning(colab, run_cli):  # X4
    colab["alpha"] = FakeApi(backend="public")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    joined("m-s-1", "file")
    code, _, _, data = run_cli("down", "dev", "--forget", json_out=True)
    assert code == 0 and "admin console" in data["runtimes"][0]["tailnetWarning"] and not open_joins()


def test_ps_gone_items_carry_their_tailnet_warning(colab, run_cli):  # X4
    colab["alpha"] = FakeApi(meter=0, proxy=False)
    session("dev", "m-s-1")             # confirmed gone at this check (forget_gone)
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    session("old", "m-s-2")             # released before: a stale session, pruned (close_ended_joins)
    created("m-s-2", name="old")
    joined("m-s-2", "file", name="old")
    ledger.record("runtime.release", profile="alpha", name="old", endpoint="m-s-2", key="m-s-2")
    created("m-s-3", name="orphan")     # no session, closed on a second meter miss (forget_gone)
    joined("m-s-3", "file", name="orphan")
    (profile_dir("alpha") / "missed.json").write_text(json.dumps({"m-s-3": ago(4)}), encoding="utf-8")
    _, _, _, data = run_cli("ps", json_out=True)
    gone = {g["endpoint"]: g for g in data["gone"]}
    assert set(gone) == {"m-s-1", "m-s-2", "m-s-3"}
    assert all("admin console" in g["tailnetWarning"] for g in gone.values())
    assert data["tailnetWarnings"] == [] and not open_joins()


def test_an_exec_that_finds_the_runtime_gone_carries_the_tailnet_warning(colab, monkeypatch, capsys):  # X4
    colab["alpha"] = FakeApi(proxy=False)
    session("dev", "m-s-1")
    joined("m-s-1", "file")
    _kernel_404(monkeypatch)
    with pytest.raises(GcError) as caught:
        kernel.execute(profile(), "dev", "x")
    assert caught.value.reason == "runtime_gone" and "admin console" in caught.value.details["tailnetWarning"]
    assert "admin console" in capsys.readouterr().err and not open_joins()


# ---- X5: a deliberate release closes a minted join as runtime_released -----------------------------------------------

def test_a_release_closes_a_minted_join_as_released(colab):  # X5
    colab["alpha"] = api = FakeApi("m-s-1")
    created("m-s-1")
    joined("m-s-1", "minted", name=None)
    runtimes.release_tracked(api, profile(), "m-s-1", name=None)
    leave = leaves("m-s-1")[-1]
    assert leave["reason"] == "runtime_released" and leave["note"] == "ephemeral node; the tailnet drops it"


# ---- X6: the round-19 file is looked for once per process -------------------------------------------------------------

def test_the_round_19_file_is_looked_for_once(colab):  # X6
    old = profile_dir("alpha") / "orphans-missed.json"
    runtimes._missed(profile())
    old.write_text("{}", encoding="utf-8")  # appears later (another, older gc_profile): not this process's to chase
    runtimes._missed(profile(), found=["m-s-1"])
    assert old.exists()


def test_down_with_a_failed_leave_closes_a_file_join_and_warns_once(colab, run_cli, monkeypatch):  # X1
    from gcprofile import kernel as kernel_module

    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "file")
    guest = 'GCP_RESULT {"ok": false, "reason": "tailscaled_gone", "daemons": 0}\n'
    monkeypatch.setattr(runtimes, "_exec_capture", lambda *a, **k: kernel_module.ExecResult(0, guest))
    code, _, err, data = run_cli("down", "dev", json_out=True)
    result = data["runtimes"][0]
    assert code == 0 and "its join closes once the runtime is verified gone" in result["tailscale"]["note"]
    assert "admin console" in result["tailnetWarning"] and err.count("admin console") == 1
    assert leaves("m-s-1")[-1]["reason"] == "runtime_ended_node_unverified" and not open_joins()
