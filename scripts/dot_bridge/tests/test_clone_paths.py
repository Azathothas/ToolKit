# SPDX-License-Identifier: 0BSD
import pytest


def test_route_config_pins_each_endpoint_and_keeps_tokens_out_of_config(tmp_path):
    from dot_bridge.compute_clone_link import configure

    row = dict(
        host="ssh-ed25519 AAAA",
        address="192.0.2.1",
        port=40022,
        user="user",
        pair=dict(name="pair-fixture", token="private-fixture"),
        tailnet="100.64.0.1",
    )
    config, aliases, jump = configure(tmp_path, row, row, "/tmp/router")
    assert set(aliases) == {"direct", "tailnet", "relay"} and jump == "hop"
    text = config.read_text()
    assert "HostKeyAlias target" in text and "HostKeyAlias hop" in text
    assert "private-fixture" not in text
    assert (tmp_path / "target.token").stat().st_mode & 0o077 == 0 if __import__("os").name == "posix" else True
    with pytest.raises(ValueError):
        configure(tmp_path, dict(row, address="host\nProxyCommand false"), None, "/tmp/router")
