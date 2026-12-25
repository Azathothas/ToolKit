"""`compute connections off`: the connections of one profile end and stay away until `on`."""

import io
import json
import os
import subprocess
import sys
import threading
import time

import pytest
from portal_peer import frame
from test_compute_dial import dialed, proven  # noqa: F401
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_proxy_contract import helper, helper_argv, peer, standing  # noqa: F401

from dot_bridge import cli
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_platform as platform
from dot_bridge import compute_session as session
from dot_bridge import compute_switch as switch
from dot_bridge import compute_transport as transport


def greet(peer, sock):  # noqa: F811
    sock.sendall(frame(2, b"SSH-2.0-x\r\n"))
    peer.stop.wait(30)


def test_off_ends_an_open_connection_and_on_lets_the_client_come_back(standing, peer):  # noqa: F811
    """The real process. A client that keeps its connection sees 75 all the time."""
    home, handle = standing
    portal = peer(greet)
    program = helper_argv(home, portal, "compute", "proxy", handle)
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    with subprocess.Popen(program, **pipes) as client:
        assert client.stdout.readline() == b"SSH-2.0-x\r\n"
        assert switch.command(home, "off")["connections"] == "off"
        assert client.wait(15) == 75
        assert b"connection_lost: the connections of this profile were switched off." in client.stderr.read()
    dials = len(portal.upgrades)
    again = helper(home, "compute", "proxy", handle, peer=portal)
    assert again.returncode == 75 and b"compute proxy: connections_off: " in again.stderr
    assert len(portal.upgrades) == dials
    assert switch.command(home, "on")["connections"] == "on"
    with subprocess.Popen(program, **pipes) as client:
        assert client.stdout.readline() == b"SSH-2.0-x\r\n"
        client.kill()


def test_a_tunnel_is_ended_too(tmp_path, monkeypatch):
    monkeypatch.setattr(switch, "LOOK_S", 0.1)
    code = "import os; os.write(1,b'SSH-2.0-x'); os.read(0,1)"
    stream = platform.Stream([sys.executable, "-I", "-c", code], dict(os.environ), 20)
    ends = os.pipe()
    threading.Timer(1, lambda: switch.command(tmp_path, "off")).start()
    begun = time.monotonic()
    with switch.Watch(tmp_path, stream) as watch, os.fdopen(ends[0], "rb", 0) as source:
        transport.pump(stream, source, io.BytesIO())
        os.close(ends[1])
    assert watch.lost and time.monotonic() - begun < 15 and stream.proc.poll() is not None


def test_the_timer_still_checks_and_copies(lease, dialed, monkeypatch):  # noqa: F811
    row = proven(lease, 5)
    switch.command(lease.m.home, "off")
    assert session.run_proxy(lease.m, HANDLE) == 75 and dialed.portal.call_count == 0
    for kind, code in (("session", 75), ("certify", 0), ("export", 0)):
        monkeypatch.setenv(session.TICKET_ENV, admission.issue(row["compute"], kind))
        lease.m._store(HANDLE, row)
        assert session.run_proxy(lease.m, HANDLE, "portal") == code, kind


def test_another_profile_goes_on_and_status_says_who_does_not(lease, dialed, tmp_path):  # noqa: F811
    row = proven(lease, 5)
    switch.command(tmp_path / "another", "off")
    assert session.run_proxy(lease.m, HANDLE) == 0
    assert switch.TEXT not in (lifecycle.projection(lease.m.home, HANDLE, row).get("warning") or "")
    switch.command(lease.m.home, "off")
    assert switch.TEXT in lifecycle.projection(lease.m.home, HANDLE, row)["warning"]


@pytest.mark.parametrize("action, state", [("off", "off"), ("status", "on"), ("on", "on")])
def test_the_command_needs_no_sign_in(tmp_path, capsys, action, state):
    home = tmp_path / "home"
    home.mkdir()
    assert cli.main(["--codex-home", str(home), "--json", "compute", "connections", action]) == 0
    assert json.loads(capsys.readouterr().out)["connections"] == state
    assert switch.is_off(home) == (state == "off")
