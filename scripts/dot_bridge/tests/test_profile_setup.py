# SPDX-License-Identifier: 0BSD
"""Offline profile setup, token rotation, and installer round trips."""

import json
import secrets
import tomllib
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json
from provider_harness import Harness
from test_desktop_usage import ROW

from dot_bridge import cloud_worker_env, gateway, install_mcp
from dot_bridge.catalog import local_catalog_path, read_local_catalog
from dot_bridge.cli import main
from dot_bridge.errors import ValidationError
from dot_bridge.install_mcp import build_model_provider_entry, setup_profile, update_codex_provider_config


def config(home):
    return tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))


def test_signed_in_gateway_tracks_only_this_homes_current_access_token(tmp_path):
    h = Harness(tmp_path)
    try:
        current, replacement, unrelated = (secrets.token_hex(32) for _ in range(3))
        write_auth_json(tmp_path / "another", access_token=unrelated)
        path = write_auth_json(h.home, access_token=current)
        update_codex_provider_config(h.home, base_url=h.base + "/v1", set_default=True, requires_openai_auth=True)
        assert gateway.manage(h.home, "status", "worker", h.server.server_port, environ={})["wired"]
        with httpx.Client(base_url=h.base, trust_env=False, timeout=4) as client:

            def check(value, expected):
                # Keep even synthetic credentials out of pytest's rewritten assertion output.
                actual = client.get("/v1/codex/models", headers={"Authorization": "Bearer " + value}).status_code
                assert actual == expected

            check(current, 200)
            check(unrelated, 401)
            write_auth_json(h.home, access_token=replacement)
            check(current, 401)
            check(replacement, 200)
            expired = make_test_jwt(exp=1)
            write_auth_json(h.home, access_token=expired)
            check(expired, 401)
            path.write_text("{")
            check(replacement, 401)
            path.unlink()
            check(replacement, 401)
            write_auth_json(h.home, access_token=current)
            update_codex_provider_config(
                h.home, set_default=True, requires_openai_auth=True, base_url="http://127.0.0.1:1/v1"
            )
            check(current, 401)
            update_codex_provider_config(h.home, base_url=h.base + "/v1", set_default=True)
            check(current, 401)
            assert h.get("/v1/codex/models").status_code == 200
        log = h.log_path.read_text() if h.log_path.exists() else ""
        assert not any(value in log for value in (current, replacement, unrelated))
    finally:
        h.stop()


@pytest.mark.parametrize("option", ["base_url", "model_catalog_url"])
def test_signed_in_refuses_foreign_origin(option):
    with pytest.raises(ValidationError, match="loopback"):
        build_model_provider_entry(requires_openai_auth=True, **{option: "https://example.org/v1"})


def test_profile_setup_migrates_preserving_user_settings_and_bytes(tmp_path, monkeypatch):
    import hashlib

    monkeypatch.setattr("dot_bridge.documentation.LEGACY", (hashlib.sha256(b"old skill").hexdigest(),))
    original = b"\xef\xbb\xbfMy instructions\r\nKeep this."
    (tmp_path / "AGENTS.md").write_bytes(original)
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [ROW]}))
    (tmp_path / "config.toml").write_text(
        'model_provider = "dot_bridge"\nmodel = "custom"\n[model_providers.dot_bridge]\n'
        'env_key = "DOT_BRIDGE_HTTP_TOKEN"\nrequires_openai_auth = true\nrequest_max_retries = 7\n'
        '[mcp_servers.dot_bridge]\ncommand = "dot_bridge"\n'
        'args = ["--codex-home", "old", "mcp", "--tool-set", "workers", '
        '"--disable-file-tools", "--default-effort=low"]\n'
        'tool_timeout_sec = 720\nenabled = false\n[mcp_servers.other]\ncommand = "another"\n'
    )
    skill = tmp_path / "skills" / "dot-bridge"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("old skill")

    def setup():
        return setup_profile(tmp_path, port=18537)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: setup(), range(3)))
    assert sum(r["changed"] for r in results) == 1
    cfg = config(tmp_path)
    assert cfg["model"] == "custom"
    assert cfg["mcp_servers"]["other"] == {"command": "another"}
    entry = cfg["mcp_servers"]["dot_bridge"]
    assert install_mcp.public_command(entry)[1] == [
        "--codex-home",
        str(tmp_path.resolve()),
        "mcp",
        "--disable-file-tools",
        "--default-effort",
        "xhigh",
    ]
    assert entry["enabled"] is False and entry["tool_timeout_sec"] == 720
    provider = cfg["model_providers"]["dot_bridge"]
    assert provider["requires_openai_auth"] and provider["request_max_retries"] == 7
    assert "env_key" not in provider and "usage_url" not in provider
    assert read_local_catalog(local_catalog_path(tmp_path))[-1]["slug"].endswith("-max")
    hint = (tmp_path / "AGENTS.md").read_bytes()
    assert hint.startswith(original + b"\r\n\r\n") and hint.count(b"worker_spawn") == 1
    assert next(tmp_path.glob("AGENTS.md.dot_bridge-backup-*")).read_bytes() == original
    assert next(skill.glob("SKILL.md.dot_bridge-backup-*")).read_text() == "old skill"
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*") if p.is_file() and p.suffix != ".lock"}
    assert not setup()["changed"]
    assert before == {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*") if p.is_file() and p.suffix != ".lock"}
    assert setup_profile(tmp_path, port=18537, max_models=False)["changed"]
    assert len(read_local_catalog(local_catalog_path(tmp_path))) == 1


def test_setup_dry_run_and_explicit_codex(tmp_path):
    home = tmp_path / "new"
    assert setup_profile(home, port=18537, dry_run=True)["changed"]
    assert not home.exists()
    home.mkdir()
    (home / "config.toml").write_text('model_provider = "openai"\n')
    hint = "Delegate with dot-bridge worker_spawn."
    (home / "AGENTS.md").write_text(hint)
    assert setup_profile(home, port=18537, effort="high")["changes"] == ["MCP", "skill"]
    assert config(home)["model_provider"] == "openai" and "model_providers" not in config(home)
    assert config(home)["mcp_servers"]["dot_bridge"]["args"][-2:] == ["--default-effort", "high"]
    assert (home / "AGENTS.md").read_text() == hint
    assert not setup_profile(home, effort="high")["changed"]


def test_install_effort_cli_and_probe(tmp_path, capsys):
    argv = [
        "--codex-home",
        str(tmp_path),
        "install-mcp",
        "--tool-set",
        "workers",
        "--default-effort",
        "xhigh",
        "--json",
    ]
    for changed in (True, False):
        assert main(argv) == 0
        result = json.loads(capsys.readouterr().out)["results"][0]
        assert result["changed"] is changed
    entry = config(tmp_path)["mcp_servers"]["dot_bridge"]
    assert entry["args"][-2:] == ["--default-effort", "xhigh"]
    assert install_mcp.inspect_server(entry, tmp_path)["tool_set"] == "workers"


def test_background_checks_once_per_account_and_retries_failure(tmp_path, monkeypatch):
    calls = []
    launches = []
    monkeypatch.setattr(gateway, "_spawn_child", lambda argv, *_: launches.append(argv))

    def ensure(asb, home, *, offline):
        calls.append(offline)
        if len(calls) == 1:
            raise ValidationError("unavailable")
        return {}, {"verify": {"ok": True}}

    def selected(*args, **kw):
        return cloud_worker_env.Resolution("asenvcfg_mine", "/workspace", "default:named")

    monkeypatch.setattr(cloud_worker_env, "resolve", selected)
    monkeypatch.setattr(cloud_worker_env, "resolve_offline", selected)
    monkeypatch.setattr(cloud_worker_env, "ensure_config", ensure)
    write_auth_json(tmp_path)
    assert setup_profile(tmp_path)["notices"]
    assert len(launches) == 1 and "--background" in launches[0]
    assert not calls
    with pytest.raises(ValidationError, match="offline"):
        setup_profile(tmp_path, background=True)
    assert calls == [True, False]
    assert "Retrying" in setup_profile(tmp_path)["notices"][0]
    setup_profile(tmp_path, background=True)
    setup_profile(tmp_path, background=True)
    assert calls == [True, False] * 2
    assert not setup_profile(tmp_path)["notices"]
    write_auth_json(tmp_path, account_id="different")
    assert setup_profile(tmp_path)["notices"]
    assert len(launches) == 3


def test_empty_home_catalog_is_filled_in_background(tmp_path, monkeypatch):
    from dot_bridge.backend import DotsBackendClient

    monkeypatch.setattr(gateway, "_spawn_child", lambda *_: None)
    monkeypatch.setattr(install_mcp, "_prepare_cloud", lambda *_: None)
    monkeypatch.setattr(DotsBackendClient, "get_wham_models", lambda *_: {"models": [ROW]})
    write_auth_json(tmp_path)
    assert setup_profile(tmp_path, port=18537)["catalog_pending"]
    setup_profile(tmp_path, port=18537, background=True)
    assert config(tmp_path)["model_catalog_json"] == str(local_catalog_path(tmp_path))
    assert not setup_profile(tmp_path, port=18537)["changed"]
    assert read_local_catalog(local_catalog_path(tmp_path))[-1]["slug"].endswith("-max")
    local_catalog_path(tmp_path).unlink()
    assert setup_profile(tmp_path, port=18537)["catalog_pending"]
    setup_profile(tmp_path, port=18537, background=True)
    assert read_local_catalog(local_catalog_path(tmp_path))


def test_setup_preserves_custom_catalog_and_own_token(tmp_path):
    (tmp_path / "config.toml").write_text('model_catalog_json = "my-models.json"\n')
    update_codex_provider_config(tmp_path, base_url="http://127.0.0.1:18537/v1", set_default=True)
    result = setup_profile(tmp_path, port=18537)
    assert not result["signed_in"] and not result["catalog_pending"]
    assert "Kept your catalog" in result["notices"][0]
    cfg = config(tmp_path)
    assert cfg["model_catalog_json"] == "my-models.json"
    provider = cfg["model_providers"]["dot_bridge"]
    assert "env_key" not in provider and provider["auth"]["args"][-2:] == ["gateway", "token"]
    assert not setup_profile(tmp_path, port=18537)["changed"]
