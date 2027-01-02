# SPDX-License-Identifier: 0BSD
import os
import sys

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
    if os.name == "posix":
        assert (tmp_path / "target.token").stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError):
        configure(tmp_path, dict(row, address="host\nProxyCommand false"), None, "/tmp/router")


def test_package_install_uses_confirmed_route_when_direct_login_fails(tmp_path, monkeypatch):
    from dot_bridge import compute_clone_wire as wire

    monkeypatch.setattr(
        wire.routes, "ssh_roads", lambda *a, **kw: {"direct": ["direct", "receive"], "relay": ["relay", "receive"]}
    )
    monkeypatch.setattr(wire.guest, "inventory", lambda *a, **kw: {"packages": {}})
    monkeypatch.setattr(wire.prepared, "stage", lambda *a: {})
    monkeypatch.setattr(wire, "installed_packages", lambda: {})
    calls = []

    def call(argv, request, **kw):
        calls.append((argv[0], request["verb"]))
        if argv[0] == "direct":
            raise wire.RemoteError("clone_response_unconfirmed")
        return {"equal": [], "missing": []} if request["verb"] == "packages" else True

    monkeypatch.setattr(wire, "call", call)
    request = dict(id="a" * 24, disk_hash="old", body=dict(target=dict(disk_hash="new"), config="config", aliases={}))
    assert wire.stage(tmp_path, tmp_path, request)["packages"]["missing"] == []
    assert ("direct", "packages") not in calls
    assert calls.count(("relay", "packages")) == 1


def test_foreground_tailnet_path_belongs_to_its_control_login(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from types import SimpleNamespace
    from dot_bridge import compute_clone_link as link

    calls = []

    def run(argv, **kw):
        return SimpleNamespace(
            returncode=0,
            stdout=b'{"Self":{"ID":"node","TailscaleIPs":["100.64.0.2"]}}' if argv[1] == "status" else b"{}",
        )

    def popen(argv, **kw):
        assert "--bg" not in argv and "--tcp=32000" in argv
        calls.append("start")
        return SimpleNamespace(terminate=lambda: calls.append("stop"), wait=lambda: calls.append("wait"))

    monkeypatch.setattr(link.subprocess, "run", run)
    monkeypatch.setattr(link.subprocess, "Popen", popen)
    with ExitStack() as stack:
        assert link.serve_tailnet(stack, "node", 32000) == "100.64.0.2"
    assert calls == ["start", "stop", "wait"]


def test_same_disk_never_opens_a_transfer_login(monkeypatch):
    from dot_bridge import compute_clone_transport as transport
    from dot_bridge.errors import BridgeError

    monkeypatch.setattr(transport.compute_clone, "OFFERED", True)
    plan = dict(handle="old", winner="spare", candidates={"spare": {"handle": "new"}})
    monkeypatch.setattr(transport.work, "recorded_disk", lambda *a: ({"compute": {}}, {"workspace": "same"}))
    monkeypatch.setattr(transport, "helper", lambda *a: pytest.fail("opened a login"))
    with pytest.raises(BridgeError) as why:
        transport.stage(None, plan)
    assert why.value.code == "clone_disk_changed"


def test_interrupted_clone_control_login_reaps_its_proxy(tmp_path):
    from contextlib import suppress
    import subprocess
    import time
    import psutil
    import pytest

    if sys.platform not in ("linux", "win32"):
        pytest.skip("Process tree ownership on Linux and Windows")
    marker = tmp_path / "ready"
    program = (
        """
import sys, subprocess, time
from dot_bridge import compute_clone_transport as transport
from pathlib import Path
wrapper = """
        + repr("""
import subprocess, sys
child = subprocess.Popen([sys.executable, "-IS", "-c", "import time; time.sleep(30)"])
print(child.pid, flush=True)
sys.stdin.read()
""")
        + """
transport.invocation = lambda *a: ([sys.executable, "-IS", "-c", wrapper], None)
with transport.helper(None, "reserved", {}, {"pin": {"sources": []}}) as (pid, exchange):
    Path(sys.argv[1]).write_text(str(pid))
    time.sleep(30)
"""
    )
    proxy = None
    with subprocess.Popen([sys.executable, "-c", program, str(marker)]) as owner:
        try:
            deadline = time.monotonic() + 15
            while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
                time.sleep(0.02)
            proxy = psutil.Process(int(marker.read_text()))
            owner.kill()
            owner.wait(timeout=10)
            _, alive = psutil.wait_procs([proxy], timeout=3)
            assert not [p for p in alive if p.status() != psutil.STATUS_ZOMBIE]
        finally:
            owner.kill()
            if proxy:
                with suppress(psutil.NoSuchProcess):
                    proxy.kill()


@pytest.mark.parametrize("guest,same", [(True, False), (False, True)])
def test_no_direct_control_or_probe(tmp_path, monkeypatch, guest, same):
    from dot_bridge import compute_clone_link as link, compute_clone_routes as routes
    import ipaddress

    address = str(ipaddress.IPv4Address(1))
    row = dict(
        host="ssh-ed25519 AAAA",
        address=address,
        port=22,
        user="user",
        guest=guest,
        pair=dict(name="pair", token="fixture"),
    )
    config, aliases, jump = link.configure(
        tmp_path, row, None, "router", source=address if same else str(ipaddress.IPv4Address(2))
    )
    assert list(routes.ssh_roads(config, aliases, jump=jump)) == ["relay"]


def test_pair_rotation(tmp_path):
    from dot_bridge import compute_clone_link as link, compute_clone_routes as routes
    from ipaddress import IPv4Address

    pairs = [dict(name=f"pair-{n}", token="private-fixture") for n in range(4)]
    row = dict(host="ssh-ed25519 AAAA", address=str(IPv4Address(1)), port=22, user="user", guest=True, pairs=pairs)
    config, aliases, _ = link.configure(tmp_path, row, None, "router")
    roads = routes.ssh_roads(config, aliases)
    assert len({routes.next_road(roads, "relay")[-2] for _ in range(16)}) == 4
    assert "private-fixture" not in config.read_text()


@pytest.mark.parametrize("verb", ["ping", "previous", "apply", "inspect", "packages", "activate"])
def test_control_cut(verb, monkeypatch):
    from dot_bridge import compute_clone_wire as wire

    calls = []

    def call(*args, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise wire.RemoteError("clone_response_unconfirmed")
        return True

    monkeypatch.setattr(wire, "call", call)
    run = lambda: wire.control({"relay": ["ssh", "receive"]}, "python", {}, verb, {})
    if verb in ("packages", "activate"):
        with pytest.raises(wire.RemoteError):
            run()
        assert len(calls) == 1
    else:
        assert run() and len(calls) == 2


def test_stage_control_requires_lock_before_ack(monkeypatch):
    from dot_bridge import compute_clone_wire as wire

    script = """import sys
s=sys.stdin.buffer
s.read(int(s.readline()))
sys.stdout.reconfigure(newline="\\n")  # The other side is a Linux machine.
print("last-pass",flush=True)
assert s.readline()==b'locked\\n'
print('{"value":true}')
"""
    held = []
    assert wire.call([sys.executable, "-c", script], {}, final=lambda: held.append(True))
    assert held == [True]


def test_helper_fits_windows_ssh_argv_and_exchanges_both_requests(tmp_path, monkeypatch):
    import shlex
    import subprocess
    from dot_bridge import compute_clone_transport as transport

    fixture = tmp_path / "compute_clone_link.py"
    fixture.write_text(
        "import sys\nfor _ in range(2): print(sys.stdin.readline().strip(), flush=True)\n", encoding="utf-8"
    )
    # A helper can grow without consuming the Windows command line.
    (tmp_path / "relay_copy.py").write_text("#" + "x" * 32767 + "\n", encoding="utf-8")
    monkeypatch.setattr(transport.compute_clone_link, "__file__", str(fixture))

    def invoke(manager, handle, row, argv):
        units = len(subprocess.list2cmdline(["ssh", shlex.join(argv)]).encode("utf-16-le")) // 2 + 1
        assert units <= 32767
        return [sys.executable, *argv[1:]], None

    monkeypatch.setattr(transport, "invocation", invoke)
    request = {"role": "source", "pin": {"sources": []}}
    with transport.helper(None, "source", {}, request) as (reply, exchange):
        assert reply == request
        assert exchange({"target": "disk"}) == {"target": "disk"}


@pytest.mark.skipif(sys.platform == "win32", reason="This program runs on the machine, which is Linux.")
def test_pause_control_restores_after_controller_exception(tmp_path, monkeypatch):
    import os
    from dot_bridge import compute_clone_transport as transport

    monkeypatch.setattr(transport.work, "recorded_disk", lambda *a: ({"compute": {}}, None))

    def login(manager, handle, row, args):
        return [sys.executable, *args[1:]], dict(os.environ, PATH=str(tmp_path))

    monkeypatch.setattr(transport, "invocation", login)
    with pytest.raises(KeyboardInterrupt), transport.pause_writers(None, {"handle": "old"}) as (report, check):
        assert "system timer inventory unavailable" in report["unpaused"]
        check()
        raise KeyboardInterrupt
