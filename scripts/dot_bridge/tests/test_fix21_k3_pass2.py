# SPDX-License-Identifier: 0BSD
"""Second pass. All process, cloud and account state comes from local fixtures."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from filelock import FileLock
from test_cloud_worker_env import ready_config
from test_w3_c import Compute, FakeBackend, make_bundle

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access as env
from dot_bridge import found_container
from dot_bridge import worker_plane as wp
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile


@pytest.fixture
def leases(tmp_path):
    return env.Environments(tmp_path, FakeBackend(), Compute())


# A found container is looked into before it is ended. This one is old, and nobody marked or used it.
UNUSED = dict(marks=[], older=0, late=0, changed=0, age=3590.0)
UNUSED = {"exit_code": 0, "stdout": json.dumps(UNUSED), "stderr": ""}


def lost(leases, monkeypatch):
    real = leases.asb.unary
    draft = {"id": "owned", "environment_id": "draft-live", "revision": 17}

    def rpc(method, request=None, **kwargs):
        if method.endswith("CreateOnboardingDraft"):
            raise AsbRpcError("lost reply", status_code=504)
        if method.endswith("ReadConfig"):
            return {"config": ready_config(draft=dict(draft))}
        if method.endswith("ExecuteCommand"):
            return UNUSED
        return real(method, request, **kwargs)

    monkeypatch.setattr(leases.asb, "unary", rpc)
    return draft


def age(leases, worker):
    row = leases.records()[worker]
    row["create_at"] -= 3600
    leases._store(worker, row)
    return leases._reservation(row)


@pytest.mark.parametrize("change", ["none", "replaced", "account_pc", "revision", "partial"])
def test_lost_draft(leases, monkeypatch, change):
    draft = lost(leases, monkeypatch)
    with pytest.raises(AsbRpcError):
        leases.start(draft=True)
    (worker,) = leases.records()
    assert leases.gc()["pending"] == [worker]
    slot = age(leases, worker)
    if change == "replaced":
        draft["id"] = "someone-else"
    elif change == "revision":
        draft["revision"] += 1
    elif change == "account_pc":
        leases.backend.list_computers = Mock(return_value={"items": [{"kind": "user", "environment_id": "draft-live"}]})
    elif change == "partial":
        leases.backend.list_computers = Mock(return_value={"items": [], "has_more": True})
    output = leases.gc()
    if change == "none":
        assert output["released"] == [worker] and not slot.holder()
        assert leases.asb.discards == ["owned"] and not leases.records()
    else:
        assert output["pending"] == [worker] and slot.holder()
        assert not leases.asb.discards


def test_late_draft_read_requires_creation_window(leases, monkeypatch):
    real = leases.asb.unary
    created = None
    late = False

    def rpc(method, request=None, **kwargs):
        nonlocal created
        if method.endswith("CreateOnboardingDraft"):
            created = time.time()
            raise AsbRpcError("lost reply", status_code=504)
        if method.endswith("ReadConfig"):
            if not late:
                raise AsbRpcError("inventory down", status_code=503)
            return {"config": ready_config(draft=dict(id="owned", environmentId="draft-live", createdAt=created))}
        if method.endswith("ExecuteCommand"):
            return UNUSED
        return real(method, request, **kwargs)

    monkeypatch.setattr(leases.asb, "unary", rpc)
    with pytest.raises(AsbRpcError):
        leases.start(draft=True)
    (worker,) = leases.records()
    late = True
    now = time.time()
    for module in (env, found_container):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now + 3600, monotonic=time.monotonic))
    created += 900
    assert leases.gc()["pending"] == [worker] and not leases.asb.discards
    created -= 900
    assert leases.gc()["released"] == [worker] and leases.asb.discards == ["owned"]


def test_pending_setup_session_stop(leases, monkeypatch):
    bundle = make_bundle(leases.asb)
    d = McpDispatcher(resolve_profile(codex_home=leases.home), tool_set="full", client_factory=lambda _: bundle)
    d.enable_destructive_tools = True
    lost(leases, monkeypatch)

    def stop(worker):
        params = {"name": "env_stop", "arguments": {"worker": worker}}
        return d.handle_message({"id": 1, "method": "tools/call", "params": params})["result"]["structuredContent"]

    try:
        with pytest.raises(AsbRpcError):
            leases.start(draft=True, owner=d._stdio_owner)
        (worker,) = leases.records()
        assert stop(worker)["code"] == "cleanup_pending"
        slot = age(leases, worker)
        result = stop(worker)
        assert result["lifecycle"]["state"] == "released" and not slot.holder()
        assert result["setup_error"] == "asb_rpc_error"
        with pytest.raises(AsbRpcError):
            leases.start(draft=True, owner="unrelated")
        (other,) = leases.records()
        assert stop(other)["code"] == "unknown_id"
    finally:
        d.close()


def test_snapshot_setup_only_original_session(leases, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: leases.home / "user")
    leases.asb.auth = SimpleNamespace(codex_home=leases.home, read=lambda **kw: SimpleNamespace(account_id="local"))
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", lambda *_: nullcontext(leases.backend))
    bundle = make_bundle(leases.asb)
    sessions = [
        McpDispatcher(resolve_profile(codex_home=leases.home), tool_set="full", client_factory=lambda _: bundle)
        for _ in range(2)
    ]
    upstream = leases.asb.unary
    requested = False

    def rpc(method, request=None, **kw):
        nonlocal requested
        if method.endswith("CreateOnboardingDraft"):
            requested = True
            raise AsbRpcError("lost", status_code=504)
        if method.endswith("ReadConfig"):
            return {"config": ready_config(draft={"id": "owned", "environmentId": "draft-live"} if requested else None)}
        return upstream(method, request, **kw)

    def setup(**kwargs):
        with cloud._snapshot_lease(leases.asb, "asenvcfg_mine"):
            pytest.fail("lost receipt")

    monkeypatch.setattr(leases.asb, "unary", rpc)
    try:
        a, b = sessions
        with pytest.raises(AsbRpcError):
            cloud.prepare(
                SimpleNamespace(prepare_managed=setup), None, threading.Event(), offline=False, owner=a.team.session
            )
        (worker,) = leases.records()
        slot = age(leases, worker)
        for d in sessions:
            d.enable_destructive_tools = True
        message = {"id": 1, "method": "tools/call", "params": {"name": "env_stop", "arguments": {"worker": worker}}}
        assert b.handle_message(message)["result"]["isError"] and slot.holder()
        # The server withdrew the draft. A lost create never proved thread ownership.
        requested = False
        result = a.handle_message(message)["result"]["structuredContent"]
        assert result["setup_error"] == "asb_rpc_error" and not slot.holder()
    finally:
        for d in sessions:
            d.close()


def abandoned(leases, monkeypatch):
    pool = wp.WorkerPool(leases.home, leases.backend, leases.asb, spares=0, fork_seed="off")
    monkeypatch.setattr(pool, "_reserve_slot", Mock(side_effect=BridgeError("crash")))
    monkeypatch.setattr(wp._ForkReservation, "release", lambda self: False)
    from test_cloud_env import MANAGED
    from test_fork_batch_isolation import ACQUIRE

    with pytest.raises(BridgeError):
        pool.acquire("crash", environment=MANAGED, **ACQUIRE)
    pool._lease.release()
    assert leases.slot.holder()["since"] <= time.time()
    pool.close()
    monkeypatch.setattr(wp, "_pid_alive", lambda _: False)
    return pool


def test_fork_gc_race(leases, monkeypatch):
    pool = abandoned(leases, monkeypatch)
    proof = json.loads((pool.root / "managed-owner.json").read_text())
    assert proof["process_start"] == wp._process_start(os.getpid()) and proof["process_start"]
    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(lambda _: leases.gc(), range(2)))
    assert sum(r.get("managed_slot", {}).get("state") == "released" for r in results) == 1
    assert not leases.slot.holder()
    assert pool.release("crash")["remote_archive"] == "not_needed"


def test_doctor_local_and_inventory(leases, monkeypatch):
    pool = abandoned(leases, monkeypatch)
    args = SimpleNamespace(local_only=True, allow_direct_refresh=False, base_url=None, asb_url=None)
    monkeypatch.setattr("dot_bridge.auth.AuthManager", Mock())
    monkeypatch.setattr("dot_bridge.asb.AsbClient", lambda *a, **kw: nullcontext(leases.asb))
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", lambda *a, **kw: nullcontext(leases.backend))
    inventory = Mock(return_value={"items": []})
    leases.backend.list_computers = inventory
    local = env.doctor_cleanup(leases.home, args)["managed_slot"]
    assert local["state"] == "held" and local["owner_liveness"] == "dead"
    assert local["recovery"] == f'dot_bridge --codex-home "{leases.home}" env gc --json'
    assert not inventory.called
    args.local_only = False
    with FileLock(str(pool.root / "managed.lock")):
        assert env.doctor_cleanup(leases.home, args)["pending"]
    assert env.doctor_cleanup(leases.home, args)["managed_slot"]["state"] == "released"
    inventory.assert_called_once_with(include_cloud=True)


def test_doctor_missing_owner_metadata(leases, monkeypatch):
    args = SimpleNamespace(local_only=False, allow_direct_refresh=False, base_url=None, asb_url=None)
    monkeypatch.setattr("dot_bridge.auth.AuthManager", Mock())
    monkeypatch.setattr("dot_bridge.asb.AsbClient", lambda *a, **kw: nullcontext(leases.asb))
    monkeypatch.setattr("dot_bridge.backend.DotsBackendClient", lambda *a, **kw: nullcontext(leases.backend))
    leases.slot.acquire(client="managed", session="unknown", worker="missing")
    result = env.doctor_cleanup(leases.home, args)
    assert result["managed_slot"]["owner_liveness"] == "unknown"
    assert result["managed_slot"]["inventory"] == "clear"
    assert result["pending"] == ["managed_fork"] and leases.slot.holder()


def test_close_replay_does_not_hide_held_slot(leases):
    from test_w3_c import server, tool

    from dot_bridge.container_lock import ContainerLock, compute_root

    upstream = Compute()
    d = server(leases.home, make_bundle(upstream))
    try:
        team = d.team
        with team.lock:
            team._bury({"id": "a" * 32, "name": "closed"}, {"remote_archive": "not_needed"})
        slot = ContainerLock.compute(compute_root(team.root.parent.parent, upstream))
        slot.acquire(client="managed", session="unknown", worker=wp.key_hash("agent:" + "a" * 32 + ":closed"))
        page = tool(d, "close", name="closed")["structuredContent"]
        assert page["remote_archive"] == "pending" and page["status"] == "cleanup_pending"
        assert slot.holder()
    finally:
        d.close()


@pytest.mark.parametrize("block", ["inventory", "partial", "registry", "ledger", "replacement", "unknown"])
def test_fork_guard(leases, monkeypatch, block):
    pool = abandoned(leases, monkeypatch)
    slot = leases.slot
    held = slot.holder()
    if block == "inventory":
        leases.backend.list_computers = Mock(return_value={"items": [{"kind": "managed", "environment_id": "live"}]})
    if block == "partial":
        leases.backend.list_computers = Mock(return_value={"items": [], "next_cursor": "more"})
    if block == "registry":
        with pool.registry.lock:
            pool.registry.save({held["worker"]: {"thread_id": "bound", "status": "idle"}})
    if block == "ledger":
        pool.forks.open(
            "src",
            0,
            1,
            reservation={"worker": held["worker"], "compute_owner": held["session"], "compute_account": "offline"},
        )
    if block == "replacement":

        def switch(**kwargs):
            slot.release(session=held["session"], worker=held["worker"], stopped=True)
            slot.acquire(client="managed", session="other", worker="other")
            return {"items": []}

        leases.backend.list_computers = switch
    if block == "unknown":
        (pool.root / "managed-owner.json").unlink()
    result = env.doctor_environments(leases.home, leases.backend, leases.asb)
    status = result["managed_slot"]
    assert status["state"] == "held" and status["age_s"] >= 0
    assert status["phase"] and status["owner_liveness"] in ("dead", "unknown")
    assert "env gc --json" in status["recovery"]
    assert slot.holder()
    if block == "replacement":
        assert slot.holder()["session"] == "other"
    elif block not in ("registry", "ledger"):
        assert pool.managed_slot_busy()
        assert pool.release("crash")["remote_archive"] == "pending"


def test_unreadable_process_stamp(leases, monkeypatch):
    pool = abandoned(leases, monkeypatch)
    path = pool.root / "managed-owner.json"
    proof = json.loads(path.read_text())
    proof["process_start"] = ["invalid"]
    path.write_text(json.dumps(proof))
    assert leases.gc()["managed_slot"]["owner_liveness"] == "unknown"
    assert leases.slot.holder()


def test_reused_pid(leases, monkeypatch):
    abandoned(leases, monkeypatch)
    monkeypatch.setattr(wp, "_pid_alive", lambda _: True)
    monkeypatch.setattr(wp, "_process_start", lambda _: "different", raising=False)
    assert leases.gc()["managed_slot"]["state"] == "released"
    assert not leases.slot.holder()
