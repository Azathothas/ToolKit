"""The service made a container, or not, and its reply was lost. Nothing stays stuck, and nothing is made twice."""

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_steady_start import NAME, start  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge.env_access import DRAFT_SETTLE_S
from dot_bridge.errors import BridgeError

LOST = TimeoutError("the reply was lost")


@pytest.fixture
def lost(start, lease, monkeypatch):  # noqa: F811
    """`compute up dev` whose create request got no reply. `later()` moves the clock behind the settling time."""
    clock = [0.0]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + clock[0])
    monkeypatch.setattr(maintenance, "spawn", lambda home: None)
    monkeypatch.setattr(maintenance, "alive", lambda home: True)
    monkeypatch.setattr(session.compute_keys, "erase", lambda *a: None)
    start.faults["create"] = [LOST]
    args = SimpleNamespace(
        resume=None, config_name=NAME, name="dev", plain=True, ttl="2h", route="auto", output=None, keep=None
    )
    start.up = lambda: admission.launch(start.m, args)
    start.first = start.up()
    start.later = lambda: clock.__setitem__(0, DRAFT_SETTLE_S + 60)
    start.lease = lease
    start.calls = lambda: [call.args[0] for call in start.service._call.call_args_list]
    return start


def made(lost, at, ident="draft", env="env-id"):
    """The configuration shows a draft that was made at this time."""
    created = datetime.fromtimestamp(at, UTC).isoformat()
    lost.lease.cfg["draft"] = {
        "id": ident,
        "environment_id": env,
        "revision": "1",
        "base_version_id": lost.lease.cfg["version_id"],
        "created_at": created,
    }


def gone_after_discard(lost, monkeypatch):
    monkeypatch.setattr(lost.m, "_wait", lambda env, starting: {"phase": "deleted"})


def test_the_refusal_says_what_happens_next_and_when(lost):
    out, code = lost.first
    row = lost.m.record(HANDLE)
    due = lifecycle.clock_text(row["create_at"] + DRAFT_SETTLE_S)
    assert code == 1 and len(lost.creates) == 1 and draft.create_unconfirmed(row)
    assert "one may exist" in out["detail"] and due in out["detail"] and "compute reap" in out["detail"], out
    out, code = lost.up()  # the same command again makes no second container
    assert code == 1 and out["reason"] == "compute_name_taken" and due in out["detail"] and len(lost.creates) == 1
    assert lifecycle.projection(lost.m.home, HANDLE, row)["condition"] == "unconfirmed"


@pytest.mark.parametrize("way", ["timer", "reap", "sweep", "down", "up"])
def test_a_request_that_made_nothing_frees_name_and_configuration(lost, way):
    lost.later()
    if way == "timer":
        assert HANDLE in maintenance.Visits(lambda: lost.m).leases()
        assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    elif way == "up":
        assert lost.up()[0]["reason"] != "compute_name_taken" and len(lost.creates) == 2
        return
    else:
        action, handle = {"reap": ("reap", HANDLE), "sweep": ("reap", None), "down": ("down", HANDLE)}[way]
        assert lifecycle.command(lost.m, action, handle)[1] == 0
    assert lost.m.record(HANDLE) is None and lost.lease.slot.release.called
    assert "DISCARD_ONBOARDING" not in lost.calls() and len(lost.creates) == 1


@pytest.mark.parametrize("way", ["timer", "reap", "down"])
def test_a_container_of_this_request_is_ended(lost, monkeypatch, way):
    gone_after_discard(lost, monkeypatch)
    made(lost, lost.m.record(HANDLE)["create_at"] + 0.001)
    lost.m._store(HANDLE, {**lost.m.record(HANDLE), "create_ended_at": lost.m.record(HANDLE)["create_at"] + 5})
    lost.later()
    if way == "timer":
        assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    else:
        assert lifecycle.command(lost.m, way, HANDLE)[1] == 0
    discarded = [c.args[1] for c in lost.service._call.call_args_list if c.args[0] == "DISCARD_ONBOARDING"]
    assert [d["draft_id"] for d in discarded] == ["draft"] and lost.m.record(HANDLE) is None


@pytest.mark.parametrize("offset", [-60, DRAFT_SETTLE_S + 30, None], ids=["before", "after", "no time"])
def test_a_container_of_somebody_else_is_never_touched(lost, offset):
    made(lost, lost.m.record(HANDLE)["create_at"] + (offset or 0), "other", "foreign")
    if offset is None:
        del lost.lease.cfg["draft"]["created_at"]
    lost.later()
    with pytest.raises(BridgeError) as open_:
        lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    assert open_.value.details["reason"] == "create_unconfirmed"
    row = lost.m.record(HANDLE)
    assert draft.create_unconfirmed(row) and "DISCARD_ONBOARDING" not in lost.calls()
    lost.lease.cfg.pop("draft")  # it has ended: now nothing of ours can be there
    assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE)) and lost.m.record(HANDLE) is None


def test_nothing_is_decided_before_the_service_can_know(lost):
    reads = lost.service.read.call_count
    out, code = lifecycle.command(lost.m, "reap", HANDLE)
    assert code == 1 and out["reason"] == "cleanup_pending" and "one may exist" in out["detail"], out
    assert lost.service.read.call_count == reads and draft.create_unconfirmed(lost.m.record(HANDLE))


@pytest.mark.parametrize("way", ["timer", "reap"])
def test_a_start_that_was_killed_during_the_request_is_settled_too(lost, way):
    row = {**lost.m.record(HANDLE), "state": "starting"}
    row.pop("create_ended_at")
    lost.m._store(HANDLE, row)
    lost.later()
    if way == "timer":
        assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    else:
        assert lifecycle.command(lost.m, "reap", HANDLE)[1] == 0
    assert lost.m.record(HANDLE) is None


def test_a_running_start_is_left_alone(lost):
    """The creator holds the lock of the lease while its request runs."""
    row = {**lost.m.record(HANDLE), "state": "starting"}
    lost.m._store(HANDLE, row)
    lost.later()
    with lost.m._operation(HANDLE):
        from filelock import Timeout

        with pytest.raises(Timeout):
            lost.m._check_lease(HANDLE, lost.m.record(HANDLE), wait=0.1)
    assert lost.m.record(HANDLE)["state"] == "starting"


def test_another_start_says_that_the_first_one_is_still_open(lost, monkeypatch):
    from dot_bridge import compute_configurations as configurations

    said = []
    monkeypatch.setattr(configurations, "candidates", lambda manager, name: (["dot-bridge compute 2"], 2))
    configurations.allocate(lost.m, lambda name: name, name=NAME, named=False, adding=False, say=said.append)
    assert "did not confirm an earlier start" in said[0] and HANDLE not in said[0]


def test_a_start_that_still_waits_for_its_reply_is_not_called_lost(lost, monkeypatch):
    """Two `compute up` at once: the record of the first one looks like a lost reply while its request runs."""
    from dot_bridge import compute_configurations as configurations

    row = {**lost.m.record(HANDLE), "state": "starting"}
    row.pop("create_ended_at")
    lost.m._store(HANDLE, row)
    said = []
    monkeypatch.setattr(configurations, "candidates", lambda manager, name: (["dot-bridge compute 2"], 2))
    configurations.allocate(lost.m, lambda name: name, name=NAME, named=False, adding=False, say=said.append)
    assert not said and lifecycle.projection(lost.m.home, HANDLE, row)["condition"] != "unconfirmed"
    assert "did not confirm" not in lost.up()[0]["detail"]
    assert lifecycle.command(lost.m, "reap", None)[1] == 0 and lost.m.record(HANDLE)
    lost.later()  # its process was killed
    assert lifecycle.projection(lost.m.home, HANDLE, row)["condition"] == "unconfirmed"
