"""PODNET1/PODNET2 (#154): podnet via WARP as an opt-in UML route, with `out` and passt kept as its fallbacks."""

import json
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from dot_bridge.guest_kit import guest_up, podnet

RUN = PurePosixPath("/workspace/lease/vm/run")
ARGV = [
    "-f", "-s", str(RUN / "net.sock"), "--seqpacket", "--no-namespaces", "--fence", "-4", "-a", "192.168.127.2",
    "-n", "255.255.255.0", "-g", "192.168.127.1", "--no-map-gw", "--no-dhcp", "--dns-forward", "192.168.127.1",
    "-m", "65520", "-t", "127.0.0.1/2022:22", "-u", "41641", "-q",
]  # fmt: skip


@pytest.fixture
def posix_paths(monkeypatch):
    monkeypatch.setattr(podnet, "Path", PurePosixPath)


def test_warp_route_declares_both_networks_and_a_per_vm_state_dir(posix_paths):
    text = podnet.block_yaml(podnet.route(ARGV, RUN, "warp", RUN / "podnet-state"))
    assert text.splitlines()[:4] == [
        "state_dir: /workspace/lease/vm/run/podnet-state",
        "networks:",
        "  warp: warp:lanes=4",
        "  out: process",
    ]
    assert "    via: warp" in text.splitlines()
    assert "      - 127.0.0.1:2022=192.168.127.2:22" in text.splitlines()
    assert "    tcp_buffer: 1048576" in text.splitlines()
    assert "  - wire: unix-eth:/workspace/lease/vm/run/net.sock" in text.splitlines()


def test_out_route_is_unchanged_and_has_no_state(posix_paths):
    config = podnet.route(ARGV, RUN)
    assert config["networks"] == {"out": "process"}
    assert "state_dir" not in config
    assert config["guests"][0]["via"] == "out"


@pytest.mark.parametrize("via,state", [("warp", None), ("out", RUN / "s"), ("tor", None), ("relay", RUN / "s")])
def test_route_refuses_unknown_or_stateless_combinations(posix_paths, via, state):
    with pytest.raises(ValueError, match="invalid podnet route"):
        podnet.route(ARGV, RUN, via, state)


def test_settings_carry_the_route_as_data(tmp_path, monkeypatch):
    written = {}
    monkeypatch.setattr(podnet, "atomic_data", lambda directory, name, data: written.update({name: data}))
    podnet.save_settings(tmp_path, "http://proxy.example:3128", via="warp")
    assert json.loads(written["podnet-net.env"]) == {"https_proxy": "http://proxy.example:3128", "via": "warp"}
    with pytest.raises(ValueError, match="invalid podnet route"):
        podnet.save_settings(tmp_path, "http://proxy.example:3128", via="split+https://relay.example")


@pytest.mark.parametrize(
    "config,failed,expected",
    [
        ({"net": "podnet", "via": "warp"}, None, ["warp", "podnet", "passt"]),
        ({"net": "podnet", "via": "out"}, None, ["podnet", "passt"]),
        ({"net": "podnet"}, None, ["podnet", "passt"]),  # settings saved before the route choice
        ({"net": "passt", "via": "warp"}, None, ["passt"]),
        ({"net": "podnet", "via": "warp"}, "warp", ["podnet", "passt"]),
        ({"net": "podnet", "via": "warp"}, "podnet", ["passt"]),
        ({"net": "podnet", "via": "out"}, "warp", ["passt"]),
    ],
)
def test_fallback_chain(config, failed, expected):
    assert guest_up.chain(config, failed) == expected


def test_new_leases_keep_the_proxy_route_until_warp_is_selected():
    assert guest_up.DEFAULT_VIA == "out"
    assert guest_up.ROUTES == {"warp": "warp", "podnet": "out"}


def _lease(tmp_path, monkeypatch, saved=None):
    import sys

    from dot_bridge.guest_kit import trust

    (tmp_path / "in").mkdir()
    (tmp_path / "in/proxy-ca.pem").write_bytes(b"fixture")
    (tmp_path / "allocation.json").write_text("{}")
    if saved is not None:
        (tmp_path / "settings.json").write_text(json.dumps(saved))
    monkeypatch.setitem(sys.modules, "trust", trust)
    monkeypatch.setattr(trust, "anchor", lambda *_: None)
    monkeypatch.setattr(guest_up.podnet, "atomic_data", lambda parent, name, data: (parent / name).write_bytes(data))
    monkeypatch.setattr(guest_up.verify, "verify_kit", lambda *a, **kw: None)
    monkeypatch.setattr(guest_up, "reap_namespaces", lambda root: None)


def _args(**kw):
    base = dict(action="up", size=None, net=None, ram_percent=None, ca_sha256="c" * 64, via=None)
    return SimpleNamespace(**{**base, **kw})


def test_warp_failure_falls_back_to_out_then_passt_with_clear_status(tmp_path, monkeypatch):
    _lease(tmp_path, monkeypatch)
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            raise ConnectionRefusedError
        if action in ("warp", "podnet"):
            raise guest_up.PodnetUnavailable(f"{action} egress", network=action)
        return {"network": action}

    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda root: calls.append("spawn"))
    result = guest_up.lifecycle(tmp_path, _args(via="warp"))
    assert calls == ["check", "spawn", "warp", "kill", "spawn", "podnet", "kill", "spawn", "passt"]
    assert result["network"] == "passt"
    assert [f["route"] for f in result["fallback"]] == ["warp", "out"]
    assert json.loads((tmp_path / "settings.json").read_bytes())["via"] == "warp"


def test_warp_failure_stops_at_out_when_it_works(tmp_path, monkeypatch):
    _lease(tmp_path, monkeypatch)
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            raise ConnectionRefusedError
        if action == "warp":
            raise guest_up.PodnetUnavailable("guest did not start with podnet via warp", network="warp")
        return {"network": "podnet", "route": "out"}

    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda root: None)
    result = guest_up.lifecycle(tmp_path, _args(via="warp"))
    assert calls == ["check", "warp", "kill", "podnet"]
    assert result["route"] == "out"
    assert result["fallback"] == [{"route": "warp", "detail": "guest did not start with podnet via warp"}]


def test_running_warp_guest_that_fails_its_check_moves_to_out(tmp_path, monkeypatch):
    _lease(
        tmp_path, monkeypatch, {"net": "podnet", "size": None, "ram_percent": 80, "ca_sha256": "c" * 64, "via": "warp"}
    )
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            raise guest_up.raise_for(
                {"error": "PodnetUnavailable", "step": "guest HTTPS egress (warp)", "detail": "x", "network": "warp"}
            )
        return {"network": "podnet", "route": "out"}

    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda root: None)
    result = guest_up.lifecycle(tmp_path, _args())
    assert calls == ["check", "kill", "podnet"]
    assert result["fallback"][0]["route"] == "warp"


def test_legacy_settings_keep_the_proxy_route_and_refuse_a_silent_switch(tmp_path, monkeypatch):
    saved = {"net": "podnet", "size": None, "ram_percent": 80, "ca_sha256": "c" * 64}
    _lease(tmp_path, monkeypatch, saved)
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            raise ConnectionRefusedError
        return {"network": "podnet", "route": "out"}

    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda root: None)
    assert guest_up.lifecycle(tmp_path, _args())["route"] == "out"
    assert calls == ["check", "podnet"]
    with pytest.raises(ValueError, match="settings differ"):
        guest_up.lifecycle(tmp_path, _args(via="warp"))


@pytest.mark.parametrize("via", [None, "out"])
def test_the_default_and_an_explicit_out_select_the_proxy_route_on_first_boot(tmp_path, monkeypatch, via):
    _lease(tmp_path, monkeypatch)
    calls = []

    def call(root, action):
        calls.append(action)
        if action == "check":
            raise ConnectionRefusedError
        return {"network": "podnet", "route": "out"}

    monkeypatch.setattr(guest_up, "call", call)
    monkeypatch.setattr(guest_up, "spawn", lambda root: None)
    guest_up.lifecycle(tmp_path, _args(via=via))
    assert calls == ["check", "podnet"]
    assert json.loads((tmp_path / "settings.json").read_bytes())["via"] == "out"


def test_supervisor_error_names_the_failed_route():
    with pytest.raises(guest_up.PodnetUnavailable) as caught:
        guest_up.raise_for({"error": "PodnetUnavailable", "step": "router (warp)", "network": "warp"})
    assert caught.value.network == "warp"
    with pytest.raises(guest_up.PodnetUnavailable) as caught:
        guest_up.raise_for({"error": "PodnetUnavailable", "network": "passt"})
    assert caught.value.network is None


def test_trust_is_installed_on_every_route(monkeypatch, tmp_path):
    """The proxy CA stays installed under warp, so a fallback to out or passt needs no new trust step."""
    import os

    if not os.path.exists(f"/proc/{os.getpid()}/exe"):
        pytest.skip("needs a Linux /proc for the router check")
    commands = []
    monkeypatch.setattr(guest_up, "ssh", lambda command, **kw: commands.append(command))
    monkeypatch.setattr(guest_up, "INBOX", tmp_path)
    monkeypatch.setattr(guest_up, "VM", tmp_path)
    monkeypatch.setattr(guest_up, "guest_engine", lambda: "inproc")
    (tmp_path / "proxy-ca.pem").write_bytes(b"pem")
    key = "ssh-ed25519 " + "A" * 68
    (tmp_path / "authorized_keys").write_text(key)
    (tmp_path / "key.pub").write_text(key)
    (tmp_path / "run").mkdir()
    (tmp_path / "run/passt.pid").write_text(str(os.getpid()))
    result = guest_up.check_guest("warp", {"ca_sha256": "c" * 64}, observed={"name": "g"})
    assert result == {"name": "g", "network": "podnet", "route": "warp", "engine": "inproc"}
    assert " podnet inproc " in commands[0]
    assert commands[-1].endswith("https://pypi.org/simple/pip/")


def test_pc_route_override(monkeypatch):
    from dot_bridge import compute_guest
    from dot_bridge.errors import BridgeError

    monkeypatch.delenv("DOT_BRIDGE_GUEST_PODNET_VIA", raising=False)
    assert compute_guest.route_option() == []
    monkeypatch.setenv("DOT_BRIDGE_GUEST_PODNET_VIA", "OUT")
    assert compute_guest.route_option() == ["--via", "out"]
    monkeypatch.setenv("DOT_BRIDGE_GUEST_PODNET_VIA", "relay")
    with pytest.raises(BridgeError, match="warp or out"):
        compute_guest.route_option()


@pytest.mark.parametrize("failure", [PermissionError(13, "Permission denied"), ValueError("pid"), None])
def test_a_stopped_or_foreign_router_is_a_podnet_failure(monkeypatch, tmp_path, failure):
    """Found by the PODNET1 drill: a reused PID made /proc/PID/exe unreadable, and the PermissionError skipped
    the fallback. Any unreadable or missing router now selects the next route."""
    monkeypatch.setattr(guest_up, "VM", tmp_path)
    (tmp_path / "run").mkdir()
    if failure is not None:
        (tmp_path / "run/passt.pid").write_text("4242")

        class Proc(type(tmp_path)):
            def exists(self, *a, **kw):
                raise failure

        monkeypatch.setattr(guest_up, "Path", Proc)
    with pytest.raises(guest_up.PodnetUnavailable, match="router stopped .podnet via warp"):
        guest_up.check_guest("warp", {"ca_sha256": "c" * 64}, observed={"name": "g"})
