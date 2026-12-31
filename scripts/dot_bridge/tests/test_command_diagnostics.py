# SPDX-License-Identifier: 0BSD
import json

import pytest

from dot_bridge import cli, status


@pytest.mark.parametrize("command", [["status"], ["backups", "list"]])
@pytest.mark.parametrize("via_env", [False, True])
def test_missing_selected_home_fails(tmp_path, monkeypatch, capsys, command, via_env):
    home = tmp_path / "missing"
    if via_env:
        monkeypatch.setenv("CODEX_HOME", str(home))
        flags = []
    else:
        flags = ["--codex-home", str(home)]
    run = status.quick_status if command == ["status"] else cli.main
    assert run([*flags, *command, "--json"]) != 0
    captured = capsys.readouterr()
    assert str(home) in json.loads(captured.out or captured.err)["error"]
    assert not home.exists()


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_unknown_status_profile_uses_stderr(tmp_path, monkeypatch, capsys, flags):
    config = tmp_path / "profiles.json"
    config.write_text("{}")
    assert status.quick_status(["status", "--profile", "missing", "--config", str(config), *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "dot_bridge profiles" in captured.err
    if flags:
        assert json.loads(captured.err)["code"] == "profile_isolation_error"


@pytest.mark.parametrize(
    ("command", "next_step"),
    [
        (["gateway", "share", "resume", "--account", "missing"], "gateway share list"),
        (["pool", "remove", "missing"], "pool list"),
        (["machine", "remove", "missing"], "machine list"),
    ],
)
def test_missing_target_diagnostic(tmp_path, capsys, command, next_step):
    assert cli.main(["--codex-home", str(tmp_path), *command, "--json"]) != 0
    reason = json.loads(capsys.readouterr().out)["error"]
    assert "missing" in reason and next_step in reason


def test_first_share_list_leaves_database_absent(tmp_path, capsys):
    assert cli.main(["--codex-home", str(tmp_path), "gateway", "share", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["shares"] == []
    assert not (tmp_path / ".dot_bridge/gateway-shares.sqlite3").exists()


def test_gateway_help_describes_returning_conversations(capsys):
    with pytest.raises(SystemExit):
        cli.main(["gateway", "share", "set", "--help"])
    words = " ".join(capsys.readouterr().out.split())
    assert "returning conversations" in words and "both credit types" in words
