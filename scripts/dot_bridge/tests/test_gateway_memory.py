# SPDX-License-Identifier: 0BSD
import json
import threading
from types import SimpleNamespace

import pytest
from test_worker_plane import FakeAsb, FakeBackend, make_pool

from dot_bridge import catalog


def test_worker_key_lock_lives_as_long_as_its_callers(tmp_path):
    pool = make_pool(tmp_path, FakeBackend(), FakeAsb())
    try:
        with pool._key_lock("active"):
            assert not pool._key_lock("active").acquire(blocking=False)
            for n in range(100):
                with pool._key_lock(str(n)):
                    pass
            assert len(pool._key_locks) == 1
        assert not pool._key_locks
    finally:
        pool.close()


def test_catalog_versions_evict_oldest(tmp_path):
    cache = catalog.ModelCatalog()
    backend = SimpleNamespace(get_wham_models=lambda **_: {"models": []})
    for version in range(130):
        cache.rows(backend, tmp_path, str(version))
    assert len(cache._rows) == 128
    assert {key[-1] for key in cache._rows} == {str(v) for v in range(2, 130)}
    cache.rows(backend, tmp_path, "0")
    assert cache.fetches == 131


def test_local_catalogs_can_reload_after_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "_cached_files", {})
    for n in range(130):
        home = tmp_path / str(n)
        home.mkdir()
        (home / "models_cache.json").write_text(json.dumps({"models": [{"slug": str(n)}]}))
        assert catalog.cached_models(home) == [{"slug": str(n)}]
    assert len(catalog._cached_files) == 128
    assert catalog.cached_models(tmp_path / "0") == [{"slug": "0"}]


def test_finished_receipt_guards_release_their_local_queues(tmp_path):
    from dot_bridge import replay

    for n in range(100):
        with replay.owned(tmp_path, f"{n:03x}-receipt"):
            pass
    assert not any(str(tmp_path) in key for key in replay._guard_queues)


def test_janitor_drains_expired_bindings_without_rescanning(tmp_path):
    from unittest.mock import Mock
    from dot_bridge import provider_bridge as pb

    bridge = pb.WorkerBridge(lambda *_: Mock(), clock=lambda: 1e9, janitor=False)
    states = [bridge.state(SimpleNamespace(codex_home=tmp_path / str(i)), None) for i in range(2)]
    for state in states:
        for i in range(20):
            state.store.create(str(i), "prefix", "s").updated_at = 0
        state.store.create("current", "prefix", "s")
        state.store.idle = Mock(wraps=state.store.idle)

    intervals = []

    def wait(seconds):
        intervals.append(seconds)
        return intervals.count(pb.SWEEP_INTERVAL_S) > 1

    bridge._janitor_stop.wait = wait
    bridge._janitor_loop()
    assert [len(state.store.known()) for state in states] == [1, 1]
    assert all(state.store.idle.call_count == 1 for state in states)
    assert all(state.pool.release.call_count == 20 for state in states)


def test_long_conversation_keeps_bounded_tool_display_history(tmp_path):
    from dot_bridge import provider_bridge as pb
    from dot_bridge.asb import ToolCall

    b = pb.Binding("key", "header", "scope")
    store = pb.BindingStore(tmp_path)
    ex = SimpleNamespace(binding=b, response_id="response", tool_calls=0)
    for n in range(pb.MAX_EMITTED_CALLS + 3):
        call = ToolCall(request_id=str(n), name="test", namespace="", arguments={})
        item = pb.Exchange._call_item(ex, call)
        b.remember_answers({item["call_id"]: "digest"})
        b.calls.clear()
    store.save(b, required=True)
    assert len(b.emitted_calls) == pb.MAX_EMITTED_CALLS
    assert len(b.answer_proofs) == pb.MAX_EMITTED_CALLS + 3
    assert not b.incomplete_call_history


def test_saved_binding_keeps_pending_calls_and_flags_unknown_old_echoes(tmp_path):
    from dot_bridge import provider_bridge as pb

    binding = pb.Binding("key", "header", "scope")
    binding.emitted_calls = {str(n): {"name": "test"} for n in range(pb.MAX_EMITTED_CALLS + 2)}
    binding.calls = {"0": "open"}
    binding.paused = {"calls": {"0": "open"}}
    store = pb.BindingStore(tmp_path)
    store.save(binding, required=True)
    assert "0" in binding.emitted_calls
    assert "1" not in binding.emitted_calls
    assert binding.incomplete_call_history


def test_draining_listener_leaves_the_successors_binding_on_disk(tmp_path):
    from unittest.mock import Mock
    from dot_bridge import provider_bridge as pb

    now = [1.0]
    pool = Mock(tool_deadline_s=0, hand_over=Mock(return_value=0))
    bridge = pb.WorkerBridge(lambda *_: pool, clock=lambda: now[0], janitor=False)
    profile = SimpleNamespace(codex_home=tmp_path)
    store = bridge.state(profile, None).store
    for key in ("first", "conversation"):
        store.save(store.create(key, "header", "scope"), required=True)
    now[0] += 86401
    sweep = bridge._sweep_idle()
    assert next(sweep) == 1

    bridge.hand_over()
    successor = pb.BindingStore(store.root, clock=bridge.clock)
    resumed = successor.get("conversation")
    resumed.last_response_id = "returned"
    successor.save(resumed, required=True)
    list(sweep)
    bridge.sweep_all()
    assert pb.BindingStore(store.root, clock=bridge.clock).by_response("returned")
    # Accepted requests may still need profile state during the drain.
    assert bridge.state(profile, None).store is store


@pytest.mark.parametrize("saved", ["before the sweep", "while it archives", "after a long archive"])
def test_a_sweep_keeps_what_another_gateway_has_saved(tmp_path, monkeypatch, saved):
    from unittest.mock import Mock
    from dot_bridge import provider_bridge as pb

    now, pool, writer = [1.0], Mock(tool_deadline_s=0), []
    bridge = pb.WorkerBridge(lambda *_: pool, clock=lambda: now[0], janitor=False)
    store = bridge.state(SimpleNamespace(codex_home=tmp_path), None).store
    store.save(store.create("conversation", "header", "scope"), required=True)
    other = pb.BindingStore(store.root, clock=bridge.clock)
    resumed = other.get("conversation")
    resumed.last_response_id = "fresh"
    now[0] += 86401

    def save():
        other.save(resumed, required=True)

    def archive(*_, **__):
        writer.append(threading.Thread(target=save))
        writer[0].start()
        # It waits for the cleaner, but not for ever.
        writer[0].join(0.5 if saved == "while it archives" else 30)
        assert writer[0].is_alive() == (saved == "while it archives")

    if saved == "before the sweep":
        save()
    else:
        monkeypatch.setattr(pb, "RECORD_WAIT_S", 30 if saved == "while it archives" else 0.05)
        pool.release.side_effect = archive
    bridge.sweep_all()
    for thread in writer:
        thread.join(30)
    assert pool.release.called == bool(writer)
    assert pb.BindingStore(store.root, clock=bridge.clock).by_response("fresh")
    assert store.known() == [] and store.by_response("fresh")


def test_a_sweep_leaves_a_record_that_another_gateway_writes_now(tmp_path):
    from unittest.mock import Mock
    from dot_bridge import provider_bridge as pb

    now, pool = [1.0], Mock(tool_deadline_s=0)
    bridge = pb.WorkerBridge(lambda *_: pool, clock=lambda: now[0], janitor=False)
    store = bridge.state(SimpleNamespace(codex_home=tmp_path), None).store
    store.save(store.create("conversation", "header", "scope"), required=True)
    now[0] += 86401
    with pb.BindingStore(store.root).exclusive("conversation", 1):
        bridge.sweep_all()
    assert not pool.release.called and store.known()
    bridge.sweep_all()
    assert pool.release.called and not store.known() and not list(store.root.glob("*.json"))


@pytest.mark.parametrize("clock_change", [0, -3600])
def test_sweep_preserves_replacement_after_clock_adjustment(tmp_path, clock_change):
    from unittest.mock import Mock
    from dot_bridge import provider_bridge as pb

    now = [90000]
    pool = Mock(tool_deadline_s=0)
    bridge = pb.WorkerBridge(lambda *_: pool, clock=lambda: now[0], janitor=False)
    store = bridge.state(SimpleNamespace(codex_home=tmp_path), None).store
    store.save(store.create("conversation", "header", "scope"), required=True)
    writer = pb.BindingStore(store.root, clock=lambda: now[0])
    resumed = writer.get("conversation")
    resumed.last_response_id = "next"
    now[0] += clock_change
    writer.save(resumed, required=True)
    now[0] = 90000 + 86401
    bridge.sweep_all()
    assert store._path("conversation").exists()
    pool.release.assert_not_called()
    assert pb.BindingStore(store.root).get("conversation").last_response_id == "next"


def test_save_during_final_removal_survives_the_sweep(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock
    from dot_bridge import provider_bridge as pb

    now = [1]
    bridge = pb.WorkerBridge(lambda *_: Mock(tool_deadline_s=0), clock=lambda: now[0], janitor=False)
    store = bridge.state(SimpleNamespace(codex_home=tmp_path), None).store
    store.save(store.create("conversation", "header", "scope"), required=True)
    other = pb.BindingStore(store.root, clock=bridge.clock)
    resumed = other.get("conversation")
    resumed.last_response_id = "new-response"
    now[0] += 86401
    monkeypatch.setattr(pb, "RECORD_WAIT_S", 0.1)
    removing, proceed = threading.Event(), threading.Event()
    forget = store.forget

    def slow_remove(binding):
        removing.set()
        assert proceed.wait(10)
        forget(binding)

    monkeypatch.setattr(store, "forget", slow_remove)
    with ThreadPoolExecutor(1) as cleaner:
        sweep = cleaner.submit(bridge.sweep_all)
        assert removing.wait(10)
        try:
            other.save(resumed, required=True)
        except pb.BridgeError as exc:
            assert exc.code == "upstream_unavailable"
            proceed.set()
            sweep.result(10)
            other.save(resumed, required=True)
        finally:
            proceed.set()
        sweep.result(10)
    assert pb.BindingStore(store.root, clock=bridge.clock).by_response("new-response")


def test_room_cache_releases_old_entries_when_their_rooms_are_never_read_again():
    from dot_bridge.backend import _TtlCache

    cache = _TtlCache()
    for number in range(129):
        cache.set(str(number), number)
    assert cache.get("0") == (False, None)
    assert cache.get("128") == (True, 128)
    cache.set("0", "reloaded")
    assert cache.get("0") == (True, "reloaded")


def test_private_path_caches_release_entries(tmp_path, monkeypatch):
    from dot_bridge import fileio

    monkeypatch.setattr(fileio, "_private_dirs", set())
    monkeypatch.setattr(fileio, "_warned_paths", set())
    monkeypatch.setattr(fileio, "make_directory", lambda *a, **kw: None)
    monkeypatch.setattr(fileio, "creation_mode", lambda *a, **kw: None)
    monkeypatch.setattr(fileio, "restrict_to_owner", lambda path: False)
    monkeypatch.setattr(fileio.log, "warning", lambda *a: None)
    for i in range(4097):
        fileio._ensure_private_dir(tmp_path / str(i))
    assert max(len(fileio._private_dirs), len(fileio._warned_paths)) <= 4096


def test_gateway_reloads_evicted_spend_estimates(tmp_path, monkeypatch):
    from dot_bridge import http_server, usage_sources

    reads = []

    def estimate(home, start):
        reads.append(home)
        return {"cost_usd": 1}

    monkeypatch.setattr(usage_sources, "monthly_dot_estimate", estimate)
    state = http_server._ServerState(None, None, None, None, None)
    for i in range(129):
        state.dot_spend_estimate(tmp_path / str(i), 1)
    assert state.dot_spend_estimate(tmp_path / "0", 1) == {"cost_usd": 1}
    assert reads.count(tmp_path / "0") == 2


def test_configuration_cache_releases_old_profiles(tmp_path, monkeypatch):
    from dot_bridge import cloud_worker_env as cloud

    monkeypatch.setattr(cloud, "_cache", {})
    for index in range(129):
        result = cloud.resolve(None, tmp_path / str(index), environ={cloud.ENV_OVERRIDE: "base"})
        assert result.source == "env:base"
    assert len(cloud._cache) == 128


def test_wire_cache_releases_old_paths(tmp_path, monkeypatch):
    from dot_bridge import wire

    monkeypatch.setattr(wire, "_cache", {})
    monkeypatch.setattr(wire, "_shared_wire", None)
    monkeypatch.setattr(wire, "wire_path", lambda: path)
    for index in range(129):
        path = tmp_path / str(index)
        assert wire.active().path == str(path)
    assert len(wire._cache) == 128


def test_binary_version_cache_releases_old_paths(tmp_path, monkeypatch):
    from dot_bridge import runtime_env

    monkeypatch.setattr(runtime_env, "_BINARY_VERSIONS", {})
    monkeypatch.setattr(runtime_env, "binary_stamp", lambda path: (1, 1))
    monkeypatch.setattr(runtime_env, "windows_image_problem", lambda path: None)
    monkeypatch.setattr(
        runtime_env, "run_subprocess_tree_safe", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="codex 1.2.3")
    )
    for index in range(129):
        assert runtime_env.codex_binary_version(str(tmp_path / str(index))) == "1.2.3"
    assert len(runtime_env._BINARY_VERSIONS) == 128


def test_repeated_desktop_refusals_keep_the_recent_profiles(tmp_path, monkeypatch):
    from dot_bridge import runtime_env

    monkeypatch.setattr(runtime_env, "_desktop_refusals", {})
    monkeypatch.setattr(runtime_env, "detect_codex_desktop_version", lambda: "1.0")

    def refuse(index):
        runtime_env.observe_desktop(
            tmp_path / str(index), "Codex Desktop/1.0 test", "Read", 426, "Unsupported Codex Desktop version 1.0"
        )

    for index in range(128):
        refuse(index)
    refuse(0)
    refuse(128)
    assert len(runtime_env._desktop_refusals) == 128
    assert runtime_env.desktop_refused(tmp_path / "0") == "1.0"
    assert runtime_env.desktop_refused(tmp_path / "1") is None
    assert runtime_env.desktop_refused(tmp_path / "128") == "1.0"


def test_worker_discovery_releases_old_warning_paths(tmp_path, monkeypatch, caplog):
    from dot_bridge import worker_plane

    monkeypatch.setattr(worker_plane, "_discovery_warnings", {})
    degraded = {"degraded_reasons": ["scan_empty"], "lister": "local"}
    for index in range(129):
        pool = SimpleNamespace(root=tmp_path / str(index))
        worker_plane.WorkerPool._report_discovery(pool, degraded)
    assert len(worker_plane._discovery_warnings) == 128
    assert tmp_path / "0" not in worker_plane._discovery_warnings
    caplog.clear()
    worker_plane.WorkerPool._report_discovery(pool, degraded)
    assert not caplog.records
    worker_plane.WorkerPool._report_discovery(pool, {})
    assert pool.root not in worker_plane._discovery_warnings
