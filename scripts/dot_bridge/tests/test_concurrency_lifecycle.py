# SPDX-License-Identifier: 0BSD
"""Admission and lifecycle races across MCP sessions sharing a profile."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_agent_tools import long_waits
from test_fix_f import codex_bundle, server, tool, wait_ready
from test_mcp_concurrency import cancel, http_client, initialize
from test_mcp_concurrency import tool as request
from test_mcp_remote import call, rpc
from test_mcp_remote import remote as remote
from test_zero_setup import managed as managed

from dot_bridge import agents, http_server
from dot_bridge.container_lock import ContainerLock
from dot_bridge.worker_plane import WorkerPool


def finish_pair_turn(team):
    with team.lock:
        threads = [t for _, t, _ in team._running("pair")]
    for thread in threads:
        thread.join(3)
    with team.lock:
        assert team._load(team._path("pair"))["status"] == "completed"


def pair(dispatcher):
    assignments = [{"name": n, "prompt": n} for n in ("a", "b")]
    assert not tool(dispatcher, "spawn", name="pair", assignments=assignments, backend="codex")["isError"]
    finish_pair_turn(dispatcher.team)


def test_interrupt_reserves_idle_assignment(tmp_path):
    bundle = codex_bundle()
    dispatcher = server(tmp_path, bundle)
    finish, acknowledge, started, replaced = (threading.Event() for _ in range(4))
    run = bundle.asb.run_turn

    def hold(prompt, **kwargs):
        if prompt == "original":
            started.set()
            assert acknowledge.wait(6)
        else:
            if prompt == "replacement":
                replaced.set()
            assert finish.wait(6)
        return run(prompt, **kwargs)

    try:
        pair(dispatcher)
        bundle.asb.run_turn = hold
        for i in range(7):
            assert not tool(dispatcher, "spawn", name=f"job{i}", prompt="hold", backend="codex")["isError"]
        assert not tool(dispatcher, "send", name="a", message="original")["isError"]
        assert started.wait(2)
        assert not tool(dispatcher, "send", name="a", interrupt=True, message="replacement")["isError"]
        reply = tool(dispatcher, "send", name="b", message="extra")
        acknowledge.set()
        assert replaced.wait(2)
        with dispatcher.team.lock:
            assert dispatcher.team._committed_workers() == 8
        assert reply["structuredContent"]["code"] == "busy"
    finally:
        acknowledge.set()
        finish.set()
        dispatcher.close()


def test_managed_queue_bounded_across_sessions(tmp_path, managed, monkeypatch):
    monkeypatch.setattr(WorkerPool, "managed_slot_busy", lambda self: {"retry_after_s": 1})
    servers = [server(tmp_path, managed) for _ in range(2)]
    try:
        replies = [
            tool(servers[i % 2], "spawn", name=f"queued{i}", environment="managed", prompt="wait") for i in range(12)
        ]
        live = [t.name for t in threading.enumerate() if t.name.startswith("bridge-agent-queued")]
        assert not live
        assert [r["structuredContent"].get("code") for r in replies] == [None] * 8 + ["busy"] * 4
        assert len(servers[0].team._managed_queue()) == 8
    finally:
        for dispatcher in servers:
            dispatcher.close()


def test_managed_byte_budget_includes_pending_and_replacements(tmp_path, managed, monkeypatch):
    monkeypatch.setattr(WorkerPool, "managed_slot_busy", lambda self: {"retry_after_s": 1})
    monkeypatch.setattr(agents, "MAX_MANAGED_BYTES", 10)
    first, second = server(tmp_path, managed), server(tmp_path, managed)
    try:
        assert not tool(first, "spawn", name="one", environment="managed", prompt="\u00e9\u00e9")["isError"]
        assert not tool(first, "send", name="one", message="abc")["isError"]
        full = tool(second, "spawn", name="two", environment="managed", prompt="abcd")
        assert full["structuredContent"].get("code") == "busy"
        refused = tool(first, "send", name="one", message="toolong", interrupt=True)
        assert refused["structuredContent"]["code"] == "busy"
        assert first.team.pending["one"][None][0] == "abc"
        assert not tool(first, "send", name="one", message="defghi", interrupt=True)["isError"]
    finally:
        first.close()
        second.close()


def test_slot_mutex_does_not_block_completion(tmp_path, managed, monkeypatch):
    dispatcher = server(tmp_path, managed)
    team = dispatcher.team
    entered, finish, started = (threading.Event() for _ in range(3))
    acquire = ContainerLock.acquire

    def probe(self, **kwargs):
        entered.set()
        return acquire(self, **kwargs)

    def work(*args):
        started.set()
        assert finish.wait(5)
        return "done", {"route": "dot_worker"}, {}, {}, {}

    monkeypatch.setattr(ContainerLock, "acquire", probe)
    monkeypatch.setattr(team, "_run_dots", work)
    team.lock = agents.FileLock(team.lock.lock_file, timeout=0.2)
    try:
        assert not tool(dispatcher, "spawn", name="other", prompt="run")["isError"]
        assert started.wait(2)
        with team.lock:
            thread = team.jobs["other", 1][1]
        with team._container_lock().mutex:
            assert not tool(dispatcher, "spawn", name="cloud", prompt="run", environment="managed")["isError"]
            assert entered.wait(3)
            finish.set()
            thread.join(1)
            assert team._load(team._path("other"))["status"] == "completed"
            assert ("other", 1) not in team.jobs
    finally:
        finish.set()
        dispatcher.close()


def test_completion_survives_team_lock_timeout(tmp_path):
    bundle = codex_bundle()
    dispatcher = server(tmp_path, bundle)
    team = dispatcher.team
    entered, finish = threading.Event(), threading.Event()

    def work(*args):
        entered.set()
        assert finish.wait(4)
        return "done", {"route": "codex_subagent"}, {}, {}, {}

    team._run_codex = work
    team.lock = agents.FileLock(team.lock.lock_file, timeout=0.1)
    try:
        tool(dispatcher, "spawn", name="job", prompt="work", backend="codex")
        assert entered.wait(2)
        with team.lock:
            thread = team.jobs["job", 1][1]
            finish.set()
            thread.join(0.4)
        thread.join(2)
        assert team._load(team._path("job"))["status"] == "completed"
        assert not team.jobs and not team.job_workers
    finally:
        finish.set()
        dispatcher.close()


def test_batch_close_orders_after_assignment_send(tmp_path):
    bundle = codex_bundle()
    dispatcher = server(tmp_path, bundle)
    entered, release = threading.Event(), threading.Event()

    def preflight(**kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return {"allowed": True}

    try:
        pair(dispatcher)
        bundle.quota.preflight.side_effect = preflight
        with ThreadPoolExecutor(3) as pool:
            send = pool.submit(dispatcher.handle_message, request(1, "send", name="a", message="continue"))
            try:
                assert entered.wait(2)
                other = pool.submit(dispatcher.handle_message, request(2, "send", name="b", message="independent"))
                assert not other.result(2)["result"]["isError"]
                finish_pair_turn(dispatcher.team)
                close = pool.submit(dispatcher.handle_message, request(3, "close", name="pair"))
                with pytest.raises(TimeoutError):
                    close.result(0.3)
            finally:
                release.set()
            assert not send.result(2)["result"]["isError"]
            assert not close.result(2)["result"]["isError"]
    finally:
        dispatcher.close()


@pytest.mark.parametrize("terminate", ["delete", "expire"])
def test_abandoned_owner_releases_session(remote, monkeypatch, terminate):
    client, dispatcher, asb = remote
    monkeypatch.setattr(http_server, "_MCP_SESSION_LIMIT", 1)
    headers = initialize(client)
    client.headers.update(headers)
    call(client, "spawn", name="owned", prompt="first")
    assert call(client, "wait", timeout=3)["ready"]
    team = next(iter(dispatcher._http_teams.values()))
    assert team.lease.is_locked
    if terminate == "delete":
        assert client.delete("/mcp", headers={"Authorization": "Bearer another-token"}).status_code == 404
        assert client.delete("/mcp").status_code in (200, 202, 204)
    else:
        monkeypatch.setattr(http_server, "_MCP_SESSION_IDLE_S", 0.05)
    deadline = time.monotonic() + 3
    while team.lease.is_locked and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not team.lease.is_locked
    assert team._pool is None
    if terminate == "expire":
        monkeypatch.setattr(http_server, "_MCP_SESSION_IDLE_S", 3600)
    assert client.post("/mcp", json=rpc("tools/list")).status_code == 404
    del client.headers["Mcp-Session-Id"]
    client.headers.update(initialize(client))
    assert call(client, "adopt", name="owned")["mine"]
    assert call(client, "send", name="owned", message="again")["turn"] == 2
    assert call(client, "wait", timeout=3)["ready"]
    assert asb.added[0]["thread"] == asb.added[-1]["thread"]


def test_delete_drains_started_worker(remote):
    client, dispatcher, asb = remote
    client.headers.update(initialize(client))
    entered, finish = threading.Event(), threading.Event()
    script = asb.script

    def hold(*args):
        entered.set()
        assert finish.wait(6)
        return script(*args)

    asb.script = hold
    try:
        call(client, "spawn", name="active", prompt="work")
        assert entered.wait(3)
        team = next(iter(dispatcher._http_teams.values()))
        assert client.delete("/mcp").status_code == 202
        assert client.post("/mcp", json=rpc("tools/list")).status_code == 404
        assert team.lease.is_locked
    finally:
        finish.set()
    deadline = time.monotonic() + 4
    while team.lease.is_locked and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not team.lease.is_locked
    assert team._load(team._path("active"))["status"] == "completed"


def test_last_rate_slot_can_cancel_existing_wait(tmp_path, monkeypatch):
    dispatcher = server(tmp_path, codex_bundle())
    entered, finish = threading.Event(), threading.Event()

    def observe(self, action, args, ctx):
        entered.set()
        while not finish.wait(0.01):
            if ctx.cancel_event.is_set():
                raise agents.CancelledError
        return {"ready": []}

    from test_mcp_concurrency import create_http_server

    def hold_rejection(*args, **kwargs):
        http = create_http_server(*args, **kwargs)
        handler = http.RequestHandlerClass
        reject = handler._rate_error

        def reject_then_wait(self, retry_after):
            reject(self, retry_after)
            assert finish.wait(10)

        monkeypatch.setattr(handler, "_rate_error", reject_then_wait)
        return http

    monkeypatch.setattr("test_mcp_concurrency.create_http_server", hold_rejection)
    monkeypatch.setattr(agents.AgentTeam, "_observe", observe)
    with http_client(dispatcher, limit=1, rate=2) as client, ThreadPoolExecutor(1) as pool:
        client.headers.update(initialize(client))
        wait = pool.submit(client.post, "/mcp", json=request(1, "wait", timeout=dispatcher.team.max_wait))
        try:
            assert entered.wait(2)
            assert client.post("/mcp", json=cancel(2)).status_code == 429
            assert client.post("/mcp", json=cancel(1)).status_code == 202
            assert wait.result(2).json()["error"]["code"] == -32800
            assert client.post("/mcp", json=cancel(1)).status_code == 429
        finally:
            finish.set()


@pytest.mark.parametrize("replace", [False, True])
def test_t01_failed_enqueue_is_invisible(tmp_path, monkeypatch, replace):
    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    release = threading.Event()
    started = threading.Event()
    run = bundle.asb.run_turn
    calls = []

    def hold(prompt, **kw):
        calls.append(prompt)
        started.set()
        assert release.wait(6)
        return run(prompt, **kw)

    bundle.asb.run_turn = hold
    try:
        tool(d, "spawn", name="job", backend="codex", prompt="first")
        assert started.wait(2)
        if replace:
            tool(d, "send", name="job", message="old", request_key="old")
        save = d.team._save

        def fail(row):
            if "new" in row["requests"]:
                raise OSError("disk full")
            save(row)

        msg = request(9, "send", name="job", message="new", request_key="new", interrupt=replace)
        with monkeypatch.context() as patch:
            patch.setattr(d.team, "_save", fail)
            reply = d.handle_message(msg)
            assert "error" in reply or reply["result"]["isError"]
        with d.team.lock:
            assert not d.team.jobs["job", 1][0].is_set()
            assert [v[0] for v in d.team.pending.get("job", {}).values()] == (["old"] if replace else [])
        assert not d.handle_message(msg)["result"]["isError"]
        release.set()
        tool(d, "wait", timeout=2, all=True)
        assert calls == ["first", "new"]
    finally:
        release.set()
        d.close()


@pytest.mark.parametrize("encoding", [None, "answer", "metadata", "non_json"])
def test_t02_terminal_retry_once(tmp_path, monkeypatch, encoding):
    d = server(tmp_path, codex_bundle())
    team = d.team
    calls = []
    save = team._save
    attempts = []
    started = threading.Event()
    finish = threading.Event()

    def work(*args):
        started.set()
        assert finish.wait(4)
        calls.append(1)
        text = "\ud800" if encoding == "answer" else "answer"
        counts = {"input_tokens": 10, "detail": "\ud800"} if encoding == "metadata" else {}
        if encoding == "non_json":
            counts = {"input_tokens": 10, "detail": object()}
        return text, {"route": "codex_subagent"}, counts, {}, {}

    def fail(row):
        if row["turns"]:
            attempts.append(1)
            if not encoding and len(attempts) == 1:
                raise OSError("temporary failure")
        save(row)

    monkeypatch.setattr(team, "_run_codex", work)
    monkeypatch.setattr(team, "_save", fail)
    try:
        tool(d, "spawn", name="job", backend="codex", prompt="run")
        assert started.wait(2)
        thread = team.jobs["job", 1][1]
        finish.set()
        thread.join(3)
        row = team._load(team._path("job"))
        assert not thread.is_alive()
        assert ("job", 1) not in team.jobs
        assert len(row["turns"]) == len(calls) == 1
        if encoding in ("metadata", "non_json"):
            assert row["usage"]["input_tokens"] == 10
        if encoding:
            assert row["status"] == "failed" and "encod" in row["error"].lower()
        else:
            assert row["turns"][0]["text"] == "answer"
            assert len(attempts) == 2
    finally:
        finish.set()
        d.close()


def test_t03_upload_retires_without_close(tmp_path, managed, monkeypatch):
    from test_cloud_env import computers_backend
    from test_cloud_review import FILES, block_rpc

    managed.backend = computers_backend({"environment_id": "pc-env"})
    d = server(tmp_path, managed, result_root=tmp_path)
    entered, release = block_rpc(monkeypatch, managed.asb, "WriteFile")
    try:
        tool(d, "spawn", name="ci", environment="managed", prompt="run", files=FILES)
        assert entered.wait(4)
        tool(d, "send", name="ci", message="next", interrupt=True)
        with long_waits(d):
            page = tool(d, "wait", names=["ci"], timeout=30)["structuredContent"]["ready"][0]
        release.set()
        deadline = time.monotonic() + 4
        while d.team._container_lock().holder() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not d.team._container_lock().holder()
        assert page["cleanup_pending"] and page["retry_after_s"] > 0
        assert not d.team._transfers
    finally:
        release.set()
        d.close()


@pytest.mark.parametrize("stream", [False, True])
def test_t04_failed_http_delivery(tmp_path, monkeypatch, stream):
    import httpx

    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    config = http_server.HttpGatewayConfig(port=0, allow_unauthenticated_loopback=True)
    listener = http_server.create_http_server(d, config)
    thread = threading.Thread(target=listener.serve_forever, args=(0.02,))
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{listener.server_port}", trust_env=False) as client:
            client.headers.update(initialize(client))
            call(client, "spawn", name="job", prompt="one", backend="codex")
            team = next(iter(d._http_teams.values()))
            with team.lock:
                jobs = list(team.jobs.values())
            for _, job, _ in jobs:
                job.join(3)
            msg = request(8, "wait", names=["job"], timeout=0)
            msg["params"]["_meta"] = {"progressToken": 1}
            method = "_write_sse" if stream else "_send_json"
            failed = threading.Event()

            def fail(*args, **kwargs):
                failed.set()
                raise BrokenPipeError

            with monkeypatch.context() as patch:
                patch.setattr(listener.RequestHandlerClass, method, fail)
                try:
                    client.post(
                        "/mcp", json=msg, headers={"Accept": "text/event-stream" if stream else "application/json"}
                    )
                except httpx.HTTPError:
                    pass
            assert failed.wait(2)
            assert call(client, "wait", names=["job"], timeout=0)["ready"][0]["turn"] == 1
            assert not call(client, "wait", timeout=0)["ready"]
    finally:
        listener.shutdown()
        thread.join()
        listener.server_close()
        d.close()


@pytest.mark.parametrize("upload", [False, True])
def test_t07_replace_before_managed_admission(tmp_path, managed, monkeypatch, upload):
    from test_cloud_env import computers_backend
    from test_cloud_review import FILES

    managed.backend = computers_backend({"environment_id": "pc-env"})
    d = server(tmp_path, managed)
    blocked = threading.Event()
    blocked.set()
    monkeypatch.setattr(
        WorkerPool, "managed_slot_busy", lambda self: {"retry_after_s": 1} if blocked.is_set() else None
    )
    setup = []
    monkeypatch.setattr(d.team, "_post_provision", lambda *args: setup.append(1))
    try:
        tool(d, "spawn", name="cloud", prompt="never", environment="managed")
        options = {"files": FILES} if upload else {}
        ack = tool(d, "send", name="cloud", message="replacement", interrupt=True, **options)["structuredContent"]
        assert ack["turn"] == 2
        blocked.clear()
        ready = []
        for _ in range(5):
            inbox = tool(d, "wait", names=["cloud"], timeout=2, all=True)["structuredContent"]
            ready.extend(inbox["ready"])
            if not inbox["pending"]:
                break
        assert [row["status"] for row in ready] == ["cancelled", "completed"]
        assert len(managed.asb.forks) == len(setup) == 1
        if upload:
            fs = next(iter(managed.asb.files.values()))
            assert fs["/workspace/one"] == b"one"
            assert fs["/workspace/.dot-bridge-inputs"].startswith(b"# turn 2")
    finally:
        d.close()


def test_t08_interrupt_only_one_member(tmp_path):
    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    run = bundle.asb.run_turn
    events = {}
    ready = threading.Barrier(3, timeout=4)
    finish = threading.Event()

    def block(prompt, **kwargs):
        if prompt in ("a", "b"):
            events[prompt] = kwargs["cancel_event"]
            ready.wait()
            assert finish.wait(5)
            if events[prompt].is_set():
                raise agents.CancelledError
        return run(prompt, **kwargs)

    bundle.asb.run_turn = block
    try:
        assignments = [{"name": n, "prompt": n} for n in ("a", "b")]
        tool(d, "spawn", name="pair", assignments=assignments, backend="codex")
        ready.wait()
        assert not tool(d, "send", name="a", message="replacement", interrupt=True)["isError"]
        assert events["a"].is_set() and not events["b"].is_set()
        finish.set()
        tool(d, "wait", names=["pair"], all=True, timeout=2)
        assert "answer to: b" in tool(d, "result", name="b")["structuredContent"]["text"]
    finally:
        finish.set()
        d.close()


def test_g01_update_waits_for_accepted_job(tmp_path, managed, monkeypatch):
    from dot_bridge import gateway

    d = server(tmp_path, managed)
    config = http_server.HttpGatewayConfig(port=0, allow_unauthenticated_loopback=True, instance="test")
    listener = http_server.create_http_server(d, config)
    activity = listener.drain_requested.__self__
    activity._pending = tmp_path / "update"
    activity._pending.write_text("0")
    monkeypatch.setattr(gateway, "UPDATE_IDLE_SECONDS", 0)
    monkeypatch.setattr(WorkerPool, "managed_slot_busy", lambda self: {"retry_after_s": 1})
    try:
        with activity.request():
            reply = d.handle_message(request(1, "spawn", name="cloud", prompt="run", environment="managed"), scope="x")
            assert not reply["result"]["isError"]
        assert not activity.begin_drain()
        d.handle_message(request(2, "close", name="cloud"), scope="x")
        d.handle_message(request(3, "wait", timeout=2), scope="x")
        assert activity.begin_drain()
    finally:
        listener.server_close()
        d.close()


def test_g02_configure_compares_owner_before_stop(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from dot_bridge import gateway

    settings, _ = gateway.gateway_settings("worker", 18426, environ={})
    record = dict(instance="a" * 32, port=18426, mode="worker", settings=settings.serve_settings())
    monkeypatch.setattr(gateway, "_active", lambda root: True)
    monkeypatch.setattr(gateway, "_read_record", lambda path: dict(record))
    monkeypatch.setattr(gateway, "_probe", lambda *args: True)
    stop = Mock()
    monkeypatch.setattr(gateway, "_stop_managed", stop)
    monkeypatch.setattr(gateway, "_port_free", lambda port: True)
    state = gateway.manage(tmp_path, "status", "worker", 18426, environ={})
    revision = state["owner_revision"]
    record["instance"] = "b" * 32
    with pytest.raises(agents.BridgeError):
        gateway.manage(tmp_path, "configure", "worker", 18427, expected_owner=revision, environ={})
    stop.assert_not_called()
    record["instance"] = "a" * 32
    with monkeypatch.context() as patch:
        patch.setattr(gateway, "_save_settings", Mock(side_effect=OSError("full")))
        with pytest.raises(OSError):
            gateway.manage(tmp_path, "configure", "worker", 18427, expected_owner=revision, environ={})
    stop.assert_not_called()
    gateway.manage(tmp_path, "configure", "worker", 18427, expected_owner=revision, environ={})
    stop.assert_called_once()


def test_g03_failed_discovery_and_successful_empty(tmp_path):
    from unittest.mock import Mock

    from dot_bridge.errors import BackendError, UpstreamForbidden

    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    bundle.asb.list_models = Mock(side_effect=BackendError("private failure"))
    bundle.backend.get_wham_models = Mock(side_effect=BackendError("private failure"))
    bundle.backend.list_dots = Mock(side_effect=BackendError("private failure"))
    with http_client(d, limit=2) as client:
        failure = client.get("/v1/models")
        assert failure.status_code == 502 and "private failure" not in failure.text
        for source in (bundle.asb.list_models, bundle.backend.get_wham_models, bundle.backend.list_dots):
            for code, status in (("edge_blocked", 503), ("forbidden", 403)):
                source.side_effect = UpstreamForbidden(code)
                failure = client.get("/v1/models")
                assert failure.status_code == status and failure.json()["error"]["code"] == code
            source.side_effect = BackendError("private failure")
        bundle.backend.list_dots = Mock(return_value=[])
        empty = client.get("/v1/models")
        assert empty.status_code == 200 and empty.json()["data"] == []
        bundle.backend.get_wham_models = Mock(return_value={"models": [{"slug": "model"}]})
        assert client.get("/v1/models").json()["data"][0]["id"] == "model"


def test_t05_default_effort_frozen_at_spawn(tmp_path, managed):
    first, second = server(tmp_path, managed), server(tmp_path, managed)
    first.team.default_effort = "medium"
    second.team.default_effort = "high"
    args = dict(name="job", prompt="same", request_key="original")
    try:
        assert not tool(first, "spawn", **args)["isError"]
        assert wait_ready(first, ["job"])[0]["status"] == "completed"
        first.close()
        assert tool(second, "adopt", name="job")["structuredContent"]["mine"]
        assert tool(second, "spawn", **args)["structuredContent"]["replayed"]
        changed = tool(second, "spawn", **args, effort="high")
        assert changed["structuredContent"]["code"] == "request_key_conflict"
    finally:
        first.close()
        second.close()


def test_t06_peer_sees_broadcast_queued_behind_sibling(tmp_path):
    bundle = codex_bundle()
    first, peer = server(tmp_path, bundle), server(tmp_path, bundle)
    release = threading.Event()
    run = bundle.asb.run_turn

    def hold(prompt, **kwargs):
        assert release.wait(5)
        return run(prompt, **kwargs)

    try:
        pair(first)
        tool(peer, "wait", names=["pair"], timeout=0)
        bundle.asb.run_turn = hold
        assert not tool(first, "send", name="a", message="slow")["isError"]
        assert not tool(first, "send", name="pair", message="both")["isError"]
        for dispatcher in [peer, first]:
            response = tool(dispatcher, "wait", names=["b"], timeout=0)["structuredContent"]
            assert response["pending"] == [{"name": "pair", "turn": 3, "helpers": ["b"]}]
            assert response["next_wait_hint_seconds"] > 0
    finally:
        release.set()
        first.close()
        peer.close()


def test_t09_unknown_helper_keeps_measured_usage(tmp_path, managed, monkeypatch):
    d = server(tmp_path, managed)

    def answer(bundle, row, *args):
        name = row["helpers"][0]
        counts = {"input_tokens": 10, "output_tokens": 2} if name == "a" else {"usage_unknown": True}
        return "body", {"route": "dot_worker", "confirmed": {name: {}}}, counts, {}, {}

    monkeypatch.setattr(d.team, "_run_dots", answer)
    monkeypatch.setattr(d.team, "_post_provision", lambda *args: None)
    try:
        assignments = [{"name": n, "prompt": n} for n in ("a", "b")]
        tool(d, "spawn", name="pair", assignments=assignments, environment="managed")
        tool(d, "wait", names=["pair"], timeout=2, all=True)
        usage = managed.ledger.record_turn.call_args.kwargs["usage"]
        assert usage["input_tokens"] + usage["output_tokens"] == 12
        assert not usage.get("usage_unknown") and usage["usage_partial"] is True
    finally:
        d.close()


@pytest.mark.parametrize("interrupt", [False, True])
def test_t10_codex_usage_on_non_success(tmp_path, interrupt):
    from types import SimpleNamespace

    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    release = threading.Event()
    started = threading.Barrier(4, timeout=4)

    def answer(prompt, **kwargs):
        started.wait()
        assert release.wait(5)
        usage = {"input_tokens": 100, "model_calls": 1, "cached_input_tokens": 80 if prompt == "a" else None}
        if prompt == "a":
            usage["total_tokens"] = 100
        status = {"a": "completed", "b": "failed", "c": "cancelled"}[prompt]
        return SimpleNamespace(status=status, text="done", usage=usage)

    bundle.asb.run_turn = answer
    try:
        assignments = [{"name": n, "prompt": n} for n in ("a", "b", "c")]
        tool(d, "spawn", name="batch", backend="codex", assignments=assignments)
        started.wait()
        if interrupt:
            tool(d, "close", name="batch")
        release.set()
        tool(d, "wait", timeout=2, all=True)
        usage = bundle.ledger.record_turn.call_args.kwargs["usage"]
        assert usage["input_tokens"] == 300 and usage["model_calls"] == 3
        assert usage["total_tokens"] == 300
        assert usage["cached_input_tokens"] == 80 and usage["cache_input_tokens"] == 100
    finally:
        release.set()
        d.close()


def test_partial_stream_requires_explicit_save(tmp_path, monkeypatch):
    d = server(tmp_path, codex_bundle(), result_root=tmp_path)

    def interrupted(*args):
        exc = agents.BridgeError("lost", code="stream_lost")
        exc.partial = "draft"
        exc.settings = {"route": "dot_worker", "confirmed": {"job": {"text_complete": False}}}
        raise exc

    monkeypatch.setattr(d.team, "_run_dots", interrupted)
    try:
        tool(d, "spawn", name="job", prompt="go")
        with long_waits(d):
            page = tool(d, "wait", timeout=30)["structuredContent"]["ready"][0]
        assert page["text"] == "draft" and page["partial"]
        assert tool(d, "result", name="job", extract_files=True)["isError"]
        assert not tool(d, "result", name="job", save_to="draft.txt", allow_partial=True)["isError"]
        assert (tmp_path / "draft.txt").read_text() == "draft"
    finally:
        d.close()


def test_t02_pending_persistence_blocks_update(tmp_path, monkeypatch):
    from dot_bridge import gateway

    bundle = codex_bundle()
    d = server(tmp_path, bundle)
    activity = gateway.GatewayActivity("test")
    activity._pending = tmp_path / "update"
    activity._pending.write_text("0")
    d.team.gateway_activity = activity
    monkeypatch.setattr(gateway, "UPDATE_IDLE_SECONDS", 0)
    save = d.team._save
    blocked, finish, retry = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def work(_bundle, row, prompt, *args):
        calls.append(prompt)
        assert finish.wait(5)
        return "answer", {"route": "codex_subagent"}, {}, {}, {}

    def persist(row):
        if row["turns"] and not retry.is_set():
            blocked.set()
            raise PermissionError("temporarily unavailable")
        save(row)

    monkeypatch.setattr(d.team, "_run_codex", work)
    monkeypatch.setattr(d.team, "_save", persist)
    try:
        with activity.request():
            tool(d, "spawn", name="job", prompt="one", backend="codex")
            tool(d, "send", name="job", message="two", request_key="next")
        finish.set()
        assert blocked.wait(3)
        assert not activity.begin_drain()
        phase = lambda: tool(d, "list")["structuredContent"]["agents"][0]["phase"]  # noqa: E731
        end = time.monotonic() + 5
        while "persist" not in phase():  # The refused save is noted a moment after it was refused.
            assert time.monotonic() < end, phase()
            time.sleep(0.01)
        retry.set()
        ready = tool(d, "wait", all=True, timeout=2)["structuredContent"]["ready"]
        assert [r["turn"] for r in ready] == [1, 2]
        assert calls == ["one", "two"]
        assert activity.begin_drain()
    finally:
        finish.set()
        retry.set()
        d.close()


def test_t04_reservations_across_selectors(tmp_path):
    from dot_bridge.agents import wait_delivery

    d = server(tmp_path, codex_bundle())
    try:
        pair(d)
        with wait_delivery():
            first = tool(d, "wait", names=["a"], timeout=0)["structuredContent"]["ready"]
            assert [r["name"] for r in first] == ["a"]
            with ThreadPoolExecutor(1) as pool:
                peer = pool.submit(tool, d, "wait", names=["pair"], timeout=0).result(2)
                assert [r["name"] for r in peer["structuredContent"]["ready"]] == ["b"]
        retry = tool(d, "wait", names=["pair"], timeout=0)["structuredContent"]["ready"]
        assert [r["completion_id"] for r in retry] == [first[0]["completion_id"]]
    finally:
        d.close()


def test_t02_retry_terminal_read(tmp_path, monkeypatch):
    from dot_bridge import fileio

    d = server(tmp_path, codex_bundle())
    started, finish = threading.Event(), threading.Event()
    failed = threading.Event()
    original = fileio.open_shared
    target = d.team._path("job")

    def work(*args):
        started.set()
        assert finish.wait(3)
        return "answer", {"route": "codex_subagent"}, {}, {}, {}

    def read(path):
        if path == target and threading.current_thread().name == "bridge-agent-job" and not failed.is_set():
            failed.set()
            raise PermissionError("temporary sharing violation")
        return original(path)

    monkeypatch.setattr(d.team, "_run_codex", work)
    try:
        tool(d, "spawn", name="job", prompt="one", backend="codex")
        assert started.wait(3)
        thread = d.team.jobs["job", 1][1]
        monkeypatch.setattr(fileio, "open_shared", read)
        finish.set()
        thread.join(3)
        assert failed.is_set()
        assert d.team._load(target)["status"] == "completed"
        assert not d.team.jobs
    finally:
        finish.set()
        d.close()


def test_t07_retry_retires_only_confirmed_binding(tmp_path, managed, monkeypatch):
    from dot_bridge.errors import CloudEnvBusyError

    d = server(tmp_path, managed)
    releases, attempts = [], []
    binding = {"generation": 1, "thread_hash": "a" * 32}

    def run(bundle, row, prompt, assignments, stop, progress, files):
        attempts.append(row["turn"])
        if len(attempts) == 1:
            progress("admitting", None, bindings={"job": binding})
            row["_diagnostics"]["job"] = {
                "error_code": "cloud_env_busy",
                "retry_safe": True,
                "submission": "rejected",
                "remote_turn_created": False,
            }
            raise CloudEnvBusyError("busy", retry_after=0.01)
        assert not d.team._load(d.team._path("job")).get("workers")
        return "ok", {"route": "dot_worker", "confirmed": {"job": {}}}, {}, {}, {}

    def retire(pool, row, **kwargs):
        releases.append(row.get("workers"))
        return {"remote_archive": "confirmed", "container": "not_provisioned"}

    monkeypatch.setattr(d.team, "_run_dots", run)
    monkeypatch.setattr(agents, "release_dot_workers", retire)
    monkeypatch.setattr(d.team, "_post_provision", lambda *args: None)
    try:
        tool(d, "spawn", name="job", prompt="run", environment="managed")
        with long_waits(d):
            ready = tool(d, "wait", names=["job"], timeout=30)["structuredContent"]["ready"]
        assert releases == [{"job": binding}]
        assert attempts == [1, 1] and ready[0]["status"] == "completed"
    finally:
        d.close()


@pytest.mark.parametrize("receipt", ["pending", "confirmed"])
def test_t03_retry_retirement_receipt_without_second_archive(tmp_path, managed, monkeypatch, receipt):
    from test_cloud_env import computers_backend
    from test_cloud_review import FILES, block_rpc

    managed.backend = computers_backend({"environment_id": "pc-env"})
    d = server(tmp_path, managed, result_root=tmp_path)
    team = d.team
    entered, release = block_rpc(monkeypatch, managed.asb, "WriteFile")
    saved = team._save
    failed = threading.Event()

    def persist(row):
        if (row.get("released") or {}).get("remote_archive") == receipt and not failed.is_set():
            failed.set()
            raise PermissionError("temporary sharing violation")
        saved(row)

    monkeypatch.setattr(team, "_save", persist)
    monkeypatch.setattr(agents, "CONTAINER_STOP_WAIT_S", 0.05)
    try:
        tool(d, "spawn", name="ci", environment="managed", prompt="run", files=FILES)
        assert entered.wait(5)
        tool(d, "send", name="ci", message="next", interrupt=True, timeout_s=1)
        assert tool(d, "wait", names=["ci"], timeout=2)["structuredContent"]["ready"]
        with team.lock:
            retire = next(iter(team._retirements.values()))
        assert tool(d, "close", name="ci")["structuredContent"]["status"] == "cleanup_pending"
        release.set()
        retire.join(5)
        assert failed.is_set() and not retire.is_alive()
        row = team._load(team._path("ci"))
        assert row["released"]["remote_archive"] == "confirmed"
        assert tool(d, "close", name="ci")["structuredContent"]["status"] == "closed"
        assert len(managed.asb.archived) == 1
    finally:
        release.set()
        d.close()


def test_t08_shared_backend_refuses_member_interrupt_before_enqueue(tmp_path, monkeypatch):
    d = server(tmp_path, codex_bundle())
    entered, release = threading.Event(), threading.Event()

    def unavailable(*args, **kwargs):
        from dot_bridge.worker_plane import WorkerUnavailable

        raise WorkerUnavailable("No source", [])

    def shared(*args):
        entered.set()
        assert release.wait(5)
        return "answers", {}, {}, {"a": "one", "b": "two"}

    # Exercise the actual transition from isolated direct workers to the shared room.
    monkeypatch.setattr(agents, "run_dot_workers", unavailable)
    monkeypatch.setattr(agents, "run_dots", shared)
    try:
        tasks = [{"name": n, "prompt": n} for n in ("a", "b")]
        assert not tool(d, "spawn", name="pair", assignments=tasks)["isError"]
        assert entered.wait(3)
        response = tool(d, "send", name="a", message="replace", request_key="replace", interrupt=True)
        assert response["isError"] and response["structuredContent"]["code"] == "busy"
        with d.team.lock:
            assert not d.team.jobs["pair", 1][0].is_set()
            assert not d.team.pending
            assert "replace" not in d.team._load(d.team._path("pair"))["requests"]
    finally:
        release.set()
        d.close()
