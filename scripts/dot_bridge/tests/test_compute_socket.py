"""The WebSocket below `compute proxy`: who is silent, who only stands still, and where the lease token goes."""

import hashlib
import io
import os
import threading
import time
from types import SimpleNamespace

import pytest
from portal_peer import Peer, frame, read_frame
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_keys as keys
from dot_bridge import compute_session as session
from dot_bridge import compute_transport as transport

ORIGIN = "https://lease.chatgpt.site"
SPEED = 20  # The clocks of the connection run this much faster here.


@pytest.fixture
def peer():
    opened = []

    def make(*args, **kwargs):
        opened.append(Peer(*args, **kwargs))
        return opened[-1]

    yield make
    for one in opened:
        one.close()


@pytest.fixture
def quick(monkeypatch):
    """Dial the stand-in with the real client, whose clocks run faster."""
    try:
        from dot_bridge import compute_socket
    except ImportError:
        dial = transport.connect
    else:
        dial = compute_socket.PortalSocket
        for name, seconds in (("PING_S", 20), ("SILENCE_S", 60), ("LOOK_S", 1)):
            monkeypatch.setattr(compute_socket, name, seconds / SPEED)
    monkeypatch.setattr(transport, "session_cookie", lambda *a, **k: "cookie")

    def opened(port):
        def connector(uri, **options):
            for name in ("ping_interval", "ping_timeout"):
                if options.get(name):
                    options[name] /= SPEED
            return dial(f"ws://127.0.0.1:{port}/ws", **options)

        return transport.portal_socket(None, ORIGIN, "a" * 64, connector=connector)

    return opened


class Pipe:
    """The stdin of the proxy: gives `chunks`, then stays open until the test ends it."""

    def __init__(self, *chunks):
        self.chunks, self.end = list(chunks), threading.Event()

    def read(self, size):
        if self.chunks:
            return self.chunks.pop(0)
        self.end.wait(30)
        return b""


def pumped(ws, source, sink, wait):
    """(ended within `wait` seconds, result of pump)."""
    result = []
    thread = threading.Thread(target=lambda: result.append(transport.pump(ws, source, sink)), daemon=True)
    thread.start()
    thread.join(wait)
    return not thread.is_alive(), result


def test_a_silent_peer_is_noticed_while_a_send_is_blocked(peer, quick):
    """The peer answers the upgrade and then neither reads nor sends: a dead network behind a full buffer."""
    dead = peer(lambda peer, sock: peer.stop.wait(30))
    ws = quick(dead.port)
    ended, result = pumped(ws, Pipe(*[bytes(1 << 20)] * 40), io.BytesIO(), 3 * 60 / SPEED)
    assert ended, "a blocked send switched the keepalive off"
    assert "silent" in result[0]


@pytest.mark.parametrize("size", [100, 1 << 20], ids=["a few bytes wait", "the send is blocked"])
def test_a_machine_that_stands_still_keeps_its_session(peer, quick, size):
    """The relay pings while its target takes no byte. That is a slow disk and no dead network."""
    stall, chunk, got = 2 * 60 / SPEED, os.urandom(size), hashlib.sha256()

    def session(peer, sock):
        until = time.monotonic() + stall
        while time.monotonic() < until:
            sock.sendall(frame(9, b"alive"))
            time.sleep(0.3)
        left = 40 * size
        while left:
            opcode, payload = read_frame(sock)
            if opcode in (0, 2):
                got.update(payload)
                left -= len(payload)
        sock.sendall(frame(2, b"done") + frame(8, b""))

    sink = io.BytesIO()
    ended, result = pumped(quick(peer(session).port), Pipe(*[chunk] * 40), sink, stall + 25)
    assert ended and sink.getvalue() == b"done" and result == [None]
    assert got.hexdigest() == hashlib.sha256(chunk * 40).hexdigest()


def test_our_own_blocked_output_is_not_the_silence_of_the_peer(peer, quick):
    release = threading.Event()

    class Slow(io.BytesIO):
        def write(self, data):
            release.wait(30)
            return super().write(data)

    def session(peer, sock):
        sock.sendall(frame(2, b"one"))
        release.wait(30)
        sock.sendall(frame(2, b"two") + frame(8, b""))

    sink = Slow()
    threading.Timer(2 * 60 / SPEED, release.set).start()
    assert pumped(quick(peer(session).port), Pipe(), sink, 30)[0]
    assert sink.getvalue() == b"onetwo"


@pytest.mark.parametrize("answers", [True, False], ids=["the peer closes too", "the peer is gone"])
def test_the_end_of_the_ssh_client_ends_the_proxy(peer, quick, answers):
    def session(peer, sock):
        while read_frame(sock)[0] != 8:
            pass
        if answers:
            sock.sendall(frame(8, b"\x03\xe8"))
        else:
            peer.stop.wait(30)

    for _ in range(5 if answers else 1):
        stdin = Pipe(b"last words")
        stdin.end.set()
        ended, result = pumped(quick(peer(session).port), stdin, io.BytesIO(), 10)
        assert ended and result == [None]


def test_a_redirect_never_receives_the_lease_token(peer, quick):
    other = peer(lambda peer, sock: None)
    moved = f"HTTP/1.1 302 Found\r\nLocation: ws://localhost:{other.port}/ws\r\nContent-Length: 0\r\n\r\n".encode()
    first = peer(None, answer=lambda peer, headers: moved)
    with pytest.raises(Exception) as refused:
        quick(first.port)
    assert getattr(refused.value, "response", SimpleNamespace(status_code=None)).status_code == 302
    assert first.upgrades[0]["x-dot-lease-token"] == "a" * 64 and other.upgrades == []


def test_compute_ssh_waits_for_a_guest_that_stands_still(tmp_path):
    host = keys.identity(tmp_path, HANDLE[:-1] + "c")
    keys.identity(tmp_path, HANDLE)
    keys.pin(tmp_path, HANDLE, HANDLE, host)
    row = {"compute": {"ssh": {"host_key": host}}}
    argv, _ = session.ssh_invocation(SimpleNamespace(home=tmp_path), HANDLE, row, "portal", ["true"])
    options = dict(argv[i + 1].split("=", 1) for i, word in enumerate(argv) if word == "-o")
    allowed = int(options["ServerAliveInterval"]) * int(options.get("ServerAliveCountMax", 3))
    assert allowed >= 600, "a guest whose disk is busy is given up"
