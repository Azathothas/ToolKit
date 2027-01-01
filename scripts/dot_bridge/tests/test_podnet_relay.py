# SPDX-License-Identifier: 0BSD
"""Run with PODNET_BIN_DIR containing net30, net31, net32 and net34 from the pinned releases. Loopback only."""

import contextlib
import http.server
import json
import os
import secrets
import select
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from websockets.frames import Frame, Opcode
from websockets.utils import accept_key

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not os.environ.get("PODNET_BIN_DIR") or not shutil.which("openssl"),
    reason="needs the Linux podnet executables and openssl",
)


class Relay(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/v1/pair"
        body = json.dumps(
            dict(
                name="p-" + "a" * 32,
                node_token="b" * 48,
                connect_token="c" * 48,
                stop_token="d" * 48,
                expires=int(time.time() * 1000) + 259200000,
            )
        ).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def send(self, data):
        text = isinstance(data, dict)
        with self.lock:
            self.wfile.write(
                Frame(Opcode.TEXT if text else Opcode.BINARY, json.dumps(data).encode() if text else data).serialize(
                    mask=False
                )
            )

    def frames(self):
        def read(n):
            data = self.rfile.read(n)
            if len(data) != n:
                raise EOFError
            yield from ()
            return data

        try:
            while True:
                parser = Frame.parse(read, mask=True, max_size=1 << 22)
                try:
                    next(parser)
                except StopIteration as end:
                    frame = end.value
                if frame.opcode == Opcode.CLOSE:
                    break
                yield frame
        except (EOFError, OSError):
            pass

    def do_GET(self):
        # Either child may close while the other still has a frame in flight.
        with contextlib.suppress(ConnectionError, ssl.SSLError):
            self.forward()

    def forward(self):
        if self.path == "/relays.json":
            self.send_error(404)  # No other relays to discover.
            return
        node = self.path.startswith("/v1/node/")
        assert self.headers["X-Relay-Token"] == ("b" if node else "c") * 48
        self.lock = threading.Lock()
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.close_connection = True
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(self.headers["Sec-WebSocket-Key"]))
        self.end_headers()
        hub = self.server
        if node:
            hub.node = self
            self.send(dict(type="hello"))
            for frame in self.frames():
                if frame.opcode == Opcode.BINARY:
                    if peer := hub.peers.get(frame.data[:32]):
                        peer.send(frame.data[32:])
                elif frame.opcode == Opcode.TEXT:
                    doc = json.loads(frame.data)
                    if doc["type"] == "ready":
                        hub.peers[doc["id"].encode()].send(doc)
                    if doc["type"] in ("close", "reject") and (peer := hub.peers.pop(doc["id"].encode(), None)):
                        with contextlib.suppress(OSError):  # The operator can close first.
                            peer.connection.shutdown(socket.SHUT_RDWR)
            return
        ident = secrets.token_hex(16)
        hub.peers[ident.encode()] = self
        hub.node.send(dict(type="open", id=ident))
        for frame in self.frames():
            if frame.opcode == Opcode.BINARY:
                hub.node.send(ident.encode() + frame.data)
        if hub.peers.pop(ident.encode(), None):
            with contextlib.suppress(OSError):  # The node can close first.
                hub.node.send(dict(type="close", id=ident))


@pytest.fixture
def relay(tmp_path):
    cert, key = tmp_path / "ca", tmp_path / "key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            key,
            "-out",
            cert,
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-addext",
            "basicConstraints=CA:FALSE",
        ],
        capture_output=True,
        check=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Relay) as hub:
        hub.peers = {}
        hub.socket = ctx.wrap_socket(hub.socket, server_side=True)
        threading.Thread(target=hub.serve_forever, kwargs=dict(poll_interval=0.05), daemon=True).start()

        def command(version, *args):
            return [
                str(Path(os.environ["PODNET_BIN_DIR"]) / f"net{version}"),
                "relay",
                *args,
                "--no-proxy",
                "--ca-file",
                str(cert),
                "-q",
            ]

        try:
            yield (
                command,
                dict(
                    HOME=str(tmp_path),
                    PODNET_RELAY=f"https://127.0.0.1:{hub.server_port}",
                    PODNET_STATE_DIR=str(tmp_path / "state"),
                ),
            )
        finally:
            hub.shutdown()


@pytest.mark.parametrize("node", [30, 31, 32, 34])
@pytest.mark.parametrize("operator", [30, 31, 32, 34])
def test_versions(relay, tmp_path, node, operator, monkeypatch):
    command, env = relay
    options = []
    if node >= 32:
        options = ["--no-derp"] if operator < 32 else ["--derp-server", "127.0.0.1:1"]
    pair = json.loads(subprocess.check_output(command(node, "pair", "--json", *options), env=env, timeout=10))
    token = tmp_path / "token"
    token.write_bytes(pair["connect_token"].encode())
    token.chmod(0o600)
    with socket.socket() as target:
        target.bind(("127.0.0.1", 0))
        target.listen()
        target.settimeout(60)
        with subprocess.Popen(
            command(node, "node", pair["name"], "--to", f"127.0.0.1:{target.getsockname()[1]}", "--resume", "--json"),
            env=env,
            stdout=subprocess.PIPE,
        ) as server:
            try:
                assert select.select([server.stdout], [], [], 6)[0] and server.stdout.readline()
                from dot_bridge import group_door

                program = Path(command(operator)[0])
                monkeypatch.setattr(group_door, "PODNET", program)
                argv = group_door.way_in(pair, token)
                argv.extend(["--no-proxy", "--ca-file", str(tmp_path / "ca")])
                with subprocess.Popen(
                    argv,
                    env={**env, "PODNET_STATE_DIR": str(tmp_path / "operator")},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                ) as client:
                    try:
                        client.stdin.write(b"hello")
                        client.stdin.flush()
                        with target.accept()[0] as peer:
                            peer.settimeout(60)
                            assert peer.recv(5, socket.MSG_WAITALL) == b"hello"
                            peer.sendall(b"reply")
                            assert select.select([client.stdout], [], [], 60)[0] and client.stdout.read(5) == b"reply"
                    finally:
                        client.kill()
            finally:
                server.kill()


@pytest.mark.parametrize("version", [30, 32, 34])
def test_login_reaches_the_ssh_banner_in_two_relay_round_trips(relay, tmp_path, monkeypatch, version):
    """Count changes of direction through the relay up to the first SSH byte, independent of latency."""
    command, env = relay
    turns, opens = [], []
    send = Relay.send

    def record(self, data):
        if isinstance(data, dict) and data["type"] == "open":
            opens.append(1)
        if opens:
            to = "node" if self.path.startswith("/v1/node/") else "client"
            if not turns or turns[-1] != to:
                turns.append(to)
        send(self, data)

    monkeypatch.setattr(Relay, "send", record)
    options = ["--no-derp"] if version >= 32 else []
    pair = json.loads(subprocess.check_output(command(version, "pair", "--json", *options), env=env, timeout=10))
    tokens = tmp_path / "tokens"
    tokens.mkdir()
    token = tokens / ("peer.login" if version >= 32 else "peer")
    token.write_bytes(pair["connect_token"].encode())
    token.chmod(0o600)
    route = {"name": pair["name"]}
    if version >= 32:
        # A successful first dial must not even open the fallback file.
        route = {"name": "p-fallback", "login": route}
    (tmp_path / "pairs").write_text(json.dumps({"peer": {**route, "expires": pair["expires"] // 1000}}))
    child_code = """
import sys
from pathlib import Path
from dot_bridge import group_door as door
door.TOP,door.PODNET = map(Path,sys.argv[1:3])
way = door.way_in
door.way_in = lambda *a: way(*a) + sys.argv[3:]
sys.exit(door.dial("peer","login"))
"""
    with socket.socket() as target:
        target.bind(("127.0.0.1", 0))
        target.listen()
        target.settimeout(6)
        argv = command(
            version, "node", pair["name"], "--to", f"127.0.0.1:{target.getsockname()[1]}", "--resume", "--json"
        )
        with subprocess.Popen(argv, env=env, stdout=subprocess.PIPE) as node:
            try:
                assert select.select([node.stdout], [], [], 6)[0] and node.stdout.readline()
                client = [
                    sys.executable,
                    "-IB",
                    "-c",
                    child_code,
                    str(tmp_path),
                    argv[0],
                    "--no-proxy",
                    "--ca-file",
                    str(tmp_path / "ca"),
                ]
                with subprocess.Popen(client, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as dial:
                    try:
                        # SSH sends its identification immediately. Withholding it would serialize
                        # the two greetings and delay key exchange by another network turn.
                        banner = b"SSH-2.0-client\r\n"
                        dial.stdin.write(banner)
                        dial.stdin.flush()
                        with target.accept()[0] as peer:
                            peer.settimeout(60)
                            assert peer.recv(len(banner), socket.MSG_WAITALL) == banner
                            # Count through the first SSH byte sent by the client.
                            assert turns[0] == "node" and len(turns) <= 5, turns  # A later podnet can need fewer.
                            peer.sendall(b"SSH-2.0-test\r\n")
                            assert (
                                select.select([dial.stdout], [], [], 60)[0]
                                and dial.stdout.readline() == b"SSH-2.0-test\r\n"
                            )
                            assert len(opens) == 1
                        dial.stdin.close()
                        dial.wait(timeout=6)
                    finally:
                        dial.terminate()
            finally:
                node.kill()
