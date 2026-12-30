# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from shutil import which
from types import SimpleNamespace

import pytest
from provider_harness import Harness
from test_agent_tools import long_waits
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_h6_update import update as update
from test_worker_plane import call, client, done, notif
from test_worker_plane import fakes as fakes
from test_worker_plane import worker_bundle as worker_bundle

from dot_bridge import hosts, updater
from dot_bridge.analytics import AnalyticsLedger, QuotaInspector
from dot_bridge.asb import TurnUsage
from dot_bridge.profiles import ProfileContext
from dot_bridge.usage_sources import monthly_dot_estimate, read_bridge


def test_activity_and_prices(tmp_path, services, capsys, monkeypatch):
    server = Harness(tmp_path)
    try:
        ledger = AnalyticsLedger(server.home)
        backend, asb = services
        backend.get_usage.return_value = backend.get_rate_limit_reset_credits.return_value = {}
        backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
        asb.read_account_rate_limits.return_value = {}
        server.bundle.quota = QuotaInspector(backend, asb, ledger)
        fields = dict(profile="default", model="gpt-6-sol", plane="dot_worker", status="completed")
        usage = dict(
            input_tokens=17439758, cached_input_tokens=100, peak_input_tokens=231801, output_tokens=20, model_calls=87
        )
        ledger.record_turn(**fields, submission_id="one", usage=usage)
        # A replay of the same terminal attempt must still count once.
        ledger.record_turn(**fields, submission_id="one", usage=usage)
        ledger.record_turn(
            **fields,
            response_id="two",
            usage=dict(
                input_tokens=300000, cached_input_tokens=20, output_tokens=10, peak_input_tokens=280001, model_calls=2
            ),
        )
        inputs, cached, out = 17739758, 120, 30
        expected = round(((17439758 - 100) * 2 + 100 * 0.2 + 20 * 10 + (300000 - 20) * 4 + 20 * 0.4 + 10 * 15) / 1e6, 6)
        for command in ("usage", "stats", "analytics"):
            _, report = invoke(server.home, capsys, command, "--since", "24h", "--offline")
            totals = report["totals"]
            assert totals["cost_usd"] == expected
            assert totals["total"] == inputs + out
        code, quota = invoke(server.home, capsys, "quota")
        assert code == 0, quota
        estimate = quota["cost"]["historical_estimate"]
        assert estimate["status"] == "estimated" and estimate["cost_usd"] == expected
        assert estimate["window"]["start"] < estimate["window"]["end"]
        _, fleet = invoke(server.home, capsys, "fleet", "list")
        _, doctor = invoke(server.home, capsys, "doctor")
        gateway = server.get("/v1/codex/usage").json()
        assert gateway["usage_periods"][0]["current_usage_amount"]["amount"] == f"{expected:.2f}"
        for block in (
            quota["dot"],
            doctor["dot_quota"],
            fleet["dot"],
            server.get("/v1/quota").json()["dot"],
            gateway["dot"],
        ):
            assert block["activity"] == dict(
                worker_completions=2,
                room_completions=0,
                tool_pauses=0,
                cached_input=cached,
                uncached_input=inputs - cached,
                output=out,
                unmeasured=0,
                window="24h",
            )
    finally:
        server.stop()


def test_exact_call_tiers(tmp_path):
    meter = TurnUsage()
    for prompt in (272000, 272001):
        meter.update({"last": {"inputTokens": prompt, "cachedInputTokens": 100, "outputTokens": 5}})
    ledger = AnalyticsLedger(tmp_path)
    fields = dict(profile="default", plane="worker", status="completed", model="gpt-6-sol")
    ledger.record_turn(**fields, submission_id="one", usage=meter.report())
    ledger.record_turn(**fields, submission_id="old", usage=meter.report(), ts="2000-01-01T00:00:00Z")
    # A replay arriving this month still belongs to its first terminal's month.
    ledger.record_turn(**fields, submission_id="old", usage=meter.report())
    expected = round((271900 * 2 + 271901 * 4 + 100 * (0.2 + 0.4) + 5 * (10 + 15)) / 1e6, 6)
    assert monthly_dot_estimate(tmp_path)["cost_usd"] == expected
    ledger.record_turn(**dict(fields, model="unpriced-test-model"), submission_id="two", usage=meter.report())
    assert monthly_dot_estimate(tmp_path)["status"] == "partial"


@pytest.mark.parametrize("terminal,observed", [("FAILED", True), ("INTERRUPTED", True), ("FAILED", False)])
def test_unsuccessful_worker_usage(tmp_path, worker_bundle, terminal, observed):
    worker_bundle.ledger = AnalyticsLedger(tmp_path)

    def events(thread, turn, text):
        calls = [
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={"last": {"inputTokens": n, "outputTokens": 2}},
            )
            for n in (10, 20)
        ]
        return (calls if observed else []) + [done(thread, turn, "TURN_STATUS_" + terminal)]

    worker_bundle.asb.script = events
    agent = client(tmp_path, "test", worker_bundle)
    try:
        assert not call(agent, "spawn", name="solo", prompt="fixture", backend="dots")["isError"]
        with long_waits(agent):
            response = call(agent, "wait", timeout=30, verbose=True)
        assert response["structuredContent"].get("ready"), response
        row = next(r for r in worker_bundle.ledger.read_records() if r["status"] != "started")
        assert row["usage_known"] is observed, (
            row["status"],
            row.get("error_code"),
            len(worker_bundle.asb.added),
            response["structuredContent"]["ready"][0].get("error"),
        )
        assert row["usage_partial"] is observed
        records, _ = read_bridge(tmp_path, "default")
        assert sum(rec.total for rec in records) == (34 if observed else 0)
    finally:
        agent.close()


def test_claude_repairs(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    ctx = ProfileContext("test", home, "test")
    default = tmp_path / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(default))
    second = tmp_path / "custom profile"
    empty = tmp_path / "claude-profiles/empty/.claude"
    empty.mkdir(parents=True)
    monkeypatch.setattr(hosts, "find_claude_cli", lambda _: None)
    for root in (default, second):
        root.mkdir()
        hosts.install_claude(ctx, "claude-code", root, "user", "full", False, False)
    (default / "skills").mkdir()
    link, target = second / "skills", default / "skills"
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", link, target], check=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    args = SimpleNamespace(force=False, unattended=True)
    launcher = home / "dot_bridge.exe"
    for folder in (default, second):
        config = hosts.claude_path("claude-code", folder)
        data = json.loads(config.read_bytes())
        entry = data["mcpServers"]["dot_bridge"]
        entry["command"] = str(home / "old/dot_bridge.exe")
        entry["args"] = entry["args"][entry["args"].index("--codex-home") :]
        config.write_text(json.dumps(data))

    def repair(apply):
        return updater.clients(sys.executable, [home], launcher, args, apply)

    preview = repair(False)
    key = "skills/dot-bridge/SKILL.md"
    assert preview[str(second)]["documents"][key]["shared"]
    assert str(empty) not in preview and not (default / key).exists()
    report = repair(True)
    assert not (empty / ".claude.json").exists()
    for folder in (default, second):
        entry = json.loads(hosts.claude_path("claude-code", folder).read_bytes())["mcpServers"]["dot_bridge"]
        assert "full" in entry["args"] and entry["command"] == str(launcher)
        assert report[str(folder)]["documents"]["CLAUDE.md"]["verified_sha256"]
        assert report[str(folder)]["documents"][key]["verified_sha256"]
    imported = second / "CLAUDE.md"
    imported.write_text("@~/.claude/CLAUDE.md\n")
    assert repair(True)[str(second)]["documents"]["CLAUDE.md"]["verified_sha256"]
    assert imported.read_text() == "@~/.claude/CLAUDE.md\n"
    (default / key).write_text("local edit")
    with pytest.raises(ValueError, match="modified skills"):
        repair(False)
    # A linked profile can outlive the MCP entry in the physical owner.
    (default / key).unlink()
    hosts.claude_path("claude-code", default).unlink()
    assert repair(False)[str(second)]["documents"][key]["shared_source_action"] == "install"
    assert repair(True)[str(second)]["documents"][key]["verified_sha256"]
    assert not hosts.claude_path("claude-code", default).exists()


@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize("extension", [".ps1", ".cmd"] if os.name == "nt" else [""])
def test_wrapper_identity(update, monkeypatch, same, extension):
    from dot_bridge.distribution import installed_command

    args, root, home, launcher = update
    args.dry_run = True
    target = installed_command()
    if same:
        monkeypatch.setattr(updater, "public_launcher", lambda _: target)
    else:
        assert target.resolve() != launcher.resolve()
    shim = root / ("dot_bridge" + extension)
    if extension == ".ps1":
        shim.write_text("& '" + str(target).replace("'", "''") + "' @args\nexit $LASTEXITCODE\n")
    elif extension == ".cmd":
        shim.write_text('@echo off\n@"' + str(target) + '" %*\nexit /b %ERRORLEVEL%\n')
    else:
        import shlex

        shim.write_text("#!/bin/sh\nexec " + shlex.quote(str(target)) + ' "$@"\n')
        shim.chmod(0o755)
    monkeypatch.setattr(updater.shutil, "which", which)
    monkeypatch.setenv("PATH", str(root) + os.pathsep + os.environ["PATH"])
    assert Path(updater.path_launcher()) == shim
    report = updater.update_release(args)
    if same:
        assert Path(report["path_wrapper"]) == shim and "error" not in report, report
    else:
        assert "first on PATH" in report["error"]


def test_retained_worker_peak_and_legacy_pricing(tmp_path, monkeypatch):
    ledger = AnalyticsLedger(tmp_path)
    ledger.record_turn(
        profile="test",
        model="gpt-6-sol",
        plane="dot_worker",
        status="completed",
        submission_id="fixture",
        usage=dict(input_tokens=500000, output_tokens=0, model_calls=2),
    )
    # A cumulative total alone supplies no long-context evidence.
    assert monthly_dot_estimate(tmp_path)["cost_usd"] == 1
    state = tmp_path / ".dot_bridge/agents"
    state.mkdir()
    turn = dict(
        submission_evidence={"worker": {"submission_id": "fixture"}},
        settings={"confirmed": {"worker": {"context": {"peak_input_tokens": 300000}}}},
    )
    (state / ("a" * 64 + ".json")).write_text(json.dumps({"turns": [turn]}))
    assert monthly_dot_estimate(tmp_path)["cost_usd"] == 2
    monkeypatch.setenv("DOT_BRIDGE_PRICING_BASIS", "base")
    assert monthly_dot_estimate(tmp_path)["cost_usd"] == 1
    monkeypatch.setenv("DOT_BRIDGE_PRICING_BASIS", "cumulative")
    assert monthly_dot_estimate(tmp_path)["cost_usd"] == 2


def test_worker_probe_reports_each_scope(fakes):
    from dot_bridge.worker_plane import workers_command

    pool, backend, _ = fakes

    def events(thread, turn, text):
        marker = "".join(text.split("'")[1:4:2])
        samples = [
            notif(
                "threadTokenUsageUpdated",
                threadId=thread,
                turnId=turn,
                tokenUsage={"last": {"inputTokens": n}, "total": {"inputTokens": total}, "modelContextWindow": 272000},
            )
            for n, total in [(30, 130), (20, 150)]
        ]
        return [
            *samples,
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=marker),
            done(thread, turn),
        ]

    backend.script = events
    report = workers_command(pool, "probe")
    assert report["ok"], report["checks"]
    result = report["confirmed"]
    assert result["usage"]["input_tokens"] == 50
    assert result["last_call_usage"]["input_tokens"] == 20
    assert result["thread_total"]["input_tokens"] == 150


def test_cancel_after_usage(tmp_path, worker_bundle, monkeypatch):
    observed, recorded = threading.Event(), threading.Event()
    update_meter = TurnUsage.update
    ledger = worker_bundle.ledger = AnalyticsLedger(tmp_path)
    record_turn = ledger.record_turn

    def meter(self, *args, **kwargs):
        delta = update_meter(self, *args, **kwargs)
        if delta:
            observed.set()
        return delta

    def record(**kwargs):
        result = record_turn(**kwargs)
        if kwargs["status"] != "started":
            recorded.set()
        return result

    monkeypatch.setattr(TurnUsage, "update", meter)
    monkeypatch.setattr(ledger, "record_turn", record)
    worker_bundle.asb.script = lambda thread, turn, text: [
        notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage={"last": {"inputTokens": 42}})
    ]
    agent = client(tmp_path, "test", worker_bundle)
    try:
        assert not call(agent, "spawn", name="solo", prompt="fixture", backend="dots")["isError"]
        assert observed.wait(5)
        assert not call(agent, "close", name="solo")["isError"]
        assert recorded.wait(10)
        (row,) = ledger.read_records()
        assert row["status"] == "cancelled" and row["usage_known"] and row["usage_partial"]
        assert row["total_tokens"] == 42
    finally:
        agent.close()


def test_activity_keeps_unkeyed_estimated_and_unknown_rows_unmeasured():
    from dot_bridge.dot_limits import _activity

    measured = dict(
        plane="worker", status="completed", usage_known=True, input_tokens=10, cached_input_tokens=2, output_tokens=1
    )
    rows = [
        measured,
        dict(measured, submission_digest="a", estimated_tokens=True),
        dict(measured, submission_digest="b", usage_known=False),
    ]
    activity = _activity([(1, row) for row in rows], 2)
    assert activity["unmeasured"] == activity["worker_completions"] == 3
    assert activity["cached_input"] == activity["uncached_input"] == activity["output"] == 0
