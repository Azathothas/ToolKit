# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge import hosts, install_mcp
from dot_bridge.errors import ValidationError
from dot_bridge.profiles import ProfileContext


def install_json(home, **options):
    return hosts.install_claude(
        ProfileContext("work", home, "test"),
        "claude-desktop",
        home,
        "user",
        None,
        False,
        False,
        command=str(home / "dot_bridge.exe"),
        **options,
    )


def test_refuse_null_server(tmp_path):
    path = tmp_path / "claude_desktop_config.json"
    original = b'{"mcpServers":{"dot_bridge":null}}'
    path.write_bytes(original)
    with pytest.raises(ValidationError, match="launcher"):
        install_json(tmp_path)
    assert path.read_bytes() == original


def test_fill_empty_arguments_preserves_comments(tmp_path):
    path = tmp_path / "config.toml"
    trivia = b"\r\n # reserved for extra flags\n  "
    path.write_bytes(b"[mcp_servers.dot_bridge]\nargs = [" + trivia + b"] # end")
    install_mcp.update_codex_config(tmp_path, command="dot_bridge")
    assert trivia in path.read_bytes()
