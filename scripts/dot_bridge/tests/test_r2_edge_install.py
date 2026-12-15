# SPDX-License-Identifier: 0BSD
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor

import pytest
from filelock import FileLock, Timeout

from dot_bridge import desktop, gateway
from dot_bridge import install_mcp as install
from dot_bridge.cli import main
from dot_bridge.errors import ValidationError


@pytest.mark.parametrize(
    "table,write",
    [("mcp_servers", install.update_codex_config), ("model_providers", install.update_codex_provider_config)],
)
def test_keep_siblings(tmp_path, table, write):
    config = tmp_path / "config.toml"
    config.write_text(f'# keep\n[{table}."dot_bridge.other"]\nkey=3\n[{table}."dot_bridge".child]\nkey=4\n')
    for uninstall in (False, True):
        write(tmp_path, uninstall=uninstall)
        text = config.read_text()
        items = tomllib.loads(text)[table]
        assert items["dot_bridge.other"] == {"key": 3}
        assert ("dot_bridge" in items) != uninstall
        assert "# keep" in text


@pytest.mark.parametrize("write", [install.update_codex_config, install.update_codex_provider_config])
def test_splice_checks_whole_document(tmp_path, write):
    config = tmp_path / "config.toml"
    table = "mcp_servers" if write == install.update_codex_config else "model_providers"
    config.write_text(f'[other]\nexample="""\n[{table}.dot_bridge]\nsecret=42\n[other.fake]\n"""\n')
    original = tomllib.loads(config.read_text())
    for uninstall in (False, True):
        write(tmp_path, uninstall=uninstall)
        assert tomllib.loads(config.read_text())["other"] == original["other"]


def test_mixed_writers(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('model_provider="openai"\n')
    read = install._read_config_text
    entered = threading.Event()
    proceed = threading.Event()

    def pause(p):
        result = read(p)
        if not entered.is_set():
            entered.set()
            assert proceed.wait(5)
        return result

    monkeypatch.setattr(install, "_read_config_text", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        mcp = pool.submit(install.update_codex_config, tmp_path)
        assert entered.wait(5)
        provider = pool.submit(install.update_codex_provider_config, tmp_path, set_default=True)
        try:
            with pytest.raises(Timeout), FileLock(tmp_path / ".dot_bridge/setup.lock", timeout=0):
                pass
        finally:
            proceed.set()
        assert mcp.result()["changed"] and provider.result()["changed"]
    cfg = tomllib.loads(path.read_text())
    assert cfg["model_provider"] == "dot_bridge"
    assert "dot_bridge" in cfg["mcp_servers"] and "dot_bridge" in cfg["model_providers"]
    assert len(list(tmp_path.glob("config.toml.dot_bridge-backup-*"))) == 2


@pytest.mark.parametrize("field", ["base_url", "usage_url", "model_catalog_url"])
def test_url_credentials(field):
    with pytest.raises(ValidationError) as exc:
        install.build_model_provider_entry(**{field: "https://a:dummy@host/path"})
    assert "dummy" not in str(exc.value)


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_output_privacy(tmp_path, capsys, flags):
    args = ["--codex-home", str(tmp_path)]
    url = "https://example.org/v1?k=dummy#dummy"
    assert main(args + ["install-provider", "--dry-run", "--catalog-url", url, "--usage-url", url] + flags) == 0
    out = capsys.readouterr()
    assert "dummy" not in out.out + out.err
    (tmp_path / "config.toml").write_text(
        '[model_providers.dot_bridge]\nbase_url="https://u:dummy@host/v1"\nmodel_catalog_url="' + url + '"\n'
    )
    for cmd in (["use", "status"], ["doctor"]):
        main(args + cmd + flags)
        out = capsys.readouterr()
        assert "dummy" not in out.out + out.err


def test_explicit_provider(tmp_path):
    for cfg, explicit in [("", False), ('model_provider="openai"', True)]:
        (tmp_path / "config.toml").write_text(cfg)
        assert desktop.backend_state(tmp_path)["explicit_openai"] is explicit
        assert gateway.manage(tmp_path, "status", mode="worker", port=29876)["explicit_openai"] is explicit


def test_managed_pc_root():
    with pytest.raises(ValidationError, match="workerEnvironment"):
        gateway.gateway_settings("worker", 29876, worker_environment="pc_readonly")


def test_setup_forwards_explicit_uv_paths_once(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text('[mcp_servers.dot_bridge]\nargs=["mcp"]\nenv_vars=["CODEX_HOME","KEEP"]\n')
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "fixture")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_INDEX_PASSWORD", "dummy")
    assert install.update_codex_config(tmp_path, preserve_settings=True)["changed"]
    assert not install.update_codex_config(tmp_path, preserve_settings=True)["changed"]
    entry = tomllib.loads(config.read_text())["mcp_servers"]["dot_bridge"]
    assert entry["env_vars"] == ["CODEX_HOME", "KEEP", "UV_PYTHON_INSTALL_DIR", "UV_OFFLINE"]
    assert "dummy" not in config.read_text()
