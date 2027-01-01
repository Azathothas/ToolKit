# SPDX-License-Identifier: 0BSD
"""MCP worker defaults and live, request-scoped notifications."""

import json
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from provider_harness import ANSWER_S
from test_fix_f import finish_batch, server, tool, wait_ready
from test_qa_blind_fixes import answer_script, make_bundle, write_catalog
from test_worker_plane import ROOT, SRC_A, FakeAsb, FakeBackend, done, notif

from dot_bridge import asb as asb_mod
from dot_bridge.analytics import ModelCapabilityResolver
from dot_bridge.errors import BridgeError
from dot_bridge.mcp_stdio import McpDispatcher, run_stdio_server
from dot_bridge.profiles import resolve_profile
from dot_bridge.worker_plane import WorkerPool


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    for key in ("FORK_SEED", "CONTEXT_WINDOW", "DEFAULT_EFFORT"):
        monkeypatch.delenv("DOT_BRIDGE_" + key, raising=False)
    monkeypatch.setattr(asb_mod, "_catalog_max_window", 0)


def test_auto_seed_single_flight_and_parentless_source_reuse(tmp_path):
    backend, asb = FakeBackend([]), FakeAsb()
    backend.send_message = Mock()

    def run(prompt, *, thread_id, **kwargs):
        asb.turns[thread_id] = 1
        return Mock(status="completed")

    asb.run_turn = Mock(side_effect=run)
    pools = [WorkerPool(tmp_path, backend, asb, spares=0) for _ in range(3)]
    try:
        with ThreadPoolExecutor(2) as executor:
            first, second = executor.map(lambda p: p._sources_or_fail("m"), pools[:2])
        assert first == second == pools[2].discover_sources(refresh=True)
        assert first[0].first_turn_id and first[0].turn_count == 1
        assert pools[2].strategy_status()["fork_seed"]["last"]["reasons"] == ["auto", "prewarm"]
        assert len(asb.forks) == 1 and asb.forks[0]["prewarm"]["service_name"] == "orbit_cca_desktop"
        asb.run_turn.assert_called_once()
        backend.send_message.assert_not_called()
    finally:
        for pool in pools:
            pool.close()


@pytest.mark.parametrize("policy", ["room", "auto"])
def test_room_is_used_only_when_selected_or_prewarm_fails(tmp_path, policy):
    backend, asb = FakeBackend([]), FakeAsb()
    asb.prewarm = Mock(side_effect=BridgeError("unavailable", code="rpc_unavailable"))

    def room(*args, **kwargs):
        backend.threads.append({"thread_id": SRC_A, "parent_thread_id": ROOT})
        return {"message_id": "sent"}

    backend.send_message = Mock(side_effect=room)
    pool = WorkerPool(tmp_path, backend, asb, spares=0, fork_seed=policy)
    try:
        assert pool._sources_or_fail("m")[0].thread_id == SRC_A
        assert asb.prewarm.call_count == int(policy == "auto")
        assert pool.strategy_status()["fork_seed"]["last"]["reasons"][-1] == "room"
        backend.send_message.assert_called_once()
    finally:
        pool.close()


def test_live_model_maxima_beat_cache_and_follow_each_assignment(tmp_path):
    asb = FakeAsb()
    answer_script(asb)
    bundle = make_bundle(asb)
    write_catalog(tmp_path / "home", [{"slug": "gpt-6.2-astra", "context_window": 272000}])
    rows = [
        {"slug": "gpt-6.2-astra", "context_window": 272000, "max_context_window": 1200000},
        {"slug": "small", "context_window": 64000, "max_context_window": 128000},
    ]
    bundle.backend.get_wham_models = Mock(return_value={"models": rows})
    d = server(tmp_path, bundle)
    try:
        assignments = [{"name": "large", "prompt": "a"}, {"name": "tiny", "model": "small", "prompt": "b"}]
        result = tool(d, "spawn", name="test", assignments=assignments)["structuredContent"]
        assert "context_window" not in result
        assert result["helper_settings"]["large"]["context_window"] == 1200000
        assert result["helper_settings"]["tiny"]["context_window"] == 128000
        # The first ready helper can finish before the second one has started.
        finish_batch(d, "test")
        assert wait_ready(d, ["test"])[0]["status"] == "completed"
        for calls in (asb.forks, asb.added):
            assert sorted(
                (c["config"]["model_context_window"], c["config"]["model_auto_compact_token_limit"]) for c in calls
            ) == [(128000, 96000), (1200000, 900000)]
        cap = tool(d, "capabilities")["structuredContent"]
        assert cap["limits"]["context_window"]["max"] == 1200000
        assert cap["models"][1]["max_context_window"] == 128000
        invalid = tool(d, "spawn", name="too-big", model="small", prompt="x", context_window=129000)
        assert invalid["isError"] and invalid["structuredContent"]["code"] == "context_window_too_large"
        bundle.backend.get_wham_models.assert_called_once()
    finally:
        d.close()


def test_a_smaller_catalog_on_another_profile_does_not_block_the_fallback(tmp_path):
    asb_mod.register_catalog_limits((), 128000)
    asb = FakeAsb()
    answer_script(asb)
    d = server(tmp_path, make_bundle(asb))
    try:
        assert not tool(d, "spawn", name="solo", prompt="go")["isError"]
        assert wait_ready(d, ["solo"])[0]["status"] == "completed"
        assert asb.forks[0]["config"]["model_context_window"] == 872000
    finally:
        d.close()


def test_a_larger_catalog_on_another_profile_does_not_raise_the_fallback(tmp_path, monkeypatch):
    from dot_bridge.dots_workers import validate_dots
    from dot_bridge.errors import ValidationError

    monkeypatch.setattr(asb_mod, "_catalog_max_window", 1_600_000)
    with pytest.raises(ValidationError, match="56000 to 872000") as exc:
        validate_dots({"context_window": 872001}, home=tmp_path, catalog=lambda: [])
    assert exc.value.code == "context_window_too_large"
    assert validate_dots({"context_window": 872000}, home=tmp_path, catalog=lambda: [])[2] == 872000
    assert validate_dots({"context_window": 1_600_000})[2] == 1_600_000


def test_explicit_large_window_on_cold_start_and_standard_opt_out(tmp_path):
    asb = FakeAsb()
    answer_script(asb)
    bundle = make_bundle(asb)
    bundle.backend.get_wham_models = Mock(
        return_value={"models": [{"slug": "gpt-6.2-astra", "max_context_window": 1600000, "context_window": 272000}]}
    )
    d = server(tmp_path, bundle)
    try:
        for name, window in (("wide", 1400000), ("standard", "default")):
            assert not tool(d, "spawn", name=name, prompt="go", context_window=window)["isError"]
            assert wait_ready(d, [name])[0]["status"] == "completed"
        assert asb.forks[0]["config"]["model_context_window"] == 1400000
        assert asb.forks[1]["config"] is None
    finally:
        d.close()


def test_analytics_registers_larger_windows_without_clamping(monkeypatch):
    backend = Mock()
    backend.get_wham_models.return_value = {"models": [{"slug": "wide", "max_context_window": 1600000}]}
    resolver = ModelCapabilityResolver(backend, None)
    assert resolver.resolve(model="wide")[2] == 1600000
    assert asb_mod._validate_context_window(1600000) == 1600000
    monkeypatch.setenv("DOT_BRIDGE_CONTEXT_WINDOW", "1350000")
    assert resolver.resolve(model="wide")[2] == 1350000


class Output:
    def __init__(self):
        self.received = queue.Queue()

    def write(self, line):
        self.received.put((time.monotonic(), json.loads(line)))

    def flush(self):
        pass


@pytest.mark.parametrize("token", [0, "wait-token", None])
def test_stdio_live_progress_uses_wait_token_and_throttles_bursts(tmp_path, token):
    asb = FakeAsb()
    started = threading.Event()

    def script(thread, turn, text):
        started.set()
        return []

    asb.script = script
    bundle = make_bundle(asb)
    dispatcher = McpDispatcher(
        resolve_profile(codex_home=tmp_path), client_factory=lambda ctx: bundle, tool_set="workers", max_wait_seconds=30
    )
    output = Output()
    updates = []

    def request(number, method, **params):
        return json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n"

    def receive():
        stamp, message = output.received.get(timeout=ANSWER_S)
        if message.get("method") == "notifications/progress":
            updates.append((stamp, message["params"]))
        return message

    def stdin():
        yield request(1, "initialize", capabilities={})
        assert receive()["id"] == 1
        yield request(2, "tools/call", name="worker_spawn", arguments={"name": "solo", "prompt": "test"})
        assert receive()["id"] == 2 and started.wait(ANSWER_S)
        turn = asb.added[0]
        thread, tid = turn["thread"], turn["turn"]
        feed = asb.feed(thread)
        meta = {} if token is None else {"progressToken": token}
        yield request(3, "tools/call", name="worker_wait", arguments={"names": ["solo"], "timeout": 30}, _meta=meta)
        try:
            if token is not None:
                assert receive()["method"] == "notifications/progress"
            for piece in ("Checking ", "the tests"):
                feed.put(notif("itemReasoningSummaryTextDelta", threadId=thread, turnId=tid, delta=piece))
            command = {"command": "pytest --private-argument", "aggregatedOutput": "3 passed"}
            feed.put(notif("itemCompleted", threadId=thread, turnId=tid, item={"commandExecution": command}))
            feed.put(notif("itemAgentMessageDelta", threadId=thread, turnId=tid, delta="Preview of answer"))
            if token is not None:
                assert receive()["method"] == "notifications/progress"
        finally:
            feed.put(done(thread, tid))
        reply = receive()
        assert reply["id"] == 3 and reply["result"]["structuredContent"]["ready"][0]["text"] == "Preview of answer"

    assert run_stdio_server(dispatcher, stdin=stdin(), stdout=output) == 0
    if token is None:
        assert not updates
        return
    assert len(updates) == 2 and updates[1][0] - updates[0][0] >= 0.9
    first, second = (params for _, params in updates)
    assert first["progressToken"] == second["progressToken"] == token
    assert first["progress"] < second["progress"]
    assert "waiting for Dot workers" in first["message"]
    preview = second["message"]
    assert "Checking the tests" in preview and "pytest" in preview and "3 passed" in preview
    assert "Preview of answer" in preview and "private-argument" not in preview and len(preview) <= 256
