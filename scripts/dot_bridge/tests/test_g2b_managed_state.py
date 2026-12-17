# SPDX-License-Identifier: 0BSD
"""Managed recovery tests. Every account, transport and clock is local."""

import time
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from filelock import FileLock
from test_fix21_k3_pass2 import abandoned
from test_fix22_g7 import snapshot as snapshot
from test_w3_c import Compute, FakeBackend

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge import worker_plane as wp
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import BridgeError


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")


@pytest.fixture
def manager(tmp_path):
    return env.Environments(tmp_path, FakeBackend(), Compute())


def tick(manager):
    tasks = env.ManagedRecovery(manager, Event()).tick()
    for task in tasks:
        task.join(4)
        assert not task.is_alive()


def test_crash_then_inventory_recovers(manager, monkeypatch):
    abandoned(manager, monkeypatch)
    inventory = Mock(side_effect=[OSError("offline"), {"items": []}])
    manager.backend.list_computers = inventory
    tick(manager)
    assert manager.slot.holder()
    tick(manager)
    assert not manager.slot.holder()
    assert inventory.call_count == 2


def test_archived_stop_rechecks_outside_archive_budget(manager, monkeypatch):
    from test_cloud_env import MANAGED
    from test_fork_batch_isolation import ACQUIRE

    pool = wp.WorkerPool(manager.home, manager.backend, manager.asb, spares=0, fork_seed="off")
    try:
        pool.acquire("job", environment=MANAGED, **ACQUIRE)
        with monkeypatch.context() as patch:
            patch.setattr(ContainerLock, "release", lambda *a, **kw: "not_held")
            assert pool.release("job", verify_container_s=1)["container"] == "unverified"
        assert manager.slot.holder()
        tick(manager)
        assert not manager.slot.holder()
        assert len(manager.asb.archived) == 1
    finally:
        pool.close()


def stop_marker(manager):
    slot = manager.legacy_slot
    (slot.dir / "agents").mkdir(parents=True, exist_ok=True)
    (slot.dir / "workers").mkdir(exist_ok=True)
    held = slot.acquire(client="stdio", session="a" * 32, worker="job", generation="b" * 32)
    assert (
        slot.release(session=held["session"], worker="job", generation="b" * 32, slot_id=held["slot_id"], stopped=False)
        == "stopping"
    )
    return slot


def test_admission_stopping_marker(manager):
    slot = stop_marker(manager)
    with FileLock(str(slot.dir / "agents" / ("a" * 32 + ".owner"))):
        wp.managed_reservation_status(manager.home, manager.backend, manager.asb, {})
        assert slot.holder()
    wp.managed_reservation_status(manager.home, manager.backend, manager.asb, {})
    assert not slot.holder()


def test_stale_ref_cannot_clear_successor(manager):
    slot = stop_marker(manager)
    item = manager.recovery_status()[0]
    assert item["age_s"] >= 0 and item["ref"] in item["command"]
    tick(manager)
    assert not slot.holder()
    successor = stop_marker(manager).holder()
    assert manager.gc(recheck=item["ref"])["pending"]
    assert slot.holder() == successor


@pytest.mark.parametrize("durable", [False, True])
def test_clock_rollback(tmp_path, monkeypatch, durable):
    now = [10_000.0, 500.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[1])
    slot = ContainerLock(tmp_path, durable=durable, clock=lambda: now[0])
    slot.dir.mkdir(exist_ok=True)
    slot.note_refused(20)
    now[0] -= 86400
    now[1] += 10
    assert slot.cooldown_left() == 10
    now[1] += 10
    assert ContainerLock(tmp_path, durable=durable, clock=slot.clock).cooldown_left() == 0


@pytest.mark.parametrize("draft", [True, False])
def test_only_deleted_orphan_releases(manager, draft):
    handle = manager.start(draft=draft, owner="mcp")["worker"]
    row = manager.records()[handle]
    slot = manager._reservation(row)
    tick(manager)
    assert slot.owns(handle)
    manager.release_owner()
    tick(manager)
    assert slot.owns(handle)
    manager.asb.stopped.add(row["environment_id"])
    with manager._operation(handle):
        tick(manager)
        assert slot.owns(handle)
    tick(manager)
    assert handle not in manager.records() and not slot.holder()
    assert not manager.asb.discards and not manager.asb.archived


def test_pending_timer_recovers_on_deletion(manager, monkeypatch):
    worker = manager.start(draft=True)["worker"]
    row = manager.records()[worker]
    row.update(state="cleanup_pending", closed=True, thread_checked=True, cleanup_reason="legacy_closed")
    manager._store(worker, row)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    call = manager.asb.unary
    manager.asb.unary = Mock(side_effect=OSError("offline"))
    tick(manager)
    pending = manager.records()[worker]
    assert pending["observation_failed"]
    assert "Ask cloud support" not in env.cleanup_report(pending, worker)["recovery"]
    manager.asb.unary = call
    manager.asb.stopped.add(row["environment_id"])
    now += 31
    tick(manager)
    assert not manager.records() and not manager.asb.discards


@pytest.mark.parametrize("lost", ["begin", "poll"])
def test_snapshot_timer_never_reapproves(snapshot, lost):
    asb = snapshot.asb
    asb.lost = lost
    with pytest.raises((OSError, BridgeError)):
        cloud.cloudenv_command(asb, snapshot.home, "update")
    asb.lost = None
    path = cloud._snapshot_pending(snapshot.home)
    with FileLock(str(path.parent / "cloud-config.lock")):
        tick(snapshot)
        assert path.exists()
    tick(snapshot)
    assert len(asb.keys) == 1
    assert path.exists() == (lost == "begin")
    if lost == "poll":
        assert next(iter(snapshot.records().values()))["published"]


def test_snapshot_secondary_receipt_and_retiring_lease(snapshot):
    asb = snapshot.asb
    asb.lost = "poll"
    with pytest.raises((OSError, BridgeError)):
        cloud.cloudenv_command(asb, snapshot.home, "update")
    asb.lost = None
    pending = cloud._snapshot_pending(snapshot.home)
    record = cloud._pending_record(pending)
    old_ref = next(r["ref"] for r in snapshot.recovery_status() if r["scope"] == "snapshot")
    record.pop("operation")
    from dot_bridge.sessions import _atomic_write_json

    _atomic_write_json(pending, record)
    assert snapshot.gc(recheck=old_ref)["reason"] == "generation_changed"
    tick(snapshot)
    assert not pending.exists() and len(asb.keys) == 1
    asb.delete_after_archive = True
    (handle,) = snapshot.records()
    row = snapshot.records()[handle]
    row["next_check"] = 0
    snapshot._store(handle, row)
    tick(snapshot)
    assert not snapshot.records() and len(asb.archived) == 1
    assert asb.names().count("CompleteOnboardingDraftApproval") == 1


def test_cooldown_retirement_preserves_receipt(manager, monkeypatch):
    slot = manager.slot
    slot.acquire(client="managed", session="old", worker="old")
    slot.release(session="old", worker="old", stopped=True)
    slot.note_refused(20)
    (item,) = manager.recovery_status()
    assert item["cause"] == "capacity_refused"
    assert manager.gc(recheck=item["ref"])["pending"]
    slot.note_refused(40)
    assert manager.gc(recheck=item["ref"])["reason"] == "generation_changed"
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 601)
    tick(manager)
    assert "retry_at" not in slot._cooldown()
    assert slot.released("old", "old")


def test_changed_candidates_recheck_once(manager):
    worker = manager.start()["worker"]
    original = manager.asb.read_thread

    def changed(tid):
        response = original(tid)
        response["thread"]["environments"]["values"].append({"environment_id": "pc-env"})
        return response

    manager.asb.read_thread = changed
    inventory = Mock(wraps=manager.backend.list_computers)
    manager.backend.list_computers = inventory
    access = env.open_target(manager.home, manager.backend, manager.asb, worker=worker)
    assert access.status()["attachment_age_s"] >= 0
    assert inventory.call_count == 1
    manager.asb.container_of["fork-1"] = "foreign"
    with pytest.raises(BridgeError):
        env.open_target(manager.home, manager.backend, manager.asb, worker=worker)


def test_stale_attachment_failure_preserves_other_proof(manager):
    first = manager.start()["worker"]
    late = env.open_target(manager.home, manager.backend, manager.asb, worker=first)
    manager.start(draft=True)
    saved = late.attachment.path.read_bytes()
    late.attachment.discard()
    assert late.attachment.path.read_bytes() == saved


def test_automatic_gc_checks_guarded_orphan(manager):
    worker = manager.start(owner="dispatcher")["worker"]
    manager.asb.stopped.add(manager.records()[worker]["environment_id"])
    assert manager.gc(automatic=True)["active"] == [worker]
    manager.release_owner()
    assert manager.gc(automatic=True)["released"] == [worker]
    assert not manager.asb.archived


def test_real_pool_starts_timer_and_rechecks_without_traffic(manager, monkeypatch):
    slot = stop_marker(manager)
    first = Event()
    released = Event()

    def inventory(**kw):
        if not first.is_set():
            first.set()
            raise OSError("outage")
        return {"items": []}

    manager.backend.list_computers = inventory
    original = ContainerLock.release

    def release(self, **kw):
        result = original(self, **kw)
        if self.path == slot.path and result == "released":
            released.set()
        return result

    monkeypatch.setattr(ContainerLock, "release", release)
    monkeypatch.setattr(env, "RECHECK_S", 0.05)
    pool = wp.WorkerPool(manager.home, manager.backend, manager.asb, spares=0, janitor_interval_s=600)
    try:
        assert first.wait(3) and released.wait(3)
        assert not slot.holder()
    finally:
        pool.close()


def test_blocked_fork_does_not_delay_draft(manager):
    fork = manager.start()["worker"]
    draft = manager.start(draft=True)["worker"]
    entered = Event()
    resume = Event()

    def probe(target, **kw):
        if target == "env-live":
            entered.set()
            resume.wait(5)
            return {"phase": "running"}
        return {"phase": "deleted"}

    manager.service.status = probe
    recovery = env.ManagedRecovery(manager, Event())
    tasks = recovery.tick()
    try:
        assert entered.wait(3)
        for task in tasks:
            if not task.is_alive():
                continue
            task.join(0.3)
        assert draft not in manager.records() and fork in manager.records()
    finally:
        resume.set()
        for task in tasks:
            task.join(3)


def test_late_deletion_cannot_erase_new_owner(manager):
    worker = manager.start(draft=True)["worker"]
    old = manager.records()[worker]
    old.update(state="cleanup_pending", closed=True)
    manager._store(worker, old)
    newer = dict(old, owner="successor")

    def swap(*args, **kwargs):
        manager._store(worker, newer)
        return {"phase": "deleted"}

    manager.service.status = swap
    ref = manager.recovery_status()[0]["ref"]
    assert manager.gc(recheck=ref)["pending"]
    assert manager.records()[worker] == newer
    assert manager.gc(recheck=ref)["reason"] == "generation_changed"
    assert manager._reservation(newer).owns(worker)


def test_old_lease_rechecks_deletion_without_mutation(manager):
    worker = manager.start(draft=True)["worker"]
    row = manager.records()[worker]
    row.update(state="cleanup_pending", closed=True, cleanup_since=time.time() - 3601)
    manager._store(worker, row)
    status = manager.recovery_status()[0]
    assert status["fenced"]
    manager._recover_onboarding_thread = Mock()
    tick(manager)
    manager._recover_onboarding_thread.assert_not_called()
    manager.asb.stopped.add(row["environment_id"])
    ref = manager.recovery_status()[0]["ref"]
    assert manager.gc(recheck=ref)["released"] == [ref]
    assert not manager.records() and not manager.asb.discards


def test_create_does_not_hold_draft_mutex(manager):
    original = manager.asb.unary

    def check(method, *args, **kw):
        if method.endswith("CreateOnboardingDraft"):
            root = env.compute_root(manager.home, manager.asb)
            with env.draft_mutex(root).acquire(timeout=0):
                assert manager.records()
        return original(method, *args, **kw)

    manager.asb.unary = check
    worker = manager.start(draft=True)["worker"]
    assert manager.stop(worker)["phase"] == "deleted"
