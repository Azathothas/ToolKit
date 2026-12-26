# SPDX-License-Identifier: 0BSD
"""HTTP MCP on a real loopback socket with scripted Dot workers."""

import hashlib
import json
import logging
import threading
import time
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import TOKEN, sse_events
from test_qa_blind_fixes import make_bundle, write_catalog
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge.agent_spec import worker_tool
from dot_bridge.errors import BridgeError
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile
from dot_bridge.result_files import ResultFileError, client_files


def rpc(method, **params):
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}


def call(client, tool, **args):
    reply = client.post("/mcp", json=rpc("tools/call", name=worker_tool(tool), arguments=args))
    return reply.json()["result"]["structuredContent"]


@pytest.fixture
def remote(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    bundle = make_bundle(FakeAsb())
    write_catalog(
        tmp_path,
        [{"slug": "gpt-6.2-astra", "default_reasoning_level": "low", "supported_reasoning_levels": ["low", "xhigh"]}],
    )
    dispatcher = McpDispatcher(
        resolve_profile(codex_home=tmp_path),
        tool_set="workers",
        default_effort="xhigh",
        client_factory=lambda _: bundle,
    )
    config = HttpGatewayConfig(
        port=0,
        principals=parse_token_specs([TOKEN, "another-token"]),
        log_file=tmp_path / "access.jsonl",
        max_body_bytes=1024,
    )
    server = create_http_server(dispatcher, config)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{server.server_port}",
            timeout=8,
            trust_env=False,
            headers={"Authorization": "Bearer " + TOKEN},
        ) as client:
            yield client, dispatcher, bundle.asb
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        dispatcher.close()


def initialize(client, name):
    reply = client.post("/mcp", json=rpc("initialize", clientInfo={"name": name, "version": "1.2"}))
    assert "write locally" in reply.json()["result"]["instructions"]
    return reply.headers["Mcp-Session-Id"]


def test_remote_sessions_owners_and_defaults(remote, tmp_path):
    client, dispatcher, _ = remote
    first = initialize(client, "alpha")
    second = initialize(client, "beta")
    assert first != second
    for name, session in (("alpha", first), ("beta", second)):
        client.headers["Mcp-Session-Id"] = session
        row = call(client, "spawn", name=name, prompt="answer")
        assert row["owner_host"] == name + "/1.2"
        assert row["effort"] == "xhigh"
        assert call(client, "wait", names=[name], timeout=4)["ready"]
    assert call(client, "result", name="alpha")["text"]
    assert call(client, "adopt", name="alpha")["owner_host"] == "beta/1.2"
    assert call(client, "close", name="alpha")["status"] == "closed"
    assert dispatcher.team.host == "unknown"
    cap = call(client, "capabilities")
    assert cap["defaults"]["effort"] == {"value": "xhigh", "source": "server --default-effort"}
    assert cap["models"][0]["catalog_effort_hint"] == "low"
    assert "client-side" in cap["result_root"]
    client.headers["Authorization"] = "Bearer another-token"
    request = rpc("tools/call", name="worker_spawn", arguments={"name": "other", "prompt": "private prompt"})
    refused = client.post("/mcp", json=request)
    assert refused.status_code == 404 and refused.json()["error"]["code"] == "session_not_found"
    del client.headers["Mcp-Session-Id"]
    assert call(client, "spawn", name="other", prompt="private prompt")["owner_host"] == "unknown"
    assert call(client, "wait", names=["other"], timeout=4)["ready"]
    log = (tmp_path / "access.jsonl").read_text(encoding="utf-8")
    assert all(json.loads(line)["path"] == "/mcp" for line in log.splitlines())
    assert log and all(
        value not in log for value in (first, second, TOKEN, "another-token", "private prompt", "alpha", "beta")
    )


def test_remote_files_and_explicit_server_root(remote, tmp_path):
    client, dispatcher, asb = remote
    content = "h\u00e9llo\r\n" * 1100
    answer = f"=== FILE: sub/a.txt ===\n{content}=== END FILE ===\n=== FILE: b ===\nB\n=== END FILE ==="
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=answer),
        done(thread, turn),
    ]
    request = dict(rpc("tools/list"), id="r" * 64)
    reply = client.post("/mcp", json=request)
    assert len(reply.content) < 8192 and reply.json()["id"] == request["id"]
    listing = reply.json()["result"]["tools"]
    request["params"]["_meta"] = {"progressToken": "listing"}
    stream = client.post("/mcp", json=request, headers={"Accept": "text/event-stream"})
    assert len(stream.content) < 8192 and sse_events(stream.text)[-1] == reply.json()
    description = next(t["description"] for t in listing if t["name"] == "worker_result")
    assert "file_output_disabled" in description and "content" in description
    call(client, "spawn", name="build", assignments=[{"name": "impl", "prompt": "emit files"}])
    # Observe completion without consuming the shared inbox before the zero-time SSE wait.
    deadline = time.monotonic() + 4
    while call(client, "list")["agents"][0]["status"] != "completed":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    request = rpc("tools/call", name="worker_wait", arguments={"timeout": 0}, _meta={"progressToken": "files"})
    frames = sse_events(client.post("/mcp", json=request, headers={"Accept": "text/event-stream"}).text)
    assert frames[-2]["params"] == {"progressToken": "files", "progress": 1, "message": "impl completed"}
    assert frames[-1]["result"]["structuredContent"]["ready"]
    assert not call(client, "wait", names=["impl"], timeout=0)["ready"]
    args = {"name": "impl", "extract_files": True, "dest": "out"}
    result = call(client, "result", **args)
    assert "written" not in result and result["batch"] == "build"
    data = content.encode()
    assert result["files"][0] == {
        "path": "out/sub/a.txt",
        "content": content,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "source_span": {"name": "impl", "start": answer.index(content), "end": answer.index(content) + len(content)},
    }
    assert result["files"][1]["content"] == "B\n"
    assert not (tmp_path / "out").exists()
    error = call(client, "result", name="impl", save_to="all")
    assert error["error_code"] == "file_output_disabled" and "--mcp-result-root" in error["error"]
    assert call(client, "result", **{**args, "dest": "../escape"})["code"] == "result_file_refused"
    dispatcher.team.result_root = tmp_path
    assert call(client, "result", **args)["written"][0]["bytes"] == len(data)
    assert (tmp_path / "out/sub/a.txt").read_bytes() == data
    assert call(client, "result", **args)["code"] == "result_file_refused"
    assert call(client, "result", name="impl", save_to="../outside")["code"] == "result_file_refused"


@pytest.mark.parametrize("paths", [["../bad"], [".git/index"], ["a", "A"], ["a", "A/b"], ["COM1"]])
def test_client_paths_are_checked_as_a_set(paths):
    with pytest.raises(ResultFileError):
        client_files([(p, "data") for p in paths])


def test_client_size_cap_counts_combined_utf8_bytes():
    files = [("a", "\u00e9" * 524288)]
    assert client_files(files)[0]["bytes"] == 1048576
    with pytest.raises(ResultFileError, match="1 MiB"):
        client_files([*files, ("b", "x")])


def test_wait_stream_delivers_both_assignments_before_completion(remote):
    client, _, asb = remote
    asb.script = lambda *_: []
    call(client, "spawn", name="pair", assignments=[{"name": n, "prompt": "test"} for n in ("impl", "check")])
    request = rpc("tools/call", name="worker_wait", arguments={"timeout": 6}, _meta={"progressToken": 0})
    with client.stream(
        "POST", "/mcp", json=request, headers={"Accept": "application/json, text/event-stream"}
    ) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = (json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: "))
        seen = set()
        progress = 0
        try:
            while seen != {"impl", "check"}:
                event = next(frames)
                assert event["method"] == "notifications/progress"
                params = event["params"]
                assert params["progressToken"] == 0 and params["progress"] > progress
                progress = params["progress"]
                if "status running" in params["message"]:
                    seen.add(params["message"].split()[0])
        finally:
            for turn in asb.added:
                thread, tid = turn["thread"], turn["turn"]
                asb.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId=tid, delta="ok"))
                asb.feed(thread).put(done(thread, tid))
        final = list(frames)[-1]
        assert final["id"] == 7 and final["result"]["structuredContent"]["ready"][0]["status"] == "completed"
    for accept in ("application/json", "text/event-stream;q=0"):
        assert client.post("/mcp", json=request, headers={"Accept": accept}).json()["id"] == 7
    request["params"].pop("_meta")
    assert client.post("/mcp", json=request, headers={"Accept": "text/event-stream"}).json()["id"] == 7


def test_unknown_and_early_replies_deliver_json_on_windows(remote):
    client, _, _ = remote
    for _ in range(60):
        reply = client.post("/v1/responses/compact", json={"input": "x"})
        assert reply.status_code == 404 and reply.json()["error"]["code"] == "route_not_found"
        oversized = client.post("/mcp", content=b"x" * 65536)
        assert oversized.status_code == 413 and oversized.json()["error"]["code"] == "payload_too_large"
    reply = client.post("/mcp", content=iter([b"x" * 1024]))
    assert reply.status_code == 400 and reply.json()["error"]["code"] == "unsupported_transfer_encoding"
    client.headers.pop("Authorization")
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp", "/x"):
        assert client.get(path).status_code == 404
    assert client.get("/v1/models").status_code == 401
    for headers, status in (({}, 401), ({"Origin": "https://example.org"}, 403), ({"Host": "bad.test"}, 403)):
        reply = client.post("/mcp", content=b"x" * 65536, headers=headers)
        assert reply.status_code == status and reply.json()["error"]


def test_parentless_seed_is_quiet_only_after_a_clean_empty_scan(tmp_path, caplog, monkeypatch):
    asb = FakeAsb()
    backend = FakeBackend([])
    pool = make_pool(tmp_path, backend, asb, fork_seed="prewarm")

    def run(prompt, *, thread_id, **kwargs):
        asb.turns[thread_id] = 1
        return Mock(status="completed")

    asb.run_turn = run
    try:
        source = pool._sources_or_fail("m")
        caplog.set_level(logging.DEBUG, logger="dot_bridge.worker_plane")
        assert pool.discover_sources(refresh=True) == source
        assert not pool.last_scan["degraded"]
        assert "parentless prewarm seed" in caplog.text and "discovery degraded" not in caplog.text
        cache = pool.root / "sources.json"
        data = json.loads(cache.read_text())
        data["sources"][0].pop("prewarm_seed")
        cache.write_text(json.dumps(data))
        assert pool.discover_sources(refresh=True)[0].thread_id == source[0].thread_id
        assert not pool.last_scan["degraded"]
        monkeypatch.setattr(pool, "_scan_sources", Mock(side_effect=BridgeError("failed")))
        assert pool.discover_sources(refresh=True)[0].thread_id == source[0].thread_id
        assert pool.last_scan["degraded"]
        assert any("discovery degraded" in r.message and r.levelno == logging.WARNING for r in caplog.records)
    finally:
        pool.close()


def test_serve_uses_managed_access_log_unless_overridden(tmp_path, monkeypatch):
    from dot_bridge import cli

    create = Mock()
    monkeypatch.setattr(cli, "create_http_server", create)
    argv = ["--codex-home", str(tmp_path), "serve", "--token", TOKEN]
    assert cli.main(argv) == 0
    assert create.call_args.args[1].log_file == tmp_path / ".dot_bridge" / "gateway-access.jsonl"
    path = tmp_path / "custom.jsonl"
    assert cli.main([*argv, "--log-file", str(path)]) == 0
    assert create.call_args.args[1].log_file == path


def test_http_diagnostics_use_the_request_principal(remote):
    from dot_bridge.mcp_stdio import CallContext

    _, dispatcher, _ = remote
    for principal, session in (("first", "1"), ("second", "2"), ("first", "3")):
        ctx = CallContext(
            None,
            None,
            threading.Event(),
            Mock(),
            dispatcher.profile_ctx,
            http_client=("client", "1"),
            scope=json.dumps([principal, session]),
        )
        team = dispatcher._agent_team(ctx, inspect_only=True)
        assert team.http_principal == hashlib.sha256(principal.encode()).hexdigest()


def test_capability_refresh_pool_closes_with_dispatcher(remote, monkeypatch):
    from dot_bridge import model_health, worker_plane

    client, dispatcher, _ = remote
    pool = Mock()
    dispatcher.team.pool_factory = lambda _: pool
    monkeypatch.setattr(model_health, "due_check", lambda _: "model")
    monkeypatch.setattr(worker_plane, "recheck_model", lambda active: {"outcome": "postponed"})
    report = call(client, "capabilities", refresh=True)
    assert "backends" in report
    assert any(team._pool is pool for team in dispatcher._http_diagnostics.values())
    dispatcher.close()
    pool.close.assert_called_once_with(keep_adoptable=True)


@pytest.mark.parametrize("action", ["spawn", "send"])
def test_remote_policy_refusal(remote, action):
    client, _, service = remote
    client.headers["Mcp-Session-Id"] = initialize(client, "test")
    if action == "send":
        call(client, "spawn", name="job", prompt="setup")
        call(client, "wait", names=["job"], timeout=4)
    before = len(service.added)
    service.script = lambda t, u, _: [
        notif(
            "error", threadId=t, turnId=u, willRetry=False, error={"code": "cyber_policy", "message": "service reason"}
        )
    ]
    call(client, action, name="job", **({"prompt": "test"} if action == "spawn" else {"message": "test"}))
    waited = call(client, "wait", names=["job"], timeout=4)
    page = call(client, "result", name="job")
    for view in (waited, waited["ready"][0], page):
        assert view["outcome"] == "refused" and view["retry_safe"] is False
        assert not view.get("retry_call")
    assert "service reason" in page["error"] and len(service.added) == before + 1
