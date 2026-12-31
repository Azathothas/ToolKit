# SPDX-License-Identifier: 0BSD
"""Offline checks for the default MCP inventory, migration, and full-set response boundary."""

import io
import json
import tomllib
from unittest.mock import Mock

import httpx
import pytest
from test_fix_f import server, tool, wait_ready
from test_mcp_concurrency import active
from test_zero_setup import managed as managed

from dot_bridge import cli, install_mcp
from dot_bridge.agent_spec import is_worker_tool
from dot_bridge.analytics import AnalyticsLedger, QuotaInspector
from dot_bridge.backend import DotsBackendClient, RoomSendUncertainError
from dot_bridge.errors import AsbRpcError, BackendError, BridgeError, UpstreamForbidden
from dot_bridge.mcp_stdio import McpDispatcher, run_stdio_server
from dot_bridge.profiles import resolve_profile
from dot_bridge.redaction import redact_output
from dot_bridge.worker_plane import StrategyFailed, WorkerPool


def test_default_inventory_and_explicit_full(tmp_path):
    parser = cli._build_parser()
    ctx = resolve_profile(codex_home=tmp_path)
    for command, default in (("mcp", "workers"), ("install-mcp", None), ("setup-profile", "workers")):
        assert parser.parse_args([command]).tool_set == default
        assert parser.parse_args([command, "--tool-set", "full"]).tool_set == "full"
    d = McpDispatcher(ctx)
    try:
        listing = d.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]
        assert len(listing) == 8 and all(is_worker_tool(t["name"]) for t in listing)
        assert "error" in d.handle_message({"id": 2, "method": "tools/call", "params": {"name": "dot_quota"}})
    finally:
        d.close()


@pytest.mark.parametrize("selection", ["workers", "full"])
def test_install_explicit_tool_set(tmp_path, capsys, selection):
    args = ["--codex-home", str(tmp_path), "install-mcp", "--json"]
    if selection == "full":
        args.extend(["--tool-set", "full"])
    for changed in (True, False):
        assert cli.main(args) == 0
        result = json.loads(capsys.readouterr().out)["results"][0]
        assert result["changed"] is changed
        entry = result["entry"]
        assert install_mcp.public_command(entry)[1][2:] == (
            ["mcp", "--tool-set", "full"] if selection == "full" else ["mcp"]
        )
        assert install_mcp.inspect_server(entry, tmp_path)["tool_set"] == selection


@pytest.mark.parametrize(
    "previous, expected",
    [([], "workers"), (["--tool-set=full"], "full"), (["--tool-set", "full", "--tool-set=workers"], "workers")],
)
def test_migrate_once_without_losing_policy(tmp_path, monkeypatch, previous, expected):
    monkeypatch.setattr(install_mcp, "_account_setup", lambda *a, **kw: "")
    args = ["-P", "-m", "dot_bridge", "--profile=old", "mcp", "--disable-file-tools", *previous, "--default-effort=low"]
    path = tmp_path / "config.toml"
    original = f"# keep\n[mcp_servers.dot_bridge]\nargs = {json.dumps(args)}\nrequired = false\nenabled = false\n"
    path.write_text(original)
    assert install_mcp.setup_profile(tmp_path, dry_run=True)["changed"]
    assert path.read_text() == original and list(tmp_path.iterdir()) == [path]
    assert install_mcp.setup_profile(tmp_path)["changed"]
    entry = tomllib.loads(path.read_text())["mcp_servers"]["dot_bridge"]
    assert install_mcp.public_command(entry)[1] == [
        "--codex-home",
        str(tmp_path.resolve()),
        "mcp",
        *([] if expected == "workers" else ["--tool-set", expected]),
        "--disable-file-tools",
        "--default-effort",
        "xhigh",
    ]
    assert not entry["required"] and not entry["enabled"]
    assert install_mcp.inspect_server(entry, tmp_path)["tool_set"] == expected
    assert not install_mcp.setup_profile(tmp_path)["changed"]
    assert len(list(tmp_path.glob("config.toml.dot_bridge-backup-*"))) == 1


@pytest.fixture
def full(tmp_path):
    bundle = Mock()
    bundle.backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    bundle.backend.get_usage.return_value = {
        "email": "someone@example.test",
        "account_id": "private-account",
        "userId": "private-user",
        "organization_name": "private-org",
        "access_token": "secret-value",
        "rate_limit": {"allowed": True, "primary_window": {"used_percent": 25}},
    }
    bundle.asb.read_account_rate_limits.return_value = {"user_id": "private-asb"}
    bundle.backend.get_rate_limit_reset_credits.return_value = {"available_count": 4, "orgId": "private-credit"}
    bundle.ledger.recent_dot_signals.return_value = {}
    bundle.ledger.read_records.return_value = []
    bundle.quota = QuotaInspector(bundle.backend, bundle.asb, bundle.ledger)
    bundle.ledger.codex_home = tmp_path
    d = McpDispatcher(resolve_profile(codex_home=tmp_path), client_factory=lambda _: bundle, tool_set="full")
    try:
        yield d, bundle
    finally:
        d.close()


def invoke(d, name, **args):
    return d.handle_message({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]


@pytest.mark.parametrize(
    "operation, status, expected",
    [
        ("list", 400, "backend_error"),
        ("list", 503, "backend_error"),
        ("list", 429, "usage_limit_exceeded"),
        ("download", 400, "backend_error"),
        ("live", 400, "backend_error"),
    ],
)
def test_backend_exception_omits_response_body(tmp_path, operation, status, expected):
    body = {"owner_name": "private-owner", "phone": "private-number", "code": "usage_limit_exceeded"}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, json=body))) as client:
        backend = DotsBackendClient(Mock(), http_client=client, max_retries=0)
        backend._headers = Mock(return_value=({}, ""))
        backend.resolve_dot = Mock(return_value=({"id": "test"}, "room"))
        with pytest.raises(BridgeError) as raised:
            if operation == "download":
                backend.download_file("example", tmp_path / "download", allowed_root=tmp_path)
            elif operation == "live":
                list(backend.iter_room_live_sse("room"))
            else:
                backend.list_dots()
    assert raised.value.code == expected and raised.value.status_code == status
    assert "private-" not in str(raised.value)


@pytest.mark.parametrize("name", ["dot_list", "dot_computers"])
def test_mcp_http_error_excludes_response_body(full, name):
    d, bundle = full
    body = {"owner_name": "private-owner", "phone": "private-number"}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(400, json=body))) as client:
        backend = DotsBackendClient(Mock(), http_client=client, max_retries=0)
        backend._headers = Mock(return_value=({}, ""))
        backend.resolve_dot = Mock(return_value=({"id": "test"}, "room"))
        bundle.backend = backend
        reply = invoke(d, name)
    assert reply["isError"]
    for surface in (reply["content"], reply["structuredContent"]):
        assert "private-" not in json.dumps(surface)
    error = reply["structuredContent"]
    # A 400 is a permanent client error (issue 56): typed, not retryable, and still no response excerpt.
    assert error["code"] == error["error_code"] == "validation_error" and error["retryable"] is False
    assert error["status_code"] == 400 and error["error"] in reply["content"][0]["text"]


@pytest.mark.parametrize(
    "exc",
    [
        BackendError("HTTP 503: private-body", status_code=503, retry_after=2.5),
        AsbRpcError("private-body", status_code=429, retry_after=2.5),
        UpstreamForbidden("edge_blocked"),
        RoomSendUncertainError("private-body", status_code=504),
    ],
)
def test_mcp_errors_keep_classification_without_exception_text(full, exc):
    d, bundle = full
    bundle.backend.send_message.side_effect = exc
    reply = invoke(d, "dot_send", text="example", include_personal=True)
    assert reply["isError"] and "private-" not in json.dumps(reply)
    error = reply["structuredContent"]
    assert error["error_code"] == exc.code and error["status_code"] == exc.status_code
    assert error["error"] in reply["content"][0]["text"]
    if exc.retry_after:
        assert error["retry_after_s"] >= exc.retry_after
    if exc.code == "room_send_uncertain":
        assert "room" in error["error"].lower() and "before" in error["error"].lower()
        assert "same idempotency" in error["error"]


def test_thread_creation_failure_keeps_reconciliation_advice(full):
    d, bundle = full
    bundle.backend.start_dot_thread.side_effect = BackendError("private-body", status_code=504)
    reply = invoke(d, "dot_start_thread")
    assert "private-" not in json.dumps(reply)
    assert "check existing threads" in reply["structuredContent"]["error"].lower()


def test_wrapped_backend_error_uses_classification(full):
    d, bundle = full
    bundle.backend.list_dots.side_effect = BridgeError("private-body", code="backend_error")
    reply = invoke(d, "dot_list")
    assert reply["isError"] and "private-" not in json.dumps(reply)


@pytest.mark.parametrize("name", ["dot_analytics", "dot_usage"])
def test_optional_source_failure_is_classified(full, name):
    d, bundle = full
    bundle.ledger.summarize.return_value = {"totals": {"turns": 1}}
    bundle.backend.get_plan_limit_history.side_effect = BackendError("private-history")
    bundle.backend.get_daily_workspace_user_token_usage_breakdown.side_effect = UpstreamForbidden("forbidden")
    reply = invoke(d, name, include_history=True, include_breakdown=True)
    assert not reply["isError"] and "private-" not in json.dumps(reply)
    assert reply["structuredContent"]["plan_limit_history_error"] == "backend_error"
    assert reply["structuredContent"]["daily_token_breakdown_error"] == "forbidden"


def test_unexpected_mcp_failure_never_renders_exception(full):
    d, bundle = full
    bundle.backend.list_dots.side_effect = RuntimeError("private-body /fixture/private-owner")
    reply = d.handle_message({"id": 1, "method": "tools/call", "params": {"name": "dot_list"}})
    assert reply["error"]["code"] == -32603 and "private-" not in json.dumps(reply)


def test_partial_fanout_does_not_echo_nested_backend_excerpts(full):
    d, bundle = full
    bundle.sessions.fanout.return_value = {
        "results": [
            {"project_id": "one", "status": "completed", "text": "answer"},
            {"project_id": "two", "status": "failed", "error": "HTTP 400: private-body"},
            {"project_id": "three", "status": "failed", "error": "private-body", "error_code": "room_send_uncertain"},
        ]
    }
    reply = invoke(d, "dot_project_fanout", tasks=[{"project_id": p, "prompt": "go"} for p in ("one", "two", "three")])
    assert not reply["isError"] and "private-" not in json.dumps(reply)
    one, two, three = reply["structuredContent"]["results"]
    assert one["text"] == "answer" and two["status"] == "failed" and two["error"]
    assert three["error_code"] == "room_send_uncertain" and "same idempotency" in three["error"]


def test_analytics_nested_path_fields(full, tmp_path):
    d, bundle = full
    home = tmp_path / "private-owner"
    bundle.ledger.summarize.return_value = {
        "scope": [{"home": str(home), "path": str(home / "stats"), "turns": 2}],
        "groups": {"model": {"ledger_path": str(home / "ledger"), "turns": 3}},
    }
    reply = invoke(d, "dot_analytics")
    assert not reply["isError"] and "private-owner" not in json.dumps(reply)
    assert reply["structuredContent"]["scope"] == [{"turns": 2}]
    assert reply["structuredContent"]["groups"] == {"model": {"turns": 3}}


def test_analytics_local_paths_stay_local(full, tmp_path):
    d, bundle = full
    ledger = AnalyticsLedger(tmp_path / "private-owner")
    summary = ledger.summarize()
    assert summary["ledger_path"] == str(ledger.ledger_path)
    summary["nested"] = [{"ledgerPath": str(ledger.ledger_path), "turns": 4}]
    bundle.ledger.summarize.return_value = summary
    reply = invoke(d, "dot_analytics")
    assert not reply["isError"]
    for surface in (reply["content"], reply["structuredContent"]):
        assert "private-owner" not in json.dumps(surface)
    assert reply["structuredContent"]["nested"] == [{"turns": 4}]
    assert reply["structuredContent"]["totals"] == summary["totals"]
    assert "ledger_path" in summary


@pytest.mark.parametrize("failure", ["write", "flush", "short", "encoding", None])
def test_stdio_wait_consumes_only_after_flush(tmp_path, monkeypatch, failure):
    d = McpDispatcher(resolve_profile(codex_home=tmp_path))
    active(d.team, "task")
    with d.team.lock:
        row = d.team._load(d.team._path("task"))
        row.update(status="completed", inflight={}, turns=[dict(turn=1, status="completed", text="answer", error=None)])
        d.team._save(row)
    request = {"id": 1, "method": "tools/call", "params": {"name": "worker_wait", "arguments": {"timeout": 0}}}
    output = Mock()
    if failure == "encoding":
        output.write.side_effect = UnicodeEncodeError("ascii", "\u2603", 0, 1, "invalid")
    elif failure == "short":
        output.write.return_value = 1
    elif failure:
        getattr(output, failure).side_effect = OSError("broken pipe")
    else:
        output.write.side_effect = len
    try:
        with monkeypatch.context() as patch:
            patch.setattr(d, "close", lambda: None)
            run_stdio_server(d, stdin=io.StringIO(json.dumps(request) + "\n"), stdout=output)
        first = json.loads(output.write.call_args.args[0])["result"]["structuredContent"]["ready"]
        assert first[0]["text"] == "answer"
        retry = invoke(d, "worker_wait", timeout=0)["structuredContent"]["ready"]
        assert [r["completion_id"] for r in retry] == ([first[0]["completion_id"]] if failure else [])
        assert not invoke(d, "worker_wait", timeout=0)["structuredContent"]["ready"]
    finally:
        d.close()


@pytest.mark.parametrize("name", ["dot_usage", "dot_quota"])
def test_quota_only_discloses_identity_on_explicit_boolean(full, name):
    d, bundle = full
    for opt_in in (True, False, None):
        result = invoke(d, name, **({} if opt_in is None else {"include_personal": opt_in}))
        assert not result["isError"]
        for body in (result["structuredContent"], result["content"]):
            raw = json.dumps(body)
            assert "used_percent" in raw and "secret-value" not in raw
            assert ("someone@example.test" in raw) == bool(opt_in)
            assert ("private-account" in raw) == bool(opt_in)
            if not opt_in:
                assert "private-" not in raw
    assert invoke(d, name, include_personal="true")["isError"]
    assert "account_id" in bundle.backend.get_usage.return_value


def test_room_output_is_private_in_both_formats(full):
    d, bundle = full
    payload = {
        "room_id": "room",
        "messages": [
            {
                "id": "message",
                "from": "private-sender",
                "text": "reply to someone@example.test",
                "reactions": [{"account_user_id": "private-member", "emoji": "ok"}],
                "owner": {"id": "private-owner", "name": "private-name"},
                "createdBy": "private-creator",
                "orgID": "private-org",
                "firstName": "private-first",
                "accessToken": "secret-value",
            }
        ],
    }
    bundle.backend.read_messages_page.return_value = payload
    result = invoke(d, "dot_read")
    raw = json.dumps(result)
    assert not result["isError"] and "private-" not in raw and "someone@" not in raw and "secret-value" not in raw
    message = result["structuredContent"]["messages"][0]
    assert message["id"] == "message" and message["reactions"][0]["emoji"] == "ok"
    opted = json.dumps(invoke(d, "dot_read", include_personal=True))
    assert "private-sender" in opted and "private-owner" in opted and "secret-value" not in opted
    assert payload["messages"][0]["from"] == "private-sender"


@pytest.mark.parametrize("name", ["dot_quota", "dot_usage", "dot_analytics"])
def test_history_breakdown_and_flags_do_not_enable_personal_fields(full, name):
    d, bundle = full
    bundle.ledger.summarize.return_value = {"totals": {"input_tokens": 8}, "accountId": "private-ledger"}
    private = {"user_id": "private-user", "name": "private-name", "email": "someone@example.test"}
    bundle.backend.get_plan_limit_history.return_value = {"events": [{"total": 2, **private}]}
    bundle.backend.get_daily_workspace_user_token_usage_breakdown.return_value = {"data": [{"tokens": 3, **private}]}
    bundle.backend.get_account_plan_flags.return_value = {"is_paid": True, **private}
    args = {"include_history": True, "include_breakdown": True}
    if name == "dot_quota":
        args["include_flags"] = True
    result = invoke(d, name, **args)
    assert not result["isError"]
    assert "private-" not in json.dumps(result) and "someone@" not in json.dumps(result)
    body = result["structuredContent"]
    assert body["plan_limit_history"] == {"events": [{"total": 2}]}
    assert body["daily_token_breakdown"] == {"data": [{"tokens": 3}]}
    if name == "dot_quota":
        assert body["account_plan_flags"] == {"is_paid": True}


def test_resource_labels_and_paging_survive():
    payload = {
        "models": [{"display_name": "Model", "id": "slug"}],
        "dots": [{"name": "Dot", "room_id": "room"}],
        "next_page_token": "cursor",
        "input_tokens": 20,
    }
    assert redact_output(payload) == payload


def test_full_inventory_and_private_contact_records(full):
    d, _ = full
    specs = d.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]
    assert {"dot_quota", "dot_usage", "dot_read", "env_status", "worker_wait"} <= {s["name"] for s in specs}
    for spec in specs:
        prop = spec["inputSchema"]["properties"].get("include_personal")
        if spec["name"].startswith("dot_"):
            assert prop["type"] == "boolean" and prop["default"] is False
        else:
            assert prop is None
    data = {
        "items": [{"id": "private", "email": "private", "displayName": "private", "total_tokens": 12}],
        "userInfo": {"id": "private"},
        "ownerId": "private",
        "organizationIdentifier": "private",
        "message_id": "reply",
    }
    assert redact_output(data) == {"items": [{"total_tokens": 12}], "message_id": "reply"}
    assert redact_output(data, include_personal=True) == data


def test_managed_missing_source_explains_acquisition(tmp_path, managed, monkeypatch):
    def unavailable(self, request):
        assert request.environment.mode == "managed"
        raise StrategyFailed("Unavailable", code="no_source")

    monkeypatch.setattr(WorkerPool, "_strategy_fork", unavailable)
    monkeypatch.setenv("DOT_BRIDGE_WORKER_STRATEGIES", "fork")
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        (tmp_path / "fixture.txt").write_text("test")
        spawn = tool(d, "spawn", name="ice", prompt="test", environment="managed", files=["fixture.txt"])
        assert not spawn["isError"]
        page = wait_ready(d, ["ice"])[0]
        assert page["error_code"] == "worker_unavailable"
        assert "fork_seed" in page["error"] and "managed fork is required" not in page["error"]
        assert page["remote_turn_created"] is False
        # A released managed worker needs a fresh spawn (H8).
        assert page["next_call"] is None
        assert page["next_call_template"]["tool"] == "worker_spawn"
        assert page["next_call_template"]["required"] == ["files"]
        assert not managed.asb.added
    finally:
        d.close()


def test_quota_returns_local_evidence_when_disconnected(full):
    dispatcher, bundle = full
    bundle.backend.get_usage.side_effect = httpx.ConnectError("unavailable")
    report = invoke(dispatcher, "dot_quota")["structuredContent"]
    assert "worker_usage" in report["dot"] and report["codex_error"] == "upstream_unreachable"


@pytest.mark.parametrize(
    "failure, code, reason",
    [
        (None, 0, "standard input reached EOF"),
        (ConnectionResetError("private detail"), 1, "ConnectionResetError"),
        (KeyboardInterrupt(), 130, "interrupted"),
    ],
)
def test_stdio_close_names_the_cause_once(tmp_path, failure, code, reason, capsys, monkeypatch):
    stream = io.StringIO()
    if failure:
        stream = Mock()
        stream.__iter__ = Mock(side_effect=failure)
    monkeypatch.setattr("sys.stdin", stream)
    assert cli.main(["--codex-home", str(tmp_path), "mcp"]) == code
    diagnostic = capsys.readouterr()
    assert not diagnostic.out
    assert diagnostic.err.splitlines() == [f"MCP server closed: {reason}."]
