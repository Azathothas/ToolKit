# SPDX-License-Identifier: 0BSD
"""Managed admission, owner loss and export regressions. All services are fakes."""

import threading
import time

import pytest
from filelock import FileLock
from test_cloud_env import MANAGED
from test_followup_polish import _finish_stalled, _stalling
from test_fork_batch_isolation import ACQUIRE, LostReplyAsb, _pool
from test_w3_c import codex_bundle, server, tool, wait_ready
from test_w3_c import managed as managed

from dot_bridge import worker_plane as wp
from dot_bridge.container_lock import ContainerLock, compute_root
from dot_bridge.env_access import executor_preflight
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.mcp_stdio import CallContext


def view(d, name="one"):
    roster = tool(d, "list", compact=True)["structuredContent"]["agents"]
    return next(r for r in roster if r["name"] == name)


def until(check):
    end = time.monotonic() + 60  # Against a hang. With 0.7 s for each write of the record a step took 21 s.
    while not check():
        assert time.monotonic() < end
        time.sleep(0.03)


def test_cloudloss_readiness(tmp_path, managed, monkeypatch):
    d = server(tmp_path, managed)
    entered, resume = threading.Event(), threading.Event()
    fork = managed.asb.fork_thread

    def hold(*args, **kwargs):
        entered.set()
        assert resume.wait(6)
        return fork(*args, **kwargs)

    monkeypatch.setattr(managed.asb, "fork_thread", hold)
    try:
        receipt = tool(d, "spawn", name="one", environment="managed", prompt="tick")["structuredContent"]
        assert entered.wait(3)
        for state in (receipt, view(d)):
            assert state["inputs_ready"] and state["exec_ready"] is False
        resume.set()
        assert wait_ready(d, ["one"])[0]["status"] == "completed"
        assert view(d)["exec_ready"]
        guide = tool(d, "capabilities", refresh=True)["structuredContent"]["managed_guidance"]
        assert "exec_ready" in guide and "no files" in guide
    finally:
        resume.set()
        d.close()


def test_live_session_wait_progress(tmp_path, managed):
    d = server(tmp_path, managed)
    _stalling(managed.asb)
    progress = []
    ctx = CallContext(None, 0, threading.Event(), lambda _, __, msg: progress.append(msg), d.profile_ctx)
    try:
        tool(d, "spawn", name="one", environment="managed", prompt="STALL")
        until(lambda: view(d).get("exec_ready"))
        result = d.team._observe("wait", {"names": ["one"], "timeout": 0.25}, ctx)
        assert result["agents"][0]["exec_ready"] and not result["ready"]
        assert "working" in progress[0] and "waiting for Dot workers" in progress[0]
    finally:
        _finish_stalled(managed.asb)
        d.close()


def test_managed_deadlines(tmp_path, managed, monkeypatch):
    monkeypatch.setattr(wp.WorkerPool, "managed_slot_busy", lambda self: {"reason": "reserved", "retry_after_s": 120})
    d = server(tmp_path, managed)
    try:
        for name, timeout in (("one", 2), ("two", 1)):
            reply = tool(d, "spawn", name=name, prompt="tick", environment="managed", queue_timeout_s=timeout)
            assert not reply["isError"]
        until(lambda: view(d).get("queue_reason") == "reserved")
        assert view(d)["retry_after_s"] <= 2
        second = view(d, "two")
        assert second["queue_position"] == 2 and second["queue_reason"] == "managed_fifo"
        assert second["queued_s"] >= 0 and second["queue_timeout_s"] == 1
        until(lambda: view(d, "two")["status"] == "failed")
        assert view(d)["status"] == "queued"
        until(lambda: view(d)["status"] == "failed")
        for name in ("one", "two"):
            assert view(d, name)["error_code"] == "queue_timeout"
            assert "worker_" in view(d, name)["error"]
            page = tool(d, "result", name=name)["structuredContent"]
            assert page["queued_s"] >= page["queue_timeout_s"]
            assert page["queue_position"] >= 1 and page["queue_reason"]
            assert page["submission"] == "rejected" and page["remote_turn_created"] is False
        assert not managed.asb.forks
    finally:
        d.close()


def test_worker_capacity_queue(tmp_path, managed, monkeypatch):
    d = server(tmp_path, managed)
    monkeypatch.setattr(d.team, "_committed_workers", lambda: 100)
    try:
        tool(d, "spawn", name="one", environment="managed", prompt="wait", queue_timeout_s=1)
        until(lambda: view(d)["status"] == "failed")
        assert tool(d, "result", name="one")["structuredContent"]["queue_reason"] == "worker_capacity"
    finally:
        d.close()


def test_default_queue_bound(tmp_path, managed, monkeypatch):
    monkeypatch.setattr(wp.WorkerPool, "managed_slot_busy", lambda self: {"retry_after_s": 120})
    d = server(tmp_path, managed)
    try:
        r = tool(d, "spawn", name="one", prompt="tick", environment="managed")["structuredContent"]
        assert 0 < r["queue_timeout_s"] < 480
        assert tool(d, "send", name="one", message="next", queue_timeout_s=0)["isError"]
    finally:
        d.close()


def test_followup_expires_without_running(tmp_path):
    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    release = threading.Event()
    calls = []
    run = bundle.asb.run_turn

    def hold(prompt, **kwargs):
        calls.append(prompt)
        assert release.wait(6)
        return run(prompt, **kwargs)

    bundle.asb.run_turn = hold
    try:
        tool(d, "spawn", name="one", backend="codex", prompt="first")
        until(lambda: calls)
        queued = tool(d, "send", name="one", message="second", queue_timeout_s=2)["structuredContent"]
        assert queued["queue_reason"] == "active_turn" and queued["queue_position"] == 1
        until(lambda: "one" not in d.team.pending)
        result = tool(d, "result", name="one", turn=2)["structuredContent"]
        assert result["error_code"] == "queue_timeout"
        assert result["queue_reason"] == "active_turn" and result["queued_s"] >= 1
        release.set()
        until(lambda: not d.team.jobs)
        assert calls == ["first"]
    finally:
        release.set()
        d.close()


def test_prefix_directory_separator(tmp_path, managed):
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        tool(
            d,
            "spawn",
            name="one",
            prompt="copy",
            environment="managed",
            allow_writes=True,
            files=[dict(path="mill/copy", content="tick")],
            outputs=["mill/copy"],
        )
        assert wait_ready(d, ["one"])[0]["status"] == "completed"
        args = dict(name="one", export_artifacts=True, dest="out", expected_files=["copy"])
        for bad in ("/", "../mill/", "mill//child/"):
            assert tool(d, "result", **args, strip_prefix=bad)["isError"]
        assert not tool(d, "result", **args, strip_prefix="mill/")["isError"]
        assert (tmp_path / "out/copy").read_text() == "tick"
    finally:
        d.close()


@pytest.mark.parametrize("during_fork", [True, False])
def test_cloudloss_unregistered_reservation(tmp_path, monkeypatch, during_fork):
    """A dies before AddUserMessage. B must verify both process and lease before reclaiming."""
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    asb = LostReplyAsb()
    a, b = _pool(tmp_path, asb), _pool(tmp_path, asb)
    slot = ContainerLock.compute(compute_root(tmp_path, asb))
    try:
        if during_fork:

            def lose_reply(*args, **kwargs):
                raise AsbRpcError("lost", status_code=504)

            monkeypatch.setattr(asb, "fork_thread", lose_reply)
        else:

            def crash(*args, **kwargs):
                raise BridgeError("owner exited", code="cancelled")

            monkeypatch.setattr(a, "_reserve_slot", crash)
            monkeypatch.setattr(wp._ForkReservation, "release", lambda self: False)
        with pytest.raises(BridgeError):
            a.acquire("cloud", environment=MANAGED, **ACQUIRE)
        assert slot.holder()
        assert b.release("cloud")["remote_archive"] != "not_needed"
        assert b.managed_slot_busy()["state"] == "held"
        with monkeypatch.context() as patch:
            patch.setattr(wp, "_pid_alive", lambda pid: False)
            assert b.managed_slot_busy()["state"] == "held"
        a._lease.release()
        assert b.managed_slot_busy()
        with monkeypatch.context() as patch:
            patch.setattr(wp, "_pid_alive", lambda pid: False)
            if during_fork:
                # D10 requires journal settlement before the slot becomes available.
                assert not executor_preflight(tmp_path, b.backend, asb)["ready"]
                assert b.release("cloud")["remote_archive"] == "pending"
                assert slot.holder()
                b.clock = lambda: time.time() + 200
                assert b.release("cloud")["remote_archive"] == "not_needed"
            assert b.managed_slot_busy() is None
            assert slot.holder() is None
        assert not asb.archived
    finally:
        a.close()
        b.close()


def test_fork_queue_deadline(tmp_path, managed):
    d = server(tmp_path, managed)
    pool = d.team._worker_pool(managed)
    pool.fork_concurrency = 1
    try:
        with FileLock(str(pool.root / "fork-slot-0.lock")):
            tool(d, "spawn", name="one", prompt="wait", queue_timeout_s=1)
            until(lambda: view(d)["status"] == "failed")
            assert view(d)["error_code"] == "queue_timeout"
            result = tool(d, "result", name="one")["structuredContent"]
            assert result["queue_reason"] == "fork" and result["queue_position"] == 1
        assert not managed.asb.forks
    finally:
        d.close()


def test_cloudloss_adopt_mid_fork(tmp_path, managed, monkeypatch):
    """Restore only the team row from the instant A died, before a fork receipt could reach it."""
    a, b = server(tmp_path, managed), server(tmp_path, managed)
    pool = a.team._worker_pool(managed)
    slot = ContainerLock.compute(compute_root(pool.home, managed.asb))
    snapshot = {}

    def crash(*args, **kwargs):
        with a.team.lock:
            snapshot.update(a.team._load(a.team._path("one")))
        raise AsbRpcError("lost fork reply", status_code=504)

    monkeypatch.setattr(managed.asb, "fork_thread", crash)
    try:
        reply = tool(
            a,
            "spawn",
            name="one",
            environment="managed",
            prompt="tick",
            outputs=["tick.txt"],
            allow_writes=True,
            timeout_s=480,
        )
        assert not reply["isError"]
        until(lambda: not a.team.jobs and not a.team._retirements)
        assert snapshot["inputs_ready"] and not snapshot["exec_ready"]
        assert slot.holder() and pool.forks.unsettled()
        with a.team.lock:
            a.team._save(snapshot)
            a.team.lease.release()
            pool._lease.release()
        monkeypatch.setattr(wp, "_pid_alive", lambda pid: False)
        assert not tool(b, "adopt", name="one")["isError"]
        pending = tool(b, "close", name="one", discard_unread=True)["structuredContent"]
        assert pending["status"] == "cleanup_pending" and pending["remote_archive"] == "pending"
        assert slot.holder()
        b.team._worker_pool(managed).clock = lambda: time.time() + 200
        final = tool(b, "close", name="one", discard_unread=True)["structuredContent"]
        assert final["status"] == "closed" and slot.holder() is None
        assert not managed.asb.added
    finally:
        b.close()
        a.close()


def test_cloudloss_close_rechecks_reservation(tmp_path, managed, monkeypatch):
    d = server(tmp_path, managed)
    pool = d.team._worker_pool(managed)
    slot = ContainerLock.compute(compute_root(pool.home, managed.asb))
    try:
        monkeypatch.setattr(pool, "managed_slot_busy", lambda: {"retry_after_s": 5})
        tool(d, "spawn", name="one", prompt="tick", environment="managed", queue_timeout_s=1)
        until(lambda: view(d)["status"] == "failed")
        with d.team.lock:
            row = d.team._load(d.team._path("one"))
            row["slot_owner"] = d.team.session
            d.team._container_lock().acquire(client="test", session=d.team.session, worker="one")
            d.team._save(row)
        key = wp.key_hash("agent:" + row["id"] + ":one")
        slot.acquire(client="managed", session="foreign", worker=key)
        pending = tool(d, "close", name="one", discard_unread=True)["structuredContent"]
        assert pending["status"] == "cleanup_pending" and pending["remote_archive"] == "pending"
        assert pending["retry_after_s"] > 0
        slot.release(session="foreign", worker=key, stopped=True)
        done = tool(d, "close", name="one", discard_unread=True)["structuredContent"]
        assert done["status"] == "closed"
    finally:
        d.close()


def test_registered_claim_requires_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    asb = LostReplyAsb()
    a, b = _pool(tmp_path, asb), _pool(tmp_path, asb)
    try:
        a.acquire("registered", environment=MANAGED, **ACQUIRE)
        a._lease.release()
        monkeypatch.setattr(wp, "_pid_alive", lambda pid: False)
        assert b.managed_slot_busy()["state"] == "held"
        assert ContainerLock.compute(compute_root(tmp_path, asb)).holder()
    finally:
        a.close()
        b.close()


def test_foreign_reservation_survives(tmp_path):
    asb = LostReplyAsb()
    pool = _pool(tmp_path, asb)
    slot = ContainerLock.compute(compute_root(tmp_path, asb))
    try:
        slot.acquire(client="env", session="foreign", worker=wp.key_hash("cloud"))
        assert pool.managed_slot_busy()["reason"] == "reserved"
        assert pool.release("cloud")["remote_archive"] == "pending"
        assert slot.holder()
    finally:
        pool.close()
