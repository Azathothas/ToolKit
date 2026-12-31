# SPDX-License-Identifier: 0BSD
import json
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest
import tomli_w
from fault_harness import Burst, client, initialize, recover
from provider_harness import TOKEN, Harness
from test_agent_tools import call
from test_provider_bridge import completed

from dot_bridge import dot_limits, install_mcp, upstream
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import BridgeError, UsageLimitExceededError
from dot_bridge.provider_bridge import RequestDefaults, developer_instructions, parse_request

BODY = {"model": "gpt-6.3-astra", "input": "question", "stream": True, "prompt_cache_key": "cache"}
HEADERS = {"session-id": "session", "thread-id": "thread", "x-codex-turn-metadata": json.dumps({"turn_id": "first"})}
PATH = "/v1/responses"


def child(kind, root):
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("fault_harness.py")), kind, str(root)],
        stdout=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize("finished", [True, False])
def test_killed_after_delta(tmp_path, finished):
    with child("gateway", tmp_path) as process:
        url = process.stdout.readline().strip()
        with httpx.stream(
            "POST", url + PATH, json=BODY, headers={**HEADERS, "Authorization": "Bearer " + TOKEN}, timeout=60
        ) as response:
            lines = response.iter_lines()
            original_id = json.loads(next(line[6:] for line in lines if line.startswith("data: ")))["response"]["id"]
            assert any("response.output_text.delta" in line for line in lines)
            (tmp_path / "delta-seen").touch()
        assert process.wait(60) == 42
    h = Harness(tmp_path)
    try:
        recover(h, finished)
        response = h.post(PATH, BODY, HEADERS)
        assert completed(response)["output_text"] == "first second"
        assert completed(response)["id"] == original_id
        assert (tmp_path / "submissions").read_text() == "accepted\n"
        assert not h.asb.added
        h.restart()
        duplicate = h.post(PATH, BODY, HEADERS)
        assert duplicate.content == response.content
        assert not h.asb.added
        new = {**HEADERS, "x-codex-turn-metadata": json.dumps({"turn_id": "next"})}
        assert h.post(PATH, BODY, new).status_code == 200
        assert len(h.asb.added) == 1
    finally:
        h.stop()


def test_stdio_crash(tmp_path):
    with child("stdio", tmp_path) as process:
        assert process.wait(15) == 42
    for session, mine in [("session-b", False), ("session-a", True)]:
        server = client(tmp_path, Mock())
        try:
            initialize(server, session)
            agents = call(server, "list")["structuredContent"]["agents"]
            if not mine:
                assert agents == []  # Another stdio session cannot enumerate this worker.
            else:
                assert agents[0]["mine"]
                assert call(server, "result", name="worker")["content"][0]["text"] == "durable"
        finally:
            server.close()


def test_direct_and_dispatcher():
    def instructions(names):
        tools = [{"type": "namespace", "name": "functions", "tools": [{"type": "function", "name": n} for n in names]}]
        req = parse_request({**BODY, "tools": tools}, {}, wire="responses", defaults=RequestDefaults())
        return developer_instructions(req)

    code = instructions(["exec", "wait"])
    assert code == instructions(["wait", "exec"])
    assert "tools.local__functions__exec" in code and "tools.exec_command" in code
    assert "never from inside" not in code and "local__functions.exec" not in code
    direct = instructions(["exec_command"])
    assert "local__functions__exec_command" in direct and "Code Mode" not in direct


def test_retry_migration_and_custom_mcp(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        tomli_w.dumps(
            {
                "model_providers": {"dot_bridge": {"request_max_retries": 0}},
                "mcp_servers": {
                    "dot_bridge": dict(
                        install_mcp.build_mcp_server_entry(tmp_path),
                        env={"KEEP": "private"},
                        enabled=False,
                        extra={"nested": "kept"},
                    )
                },
            }
        )
    )
    for changed in (True, False):
        assert install_mcp.update_codex_provider_config(tmp_path)["changed"] == changed
        plan = install_mcp.update_codex_config(tmp_path, tool_set="full")
        assert plan["changed"] == changed and "private" not in str(plan)
    config = tomllib.loads(path.read_text())
    entry = config["model_providers"]["dot_bridge"]
    assert (
        entry["request_max_retries"] == 0
        and entry["stream_max_retries"] == 6
        and entry["stream_idle_timeout_ms"] == 90000
    )
    mcp = config["mcp_servers"]["dot_bridge"]
    assert mcp["extra"]["nested"] == "kept" and not mcp["enabled"] and mcp["env"] == {"KEEP": "private"}


def test_burst_and_outage(tmp_path, monkeypatch):
    script = Burst(503, 429, httpx.ReadError("reset"), 0.01, *([503] * 12))
    with httpx.Client(transport=httpx.MockTransport(script)) as transport:
        api = DotsBackendClient(
            SimpleNamespace(codex_home=tmp_path), http_client=transport, max_retries=3, sleep_fn=lambda _: None
        )
        monkeypatch.setattr(api, "_headers", lambda **kw: ({}, None))
        assert api.request_json("GET", "/test")["ok"]
        for _ in range(3):
            with pytest.raises(BridgeError):
                api.request_json("GET", "/test")
        assert upstream.circuits(tmp_path)["rest"]["state"] == "open"
        with pytest.raises(BridgeError) as exc:
            api.request_json("GET", "/test")
        assert exc.value.code == "upstream_unavailable" and script.calls == 16


def test_limit_queue(tmp_path):
    h = Harness(tmp_path, fallback_plane="none")
    try:
        original = h.asb.add_user_message

        def admit(*args, **kwargs):
            if not getattr(admit, "seen", False):
                admit.seen = True
                raise UsageLimitExceededError("busy")
            return original(*args, **kwargs)

        h.asb.add_user_message = admit
        assert completed(h.post(PATH, BODY, HEADERS))["output_text"] == "echo:question"
        assert len(h.asb.added) == 1
    finally:
        h.stop()


def test_limit_evidence(tmp_path):
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(tmp_path)
    note = "About six hours. Display only."
    dot_limits.remember(tmp_path, "orbit_daily_limit", note)
    dot_limits.remember(tmp_path, "dot_worker_limit", "Try again at 12:13 PM.", structured="USAGE_LIMIT_EXCEEDED")
    ledger.record_turn(profile="a", plane="room", status="completed", server_notice="orbit_daily_limit")
    row = ledger.record_turn(profile="a", plane="worker", status="failed", error_code="dot_worker_limit")
    data = dot_limits.snapshot(tmp_path)
    assert row["error_detail"] == "dot_worker_limit"
    assert data["planes"]["room"]["notice"] == note
    assert data["planes"]["worker"]["reset_hint"] == "Try again at 12:13 PM"
    assert not data["verified_block"] and data["limit_type"] == "orbit_daily_limit"
    assert dot_limits.snapshot(tmp_path / "other")["state"] == "unknown"
    assert dot_limits.snapshot(tmp_path, now=time.time() + 90000)["state"] == "unknown"
    ledger.record_turn(profile="a", plane="worker", status="completed")
    assert dot_limits.snapshot(tmp_path)["planes"]["worker"]["state"] == "served"


def test_supervisor_crash_loop_and_drain(tmp_path, monkeypatch):
    from dot_bridge import gateway
    from dot_bridge.windows_console import BACKGROUND

    calls = []

    def spawn(cmd, stdin, **options):
        assert options == BACKGROUND
        calls.append(cmd)
        return subprocess_stub

    subprocess_stub = MagicMock()
    subprocess_stub.__enter__.return_value.wait.return_value = 42
    monkeypatch.setattr(gateway.subprocess, "Popen", spawn)
    sleeps = []
    monkeypatch.setattr(gateway.time, "sleep", sleeps.append)
    assert gateway._supervise(tmp_path, "instance", []) == 42
    assert len(calls) == 5 and sleeps == [0.2, 0.4, 0.8, 1.6]
    (tmp_path / "gateway-update-instance.draining").touch()
    assert gateway._supervise(tmp_path, "instance", []) == 0
    assert len(calls) == 5


def test_ambiguous_submission_not_reissued(tmp_path):
    from dot_bridge.errors import AsbRpcError

    h = Harness(tmp_path)
    try:
        h.asb.add_user_message = Mock(side_effect=AsbRpcError("lost response", status_code=504))
        assert h.post(PATH, BODY, HEADERS).status_code == 504
        assert h.post(PATH, BODY, HEADERS).status_code == 503
        assert h.asb.add_user_message.call_count == 1
    finally:
        h.stop()


def test_supervised_process_recovers_without_token_call(tmp_path, monkeypatch):
    from dot_bridge import gateway

    from test_gateway_restart import worker_startup

    worker_startup(
        tmp_path,
        monkeypatch,
        "    from dot_bridge import cli, gateway\n"
        "    cli.main = lambda argv: int(gateway.GatewayActivity('scratch').snapshot()['crash_count'] != 1)\n",
    )
    real_popen = subprocess.Popen
    attempts = []

    def launch(cmd, **kwargs):
        attempts.append(int(cmd[4]))
        if not int(cmd[4]):
            # Simulate a hard listener crash before normal cleanup can run.
            cmd[3] = "import os; os._exit(42)"
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr(gateway.subprocess, "Popen", launch)
    code = gateway._child(["--codex-home", str(tmp_path), "--instance", "a" * 32, "--"])
    assert code == 0 and attempts == [0, 1]


def test_generic_throttle_is_distinct_from_daily():
    from dot_bridge.asb import _unwrap_asb_error

    assert _unwrap_asb_error("test", 429, {"message": "slow down"}).code == "rate_limit_exceeded"
    assert _unwrap_asb_error("test", 200, {"message": "usage limit reached"}).code == "asb_rpc_error"
    error = {
        "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"},
        "message": "Try again at 12:13 PM.",
    }
    assert _unwrap_asb_error("test", 200, error).code == "usage_limit_exceeded"


def test_real_stream_reset_does_not_cancel(tmp_path):
    import threading

    from test_worker_plane import done, notif

    h = Harness(tmp_path)
    try:
        h.asb.script = lambda tid, turn, text: [
            notif("itemAgentMessageDelta", threadId=tid, turnId=turn, delta="first")
        ]
        with httpx.stream(
            "POST", h.base + PATH, json=BODY, headers={**HEADERS, "Authorization": "Bearer " + TOKEN}
        ) as response:
            assert any("response.output_text.delta" in line for line in response.iter_lines())
        added = h.asb.added[-1]

        def finish():
            feed = h.asb.feed(added["thread"])
            feed.put(notif("itemAgentMessageDelta", threadId=added["thread"], turnId=added["turn"], delta=" second"))
            feed.put(done(added["thread"], added["turn"]))

        timer = threading.Timer(0.4, finish)
        timer.start()
        assert completed(h.post(PATH, BODY, HEADERS))["output_text"] == "first second"
        timer.join()
        assert len(h.asb.added) == 1 and not h.asb.interrupts
    finally:
        h.stop()


def test_queue_release_order_and_deadline():
    import threading

    from dot_bridge.replay import WorkerQueue

    queue = WorkerQueue()
    ran = []

    def attempt(index):
        with queue.slot(time.monotonic() + 3, None) as available:
            if available:
                ran.append(index)

    tasks = []
    for index in range(3):
        task = threading.Thread(target=attempt, args=(index,))
        task.start()
        tasks.append(task)
        until = time.monotonic() + 1
        while len(queue.waiting) <= index and time.monotonic() < until:
            time.sleep(0.002)
    queue.released()
    for task in tasks:
        task.join(4)
    assert ran == [0, 1, 2]
    with queue.slot(time.monotonic() + 0.01, 30) as available:
        assert not available
    assert not queue.waiting


def test_recovery_fit_needs_multiple_daily_cycles(tmp_path):
    from datetime import UTC, datetime

    now = time.time()
    rows = []

    def event(at, ok):
        return dict(
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
            status="completed" if ok else "failed",
            error_code=None if ok else "dot_worker_limit",
            plane="worker",
        )

    for day in (3, 2, 1):
        base = now - day * 86400 + 3600
        rows.extend([event(base - 100, False), event(base + 100, True)])
    rows.append(event(now - 120, False))
    worker = dot_limits.snapshot(tmp_path, records=rows, now=now)["planes"]["worker"]
    assert worker["confidence"] == "low"
    assert abs(datetime.fromisoformat(worker["estimated_reset_at"]).timestamp() - now - 3600) < 1
    assert worker["reset_at"] is None


def test_unconfirmed_tool_reply_never_reissues(tmp_path):
    from test_provider_bridge import codex_turn_script, fixture, follow_up

    from dot_bridge.errors import AsbRpcError

    h = Harness(tmp_path)
    try:
        codex_turn_script(h.asb)
        cap = fixture("codex_turn_request.json")
        first = completed(h.post(PATH, cap["body"], cap["headers"]))
        follow = follow_up(cap["body"], first["output"][-1], "private result")
        h.asb.respond_server_request = Mock(side_effect=AsbRpcError("reset", status_code=504))
        for _ in range(2):
            assert h.post(PATH, follow, cap["headers"]).status_code == 503
        assert h.asb.respond_server_request.call_count == 1
        assert len(h.asb.added) == 1
    finally:
        h.stop()
