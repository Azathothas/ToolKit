# SPDX-License-Identifier: 0BSD
"""Capabilities stay responsive across slow remote lookups, without freezing local state."""

import threading
import time
from unittest.mock import Mock

from test_fix_f import server, tool
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb

from dot_bridge import capability_cache, cloud_worker_env
from dot_bridge.capability_cache import capability_snapshot
from dot_bridge.errors import BridgeError


def test_capabilities_does_not_wait_for_remote_probes(tmp_path, monkeypatch):
    bundle = make_bundle(FakeAsb())
    entered, release = threading.Event(), threading.Event()

    def slow_quota(*, use_cache):
        entered.set()
        assert release.wait(30)
        return {"allowed": False, "limit_reached": True}

    bundle.quota.preflight.side_effect = slow_quota
    ready = Mock(return_value={"managed": True, "offline": False})
    monkeypatch.setattr(cloud_worker_env, "config_readiness", ready)
    dispatcher = server(tmp_path, bundle, result_root=tmp_path, allow_codex=False)
    try:
        cache = capability_cache._Cache()
        bundle._capability_caches = {tmp_path / "home": cache}
        wait_for = cache.lock.wait_for
        budgets = []

        def cold_wait(predicate, timeout=None):
            # Check the budget offered to the probe independently of when pytest gets CPU time.
            budgets.append(timeout)
            return wait_for(predicate, timeout)

        with monkeypatch.context() as patch:
            patch.setattr(cache.lock, "wait_for", cold_wait)
            cap = tool(dispatcher, "capabilities")["structuredContent"]
        assert None not in budgets and sum(budgets) < 1, budgets
        assert entered.wait(30)
        assert "capability_cache" not in cap
        assert cap["fork_sources"] is None
        assert cap["status"] == "pending" and "cloud_configs" not in cap
        assert cap["backends"]["codex"]["enabled"] is False
        assert cap["result_root"] == str(tmp_path)
        release.set()
        with cache.lock:
            assert cache.lock.wait_for(lambda: not cache.running, timeout=30)
        cap = tool(dispatcher, "capabilities")["structuredContent"]
        cached = capability_snapshot(bundle, dispatcher.team._pool, tmp_path / "home", refresh=False)
        assert cached["cloud_configs"]["managed"] is True
        assert cap["backends"]["codex"]["quota"]["limit_reached"] is True
        dispatcher.team.client_roots = (tmp_path / "home",)
        dispatcher.team.job_workers["job"] = 2
        updated = tool(dispatcher, "capabilities")["structuredContent"]
        assert updated["limits"]["running_now"] == 2
        assert updated["workspace_roots"] == [str(tmp_path / "home")]
        bundle.quota.preflight.assert_called_once_with(use_cache=True)
        ready.assert_called_once()
        tool(dispatcher, "capabilities", refresh=True)
        bundle.quota.preflight.assert_called_with(use_cache=False)
        assert ready.call_count == 2
    finally:
        release.set()
        dispatcher.close()


def test_expired_snapshot_has_one_background_refresh_and_bounded_staleness(tmp_path, monkeypatch):
    bundle = make_bundle(FakeAsb())
    bundle.quota.preflight.return_value = {"allowed": True}
    pool = Mock()
    pool.discover_sources.return_value = ["one"]
    now = [100.0]
    monkeypatch.setattr(capability_cache, "time", Mock(monotonic=lambda: now[0]))
    entered, release = threading.Event(), threading.Event()

    def delayed(*, refresh):
        entered.set()
        release.wait(4)
        return []

    def read():
        return capability_snapshot(bundle, pool, tmp_path, refresh=False)

    first = capability_snapshot(bundle, pool, tmp_path, refresh=True)
    assert first["fork_sources"] == 1
    pool.discover_sources.side_effect = delayed
    now[0] += capability_cache.DEFAULT_QUOTA_CACHE_TTL + 1
    try:
        assert read()["fork_sources"] == 1
        assert entered.wait(1)
        for _ in range(5):
            assert read()["cache"]["refreshing"]
        now[0] += capability_cache.MAX_STALE_S
        assert read()["fork_sources"] is None
        assert pool.discover_sources.call_count == 2
    finally:
        release.set()
    deadline = time.monotonic() + 2
    while read()["cache"]["refreshing"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert read()["fork_sources"] == 0


def test_probe_failure_is_private_and_isolated_by_client_bundle(tmp_path):
    pool = Mock()
    pool.discover_sources.side_effect = RuntimeError("private upstream data")
    first, second = make_bundle(FakeAsb()), make_bundle(FakeAsb())
    first.quota.preflight.side_effect = BridgeError("private upstream data", code="unavailable")
    second.quota.preflight.return_value = {"allowed": True}
    failed = capability_snapshot(first, pool, tmp_path, refresh=True)
    assert failed["quota"] == {"error_code": "unavailable"}
    assert failed["fork_sources"] is None
    assert "private upstream data" not in repr(failed)
    assert capability_snapshot(second, pool, tmp_path, refresh=True)["quota"] == {"allowed": True}
    second.quota.preflight.return_value = {"source": "none", "allowed": True}
    assert capability_snapshot(second, pool, tmp_path, refresh=True)["quota"] is None


def test_forced_read_during_cold_lookup_rechecks_quota_and_sources(tmp_path):
    bundle = make_bundle(FakeAsb())
    pool = Mock()
    pool.discover_sources.side_effect = lambda *, refresh: ["new"] if refresh else []
    release = threading.Event()

    def preflight(*, use_cache):
        if use_cache:
            release.wait(4)
        return {"allowed": use_cache}

    bundle.quota.preflight.side_effect = preflight
    try:
        initial = capability_snapshot(bundle, pool, tmp_path, refresh=False)
        assert initial["cache"] == {"age_s": None, "refreshing": True}
    finally:
        release.set()
    fresh = capability_snapshot(bundle, pool, tmp_path, refresh=True)
    assert fresh["fork_sources"] == 1 and fresh["quota"]["allowed"] is False
    assert bundle.quota.preflight.call_count == 2
