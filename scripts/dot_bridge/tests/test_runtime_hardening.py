# SPDX-License-Identifier: 0BSD
"""TOOL-57 runtime fixes: transcript cost and budget, turn cap, janitor, catalog, admission, statuses,
method-level 404s, catalog-driven efforts and windows, MCP hints."""

from __future__ import annotations

import json
import random
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from provider_harness import Harness
from test_worker_plane import FakeAsb, done, notif, tool_req

from dot_bridge import asb as asb_mod
from dot_bridge import catalog as catalog_mod
from dot_bridge.asb import (
    DEFAULT_TURN_TIMEOUT_S,
    AsbClient,
    AsbTurnDriver,
    _unwrap_asb_error,
    _validate_context_window,
    _validate_effort,
)
from dot_bridge.catalog import ModelCatalog, cached_models
from dot_bridge.errors import BridgeError, RpcUnavailableError, ThreadNotFoundError, ValidationError
from dot_bridge.http_server import (
    WORKER_TOOL_DEADLINE_S,
    HttpGatewayConfig,
    _status_for,
    create_http_server,
    default_pool_factory,
    safe_header_value,
)
from dot_bridge.provider_bridge import (
    TRANSCRIPT_MIN_CHARS,
    WorkerBridge,
    render_item,
    render_transcript,
    transcript_budget_chars,
)

# --- H1: render_transcript is linear and keeps its exact output ---------------------------------


def _quadratic_reference(items: list[Any], max_chars: int) -> tuple[str, int]:
    """The pre-TOOL-57 algorithm, kept verbatim as the output oracle."""
    blocks = []
    for raw in items:
        label, text = render_item(raw)
        if text.strip():
            blocks.append(f"[{label}]\n{text}")
    body = "\n\n".join(blocks)
    omitted = 0
    while len(body) > max_chars and len(blocks) > 1:
        blocks.pop(0)
        omitted += 1
        body = "\n\n".join(blocks)
    return body, omitted


def _item(n: int, size: int) -> dict[str, Any]:
    role = "user" if n % 3 else "assistant"
    return {"type": "message", "role": role, "content": [{"type": "input_text", "text": f"m{n} " + "x" * size}]}


@pytest.mark.parametrize("seed", range(6))
def test_transcript_output_matches_the_old_algorithm_exactly(seed):
    rnd = random.Random(seed)
    items = [_item(n, rnd.randint(0, 400)) for n in range(rnd.randint(0, 60))]
    items.insert(rnd.randint(0, len(items)), {"type": "message", "role": "user", "content": "   "})
    cap = rnd.choice([10, 500, 2_000, 10_000, 10**9])
    body, omitted = _quadratic_reference(items, cap)
    out = render_transcript(items, reason="history", max_chars=cap)
    assert f"\n\n{body}\n</conversation_transcript>" in out
    assert (f"The oldest {omitted} entries were omitted" in out) == bool(omitted)


def test_transcript_of_a_6_mb_history_renders_in_linear_time():
    # Regression: the old loop re-joined the whole body per dropped item (2.4 s at 5.9 MB, minutes
    # at the 64 MiB body cap) while holding the GIL. A small cap forces nearly every item to drop.
    items = [_item(n, 1500) for n in range(4000)]
    assert sum(len(i["content"][0]["text"]) for i in items) > 6_000_000
    started = time.perf_counter()
    out = render_transcript(items, reason="history", max_chars=60_000)
    elapsed = time.perf_counter() - started
    assert "The oldest" in out and len(out) < 62_000
    assert elapsed < 1.0, f"render_transcript took {elapsed:.2f}s for a 6 MB history"


# --- M11: the transcript budget follows the token window --------------------------------------


def test_transcript_budget_scales_with_the_worker_window_and_share():
    big, small = transcript_budget_chars(872_000), transcript_budget_chars(128_000)
    assert big > 1_000_000 > 600_000, "the 828k-token window allows far more than the old 600k chars"
    assert small < big
    assert transcript_budget_chars(872_000, share=0.25) * 2 == pytest.approx(big, rel=0.01)
    assert transcript_budget_chars(1) == TRANSCRIPT_MIN_CHARS
    with pytest.raises(ValidationError):
        transcript_budget_chars(872_000, share=0.99)
    with pytest.raises(ValidationError):
        WorkerBridge(lambda *a: None, transcript_window_share=0.0, janitor=False)


def test_gateway_config_carries_the_transcript_share_and_validates_timeouts(tmp_path):
    dispatcher = Mock()
    server = create_http_server(
        dispatcher,
        HttpGatewayConfig(port=0, allow_unauthenticated_loopback=True, transcript_window_share=0.3),
    )
    try:
        assert server.bridge.transcript_window_share == 0.3
    finally:
        server.server_close()
    for bad in ({"worker_tool_deadline_s": 5.0}, {"worker_turn_timeout_s": 10**9}):
        with pytest.raises(ValidationError):
            create_http_server(dispatcher, HttpGatewayConfig(port=0, allow_unauthenticated_loopback=True, **bad))


# --- H2: the turn cap counts server time only -------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _until(pred, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError("condition not reached")
        time.sleep(0.01)


def test_turn_cap_ignores_time_spent_in_client_tools():
    # Regression: a 2 h client tool (build, tests, sub-agent wait) used to hit the 60 min wall-clock cap.
    asb, clock = FakeAsb(), FakeClock()
    asb.script = lambda thread, turn, text: [tool_req(thread, turn, "r1", "exec", {"cmd": "make"})]
    asb.on_tool = lambda thread, turn, rid, out, ok: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="built"),
        done(thread, turn),
    ]
    driver = AsbTurnDriver(asb, "t", clock=clock, turn_timeout_s=60.0, tool_deadline_s=4 * 3600.0)
    driver.start("build it", model="m", effort=None)
    _until(lambda: driver.status == asb_mod.TURN_AWAITING_TOOLS)
    clock.t += 2 * 3600.0
    time.sleep(0.3)  # several pump ticks see the jump while the tool is pending
    assert driver.status == asb_mod.TURN_AWAITING_TOOLS
    assert driver.busy_s < 60.0
    driver.submit_tool_output("r1", "ok")
    _until(lambda: driver.status in asb_mod.TERMINAL_TURN_STATES)
    assert driver.status == asb_mod.TURN_COMPLETED and driver.error_code is None


def test_turn_cap_still_stops_a_turn_that_uses_too_much_server_time():
    asb, clock = FakeAsb(), FakeClock()
    asb.script = lambda thread, turn, text: []  # the model keeps running
    driver = AsbTurnDriver(asb, "t", clock=clock, turn_timeout_s=60.0, interrupt_grace_s=0.0)
    driver.start("loop", model="m", effort=None)
    clock.t += 61.0
    _until(lambda: driver.status in asb_mod.TERMINAL_TURN_STATES)
    assert driver.status == asb_mod.TURN_INTERRUPTED and driver.error_code == "turn_timeout"


def test_driver_takes_the_turn_cap_from_its_client_and_the_gateway_sets_it(monkeypatch):
    client = AsbClient(Mock(), http_client=Mock(), turn_timeout_s=123.0)
    assert AsbTurnDriver(client, "t").turn_timeout_s == 123.0
    assert AsbTurnDriver(Mock(spec=[]), "t").turn_timeout_s == DEFAULT_TURN_TIMEOUT_S
    assert DEFAULT_TURN_TIMEOUT_S >= 2 * 3600 and WORKER_TOOL_DEADLINE_S >= 2 * 3600

    seen: dict[str, Any] = {}

    def fake_pool(home, backend, asb, **kw):
        seen.update(kw, asb=asb)
        return SimpleNamespace()

    import dot_bridge.worker_plane as wp

    monkeypatch.setattr(wp, "WorkerPool", fake_pool)
    bundle = SimpleNamespace(backend=Mock(), asb=SimpleNamespace())
    build = default_pool_factory(HttpGatewayConfig(worker_turn_timeout_s=5000.0, worker_tool_deadline_s=9000.0))
    build(SimpleNamespace(codex_home=Path(".")), bundle)
    assert bundle.asb.turn_timeout_s == 5000.0 and seen["tool_deadline_s"] == 9000.0
    assert seen["source_originators"] == wp.ORBIT_ORIGINATORS


# --- admission outcomes and turn statuses -------------------------------------------------------


def _admitting(outcome: str) -> FakeAsb:
    asb = FakeAsb()
    original = asb.add_user_message

    def add(tid, text, **kw):
        res = original(tid, text, **kw)
        asb.listed_turns[tid] = [dict(id=res["turn"]["id"], clientUserMessageId=kw["client_user_message_id"])]
        return {**res, "admissionOutcome": outcome}

    asb.add_user_message = add
    return asb


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REJECTED", "admission_rejected"),
        ("ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_SOMETHING_NEW", "admission_unknown"),
    ],
)
def test_an_admission_that_does_not_start_the_turn_fails_at_once(outcome, code):
    # Regression: anything but STARTED was only noted, then the turn waited idle_timeout_s (600 s).
    asb = _admitting(outcome)
    asb.script = lambda thread, turn, text: []
    driver = AsbTurnDriver(asb, "t")
    started = time.monotonic()
    with pytest.raises(BridgeError) as err:
        driver.start("x", model="m", effort=None)
    assert err.value.code == code and time.monotonic() - started < 5.0
    assert driver.status == asb_mod.TURN_FAILED
    assert _status_for(err.value) == 503
    if code == "admission_unknown":
        assert asb.interrupts, "a turn the server may have started is interrupted, not left running"


def test_a_queued_admission_proceeds_and_is_reported():
    asb = _admitting("ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_QUEUED")
    driver = AsbTurnDriver(asb, "t")
    driver.start("x", model="m", effort=None)
    assert driver.wait(5) == asb_mod.TURN_COMPLETED
    assert driver.signals["admission_class"] == "queued"


def test_turn_completed_without_status_is_recovered_through_list_turns():
    asb = FakeAsb()
    asb.script = lambda thread, turn, text: [notif("turnCompleted", threadId=thread, turn={"id": turn})]
    asb.listed_turns["t"] = [{"id": "turn-1", "status": "TURN_STATUS_COMPLETED"}]
    driver = AsbTurnDriver(asb, "t")
    driver.start("x", model="m", effort=None)
    assert driver.wait(5) == asb_mod.TURN_COMPLETED
    assert driver.signals["turn_status_unknown"] == "<missing>" and driver.signals["recovered"] is True


def test_turn_completed_without_status_and_no_confirmation_is_a_failure():
    # Regression: a status-less turnCompleted counted as completed.
    asb = FakeAsb()
    asb.script = lambda thread, turn, text: [notif("turnCompleted", threadId=thread, turn={"id": turn})]
    driver = AsbTurnDriver(asb, "t")
    driver.start("x", model="m", effort=None)
    assert driver.wait(5) == asb_mod.TURN_FAILED and driver.error_code == "unknown_turn_status"


def test_legacy_run_turn_does_not_count_a_status_less_completion_as_success():
    def attach(thread_id, *, on_connected, cancel_event, **kwargs):
        on_connected()
        yield {"type": "turnCompleted", "threadId": thread_id, "turnId": "turn-1"}

    def client(listed: list[dict[str, Any]]) -> AsbClient:
        c = object.__new__(AsbClient)
        c.prewarm = Mock(return_value={"threadId": "w"})
        c.attach = attach
        c.add_user_message = Mock(return_value={"turnId": "turn-1"})
        c.interrupt_turn = Mock()
        c.archive_thread = Mock()
        c.list_items = Mock(return_value={"items": []})
        c.list_turns = Mock(return_value={"data": {"values": listed}})
        return c

    ok = client([{"id": "turn-1", "status": "TURN_STATUS_COMPLETED"}]).run_turn("x", ephemeral=True, timeout=10)
    assert ok.status == "completed"
    with pytest.raises(BridgeError):
        client([]).run_turn("x", ephemeral=True, timeout=10)


# --- method-level 404 versus a missing thread --------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        # Measured live: the ASB answers a missing method with HTTP 400 / gRPC 3 and this text.
        (400, {"code": 3, "message": "unknown or unsupported HTTP gRPC method"}, RpcUnavailableError),
        (404, "", RpcUnavailableError),
        (404, "<html>Not Found</html>", RpcUnavailableError),
        (404, {"code": 12, "message": "method not implemented"}, RpcUnavailableError),
        (400, {"message": "unsupported app-server method: thread/settings"}, RpcUnavailableError),
        (404, {"code": "not_found", "message": "thread not found"}, ThreadNotFoundError),
        (404, {"code": 5, "message": "no such row"}, ThreadNotFoundError),
        (200, {"error": {"message": "session x is archived"}}, ThreadNotFoundError),
    ],
)
def test_a_missing_method_is_not_reported_as_a_missing_thread(status, body, expected):
    method = "/oaiproto.codex_app_server_backend.ThreadService/ForkThreadV9"
    err = _unwrap_asb_error(method, status, body if isinstance(body, str) else json.dumps(body))
    assert type(err) is expected
    if expected is RpcUnavailableError:
        assert err.code == "rpc_unavailable" and "ForkThreadV9" in str(err) and err.method == method


# --- catalog-driven efforts and windows ---------------------------------------------------------


@pytest.fixture
def fresh_limits(monkeypatch):
    monkeypatch.setattr(asb_mod, "_catalog_efforts", set())
    monkeypatch.setattr(asb_mod, "_catalog_max_window", 0)


def test_an_effort_the_catalog_offers_is_accepted_even_if_unknown_to_the_bridge(fresh_limits, tmp_path):
    rows = [{"slug": "m", "max_context_window": 1_200_000, "supported_reasoning_levels": [{"effort": "turbo"}]}]
    # Regression: the closed VALID_EFFORTS set refused it before the catalog was consulted.
    with pytest.raises(ValidationError):
        _validate_effort("turbo")
    backend = Mock()
    backend.get_wham_models.return_value = {"models": rows}
    ModelCatalog(background=False).rows(backend, tmp_path, "1.0.0")
    assert ModelCatalog.validate(rows, "m", "turbo")["slug"] == "m"
    assert _validate_effort("turbo") == "turbo"
    assert _validate_context_window(1_100_000) == 1_100_000
    with pytest.raises(ValidationError) as err:
        ModelCatalog.validate(rows, "m", "high")
    assert err.value.code == "unsupported_effort"
    with pytest.raises(ValidationError):
        _validate_effort("trubo")


def test_without_a_catalog_the_fallback_constants_decide(fresh_limits):
    assert ModelCatalog.validate([], "anything", "xhigh") is None
    with pytest.raises(ValidationError):
        ModelCatalog.validate([], "anything", "warp")
    with pytest.raises(ValidationError):
        _validate_context_window(asb_mod.MAX_MODEL_CONTEXT_WINDOW + 1)


# --- M5: catalog single flight and the cached-file parse --------------------------------------


def test_concurrent_catalog_misses_share_one_fetch(tmp_path):
    gate, calls = threading.Event(), []

    def slow(client_version=None):
        calls.append(client_version)
        gate.wait(5)
        return {"models": [{"slug": "m"}]}

    backend = SimpleNamespace(get_wham_models=slow)
    catalog = ModelCatalog(background=False)
    results: list[Any] = []
    threads = [
        threading.Thread(target=lambda: results.append(catalog.rows(backend, tmp_path, "1.0.0"))) for _ in range(8)
    ]
    for t in threads:
        t.start()
    _until(lambda: len(calls) == 1)
    time.sleep(0.1)
    gate.set()
    for t in threads:
        t.join(5)
    assert len(calls) == 1 and len(results) == 8
    assert all(rows == [{"slug": "m"}] and source == "live" for rows, source in results)


def test_expired_rows_are_served_stale_while_one_background_refresh_runs(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    clock = FakeClock()
    fetching, release = threading.Event(), threading.Event()
    calls = []

    def fetch(client_version=None):
        calls.append(1)
        if len(calls) > 1:
            fetching.set()
            release.wait()
        return {"models": [{"slug": f"m{len(calls)}"}]}

    backend = SimpleNamespace(get_wham_models=fetch)
    catalog = ModelCatalog(clock=clock)
    assert catalog.rows(backend, tmp_path, None) == ([{"slug": "m1"}], "live")
    clock.t += catalog.ttl_s + 1
    with ThreadPoolExecutor(max_workers=1) as reader:
        first = reader.submit(catalog.rows, backend, tmp_path, None)
        try:
            assert fetching.wait(30), "Background refresh never started"
            assert first.result(timeout=30) == ([{"slug": "m1"}], "live_stale")
            second = reader.submit(catalog.rows, backend, tmp_path, None)
            assert second.result(timeout=30) == ([{"slug": "m1"}], "live_stale")
        finally:
            release.set()
    assert catalog.rows(backend, tmp_path, None, fresh=True) == ([{"slug": "m2"}], "live")
    assert len(calls) == 2


def test_models_cache_is_parsed_once_per_file_version(tmp_path, monkeypatch):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps({"models": [{"slug": "a"}]}), encoding="utf-8")
    parses: list[int] = []
    real = catalog_mod.json.loads
    monkeypatch.setattr(catalog_mod.json, "loads", lambda text: parses.append(1) or real(text))
    for _ in range(5):
        assert cached_models(tmp_path) == [{"slug": "a"}]
    assert len(parses) == 1
    time.sleep(0.01)
    path.write_text(json.dumps({"models": [{"slug": "a"}, {"slug": "b"}]}), encoding="utf-8")
    assert [r["slug"] for r in cached_models(tmp_path)] == ["a", "b"]
    assert len(parses) == 2


# --- M4: idle bindings are released by the janitor, never on a request --------------------------


def _idle_bridge(home: Path, n: int) -> tuple[WorkerBridge, Any]:
    pool = Mock()
    bridge = WorkerBridge(lambda pctx, bundle: pool, clock=lambda: 10**9, janitor=False)
    st = bridge.state(SimpleNamespace(codex_home=home), None)
    for i in range(n):
        b = st.store.create(f"k{i}", "prefix", "scope")
        b.updated_at = 0.0
    return bridge, pool


def test_janitor_pass_is_bounded(tmp_path):
    bridge, pool = _idle_bridge(tmp_path, 20)
    assert bridge.sweep_all(max_releases=3) == 3
    assert pool.release.call_count == 3
    assert bridge.sweep_all(max_releases=50) == 17
    assert bridge.sweep_all() == 0


def test_janitor_thread_runs_and_stops_on_close(monkeypatch, tmp_path):
    import dot_bridge.provider_bridge as pb

    monkeypatch.setattr(pb, "SWEEP_INTERVAL_S", 0.05)
    pool = Mock()
    bridge = WorkerBridge(lambda pctx, bundle: pool, clock=lambda: 10**9)
    st = bridge.state(SimpleNamespace(codex_home=tmp_path), None)
    st.store.create("k", "prefix", "scope").updated_at = 0.0
    _until(lambda: pool.release.call_count == 1)
    bridge.close()
    assert bridge._janitor is None


def test_a_request_never_releases_idle_workers(tmp_path):
    # Regression: the sweep (one ArchiveThread RPC per idle binding) ran inside open() on a client request.
    h = Harness(tmp_path)
    try:
        bridge = h.server.bridge
        bridge._janitor_enabled = False  # this test drives the janitor pass itself
        st = bridge.state(h.dispatcher.profile_ctx, h.bundle)
        for i in range(5):
            st.store.create(f"idle-{i}", "prefix", "scope").updated_at = 0.0
        released: list[str] = []
        real_release = st.pool.release
        st.pool.release = lambda key, **kw: released.append(key) or real_release(key, **kw)
        r = h.post("/v1/chat/completions", {"model": "gpt-6.2-sol", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200
        assert released == []
        assert bridge.sweep_all() == 5 and len(released) == 5
    finally:
        h.stop()


# --- M6: MCP tool hints -------------------------------------------------------------------------


def test_mcp_hints_mark_env_exec_and_env_write_destructive(tmp_path):
    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import ProfileContext

    pctx = ProfileContext(
        name="default",
        codex_home=tmp_path,
        source="test",
        email=None,
        locked_codex_home=tmp_path,
        allow_cross_profile=False,
    )
    dispatcher = McpDispatcher(pctx, tool_set="full", client_factory=lambda ctx: Mock())
    try:
        tools = {t["name"]: t["annotations"] for t in dispatcher._handle_tools_list()["tools"]}
    finally:
        dispatcher.close()
    assert tools["env_exec"]["destructiveHint"] is True and tools["env_write"]["destructiveHint"] is True
    assert tools["env_read"]["readOnlyHint"] is True and tools["env_status"]["readOnlyHint"] is True
    assert tools["dot_runtime_action"]["destructiveHint"] is True
    # include_history / include_breakdown reach the backend, so analytics is open-world.
    assert tools["dot_analytics"]["openWorldHint"] is True
    for name, hints in tools.items():
        assert not (hints["readOnlyHint"] and hints["destructiveHint"]), name


# --- low items -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "out"),
    [
        ("xhigh", "xhigh"),
        ("high\n", "invalid"),
        ("828400", "828400"),
        ("forked_dot_thread", "forked_dot_thread"),
        ("high\r\nX-Evil: 1", "invalid"),
    ],
)
def test_server_controlled_header_values_cannot_inject_headers(value, out):
    assert safe_header_value(value) == out


def test_a_non_loopback_bind_is_warned_about(caplog):
    import logging

    from dot_bridge.http_server import parse_token_specs

    with caplog.at_level(logging.WARNING, logger="dot_bridge.http_server"):
        server = create_http_server(
            Mock(), HttpGatewayConfig(host="127.0.0.2", port=0, principals=parse_token_specs(["t" * 24]))
        )
        server.server_close()
    assert any("unencrypted" in r.message for r in caplog.records)
