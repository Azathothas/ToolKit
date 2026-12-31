# SPDX-License-Identifier: 0BSD
"""G5 client contracts, offline only."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import pe_header

from dot_bridge import acceptance, cli, fleet, hosts, usage_report
from dot_bridge.analytics import AnalyticsLedger
from dot_bridge.errors import ValidationError
from dot_bridge.profiles import ProfileContext


def catalog(home):
    rows = [
        dict(slug="main", supported_reasoning_levels=["low", "medium", "high", "xhigh", "max", "ultra"]),
        dict(slug="fast", supported_reasoning_levels=["low"]),
        dict(slug="hidden", visibility="hide"),
    ]
    (home / "models_cache.json").write_text(json.dumps(dict(models=rows)))


@pytest.fixture
def profile(tmp_path, monkeypatch):
    from dot_bridge import claude

    home = tmp_path / "profile with spaces"
    home.mkdir()
    catalog(home)
    monkeypatch.setattr(
        claude, "backend_state", lambda h: dict(base_url="http://127.0.0.1:18426/v1", backend="dots", model="main")
    )
    monkeypatch.setattr(claude.gateway, "_wired", lambda h, p: True)
    monkeypatch.setattr(claude, "launcher_command", lambda: str(home / "fake bridge.exe"))
    monkeypatch.setattr(
        claude.gateway, "verified_gateway", lambda h, base, dot_only: dot_only and base.endswith("18426/v1")
    )
    monkeypatch.setattr(claude.gateway, "manage", lambda *a, **kw: pytest.fail("unexpected startup"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "client"))
    for k in list(os.environ):
        if claude._competing(k):
            monkeypatch.delenv(k)
    return home


def test_launcher(profile, monkeypatch):
    from dot_bridge import claude

    fake = profile / "fake claude.exe"
    fake.write_text("""import json,sys,os
plan=json.loads(sys.argv[sys.argv.index('--settings')+1])
assert 'fake bridge.exe' in plan['apiKeyHelper']
assert 'SYNTHETIC' not in str(sys.argv)
assert os.environ['ANTHROPIC_BASE_URL']=='http://127.0.0.1:18426'
assert os.environ['ANTHROPIC_MODEL']=='main'
assert os.environ['ANTHROPIC_DEFAULT_HAIKU_MODEL']=='fast@low'
assert not set(os.environ).intersection(['ANTHROPIC_API_KEY','ANTHROPIC_AUTH_TOKEN',
    'CLAUDE_CODE_OAUTH_TOKEN','CLAUDE_CODE_USE_VERTEX'])
assert sys.argv[-3:]==['-p','text with spaces','--json']
sys.exit(17)
""")
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.setenv(k, "SYNTHETIC")
    monkeypatch.setattr(hosts, "claude_candidate", lambda: (fake, "desktop"))
    calls = []
    monkeypatch.setattr(claude.gateway, "manage", lambda h, a, **kw: calls.append((h, a)) or {"token": "SYNTHETIC"})
    real_run = subprocess.run

    def run(argv, **kw):
        assert calls == [(profile, "token")]
        return real_run([sys.executable, "-I", *argv], **kw)

    monkeypatch.setattr(claude.subprocess, "run", run)
    args = ["--codex-home", str(profile), "claude", "--haiku-model", "fast", "--", "-p", "text with spaces", "--json"]
    assert cli.main(args) == 17
    assert os.environ["ANTHROPIC_API_KEY"] == "SYNTHETIC"
    monkeypatch.setattr(claude.gateway, "verified_gateway", lambda *a, **k: False)
    assert cli.main(args) == 1


def test_helper_rotation(profile, monkeypatch, capsys):
    from dot_bridge import claude

    args = ["--codex-home", str(profile), "claude", "--key-helper", "http://127.0.0.1:18426"]
    for value in ("fixture-a", "fixture-b"):
        monkeypatch.setattr(claude.gateway, "manage", lambda h, a, v=value, **kw: {"token": v})
        assert cli.main(args) == 0
        assert capsys.readouterr().out.strip() == value
    assert cli.main([*args[:-1], "http://127.0.0.1:1"]) == 1
    assert not capsys.readouterr().out


def test_setup_rollback(profile, monkeypatch, capsys):
    path = profile / "client" / "settings.json"
    path.parent.mkdir()
    original = b'\xef\xbb\xbf{ "env":{"ANTHROPIC_MODEL":"previous"},"theme":"dark" }\r\n'
    path.write_bytes(original)

    def use(*extra, rc=0):
        assert cli.main(["--json", "--codex-home", str(profile), "use", "claude", *extra]) == rc
        return json.loads(capsys.readouterr().out)

    assert use("--dry-run")["changed"] and path.read_bytes() == original
    assert not (profile / ".dot_bridge").exists()
    assert use()["changed"] and not use()["changed"]
    doc = json.loads(path.read_bytes())
    assert doc["theme"] == "dark" and "ANTHROPIC_API_KEY" not in doc["env"]
    assert doc["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "main"
    assert use("--status")["status"] == "managed"
    use("--rollback")
    assert path.read_bytes() == original
    use("--haiku-model", "fast")
    doc = json.loads(path.read_bytes())
    doc["theme"] = "light"
    path.write_text(json.dumps(doc))
    use("--rollback")
    assert json.loads(path.read_bytes()) == {"theme": "light", "env": {"ANTHROPIC_MODEL": "previous"}}
    path.unlink()
    use()
    use("--rollback")
    assert not path.exists()
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fixture")
    assert "fixture" not in str(use(rc=1))
    assert not path.exists()


def test_explicit_preset(profile):
    from dot_bridge import claude

    aliases = profile / ".dot_bridge" / "model-aliases.json"
    aliases.parent.mkdir()
    aliases.write_text('{"claude-*":{"model":"main","effort":"high"}}')
    assert claude._plan(profile, "claude-sonnet", None)["env"]["ANTHROPIC_MODEL"] == "claude-sonnet"
    assert claude._plan(profile, None, "fast")["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "fast@low"
    for name in ("hidden", "missing", "claude-fast"):
        with pytest.raises(ValidationError):
            claude._plan(profile, None, name)
    assert "claude-*" in aliases.read_text()


def test_incomplete_backup_blocks_rollback(profile):
    from dot_bridge import claude

    args = cli._build_parser().parse_args(["use", "claude"])
    result = claude.setup(profile, args)
    path, backup = Path(result["path"]), Path(result["backup_path"])
    installed = path.read_bytes()
    backup.write_text(json.dumps({"settings": result["settings"], "original": "{"}))
    assert not claude.inspect_settings(profile, path)["ok"]
    args.rollback = True
    with pytest.raises(ValidationError, match="backup"):
        claude.setup(profile, args)
    backup.unlink()
    assert claude.inspect_settings(profile, path)["status"] == "missing_backup"
    with pytest.raises(ValidationError, match="backup"):
        claude.setup(profile, args)
    assert path.read_bytes() == installed


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_fleet_efforts(tmp_path, level):
    catalog(tmp_path)
    for action, flag in (("run", "--brief"), ("send", "--message")):
        args = cli._build_parser().parse_args(["fleet", action, "x", flag, "task", "--effort", level])
        assert hosts.checked_model(tmp_path, "main", args.effort) == ("main", level)
    for name, bad in (("hidden", "low"), ("missing", "low"), ("fast", "high"), ("main", "ultra")):
        with pytest.raises(ValidationError):
            hosts.checked_model(tmp_path, name, bad)
    with pytest.raises(ValidationError):
        hosts.checked_model(tmp_path / "empty", "main", "low")


def test_fleet_command(tmp_path):
    from test_f13 import record

    _, row = record(tmp_path)
    for thread in (None, "fixture"):
        row.update(thread=thread, skip_git_repo_check=True, sandbox="workspace-write")
        argv = fleet.command(row)
        assert "--skip-git-repo-check" in argv and 'sandbox_mode="workspace-write"' in argv
        assert "usage_url" not in str(argv)


def test_alias_only_cache_cannot_prove_model(tmp_path):
    (tmp_path / "models_cache.json").write_text('{"models":[{"slug":"fake","dot_bridge_alias":true}]}')
    with pytest.raises(ValidationError, match="catalog"):
        hosts.checked_model(tmp_path, "missing", "low")


def test_fleet_installed_codex_on_echo(monkeypatch):
    """Exercise fleet's actual overrides with the wire doctor's isolated environment."""
    exe = "codex.exe" if os.name == "nt" else "codex"
    paths = [Path(value) for key in ("DOT_BRIDGE_CODEX_BIN", "DOT_RECORDER_CODEX") if (value := os.getenv(key))]
    if resources := os.getenv("CODEX_ELECTRON_RESOURCES_PATH"):
        paths.extend(Path(resources) / name for name in ("codex.exe", "codex"))
    if binary_on_path := shutil.which(exe):
        paths.append(Path(binary_on_path))
    if os.name == "nt":
        paths.append(Path(os.environ["LOCALAPPDATA"]) / "DotBridge/tools/codex.exe")
        if not any(path.is_file() for path in paths):
            query = "Get-AppxPackage -Name OpenAI.Codex | Select-Object -ExpandProperty InstallLocation"
            roots = subprocess.check_output(["powershell.exe", "-NoProfile", "-Command", query], text=True)
            for root in roots.splitlines():
                paths.extend(Path(root) / folder / exe for folder in ("app/resources", "resources", ""))
    else:
        paths.append(Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share") / "dot-bridge/tools/codex")
        if sys.platform == "darwin":
            paths.extend(
                app / "Codex.app/Contents/Resources/codex"
                for app in (Path("/Applications"), Path.home() / "Applications")
            )
    if not any(path.is_file() for path in paths):
        pytest.skip("No Codex CLI installed")
    binary = acceptance.cli_codex()
    assert binary
    run = subprocess.run

    def execute(argv, **options):
        if argv[0] != binary or "--version" in argv:
            return run(argv, **options)
        home = options["cwd"]
        account = home / "provider account"
        account.mkdir()
        origin = options["env"]["HTTP_PROXY"]
        helper = account / "fixture.py"
        helper.write_text("import os;print(os.environ['DOT_BRIDGE_HTTP_TOKEN'])")
        (account / "config.toml").write_text(
            f'[model_providers.dot_bridge]\nbase_url="{origin}/v1"\n'
            f"[model_providers.dot_bridge.auth]\ncommand={json.dumps(sys.executable)}\n"
            f"args={json.dumps(['-I', str(helper)])}\n",
            encoding="utf8",
        )
        row = dict(
            binary=binary,
            account=str(account),
            report=str(home / "result.md"),
            model="gpt-5.4",
            effort="low",
            sandbox="read-only",
            skip_git_repo_check=True,
        )
        command = fleet.command(row)
        command[2:2] = ["--ephemeral", "-c", "analytics.enabled=false", "-c", "check_for_update_on_startup=false"]
        options.pop("stdin")
        return run(command, input=b"Offline fixture.", **options)

    monkeypatch.setattr(subprocess, "run", execute)
    ok, detail = acceptance._wire_client("codex-cli", "plain", 40, binary, {})
    assert ok, detail


@pytest.mark.parametrize(
    "error",
    [
        "Not inside a trusted directory and --skip-git-repo-check was not specified.",
        "Error: unknown configuration field "
        + chr(96)
        + "model_providers.*.usage_url"
        + chr(96)
        + " for -c/--config. Use a dedicated flag or set the key in config.toml.",
        "",
    ],
)
def test_fleet_diagnostic(tmp_path, monkeypatch, error, capsys):
    from test_f13 import record

    folder, row = record(tmp_path)
    monkeypatch.setattr(fleet, "command", lambda r: [sys.executable, "-I", "-c", f"import sys;sys.exit({error!r})"])
    fleet.supervise(folder)
    result = fleet.view(folder, fleet.load(folder))
    assert result["status"] == ("launch failed" if error else "check_delivery")
    assert result["attempt"] == (2 if error else 1)
    assert error in result["error"]
    assert fleet.watch([folder], SimpleNamespace(once=True, as_json=False)) == 1
    assert "Codex exited" in capsys.readouterr().out
    stopped = fleet.stop(folder)
    assert stopped["status"] == ("stopped" if error else "check_delivery")
    assert stopped["admission"] == ("unsent" if error else "uncertain")


def test_live_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance, "_openai", lambda *a, **k: pytest.fail("sent"))
    result = acceptance.run_acceptance(tmp_path, clients="codex-cli,openai", live=True)
    assert not result["ok"]
    assert [r["status"] for r in result["checks"]] == ["fail", "skip"]
    assert all("openai" in r["detail"] and "use dots" in r["detail"] for r in result["checks"])
    (tmp_path / "config.toml").write_text('model_provider="dot_bridge"')
    result = acceptance.run_acceptance(tmp_path, clients="openai", live=True)
    assert "gateway start" in result["checks"][0]["detail"]


def test_wire_discovery(tmp_path, monkeypatch):
    binary = tmp_path / "claude.exe"
    binary.write_bytes(pe_header())
    monkeypatch.setattr(hosts.shutil, "which", lambda n: None)
    monkeypatch.setattr(hosts, "claude_desktop_cli", lambda: str(binary))
    monkeypatch.setattr(acceptance, "cli_codex", lambda: None)
    assert acceptance._wire_binary("claude-code") == (binary, "desktop")
    monkeypatch.setattr(hosts, "claude_desktop_cli", lambda: None)
    report = acceptance.run_wire_test()
    assert report["ok"] and report["status"] == "skipped" and not report["tested"]
    assert all(check["status"] == "skip" for check in report["checks"])
    monkeypatch.setattr(hosts.shutil, "which", lambda n: str(binary) if n == "claude" else None)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 2))
    report = acceptance.run_wire_test()
    assert not report["ok"] and report["checks"][-1]["source"] == "path"


def test_first_refusal(tmp_path, monkeypatch):
    import httpx

    binary = tmp_path / "fake claude.exe"
    binary.write_bytes(pe_header())
    monkeypatch.setattr(acceptance, "_wire_binary", lambda c: (binary, "desktop") if c == "claude-code" else None)
    run = subprocess.run

    def client(argv, **kw):
        if argv[0] != str(binary):
            return run(argv, **kw)
        env, cwd = kw["env"], kw["cwd"]
        assert env["HOME"] == str(cwd)
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, b"2.1.347 (Claude Code)")
        body = {
            "model": "echo",
            "stream": True,
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "private sample"}],
        }
        with httpx.Client(
            base_url=env["ANTHROPIC_BASE_URL"],
            trust_env=False,
            headers={"x-api-key": env["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
        ) as http:
            if "--verbose" in argv:
                assert "stream-json" in argv
                assert (
                    http.post(
                        "/v1/messages", json=body | {"thinking": {"type": "adaptive", "display": "bad"}}
                    ).status_code
                    == 400
                )
            assert http.post("/v1/messages", json=body).status_code == 200
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", client)
    report = acceptance.run_wire_test()
    assert not report["ok"] and "private sample" not in str(report)
    checks = {r["check"]: r for r in report["checks"] if r["client"] == "claude-code"}
    assert "thinking.display" in checks.pop("stream-json")["detail"]
    for check in checks.values():
        assert check["status"] == "pass" and check["version"] == "2.1.347", check["detail"]
    assert "display=updates" in checks["thinking"]["features"]


@pytest.mark.parametrize("case", ["usage", "tool"])
def test_codex_replay(case):
    evidence = {"version": "fixture"}
    assert acceptance._wire_client("codex-cli", case, 5, Path("fixture"), evidence)[0]


@pytest.mark.parametrize("other", ["native", "ambiguous", "foreign", "loser"])
def test_usage_matches_unique_winner(tmp_path, monkeypatch, other):
    ctx = ProfileContext("one", tmp_path, "test")
    second = tmp_path / "other"
    second.mkdir()
    monkeypatch.setattr(usage_report, "discover_profiles", lambda _: [ctx, ProfileContext("two", second, "test")])
    path = tmp_path / "client" / "projects" / "session.jsonl"
    path.parent.mkdir(parents=True)
    message = dict(
        type="assistant",
        timestamp="2026-12-10T10:00:00Z",
        requestId="test-request",
        message=dict(model="claude-x", id="msg_resp_fixture", usage=dict(input_tokens=10, output_tokens=2)),
    )
    native = dict(
        message, requestId="native", message=dict(message["message"], id="msg_other", usage=dict(input_tokens=1))
    )
    path.write_text("\n".join(json.dumps(x) for x in [message, message, native]))

    def add(home, name, winner=True):
        AnalyticsLedger(home).record_turn(
            profile=name,
            plane="dot_worker",
            status="completed",
            surface="messages",
            client_home=tmp_path / "absent" if other == "foreign" else tmp_path,
            model="main",
            response_id="resp_fixture",
            winner=winner,
            usage={"input_tokens": 10, "output_tokens": 2},
        )

    add(tmp_path, "one")
    if other in {"ambiguous", "loser"}:
        add(second, "two", other == "ambiguous")

    def collect(**kw):
        return usage_report.collect(ctx, all_profiles=True, claude_dirs=[str(tmp_path / "client")], **kw)

    result = collect(sources={"bridge", "claude"})
    assert sum(r.total for r in result.records) == dict(native=13, ambiguous=37, foreign=25, loser=25)[other]
    if other in {"native", "loser"}:
        matched = next(r for r in result.records if r.model == "main" and r.requests)
        assert matched.session_key and matched.route == "dot_worker"
        filtered = collect(sources={"bridge"}, wire="messages", session_join=True)
        assert filtered.records[0].session_key == matched.session_key
    else:
        assert result.sources["claude"]["unverified_messages"] == 1


def test_send_checks_new_account_before_stop(tmp_path, monkeypatch):
    from test_f13 import config, record

    folder, row = record(tmp_path)
    catalog(tmp_path)
    row.update(thread="fixture", model="main", effort="high", status="backoff")
    fleet._atomic_write_json(folder / "state.json", row)
    other = config(tmp_path / "other", 2345)
    (other / "models_cache.json").write_text('{"models":[{"slug":"main","supported_reasoning_levels":["low"]}]}')
    brief = tmp_path / "brief"
    brief.write_text("fixture")
    monkeypatch.setattr(fleet, "stop", lambda *_: pytest.fail("stopped before validation"))
    monkeypatch.setattr(fleet, "busy", lambda *_: True)
    args = cli._build_parser().parse_args(["fleet", "send", "test", "--message", str(brief), "--account", str(other)])
    with pytest.raises(ValidationError, match="high"):
        fleet.submit(folder, args, tmp_path)
    assert fleet.load(folder) == row


def test_fleet_preserves_uncertain_exit_and_scrubs():
    row = dict(attempt_admission="uncertain", admission="uncertain")
    assert fleet._exit(row, 0, b"", True) == "stream error"
    assert "Check" in row["error"]
    assert fleet._exit(row, 1, b"password=hidden", False) == "nonzero exit"
    assert "hidden" not in row["error"]
    assert row["admission"] == "uncertain"


@pytest.mark.parametrize(("model_calls", "expected_status"), [(1, "complete"), (None, "partial")])
def test_session_filter_partial(tmp_path, capsys, model_calls, expected_status):
    from dot_bridge.profiles import resolve_profile

    home = resolve_profile(codex_home=tmp_path)
    AnalyticsLedger(tmp_path).record_turn(
        profile=home.name,
        plane="dot_worker",
        status="completed",
        surface="messages",
        client_home=tmp_path,
        model="gpt-6-sol",
        response_id="resp_fixture",
        model_calls=model_calls,
        usage={"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 2},
    )
    path = tmp_path / "client" / "projects" / "session.jsonl"
    path.parent.mkdir(parents=True)
    message = dict(
        type="assistant",
        timestamp="2026-12-10T10:00:00Z",
        message=dict(model="claude-x", usage=dict(input_tokens=10, output_tokens=2)),
    )

    def report():
        assert (
            cli.main(
                [
                    "--json",
                    "--codex-home",
                    str(tmp_path),
                    "usage",
                    "--offline",
                    "--by",
                    "session",
                    "--source",
                    "bridge",
                    "--wire",
                    "messages",
                    "--claude-dir",
                    str(path.parents[1]),
                ]
            )
            == 0
        )
        return json.loads(capsys.readouterr().out)

    path.write_text(json.dumps(message))
    assert report()["status"] == "partial"
    message["message"]["id"] = "msg_resp_fixture"
    path.write_text((json.dumps(message) + "\n") * 2)
    data = report()
    # Matching the transcript resolves the session gap, but cannot supply missing ledger counters.
    assert data["status"] == expected_status and data["sources"]["claude"]["matched_messages"] == 1
    assert "resp_fixture" not in str(data)


def test_conflict_and_local_scope(profile, monkeypatch):
    from dot_bridge import claude

    monkeypatch.chdir(profile)
    args = cli._build_parser().parse_args(["use", "claude", "--scope", "local"])
    result = claude.setup(profile, args)
    path = profile / ".claude" / "settings.local.json"
    assert path.is_file() and result["changed"]
    data = json.loads(path.read_bytes())
    data["env"]["ANTHROPIC_MODEL"] = "other"
    path.write_text(json.dumps(data))
    assert not claude.inspect_settings(profile, path)["ok"]
    assert claude.inspect_providers(profile, [], False)["status"] == "drift"
    args.rollback = True
    with pytest.raises(ValidationError):
        claude.setup(profile, args)
    assert json.loads(path.read_bytes()) == data


def test_wire_missing_ledger(tmp_path, capsys):
    argv = ["--json", "--codex-home", str(tmp_path), "usage", "--offline", "--wire", "messages"]
    assert cli.main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "partial"
    assert any("ledger is missing" in warning for warning in result["warnings"])


def test_helper_wire_headers_and_reminder():
    from test_w3_i import HEADERS, MESSAGE_BODY, MESSAGES, VERSION, listening

    from dot_bridge.anthropic import parse_messages

    reminder = {"role": "system", "content": [{"type": "text", "text": "reminder"}]}
    body = {**MESSAGE_BODY, "system": "first", "messages": [*MESSAGE_BODY["messages"], reminder]}
    parsed = parse_messages(body, VERSION, principal_id="fixture")
    assert parsed.body["instructions"] == "first\n\nreminder"
    with pytest.raises(ValidationError):
        parse_messages({**body, "messages": [{"role": "system", "content": "alone"}]}, VERSION, principal_id="fixture")
    with listening() as http:
        headers = HEADERS | VERSION | {"x-api-key": "fixture"}
        for path in (MESSAGES, MESSAGES + "/count_tokens"):
            assert http.post(path, json=body, headers=headers).status_code == 200
            assert http.post(path, json=body, headers=headers | {"x-api-key": "different"}).status_code == 401
            repeated = [*headers.items(), ("x-api-key", "fixture")]
            assert http.post(path, json=body, headers=repeated).status_code == 401
