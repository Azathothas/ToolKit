# SPDX-License-Identifier: 0BSD
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from dot_bridge import gateway


@pytest.mark.parametrize("managed", [False, True])
def test_handoff_preserves_slow_request(tmp_path, managed):
    from dot_bridge.gateway_restart import request_restart

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "NO_PROXY": "*", "DOT_BRIDGE_BASE_URL": url, "DOT_BRIDGE_ASB_URL": url}
    tokens = tmp_path / "client.token"
    tokens.write_text("test-bearer")
    args = ["--codex-home", str(tmp_path), "serve", "--port", str(port), "--token-file", str(tokens)]
    if managed:
        instance = "a" * 32
        (root / "managed.json").write_text(
            json.dumps(
                dict(instance=instance, mode="worker", pid=os.getpid(), port=port, version=gateway.RECORD_VERSION)
            )
        )
        # Exercise the real managed serve entry, with a supervisor pipe held by the test.
        cmd = [sys.executable, "-m", "dot_bridge.gateway", *args[:2], "--instance", instance, "--", *args[3:]]
    else:
        cmd = [sys.executable, "-m", "dot_bridge", *args]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, env=env)
    try:
        marker = root / f"restart-{port}.json"
        end = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < end and proc.poll() is None:
            time.sleep(0.05)
        assert marker.exists()
        slow = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            body = b'{"jsonrpc":"2.0","id":17,"method":"ping"}'
            slow.putrequest("POST", "/mcp")
            slow.putheader("Authorization", "Bearer test-bearer")
            slow.putheader("Content-Type", "application/json")
            slow.putheader("X-Request-Id", "across-restart")
            slow.putheader("Content-Length", str(len(body)))
            slow.endheaders(body[:-1])
            time.sleep(0.12)
            tokens.write_text("test-bearer\nnew-test-bearer\n")
            start = time.monotonic()
            with ThreadPoolExecutor(max_workers=1) as threads:
                future = threads.submit(request_restart, tmp_path, port)
                while not future.done():
                    assert httpx.get(url + "/healthz", trust_env=False, timeout=2).status_code == 200
                assert future.result()["restarted"]
            reply = httpx.post(
                url + "/mcp",
                content=body,
                headers={"Authorization": "Bearer new-test-bearer", "Content-Type": "application/json"},
                trust_env=False,
                timeout=2,
            )
            assert reply.status_code == 200 and time.monotonic() - start < 2
            assert httpx.get(url + "/healthz", trust_env=False, timeout=2).status_code == 200
            slow.send(body[-1:])
            response = slow.getresponse()
            assert response.status == 200 and json.loads(response.read())["id"] == 17
            slow.close()
            log = root / "gateway-access.jsonl"
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                seen = [r for r in map(json.loads, log.read_text().splitlines()) if r.get("req_id") == "across-restart"]
                if seen:
                    break
                time.sleep(0.02)
            assert len(seen) == 1 and seen[0]["status"] == 200
            # A broken replacement must leave the current server accepting.
            tokens.write_text("sha256:invalid")
            with pytest.raises(gateway.BridgeError):
                request_restart(tmp_path, port)
            assert httpx.get(url + "/healthz", trust_env=False, timeout=2).status_code == 200
        finally:
            slow.close()
    finally:
        if managed:
            (root / f"stop-{instance}").touch()
        elif os.name != "nt":
            import signal

            proc.send_signal(signal.SIGINT)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=12)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdin.close()


def test_replacement_opens_the_selected_release(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from dot_bridge import gateway_restart
    from dot_bridge.release_layout import VERSIONS

    versions = tmp_path / VERSIONS
    selected = versions / "dot-bridge-v0.2.1"
    selected.mkdir(parents=True)
    (selected / "lease").touch()
    (versions / "current").write_text(selected.name)
    monkeypatch.setattr(gateway_restart, "install_root", lambda: tmp_path)
    with ExitStack() as stack:
        assert gateway_restart._python(stack, False) == sys.executable
        expected = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        assert gateway_restart._python(stack, True) == selected / "tools" / "dot-bridge" / expected


def test_drain_deadline_ends_stalled_connection(tmp_path):
    from dot_bridge.gateway_restart import request_restart

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    command = [
        sys.executable,
        "-c",
        "import sys; from pathlib import Path; from dot_bridge import gateway_restart as r; "
        "r.DRAIN_SECONDS=0.25; sys.exit(r.supervise(sys.argv[1:], Path(sys.argv[2])))",
        "--codex-home",
        str(tmp_path),
        "serve",
        "--port",
        str(port),
        "--token",
        "test-bearer",
    ]
    proc = subprocess.Popen(command, env={**os.environ, "DOT_BRIDGE_BASE_URL": url, "DOT_BRIDGE_ASB_URL": url})
    try:
        end = time.monotonic() + 10
        while not (tmp_path / ".dot_bridge" / f"restart-{port}.json").exists():
            assert time.monotonic() < end and proc.poll() is None
            time.sleep(0.03)
        with socket.create_connection(("127.0.0.1", port), timeout=3) as stalled:
            stalled.sendall(b"GET /healthz HTTP/1.1\r\n")
            time.sleep(0.1)
            assert request_restart(tmp_path, port)["restarted"]
            try:
                assert stalled.recv(1) == b""
            except ConnectionResetError:
                pass
        assert httpx.get(url + "/healthz", timeout=2, trust_env=False).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=5)
