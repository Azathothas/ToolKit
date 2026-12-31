# SPDX-License-Identifier: 0BSD
"""The Desktop side: local catalog by default, own-token mode with the usage route, the backend switch,
doctor's Desktop checks and the acceptance harness. Offline: temporary homes and fakes only."""

from __future__ import annotations

import json
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_codex_native_provider import _make_fake_dispatcher

from dot_bridge import acceptance, desktop
from dot_bridge.catalog import ModelCatalog, local_catalog_path, merged_rows, read_local_catalog
from dot_bridge.errors import ValidationError
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, month_bounds, parse_token_specs
from dot_bridge.install_mcp import (
    build_model_provider_entry,
    catalog_rows_for_home,
    switch_default_provider,
    update_codex_provider_config,
)

ROW = {
    "slug": "m-one",
    "visibility": "list",
    "context_window": 272000,
    "max_context_window": 872000,
    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "xhigh"}],
}
HIDDEN = dict(ROW, slug="m-hidden", visibility="hide")


@pytest.fixture(autouse=True)
def isolated_desktop_port(monkeypatch):
    # These synthetic profiles use a fixed URL. The host can have a real gateway there.
    from dot_bridge import gateway

    check = gateway._port_free
    monkeypatch.setattr(gateway, "_port_free", lambda port: port == 18426 or check(port))


def _home(tmp_path: Path, rows: list[dict[str, Any]] | None = None, config: str = "") -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    if rows is not None:
        (home / "models_cache.json").write_text(json.dumps({"models": rows}), encoding="utf-8")
    (home / "config.toml").write_text(config, encoding="utf-8")
    return home


def _config(home: Path) -> dict[str, Any]:
    return tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- install-provider


def test_set_default_writes_the_local_catalog_the_gateway_would_serve(tmp_path):
    home = _home(tmp_path, [ROW, HIDDEN, dict(ROW, slug="m-one@cloud")], 'model = "m-one"\n')
    res = update_codex_provider_config(home, set_default=True)
    cfg = _config(home)
    assert Path(cfg["model_catalog_json"]) == local_catalog_path(home)
    assert res["local_catalog"]["written"] and res["local_catalog"]["models"] == 2
    rows = read_local_catalog(local_catalog_path(home))
    # Exactly the worker plane's advertisement: the max window pinned, hidden rows kept hidden, no stale alias.
    assert rows == ModelCatalog.advertise([ROW, HIDDEN], plane="worker")
    assert [r["slug"] for r in rows] == ["m-one", "m-hidden"] and rows[0]["context_window"] == 872000
    assert not update_codex_provider_config(home, set_default=True)["changed"]


def test_local_catalog_follows_the_recorded_gateway_settings(tmp_path):
    home = _home(tmp_path, [ROW])
    (home / ".dot_bridge").mkdir()
    settings = {"mode": "room", "default_context_window": 500000, "expose_cloud_models": True}
    (home / ".dot_bridge" / "managed.json").write_text(json.dumps({"settings": settings}), encoding="utf-8")
    rows = catalog_rows_for_home(home)
    want = ModelCatalog.advertise([ROW], plane="room", default_context_window=500000, cloud_aliases=True)
    assert rows == want and [r["slug"] for r in rows] == ["m-one", "m-one-cloud"]


def test_opt_out_user_owned_and_no_rows(tmp_path):
    home = _home(tmp_path, [ROW])
    update_codex_provider_config(home, set_default=True, local_catalog=False)
    assert "model_catalog_json" not in _config(home)

    user = _home(tmp_path / "u", [ROW], 'model_catalog_json = "C:/mine.json"\n')
    res = update_codex_provider_config(user, set_default=True)
    assert _config(user)["model_catalog_json"] == "C:/mine.json" and "user" in res["local_catalog"]["note"]
    with pytest.raises(ValidationError):
        update_codex_provider_config(user, set_default=True, local_catalog=True)

    empty = _home(tmp_path / "e")
    res = update_codex_provider_config(empty, set_default=True)
    assert "model_catalog_json" not in _config(empty) and "no catalog rows" in res["local_catalog"]["note"]
    # Not the default provider: nothing to write, and an explicit request is refused.
    other = _home(tmp_path / "o", [ROW])
    update_codex_provider_config(other)
    assert "model_catalog_json" not in _config(other)
    with pytest.raises(ValidationError):
        update_codex_provider_config(other, local_catalog=True)


def test_own_token_mode_adds_the_usage_route_and_signed_in_mode_never_does():
    own = build_model_provider_entry(base_url="http://127.0.0.1:18426/v1")
    assert own["usage_url"] == "http://127.0.0.1:18426/v1/codex/usage" and own["env_key"]
    signed = build_model_provider_entry(requires_openai_auth=True)
    assert "usage_url" not in signed
    assert "usage_url" not in build_model_provider_entry(usage_url=False)
    assert build_model_provider_entry(usage_url="http://127.0.0.1:1/u")["usage_url"] == "http://127.0.0.1:1/u"
    with pytest.raises(ValidationError):
        build_model_provider_entry(requires_openai_auth=True, usage_url="http://127.0.0.1:1/u")
    with pytest.raises(ValidationError):
        build_model_provider_entry(env_key=None, usage_url="http://127.0.0.1:1/u")


def test_switch_default_provider_keeps_everything_else(tmp_path):
    home = _home(tmp_path, [ROW], '# keep\nmodel = "m-one"\n\n[features]\nx = true\n')
    update_codex_provider_config(home, set_default=True)
    res = switch_default_provider(home, "openai", drop_managed_catalog=True)
    cfg = _config(home)
    assert res["changed"] and Path(res["backup_path"]).is_file()
    assert cfg["model_provider"] == "openai" and "model_catalog_json" not in cfg
    assert "dot_bridge" in cfg["model_providers"] and cfg["features"] == {"x": True}
    assert "# keep" in (home / "config.toml").read_text(encoding="utf-8")
    assert not switch_default_provider(home, "openai", drop_managed_catalog=True)["changed"]


# --------------------------------------------------------------------------- dot_bridge use


def test_use_switches_both_ways_idempotently_with_backups(tmp_path):
    config = '[model_providers.dot_bridge]\nname = "Dot Bridge"\nbase_url = "http://127.0.0.1:18426/v1"\n'
    config += 'model_catalog_url = "http://127.0.0.1:18426/v1/codex/models/all"\nwire_api = "responses"\n'
    config += 'requires_openai_auth = true\nenv_key = "DOT_BRIDGE_HTTP_TOKEN"\n'
    home = _home(tmp_path, [ROW, HIDDEN], 'model = "m-one"\n' + config)
    served = ModelCatalog.advertise([ROW], plane="worker", expose_hidden=True)
    asked: list[tuple[str, bool]] = []

    def fetch(_home, base, all_models):
        asked.append((base, all_models))
        return served

    first = desktop.use_backend(home, "dots", gateway_fetch=fetch)
    assert first["changed"] and first["restart_required"]
    assert first["after"] == "dots (own token, usage_url, local catalog)"
    assert asked == [("http://127.0.0.1:18426/v1", True)]
    entry = _config(home)["model_providers"]["dot_bridge"]
    assert entry["requires_openai_auth"] is False and entry["usage_url"].endswith("/v1/codex/usage")
    assert entry["model_catalog_url"].endswith("/codex/models/all")
    assert read_local_catalog(local_catalog_path(home)) == served
    assert first["changes"][0]["local_catalog"]["source"] == "gateway"
    assert not desktop.use_backend(home, "dots", gateway_fetch=fetch)["changed"]

    back = desktop.use_backend(home, "codex", gateway_fetch=fetch)
    assert back["changed"] and back["after"] == "codex"
    cfg = _config(home)
    assert (
        cfg["model_provider"] == "openai" and "model_catalog_json" not in cfg and "dot_bridge" in cfg["model_providers"]
    )
    assert not desktop.use_backend(home, "codex")["changed"]

    again = desktop.use_backend(home, "dots", signed_in=True, gateway_fetch=lambda *a: None)
    assert again["after"] == "dots (signed in, local catalog)" and "advisory" in again
    assert again["changes"][0]["local_catalog"]["source"] == "models_cache"
    assert "usage_url" not in _config(home)["model_providers"]["dot_bridge"]
    backups = list(home.glob("config.toml.dot_bridge-backup-*"))
    assert len(backups) == 3
    status = desktop.use_backend(home, "status")
    assert status["summary"] == "dots (signed in, local catalog)" and status["issues"] == []


def test_use_dry_run_changes_nothing(tmp_path):
    home = _home(tmp_path, [ROW], 'model = "m-one"\n')
    before = (home / "config.toml").read_bytes()
    res = desktop.use_backend(home, "dots", dry_run=True, gateway_fetch=None)
    assert res["changed"] and not res["restart_required"]
    assert (home / "config.toml").read_bytes() == before and not local_catalog_path(home).exists()


# --------------------------------------------------------------------------- doctor


def _state(home):
    cfg = desktop.read_config_strict(home)
    return cfg, desktop.backend_state(home, cfg)


def test_doctor_flags_an_empty_picker_a_missing_model_and_a_stale_file(tmp_path):
    home = _home(tmp_path, [ROW], 'model = "m-one"\n')
    update_codex_provider_config(home, set_default=True, local_catalog=False)
    _, issues, _ = desktop.doctor_section(home, None, profile="p")
    assert any("model_catalog_json is not set" in i and "dot_bridge use dots --profile p" in i for i in issues)

    update_codex_provider_config(home, set_default=True)
    section, issues, advice = desktop.doctor_section(home, None, profile="p")
    assert issues == [] and section["catalog"]["model_present"] and section["send"]["send_enabled"]

    text = (home / "config.toml").read_text(encoding="utf-8").replace('model = "m-one"', 'model = "m-gone"')
    (home / "config.toml").write_text(text, encoding="utf-8")
    cfg, state = _state(home)
    old = time.time() + 2 * 86400
    (home / "models_cache.json").write_text(json.dumps({"models": [ROW, dict(ROW, slug="m-new")]}), encoding="utf-8")
    _, issues, advice = desktop.catalog_report(home, cfg, state, profile="p", now=old)
    assert any("'m-gone' is not in the catalog" in i for i in issues)
    assert any("h old" in a for a in advice) and any("m-new" in a for a in advice)


def test_doctor_explains_a_greyed_send_in_signed_in_mode(tmp_path):
    home = _home(tmp_path, [ROW], 'model = "m-one"\n')
    update_codex_provider_config(home, set_default=True, requires_openai_auth=True)
    quota = {"allowed": False, "limit_reached": True, "weekly_window": {"used_percent": 100, "reset_at": "2026-12-19"}}
    section, issues, _ = desktop.doctor_section(home, quota, profile="default")
    assert section["send"]["send_enabled"] is False
    assert len(issues) == 1 and "greys out Send" in issues[0] and "until 2026-12-19" in issues[0]
    assert "dot_bridge use dots --profile default" in issues[0]
    # Own-token mode with usage_url: the same exhausted account no longer matters.
    desktop.use_backend(home, "dots", gateway_fetch=None)
    section, issues, _ = desktop.doctor_section(home, quota, profile="default")
    assert issues == [] and section["send"] == {
        "codex_account_exhausted": True,
        "send_follows": "usage_url",
        "send_enabled": True,
    }


# --------------------------------------------------------------------------- gateway


def _serve(tmp_path, home: Path, **cfg):
    disp = _make_fake_dispatcher(home)
    srv = create_http_server(disp, HttpGatewayConfig(port=0, principals=parse_token_specs(["tok"]), **cfg))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", disp


def test_usage_route_is_the_shape_codex_decodes_and_tracks_dot_refusals(tmp_path):
    home = _home(tmp_path, [ROW])
    srv, base, _ = _serve(tmp_path, home)
    auth = {"Authorization": "Bearer tok"}
    try:
        with httpx.Client(timeout=5) as client:
            assert client.get(base + "/v1/codex/usage").status_code == 401
            body = client.get(base + "/v1/codex/usage", headers=auth).json()
            assert body["reached"] is False and len(body["usage_periods"]) == 1
            period = body["usage_periods"][0]
            assert period["period"] == "month" and period["effective_usage_limit"] is None
            assert (period["period_start"], period["period_end"]) == month_bounds(time.time())
            amount = period["current_usage_amount"]
            # codex parses "<digits>.<2..9 digits>" and the unit "usd" only.
            assert amount["unit"] == "usd" and amount["amount"].split(".")[1].isdigit()
    finally:
        srv.shutdown()
        srv.server_close()


def test_plane_refusal_is_advisory_until_a_verified_provider_block(tmp_path, monkeypatch):
    from dot_bridge import http_server
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.desktop_usage import dot_snapshot

    home = _home(tmp_path, [ROW])
    disp = _make_fake_dispatcher(home)
    srv = create_http_server(disp, HttpGatewayConfig(port=0, principals=parse_token_specs(["tok"])))
    st = srv.state
    ledger = AnalyticsLedger(home)
    try:
        assert not st.usage_payload(home)["reached"]
        ledger.record_turn(profile="one", plane="worker", status="refused", error_code="dot_worker_limit")
        advisory = st.usage_payload(home)
        assert advisory["reached"] is False and advisory["dot"]["state"] == "refused"
        ledger.record_turn(profile="one", plane="room", status="completed")
        assert st.usage_payload(home)["dot"]["planes"]["worker"]["state"] == "refused"
        ledger.record_turn(profile="one", plane="worker", status="completed")
        ledger.record_turn(profile="one", plane="subagent", status="failed", error_code="usage_limit_exceeded")
        assert st.usage_payload(home)["dot"]["state"] == "served"
        monkeypatch.setattr(http_server, "dot_snapshot", lambda home: {"verified_block": True})
        blocked = st.usage_payload(home)
        assert blocked["reached"]
        signed = dot_snapshot({}, blocked, int(time.time()))
        assert signed["spend_control"]["reached"] and not signed["rate_limit"]["allowed"]
        assert signed["rate_limit"]["limit_reached"] and not signed["credits"]["has_credits"]
    finally:
        srv.server_close()


def test_gateway_rewrites_the_managed_catalog_on_refresh_and_never_a_user_file(tmp_path):
    home = _home(tmp_path, [ROW], 'model = "gpt-6.2-astra"\n')
    update_codex_provider_config(home, set_default=True)
    path = local_catalog_path(home)
    srv, base, disp = _serve(tmp_path, home)
    try:
        thread = srv.prime_local_catalog()
        assert thread is not None
        thread.join(5)
        rows = read_local_catalog(path)
        assert [r["slug"] for r in rows] == ["gpt-6.2-astra", "gpt-reserve"]
        with httpx.Client(timeout=5) as client:
            served = client.get(base + "/v1/codex/models", headers={"Authorization": "Bearer tok"}).json()["models"]
        assert rows == served  # byte-for-byte the route's document
    finally:
        srv.shutdown()
        srv.server_close()
    user = _home(tmp_path / "u", [ROW], 'model_catalog_json = "C:/mine.json"\n')
    srv, _, _ = _serve(tmp_path, user)
    try:
        assert srv.prime_local_catalog() is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_merged_rows_keeps_every_slug_once():
    assert [r["slug"] for r in merged_rows([[ROW], [HIDDEN, ROW]])] == ["m-one", "m-hidden"]


def test_gateway_status_reports_the_backend(tmp_path):
    from dot_bridge.gateway import manage

    home = _home(tmp_path, [ROW])
    assert manage(home, "status", "worker", 18999)["backend"] == "codex"
    update_codex_provider_config(home, set_default=True, base_url="http://127.0.0.1:18999/v1")
    out = manage(home, "status", "worker", 18999)
    assert out["backend"] == "dots" and out["wired"] is True


# --------------------------------------------------------------------------- acceptance


class FakeRpc:
    """Stands in for the app's codex app-server: canned replies and one turn's notifications."""

    def __init__(self, replies: dict[str, Any], turn: list[dict[str, Any]] | None = None) -> None:
        self.replies = replies
        self.turn = list(turn or [])
        self.stderr_lines: list[str] = []
        self.sent: list[tuple[str, Any]] = []

    def request(self, method, params=None, *, timeout=0):
        self.sent.append((method, params))
        value = self.replies.get(method)
        if isinstance(value, Exception):
            raise value
        return value

    def notify(self, method, params=None):
        self.sent.append((method, params))

    def next_message(self, deadline):
        return self.turn.pop(0) if self.turn else None

    def close(self):
        pass


def _run_desktop(monkeypatch, tmp_path, home, rpc, *, live=False, effort="xhigh"):
    monkeypatch.setattr(acceptance, "_running_composer", lambda _: (True, "empty composer"))
    monkeypatch.setattr(acceptance, "windows_image_problem", lambda path: None)
    monkeypatch.setattr(acceptance, "desktop_codex", lambda explicit=None: "codex.exe")
    monkeypatch.setattr(acceptance, "StdioRpc", lambda *a, **k: rpc)
    monkeypatch.setattr(acceptance, "ACCEPTANCE_ROOT", tmp_path / "acc")
    report = acceptance.Report()
    acceptance._desktop(
        report,
        home,
        desktop.read_config_strict(home),
        live=live,
        model="m-one",
        effort=effort,
        codex_bin=None,
        timeout=5,
        token="t",
    )
    return {c.check: c for c in report.checks}


MODEL_LIST = {
    "data": [
        {"model": "m-one", "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "xhigh"}]}
    ]
}


def test_acceptance_desktop_passes_a_healthy_own_token_profile(monkeypatch, tmp_path):
    home = _home(tmp_path, [ROW], 'model = "m-one"\n')
    desktop.use_backend(home, "dots", gateway_fetch=None)
    rpc = FakeRpc(
        {
            "initialize": {"userAgent": "x"},
            "model/list": MODEL_LIST,
            "account/rateLimits/read": {"ordinaryUsageAllowed": None, "rateLimits": {"spendControlReached": False}},
            "account/read": {"account": None},
        }
    )
    checks = _run_desktop(monkeypatch, tmp_path, home, rpc)
    assert all(c.ok for c in checks.values()), {k: c.detail for k, c in checks.items()}
    assert ("model/list", {"includeHidden": True}) in rpc.sent
    assert not (tmp_path / "acc").exists()  # the disposable folder is removed


def test_acceptance_desktop_catches_the_three_real_failures(monkeypatch, tmp_path):
    home = _home(tmp_path, [ROW], 'model = "m-one"\n')
    update_codex_provider_config(home, set_default=True, local_catalog=False, requires_openai_auth=True)
    rpc = FakeRpc(
        {
            "initialize": {},
            "model/list": {"data": []},
            "account/rateLimits/read": {
                "ordinaryUsageAllowed": False,
                "rateLimits": {"rateLimitReachedType": "workspace_member_credits_depleted"},
            },
            "account/read": {"account": {"type": "chatgpt"}},
        }
    )
    rpc.stderr_lines.append("WARN Unknown model m-one is used. This will use fallback model metadata.")
    checks = _run_desktop(monkeypatch, tmp_path, home, rpc)
    assert not checks["model_list"].ok and "empty" in checks["model_list"].detail
    assert not checks["configured_model"].ok
    assert not checks["context_window"].ok and "Unknown model" in checks["context_window"].detail
    assert not checks["send_enabled"].ok and "ordinaryUsageAllowed=False" in checks["send_enabled"].detail


def test_acceptance_live_turn_confirms_model_and_effort_in_the_gateway_log(monkeypatch, tmp_path):
    home = _home(tmp_path, [ROW], 'model = "m-one"\n')
    desktop.use_backend(home, "dots", gateway_fetch=None)
    monkeypatch.setattr(acceptance.secrets, "token_hex", lambda n: "feedbeef")
    marker = "accfeedbeef"
    turn = [
        {
            "method": "item/completed",
            "params": {"item": {"type": "commandExecution", "command": f"echo {marker}", "exitCode": 0}},
        },
        {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"modelContextWindow": 828400}}},
        {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": marker}}},
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    ]
    rpc = FakeRpc(
        {
            "initialize": {},
            "model/list": MODEL_LIST,
            "account/rateLimits/read": {"ordinaryUsageAllowed": None, "rateLimits": {}},
            "account/read": {"account": None},
            "thread/start": {"thread": {"id": "t"}, "model": "m-one", "modelProvider": "dot_bridge"},
            "turn/start": {"turn": {"id": "u"}},
        },
        turn,
    )
    log = home / ".dot_bridge" / "gateway-access.jsonl"
    log.parent.mkdir(exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 1)) + "Z"
    from dot_bridge.worker_plane import short_hash

    evidence = {
        "conv": short_hash("t"),
        "turn": short_hash("u"),
        "route": "dot_worker",
        "billing": "dot",
        "ts": now,
        "path": "/v1/responses",
        "status": 200,
        "model": "m-one",
        "effort": "xhigh",
        "confirmed_effort": "xhigh",
    }
    entries = [
        {**evidence, "tool_calls": 1, "outcome": "tool_pause"},
        {
            **evidence,
            "outcome": "completed",
        },
    ]
    log.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    checks = _run_desktop(monkeypatch, tmp_path, home, rpc, live=True)
    assert checks["live_tool_turn"].ok, checks["live_tool_turn"].detail
    assert "window=828400" in checks["live_tool_turn"].detail
    assert checks["gateway_confirms"].ok and "confirmed_effort=xhigh" in checks["gateway_confirms"].detail
    assert checks["live_subagent"].required is False
    start = next(p for m, p in rpc.sent if m == "thread/start")
    assert start["ephemeral"] is True and start["sandbox"] == "danger-full-access"
    turn_start = next(p for m, p in rpc.sent if m == "turn/start")
    assert turn_start["model"] == "m-one" and turn_start["effort"] == "xhigh"


def test_confirm_in_log_refuses_a_wrong_effort(tmp_path):
    home = _home(tmp_path)
    (home / ".dot_bridge").mkdir()
    now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"
    entry = {
        "ts": now,
        "path": "/v1/responses",
        "status": 200,
        "model": "m",
        "effort": "high",
        "confirmed_effort": "low",
    }
    (home / ".dot_bridge" / "gateway-access.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")
    ok, detail = acceptance.confirm_in_log(home, time.time() - 5, "m", "high")
    assert not ok and "confirmed_effort=low" in detail
    assert not acceptance.confirm_in_log(home, time.time() + 60, "m", "high")[0]


def test_acceptance_report_has_no_secrets_or_ids(monkeypatch, tmp_path):
    home = _home(tmp_path, [ROW], 'model = "m-one"\n')
    monkeypatch.setattr(
        acceptance, "_desktop", lambda report, *a, **k: report.run("desktop", "x", lambda: (True, "ok"))
    )
    monkeypatch.setattr(acceptance, "_openai", lambda report, *a, **k: report.skip("openai", "y", "skipped"))
    (home / ".dot_bridge").mkdir()
    (home / ".dot_bridge" / "managed-token.txt").write_text("ab" * 32, encoding="ascii")
    out = acceptance.run_acceptance(home, clients="desktop,openai")
    text = json.dumps(out)
    assert out["ok"] and out["summary"]["pass"] == 1 and out["summary"]["skip"] == 1
    assert "ab" * 32 not in text and str(home) not in text
    with pytest.raises(ValidationError):
        acceptance.run_acceptance(home, clients="desktop,nope")


def test_agent_status_finds_the_named_agent_anywhere():
    payload = {"agents": [{"name": "other", "status": "running"}, {"name": "me", "status": "completed"}]}
    assert acceptance.agent_status(payload, "me") == "completed"
    assert acceptance.agent_status({"x": 1}, "me") is None


def test_cold_catalog_repair_names_the_gateway_and_exits_partial(tmp_path, capsys):
    from dot_bridge.cli import main

    home = _home(tmp_path)
    update_codex_provider_config(home, set_default=True, local_catalog=False)
    _, issues, _ = desktop.doctor_section(home, None, profile="explicit-home")
    assert any("gateway start" in issue and str(home) in issue for issue in issues)
    assert main(["--codex-home", str(home), "use", "dots", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "partial" and "catalog" in result["warning"]


def test_doctor_repair_targets_the_exact_profile_path(tmp_path, monkeypatch):
    import os
    import shlex
    import shutil
    import subprocess
    import sys
    from types import SimpleNamespace

    from dot_bridge import doctor

    shell = shutil.which("sh")
    if os.name != "posix" or not shell:
        pytest.skip("POSIX shell argument round trip")
    home = tmp_path / 'profile "$HOME"'
    root = home / ".dot_bridge"
    root.mkdir(parents=True)
    (root / "managed.json").touch()
    cfg = tmp_path / "profiles.json"
    cfg.write_text('{"profiles":{"example":{}}}')
    owner = SimpleNamespace(name="example", codex_home=home, share_codex_home=False)
    profile = SimpleNamespace(codex_home=home, config_path=cfg, discovered=[owner])
    monkeypatch.setattr(doctor, "managed_owner", lambda *_: dict(running=True, port=18444))
    command = doctor.unconfigured_gateway(profile).split("Run dot_bridge ", 1)[1]
    capture = "exec " + shlex.quote(sys.executable) + " -c 'import sys,json;print(json.dumps(sys.argv[1:]))' "
    args = json.loads(subprocess.check_output([shell, "-c", capture + command]))
    assert args == ["--codex-home", str(home), "gateway", "stop", "--if-unused"]


def test_doctor_keeps_gateway_used_by_active_provider(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import doctor, gateway

    home = tmp_path / "home/user"
    root = home / ".dot_bridge"
    root.mkdir(parents=True)
    (root / "managed.json").write_text('{"port":18444,"instance":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","mode":"worker"}')
    (home / "config.toml").write_text(
        'model_provider="local"\n[model_providers.local]\nbase_url="http://127.0.0.1:18444/v1"\n'
    )
    cfg = tmp_path / "profiles.json"
    cfg.write_text('{"profiles":{"example":{}}}')
    owner = SimpleNamespace(name="example", codex_home=home, share_codex_home=False)
    profile = SimpleNamespace(codex_home=home, config_path=cfg, discovered=[owner])
    monkeypatch.setattr(gateway, "_active", lambda *_: True)
    assert gateway.managed_owner(home)["in_use"]
    assert doctor.unconfigured_gateway(profile) is None
