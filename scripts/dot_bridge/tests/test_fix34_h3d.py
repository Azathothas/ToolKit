# SPDX-License-Identifier: 0BSD
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix26_l4 import manager as manager
from test_fix32_f5 import ALT, ERROR, MODEL
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import notif

from dot_bridge import env_access, profiles
from dot_bridge.errors import ModelUnavailableError, ValidationError


@pytest.mark.parametrize("output", [False, True])
def test_admitted_model_refusal(dispatcher, tmp_path, output):
    d, b = dispatcher
    write_auth_json(tmp_path / "home")
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})

    def run(thread, turn, text):
        events = [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="started")] if output else []
        return events + [notif("error", threadId=thread, turnId=turn, willRetry=False, error=ERROR)]

    b.asb.script = run
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1)["structuredContent"]
    # A refusal before any output moves on once. After output the turn stays as it is.
    assert [turn["model"] for turn in b.asb.added] == ([MODEL] if output else [MODEL, ALT])
    assert result["error_code"] == "model_unavailable"
    if output:
        assert "started" in result["text"]
    with d.team.lock:
        evidence = d.team._load(d.team._path("job"))["turns"][0]["submission_evidence"]["job"]
    assert evidence["admitted_at"] and evidence["turn_id"] and "refused_attempt" not in evidence


def test_retry_marker_prevents_dispatch(dispatcher, tmp_path):
    d, b = dispatcher
    write_auth_json(tmp_path / "home")
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(kwargs["model"])
        with d.team.lock:
            row = d.team._load(d.team._path("job"))
            row["submissions"]["1"]["job"]["refused_attempt"] = {"state": "rejected"}
            d.team._save(row)
        raise ModelUnavailableError("model refused", rpc_code=3, method="AddUserMessage")

    b.asb.add_user_message = refuse
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    assert len(attempts) == 1


def pending(manager, **fields):
    handle = manager.start(draft=True)["worker"]
    row = manager.records()[handle]
    row.update(state="cleanup_pending", closed=True, cleanup_since=time.time() - 90000, **fields)
    manager._store(handle, row)
    return handle, manager._reservation(row)


def test_first_stop_after_old_request(manager, monkeypatch):
    worker, slot = pending(manager, last_phase="running")
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: {"phase": "stopped"})
    assert worker in manager.gc(recheck=worker)["pending"] and slot.owns(worker)
    assert manager.pending_status(worker)["age_s"] < 10


@pytest.mark.parametrize("dry_run", [True, False])
def test_live_then_outage(manager, monkeypatch, dry_run):
    worker, slot = pending(manager, last_phase="stopped", stopped_since=time.time() - 90000)
    status = Mock(side_effect=[{"phase": "running"}, OSError()])
    monkeypatch.setattr(manager.service, "status", status)
    with pytest.raises(ValidationError):
        manager.gc(forget=worker, dry_run=dry_run)
    if not dry_run:
        row = manager.records()[worker]
        assert row["last_phase"] == "running" and "stopped_since" not in row
    assert worker in manager.gc(recheck=worker)["pending"] and slot.owns(worker)


@pytest.mark.parametrize("failure", ["crash", "release"])
def test_release_interrupted(manager, monkeypatch, failure):
    worker, slot = pending(manager, last_phase="stopped", stopped_since=time.time() - 90000)
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: {"phase": "stopped"})
    with monkeypatch.context() as mp:
        if failure == "crash":

            def crash(*args, **kwargs):
                raise KeyboardInterrupt

            mp.setattr(type(slot), "release", crash)
            with pytest.raises(KeyboardInterrupt):
                manager.gc(recheck=worker)
        else:
            mp.setattr(type(slot), "release", lambda *a, **kw: "not_held")
            assert worker in manager.gc(recheck=worker)["pending"]
        assert slot.owns(worker)
        assert manager.pending_status(worker)["status"] == "cleanup_pending"
        assert any(key == worker for _, key, _ in manager._recovery_targets())
    assert worker in manager.gc(recheck=worker)["unverified_stopped"]
    assert manager.records()[worker]["reservation_released"] and not slot.owns(worker)


def test_release_after_slot_commit(manager, monkeypatch):
    worker, slot = pending(manager, last_phase="stopped", stopped_since=time.time() - 90000)
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: {"phase": "stopped"})
    store = manager._store

    def crash_before_confirmation(handle, row):
        if row.get("reservation_released"):
            raise KeyboardInterrupt
        store(handle, row)

    with monkeypatch.context() as mp:
        mp.setattr(manager, "_store", crash_before_confirmation)
        with pytest.raises(KeyboardInterrupt):
            manager.gc(recheck=worker)
    assert not slot.owns(worker)
    assert manager.pending_status(worker)["status"] == "cleanup_pending"
    monkeypatch.setattr(manager.service, "status", Mock(side_effect=AssertionError))
    assert worker in manager.gc(recheck=worker)["unverified_stopped"]


def test_foreign_alias(manager, monkeypatch):
    worker = manager.start(draft=True)["worker"]
    row = manager.records()[worker]
    slot = manager._reservation(row)
    monkeypatch.setattr(env_access, "compute_root", lambda *_: slot.dir.parent)
    other = env_access.Environments(manager.home / "other", manager.backend, manager.asb)
    other._store(worker, dict(row, environment_config_id="different"))
    monkeypatch.setattr(profiles, "discover_profiles", lambda: [SimpleNamespace(codex_home=manager.home, name="owner")])
    alias = slot.dir.name[:14]
    report = other.gc(recheck=alias)["cleanup"][alias]
    assert report["owner_profile"] == "owner" and report["state"] == "running"
    assert "--recheck" not in (report.get("next_call") or "")
    # An indistinguishable copy in two homes cannot establish ownership.
    other._store(worker, row)
    assert other.gc(recheck=alias)["cleanup"][alias]["state"] == "owner_unverified"


@pytest.mark.parametrize("next_state", ["running", "cleanup_pending"])
def test_retiring_alias(manager, monkeypatch, next_state):
    worker, slot = pending(manager, last_phase="stopped", stopped_since=time.time() - 90000)
    new = "env-" + "7" * 32
    slot.acquire(client="fixture", session=new, worker=new, retiring=slot.holder())
    manager._store(new, dict(manager.records()[worker], state=next_state))
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: {"phase": "stopped"})
    assert worker in manager.gc(recheck=slot.dir.name[:14])["unverified_stopped"]
    assert slot.owns(new) and not slot.owns(worker)


def test_retained_stop_is_history_even_during_another_check(manager, monkeypatch):
    worker, _ = pending(manager, last_phase="stopped", stopped_since=time.time() - 90000)
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: {"phase": "stopped"})
    assert worker in manager.gc(recheck=worker)["unverified_stopped"]
    local = env_access.doctor_cleanup(manager.home, SimpleNamespace(local_only=True))
    assert worker not in local["pending"] + local["active"]
    assert "--forget" in local["unverified_stopped"][worker]["next_call"]
    with manager._operation(worker):
        report = manager.gc(automatic=True)
    assert worker not in report["pending"] and worker in report["unverified_stopped"]
