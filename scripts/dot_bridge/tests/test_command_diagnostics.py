# SPDX-License-Identifier: 0BSD
import json

import pytest

from dot_bridge import cli, status


@pytest.mark.parametrize("command", [["status"], ["backups", "list"]])
@pytest.mark.parametrize("via_env", [False, True])
def test_missing_selected_home(tmp_path, monkeypatch, capsys, command, via_env):
    home = tmp_path / "missing"
    if via_env:
        monkeypatch.setenv("CODEX_HOME", str(home))
        flags = []
    else:
        flags = ["--codex-home", str(home)]
    run = status.quick_status if command == ["status"] else cli.main
    rc = run([*flags, *command, "--json"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert not captured.err
    if command == ["status"]:
        assert rc != 0 and str(home) in result["error"]
    else:
        assert rc == 0
        assert result["targets"] and all(target["count"] == 0 for target in result["targets"].values())
    assert not home.exists()


@pytest.mark.parametrize("command", [["status"], ["backups", "list"]])
def test_a_new_user_without_a_home_sees_what_is_there_and_the_setup(isolated_env, capsys, command):
    run = status.quick_status if command == ["status"] else cli.main
    assert run([*command, "--json"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["next_command"].endswith("post-install") and not captured.err
    assert command != ["status"] or report["status"] == "partial"
    assert run(command) == 0
    assert report["next_command"].split()[-1] in capsys.readouterr().out
    assert not (isolated_env / ".codex").exists()
    (isolated_env / ".codex").mkdir()
    assert run([*command, "--json"]) == 0
    assert "next_command" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_unknown_status_profile_uses_the_stream_of_its_reader(tmp_path, monkeypatch, capsys, flags):
    config = tmp_path / "profiles.json"
    config.write_text("{}")
    assert status.quick_status(["status", "--profile", "missing", "--config", str(config), *flags]) == 1
    captured = capsys.readouterr()
    report, other = (captured.out, captured.err) if flags else (captured.err, captured.out)
    assert other == "" and "dot_bridge profiles" in report
    if flags:
        assert json.loads(report)["code"] == "profile_isolation_error"


@pytest.mark.parametrize(
    ("command", "next_step"),
    [
        (["pool", "remove", "missing"], "pool list"),
        (["machine", "remove", "missing"], "machine list"),
    ],
)
def test_missing_target_diagnostic(tmp_path, capsys, command, next_step):
    assert cli.main(["--codex-home", str(tmp_path), *command, "--json"]) != 0
    reason = json.loads(capsys.readouterr().out)["error"]
    assert "missing" in reason and next_step in reason


def test_resume_of_an_account_without_a_pause_is_no_failure(tmp_path, capsys):
    def share(*argv):
        assert cli.main(["--codex-home", str(tmp_path), "gateway", "share", *argv, "--account", "a", "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    report = share("resume")
    assert report["changed"] is False and "gateway share list" in report["message"]
    share("pause", "--allow-last")
    report = share("resume")
    assert report["changed"] is True and "message" not in report and report["shares"] == []
    assert share("resume")["changed"] is False


def test_first_share_list_leaves_database_absent(tmp_path, capsys):
    assert cli.main(["--codex-home", str(tmp_path), "gateway", "share", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["shares"] == []
    assert not (tmp_path / ".dot_bridge/gateway-shares.sqlite3").exists()


def test_gateway_help_describes_returning_conversations(capsys):
    with pytest.raises(SystemExit):
        cli.main(["gateway", "share", "set", "--help"])
    words = " ".join(capsys.readouterr().out.split())
    assert "returning conversations" in words and "both credit types" in words


@pytest.mark.parametrize(("limit", "expected"), [(0, 1), (-1, 1), (1001, 1001), (1, 1), (1000, 1000)])
def test_cli_history_returns_the_requested_tail(tmp_path, capsys, limit, expected):
    from dot_bridge.env_access import AUDIT_SCHEMA_VERSION, AuditLog

    log = AuditLog(tmp_path)
    log.root.mkdir(parents=True)
    log.path.write_text("".join(json.dumps({"v": AUDIT_SCHEMA_VERSION, "row": n}) + "\n" for n in range(1010)))
    rc = cli.main(["--codex-home", str(tmp_path), "env", "history", "--limit", str(limit), "--json"])
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["count"] == expected
    assert [entry["row"] for entry in result["entries"]] == list(range(1010 - expected, 1010))


@pytest.mark.parametrize("port", [-1, 65536])
def test_invalid_serve_port(tmp_path, capsys, port):
    token = tmp_path / "token"
    token.write_text("fixture-only")
    assert (
        cli.main(["--codex-home", str(tmp_path), "serve", "--port", str(port), "--token-file", str(token), "--json"])
        != 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["code"] == "validation_error" and "0 to 65535" in result["error"]


@pytest.mark.parametrize("tool_set", ["workers", "full"])
def test_echo_refuses_explicit_mcp_set(monkeypatch, capsys, tool_set):
    from dot_bridge import echo

    monkeypatch.setattr(echo, "serve_echo", lambda args: 0)
    assert cli.main(["serve", "--force-plane", "echo", "--mcp-tool-set", tool_set, "--json"]) != 0
    result = json.loads(capsys.readouterr().out)
    assert "no MCP" in result["error"] and result["code"] == "validation_error"


def test_http_recovery_instructions(tmp_path):
    from provider_harness import Harness

    server = Harness(tmp_path)
    try:
        stale = server.post("/mcp", {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, {"Mcp-Session-Id": "missing"})
        assert stale.status_code == 404 and "without the Mcp-Session-Id" in stale.json()["error"]["message"]
        missing = server.get("/absent")
        assert missing.status_code == 404 and "GET /healthz" in missing.json()["error"]["message"]
        assert server.get("/healthz").is_success
    finally:
        server.stop()


def test_single_profile_serve_reports_waits(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from dot_bridge import gateway_restart, network_health

    server = Mock()
    server.server_port = 1234
    server.state.limit_waits.report = None
    server.state.limit_waits.snapshot.return_value = {"waiting": 1, "next_try": None}
    monkeypatch.setattr(cli, "create_http_server", lambda *a, **kw: server)
    monkeypatch.setattr(network_health, "monitor", lambda *a: lambda: None)
    monkeypatch.setattr(gateway_restart, "serve", lambda s: None)
    assert cli.main(["--codex-home", str(tmp_path), "serve", "--port", "0", "--token", "fixture-token"]) == 0
    server.state.limit_waits.report()
    assert status.status_screen(tmp_path)["gateway"]["limit_wait"]["waiting"] == 1


@pytest.mark.parametrize(
    ("command", "header", "key"),
    [
        (["profiles"], "PROFILE", "profiles"),
        (["machine", "list"], "MACHINE", "machines"),
        (["fleet", "list"], "WORKER", "agents"),
    ],
)
def test_terminal_summary_and_piped_json(command, header, key, tmp_path, monkeypatch, capsys):
    import sys

    argv = ["--codex-home", str(tmp_path), *command]
    for tty, flags in [(True, []), (True, ["--json"]), (False, [])]:
        monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
        assert cli.main([*argv, *flags]) == 0
        output = capsys.readouterr().out
        if tty and not flags:
            assert header in output and not output.lstrip().startswith("{")
        else:
            assert key in json.loads(output)


@pytest.mark.parametrize("detail", [{}, {"error_detail": "dot_worker_limit"}, {"error_detail": "<redacted>"}])
def test_receipt_of_a_worker_limit_needs_no_detail(detail):
    from dot_bridge.dots_workers import receipt_evidence

    receipt = {"error_code": "dot_worker_limit", "worker": "w", **detail, "retryable": True}
    assert receipt_evidence(receipt) == {"error_code": "dot_worker_limit", "worker": "w"}
    assert receipt_evidence({"prior_attempts": [receipt]})["prior_attempts"][0]["worker"] == "w"
