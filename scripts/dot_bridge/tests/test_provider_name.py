# SPDX-License-Identifier: 0BSD
import json
import tomllib

import pytest

from dot_bridge import install_mcp
from dot_bridge.cli import main


@pytest.mark.parametrize("name", ["", 'name = "   "'])
def test_repair_provider_name_without_selecting_it(tmp_path, name):
    config = tmp_path / "config.toml"
    config.write_text(f'model_provider = "openai"\n[model_providers.dot_bridge]\n{name}\nwire_api = "responses"\n')
    refresh = install_mcp.update_codex_config(tmp_path, preserve_settings=True, dry_run=True)
    assert "post-install" in refresh["provider_advice"]
    assert not refresh["provider_changed"]
    for preview in (True, False):
        plan = install_mcp.update_codex_config(tmp_path, bootstrap=True, dry_run=preview)
        assert "provider name" in plan["provider_changes"]
    data = tomllib.loads(config.read_text())
    assert data["model_provider"] == "openai"
    assert data["model_providers"]["dot_bridge"] == {"name": "Dot Bridge", "wire_api": "responses"}
    assert not install_mcp.update_codex_config(tmp_path, bootstrap=True, dry_run=True)["changed"]


def test_other_home_partial_override_advice(tmp_path, capsys):
    home = tmp_path / "other"
    home.mkdir()
    parent = tmp_path / ".codex"
    parent.mkdir()
    (parent / "config.toml").write_text('[model_providers.dot_bridge]\nname = "Dot Bridge"\n')
    plan = install_mcp.update_codex_config(home, dry_run=True)
    assert "model_providers.dot_bridge.name" in plan["provider_advice"]
    main(["--codex-home", str(home), "doctor", "--json"])
    assert "model_providers.dot_bridge.name" in " ".join(json.loads(capsys.readouterr().out)["advisories"])
    assert not (home / "config.toml").exists()
    first = install_mcp.setup_profile(home)
    assert plan["provider_advice"] in first["notices"]
    assert plan["provider_advice"] not in install_mcp.setup_profile(home)["notices"]


@pytest.mark.parametrize("operation", ["refresh", "install", "update"])
def test_custom_provider_with_legacy_label(tmp_path, monkeypatch, operation):
    from dot_bridge import update_clients

    config = tmp_path / "config.toml"
    config.write_text(
        'model_provider = "openai"\n[model_providers.dot_bridge]\n'
        'name = "Dot Bridge (estimated USD)"\nbase_url = "https://custom.example/v1"\n'
        'env_key = "CUSTOM_KEY"\nwire_api = "responses"\n'
    )
    before = tomllib.loads(config.read_text())
    if operation == "refresh":
        install_mcp.setup_profile(tmp_path)
    elif operation == "install":
        install_mcp.update_codex_config(tmp_path, bootstrap=True)
    else:
        # The standalone updater rebinds this function for its process. Restore it on teardown.
        monkeypatch.setattr(install_mcp, "installed_command", install_mcp.installed_command)
        update_clients.repair([str(tmp_path)], install_mcp.launcher_command(), True, False, False)
    after = tomllib.loads(config.read_text())
    assert after["model_provider"] == before["model_provider"]
    assert after["model_providers"] == before["model_providers"]
