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
