# SPDX-License-Identifier: 0BSD
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler

import psutil
import pytest

from dot_bridge import listener
from dot_bridge.errors import BridgeError
from dot_bridge.http_server import GatewayServer

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows TCP listener table")

# A separate process gives the socket its own lifetime and a verifiable owner.
_HOLDER = """
import os, socket, sys
host, mode, v6only = sys.argv[1:]
with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET) as sock:
    if ':' in host:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, int(v6only))
    if mode != 'default':
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, mode), 1)
    sock.bind((host, 0))
    sock.listen()
    sock.settimeout(15)
    print(sock.getsockname()[1], os.getpid(), flush=True)
    for _ in range(3):
        conn, _ = sock.accept()
        with conn:
            conn.sendall(b'O')
"""


@pytest.mark.parametrize("option", ["default", "SO_REUSEADDR", "SO_EXCLUSIVEADDRUSE"])
@pytest.mark.parametrize(
    "held,requested,v6only,conflict",
    [
        ("0.0.0.0", "127.0.0.1", False, True),
        ("127.0.0.1", "0.0.0.0", False, True),
        ("::", "127.0.0.1", False, True),
        ("127.0.0.1", "::", False, True),
        ("::", "::1", True, True),
        ("::1", "::", True, True),
        ("::", "127.0.0.1", True, False),
        ("127.0.0.1", "127.0.0.2", False, False),
    ],
)
def test_existing_owner_keeps_connections(option, held, requested, v6only, conflict):
    with subprocess.Popen(
        [sys.executable, "-c", _HOLDER, held, option, str(int(v6only))],
        stdout=subprocess.PIPE,
        text=True,
    ) as owner:
        try:
            port, pid = map(int, owner.stdout.readline().split())
            if conflict:
                with (
                    pytest.raises(BridgeError) as error,
                    GatewayServer((requested, port), BaseHTTPRequestHandler),
                ):
                    pytest.fail("Overlapping listener accepted")
                assert error.value.code == "gateway_port_in_use"
                assert f"PID {pid}" in str(error.value)
            else:
                with GatewayServer((requested, port), BaseHTTPRequestHandler) as allowed:
                    assert allowed.server_port == port
            dest = "::1" if ":" in held and (v6only or ":" in requested) else "127.0.0.1"
            for _ in range(3):
                with socket.create_connection((dest, port), timeout=5) as client:
                    assert client.recv(1) == b"O"
            assert owner.wait(timeout=5) == 0
        finally:
            if owner.poll() is None:
                owner.kill()


def test_listener_appearing_during_bind_releases_socket(monkeypatch):
    with GatewayServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as initial:
        address = initial.server_address
    rows = iter([[], [("0.0.0.0", 123)]])
    with monkeypatch.context() as patch:
        patch.setattr(listener, "_windows_listeners", lambda port: next(rows))
        with pytest.raises(BridgeError, match="PID 123"):
            GatewayServer(address, BaseHTTPRequestHandler)
    with GatewayServer(address, BaseHTTPRequestHandler) as restarted:
        assert restarted.server_address == address


def test_listener_table_fallback(monkeypatch):
    with socket.socket() as owner:
        owner.bind(("0.0.0.0", 0))
        owner.listen()
        port = owner.getsockname()[1]

        def denied(kind):
            raise psutil.AccessDenied()

        monkeypatch.setattr(psutil, "net_connections", denied)
        with pytest.raises(BridgeError) as error:
            GatewayServer(("127.0.0.1", port), BaseHTTPRequestHandler)
        assert error.value.code == "gateway_port_in_use"


def test_ipv6_only_candidate_can_share_port_with_ipv4_owner():
    class IPv6Only(GatewayServer):
        address_family = socket.AF_INET6

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            super().server_bind()

    with (
        GatewayServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as held,
        IPv6Only(("::", held.server_port), BaseHTTPRequestHandler) as allowed,
    ):
        assert allowed.server_port == held.server_port


@pytest.mark.parametrize(
    "output",
    ["", "garbage\n", "  TCP    0.0.0.0:1    0.0.0.0:0    LISTENING    unknown\n", "  TCP    0.0.0.0:1\n"],
)
def test_unreadable_listener_table_refuses_the_port(monkeypatch, output):
    def denied(kind):
        raise psutil.AccessDenied()

    with GatewayServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as free:
        address = free.server_address
    monkeypatch.setattr(psutil, "net_connections", denied)
    monkeypatch.setattr(subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, output, ""))
    with pytest.raises(BridgeError, match="Could not check TCP listeners"):
        GatewayServer(address, BaseHTTPRequestHandler)
