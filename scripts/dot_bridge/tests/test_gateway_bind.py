# SPDX-License-Identifier: 0BSD
import json
import os
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler

import pytest
from conftest import write_auth_json

from dot_bridge.echo import EchoServer
from dot_bridge.errors import BridgeError
from dot_bridge.http_server import GatewayServer


@pytest.mark.parametrize("server_class", [GatewayServer, EchoServer])
def test_listener_bind_and_clean_restart(server_class):
    with server_class(("127.0.0.1", 0), BaseHTTPRequestHandler) as first:
        address = first.server_address
        if sys.platform == "win32":
            assert first.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE)
        else:
            assert first.socket.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR)
        with pytest.raises(BridgeError) as refused, server_class(address, BaseHTTPRequestHandler):
            pytest.fail("Second listener bound an occupied port")
        assert refused.value.code == "gateway_port_in_use"
        assert str(address[1]) in str(refused.value)
        # Exercise clean shutdown with a connection that has actually been accepted.
        with socket.create_connection(address, timeout=5) as client:
            connection, _ = first.get_request()
            with connection:
                client.shutdown(socket.SHUT_WR)
                assert connection.recv(1) == b""
    with server_class(address, BaseHTTPRequestHandler) as restarted:
        assert restarted.server_port == address[1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows exclusive listener ownership")
@pytest.mark.parametrize("extra", [[], ["--force-plane", "echo"], ["--host", "::"]])
def test_serve_reports_occupied_port(tmp_path, extra):
    write_auth_json(tmp_path)
    with GatewayServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as held:
        port = str(held.server_port)
        cmd = [
            sys.executable,
            "-m",
            "dot_bridge",
            "--json",
            "--codex-home",
            str(tmp_path),
            "serve",
            "--port",
            port,
            "--token",
            "offline-fixture",
            *extra,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    assert result.returncode != 0
    reply = json.loads(result.stdout)
    assert reply["code"] == "gateway_port_in_use", reply
    assert port in reply["error"]
    assert f"PID {os.getpid()}" in reply["error"]
    assert "gateway status" in reply["error"]


@pytest.mark.parametrize("command", [("exec", "proxy"), ("exec-recorder",)])
def test_exec_proxy_conflict_does_not_announce_readiness(tmp_path, command):
    write_auth_json(tmp_path)
    with GatewayServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as held:
        port = str(held.server_port)
        cmd = [
            sys.executable,
            "-m",
            "dot_bridge",
            "--json",
            "--codex-home",
            str(tmp_path),
            *command,
            "--listen",
            f"127.0.0.1:{port}",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    assert result.returncode != 0 and "listening" not in result.stderr
    reply = json.loads(result.stdout)
    assert reply["code"] == "gateway_port_in_use"
    assert port in reply["error"] and "gateway status" in reply["error"]
    if sys.platform == "win32":
        assert f"PID {os.getpid()}" in reply["error"]
