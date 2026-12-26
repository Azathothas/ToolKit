# SPDX-License-Identifier: 0BSD
"""Offline fleet, setup, diagnostic and accounting regressions."""

import json
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from test_fix22_g5 import catalog
from test_fix22_g5 import profile as profile
from test_round3_core import dispatcher as dispatcher

from dot_bridge import acceptance, claude, cli, desktop, fleet, gateway, hosts
from dot_bridge.errors import BridgeError


@pytest.fixture
def managed(tmp_path, monkeypatch):
    catalog(tmp_path)
    monkeypatch.setattr(gateway, "_port_free", lambda p: True)
    desktop.use_backend(tmp_path, "dots", gateway_fetch=None)
    return tmp_path


def paid(home):
    gateway._save_settings(
        home / ".dot_bridge", gateway.gateway_settings("subagent", 18426, allow_codex_credits=True, environ={})[0]
    )


@pytest.mark.parametrize("action", ["token", "start", "use", "fleet", "acceptance", "launcher", "helper", "doctor"])
def test_saved_consent(managed, monkeypatch, action):
    paid(managed)
    monkeypatch.setattr(gateway, "_clean_stale", lambda *a: pytest.fail("reached startup"))
    if action == "doctor":
        assert cli._codex_credit_status(managed, {}) != "disabled"
    elif action == "acceptance":
        monkeypatch.setattr(acceptance, "gateway_refusal", lambda *a, **k: None)
        monkeypatch.setattr(acceptance, "_codex_cli", lambda *a, **k: pytest.fail("spent"))
        assert not acceptance.run_acceptance(managed, clients="codex-cli", live=True, model="main")["ok"]
    else:
        with pytest.raises(BridgeError, match="Codex|Dot credits"):
            if action in ("token", "start"):
                gateway.manage(managed, action, environ={})
            elif action == "use":
                desktop.use_backend(managed, "dots", gateway_fetch=None)
            elif action == "fleet":
                fleet.provider(managed)
            else:
                args = cli._build_parser().parse_args(
                    ["claude", *(["--key-helper", "http://127.0.0.1:18426"] if action == "helper" else [])]
                )
                claude.launch(managed, args)


@pytest.mark.parametrize("thread", [None, "resume"])
def test_listener_before_handoff(managed, monkeypatch, thread):
    from test_f13 import record

    folder, row = record(managed / "session")
    row.update(account=str(managed), thread=thread, admission="unsent")
    monkeypatch.setattr(gateway, "manage", Mock(return_value={}))
    monkeypatch.setattr(gateway, "verified_gateway", lambda *a, **kw: False)
    start = Mock(side_effect=AssertionError("handed off"))
    monkeypatch.setattr(fleet, "_start", start)
    with pytest.raises(BridgeError):
        fleet.attempt(folder, row, "private")
    start.assert_not_called()


@pytest.mark.parametrize("code,answer", [(1, None), (0, None), (0, ""), (1, "partial"), (0, "fresh")])
def test_report_delivery(tmp_path, monkeypatch, code, answer):
    from test_f13 import record

    folder, row = record(tmp_path)
    report = Path(row["report"])
    report.write_text("old")

    def finish(folder, r, prompt):
        fleet.event(r, dict(type="turn.completed"), time.time())
        if answer is not None:
            Path(r.get("pending_report", r["report"])).write_text(answer)
        return fleet._exit(r, code, b"private", True)

    fake = Mock(side_effect=finish)
    monkeypatch.setattr(fleet, "attempt", fake)
    fleet.supervise(folder)
    result = fleet.load(folder)
    assert fake.call_count == 1 and result["terminal"] == "completed"
    if answer == "fresh":
        assert report.read_text() == "fresh" and result["status"] == "completed"
        report.write_text("other")
        assert fleet.view(folder, result)["status"] == "report_failed"
    else:
        assert result["status"] == "report_failed" and report.read_text() == "old"


def test_crash_after_terminal(tmp_path):
    from test_f13 import record

    folder, row = record(tmp_path)
    row.update(status="running", terminal="completed")
    assert fleet.view(folder, row)["status"] == "report_failed"


def test_uncertain_stop(tmp_path, monkeypatch):
    from test_f13 import record

    folder, row = record(tmp_path)
    row.update(status="check_delivery", admission="uncertain")
    fleet._atomic_write_json(folder / "state.json", row)
    assert fleet.stop(folder)["status"] == "check_delivery"
    brief = tmp_path / "brief"
    brief.write_text("edited")
    args = cli._build_parser().parse_args(["fleet", "run", "test", "--brief", str(brief), "--sandbox", "read-only"])
    assert fleet.submit(folder, args, tmp_path)["status"] == "check_delivery"


def test_private_diagnostic():
    row = dict(admission="uncertain", attempt_admission="uncertain")
    fleet._exit(row, 1, b"error reading /private/finance/data", False)
    assert "finance" not in row["error"]


def usage_row(home, **kw):
    import test_fix22_g9 as u

    u.add(home, reason="primary", winner=True, is_throttled=False, **kw)
    return u


@pytest.mark.parametrize("case", ["date", "rollouts", "claude", "offline", "unknown", "malformed"])
def test_usage_gaps(tmp_path, case):
    u = usage_row(tmp_path)
    flags = ""
    ledger = u.AnalyticsLedger(tmp_path).ledger_path
    if case == "date":
        usage_row(tmp_path, ts="invalid", thread_id="new")
    if case == "claude":
        (tmp_path / "projects").mkdir()
        flags = f"--include-claude --claude-dir {tmp_path} --claude-dir {tmp_path}/absent"
    if case == "rollouts":
        (tmp_path / "projects").mkdir()
        flags = f"--source all --claude-dir {tmp_path}"
    if case == "offline":
        flags = "--server --credits --history --breakdown"
    if case == "unknown":
        ledger.write_text(json.dumps(dict(json.loads(ledger.read_text()), usage_known=False)) + "\n")
    if case == "malformed":
        with ledger.open("a") as f:
            f.write("bad\n")
    d = u.document(tmp_path, flags)
    assert d["status"] == "partial"
    if case not in ("offline", "unknown"):
        assert d["views"]["activity"]["token_days"][0]["tokens"] is None
    for view in ["--view activity", "--view health", "--by day", ""]:
        assert "partial" in u.report(tmp_path, flags + " " + view).splitlines()[0].lower()


def test_usage_privacy(tmp_path):
    u = usage_row(tmp_path)
    assert str(tmp_path) not in u.document(tmp_path)["sources"]["bridge"]["scope"][0]["home"]
    assert str(tmp_path) not in u.report(tmp_path, "--notes")


def test_missing_online(tmp_path, monkeypatch):
    import io

    from dot_bridge import usage_report as ur

    u = usage_row(tmp_path)
    book = ur.load_pricebook(tmp_path, offline=True, refresh=False, now=u.NOW)
    monkeypatch.setattr(ur, "load_pricebook", lambda *a, **kw: book)
    out = io.StringIO()
    server = Mock()
    for method in (
        "get_usage",
        "get_daily_token_usage_breakdown",
        "get_rate_limit_reset_credits",
        "get_daily_workspace_user_token_usage_breakdown",
        "get_plan_limit_history",
    ):
        getattr(server, method).return_value = {}
    ur.run_usage(
        u.PARSER.parse_args(
            ["usage", "--json", "--source", "bridge", "--server", "--credits", "--history", "--breakdown"]
        ),
        u.ProfileContext("test", tmp_path, "test"),
        out=out,
        now=u.NOW,
        backend_factory=lambda *a: server,
    )
    doc = json.loads(out.getvalue())
    assert doc["status"] == "partial" and len(doc["warnings"]) >= 5


@pytest.mark.parametrize("separate", [True, False])
def test_ambiguous_session(tmp_path, separate):
    u = usage_row(tmp_path, surface="messages", response_id="resp_fixture", client_home=tmp_path)
    root = tmp_path / "projects"
    root.mkdir()
    for i in range(2):
        row = dict(
            type="assistant",
            sessionId=str(i),
            timestamp="2026-12-16T10:00:00Z",
            message=dict(model="main", id="msg_resp_fixture", usage=dict(output_tokens=7)),
        )
        with (root / f"{i if separate else 0}.jsonl").open("a") as f:
            f.write(json.dumps(row) + "\n")
    d = u.document(tmp_path, f"--wire messages --by session --claude-dir {tmp_path}")
    assert d["status"] == "partial" and d["sources"]["claude"]["matched_messages"] == 0
    assert d["totals"]["total"] == 12600


def test_reasoning_presence():
    from dot_bridge.usage_sources import parse_rollout

    for usage, expected in [({}, None), ({"reasoning_output_tokens": 0}, 0)]:
        data = dict(
            type="token_usage_record",
            timestamp="2026-12-16T10:00:00Z",
            payload=dict(usage=dict(output_tokens=7, **usage)),
        )
        assert parse_rollout(json.dumps(data).encode())["rows"][0][-1] == expected


def test_status_lower_bound(tmp_path, monkeypatch):
    from dot_bridge import status
    from dot_bridge.analytics import AnalyticsLedger

    def capped(self, scope, **kwargs):
        scope.update(truncated_rows=True)
        return []

    usage_row(tmp_path)
    monkeypatch.setattr(AnalyticsLedger, "read_records", capped)
    screen = status.status_screen(tmp_path)
    assert "0+ worker completions" in status.status_text(screen)
    assert "truncated_rows" in screen["quota"]["Dot"]["gaps"]


@pytest.mark.parametrize("missing", [1, 2])
def test_wire_coverage(monkeypatch, missing):
    monkeypatch.setattr(
        acceptance, "_wire_binary", lambda c: None if c == "claude-code" or missing == 2 else (Path("fake.exe"), "test")
    )

    def check(client, case, timeout, binary, info):
        info["version"] = "1"
        return True, "ok"

    monkeypatch.setattr(acceptance, "_wire_client", check)
    r = acceptance.run_wire_test()
    assert r["ok"] and r["status"] == ("skipped" if missing == 2 else "passed")


def test_wire_case_isolation(monkeypatch):
    monkeypatch.setattr(acceptance, "_wire_binary", lambda c: (Path("test.exe"), "test"))

    def check(client, case, timeout, binary, info):
        if case == "media":
            info.update(version="1", features=["media"])
            return True, "ok"
        raise ValueError

    monkeypatch.setattr(acceptance, "_wire_client", check)
    assert "features" not in acceptance.run_wire_test()["checks"][1]


def test_truncated_client(monkeypatch):
    import contextlib
    import subprocess

    from dot_bridge import echo

    fake = Mock(server_port=1234, features=set(), first_refusal=None)
    fake.delivered.wait.return_value = True
    monkeypatch.setattr(echo, "create_echo_server", lambda *a, **k: contextlib.nullcontext(fake))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: NS(returncode=0, stdout=b"offline line\n"))
    assert not acceptance._wire_client("codex-cli", "long", 1, "fake", {"version": "1"})[0]


def test_claude_scopes(profile, monkeypatch):
    monkeypatch.chdir(profile)
    args = cli._build_parser().parse_args(["use", "claude"])
    local = claude.settings_path(scope="local")
    local.parent.mkdir()
    conflict = json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1111"}})
    local.write_text(conflict)
    with pytest.raises(BridgeError):
        claude.setup(profile, args)
    local.unlink()
    result = claude.setup(profile, args)
    local.write_text(conflict)
    assert not claude.inspect_providers(profile, [], False)["ok"]
    local.unlink()
    Path(result["backup_path"]).unlink()
    assert claude.inspect_providers(profile, [], False)["status"] == "missing_backup"


@pytest.mark.parametrize("phase", ["install", "rollback", "update"])
def test_interrupted_settings(profile, monkeypatch, phase):
    monkeypatch.chdir(profile)
    args = cli._build_parser().parse_args(["use", "claude"])
    path = claude.settings_path()
    path.parent.mkdir()
    path.write_text('{"theme":"light"}')
    if phase != "install":
        claude.setup(profile, args)
    args.rollback = phase == "rollback"
    if phase == "update":
        args.haiku_model = "fast"
    write = hosts._atomic_write_text

    def crash(dest, *a, **kw):
        if dest == path:
            if args.rollback:
                write(dest, *a, **kw)
            raise SystemExit
        return write(dest, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(hosts, "_atomic_write_text", crash)
        with pytest.raises(SystemExit):
            claude.setup(profile, args)
    assert claude.setup(profile, args)["ok"]
    args.rollback = True
    args.haiku_model = None
    assert claude.setup(profile, args)["ok"]
    assert json.loads(path.read_text()) == {"theme": "light"}


@pytest.mark.parametrize("target", ["claude-code", "claude-desktop"])
def test_claude_profile(tmp_path, monkeypatch, capsys, target):
    from dot_bridge import documentation

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".codex").mkdir()
    selected = tmp_path / "selected"
    selected.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(selected))
    monkeypatch.setattr(hosts, "install_claude", lambda ctx, *a, **k: dict(home=str(ctx.codex_home)))
    monkeypatch.setattr(documentation, "refresh", lambda *a, **k: {})
    assert cli.main(["install-mcp", "--target", target, "--dry-run", "--json"]) == 0
    assert Path(json.loads(capsys.readouterr().out)["results"][0]["home"]) == selected


def test_delayed_prune(managed, monkeypatch):
    from dot_bridge import install_mcp

    gateway._save_settings(managed / ".dot_bridge", gateway.gateway_settings("worker", 18426, environ={})[0])
    monkeypatch.setattr(install_mcp, "_rotate", Mock(side_effect=PermissionError))
    result = desktop.use_backend(managed, "dots", gateway_fetch=None, port=18427)
    assert result["status"] == "partial"
    assert gateway._saved_settings(managed)["port"] == 18427
    assert desktop.backend_state(managed)["base_url"].endswith(":18427/v1")


@pytest.mark.parametrize("cursor", [None, False, "", " "])
def test_invalid_page(cursor):
    from dot_bridge.backend import DotsBackendClient

    backend = Mock()
    backend.resolve_dot.return_value = ({"id": "fake"}, None)
    backend.request_json.return_value = dict(items=[], has_more=True, cursor=cursor)
    with pytest.raises(BridgeError, match="cursor"):
        DotsBackendClient.list_threads(backend)


def test_thread_profile(tmp_path, monkeypatch):
    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import resolve_profile

    d = McpDispatcher(resolve_profile(codex_home=tmp_path), tool_set="full")
    bundle = Mock()
    bundle.backend.list_threads.return_value = {
        "status": "partial",
        "next_call": {"tool": "dot_threads", "arguments": {"cursor": "next"}},
    }
    monkeypatch.setattr(d, "_get_clients", lambda *a: bundle)
    try:
        r = d._tools["dot_threads"].handler({"profile": "other"}, NS(profile_ctx=None))
        assert r["next_call"]["arguments"]["profile"] == "other"
    finally:
        d.close()


@pytest.mark.parametrize("opts", [["--probe-worker"], ["--docs-only", "--contract"]])
def test_incompatible_doctor(opts, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "_run_doctor", lambda *a: {"ok": True})
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--json", *opts]) != 0
    assert "error" in json.loads(capsys.readouterr().out)


def test_guidance():
    from dot_bridge import agent_spec, reference

    for code in ("dots_incomplete", "dots_room_changed", "dots_unconfirmed", "other"):
        msg = agent_spec.error_text(code)
        assert "worker_list" in msg and "retry once" not in msg.lower()
    assert "Live MCP acceptance runs independently" in reference.CLAUDE_GUIDE
    assert "spend a Dot turn" in reference.CLAUDE_GUIDE


def test_stale_sources(dispatcher, monkeypatch):
    from test_fix_f import tool

    from dot_bridge import capability_cache, cloud_worker_env, worker_plane

    d, b = dispatcher
    monkeypatch.setattr(worker_plane.WorkerPool, "discover_sources", lambda self, **k: [object()])
    monkeypatch.setattr(cloud_worker_env, "config_readiness", lambda *a: dict(managed=True, offline=True))
    monkeypatch.setattr(cloud_worker_env, "readiness_history", lambda *a: {})
    pool = d.team._worker_pool(b)
    pool.last_scan = dict(sources_stale=True, stale_since="yesterday", degraded=True, stale_reason="scan_failed")
    r = tool(d, "capabilities", refresh=True)["structuredContent"]
    assert "fork_sources" in r.get("stale", []) and r["fork_seed"]["state"] != "ready"
    assert r["fork_source_scan"]["stale_since"] == "yesterday"
    pool.last_scan = dict(sources_stale=True, stale_since="yesterday", degraded=False, stale_reason="scan_empty")
    assert not capability_cache._probe(b, pool, d.team.root, True)["fork_source_scan"]["degraded"]


def test_partial_room(dispatcher, monkeypatch):
    from test_dots_workers import _UnavailablePool, tasks
    from test_fix_f import tool

    d, b = dispatcher
    d.team.pool_factory = lambda _: _UnavailablePool()
    b.backend = Mock()
    b.backend.get_wham_models.return_value = {"models": []}
    b.backend.resolve_dot.return_value = ({"id": "dot"}, "room")
    b.backend.send_message.return_value = {"message_id": "m"}

    def answer(*args, **kw):
        request = json.loads(b.backend.send_message.call_args.args[0].splitlines()[-1])
        rows = [dict(name="alpha", answer="kept", status="completed")]
        return [dict(is_from_dot=True, text=json.dumps(dict(run=request["run"], workers=rows)))]

    monkeypatch.setattr("dot_bridge.dots_workers.wait_for_dot_reply", answer)
    spawn = tool(d, "spawn", name="team", prompt="check", backend="dots", assignments=tasks(), ephemeral=True)
    assert not spawn.get("isError")
    tool(d, "wait", timeout=2)
    a = tool(d, "result", name="alpha")["structuredContent"]
    assert a["status"] == "completed" and "kept" in str(a)
    missing = tool(d, "result", name="bravo")["structuredContent"]
    assert not missing["retry_safe"] and not missing["retryable"]
    step = missing["next_call"]
    assert step == dict(
        tool="worker_result",
        arguments=dict(name="bravo", turn=1, verbose=True, ack=True, expected_generation_id=missing["generation_id"]),
    )
    batch = tool(d, "result", name="team")["structuredContent"]
    assert batch["status"] == "partial_failure" and batch["next_call"] == step
    inspected = tool(d, "result", **step["arguments"])["structuredContent"]
    assert inspected["next_call"] is None and not inspected["retry_safe"]
    assert b.backend.send_message.call_count == 1


def test_requested_failures():
    args = NS(live=True, probe_worker=True, contract=True, probe_mcp=True)
    checks = dict(live_ping={"ok": True}, worker_plane={"error": "failed"}, contract={"ok": False}, hosts={})
    issues = []
    cli._requested_checks(args, checks, issues)
    assert len(issues) == 4 and not checks["requested_checks"]["probe_worker"]["performed"]


@pytest.mark.parametrize("action", ["token", "start", "use", "fleet", "acceptance", "launcher", "helper", "doctor"])
def test_active_paid_gateway(managed, monkeypatch, action):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    policy = gateway.gateway_settings("subagent", 18426, allow_codex_credits=True, environ={})[0]
    monkeypatch.setattr(gateway, "_active", lambda *a: True)
    monkeypatch.setattr(
        gateway, "_read_record", lambda *a: dict(mode="subagent", port=18426, settings=policy.serve_settings())
    )
    monkeypatch.setattr(gateway, "_probe", Mock(side_effect=AssertionError("reached listener")))
    if action == "acceptance":
        monkeypatch.setattr(acceptance, "_desktop", Mock(side_effect=AssertionError("spent")))
        assert not acceptance.run_acceptance(managed, clients="desktop", live=True, model="main")["ok"]
    elif action == "doctor":
        assert desktop.gateway_policies(managed) == {"active": "codex_enabled", "saved": "dot_only"}
    else:
        with pytest.raises(BridgeError, match="Codex"):
            if action in ("token", "start"):
                gateway.manage(managed, action, environ={})
            elif action == "use":
                desktop.use_backend(managed, "dots", gateway_fetch=None)
            elif action == "fleet":
                fleet._verify(managed, fleet.provider(managed))
            elif action == "helper":
                claude.launch(
                    managed, cli._build_parser().parse_args(["claude", "--key-helper", "http://127.0.0.1:18426"])
                )
            else:
                monkeypatch.setattr(hosts, "claude_candidate", lambda: (Path("fixture.exe"), "fixture"))
                claude.launch(
                    managed, cli._build_parser().parse_args(["claude", "--model", "main", "--", "-p", "private"])
                )


def test_unknown_policy(managed):
    (managed / ".dot_bridge" / "gateway-settings.json").write_text("bad")
    assert cli._codex_credit_status(managed, {}) == "unknown"


def test_listener_submission(managed, monkeypatch):
    brief = managed / "brief"
    brief.write_text("private")
    folder = managed / ".dot_bridge" / "fleet" / "job"
    folder.mkdir(parents=True)
    args = cli._build_parser().parse_args(["fleet", "run", "job", "--brief", str(brief), "--model", "main"])
    monkeypatch.setattr(fleet, "find_codex_binary", lambda **kw: "fake")
    monkeypatch.setattr(fleet, "launch", Mock(side_effect=AssertionError("brief handed off")))
    monkeypatch.setattr(gateway, "_port_free", lambda *a: False)
    with pytest.raises(BridgeError):
        fleet.submit(folder, args, managed)
    assert not (folder / "state.json").exists()


def test_verified_report_resume(managed, monkeypatch):
    from test_f13 import record

    folder, row = record(managed / "session")
    row.update(account=str(managed), thread="existing", admission="unsent")
    proof = Mock(return_value=True)
    monkeypatch.setattr(gateway, "manage", Mock(return_value={}))
    monkeypatch.setattr(gateway, "verified_gateway", proof)

    def start(argv, cwd, home, guard, source):
        proof.assert_called_once_with(managed, "http://127.0.0.1:18426/v1", dot_only=True)
        assert "resume" in argv
        assert argv[argv.index("-o") + 1] != row["report"]
        raise OSError

    monkeypatch.setattr(fleet, "_start", start)
    assert fleet.attempt(folder, row, "brief") == "launch failed"
    proof.assert_called_once()


def test_legacy_unfinished(profile, monkeypatch):
    monkeypatch.chdir(profile)
    args = cli._build_parser().parse_args(["use", "claude"])
    result = claude.setup(profile, args)
    Path(result["path"]).unlink()
    assert claude.setup(profile, args)["changed"]
    assert claude.inspect_settings(profile, Path(result["path"]))["ok"]


def test_legacy_diagnostic(tmp_path):
    row = dict(status="failed", error="Codex exited with status 1. /private/finance")
    assert "finance" not in str(fleet.view(tmp_path, row))


def test_empty_rollouts(tmp_path):
    u = usage_row(tmp_path)
    (tmp_path / "sessions").mkdir()
    (tmp_path / "projects").mkdir()
    assert u.document(tmp_path, f"--source all --claude-dir {tmp_path}")["status"] == "complete"


@pytest.mark.parametrize("count", [None, 0, 3])
def test_transcript_reasoning(tmp_path, count):
    from dot_bridge import usage_sources as us

    projects = tmp_path / "projects"
    projects.mkdir()
    data = dict(output_tokens=5)
    if count is not None:
        data["reasoning_output_tokens"] = count
    row = dict(type="assistant", timestamp="2026-12-16T10:00:00Z", message=dict(model="main", usage=data))
    (projects / "sample.jsonl").write_text(json.dumps(row))
    index = us.UsageIndex(tmp_path / "cache", kind="c", parser_version=us.CLAUDE_PARSER_VERSION)
    for _ in range(2):
        records, _ = us.read_claude(us.discover_claude_dirs([str(tmp_path)]), index)
        assert records[0].reasoning == count


def test_unknown_server_shape():
    from dot_bridge import usage_report

    backend = Mock()
    backend.get_usage.return_value = {"rate_limit": {"allowed": True, "limit_reached": False}}
    backend.get_daily_token_usage_breakdown.return_value = {"data": [{"other": 0}]}
    args = cli._build_parser().parse_args(["usage", "--server"])
    assert usage_report._fetch_server(backend, args).errors


def test_no_early_done(tmp_path):
    from test_f13 import record

    _, row = record(tmp_path)
    fleet.event(row, {"type": "turn.completed"}, time.time())
    assert "DONE" not in row["last_activity"]


def test_synthetic_exec_resume(managed, monkeypatch):
    import sys

    from test_f13 import record

    folder, row = record(managed / "session")
    row.update(account=str(managed), binary=sys.executable, model="main", effort="low")
    fleet._atomic_write_json(folder / "state.json", row)
    monkeypatch.setattr(gateway, "manage", Mock(return_value={}))
    proof = Mock(return_value=True)
    monkeypatch.setattr(gateway, "verified_gateway", proof)
    (Path(row["cwd"]) / "exec").write_text(
        """import sys
from pathlib import Path
print('{"type":"thread.started","thread_id":"test"}')
print('{"type":"turn.started"}')
if sys.argv[1] != "resume":
    assert sys.stdin.buffer.read().startswith(b"go")
    sys.exit(1)
assert sys.stdin.buffer.read().startswith(b"your previous turn")
Path(sys.argv[sys.argv.index("-o")+1]).write_text("fresh")
print('{"type":"turn.completed"}')
"""
    )
    fleet.supervise(folder)
    result = fleet.view(folder, fleet.load(folder))
    assert result["status"] == "completed" and Path(result["report"]).read_text() == "fresh"
    assert proof.call_count == 2


def test_use_policy(managed):
    paid(managed)
    result = desktop.use_backend(managed, "status")
    assert result["status"] == "partial"
    assert result["gateway_credit_policy"] == {"saved": "codex_enabled", "active": "inactive"}


def test_helper_wrong_origin(profile, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1111")
    with pytest.raises(BridgeError, match="endpoint"):
        claude.launch(profile, cli._build_parser().parse_args(["claude", "--key-helper", "http://127.0.0.1:18426"]))


def test_scan_error(tmp_path, monkeypatch):
    u = usage_row(tmp_path)
    (tmp_path / "projects").mkdir()

    def unreadable(self, *, on_error):
        on_error(PermissionError())
        return []

    monkeypatch.setattr(Path, "walk", unreadable)
    doc = u.document(tmp_path, f"--include-claude --claude-dir {tmp_path}")
    assert doc["status"] == "partial" and "claude" in doc["views"]["source_gaps"]


def test_offline_headline(tmp_path):
    u = usage_row(tmp_path)
    flags = "--server --history --credits --breakdown"
    for view in ("", "--view activity", "--view health", "--by day"):
        line = u.report(tmp_path, flags + " " + view).splitlines()[0]
        assert all(source in line for source in ("server", "credits", "history", "breakdown"))


def test_doctor_requested_results(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from dot_bridge import contract, worker_plane
    from dot_bridge.profiles import ProfileContext

    creds = Mock(last_refresh_advisory="test")
    creds.claims.plan_days_remaining.return_value = None
    creds.claims.is_expired.return_value = False
    creds.to_safe_dict.return_value = {}
    monkeypatch.setattr(cli, "load_auth_file", lambda *a: creds)
    monkeypatch.setattr(cli, "AuthManager", Mock())
    monkeypatch.setattr(cli, "DotsBackendClient", lambda *a, **k: nullcontext(NS(list_dots=lambda **k: [])))
    monkeypatch.setattr(cli, "AsbClient", lambda *a, **k: nullcontext(Mock()))
    monkeypatch.setattr(cli, "QuotaInspector", lambda *a, **k: NS(preflight=lambda: dict(source="none", allowed=True)))
    monkeypatch.setattr(worker_plane, "WorkerPool", Mock(side_effect=BridgeError("offline")))
    monkeypatch.setattr(contract, "run_checks", lambda *a: {"ok": False})
    args = cli._build_parser().parse_args(["doctor", "--live", "--contract", "--probe-worker"])
    result = cli._run_doctor(args, ProfileContext("fixture", tmp_path, "test"))
    assert not result["ok"]
    assert result["requested_checks"]["contract"] == dict(performed=True, ok=False)
    assert not result["requested_checks"]["probe_worker"]["performed"]
    assert not result["requested_checks"]["worker_plane"]["ok"]


def test_unsubmitted_stop_retry(tmp_path):
    from test_f13 import record

    folder, row = record(tmp_path)
    row.update(status="launch failed", admission="unsent")
    fleet._atomic_write_json(folder / "state.json", row)
    assert fleet.stop(folder)["status"] == "stopped"


def test_wire_marker_delivered(monkeypatch):
    import contextlib
    import subprocess

    from dot_bridge import echo

    fake = Mock(server_port=1234, features=set(), first_refusal=None)
    fake.delivered.wait.return_value = True
    monkeypatch.setattr(echo, "create_echo_server", lambda *a, **k: contextlib.nullcontext(fake))

    def deliver(*a, stdout, **kw):
        stdout.write(b"offline line\n" * 8192 + b"ECHO_LONG_END")
        return NS(returncode=0)

    monkeypatch.setattr(subprocess, "run", deliver)
    assert acceptance._wire_client("codex-cli", "long", 1, "fake", {"version": "1"})[0]


def test_desktop_transport_rechecks(managed, monkeypatch):
    import io
    import threading

    stream = io.BytesIO()
    rpc = object.__new__(acceptance.StdioRpc)
    rpc.jsonrpc = False
    rpc.home = managed
    rpc.provider_base = "http://127.0.0.1:18426/v1"
    rpc.proc = NS(stdin=stream)
    rpc._lock = threading.Lock()
    monkeypatch.setattr(acceptance, "gateway_refusal", lambda *a, **k: "Listener changed. Check gateway status.")
    with pytest.raises(BridgeError):
        rpc.send({"method": "turn/start", "params": {"input": "private"}})
    assert not stream.getvalue()


def test_active_claude_setup(managed, monkeypatch):
    monkeypatch.setattr(gateway, "_active", lambda *a: True)
    monkeypatch.setattr(gateway, "_read_record", lambda *a: dict(mode="subagent", port=18426, settings={}))
    with pytest.raises(BridgeError, match="Codex"):
        claude._origin(managed)


def test_cross_scope_blank_origin(profile, monkeypatch):
    monkeypatch.chdir(profile)
    path = claude.settings_path(scope="local")
    path.parent.mkdir()
    path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": ""}}))
    with pytest.raises(BridgeError, match="scope"):
        claude.setup(profile, cli._build_parser().parse_args(["use", "claude", "--dry-run"]))


def test_conflicting_saved_route(managed):
    root = managed / ".dot_bridge"
    (root / "managed.json").write_text(json.dumps({"mode": "subagent", "settings": {"mode": "worker"}}))
    assert desktop.gateway_policies(managed)["saved"] == "unknown"
    with pytest.raises(BridgeError):
        fleet.provider(managed)


def test_lost_report_list_watch(tmp_path, capsys):
    from test_f13 import record

    folder, row = record(tmp_path)
    row.update(status="completed", terminal="completed", admission="accepted", report_sha256="lost")
    fleet.record(row, "completed")
    fleet._atomic_write_json(folder / "state.json", row)
    assert fleet.watch([folder], NS(once=True, as_json=True)) == 1
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(ev["status"] == "report_failed" and ev["activity"] != "completed" for ev in events)
    args = cli._build_parser().parse_args(["fleet", "list", "--json"])
    output = Mock()
    assert fleet.run(args, tmp_path, output) == 1
    head = output.call_args.args[0]
    assert head["status"] == "attention" and head["agents"][0]["last_activity"] != "completed"


def test_unknown_discovery_count():
    checks = dict(live_ping={"ok": True}, worker_plane={"source_count": None})
    issues = []
    cli._requested_checks(NS(live=True, probe_worker=False, probe_mcp=False, contract=False), checks, issues)
    assert issues and not checks["requested_checks"]["worker_plane"]["ok"]


@pytest.mark.parametrize("item", [{"tokens": None}, {"users": False}, {"models": [{}]}])
def test_bad_breakdown(item):
    from dot_bridge import usage_report

    backend = Mock()
    backend.get_usage.return_value = {"rate_limit": {"allowed": True, "limit_reached": False}}
    backend.get_daily_workspace_user_token_usage_breakdown.return_value = {"data": [dict(date="2026-12-16", **item)]}
    args = cli._build_parser().parse_args(["usage", "--breakdown"])
    assert "daily_token_breakdown" in usage_report._fetch_server(backend, args).missing
