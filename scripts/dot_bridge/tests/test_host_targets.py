# SPDX-License-Identifier: 0BSD
"""Host integration boundaries. Exercise only temporary config files."""

import json
import tomllib
from pathlib import Path

import pytest

from dot_bridge.errors import ValidationError
from dot_bridge.hosts import install_claude
from dot_bridge.install_mcp import update_codex_provider_config
from dot_bridge.profiles import resolve_profile


@pytest.mark.parametrize(
    ("target", "name"), [("claude-code", ".claude.json"), ("claude-desktop", "claude_desktop_config.json")]
)
def test_host_merge_and_backup(tmp_path, target, name, monkeypatch):
    ctx = resolve_profile(codex_home=tmp_path)
    monkeypatch.setattr("dot_bridge.hosts.shutil.which", lambda _: None)

    def install(uninstall=False, dry=False):
        return install_claude(ctx, target, tmp_path, "user", "agents", uninstall, dry)

    config = tmp_path / name
    original = '{"unrelated":42,"mcpServers":{"keep":{}}}'
    config.write_text(original)
    args = install(dry=True)["entry"]["args"]
    assert args[-5:] == ["--codex-home", str(tmp_path), "mcp", "--tool-set", "agents"]
    assert config.read_text() == original
    result = install()
    assert Path(result["backup_path"]).read_text() == original
    assert not install()["changed"]
    install(uninstall=True)
    assert json.loads(config.read_text()) == json.loads(original)
    config.write_text("{")
    with pytest.raises(ValidationError):
        install()
    assert config.read_text() == "{"


def test_chat_original_shape_and_skill_cleanup(tmp_path):
    from dot_bridge.hosts import install_skill

    ctx = resolve_profile(codex_home=tmp_path)
    path = tmp_path / "claude_desktop_config.json"
    path.write_bytes(b'{"other":42}')
    for uninstall in (False, True):
        install_claude(ctx, "claude-desktop", tmp_path, "user", "agents", uninstall, False)
    assert path.read_bytes() == b'{"other":42}'
    result = install_skill(tmp_path, "codex", None, False)
    assert result["skill_current"]
    result = install_skill(tmp_path, "codex", None, False, uninstall=True)
    assert not result["skill_installed"]


def test_local_catalog_matches_max_and_keeps_user_settings(tmp_path):
    data = {"models": [dict(slug="m", context_window=272000, max_context_window=872000, visibility="hide")]}
    (tmp_path / "models_cache.json").write_text(json.dumps(data))
    cfg = tmp_path / "config.toml"
    cfg.write_text("# hello\n[features]\ntest=true\n")
    args = dict(set_default=True, local_catalog=True, expose_hidden_models=True)
    update_codex_provider_config(tmp_path, **args, dry_run=True)
    assert not (tmp_path / ".dot_bridge" / "catalog.json").exists()
    update_codex_provider_config(tmp_path, **args)
    parsed = tomllib.loads(cfg.read_text())
    catalog = Path(parsed["model_catalog_json"])
    entry = json.loads(catalog.read_text())["models"][0]
    assert entry["context_window"] == 872000 and entry["visibility"] == "list"
    assert not update_codex_provider_config(tmp_path, **args)["changed"]
    update_codex_provider_config(tmp_path, uninstall=True)
    assert "model_catalog_json" not in tomllib.loads(cfg.read_text())
    assert "# hello" in cfg.read_text() and "test=true" in cfg.read_text()
