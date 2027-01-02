# SPDX-License-Identifier: 0BSD
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx
import psutil
import pytest
from ports import free_port

from dot_bridge import fileio, gateway


@pytest.mark.parametrize("managed", [False, True])
def test_handoff_preserves_slow_request(tmp_path, managed):
    from dot_bridge.gateway_restart import request_restart

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    port = free_port()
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
        end = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < end and proc.poll() is None:
            time.sleep(0.05)
        assert marker.exists()
        slow = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        try:
            said = b'{"jsonrpc":"2.0","id":17,"method":"ping"}'
            body = said + b" " * 4000  # A byte now and then: the gateway closes a body that is silent for 15 s.
            slow.putrequest("POST", "/mcp")
            slow.putheader("Authorization", "Bearer test-bearer")
            slow.putheader("Content-Type", "application/json")
            slow.putheader("X-Request-Id", "across-restart")
            slow.putheader("Content-Length", str(len(body)))
            slow.endheaders(said)
            sent = len(said)
            time.sleep(0.12)
            tokens.write_text("test-bearer\nnew-test-bearer\n")
            with ThreadPoolExecutor(max_workers=1) as threads:
                future = threads.submit(request_restart, tmp_path, port)
                while not future.done():
                    assert httpx.get(url + "/healthz", trust_env=False, timeout=30).status_code == 200
                    slow.send(b" ")
                    sent += 1
                    time.sleep(0.05)  # Else a long restart meets the limit of requests.
                assert future.result()["restarted"]
            reply = httpx.post(
                url + "/mcp",
                content=body,
                headers={"Authorization": "Bearer new-test-bearer", "Content-Type": "application/json"},
                trust_env=False,
                timeout=30,
            )
            # The slow request is still open here, so the handoff did not wait for it.
            assert reply.status_code == 200
            assert httpx.get(url + "/healthz", trust_env=False, timeout=30).status_code == 200
            slow.send(body[sent:])
            response = slow.getresponse()
            assert response.status == 200 and json.loads(response.read())["id"] == 17
            slow.close()
            log = root / "gateway-access.jsonl"
            # The row follows the answer. A long wait tells a late row from a lost one.
            deadline = time.monotonic() + 15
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
            assert httpx.get(url + "/healthz", trust_env=False, timeout=30).status_code == 200
        finally:
            slow.close()
    finally:
        if managed:
            (root / f"stop-{instance}").touch()
        elif os.name != "nt":
            proc.send_signal(signal.SIGINT)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdin.close()


START_MODES = {
    "profiles": ("serve", ("--pool-profiles", "first,second", "--share-history", "--pool-slots", "4")),
    "named pool": ("serve", ("--dot-pool", "pair")),
    "single profile": ("serve", ("--host", "127.0.0.1", "--force-plane", "worker")),
    "separate clients": ("serve", ("--token-file", "{other}")),
    "named pool clients": (
        "serve",
        ("--dot-pool", "pair", "--pool-slots", "2", "--token-file", "{other}", "--token-file", "{third}"),
    ),
    "full MCP": ("serve", ("--mcp-tool-set", "full", "--enable-destructive-tools")),
    "pool credits": ("serve", ("--dot-pool", "pair", "--allow-codex-credits", "--codex-model", "gpt-6.2-sol")),
    "managed environment": ("serve", ("--worker-environment", "managed")),
    "read-only environment": ("serve", ("--worker-environment", "pc_readonly", "--worker-pc-root", "{project}")),
    "managed worker": ("managed", ("--mode", "worker")),
    "managed room": ("managed", ("--mode", "room")),
    "managed credits": ("managed", ("--mode", "subagent", "--allow-codex-credits")),
    "managed container": ("managed", ("--worker-environment", "managed")),
    "managed pool": ("managed", ("--dot-pool", "pair")),
}


# Each distinct guide invocation runs with fixture paths, credentials and a free port.
# Keep the reviewed argument vectors independent of the Markdown being checked.
GUIDE_STARTS = (
    "serve",
    "serve --token-file client.token",
    "serve --token-file FILE",
    "serve --pool-profiles p1,p2 --share-history --token-file FILE",
    "serve --pool-profiles p1,p2 --share-history --pool-slots 4 --token-file TOKEN_FILE",
    "serve --host 127.0.0.1 --port 18426 --token-file tokens.txt --force-plane worker",
    "serve --mcp-tool-set full --enable-destructive-tools",
    "serve --dot-pool dev",
    "serve --dot-pool dev --pool-slots 2 --token-file a.token --token-file b.token --token-file c.token",
    "serve --dot-pool POOL --token-file FILE",
    "serve --force-plane echo --port 0 --token-file FILE --echo-fixture summary",
    "gateway start",
)


def check_documented_starts(guide):
    lines = re.sub(r"[\\`][ \t]*\n[ \t]*", " ", guide)
    starts = set()
    for command in [*re.findall(r"`([^`\n]+)`", guide), *lines.splitlines()]:
        match = re.fullmatch(
            r"(?:dot_bridge|\.\\dot_bridge\.ps1)\s+((?:--.*?\s+)?(?:serve|gateway start)(?:\s+.*)?)",
            command.strip(),
        )
        if match and "--help" not in match[1].split():
            starts.add(" ".join(match[1].split()))
    assert starts == set(GUIDE_STARTS)


def test_documented_gateway_start_options_have_a_restart_case():
    guide = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    check_documented_starts(guide)


START_CASES = START_MODES.copy()
for command in GUIDE_STARTS:
    action = "serve" if command.startswith("serve") else "gateway start"
    START_CASES["guide " + command] = ("guide " + action, tuple(command.removeprefix(action).split()))


@pytest.mark.parametrize(("kind", "options"), START_CASES.values(), ids=START_CASES)
def test_restart_start_modes(tmp_path, kind, options, monkeypatch):
    from conftest import write_auth_json
    from test_revoked_signin import Service, TAKEN
    from threading import Thread
    from dot_bridge.http_server import parse_token_specs

    home = tmp_path / "gateway"
    root = home / ".dot_bridge"
    root.mkdir(parents=True)
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"root": str(tmp_path), "profiles": {"first": {}, "second": {}}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(profiles))
    for member in ("first", "second"):
        write_auth_json(tmp_path / member / ".codex", account_id=member)
    write_auth_json(home)
    token = tmp_path / "alpha.token"
    token.write_text("synthetic-alpha")
    other = tmp_path / "beta.token"
    other.write_text("synthetic-beta")
    third = tmp_path / "gamma.token"
    third.write_text("synthetic-gamma")
    port = free_port()
    project = tmp_path / "project"
    project.mkdir()
    documented = kind.startswith("guide ")
    managed = kind in ("managed", "guide gateway start")
    cli = [sys.executable, "-m", "dot_bridge", "--codex-home", str(home)]
    options = [word.format(other=other, third=third, project=project) for word in options]
    if documented:
        substitutions = {
            "p1,p2": "first,second",
            "dev": "pair",
            "POOL": "pair",
            "TOKEN_FILE": str(token),
            "FILE": str(token),
            "client.token": str(token),
            "tokens.txt": str(token),
            "a.token": str(token),
            "b.token": str(other),
            "c.token": str(third),
        }
        options = [substitutions.get(word, word) for word in options]
        if "--port" in options and "--echo-fixture" not in options:
            options[options.index("--port") + 1] = str(port)
    if "--dot-pool" in options:
        from dot_bridge.profiles import MANAGED_PRINCIPAL

        files = [token, other, third] if str(third) in options else [token]
        grants = [p.principal_id for p in parse_token_specs([path.read_text() for path in files])]
        if managed:
            grants = [MANAGED_PRINCIPAL]
        (root / "dot-pools.json").write_text(
            json.dumps([dict(id="pair", members=["first", "second"], principals=grants, share_history=True)])
        )
    with Service() as service:
        service.answer = TAKEN
        upstream = f"http://127.0.0.1:{service.server_port}"
        env = {**os.environ, "DOT_BRIDGE_BASE_URL": upstream, "DOT_BRIDGE_ASB_URL": upstream}
        thread = Thread(target=service.serve_forever, daemon=True)
        thread.start()
        proc = None
        try:
            if managed:
                from dot_bridge.install_mcp import update_codex_provider_config

                update_codex_provider_config(home, base_url=f"http://127.0.0.1:{port}/v1", set_default=True)
                subprocess.run(
                    [*cli, "gateway", "configure", "--port", str(port), *options], env=env, check=True, timeout=40
                )
                opt_in = ["--allow-codex-credits"] if "--allow-codex-credits" in options else []
                if documented:
                    opt_in = options
                subprocess.run([*cli, "gateway", "start", *opt_in], env=env, check=True, timeout=40)
            else:
                bindings = [] if "--port" in options else ["--port", str(port)]
                if not documented:
                    bindings.extend(("--token-file", str(token)))
                elif "--token-file" not in options:
                    env["DOT_BRIDGE_HTTP_TOKEN"] = token.read_text()
                command = [*cli, "serve", *bindings, *options]
                if "--echo-fixture" in options:
                    # Echo starts on the kernel-assigned port in the guide and has no restart marker.
                    output = tmp_path / "echo.log"
                    with output.open("w") as log:
                        proc = subprocess.Popen(command, env=env, stderr=log)
                    end = time.monotonic() + 30
                    while not (bound := re.search(r"listening on loopback port (\d+)", output.read_text())):
                        assert proc.poll() is None and time.monotonic() < end
                        time.sleep(0.05)
                    reply = httpx.get(
                        f"http://127.0.0.1:{bound[1]}/healthz",
                        headers={"Authorization": "Bearer " + token.read_text()},
                        trust_env=False,
                    )
                    assert reply.status_code == 200 and reply.json()["route"] == "echo"
                    return
                proc = subprocess.Popen(command, env=env)
            marker = root / f"restart-{port}.json"
            end = time.monotonic() + 30
            while not marker.exists():
                assert (proc is None or proc.poll() is None) and time.monotonic() < end
                time.sleep(0.05)
            for held in (False, True, False):
                generation = json.loads(fileio.read_shared(marker))["generation"]
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=60)) as slow:
                    if held:
                        bearer = (root / "managed-token.txt" if managed else token).read_text().strip()
                        ping = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
                        body = ping + b" " * 1000
                        slow.putrequest("POST", "/mcp")
                        slow.putheader("Authorization", "Bearer " + bearer)
                        slow.putheader("Content-Type", "application/json")
                        slow.putheader("Content-Length", str(len(body)))
                        slow.putheader("Expect", "100-continue")
                        slow.endheaders(ping)
                        with slow.sock.makefile("rb") as reply:
                            assert reply.readline().startswith(b"HTTP/1.1 100 ")
                            assert reply.readline() == b"\r\n"
                        if "--pool-profiles" in options:
                            # The candidate must save a new grant, not just read the old pool.
                            token.write_text("replacement-test-client")
                    sent, end = 0, time.monotonic() + 120
                    with subprocess.Popen(
                        [*cli, "gateway", "restart", "--port", str(port), "--graceful"], env=env
                    ) as restart:
                        while restart.poll() is None:
                            assert time.monotonic() < end
                            if held:  # A slow client. The gateway ends one that sends nothing for a while.
                                slow.send(b" ")
                                sent += 1
                            time.sleep(0.5)
                    assert restart.returncode == 0
                    assert json.loads(fileio.read_shared(marker))["generation"] != generation
                    assert httpx.get(f"http://127.0.0.1:{port}/healthz", trust_env=False).status_code == 200
                    if held:
                        slow.send(body[len(ping) + sent :])
                        response = slow.getresponse()
                        assert response.status == 200 and json.loads(response.read())["id"] == 1
                        if "--pool-profiles" in options:
                            grants = json.loads((root / "dot-pools.json").read_bytes())
                            assert {p for entry in grants for p in entry["principals"]} == {
                                p.principal_id for p in parse_token_specs([bearer, token.read_text()])
                            }
        finally:
            try:
                if managed:
                    subprocess.run([*cli, "gateway", "stop"], env=env, check=True, timeout=40)
                elif proc:
                    proc.terminate()
                    try:
                        proc.wait(timeout=20)
                    finally:
                        proc.kill()
                        proc.wait()
            finally:
                service.shutdown()
                thread.join()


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


@pytest.mark.parametrize("runs_from", ["first installation", "earlier build"])
def test_replacement_opens_the_build_that_the_installer_put_beside_it(tmp_path, monkeypatch, runs_from):
    """The installer on Windows never changes a build that runs. A restart kept the old program for good."""
    from contextlib import ExitStack
    from dot_bridge import gateway_restart

    tools, store, old, new = tmp_path / "uv", tmp_path / "store", "a" * 32, "b" * 32
    first = tools / "dot-bridge"
    first.mkdir(parents=True)
    (tools / ".dot-bridge-store").write_text(str(store))
    for name in (old, new):
        (store / name / "tools/dot-bridge").mkdir(parents=True)
        (store / name / "tools/dot-bridge/uv-receipt.toml").touch()
    stage = store / (".dot-bridge-retire-" + old)
    stage.mkdir()
    (stage / "owner.json").write_text(json.dumps([str(first), str(tmp_path / "bin")]))
    prefix = first if runs_from == "first installation" else store / old / "tools/dot-bridge"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(gateway_restart, "install_root", lambda: prefix)
    with ExitStack() as stack:
        assert gateway_restart._python(stack, True) == sys.executable
        (tools / ".dot-bridge-active").write_text(new)
        found = gateway_restart._python(stack, True)
        assert found.parents[1] == store / new / "tools/dot-bridge"


@pytest.fixture
def served(tmp_path):
    """A running foreground gateway: its address and a call that restarts it."""
    from dot_bridge.gateway_restart import request_restart

    port = free_port()
    url = f"http://127.0.0.1:{port}"
    home = str(tmp_path)
    command = [sys.executable, "-m", "dot_bridge", "--codex-home", home, "serve", "--port", str(port)]
    env = {**os.environ, "DOT_BRIDGE_BASE_URL": url, "DOT_BRIDGE_ASB_URL": url}
    proc = subprocess.Popen([*command, "--token", "test-bearer"], env=env)
    try:
        end = time.monotonic() + 60
        while not (tmp_path / ".dot_bridge" / f"restart-{port}.json").exists():
            assert time.monotonic() < end and proc.poll() is None
            time.sleep(0.03)
        yield port, lambda **options: request_restart(tmp_path, port, **options)
        assert httpx.get(url + "/healthz", timeout=30, trust_env=False).status_code == 200
    finally:
        if os.name == "nt":
            proc.terminate()
        else:
            proc.send_signal(signal.SIGINT)  # Let the supervisor reap both generations.
        proc.wait(timeout=60)


def worker_startup(tmp_path, monkeypatch, setup):
    folder = tmp_path / "slow"
    folder.mkdir()
    (folder / "sitecustomize.py").write_text(
        "import sys, time, db_offline_guard\n"
        "db_offline_guard.install()\n"
        "if any('gateway_restart import _worker' in word for word in sys.orig_argv):\n" + setup
    )
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(folder), os.environ["PYTHONPATH"]]))


@pytest.fixture
def slow_start(tmp_path, monkeypatch):
    worker_startup(tmp_path, monkeypatch, "    time.sleep(3)\n")


@pytest.fixture
def slow_drain(tmp_path, monkeypatch):
    # Stop the old accept loop between receiving the drain command and marking its connections as retiring.
    worker_startup(
        tmp_path,
        monkeypatch,
        "    from dot_bridge import gateway_restart\n"
        "    class SlowDrain(gateway_restart.Drain):\n"
        "        def __init__(self, seconds):\n"
        "            time.sleep(3.5)\n"
        "            super().__init__(seconds)\n"
        "    gateway_restart.Drain = SlowDrain\n",
    )


def test_a_busy_computer_can_restart_its_gateway(slow_start, served):
    """The new process had two seconds to get ready, so a restart failed whenever the computer had other work."""
    port, restart = served
    assert restart()["restarted"]


def test_drain_deadline_ends_stalled_connection(served):
    port, restart = served
    with socket.create_connection(("127.0.0.1", port), timeout=1) as stalled:
        stalled.sendall(b"GET /healthz HTTP/1.1\r\nX-Slow: ")
        time.sleep(0.1)
        assert restart(drain=0.25) == dict(restarted=True, port=port, drain_seconds=0.25)
        # A header that never ends. Each byte starts the read limit of the server anew, so only the drain ends it.
        end = time.monotonic() + 120
        while time.monotonic() < end:
            try:
                assert stalled.recv(1) == b""
                break
            except TimeoutError:
                try:
                    stalled.sendall(b"x")
                except OSError:
                    break
            except ConnectionError:
                break
        else:
            pytest.fail("The drain did not end the connection.")


def rpc(connection, method, session=None):
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if method == "initialize" else {})}
    headers = {"Authorization": "Bearer test-bearer", "Content-Type": "application/json"}
    if session:
        headers["Mcp-Session-Id"] = session
    connection.request("POST", "/mcp", json.dumps(body), headers)
    reply = connection.getresponse()
    return reply, json.loads(reply.read())


def test_an_open_connection_moves_to_the_new_process(slow_drain, served):
    port, restart = served
    kept = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    reply, _ = rpc(kept, "initialize")
    session = reply.headers["Mcp-Session-Id"]
    assert rpc(kept, "ping", session)[0].headers["Connection"] is None
    before = kept.sock
    started = httpx.get(f"http://127.0.0.1:{port}/healthz", trust_env=False).json()["started_at"]
    time.sleep(1.1)  # The start time has whole seconds.
    assert restart()["drain_seconds"] == 4 * 3600
    # The retiring process answers what already comes on its connection. Then it closes it.
    reply, answer = rpc(kept, "ping", session)
    assert reply.status == 200 and answer["result"] == {} and reply.headers["Connection"] == "close"
    assert before.fileno() == -1 or before.recv(1) == b""
    # A client that gets 404 for its session starts a new one by the MCP rules, and it works.
    reply, answer = rpc(kept, "ping", session)
    assert reply.status == 404 and answer["error"]["code"] == "session_not_found"
    reply, _ = rpc(kept, "initialize")
    assert reply.status == 200 and reply.headers["Mcp-Session-Id"] != session
    assert rpc(kept, "ping", reply.headers["Mcp-Session-Id"])[0].status == 200
    kept.close()
    assert httpx.get(f"http://127.0.0.1:{port}/healthz", trust_env=False).json()["started_at"] > started


def test_a_connection_accepted_by_the_other_gateway_cannot_block_the_control_loop(monkeypatch):
    from socketserver import BaseRequestHandler, TCPServer
    from unittest.mock import Mock

    from dot_bridge import gateway_restart

    control = Mock()
    control.recv_bytes.return_value = b"accept"
    monkeypatch.setattr(gateway_restart, "_control", control)
    with TCPServer(("127.0.0.1", 0), BaseRequestHandler) as server:

        def competing_accept(poll_interval):
            # Both loops saw the listener readable. The other generation wins the only queued connection.
            with server.socket.accept()[0]:
                server._handle_request_noblock()

        monkeypatch.setattr(server, "serve_forever", competing_accept)
        with socket.create_connection(server.server_address), ThreadPoolExecutor(1) as threads:
            serving = threads.submit(gateway_restart.serve, server)
            try:
                serving.result(timeout=5)
            finally:
                if not serving.done():
                    with socket.create_connection(server.server_address):
                        pass


def test_a_client_that_left_before_the_accept_does_not_hold_the_gateway():
    """The look said that somebody waits, and nobody is there any more. The loop has to go on, or a stop never ends."""
    import threading
    from http.server import BaseHTTPRequestHandler

    from dot_bridge.http_server import BridgeHTTPServer

    with BridgeHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
        accepting = threading.Thread(target=server._handle_request_noblock, daemon=True)
        accepting.start()
        accepting.join(10)
        assert not accepting.is_alive()


def test_a_connection_of_the_shared_listener_waits_for_late_bytes():
    """On Windows an accepted connection takes over the mode of its listener, and a read without data would fail."""
    from http.server import BaseHTTPRequestHandler

    from dot_bridge.http_server import BridgeHTTPServer

    with BridgeHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
        server.socket.setblocking(False)
        with socket.create_connection(server.server_address, timeout=5) as client:
            for _ in range(200):
                try:
                    request, _ = server.get_request()
                    break
                except BlockingIOError:
                    time.sleep(0.01)
            with request, ThreadPoolExecutor(1) as pool:
                read = pool.submit(request.recv, 4)
                time.sleep(0.3)
                client.sendall(b"late")
                assert read.result(5) == b"late"


@pytest.fixture
def broken_start(tmp_path, monkeypatch):
    """The process of a new gateway ends at once as soon as this file is there."""
    flag = tmp_path / "broken"
    worker_startup(tmp_path, monkeypatch, f"    import os\n    if os.path.exists({str(flag)!r}): sys.exit(3)\n")
    return flag


def test_a_restart_that_was_refused_says_why_and_the_old_gateway_goes_on(broken_start, served):
    _, restart = served
    broken_start.write_text("")
    with pytest.raises(gateway.BridgeError, match="goes on as before.*ended during its start"):
        restart()
    broken_start.unlink()
    assert restart()["restarted"]


def test_a_restart_of_a_gateway_that_is_being_stopped_says_so(tmp_path, monkeypatch):
    """Two callers at once: the supervisor takes its marker away when it ends."""
    from dot_bridge import gateway_restart

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    marker = root / "restart-12345.json"
    marker.write_text(json.dumps(dict(pid=os.getpid(), started=psutil.Process().create_time(), generation="old")))
    monkeypatch.setattr(gateway_restart, "atomic_write_text", lambda *args, **kwargs: marker.unlink())
    with pytest.raises(gateway.BridgeError, match="was stopped during the restart"):
        gateway_restart.request_restart(tmp_path, 12345)


def test_restart_reports_a_serving_successor_with_an_unconfirmed_drain(tmp_path, monkeypatch):
    from dot_bridge import gateway_restart

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    marker = root / "restart-12345.json"
    record = dict(pid=os.getpid(), started=psutil.Process().create_time(), generation="old")
    marker.write_text(json.dumps(record))

    def publish_replacement(path, *args, **kwargs):
        assert path == root / "restart-old"
        marker.write_text(json.dumps(dict(record, generation="new", previous_draining=False)))

    monkeypatch.setattr(gateway_restart, "atomic_write_text", publish_replacement)
    with pytest.raises(gateway.BridgeError, match="replacement started but the old gateway did not confirm draining"):
        gateway_restart.request_restart(tmp_path, 12345)


@pytest.mark.parametrize("seconds", [-1, 86401, float("nan")])
def test_a_drain_time_out_of_range_changes_nothing(tmp_path, seconds):
    from dot_bridge.errors import ValidationError
    from dot_bridge.gateway_restart import request_restart

    with pytest.raises(ValidationError):
        request_restart(tmp_path, drain=seconds)
    assert not list(tmp_path.iterdir())


def test_processes_that_log_to_one_file_keep_every_row(tmp_path):
    log, go = tmp_path / "access.jsonl", tmp_path / "go"
    script = """
import json, sys, time
from pathlib import Path
from dot_bridge.fileio import append_shared
log, go, name = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
while not go.exists():
    time.sleep(0.001)
for number in range(1000):
    append_shared(log, (json.dumps([name, number, "x" * (number % 40)]) + chr(10)).encode())
"""
    writers = [subprocess.Popen([sys.executable, "-c", script, str(log), str(go), name]) for name in "abcd"]
    try:
        go.touch()
        # 4,000 rows took more than 60 s on a server at full load with a virus scanner. A writer that waits for
        # another one each time would need 4,000 times the pause between two tries.
        assert [writer.wait(240) for writer in writers] == [0] * 4
    finally:
        for writer in writers:
            writer.kill()
            writer.wait()
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(rows) == 4000
    for name in "abcd":
        assert [number for who, number, _ in rows if who == name] == list(range(1000))


def test_a_row_cut_by_a_full_disk_spoils_no_other_row(tmp_path, monkeypatch):
    from dot_bridge.fileio import append_shared

    log, write = tmp_path / "access.jsonl", os.write
    append_shared(log, b"[1]\n")
    with monkeypatch.context() as patch:
        patch.setattr(os, "write", lambda fd, data: write(fd, data[:3]))
        with pytest.raises(OSError, match="Short append"):
            append_shared(log, b"[22222]\n")
    for row in (b"[3]\n", b"[4]\n"):
        append_shared(log, row)
    assert log.read_bytes() == b"[1]\n[22\n[3]\n[4]\n"


def test_machines_find_the_gateway_after_a_graceful_restart(tmp_path):
    """Windows names the process that opened the socket for good, also after a handover. Workers then lost the gateway."""
    from dot_bridge.gateway_restart import request_restart
    from dot_bridge.machine_link import foreground_gateway

    port, root = free_port(), tmp_path / ".dot_bridge"
    token = tmp_path / "bearer"
    token.write_text("synthetic-bearer")
    url = f"http://127.0.0.1:{port}"
    command = [sys.executable, "-m", "dot_bridge", "--codex-home", str(tmp_path), "serve", "--port", str(port)]
    env = {**os.environ, "DOT_BRIDGE_BASE_URL": url, "DOT_BRIDGE_ASB_URL": url}
    proc = subprocess.Popen([*command, "--token-file", str(token)], env=env)

    def found():
        end = time.monotonic() + 15
        while not (row := foreground_gateway(root)):
            assert time.monotonic() < end and proc.poll() is None
            time.sleep(0.1)
        return row["pid"]

    try:
        first = found()
        # The supervisor writes its file a moment after the gateway answers.
        end = time.monotonic() + 15
        while not (root / f"restart-{port}.json").exists():
            assert time.monotonic() < end
            time.sleep(0.05)
        # A worker in the middle of a request keeps the first process, which opened the socket, for hours if necessary.
        slow = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        slow.putrequest("POST", "/mcp")
        for name, value in {"Authorization": "Bearer synthetic-bearer", "Content-Length": "100"}.items():
            slow.putheader(name, value)
        slow.endheaders(b"{")
        time.sleep(0.5)
        request_restart(tmp_path, port)
        time.sleep(1)
        assert psutil.pid_exists(first)
        assert foreground_gateway(root)["pid"] != first
        slow.close()
        for _ in range(2):  # Then without it.
            first = found()
            request_restart(tmp_path, port)
            time.sleep(1)
            assert found() != first
    finally:
        proc.terminate()
        proc.wait(timeout=15)
    # The serving process notices the end of its supervisor by itself, a moment later.
    end = time.monotonic() + 15
    while foreground_gateway(root):
        assert time.monotonic() < end
        time.sleep(0.1)


def test_a_slow_start_of_the_new_process_costs_no_request(tmp_path):
    """On a busy computer the new process needs some seconds to load. The restart then failed, each time again."""
    from dot_bridge.gateway_restart import request_restart

    port, slow = free_port(), tmp_path / "slow"
    (tmp_path / "site").mkdir()
    (tmp_path / "site/sitecustomize.py").write_text(
        f"import os, time\nif os.path.exists({str(slow)!r}):\n    time.sleep(3)\n"
    )
    url = f"http://127.0.0.1:{port}"
    path = os.pathsep.join(filter(None, [str(tmp_path / "site"), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, "DOT_BRIDGE_BASE_URL": url, "DOT_BRIDGE_ASB_URL": url, "PYTHONPATH": path}
    command = [sys.executable, "-m", "dot_bridge", "--codex-home", str(tmp_path), "serve", "--port", str(port)]
    proc = subprocess.Popen([*command, "--token", "synthetic-bearer"], env=env)
    try:
        end = time.monotonic() + 20
        while not (tmp_path / ".dot_bridge" / f"restart-{port}.json").exists():
            assert time.monotonic() < end and proc.poll() is None
            time.sleep(0.05)
        slow.touch()
        with ThreadPoolExecutor(max_workers=1) as threads:
            asked = threads.submit(request_restart, tmp_path, port)
            while not asked.done():
                assert httpx.get(url + "/healthz", trust_env=False, timeout=2).status_code == 200
                time.sleep(0.05)
            assert asked.result()["restarted"]
        assert httpx.get(url + "/healthz", trust_env=False, timeout=2).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=15)
    if os.name == "posix":
        assert not (tmp_path / ".dot_bridge" / f"restart-{port}.json").exists()


def test_default_access_log_bounds_disk_and_keeps_recent_rows(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from provider_harness import Harness
    from dot_bridge import acceptance, fileio, log_review

    monkeypatch.setattr(fileio, "ACCESS_ROTATE_BYTES", 1200, raising=False)
    path = tmp_path / "codex/.dot_bridge/gateway-access.jsonl"
    h = Harness(tmp_path, log_file=path)
    try:
        with httpx.Client(base_url=h.base, trust_env=False) as client:
            for n in range(35):
                assert client.get("/healthz", headers={"X-Request-Id": f"rotate-{n}"}).status_code == 200
        archive = path.with_name(path.name + ".previous")
        assert archive.exists()
        # The row of a request is written after its answer has left.
        end = time.monotonic() + 20
        while b'"rotate-34"' not in path.read_bytes() and time.monotonic() < end:
            time.sleep(0.01)
        assert max(path.stat().st_size, archive.stat().st_size) < 1600
        retained = [json.loads(line) for p in (archive, path) for line in p.read_bytes().splitlines()]
        ids = [int(row["req_id"].removeprefix("rotate-")) for row in retained]
        assert 0 < ids[0] < 34 and ids == list(range(ids[0], 35))
        assert acceptance.access_entries(h.home, 0) == retained
        assert sum(log_review.gateway_summary(path, None)["status"].values()) == len(retained)
        row = {"pool_revision": "v1", "pool_index": 0, "status": 200}
        archive.write_text(json.dumps(row) + "\n")
        assert gateway._recent_pool_requests(path, SimpleNamespace(revision="v1", labels=["one"])) == [
            {"member": "one", "status": 200}
        ]
    finally:
        h.stop()


def test_custom_access_log_keeps_its_rotation_policy(tmp_path, monkeypatch):
    from dot_bridge import fileio

    path = tmp_path / "custom.jsonl"
    monkeypatch.setattr(fileio, "ACCESS_ROTATE_BYTES", 1)
    for n in range(8):
        fileio.append_access(path, f"{n}\n".encode())
    assert list(map(int, fileio.access_lines(path))) == list(range(8))
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
@pytest.mark.parametrize("managed", [True, False])
def test_new_access_log_is_private_under_a_shared_umask(tmp_path, managed):
    from dot_bridge.fileio import append_access

    folder = tmp_path / ".dot_bridge"
    folder.mkdir()
    path = folder / ("gateway-access.jsonl" if managed else "requests.jsonl")
    old = os.umask(0o022)
    try:
        append_access(path, b"{}\n")
    finally:
        os.umask(old)
    assert path.read_bytes() == b"{}\n"
    assert path.stat().st_mode & 0o777 == 0o600


def test_no_restart_target_identifies_profile_lookup(tmp_path):
    from dot_bridge.gateway_restart import request_restart

    (tmp_path / ".dot_bridge").mkdir()
    with pytest.raises(gateway.BridgeError, match="this profile.*doctor --local-only"):
        request_restart(tmp_path, free_port())


def test_concurrent_short_append_cannot_swallow_a_complete_access_row(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from dot_bridge.fileio import append_access

    log = tmp_path / "access.jsonl"
    append_access(log, b"[1]\n")
    before_write, short_attempted, short_done = Event(), Event(), Event()
    write = os.write

    def delayed_write(fd, data):
        if data == b"[2]\n":
            before_write.set()
            assert short_attempted.wait(5)
            short_done.wait(0.5)
        if data.endswith(b"[333]\n"):
            return write(fd, data[:2])
        return write(fd, data)

    monkeypatch.setattr(os, "write", delayed_write)
    with ThreadPoolExecutor(1) as pool:
        whole = pool.submit(append_access, log, b"[2]\n")
        assert before_write.wait(5)
        short_attempted.set()
        try:
            with pytest.raises(OSError, match="Short append"):
                append_access(log, b"[333]\n")
        finally:
            short_done.set()
        whole.result(timeout=5)
    append_access(log, b"[4]\n")
    rows = log.read_bytes().splitlines()
    assert b"[2]" in rows and b"[4]" in rows


def test_echo_start_option_needs_a_guide_case():
    guide = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    changed = guide.replace("--echo-fixture summary`", "--echo-fixture summary --rate-limit 1`")
    with pytest.raises(AssertionError, match="--rate-limit"):
        check_documented_starts(changed)


def test_replacement_refuses_new_work_on_a_paused_account(tmp_path, served):
    from dot_bridge.gateway_share import Shares

    port, restart = served
    shares = Shares(tmp_path)
    shares.pause(tmp_path.name, None)

    def attempt():
        reply = httpx.post(
            f"http://127.0.0.1:{port}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "worker_spawn", "arguments": {"name": "sample", "prompt": "work"}},
            },
            headers={"Authorization": "Bearer test-bearer"},
            trust_env=False,
            timeout=15,
        )
        assert "gateway_share_limit" in reply.text and "resume" in reply.text

    attempt()
    assert restart()["restarted"]
    attempt()
