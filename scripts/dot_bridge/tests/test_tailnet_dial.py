"""The dial program of a leased machine: the direct road first, else the machine's own Tailscale (#191)."""

import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import dot_bridge

PROGRAM = Path(dot_bridge.__file__).with_name("tailnet_dial.py").read_text(encoding="utf8")
posix = pytest.mark.skipif(os.name == "nt", reason="the program runs on Linux machines")
FINE = b"HTTP/1.1 200 OK\r\n\r\n"
SILENT = b"HTTP/1.1 503 Service Unavailable\r\n\r\nupstream connect error. reset reason: connection timeout"


@pytest.fixture
def node():
    """The service's node. It answers `reply` and, if that is 200, speaks first and echoes, as an SSH server would."""
    door = socket.create_server(("127.0.0.1", 0))
    seen = SimpleNamespace(reply=FINE, asked=[], address=door.getsockname())

    def serve(one):
        with suppress(OSError), one:
            seen.asked.append(re.match(rb"CONNECT (\S+) HTTP/1.1\r\n", one.recv(4096))[1].decode())
            one.sendall(seen.reply + (b"road\n" if seen.reply == FINE else b""))
            while seen.reply == FINE and (data := one.recv(65536)):
                one.sendall(data)

    stopped = threading.Event()

    def run():
        with suppress(OSError):
            while True:
                one, _ = door.accept()
                if stopped.is_set():
                    one.close()
                    return
                threading.Thread(target=serve, args=(one,), daemon=True).start()

    listener = threading.Thread(target=run, daemon=True)
    listener.start()
    try:
        yield seen
    finally:
        stopped.set()
        # Wake accept and join before releasing the descriptor to the next fixture.
        with socket.create_connection(seen.address, timeout=30):
            pass
        listener.join(30)
        door.close()
        assert not listener.is_alive()


@pytest.fixture
def machine(tmp_path, node):
    program = tmp_path / "dbr-dial"
    program.write_text(PROGRAM.replace('NODE = ("proxy", 8088)', f"NODE = {node.address!r}"))

    def run(*argv, data=b"", own=False):
        if own:  # As `tailscale nc HOST PORT`.
            path = tmp_path / ".dtn/bin/tailscale"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('#!/bin/sh\necho "own $*"\nexec /bin/cat\n')
            path.chmod(0o755)
        # Never the PATH of this host: a real `tailscale` there would be started, with a real tailnet behind it.
        env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PATH": str(tmp_path / "nothing")}
        argv = [sys.executable, "-IB", str(program), *argv]
        done = subprocess.run(argv, env=env, input=data, capture_output=True, timeout=30)
        return done.returncode, done.stdout, done.stderr.decode()

    return run


@pytest.mark.parametrize("host", ["100.64.0.9", "100.127.255.254", "box.tail1234.ts.net"])
def test_a_connection_takes_the_road(machine, node, host):
    payload = os.urandom(300_000)
    assert machine(host, "22", data=payload) == (0, b"road\n" + payload, "")
    assert node.asked == [f"{host}:22"]


@posix
def test_each_connection_falls_back_to_the_machines_own_tailscale(machine, node):
    node.reply = SILENT
    assert machine("100.64.0.9", "22", data=b"hello", own=True) == (0, b"own nc 100.64.0.9 22\nhello", "")
    node.reply = FINE
    assert machine("100.64.0.9", "22", own=True)[1] == b"road\n"


def test_without_any_way_it_says_why(machine, node):
    node.reply = SILENT
    code, out, err = machine("100.64.0.9", "22")
    assert (
        code == 1
        and out == b""
        and "503" in err
        and "connection timeout" in err
        and "no Tailscale in this lease" in err
    )


@pytest.mark.parametrize(
    "host", ["100.63.0.1", "100.128.0.1", "10.0.0.1", "example.org", "ts.net.example.org", "fd7a::1"]
)
def test_it_never_reaches_further_than_the_tailnet(machine, node, host):
    code, _, err = machine(host, "22")
    assert code == 1 and "not in the tailnet" in err and not node.asked


CLIENT = """
import os,re,socket,sys
port=int(os.environ["ALL_PROXY"].rpartition(":")[2])
assert os.environ["https_proxy"]==os.environ["http_proxy"]==os.environ["ALL_PROXY"]
s=socket.create_connection(("127.0.0.1",port),10); s.sendall(b"\\5\\1\\0"); s.recv(2)
h=sys.argv[1].encode()
a=b"\\1"+socket.inet_aton(sys.argv[1]) if h[:1].isdigit() else b"\\3"+bytes([len(h)])+h
s.sendall(b"\\5\\1\\0"+a+(443).to_bytes(2,"big")); print(s.recv(10)[1])
s.sendall(b"hi"); s.shutdown(1); data=b""
while more:=s.recv(100): data+=more
print(data)
"""


@pytest.mark.parametrize(
    ("host", "reply", "own", "want"),
    [
        ("100.64.0.9", FINE, False, "0 b'road\\nhi'"),
        ("box.tail1234.ts.net", FINE, False, "0 b'road\\nhi'"),
        pytest.param("100.64.0.9", SILENT, True, "0 b'own nc 100.64.0.9 443\\nhi'", marks=posix),
        ("100.64.0.9", SILENT, False, "2"),
        ("example.org", FINE, False, "2"),
    ],
)
def test_run_gives_one_command_a_proxy_for_the_tailnet(machine, node, host, reply, own, want):
    node.reply = reply
    code, out, err = machine("run", sys.executable, "-c", CLIENT, host, own=own)
    assert " ".join(out.decode().splitlines()).startswith(want), err
    assert (node.asked == [f"{host}:443"]) is (host != "example.org")
    assert machine("run", sys.executable, "-c", "raise SystemExit(7)")[0] == 7


@pytest.fixture
def dial(monkeypatch):
    """The program as a module. `dial.guest` is its form in a guest."""
    space = SimpleNamespace()
    for name, node in (("plain", 'NODE = ("proxy", 8088)'), ("guest", "NODE = None")):
        module = {"__name__": "dial"}
        exec(compile(PROGRAM.replace('NODE = ("proxy", 8088)', node), "dbr-dial", "exec"), module)
        module["own"] = lambda: None
        setattr(space, name, module)
    return space


def door_of(answer):
    """A server that calls `answer` with each connection."""
    door = socket.create_server(("127.0.0.1", 0))

    def run():
        with suppress(OSError):
            while True:
                threading.Thread(target=answer, args=(door.accept()[0],), daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    return door


def test_in_a_guest_the_router_is_the_road(dial):
    """There a plain connection is enough, and it fails at once when the router has no road."""
    door = door_of(lambda one: one.recv(1))
    port = door.getsockname()[1]
    sock = dial.guest["road"]("127.0.0.1", port)
    assert sock.gettimeout() is None  # The limit for the opening ended a quiet shell after 10 s.
    door.close()
    with pytest.raises(OSError):
        dial.guest["road"]("127.0.0.1", 1)


def test_a_quiet_connection_over_the_node_stays(dial):
    door = door_of(lambda one: (one.recv(4096), one.sendall(FINE), one.recv(1)))
    dial.plain["NODE"] = door.getsockname()
    assert dial.plain["road"]("100.64.0.9", 22).gettimeout() is None


@pytest.mark.parametrize("way", ["silent", "slow"])
def test_a_dead_way_costs_three_seconds_and_no_more(dial, way):
    """A client with ConnectTimeout=10 must still get its turn over the machine's own Tailscale."""

    elapsed = 0
    waits = []
    with socket.create_server(("127.0.0.1", 0)) as door:
        dial.plain["NODE"] = door.getsockname()
        dial.plain["own"] = lambda: "tailscale"
        dial.plain["time"] = SimpleNamespace(monotonic=lambda: elapsed)
        network = dial.plain["socket"] = Mock(wraps=socket)
        network.AF_INET, network.SOCK_STREAM = socket.AF_INET, socket.SOCK_STREAM
        with socket.create_connection(door.getsockname(), timeout=30) as client, door.accept()[0] as peer:
            stream = network.create_connection.return_value = Mock(wraps=client)
            if way == "slow":
                peer.sendall(b"xx")

            def read(size):
                nonlocal elapsed
                waits.append(client.gettimeout())
                data = client.recv(size)
                elapsed += 1  # One second of the opening budget passed for each received byte.
                return data

            stream.recv.side_effect = read
            assert dial.plain["LIMIT_S"] == 3
            with pytest.raises(TimeoutError):
                dial.plain["road"]("100.64.0.9", 22)
            assert network.create_connection.call_args.kwargs["timeout"] == 3
            assert waits == ([3, 2, 1] if way == "slow" else [3])


def test_a_guest_turns_an_address_into_the_name_that_its_router_knows(dial, monkeypatch):
    told = {"Node": {"Name": "box.tail1234.ts.net."}}
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: SimpleNamespace(stdout=json.dumps(told)))
    named = dial.guest["named"]
    assert named("100.64.0.9") == "100.64.0.9"  # Without an own Tailscale nobody knows it.
    dial.guest["own"] = lambda: "tailscale"
    assert named("100.64.0.9") == "box.tail1234.ts.net" and named("box.ts.net") == "box.ts.net"
    for node in ({"Name": "evil.example.org."}, None, [], {"Name": 5}):
        told["Node"] = node
        assert named("100.64.0.9") == "100.64.0.9"


def pair():
    door = socket.create_server(("127.0.0.1", 0))
    one = socket.create_connection(door.getsockname())
    other = door.accept()[0]
    door.close()
    return one, other


@pytest.fixture
def spliced(dial):
    """(the command's end, the server's end) of a connection that `splice` carries."""
    command, inner = pair()
    outer, server = pair()

    def run():
        dial.plain["splice"](inner, outer)
        inner.close()
        outer.close()

    threading.Thread(target=run, daemon=True).start()
    for sock in (command, server):
        sock.settimeout(20)
    return command, server


def test_a_server_that_answers_while_it_reads_does_not_stop_the_command(spliced):
    command, server = spliced
    size, got = 30_000_000, []

    def drain():
        with suppress(OSError):
            while data := command.recv(1 << 16):
                got.append(len(data))

    def flood():
        with suppress(OSError):
            server.sendall(bytes(size))  # Before it reads anything.
            while server.recv(1 << 16):
                pass
            server.shutdown(socket.SHUT_WR)

    late = threading.Thread(target=flood, daemon=True)
    late.start()
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    command.sendall(bytes(size))
    command.shutdown(socket.SHUT_WR)
    late.join(20)
    reader.join(20)
    assert sum(got) == size


@pytest.mark.parametrize("who", ["server", "command"])
def test_a_reset_reaches_the_other_side(spliced, who):
    command, server = spliced
    server.sendall(b"x")
    assert command.recv(1) == b"x"
    gone, left = (server, command) if who == "server" else (command, server)
    gone.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
    gone.close()
    left.settimeout(5)
    try:
        assert left.recv(1) == b""
    except TimeoutError:
        pytest.fail("It waits for ever.")
    except ConnectionError:
        pass
