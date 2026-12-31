# SPDX-License-Identifier: 0BSD
import os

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
    import sys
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
