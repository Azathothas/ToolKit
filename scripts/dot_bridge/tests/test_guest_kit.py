import json
from datetime import UTC, datetime

import pytest

from dot_bridge.guest_kit import podnet, sizing


def test_parent_and_leaf_limits_and_integer_units(tmp_path):
    leaf = tmp_path / "leaf"
    leaf.mkdir()
    (leaf / "cpu.max").write_text("450000 100000")
    (tmp_path / "cpu.max").write_text("300000 100000")
    (tmp_path / "memory.max").write_text("max")
    (leaf / "memory.high").write_text(str(32 * 2**30))
    aff = {2, 3, 8, 9, 10}
    limits = sizing.envelope(aff, 64 * 2**30, 60 * 10**9, sizing.groups(tmp_path, "/leaf"))
    now = datetime(2026, 12, 18, 12, 15, 30, 123000, tzinfo=UTC)
    plan = sizing.plan(limits, aff, now=now)
    assert plan == dict(
        cpus=3, cpu_list=[2, 3, 8], mem_mib=26214, disk_bytes=54 * 10**9, name="3v25g54d-dots-draft-20261218121530123"
    )
    assert sizing.plan(limits, aff, now=now, occupied={plan["name"]})["name"].endswith("124")
    assert sizing.plan(limits, aff, ram_percent=90)["mem_mib"] == 29491
    assert sizing.plan(limits, aff, size="2v5g1d")["cpu_list"] == [2, 3]
    for size in ["4v1g1d", "1v33g1d", "1v1g61d", "1v1g2d;"]:
        with pytest.raises(ValueError):
            sizing.plan(limits, aff, size=size)


def test_podnet_only_publishes_guest_ssh(tmp_path):
    args = [
        "--fence",
        "-s",
        str(tmp_path / "net.sock"),
        "-t",
        "127.0.0.1/2022:22",
        "-u",
        "41641",
        "-m",
        "65520",
        "-a",
        "192.168.127.2",
        "-n",
        "255.255.255.0",
        "-g",
        "192.168.127.1",
        "--dns-forward",
        "192.168.127.1",
    ]
    spec = podnet.route(args, tmp_path, state=tmp_path / "state")
    assert spec["guests"][0]["wire"] == f"unix-eth:{tmp_path / 'net.sock'}"
    assert json.loads(json.dumps(spec))["guests"][0]["publish"] == [
        "127.0.0.1:2022=192.168.127.2:22",
        "udp:127.0.0.1:41641=192.168.127.2:41641",
    ]
    args[4] = "0.0.0.0/2022:22"
    with pytest.raises(ValueError):
        podnet.route(args, tmp_path, state=tmp_path / "state")


def test_podnet_route_file_is_block_yaml(tmp_path):
    args = [
        "--fence",
        "-s",
        str(tmp_path / "net.sock"),
        "-t",
        "127.0.0.1/2022:22",
        "-u",
        "41641",
        "-m",
        "65520",
        "-a",
        "192.168.127.2",
        "-n",
        "255.255.255.0",
        "-g",
        "192.168.127.1",
        "--dns-forward",
        "192.168.127.1",
    ]
    spec = podnet.route(args, tmp_path, state=tmp_path / "state")
    run = "/workspace/env-0/vm/run"  # the guest's real, POSIX run directory
    spec["state_dir"] = f"{run}/podnet-state"
    spec["control"] = f"unix:{run}/podnet-route.ctl"
    spec["guests"][0]["wire"] = f"unix-eth:{run}/net.sock"
    lines = podnet.block_yaml(spec).splitlines()
    assert not any(c in "".join(lines) for c in "{}[]\"'")
    assert lines[:2] == [f"state_dir: {run}/podnet-state", "networks:"]
    assert lines[2:5] == ["  out: process", f"control: unix:{run}/podnet-route.ctl", "guests:"]
    assert lines[5] == f"  - wire: unix-eth:{run}/net.sock"
    assert "    publish:" in lines and "      - 127.0.0.1:2022=192.168.127.2:22" in lines
    assert "    tcp_buffer: 1048576" in lines and "    mtu: 65520" in lines
    for bad in ({"k": "a b"}, {"k": "x: y"}, {"k": True}, {"k": None}, {"k #": "v"}, {"k": "C:\\x"}):
        with pytest.raises(ValueError):
            podnet.block_yaml(bad)


def test_proxy_is_literal_data():
    url = "http://u:p$word;@proxy.example:3128"
    assert podnet.proxy_settings(url) == {"https_proxy": url}
    for value in ("", "direct", "ftp://proxy", "https://server\n", "https://server:0"):
        with pytest.raises(ValueError):
            podnet.proxy_settings(value)
