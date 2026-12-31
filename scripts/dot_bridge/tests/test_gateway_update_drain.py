# SPDX-License-Identifier: 0BSD
import http.client
import json
import subprocess
import sys
import time
from contextlib import closing

from conftest import write_auth_json
from ports import free_port
from test_gateway_restart import worker_startup

from dot_bridge import updater
from dot_bridge.distribution import installed_command
from dot_bridge.gateway_restart import request_restart
from dot_bridge.install_mcp import update_codex_provider_config


def test_idle_update_preserves_a_request_two_generations_back(tmp_path, monkeypatch):
    # The last byte releases the old handler after maintenance. Keep this intentional partial body open.
    worker_startup(
        tmp_path,
        monkeypatch,
        "    from http.server import BaseHTTPRequestHandler\n"
        "    original = BaseHTTPRequestHandler.handle_expect_100\n"
        "    def expect(handler):\n"
        "        handler.connection.settimeout(None)\n"
        "        return original(handler)\n"
        "    BaseHTTPRequestHandler.handle_expect_100 = expect\n",
    )
    home = tmp_path / "profile"
    write_auth_json(home)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("DOT_BRIDGE_BASE_URL", base)
    monkeypatch.setenv("DOT_BRIDGE_ASB_URL", base)
    update_codex_provider_config(home, base_url=base + "/v1", set_default=True)
    cli = [sys.executable, "-m", "dot_bridge", "--codex-home", str(home), "gateway"]
    subprocess.run([*cli, "configure", "--mode", "worker", "--port", str(port)], check=True, timeout=40)
    subprocess.run([*cli, "start"], check=True, timeout=40)
    launcher = installed_command()
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=45)) as slow:
            body = b'{"jsonrpc":"2.0","id":7,"method":"ping"}'
            slow.putrequest("POST", "/mcp")
            token = (home / ".dot_bridge/managed-token.txt").read_text().strip()
            slow.putheader("Authorization", "Bearer " + token)
            slow.putheader("Content-Type", "application/json")
            slow.putheader("Content-Length", str(len(body)))
            slow.putheader("Expect", "100-continue")
            slow.endheaders(body[:-1])
            with slow.sock.makefile("rb") as headers:
                assert headers.readline().startswith(b"HTTP/1.1 100 ")
                assert headers.readline() == b"\r\n"
            for _ in range(2):
                assert request_restart(home, port)["restarted"]
            time.sleep(5.5)  # Update maintenance may stop a listener after five idle seconds.
            previous = updater.gateway_info(home, launcher)
            assert previous["healthy"] and previous["owned"]
            result = updater.maintenance(home, launcher, previous, "dot-bridge-v9.9.9")
            slow.send(body[-1:])
            response = slow.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["id"] == 7
            assert result["restart_pending"]
        # The remaining generation becomes eligible for ordinary maintenance.
        end = time.monotonic() + 20
        while updater.gateway_info(home, launcher)["in_flight"] != 0:
            assert time.monotonic() < end
            time.sleep(0.1)
    finally:
        subprocess.run([*cli, "stop"], check=True, timeout=40)
