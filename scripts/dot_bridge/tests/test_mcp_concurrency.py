# SPDX-License-Identifier: 0BSD
"""Exercise simultaneous tool calls through both real MCP entry points."""

import json
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import TOKEN, sse_events

from dot_bridge import mcp_stdio
from dot_bridge.agent_spec import worker_tool
from dot_bridge.analytics import AnalyticsLedger, ModelCapabilityResolver, QuotaInspector
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.mcp_stdio import McpDispatcher, run_stdio_server
from dot_bridge.profiles import resolve_profile


def tool(number, action, **args):
    return {"id": number, "method": "tools/call", "params": {"name": worker_tool(action), "arguments": args}}


class Pipe:
    def __init__(self):
        self.lines = Queue()
        self.replies = {}
        self.writing = threading.Lock()

    def submit(self, message):
        reply = Future()
        if "id" in message:
            self.replies[message["id"]] = reply
        self.lines.put(json.dumps(message) + "\n")
        return reply

    def write(self, line):
        assert self.writing.acquire(blocking=False), "overlapping writes"
        try:
            time.sleep(0.001)
            assert line.endswith("\n") and line.count("\n") == 1
            message = json.loads(line)
            self.replies.pop(message["id"]).set_result(message)
        finally:
            self.writing.release()

    def flush(self):
        pass


@pytest.fixture(params=["stdio", "http"])
def transport(request, tmp_path):
    bundle = Mock()
    bundle.sessions.model_resolver.resolve.return_value = ("gpt-6.3-astra", "medium", 872000)
    bundle.sessions.model_resolver.get_catalog.return_value = []
    dispatcher = McpDispatcher(
        resolve_profile(codex_home=tmp_path),
        tool_set="workers",
        client_factory=lambda _: bundle,
        allow_codex_credits=True,
    )
    if request.param == "stdio":
        pipe = Pipe()
        with ThreadPoolExecutor(1) as executor:
            server = executor.submit(run_stdio_server, dispatcher, stdin=iter(pipe.lines.get, None), stdout=pipe)
            try:
                pipe.submit({"method": "initialize", "id": 0}).result(4)
                yield pipe.submit, dispatcher.team, bundle
            finally:
                pipe.lines.put(None)
                assert server.result(10) == 0
        return

    with http_client(dispatcher, limit=12) as client, ThreadPoolExecutor(12) as executor:
        client.headers.update(initialize(client))

        def post(message):
            response = client.post("/mcp", json=message)
            response.raise_for_status()
            return response.json() if response.content else None

        post(tool(0, "list"))
        yield lambda msg: executor.submit(post, msg), next(iter(dispatcher._http_teams.values())), bundle


def initialize(client):
    reply = client.post("/mcp", json={"method": "initialize", "id": 0})
    return {"Mcp-Session-Id": reply.headers["Mcp-Session-Id"]}


@contextmanager
def http_client(dispatcher, limit, *, rate=600):
    config = HttpGatewayConfig(
        port=0, principals=parse_token_specs([TOKEN]), max_concurrent=limit, rate_limit_per_min=rate
    )
    server = create_http_server(dispatcher, config)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,))
    thread.start()
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{server.server_port}",
            trust_env=False,
            timeout=12,
            headers={"Authorization": "Bearer " + TOKEN},
        ) as client:
            client.gateway = server
            yield client
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        dispatcher.close()


def active(team, name, *, orphan=False):
    team.root.mkdir(parents=True, exist_ok=True)
    transport, principal = team._custody()
    row = dict(
        v=1,
        owner_transport=transport,
        owner_principal=principal,
        name=name,
        id=name,
        owner="0" * 32 if orphan else team.session,
        created_at="now",
        status="running",
        phase="working",
        workspace="off",
        turn=1,
        turns=[],
        helpers=[name],
        requests=[],
        inflight={"1": [name]},
        thread_id="thread",
        remote_turn="turn",
    )
    with team.lock:
        team._save(row)


def test_wait_during_slow_backend(transport):
    submit, team, bundle = transport
    active(team, "busy")
    active(team, "lost", orphan=True)
    started = threading.Event()

    def recover(*args, images, propagate_error, verify_history):
        assert images is not None and propagate_error and verify_history
        started.set()
        time.sleep(1.5)
        return None

    bundle.asb._try_recover_completed_turn.side_effect = recover
    slow = submit(tool(1, "adopt", name="lost"))
    assert started.wait(3)
    timeout = 0.2
    start = time.monotonic()
    result = submit(tool(2, "wait", names=["busy"], timeout=timeout)).result(4)
    elapsed = time.monotonic() - start
    print(f"wait overrun {elapsed - timeout:.3f}s")
    assert result["result"]["structuredContent"]["pending"][0]["name"] == "busy"
    assert timeout <= elapsed < timeout + 1
    assert not slow.done()
    assert not slow.result(4)["result"]["isError"]


def test_concurrent_spawns_reserve_exactly_eight_slots(transport):
    submit, team, bundle = transport
    gate = threading.Barrier(12, timeout=8)
    finish = threading.Event()

    def run(*args, **kwargs):
        assert finish.wait(12)
        return SimpleNamespace(status="completed", text="ok", usage={})

    bundle.asb.run_turn.side_effect = run
    bundle.quota.preflight.side_effect = lambda **kwargs: gate.wait()
    try:
        calls = [submit(tool(i, "spawn", name=f"job{i}", prompt="work", backend="codex")) for i in range(12)]
        results = [call.result(12)["result"] for call in calls]
        assert sum(not r["isError"] for r in results) == 8
        assert [r["structuredContent"]["code"] for r in results if r["isError"]] == ["busy"] * 4
        with team.lock:
            assert team._committed_workers() == len(team.jobs) == 8
    finally:
        finish.set()


def test_wait_during_result_write(transport, monkeypatch):
    submit, team, _ = transport
    active(team, "busy")
    with team.lock:
        row = team._load(team._path("busy"))
        row["turns"] = [{"turn": 1, "status": "completed", "text": "previous", "error": None}]
        row.update(turn=2, inflight={"2": ["busy"]})
        team._save(row)
    entered, release = threading.Event(), threading.Event()

    def save(*args):
        entered.set()
        assert release.wait(4)
        return {"written": []}

    monkeypatch.setattr(team, "_save_result", save)
    saving = submit(tool(1, "result", name="busy", turn=1, save_to="out.txt"))
    try:
        assert entered.wait(2)
        poll = submit(tool(2, "wait", names=["busy"], timeout_s=0.1, all=True))
        assert poll.result(1)["result"]["structuredContent"]["pending"][0]["turn"] == 2
    finally:
        release.set()
    assert not saving.result(3)["result"]["isError"]


def test_same_worker_order_does_not_block_another(transport):
    submit, team, bundle = transport
    active(team, "alpha")
    active(team, "beta")
    entered, release = threading.Event(), threading.Event()

    def preflight(**kwargs):
        entered.set()
        assert release.wait(5)
        return {}

    bundle.quota.preflight.side_effect = preflight
    followup = submit(tool(1, "send", name="alpha", message="continue"))
    try:
        assert entered.wait(3)
        close = submit(tool(2, "close", name="alpha"))
        other = submit(tool(3, "close", name="beta"))
        assert other.result(2)["result"]["structuredContent"]["status"] == "stopping"
        assert not close.done()
    finally:
        release.set()
    assert followup.result(3)["result"]["structuredContent"]["status"] == "queued"
    assert close.result(3)["result"]["structuredContent"]["status"] == "stopping"
    assert not team.pending


def cancel(number):
    return {"method": "notifications/cancelled", "params": {"requestId": number}}


def test_http_cancel_scoped_at_capacity(tmp_path, monkeypatch):
    dispatcher = McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="workers")
    entered = threading.Barrier(3, timeout=4)

    def observe(self, action, args, ctx):
        entered.wait()
        if ctx.cancel_event.wait(4):
            raise mcp_stdio.CancelledError
        return {"ready": []}

    monkeypatch.setattr(mcp_stdio.AgentTeam, "_observe", observe)
    with http_client(dispatcher, limit=2) as client, ThreadPoolExecutor(2) as executor:
        first, second = initialize(client), initialize(client)
        request = tool(1, "wait", timeout_s=4)
        request["params"]["_meta"] = {"progressToken": 0}
        second["Accept"] = "text/event-stream"
        a, b = [executor.submit(client.post, "/mcp", headers=h, json=request) for h in (first, second)]
        entered.wait()
        assert client.post("/mcp", headers=first, json=tool(2, "list")).status_code == 503
        assert client.post("/mcp", headers=second, json=cancel(1)).status_code == 202
        assert sse_events(b.result(2).text)[-1]["error"]["code"] == -32800
        assert not a.done()
        assert client.post("/mcp", headers=first, json=cancel(1)).status_code == 202
        assert a.result(2).json()["error"]["code"] == -32800


class LateSlot:
    """The control slot. Its first holder gives it back only after another request has found it taken."""

    def __init__(self, slot):
        self.slot, self.found_taken = slot, threading.Event()

    def acquire(self, blocking=True, timeout=None):
        if self.slot.acquire(False):
            return True
        self.found_taken.set()
        return blocking and self.slot.acquire(timeout=timeout)

    def release(self):
        self.found_taken.wait(4)
        self.slot.release()


def test_http_cancel_waits_for_a_refused_request(tmp_path, monkeypatch):
    dispatcher = McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="workers")
    entered = threading.Event()

    def observe(self, action, args, ctx):
        entered.set()
        if ctx.cancel_event.wait(8):
            raise mcp_stdio.CancelledError
        return {"ready": []}

    monkeypatch.setattr(mcp_stdio.AgentTeam, "_observe", observe)
    with http_client(dispatcher, limit=1) as client, ThreadPoolExecutor(1) as executor:
        session = initialize(client)
        state = client.gateway.state
        state.cancel_slot = slot = LateSlot(state.cancel_slot)
        waiting = executor.submit(client.post, "/mcp", headers=session, json=tool(1, "wait", timeout_s=8))
        assert entered.wait(4)
        # The refused request still holds the slot when its client has the answer.
        assert client.post("/mcp", headers=session, json=tool(2, "list")).status_code == 503
        assert client.post("/mcp", headers=session, json=cancel(1)).status_code == 202
        assert slot.found_taken.is_set()
        assert waiting.result(4).json()["error"]["code"] == -32800


def test_cancel_wait_and_reuse_id(transport, monkeypatch):
    submit, team, _ = transport
    active(team, "busy")
    observing = threading.Event()
    observe = team._observe

    def started(*args):
        observing.set()
        return observe(*args)

    monkeypatch.setattr(team, "_observe", started)
    waiting = submit(tool(1, "wait", timeout_s=5))
    assert observing.wait(2)
    submit(cancel(1))
    assert waiting.result(2)["error"]["code"] == -32800
    result = submit(tool(1, "wait", timeout_s=0)).result(2)
    assert result["result"]["structuredContent"]["pending"][0]["name"] == "busy"
    capped = submit(tool(2, "wait", timeout_s=100, names=["unknown"])).result(2)
    assert capped["result"]["structuredContent"]["code"] == "validation_error"


def test_stdio_atomic_lines_and_backpressure(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_stdio, "STDIO_WORKERS", 4)
    dispatcher = McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="workers")
    pipe = Pipe()
    started = threading.Barrier(5, timeout=3)
    finish = threading.Event()

    def slow(action, args, ctx):
        if action == "wait":
            return {"ready": []}
        if int(ctx.request_id) < 4:
            started.wait()
            assert finish.wait(4)
        return {"text": ("\u03b1\n\u03b2" * 20000) + ctx.request_id}

    monkeypatch.setattr(dispatcher.team, "call", slow)
    with ThreadPoolExecutor(1) as executor:
        server = executor.submit(run_stdio_server, dispatcher, stdin=iter(pipe.lines.get, None), stdout=pipe)
        try:
            calls = [pipe.submit(tool(i, "list")) for i in range(8)]
            started.wait()
            pipe.submit(cancel(7))
            assert pipe.submit(tool(8, "list")).result(2)["error"]["code"] == -32000
            assert pipe.submit(tool(9, "wait", timeout_s=0)).result(2)["result"]["structuredContent"]["ready"] == []
            finish.set()
            for i, call in enumerate(calls[:-1]):
                reply = call.result(3)
                assert reply["id"] == i
                assert reply["result"]["structuredContent"]["text"] == ("\u03b1\n\u03b2" * 20000) + str(i)
            assert calls[-1].result(2)["error"]["code"] == -32800
        finally:
            finish.set()
            pipe.lines.put(None)
            assert server.result(6) == 0
    assert not dispatcher._inflight


def test_cold_quota_and_model_caches_coalesce(tmp_path):
    backend = Mock()
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.side_effect = lambda: time.sleep(0.05) or {"rate_limit": {"allowed": True}}
    backend.get_wham_models.side_effect = lambda: time.sleep(0.05) or {"models": []}
    quota = QuotaInspector(backend, None, AnalyticsLedger(tmp_path))
    models = ModelCapabilityResolver(backend, None)
    with ThreadPoolExecutor(8) as executor:
        probes = [executor.submit(quota.preflight) for _ in range(8)]
        catalogs = [executor.submit(models.get_catalog) for _ in range(8)]
        assert all(probe.result()["allowed"] for probe in probes)
        assert all(catalog.result() == [] for catalog in catalogs)
    backend.get_usage.assert_called_once()
    backend.get_wham_models.assert_called_once()
