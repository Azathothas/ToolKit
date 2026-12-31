# SPDX-License-Identifier: 0BSD
"""Managed Codex provider and Desktop acceptance regressions."""

import json
import os
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import write_auth_json
from provider_harness import CATALOG, Harness, fixture
from test_cloud_env import harness as cloud_harness
from test_managed_gateway import _free_port
from test_provider_bridge import codex_turn_script, completed, follow_up

from dot_bridge import acceptance, gateway
from dot_bridge.catalog import ModelCatalog, resolve_alias
from dot_bridge.cli import main
from dot_bridge.desktop import use_backend
from dot_bridge.install_mcp import install_launchers, public_command, setup_profile, update_codex_provider_config
from dot_bridge.tailnet_worker import TailnetConfig


def test_setup_own_token_migration_and_explicit_sign_in(tmp_path):
    row = dict(CATALOG[0], supported_reasoning_levels=[{"effort": "max"}])
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [row]}))
    assert setup_profile(tmp_path, port=18537)["changed"]
    config = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
    provider = config["model_providers"]["dot_bridge"]
    assert not provider["requires_openai_auth"]
    assert provider["usage_url"] == "http://127.0.0.1:18537/v1/codex/usage"
    assert not {"env_key", "experimental_bearer_token"} & provider.keys()
    auth = provider["auth"]
    assert Path(auth["command"]).is_absolute() and Path(auth["cwd"]).is_absolute()
    assert public_command(auth)[1] == ["--codex-home", str(tmp_path.resolve()), "gateway", "token"]
    assert json.loads(Path(config["model_catalog_json"]).read_text())["models"][1]["slug"].endswith("-max")
    assert not setup_profile(tmp_path, port=18537)["changed"]
    use_backend(tmp_path, "dots", signed_in=True, gateway_fetch=None)
    assert setup_profile(tmp_path, port=18537)["signed_in"]
    provider = tomllib.loads((tmp_path / "config.toml").read_text())["model_providers"]["dot_bridge"]
    assert not {"usage_url", "auth", "env_key"} & provider.keys()


def test_gateway_token_serializes_starts_and_uses_saved_options(tmp_path, monkeypatch, capsys):
    port = _free_port()
    assert port != 18426
    write_auth_json(tmp_path)
    update_codex_provider_config(tmp_path, set_default=True, base_url=f"http://127.0.0.1:{port}/v1")
    options = {"worker_spares": 0, "worker_max": 3}
    for changed in (True, False):
        assert gateway.manage(tmp_path, "configure", "worker", port, **options)["changed"] is changed
    starts = []
    spawn = gateway._spawn_child

    def counted(*args):
        starts.append(True)
        return spawn(*args)

    monkeypatch.setattr(gateway, "_spawn_child", counted)
    monkeypatch.setenv("DOT_BRIDGE_HTTP_TOKEN", "stale")
    try:
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(lambda _: gateway.manage(tmp_path, "token", None, None)["token"], range(3)))
        assert len(starts) == 1 and len(set(results)) == 1
        assert gateway.manage(tmp_path, "status", "worker", port, **options)["settings_match"]
        gateway.manage(tmp_path, "stop", "worker", port)
        gateway.manage(tmp_path, "start", "worker", port, rotate_token=True, **options)
        capsys.readouterr()
        assert main(["--codex-home", str(tmp_path), "gateway", "token"]) == 0
        output = capsys.readouterr().out
        assert output == (tmp_path / ".dot_bridge/managed-token.txt").read_text().strip() + "\n"
        assert output.strip() != results[0]
    finally:
        gateway.manage(tmp_path, "stop", "worker", port)


def test_alias_collisions_and_cache_round_trip():
    row = dict(CATALOG[0], slug="example", supported_reasoning_levels=[{"effort": "max"}])
    rows = [row, dict(CATALOG[1], slug="example-max"), dict(CATALOG[1], slug="example-cloud")]
    models = ModelCatalog.advertise(rows, plane="worker", cloud_aliases=True)
    assert len({r["slug"] for r in models}) == len(models)
    assert ModelCatalog.advertise(models, plane="worker", cloud_aliases=True) == models
    for slug in ("example-max", "example-cloud"):
        assert resolve_alias(slug, "low", models) == (slug, "low", False)
    assert resolve_alias("example-max-cloud", "low", models) == ("example-max", "low", True)
    assert resolve_alias("example@max@cloud", "low", models) == ("example", "max", True)


def test_worker_uses_exact_catalog_maximum_and_tag_safe_slug(tmp_path):
    h = Harness(tmp_path)
    try:
        row = dict(
            CATALOG[0], slug="example", max_context_window=1200000, supported_reasoning_levels=[{"effort": "max"}]
        )
        h.bundle.backend.get_wham_models.return_value = {"models": [row, dict(CATALOG[1], max_context_window=550000)]}
        models = h.get("/v1/codex/models").json()["models"]
        assert [r["context_window"] for r in models] == [1200000, 550000, 1200000]
        assert (
            gateway.gateway_settings("worker", 18537, default_context_window=1200000)[0].default_context_window
            == 1200000
        )
        assert h.post("/v1/responses", {"model": "example-max", "input": "ok"}).status_code == 200
        assert h.asb.added[-1]["model"] == "example" and h.asb.added[-1]["effort"] == "max"
        assert h.asb.forks[-1]["config"] == {"model_context_window": 1200000, "model_auto_compact_token_limit": 900000}
    finally:
        h.stop()


def test_tag_safe_cloud_alias_uses_managed_worker(tmp_path):
    h = cloud_harness(tmp_path, expose_cloud_models=True)
    try:
        response = h.post("/v1/responses", {"model": "gpt-6.3-astra-cloud", "input": "hi"})
        assert response.status_code == 200 and response.headers["x-dot-bridge-environment"] == "managed"
        assert h.asb.added[-1]["model"] == "gpt-6.3-astra"
    finally:
        h.stop()


@pytest.mark.parametrize(
    ("effort", "expected"), [("high", ("high", "carried")), ("low", ("unconfirmed", "unverified"))]
)
def test_tool_followup_carries_only_unchanged_server_effort(tmp_path, effort, expected):
    h = Harness(tmp_path)
    try:
        codex_turn_script(h.asb)
        req = fixture("codex_turn_request.json")
        first = completed(h.post("/v1/responses", req["body"], req["headers"]))
        follow = follow_up(req["body"], first["output"][1], "done")
        follow["reasoning"] = {"effort": effort}
        completed(h.post("/v1/responses", follow, req["headers"]))
        rows = h.log(2)
        assert [(r["confirmed_effort"], r["effort_evidence"]) for r in rows] == [
            ("high", "configuration_update"),
            expected,
        ]
    finally:
        h.stop()


@pytest.mark.parametrize("reason", ["usage-limit", "codex-home-policy", "loading-local-config", "workspace-policy"])
def test_send_verdict_is_scoped_to_the_running_app(tmp_path, reason):
    folder = tmp_path / "OpenAI.Codex_sample/LocalCache/Local/Codex/Logs/2026/12/14"
    folder.mkdir(parents=True)
    path = folder / "codex-desktop-example-123-t1-i1-1-0.log"
    started = time.time() - 1
    path.write_text(f"Composer send blocked reasons=caller-disabled,{reason}\n")
    assert not acceptance._composer_verdict(tmp_path, 12, started)[0]
    assert not acceptance._composer_verdict(tmp_path, 123, started + 60)[0]
    ok, detail = acceptance._composer_verdict(tmp_path, 123, started)
    assert not ok and reason in detail
    path.write_text(path.read_text() + "Composer send blocked reasons=caller-disabled\n")
    assert acceptance._composer_verdict(tmp_path, 123, started)[0]


def test_shim_install_preserves_unchanged_files(tmp_path):
    first = install_launchers(dest_dir=tmp_path)
    times = {p: os.stat(p).st_mtime_ns for p in first["installed"]}
    assert install_launchers(dest_dir=tmp_path)["status"] == "no change"
    assert all(os.stat(p).st_mtime_ns == stamp for p, stamp in times.items())


def test_relay_requires_explicit_user_choice(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DOT_BRIDGE_TS_CONTROL_RELAY", raising=False)
    assert TailnetConfig.from_env().control_relay is None
    path = tmp_path / ".config/dot_bridge/control-relay"
    path.parent.mkdir(parents=True)
    path.write_text("https://example.org\n")
    assert TailnetConfig.from_env().control_relay == "https://example.org"
    monkeypatch.setenv("DOT_BRIDGE_TS_CONTROL_RELAY", "off")
    assert TailnetConfig.from_env().control_relay is None


def test_bare_switch_schedules_catalog_when_no_rows_are_cached(tmp_path, monkeypatch):
    write_auth_json(tmp_path)
    launches = []
    monkeypatch.setattr(gateway, "_spawn_child", lambda args, *_: launches.append(args))
    result = use_backend(tmp_path, "dots", port=18537)
    assert "background" in result["changes"][0]["local_catalog"]["note"]
    assert launches[0][-3:] == ["--background", "--port", "18537"]


def test_setup_refuses_to_overwrite_custom_auth(tmp_path):
    from dot_bridge.errors import ValidationError

    path = tmp_path / "config.toml"
    original = '[model_providers.dot_bridge.auth]\ncommand="my-custom-helper"\n'
    path.write_text(original)
    with pytest.raises(ValidationError, match="custom credentials"):
        setup_profile(tmp_path, port=18537)
    assert path.read_text() == original
