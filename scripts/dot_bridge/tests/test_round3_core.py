# SPDX-License-Identifier: 0BSD
"""Round 3 worker regressions. Fake ASB, isolated profiles and loopback HTTP only."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from provider_harness import ANSWER_S
from test_dots_workers import _UnavailablePool
from test_fix_f import server, tool, wait_ready
from test_mcp_remote import call, initialize, rpc
from test_mcp_remote import remote as remote
from test_qa_blind_fixes import make_bundle
from test_round2_core import PAIR, acquire
from test_worker_plane import SRC_A, FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge import agent_spec, cloud_worker_env, mcp_stdio, worker_plane
from dot_bridge.cloud_env import EnvironmentSpec, connection_status, is_stopped
from dot_bridge.errors import AsbRpcError, BridgeError, CloudEnvOfflineError
from dot_bridge.input_files import InputFileError, read_inputs
from dot_bridge.worker_plane import WorkerUnavailable


@pytest.fixture
def dispatcher(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    bundle = make_bundle(FakeAsb())
    d = server(tmp_path, bundle, allow_codex=False, result_root=tmp_path)
    try:
        yield d, bundle
    finally:
        d.close()


def test_one_source_serializes_forks_across_pools(tmp_path):
    asb = FakeAsb()
    pools = [make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca",)) for _ in range(2)]
    original = asb.fork_thread
    entered = threading.Event()
    overlap = threading.Event()

    def fork(tid, **kwargs):
        assert tid == SRC_A
        if entered.is_set():
            overlap.set()
        else:
            entered.set()
            assert not overlap.wait(0.3)
        return original(tid, **kwargs)

    asb.fork_thread = fork
    try:
        for pool in pools:
            pool.discover_sources()
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(acquire, pools[0])
            assert entered.wait(2)
            second = executor.submit(
                pools[1].acquire,
                "other",
                model="m",
                effort=None,
                context_window=None,
                tools=[],
                developer_instructions=None,
            )
            assert first.result().thread_id != second.result().thread_id
            assert len(asb.forks) == 2
    finally:
        for pool in pools:
            pool.close()


@pytest.mark.parametrize("count", [2, 6])
def test_fork_conflicts_back_off_without_room_downgrade(tmp_path, monkeypatch, count):
    asb = FakeAsb()
    asb.fork_errors[SRC_A] = [AsbRpcError("busy", status_code=409)] * count
    pool = make_pool(tmp_path, FakeBackend(), asb, source_originators=("orbit_cca",))
    delays = []
    monkeypatch.setattr(worker_plane.time, "sleep", delays.append)
    monkeypatch.setattr("dot_bridge.upstream.random.uniform", lambda *_: 1.0)
    try:
        if count == 2:
            assert acquire(pool).strategy == "fork"
        else:
            with pytest.raises(BridgeError) as caught:
                acquire(pool)
            assert caught.value.code == "worker_unavailable" and not isinstance(caught.value, WorkerUnavailable)
        assert delays == [0.5, 1.5] * (1 if count == 2 else 2)
        assert all(f["source"] == SRC_A for f in asb.forks)
    finally:
        pool.close()


def test_lost_fork_reply_is_not_replayed(tmp_path):
    asb = FakeAsb()
    asb.fork_errors[SRC_A] = [AsbRpcError("timeout", status_code=504)]
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        with pytest.raises(BridgeError) as caught:
            acquire(pool)
        assert not isinstance(caught.value, WorkerUnavailable)
        assert len(asb.forks) == 1
    finally:
        pool.close()


def emit_file(thread, turn, text):
    return [
        notif(
            "itemAgentMessageDelta",
            threadId=thread,
            turnId=turn,
            delta="=== FILE: out.txt ===\nresult\n=== END FILE ===",
        ),
        done(thread, turn),
    ]


def test_remote_inline_round_trip_and_verbose_extraction(remote, tmp_path):
    client, _, asb = remote
    client.headers["Mcp-Session-Id"] = initialize(client, "roundtrip")
    asb.script = emit_file
    listing = client.post("/mcp", json=rpc("tools/list")).json()["result"]["tools"]
    for spec in listing:
        if spec["name"] in ("worker_spawn", "worker_send"):
            assert spec["inputSchema"]["properties"]["files"]["items"]["type"] == "object"
    files = [{"path": "dir/in.txt", "content": "h\u00e9llo\r\n"}]
    for action, kwargs in [("spawn", dict(prompt="read")), ("send", dict(message="again"))]:
        receipt = call(client, action, name="w", files=files, **kwargs)
        assert "route" in receipt and receipt["fallback"] is False
        assert "h\u00e9llo" not in json.dumps(receipt, ensure_ascii=False)
        ready = call(client, "wait", names=["w"], timeout=4, verbose=True)["ready"][0]
        assert "=== FILE: dir/in.txt ===\nh\u00e9llo\r\n" in asb.added[-1]["text"]
        page = call(client, "result", name="w", extract_files=True, verbose=True)
        assert page["settings"] == ready["settings"]
        assert page["route"] == "dot_worker" and page["fallback"] is False
        assert page["result_root"] is None and page["files"][0]["content"] == "result\n"
    assert not (tmp_path / "dir").exists()
    assert call(client, "send", name="w", message="read", files=["local"])["code"] == "input_file_refused"
    assert call(client, "close", name="w")["route"] == "dot_worker"


@pytest.mark.parametrize("bad", ["../bad", "/abs", "C:/abs", ".git/config", "NUL", ".dot-bridge-inputs"])
def test_inline_path_refusals(bad):
    with pytest.raises(InputFileError) as caught:
        read_inputs(None, [{"path": bad, "content": "private body"}])
    assert "private body" not in str(caught.value)


def test_inline_caps_and_invalid_objects(dispatcher, monkeypatch, tmp_path):
    d, bundle = dispatcher
    (tmp_path / "one").write_bytes(b"abc")
    monkeypatch.setattr(agent_spec, "MAX_INPUT_FILE_BYTES", 4)
    monkeypatch.setattr(agent_spec, "MAX_INPUT_TOTAL_BYTES", 6)
    monkeypatch.setattr(agent_spec, "MAX_INLINE_TOTAL_BYTES", 3)
    for files in [
        [{"path": "two", "content": "\u00e9\u00e9\u00e9"}],
        ["one", {"path": "two", "content": "\u00e9\u00e9"}],
        [{"path": "two", "content": "\u00e9\u00e9"}],
        ["one", {"path": "ONE", "content": ""}],
        [{"path": "one", "content": 42}],
        [{"path": "one", "content": "x", "extra": True}],
        [{"path": "one", "content": "\x00"}],
    ]:
        assert (
            tool(d, "spawn", name="w", prompt="read", files=files)["structuredContent"]["code"] == "input_file_refused"
        )
    assert not bundle.asb.forks


def test_room_fallback_survives_extraction_and_compact_pages(dispatcher, monkeypatch):
    d, bundle = dispatcher
    d.team.pool_factory = lambda _: _UnavailablePool()
    bundle.backend = Mock()
    bundle.backend.resolve_dot.return_value = ({"id": "dot"}, "room")
    bundle.backend.send_message.return_value = {"message_id": "m"}

    def report(*args, **kwargs):
        req = json.loads(bundle.backend.send_message.call_args.args[0].splitlines()[-1])
        workers = [
            dict(name=n["name"], status="completed", answer="=== FILE: report.txt ===\nreport\n=== END FILE ===")
            for n in req["assignments"]
        ]
        return [{"is_from_dot": True, "text": json.dumps(dict(run=req["run"], workers=workers))}]

    monkeypatch.setattr("dot_bridge.dots_workers.wait_for_dot_reply", report)
    tool(d, "spawn", name="batch", assignments=PAIR)
    ready = wait_ready(d, ["batch"], all=True)[0]
    page = tool(d, "result", name="a", verbose=True, extract_files=True)["structuredContent"]
    assert page["settings"]["guarantees"]["effort"] is False
    for item in [
        ready,
        *ready["assignments"],
        page,
        tool(d, "list")["structuredContent"]["agents"][0],
        tool(d, "wait", timeout=0)["structuredContent"]["agents"][0],
        tool(d, "close", name="batch")["structuredContent"],
    ]:
        assert item["route"] == "dot_coordinator" and item["fallback"] is True


def test_simultaneous_send_identity_and_replay(dispatcher):
    d, _ = dispatcher
    tool(d, "spawn", name="batch", assignments=PAIR)
    wait_ready(d, ["batch"], all=True)

    def send(name):
        return d.handle_message(
            {
                "id": name,
                "method": "tools/call",
                "params": {
                    "name": "worker_send",
                    "arguments": {"name": name, "message": "again", "request_key": "next-" + name},
                },
            }
        )["result"]["structuredContent"]

    with ThreadPoolExecutor(2) as executor:
        receipts = list(executor.map(send, ["a", "b"]))
    assert {r["turn"] for r in receipts} == {2, 3}
    wait_ready(d, ["batch"], 2, all=True)
    for name, receipt in zip(["a", "b"], receipts, strict=True):
        assert (receipt["name"], receipt["batch"], receipt["status"]) == (name, "batch", "running")
        for reply in [send(name), tool(d, "result", name=name)["structuredContent"]]:
            assert (reply["name"], reply["batch"], reply["turn"], reply["status"]) == (
                name,
                "batch",
                receipt["turn"],
                "completed",
            )


def test_queued_send_reserves_turn_and_shows_progress(dispatcher):
    d, bundle = dispatcher
    gate = threading.Event()
    original = bundle.asb.script

    def script(thread, turn, text):
        if text == "b":
            gate.wait(5)
        return original(thread, turn, text)

    bundle.asb.script = script
    try:
        tool(d, "spawn", name="batch", assignments=PAIR)
        wait_ready(d, ["a"])
        states = tool(d, "list")["structuredContent"]["agents"][0]["assignment_status"]
        assert states["a"]["status"] == "completed" and states["b"]["status"] == "running"
        assert tool(d, "result", name="b")["structuredContent"]["status"] == "running"
        queued = tool(d, "send", name="b", message="later")["structuredContent"]
        assert queued["turn"] == 2 and queued["status"] == "queued"
        assert tool(d, "send", name="a", message="now")["structuredContent"]["turn"] == 3
        assert wait_ready(d, ["a"])[0]["turn"] == 3
    finally:
        gate.set()
    wait_ready(d, ["batch"], all=True)
    assert tool(d, "result", name="b")["structuredContent"]["turn"] == 2


@pytest.mark.parametrize("race", [True, False])
def test_cold_env_status_avoids_info_until_connected(monkeypatch, race):
    access = Mock()
    access.status.return_value = (
        {"status": "connected", "phase": "running"} if race else {"status": "offline", "phase": "starting"}
    )
    access.info.side_effect = CloudEnvOfflineError("upstream private error")
    monkeypatch.setattr(mcp_stdio, "_env_access", lambda *a: access)
    status = next(t for t in mcp_stdio._env_tool_specs(None, {}, {}) if t.name == "env_status")
    result = status.handler({"worker": "w"}, None)
    assert result == {"status": "connecting", "phase": "starting", "retry_after_s": 5}
    assert access.info.call_count == int(race)
    assert not is_stopped(result)
    assert is_stopped(connection_status({"status": "offline", "phase": "stopped"}))
    access.status.return_value = {"status": "connected", "phase": "running"}
    access.info.side_effect = None
    access.info.return_value = {"shell": "bash"}
    assert status.handler({"worker": "w"}, None)["info"]["shell"] == "bash"


def test_timeout_alias_and_compact_help(dispatcher):
    d, _ = dispatcher
    tools = d.handle_message({"id": 5, "method": "tools/list"})["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    props = by_name["worker_spawn"]["inputSchema"]["properties"]
    assert "timeout" not in props and "seconds" in props["timeout_s"]["description"]
    assert sum("Dot credits" in t["description"] for t in tools) == 1
    assert "=== FILE: hello.py ===\nprint(1)" in agent_spec.QUESTION_RULE
    assert tool(d, "spawn", name="w", prompt="x", timeout=0)["isError"]
    assert not tool(d, "spawn", name="w", prompt="x", timeout=15)["isError"]
    wait_ready(d, ["w"])
    assert d.team._load(d.team._path("w"))["timeout"] == 15


def test_root_before_and_after_write(dispatcher, tmp_path):
    d, bundle = dispatcher
    bundle.asb.script = emit_file
    root = str(tmp_path.resolve())
    cap = tool(d, "capabilities")["structuredContent"]
    assert cap["workspace_roots"] == [root] and cap["result_root"] == root
    tool(d, "spawn", name="w", prompt="write")
    wait_ready(d, ["w"])
    other = tmp_path / "other"
    other.mkdir()
    d.team.client_roots = (tmp_path, other)
    assert tool(d, "capabilities")["structuredContent"]["workspace_roots"] == [root, str(other)]
    for kwargs, name in [({"extract_files": True}, "out.txt"), ({"save_to": "raw"}, "raw")]:
        messages = []

        def progress(event, name=name, messages=messages):
            assert not (other / name).exists()
            messages.append(event["params"]["message"])

        msg = rpc(
            "tools/call",
            name="worker_result",
            arguments=dict(name="w", root_index=1, verbose=True, **kwargs),
            _meta={"progressToken": "write"},
        )
        reply = d.handle_message(msg, emit_notification=progress)["result"]
        page = reply["structuredContent"]
        assert messages and str(other) in messages[0]
        assert page["result_root"] == str(other) and page["settings"]["route"] == "dot_worker"
        assert (other / name).exists() and str(other) in reply["content"][0]["text"]


def test_network_policy_and_proxy_reporting(tmp_path, monkeypatch):
    pool = make_pool(tmp_path, FakeBackend(), FakeAsb())
    try:
        resolution = Mock(config_id="offline", cwd="/workspace")
        resolution.public.return_value = {}
        monkeypatch.setattr(pool, "resolve_offline_config", lambda: resolution)
        _, record = pool.resolve_environment_config(offline=True)
        assert record["network"] == "disabled" and record["network_description"] == "disabled (proxy refuses data)"
        assert cloud_worker_env.offline_spec().create_request()["network_policy"] == {"disabled": {}}
        assert "proxy refuses data" in EnvironmentSpec(mode="managed", offline=True).preamble()
    finally:
        pool.close()


def test_online_wait_reports_connecting_then_active(tmp_path, monkeypatch):
    from test_cloud_env import EnvAsb

    asb = EnvAsb()
    asb.script = lambda *args: []
    paused = threading.Event()
    resume = threading.Event()
    calls = 0
    original = worker_plane.TurnHandle.events

    def events(handle, *, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            return
        if calls == 2:
            paused.set()
            resume.wait(ANSWER_S)
        yield from original(handle, timeout=timeout)

    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setattr(worker_plane.TurnHandle, "events", events)
    monkeypatch.setattr(
        worker_plane.WorkerSession, "container_status", lambda _: {"status": "offline", "phase": "starting"}
    )
    d = server(tmp_path, make_bundle(asb), allow_codex=False)
    try:
        tool(d, "spawn", name="online", prompt="go", environment="managed", network=True)
        assert paused.wait(ANSWER_S)
        row = tool(d, "wait", timeout=0)["structuredContent"]["agents"][0]
        assert "connecting" in row["phase"] and "offline" not in row["phase"]
        assert row["retry_after_s"] == 5 and row["route"] == "dot_worker"
        resume.set()
        turn = asb.added[0]
        asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
        assert wait_ready(d, ["online"])[0]["status"] == "completed"
    finally:
        resume.set()
        d.close()
