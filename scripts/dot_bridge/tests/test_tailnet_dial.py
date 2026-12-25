"""The dial program of a leased machine: the direct road first, else the machine's own Tailscale (#191)."""

import os
import re
import socket
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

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

    def run():
        with suppress(OSError):
            while True:
                threading.Thread(target=serve, args=(door.accept()[0],), daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    yield seen
    door.close()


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


def test_in_a_guest_the_router_is_the_road(tmp_path):
    """There a plain connection is enough, and it fails at once when the router has no road."""
    program = PROGRAM.replace('NODE = ("proxy", 8088)', "NODE = None")
    space = {"__name__": "dial"}
    exec(compile(program, "dbr-dial", "exec"), space)
    door = socket.create_server(("127.0.0.1", 0))
    space["road"]("127.0.0.1", door.getsockname()[1]).close()
    port = door.getsockname()[1]
    door.close()
    with pytest.raises(OSError):
        space["road"]("127.0.0.1", port)
