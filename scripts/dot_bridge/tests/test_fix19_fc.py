# SPDX-License-Identifier: 0BSD
"""Offline regression tests for the FC transport, account and result boundaries."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from provider_harness import Harness
from test_agent_tools import long_waits
from test_export_labels import GOOD, _failing
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_upstream_errors import full as full

from dot_bridge import cli, dot_limits, errors, hedge, mcp_stdio, reference, registry, wire
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.asb import RPC_METHODS, _unwrap_asb_error
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import AsbRpcError, BackendError, BridgeError, CloudEnvOfflineError
from dot_bridge.profiles import resolve_profile
from dot_bridge.redaction import tool_error


@pytest.mark.parametrize(
    ("rpc", "status", "code", "retry"),
    [
        ("ALREADY_EXISTS", 409, "conflict", False),
        (6, 409, "conflict", False),
        ("not_found", 404, "not_found", False),
        ("INVALID_ARGUMENT", 400, "validation_error", False),
        ("UNAVAILABLE", 503, "asb_rpc_error", True),
        (14, 503, "asb_rpc_error", True),
        ("DEADLINE_EXCEEDED", 504, "asb_rpc_error", True),
        ("RESOURCE_EXHAUSTED", 429, "asb_rpc_error", True),
    ],
)
def test_rpc_outcome_preserves_transport(rpc, status, code, retry):
    exc = AsbRpcError("private", rpc_code=rpc, status_code=200)
    out = tool_error("env_status", errors.classify_upstream(exc))
    assert out["code"] == code and out["retryable"] is retry
    assert out["status_code"] == status and out["transport_status_code"] == 200
    assert "private" not in out["error"]
    ambiguous = AsbRpcError("private", rpc_code=rpc, status_code=502)
    assert errors.classify_upstream(ambiguous) is ambiguous
    assert errors.upstream_retryable(ambiguous)


@pytest.mark.parametrize(("status", "word"), [(405, "method"), (413, "size"), (415, "format"), (451, "request")])
def test_permanent_client_guidance(status, word):
    exc = BackendError("private", status_code=status, retry_after=2)
    typed = errors.classify_upstream(exc)
    out = tool_error("dot_start_thread", typed)
    assert out["status_code"] == status and not out["retryable"]
    assert word in out["error"].lower() and "retry" not in out["error"].lower()
    assert "private" not in out["error"] and "retry_after_s" not in out
    assert errors.classify_upstream(typed) is typed


@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_one_http_status(full, status):
    call, backend = full
    backend.get_dot_by_thread = Mock(side_effect=BackendError("private", status_code=status))
    reply = call("dot_threads", thread_id="missing")
    assert reply["content"][0]["text"].count(f"HTTP {status}") == 1
    assert reply["structuredContent"]["status_code"] == status


@pytest.mark.parametrize("status", [405, 408, 413, 422, 429])
def test_early_response_matches_generation_log(tmp_path, monkeypatch, status):
    h = Harness(tmp_path)
    try:
        monkeypatch.setattr(hedge._Race, "early_failure", lambda self: BackendError("failed", status_code=status))
        response = h.post("/v1/responses", {"model": "gpt-6.2-sol", "input": "check"})
        log = h.log(1)[0]
        assert response.status_code == log["status"] == status
        assert response.json()["error"]["code"] == log["error_code"]
        assert (response.headers.get("x-should-retry") == "false") == (status not in (408, 429))
    finally:
        h.stop()


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("env_status", {}),
        ("env_read", {"path": "file"}),
        ("env_write", {"path": "file", "text": "data"}),
        ("env_exec", {"argv": ["echo"]}),
    ],
)
def test_workspace_diagnosis(full, monkeypatch, name, args):
    call, backend = full
    probe = backend.environment_status = Mock(return_value={"status": "offline"})
    access = Mock(side_effect=BackendError("bad", status_code=422, details={"server_detail": "wrong field"}))
    monkeypatch.setattr(mcp_stdio, "_env_access", access)

    def run():
        return call(name, target="dot-workspace", **args)["structuredContent"]

    invalid = run()
    assert invalid["error_code"] == "validation_error" and "wrong field" in invalid["error"]
    access.side_effect = AsbRpcError("bad", status_code=200, rpc_code="ALREADY_EXISTS")
    assert run()["error_code"] == "conflict"
    probe.assert_not_called()
    for exc in (CloudEnvOfflineError("offline"), BackendError("ambiguous", status_code=503)):
        access.side_effect = exc
        offline = run()
        assert offline["code"] == "workspace_offline" and not offline["retryable"]
        assert registry.failure_for("workspace_offline").recovery in offline["error"]
        assert "Wait until dot_cloud_computer_status reports connected. Retry the original call." in offline["error"]
    probe.return_value = {"status": "connecting"}
    access.side_effect = CloudEnvOfflineError("offline")
    assert run()["code"] == "cloud_env_connecting"


def test_plugin_service_scope(full):
    call, backend = full
    backend.list_plugins = Mock(side_effect=BackendError("missing", status_code=404))
    assert call("dot_plugins", dot="Main")["structuredContent"]["code"] == "not_found"
    client = DotsBackendClient.__new__(DotsBackendClient)
    client.resolve_dot = backend.resolve_dot
    client.request_json = Mock(side_effect=BackendError("missing", status_code=404))
    with pytest.raises(BridgeError) as bad:
        client.list_plugins(dot_name="invalid")
    assert bad.value.code == "unknown_id"
    client.request_json.assert_not_called()
    with pytest.raises(BridgeError) as missing:
        client.list_plugins(dot_name="Main")
    assert errors.classify_upstream(missing.value, {"dot": "Main"}).code == "not_found"


def test_plugin_page_chain():
    client = DotsBackendClient.__new__(DotsBackendClient)
    page = [{"name": "example"}] * 100
    client.request_json = Mock(
        side_effect=[
            {"plugins": [], "pagination": {"next_page_token": "start"}},
            *[{"plugins": page, "pagination": {"next_page_token": str(i)}} for i in range(10)],
            {"plugins": [{"name": "last"}]},
        ]
    )
    result = client.list_plugins()
    assert result["count"] == 1001 and result["plugins"][-1]["name"] == "last"


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"plugins": "oops"},
        {"plugins": [None]},
        {"plugins": [{}]},
        {"plugins": [], "pagination": []},
        {"plugins": [], "pagination": {"next_page_token": 42}},
        {"plugins": [{"name": "one"}], "pagination": {"next_page_token": "same"}},
    ],
)
def test_invalid_plugin_page(bad):
    client = DotsBackendClient.__new__(DotsBackendClient)
    client.request_json = Mock(
        side_effect=[{"plugins": [{"name": "one"}], "pagination": {"next_page_token": "same"}}, bad]
    )
    with pytest.raises(BridgeError) as invalid:
        client.list_plugins()
    assert "dot_plugins" in tool_error("dot_plugins", invalid.value)["error"]


def test_account_route_and_help(capsys):
    route = wire.default_value("backend.paths")["installed_plugins"]
    assert [path for method, path, _ in reference.OUTBOUND if "plugins/installed" in path] == [route]
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["dot", "plugins", "--help"])
    help_text = capsys.readouterr().out.lower()
    assert "account" in help_text and "validate" in help_text


def test_automation_payload(tmp_path):
    d = mcp_stdio.McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full")
    try:
        desc = d._tools["dot_automation_action"].properties["payload"]["description"]
        assert "remove" in desc and "set_status" in desc and "id" in desc and "Check any field details" in desc
        assert d.enable_destructive_tools
    finally:
        d.close()


def test_mutation_recovery(tmp_path):
    d = mcp_stdio.McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full", enable_destructive_tools=False)
    try:
        for client, flag in [(None, "--disable-destructive-tools"), (("test", ""), "--enable-destructive-tools")]:
            reply = d.handle_message(
                {"id": 1, "method": "tools/call", "params": {"name": "env_start"}}, http_client=client
            )["result"]
            text = reply["content"][0]["text"]
            assert reply["isError"] and flag in text and text == reply["structuredContent"]["error"]
            if client:
                assert "operator" in text and "full" in text and "dot_bridge" not in text
                parsed = cli._build_parser().parse_args(["serve", "--mcp-tool-set", "full", flag])
                assert parsed.mcp_tool_set == "full" and parsed.enable_destructive_tools
            else:
                command = text.split("`")[1].split()[1:]
                parsed = cli._build_parser().parse_args(command)
                assert parsed.tool_set == "full" and not parsed.disable_destructive_tools
    finally:
        d.close()


def test_failed_solo_delivery_and_replay(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = _failing()
    args = dict(name="solo", prompt="fail", request_key="once")
    tool(d, "spawn", **args)
    with long_waits(d):
        failed = tool(d, "wait", names=["solo"], timeout=30)
    assert failed["structuredContent"]["ready"][0]["status"] == "failed"
    assert not failed["isError"] and mcp_stdio.delivers(failed)
    assert failed["structuredContent"]["outcome"] == "worker_failure"
    assert not tool(d, "wait", names=["solo"], timeout=0)["structuredContent"]["ready"]
    assert not tool(d, "result", name="solo")["isError"]
    assert not tool(d, "spawn", **args)["isError"]
    assert not tool(d, "list")["isError"]


def test_mixed_answer_and_exports(dispatcher, tmp_path):
    d, bundle = dispatcher

    def script(thread, turn, text):
        return (_failing() if text == "bad" else respond(GOOD))(thread, turn, text)

    bundle.asb.script = script
    tool(d, "spawn", name="pair", assignments=[dict(name=n, prompt=n) for n in ("good", "bad")])
    finish_batch(d, "pair")
    with long_waits(d):
        wait = tool(d, "wait", names=["pair"], timeout=30, all=True)
    assert wait["structuredContent"]["ready"][0]["status"] == "partial_failure"
    assert not wait["isError"]
    assert not tool(d, "result", name="bad")["isError"]
    refused = tool(d, "result", name="pair", save_to="blocked")
    assert refused["isError"] and not mcp_stdio.delivers(refused)
    for args, path in [({"save_to": "draft"}, "draft"), ({"extract_files": True}, "ok.txt")]:
        saved = tool(d, "result", name="pair", allow_partial=True, **args)
        assert not saved["isError"] and (tmp_path / path).exists()
        assert saved["structuredContent"]["failed_members"] and saved["structuredContent"]["partial"]


def test_failure_rule():
    failure = {"status": "failed", "error_code": "worker_failed", "error": "failed", "text": "failed"}
    assert not mcp_stdio._reports_failure("worker_send", dict(failure, replayed=True))
    assert not mcp_stdio._reports_failure("worker_wait", {"ready": [failure], "pending": [{}]})
    assert not mcp_stdio._reports_failure("worker_wait", {"ready": [failure, {"status": "completed"}]})
    assert not mcp_stdio._reports_failure("worker_result", dict(failure, partial=True, text="draft"))
    for field in ("saved_artifacts", "written"):
        assert not mcp_stdio._reports_failure("worker_result", dict(failure, failed_members=[{}], **{field: [{}]}))
    assert mcp_stdio.delivers({"isError": True, "structuredContent": failure})


def test_plugin_page_bound():
    client = DotsBackendClient.__new__(DotsBackendClient)
    client.request_json = Mock(
        side_effect=[{"plugins": [{"name": "item"}], "pagination": {"next_page_token": str(i)}} for i in range(1001)]
    )
    with pytest.raises(BridgeError, match="dot_plugins"):
        client.list_plugins()


def test_workspace_typed_offline(full, monkeypatch):
    call, backend = full
    monkeypatch.setattr(mcp_stdio, "_env_access", Mock(side_effect=CloudEnvOfflineError("offline")))
    out = call("env_status", target="dot-workspace")["structuredContent"]
    assert out.get("code") == "workspace_offline"
    backend.status = "connected"
    assert call("env_status", target="dot-workspace")["structuredContent"]["code"] == "cloud_env_offline"


def test_resolved_dot_does_not_mask_resource(full):
    call, _ = full
    out = call("dot_computer_action", environment_id="missing", dot="Main", action="disconnect")["structuredContent"]
    assert "environment_id" in out["error"] and "dot=" not in out["error"]


@pytest.mark.parametrize("bad", [{}, {"items": [None]}, {"items": [], "cursor": "same"}, {"items": [], "cursor": {}}])
def test_invalid_dot_inventory_never_cached(bad):
    client = DotsBackendClient.__new__(DotsBackendClient)
    client._cache = Mock()
    client.request_json = Mock(side_effect=[{"items": [{"id": "example"}], "cursor": "same"}, bad])
    with pytest.raises(BridgeError, match="dot_list"):
        client.list_dots(use_cache=False)
    client._cache.set.assert_not_called()


def test_plugin_more_without_cursor():
    client = DotsBackendClient.__new__(DotsBackendClient)
    client.request_json = Mock(return_value={"plugins": [], "pagination": {"has_more": True}})
    with pytest.raises(BridgeError, match="dot_plugins"):
        client.list_plugins()


def test_workspace_probe_failure_preserves_offline_cause(full, monkeypatch):
    call, backend = full
    backend.environment_status = Mock(side_effect=BackendError("other failure", status_code=503))
    monkeypatch.setattr(mcp_stdio, "_env_access", Mock(side_effect=CloudEnvOfflineError("offline")))
    error = call("env_read", target="dot-workspace", path="x")["structuredContent"]
    assert error["code"] == "cloud_env_offline"
    assert "dot_cloud_computer_status" in error["error"]


def test_refusal_and_partial_content():
    refusal = {"error": "cannot save", "code": "partial_failure", "failed_members": [{}], "partial": True}
    assert mcp_stdio._reports_failure("worker_result", refusal)
    assert not mcp_stdio._reports_failure(
        "worker_result", {"status": "failed", "text": "draft", "error": "draft unavailable"}
    )
    assert not mcp_stdio._reports_failure("worker_result", {"status": "failed", "text": "  "})


def test_unknown_wait_refusal(dispatcher):
    d, _ = dispatcher
    result = tool(d, "wait", names=["missing"], timeout=0)
    assert result["isError"] and not mcp_stdio.delivers(result)
    assert result["structuredContent"]["code"] == "unknown_id"
    assert "Check worker_list" in result["structuredContent"]["error"]


def test_typed_rpc_refusal_keeps_gateway_status(tmp_path, monkeypatch):
    from dot_bridge.asb import AsbInvalidArgumentError

    error = AsbInvalidArgumentError("bad field", rpc_code="INVALID_ARGUMENT", status_code=200)
    assert errors.classify_upstream(error) is error
    h = Harness(tmp_path)
    try:
        monkeypatch.setattr(hedge._Race, "early_failure", lambda self: error)
        response = h.post("/v1/responses", {"model": "gpt-6.2-sol", "input": "check"})
        assert response.status_code == h.log(1)[0]["status"] == 400
        assert response.json()["error"]["code"] == error.code
        assert response.headers.get("x-should-retry") == "false"
    finally:
        h.stop()


def test_field_detail_with_http_prefix(full):
    call, backend = full
    backend.automation_action = Mock(
        side_effect=BackendError("bad", status_code=422, details={"server_detail": "HTTP 422: status must be a string"})
    )
    reply = call("dot_automation_action", action="set_status", payload={})
    text = reply["content"][0]["text"]
    assert text.count("HTTP 422") == 1 and "status must be a string" in text


@pytest.fixture
def limit_clock(monkeypatch):
    now = datetime(2026, 12, 16, 23, 59, 30, tzinfo=UTC).timestamp()
    clock = Mock(return_value=now)
    monkeypatch.setattr(dot_limits, "time", Mock(time=clock))
    monkeypatch.setattr("dot_bridge.analytics._utc_now_iso", lambda: datetime.fromtimestamp(clock(), UTC).isoformat())
    return clock


@pytest.mark.parametrize(
    ("fields", "message", "expected", "delay", "source"),
    [
        ({"code": "dot_worker_limit"}, "Try again at 00:01", "2026-12-17T00:01:00+00:00", 90, "ListTurns"),
        ({"code": "USAGE_LIMIT_EXCEEDED"}, "Try again at 12:00 AM.", "2026-12-17T00:00:00+00:00", 30, "ListTurns"),
        # A zone-less clock more than an hour away is rechecked after one hour (0.1.13).
        (
            {"codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"}},
            "Limit reached. Try again at 12:13 PM.",
            "2026-12-17T00:59:30+00:00",
            3600,
            "bridge recheck",
        ),
    ],
)
def test_listturns_retry(limit_clock, fields, message, expected, delay, source):
    exc = _unwrap_asb_error(RPC_METHODS["LIST_TURNS"], None, {**fields, "message": message})
    assert exc.retry_after == delay
    page = tool_error("worker_spawn", exc)
    assert page["retry_after"] == expected and page["retry_after_source"] == source
    assert page["observed_at"] == "2026-12-16T23:59:30+00:00" and page["age_s"] == 0


@pytest.mark.parametrize(
    ("method", "fields"),
    [
        ("ATTACH", {"codexErrorInfo": "USAGE_LIMIT_EXCEEDED", "message": "Try again at 12:13 PM."}),
        ("LIST_TURNS", {"message": "Try again at 12:13 PM."}),
        ("LIST_TURNS", {"code": "USAGE_LIMIT_EXCEEDED", "text": "Try again at 12:13 PM."}),
        *[
            ("LIST_TURNS", {"code": "dot_worker_limit", "message": "Try again at " + bad})
            for bad in ("24:00", "14:62", "13:00 PM", "9:10", "13:10:00", "11:12 PDT", "00:10 or 01:15")
        ],
    ],
)
def test_untrusted_clock(method, fields):
    exc = _unwrap_asb_error(RPC_METHODS[method], None, fields)
    assert exc.retry_after is None and not getattr(exc, "retry_hint", None)


def test_dot_quota_notice(dispatcher, tmp_path, limit_clock, monkeypatch):
    from dot_bridge import capability_cache

    d, _ = dispatcher
    monkeypatch.setattr(
        capability_cache,
        "capability_snapshot",
        lambda *a, **kw: dict(
            quota={"allowed": True}, cloud_configs={"managed": None}, cache={"age_s": 1}, fork_sources=1
        ),
    )
    page = tool(d, "capabilities")["structuredContent"]
    assert page["quota"] == {"dot": "unknown", "reason": "Dot publishes no balance"}
    assert page["backends"]["codex"]["quota"]["allowed"]
    home = tmp_path / "home"
    ledger = AnalyticsLedger(home)
    ledger.record_turn(
        profile="default",
        plane="worker",
        status="completed",
        server_notice=dot_limits.DAILY,
        ts="2026-12-16T23:59:20Z",
    )
    quota = tool(d, "capabilities")["structuredContent"]["quota"]
    daily = quota["limits"]["room"]
    assert daily["limit_type"] == dot_limits.DAILY and daily["source"] == "server_notice"
    assert daily["age_s"] == 10 and "retry_after" not in daily
    assert "limits" not in dot_limits.quota(tmp_path / "other")
    limit_clock.return_value += 86401
    assert "limits" not in dot_limits.quota(home)
    limit_clock.return_value -= 86401
    ledger.record_turn(profile="default", plane="room", status="completed", ts="2026-12-16T23:59:25Z")
    assert "limits" not in dot_limits.quota(home)


def _refuse_listturns(asb):
    def script(thread, turn, text):
        error = {"codexErrorInfo": "USAGE_LIMIT_EXCEEDED", "message": "Private. Try again at 00:01."}
        asb.listed_turns[thread] = [{"id": turn, "status": "TURN_STATUS_FAILED", "error": error}]
        return [None]

    asb.script = script


def test_worker_quota_delivery(dispatcher, tmp_path, limit_clock):
    d, bundle = dispatcher
    bundle.ledger = AnalyticsLedger(tmp_path / "home")
    _refuse_listturns(bundle.asb)
    tool(d, "spawn", name="limited", prompt="check")
    with long_waits(d):
        wait = tool(d, "wait", names=["limited"], timeout=30)
    page = wait["structuredContent"]["ready"][0]
    assert not wait["isError"] and page["error_code"] == dot_limits.WORKER
    assert page["retry_after"] == "2026-12-17T00:01:00+00:00" and page["retry_after_source"] == "ListTurns"
    assert "unknown" not in page["error"] and page["retry_after"] in wait["content"][0]["text"]
    limit_clock.return_value += 9
    worker = tool(d, "capabilities")["structuredContent"]["quota"]["limits"]["worker"]
    assert worker["retry_after"] == page["retry_after"] and worker["age_s"] == 9
    assert "Private" not in str(worker)
    assert tool(d, "result", name="limited")["structuredContent"]["age_s"] == 9
    limit_clock.return_value += 90
    due = dot_limits.quota(tmp_path / "home")["limits"]["worker"]
    assert due["probe_due"] is True and "retry_after" not in due and "retry_after_source" not in due


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("route", ["responses", "chat/completions", "messages"])
def test_http_limit_evidence(tmp_path, limit_clock, monkeypatch, late, route):
    h = Harness(tmp_path)
    try:
        if late:
            monkeypatch.setattr(hedge._Race, "early_failure", lambda self: None)
        _refuse_listturns(h.asb)
        body = {"model": "gpt-6.2-sol"}
        if route == "responses":
            body["input"] = "check"
        else:
            body.update(max_tokens=64, messages=[{"role": "user", "content": "check"}])
        response = h.post("/v1/" + route, body, {"anthropic-version": "2023-06-01"})
        assert response.status_code == 400
        assert response.headers["X-Should-Retry"] == "false"
        assert response.headers["Retry-After"] == "90"
        error = response.json()["error"]
        assert error["retry_after"] == "2026-12-17T00:01:00+00:00"
        assert error["retry_after_source"] == "ListTurns" and error["age_s"] == 0
        assert "x-dot-bridge-force: 1" in error["message"]
        assert "Private" not in str(error)
    finally:
        h.stop()


def test_daily_room_refusal(tmp_path):
    from test_room_transport import FakeRoom, ScriptedWs, _autoreply, _manager

    room, sock = FakeRoom(tmp_path), ScriptedWs()
    original = room.add

    def add(author, *args):
        msg = original(author, *args)
        if author == "u-dot":
            msg["message_metadata"] = {"server_notice": dot_limits.DAILY}
        return msg

    room.add = add
    sock.ready()
    sock.live("T0", "completed", False)
    _autoreply(room, sock, ["Private. Try again at 12:13 PM."], "T1")
    manager = _manager(room, sock)
    manager.ledger = AnalyticsLedger(tmp_path)
    reply = manager.delegate("ping", mode="room", dot="Intern", timeout=5)
    assert reply["status"] == "failed" and reply["error_code"] == dot_limits.DAILY
    assert "bridge_capabilities" in reply["error"] and "retry_after" not in reply
    assert "Private" not in str(reply)
    assert dot_limits.quota(tmp_path)["limits"]["room"]["source"] == "server_notice"


def test_daily_coordinator(dispatcher, tmp_path, monkeypatch):
    from test_dots_workers import _UnavailablePool

    d, bundle = dispatcher
    d.team.pool_factory = lambda b: _UnavailablePool()
    bundle.ledger = AnalyticsLedger(tmp_path / "home")
    bundle.backend.resolve_dot = Mock(return_value=({"id": "dot"}, "room"))
    bundle.backend.send_message = Mock(return_value={"message_id": "m"})
    notice = {"is_from_dot": True, "server_notice": dot_limits.DAILY, "text": "Try again at 12:13 PM."}

    def wait_reply(*args, evidence, **kwargs):
        evidence.push(dot_limits.DAILY, {"reply_to": "m"})
        return [notice]

    monkeypatch.setattr("dot_bridge.dots_workers.wait_for_dot_reply", wait_reply)
    tool(d, "spawn", name="limited", prompt="check")
    with long_waits(d):
        wait = tool(d, "wait", names=["limited"], timeout=30)
    page = wait["structuredContent"]["ready"][0]
    assert not wait["isError"] and page["error_code"] == dot_limits.DAILY
    assert "bridge_capabilities" in page["error"] and "retry_after" not in page
    assert tool(d, "capabilities")["structuredContent"]["quota"]["limits"]["room"]["source"] == "server_notice"


@pytest.mark.parametrize("recovered", [False, True])
def test_daily_worker_notice(dispatcher, tmp_path, recovered):
    from test_worker_plane import notif

    d, bundle = dispatcher
    bundle.ledger = AnalyticsLedger(tmp_path / "home")

    def script(thread, turn, text):
        result = {"id": turn, "status": "TURN_STATUS_COMPLETED", "server_notice": dot_limits.DAILY}
        if recovered:
            bundle.asb.listed_turns[thread] = [result]
            return [None]
        return [notif("turnCompleted", threadId=thread, turn=result)]

    bundle.asb.script = script
    tool(d, "spawn", name="daily", prompt="check")
    with long_waits(d):
        wait = tool(d, "wait", names=["daily"], timeout=30)
    page = wait["structuredContent"]["ready"][0]
    assert not wait["isError"] and page["error_code"] == dot_limits.DAILY
    assert "bridge_capabilities" in page["error"] and "retry_after" not in page
    assert dot_limits.quota(tmp_path / "home")["limits"]["room"]["limit_type"] == dot_limits.DAILY


def test_limit_admission_and_recovery(dispatcher, tmp_path, limit_clock):
    d, bundle = dispatcher
    home = tmp_path / "home"
    ledger = bundle.ledger = AnalyticsLedger(home)
    bundle.asb.add_error = _unwrap_asb_error(
        RPC_METHODS["LIST_TURNS"], None, {"code": "dot_worker_limit", "message": "Try again at 00:01"}
    )
    tool(d, "spawn", name="busy", prompt="check")
    with long_waits(d):
        page = tool(d, "wait", names=["busy"], timeout=30)["structuredContent"]["ready"][0]
    assert page["retry_after"] == "2026-12-17T00:01:00+00:00"
    assert dot_limits.quota(home)["limits"]["worker"]["retry_after"] == page["retry_after"]
    limit_clock.return_value += 2
    ledger.record_turn(profile="default", plane="dot_worker", status="completed")
    assert "limits" not in dot_limits.quota(home)
    limit_clock.return_value += 2
    ledger.record_turn(profile="default", plane="worker", status="failed", error_code=dot_limits.WORKER)
    assert "retry_after" not in dot_limits.quota(home)["limits"]["worker"]


@pytest.mark.parametrize("project", [False, True])
def test_daily_http_refusal(tmp_path, project):
    h = Harness(tmp_path, force_plane="room")
    try:
        call = h.bundle.sessions.run if project else h.bundle.delegates.delegate
        call.return_value = {
            "status": "completed",
            "server_notice": dot_limits.DAILY,
            "text": "Private. Try again at 00:01.",
        }
        body = {"model": "gpt-6.2-sol", "input": "check"}
        if project:
            body["project_id"] = "project"
        response = h.post("/v1/responses", body)
        assert response.status_code == 429
        error = response.json()["error"]
        assert error["code"] == dot_limits.DAILY and error["source"] == "server_notice"
        assert "Private" not in str(error) and "Retry-After" not in response.headers
    finally:
        h.stop()


def test_daily_offline_evidence(tmp_path, limit_clock):
    from dot_bridge.agent_spec import ERROR_CODES

    dot_limits.remember(tmp_path, dot_limits.DAILY, "Private. Try again at 12:13 PM.")
    quota = dot_limits.quota(tmp_path)
    assert quota["limits"]["room"]["age_s"] == 0 and "Private" not in str(quota)
    assert "retry_after" not in str(quota)
    assert tool_error("dot_delegate", BridgeError("Private", code=dot_limits.DAILY))["source"] == "server_notice"
    assert mcp_stdio._reports_failure("dot_delegate", {"error_code": dot_limits.DAILY, "status": "failed"})
    assert not mcp_stdio._reports_failure("worker_result", {"error_code": dot_limits.DAILY, "artifacts": [{}]})
    assert ERROR_CODES[dot_limits.DAILY] == dot_limits.DAILY_MESSAGE


def test_destination_help_and_budget():
    import json

    from dot_bridge import doc_spec

    for mode, tools in doc_spec.listings():
        if "/workers" in mode:
            result = next(t for t in tools if t["name"] == "worker_result")
            assert "relative" in result["inputSchema"]["properties"]["dest"]["description"].lower()
            assert len(json.dumps({"tools": tools}).encode()) < 8192
