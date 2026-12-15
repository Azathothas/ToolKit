# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import tomllib
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import TOKEN, Harness
from test_managed_gateway import _free_port

from dot_bridge import desktop, gateway
from dot_bridge import install_mcp as install
from dot_bridge.catalog import local_catalog_path
from dot_bridge.errors import BridgeError, ValidationError


@pytest.mark.parametrize("url", ["https://example.invalid/report", "http://127.0.0.1:19667/report"])
def test_usage_only_override(tmp_path, url):
    with pytest.raises(ValidationError, match="usage_url"):
        install.update_codex_provider_config(tmp_path, set_default=True, usage_url=url)
    assert not (tmp_path / "config.toml").exists()
    install.update_codex_provider_config(tmp_path, set_default=True, usage_url="http://127.0.0.1:18426/report")
    assert gateway._wired(tmp_path, 18426)
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().replace("http://127.0.0.1:18426/report", url))
    assert not gateway._wired(tmp_path, 18426)


def test_launcher_source_aliases(tmp_path, monkeypatch):
    writer = Mock()
    monkeypatch.setattr(install, "_atomic_write_bytes", writer)
    root = tmp_path / "src"
    root.mkdir()
    alias = tmp_path / "alias"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(root)], check=True, capture_output=True)
    else:
        alias.symlink_to(root, target_is_directory=True)
    monkeypatch.chdir(root)
    for dest in (".", root, alias):
        for dry in (True, False):
            with pytest.raises(ValidationError, match="destination"):
                install.install_launchers(root=root, dest_dir=dest, dry_run=dry)
    writer.assert_not_called()


@pytest.mark.parametrize("key", ["model_provider", "'model_provider'"])
def test_switch_preserves_multiline_example(tmp_path, key):
    path = tmp_path / "config.toml"
    instructions = 'before\nmodel_provider = "other"\nafter'
    path.write_text(
        f'{key} = "dot_bridge"\ndeveloper_instructions = """{instructions}"""\n'
        f'"model_catalog_json" = {json.dumps(str(local_catalog_path(tmp_path)))}\n'
    )
    desktop.use_backend(tmp_path, "codex")
    assert tomllib.loads(path.read_text()) == {"model_provider": "openai", "developer_instructions": instructions}
    assert not desktop.use_backend(tmp_path, "codex")["changed"]


@pytest.mark.parametrize("actual", [None, "b" * 32])
def test_foreign_health_never_receives_auth(monkeypatch, actual):
    requests = []

    def mock(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "ok", "instance": actual})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(mock), **kwargs))
    assert not gateway._probe(19000, TOKEN, "a" * 32)
    assert len(requests) == 1 and "Authorization" not in requests[0].headers
    assert TOKEN not in str(requests[0].headers)


def test_health_does_not_charge_principal(tmp_path):
    instance = "a" * 32
    h = Harness(tmp_path, rate_limit_per_min=1, instance=instance)
    try:
        for _ in range(4):
            assert gateway._probe(h.server.server_port, TOKEN, instance)
        assert h.get("/v1/models").status_code == 200
        assert h.get("/v1/models").status_code == 429
    finally:
        h.stop()


@pytest.mark.parametrize("signed", [True, False])
def test_changed_gateway_identity_and_token(tmp_path, signed):
    write_auth_json(tmp_path)
    old = _free_port()
    desktop.use_backend(tmp_path, "dots", signed_in=signed, port=old, gateway_fetch=None)
    opts = {"worker_max": 3, "rate_limit_per_minute": 1}
    try:
        gateway.manage(tmp_path, "start", "worker", old, **opts)
        new = _free_port()
        for mode, port in (("room", old), ("worker", new)):
            status = gateway.manage(tmp_path, "status", mode, port, **opts)
            assert status["healthy"] and not status["settings_match"]
            assert (status["port"], status["mode"]) == (old, "worker")
            with pytest.raises(BridgeError):
                gateway.manage(tmp_path, "start", mode, port, **opts)
        with pytest.raises(ValidationError, match="running"):
            desktop.use_backend(tmp_path, "dots", port=new, gateway_fetch=None)
        assert gateway._wired(tmp_path, old)
        assert not gateway.manage(tmp_path, "stop", "room", new)["running"]
        for bad in (0, 65536, True):
            with pytest.raises(ValidationError):
                desktop.use_backend(tmp_path, "dots", port=bad, gateway_fetch=None)
        assert gateway._wired(tmp_path, old)
        assert desktop.use_backend(tmp_path, "dots", port=new, gateway_fetch=None)["changed"]
        assert not desktop.use_backend(tmp_path, "dots", port=new, gateway_fetch=None)["changed"]
        for _ in range(2):
            assert gateway.manage(tmp_path, "token", None, None)["token"]
        assert gateway.manage(tmp_path, "status", "worker", new, **opts)["settings_match"]
    finally:
        saved = gateway._saved_settings(tmp_path)
        gateway.manage(tmp_path, "stop", "worker", saved.get("port", old))


@pytest.mark.parametrize("strategy", [None, ["fork", "fork_full"]])
def test_both_fork_strategies_require_verified_history(tmp_path, monkeypatch, strategy):
    from dot_bridge import cli, http_server, worker_plane

    monkeypatch.delenv(worker_plane.STRATEGIES_ENV, raising=False)
    settings, _ = gateway.gateway_settings("worker", 19532, worker_strategy=strategy, environ={})
    args = cli._build_parser().parse_args(["serve", *gateway.serve_argv(settings, tmp_path)])
    config = http_server.HttpGatewayConfig(worker_strategies=tuple(args.worker_strategy or ()))
    pool = http_server.default_pool_factory(config)(Mock(codex_home=tmp_path), Mock())
    try:
        assert "fork_full" in pool.strategies
        monkeypatch.setattr(pool, "_clean_seed", lambda thread_id: thread_id == "clean")
        assert pool._history_allowed(0, "empty", False)
        assert pool._history_allowed(1, "clean", False)
        assert not pool._history_allowed(1, "dirty", False)
        assert not pool._history_allowed(2, "clean", True)
        assert not pool._history_allowed(None, "clean", True)
    finally:
        pool.close()


def test_port_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "_port_free", lambda _: True)
    gateway.manage(tmp_path, "configure", "worker", 19900, worker_max=4)
    original = gateway._saved_settings(tmp_path)
    monkeypatch.setattr(desktop, "update_codex_provider_config", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        desktop.use_backend(tmp_path, "dots", port=19901, gateway_fetch=None)
    assert gateway._saved_settings(tmp_path) == original
