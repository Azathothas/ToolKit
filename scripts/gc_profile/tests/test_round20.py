"""Audit round 20 (V1 = round 20, finding 1), offline."""

import json
import threading
import time
from datetime import datetime, timezone

import pytest

from gcprofile import kernel, ledger, runtimes
from gcprofile.colab import Assignment
from gcprofile.config import profile_dir
from gcprofile.errors import GcError

from test_lifecycle import (FakeApi, age_orphan_misses, ago, colab, created, events, listing, profile,  # noqa: F401
                            session)

PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)


def expired(name="dev", endpoint="m-s-1", **fields):
    """A session whose proxy cannot be asked (its token expired), and its ledger runtime."""
    session(name, endpoint)
    created(endpoint, name=name, **fields)
    runtimes._store(profile()).update_if(name, endpoint, token="OLD", token_expires_at=PAST)


def missed():
    path = profile_dir("alpha") / "missed.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def is_open(endpoint):
    return any(i.get("endpoint") == endpoint for i in ledger.open_items())


# ---- V1: a meter verdict on a session waits for a second miss, as an orphan's does ------------------------------------

def test_one_glitch_with_an_expired_token_keeps_the_session(colab, run_cli):  # V1
    colab["alpha"] = FakeApi(meter=0)  # not listed, the meter agrees, and the proxy cannot be asked
    expired()
    code, _, err, _ = run_cli("ps", json_out=True)
    assert code == 0 and "missing (unconfirmed)" in err
    assert "dev" in runtimes._local_sessions(profile()) and not events("runtime.gone") and "m-s-1" in missed()
    run_cli("ps", json_out=True)  # a second miss, but not 3 min later
    assert "dev" in runtimes._local_sessions(profile()) and not events("runtime.gone")
    age_orphan_misses()
    code, _, err, _ = run_cli("ps", json_out=True)
    assert "gone from the server" in err and "dev" not in runtimes._local_sessions(profile())
    assert events("runtime.gone")[-1]["endpoint"] == "m-s-1" and not missed()


def test_a_proxy_404_prunes_at_once(colab, run_cli):  # V1
    colab["alpha"] = FakeApi(meter=0, proxy=False)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    code, _, err, _ = run_cli("ps", json_out=True)
    assert "gone from the server" in err and "dev" not in runtimes._local_sessions(profile())
    assert events("runtime.gone") and not missed()


def test_up_and_exec_wait_for_a_second_miss_too(colab, run_cli):  # V1
    colab["alpha"] = FakeApi(meter=0)
    expired()
    code, _, _, data = run_cli("up", "dev", json_out=True)
    assert code != 0 and data["error"]["reason"] == "gone_unconfirmed" and not colab["alpha"].assigned
    with pytest.raises(GcError) as caught:
        kernel._fresh_state(profile(), "dev")
    assert caught.value.reason == "gone_unconfirmed" and "dev" in runtimes._local_sessions(profile())
    assert not events("runtime.gone")
    age_orphan_misses()
    with pytest.raises(GcError) as caught:
        kernel._fresh_state(profile(), "dev")
    assert caught.value.reason == "runtime_gone" and "dev" not in runtimes._local_sessions(profile())


def test_an_answering_or_listed_runtime_forgets_its_first_miss(colab, run_cli):  # V1
    colab["alpha"] = api = FakeApi(meter=0)
    expired()
    run_cli("ps", json_out=True)
    assert "m-s-1" in missed()
    api.live = [listing("m-s-1")]
    run_cli("ps", json_out=True)
    assert not missed()


# ---- V4: a first miss is recorded only when the meter agrees, and goes stale -----------------------------------------

def test_a_first_miss_needs_the_meter_and_goes_stale(colab, run_cli):  # V4
    colab["alpha"] = api = FakeApi("m-s-1", meter=5)  # an orphan the meter still counts
    created("m-s-orphan")
    run_cli("ps", json_out=True)
    assert not missed()
    api.meter = 1
    (profile_dir("alpha") / "missed.json").write_text(json.dumps({"m-s-orphan": ago(40)}), encoding="utf-8")
    run_cli("ps", json_out=True)  # a miss from 40 min ago says nothing about now: a fresh first miss
    assert is_open("m-s-orphan") and ledger.parse_at(missed()["m-s-orphan"]) > \
        ledger.parse_at(ago(5))
    age_orphan_misses()
    run_cli("ps", json_out=True)
    assert not is_open("m-s-orphan")


# ---- V2, V6: down --forget checks liveness as everything else does, and only what it knows --------------------------

def test_forget_refuses_a_runtime_whose_proxy_answers(colab, run_cli):  # V2
    colab["alpha"] = FakeApi(proxy=True, backend="public")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    code, _, _, data = run_cli("down", "dev", "--forget", json_out=True)
    assert code != 0 and data["error"]["reason"] == "still_answers"
    assert "dev" in runtimes._local_sessions(profile()) and not events("runtime.gone")


def test_forget_refuses_a_runtime_listed_by_its_url_or_runtime_id(colab, run_cli):  # V2
    by_url = Assignment(endpoint="m-s-other", variant="default", shape="standard", accelerator="NONE",
                        url="https://m-s-1.colab.dev", token="T", token_expires_in=3600, raw={})
    colab["alpha"] = FakeApi(backend="public")
    colab["alpha"].live = [by_url]
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    code, _, _, data = run_cli("down", "dev", "--forget", json_out=True)
    assert code != 0 and data["error"]["reason"] == "still_listed"
    by_id = Assignment(endpoint="m-s-moved", variant="default", shape="standard", accelerator="NONE",
                       url=None, token=None, token_expires_in=None, raw={}, runtime_id="rid-2")
    colab["alpha"].live = [by_id]
    created("m-s-2", name="w2", backend="public", runtimeId="rid-2")
    code, _, _, data = run_cli("down", "m-s-2", "--forget", json_out=True)
    assert code != 0 and data["error"]["reason"] == "still_listed" and not events("runtime.gone")


def test_forget_refuses_an_endpoint_it_never_knew(colab, run_cli):  # V6
    colab["alpha"] = FakeApi(backend="public")
    code, _, _, data = run_cli("down", "m-s-typo", "--forget", json_out=True)
    assert code != 0 and data["error"]["reason"] == "session_not_found" and not events("runtime.gone")
    created("m-s-known", name="w1", backend="public")  # no session, but the ledger has it: forgotten
    code, _, _, data = run_cli("down", "m-s-known", "--forget", json_out=True)
    assert code == 0 and data["runtimes"][0]["forgotten"] is True


# ---- V3: a gone runtime closes a minted key's tailnet join ------------------------------------------------------------

def joined(endpoint, source):
    ledger.record("tailscale.join", profile="alpha", name="dev", endpoint=endpoint, key=f"ts/{endpoint}",
                  hostname=f"gc-{endpoint}", keySource=source)


def test_a_gone_runtime_closes_a_minted_join_and_warns_about_another(colab, run_cli):  # V3
    colab["alpha"] = FakeApi(meter=0, proxy=False)
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    joined("m-s-1", "minted")
    session("w2", "m-s-2")
    created("m-s-2", name="w2")
    joined("m-s-2", "file")
    code, _, err, _ = run_cli("ps", json_out=True)
    leave = [e for e in events("tailscale.leave") if e["endpoint"] == "m-s-1"]
    assert leave and leave[0]["ok"] is False and leave[0]["reason"] == "runtime_gone"
    assert leave[0]["note"] == "ephemeral node; the tailnet drops it"
    opened = {i.get("key") for i in ledger.open_items() if i.get("event") == "tailscale.join"}
    assert opened == set() and "gc-m-s-2" in err and "admin console" in err  # round 22: closed, warned once
    assert [e for e in events("tailscale.leave") if e["endpoint"] == "m-s-2"][-1]["reason"] ==         "runtime_ended_node_unverified"


def test_forget_closes_a_minted_join(colab, run_cli):  # V3
    colab["alpha"] = FakeApi(backend="public")
    session("dev", "m-s-1")
    created("m-s-1", name="dev", backend="public")
    joined("m-s-1", "minted")
    code, _, _, _ = run_cli("down", "dev", "--forget", json_out=True)
    assert code == 0 and events("tailscale.leave")[-1]["reason"] == "runtime_gone"
    assert not any(i.get("event") == "tailscale.join" for i in ledger.open_items())


# ---- V5: a take-back never undoes a note made between its check and its write ----------------------------------------

def test_a_take_back_never_undoes_a_note_made_meanwhile(colab, monkeypatch):  # V5
    endpoint = "m-s-1"
    noted = kernel.note_activity(profile(), endpoint, source="ssh", nonce=True)
    real = kernel._raw_activity
    racer = []

    def check(p, e):
        value = real(p, e)
        if not racer:  # another session notes activity right after the take-back's check
            racer.append(threading.Thread(target=kernel.note_activity, args=(p, e), kwargs={"source": "proxy"}))
            racer[0].start()
            time.sleep(0.5)
        return value

    monkeypatch.setattr(kernel, "_raw_activity", check)
    kernel.take_back_activity(profile(), endpoint, noted, None)
    racer[0].join(10)
    monkeypatch.setattr(kernel, "_raw_activity", real)
    assert kernel.activity(profile(), endpoint)[1] == "proxy"
