"""The WebSocket below `compute proxy`: who is silent, who only stands still, and where the lease token goes."""

import hashlib
import io
import os
import socket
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
        for name, seconds in (("PING_S", 20), ("SILENCE_S", 60), ("STALL_S", 300), ("LOOK_S", 1), ("SLEPT_S", 20)):
            monkeypatch.setattr(compute_socket, name, seconds / SPEED, raising=False)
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


@pytest.mark.parametrize("pings, limit", [(True, 60), (False, 300)], ids=["podportal", "dbrelay"])
def test_a_silent_peer_is_noticed_while_a_send_is_blocked(peer, quick, pings, limit):
    """The peer neither reads nor sends any more: a dead network behind a full buffer. A relay that never pings can
    also stand behind a machine that takes no data, so it gets more time, but not for ever."""

    def session(peer, sock):
        if pings:
            sock.sendall(frame(9, b"alive"))
        peer.stop.wait(40)

    begun = time.monotonic()
    ended, result = pumped(quick(peer(session).port), Pipe(*[bytes(1 << 20)] * 40), io.BytesIO(), 2 * limit / SPEED)
    assert ended, "a blocked send switched the keepalive off"
    assert "silent" in result[0] and time.monotonic() - begun >= limit / SPEED


def test_a_busy_pc_still_notices_a_silent_peer(peer, quick):
    """Its event loop stands still for a moment again and again. Each time that was taken for a sleep of the PC, and the
    silent peer got the whole time again."""

    def session(peer, sock):
        sock.sendall(frame(9, b"alive"))
        peer.stop.wait(40)

    ws = quick(peer(session).port)

    def stall():
        time.sleep(0.3)
        ws.loop.call_later(0.7, stall)

    ws.loop.call_soon_threadsafe(stall)
    ended, result = pumped(ws, Pipe(*[bytes(1 << 20)] * 40), io.BytesIO(), 4 * 60 / SPEED)
    assert ended and "silent" in result[0]


@pytest.mark.parametrize("size", [20, 1 << 20], ids=["small", "large"])
def test_an_upload_to_a_machine_that_stands_still_is_not_cut_by_a_relay_that_never_pings(peer, quick, size):
    """dbrelay copies in order: it answers our pings only after the data before them went to its machine. Here that
    takes 100 s, and the network takes all of the data at once (small) or not (large)."""
    chunks, got = [os.urandom(size)] * (40 if size > 20 else 16384), hashlib.sha256()

    def session(peer, sock):
        sock.sendall(frame(2, b"SSH-2.0-x"))
        # Forward pings normally until the first upload frame is queued, then stop reading.
        while sock.recv(1, socket.MSG_PEEK) == b"\x89":
            _, payload = read_frame(sock)
            sock.sendall(frame(10, payload))
        peer.stop.wait(100 / SPEED)
        left = sum(map(len, chunks))
        while left:
            opcode, payload = read_frame(sock)
            if opcode in (0, 2):
                got.update(payload)
                left -= len(payload)
            if opcode == 9:
                sock.sendall(frame(10, payload))
        sock.sendall(frame(2, b"done"))
        while not sink.getvalue().endswith(b"done") and not peer.stop.wait(0.05):
            pass
        pipe.end.set()  # ssh ends after the last byte of the machine, never before it.
        sock.sendall(frame(8, b""))

    sink, pipe = io.BytesIO(), Pipe(b"".join(chunks)) if size == 20 else Pipe(*chunks)
    ended, result = pumped(quick(peer(session).port), pipe, sink, 40)
    assert ended and result == [None] and sink.getvalue() == b"SSH-2.0-xdone"
    assert got.hexdigest() == hashlib.sha256(b"".join(chunks)).hexdigest()


@pytest.mark.parametrize("crossing", ["a greeting", "an answer to an older ping"])
def test_what_crosses_an_upload_on_its_way_does_not_shorten_its_patience(peer, quick, crossing):
    """Seen in a run of this file: the greeting came just after the upload, and the upload was cut after 60 s."""
    size, held = 2 * 327_680, []

    def session(peer, sock):
        while sock.recv(1, socket.MSG_PEEK) == b"\x89":
            held.append(read_frame(sock)[1])
        time.sleep(0.2)  # The upload is under way, and nobody has answered it.
        sock.sendall(frame(2, b"SSH-2.0-x") if crossing == "a greeting" else frame(10, held[-1]))
        peer.stop.wait(100 / SPEED)
        left = size
        while left > 0:
            opcode, payload = read_frame(sock)
            left -= len(payload) if opcode in (0, 2) else 0
        pipe.end.set()
        sock.sendall(frame(8, b""))

    class Late(Pipe):
        """The upload begins after the first pings."""

        def read(self, count):
            while not self.end.is_set() and self.chunks and not self.waited:
                self.waited = not time.sleep(1.5 * 20 / SPEED)
            return super().read(count)

    pipe = Late(os.urandom(size))
    pipe.waited = False
    ended, result = pumped(quick(peer(session).port), pipe, io.BytesIO(), 40)
    assert ended and result == [None]


@pytest.mark.parametrize("typed, limit", [(b"", 60), (b"ls\n", 90)], ids=["nothing sent", "a few bytes sent"])
def test_a_dead_network_without_an_upload_is_noticed_as_before(peer, quick, typed, limit):
    ws = quick(peer(lambda peer, sock: peer.stop.wait(40)).port)
    begun = time.monotonic()
    ended, result = pumped(ws, Pipe(*[typed] if typed else []), io.BytesIO(), 3 * limit / SPEED)
    assert ended and f"silent for {limit / SPEED:.0f} s" in result[0]
    assert time.monotonic() - begun < 2 * limit / SPEED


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
                sock.sendall(frame(9, b"alive"))  # Reading 40 MB takes a while on a busy PC.
        sock.sendall(frame(2, b"done"))
        while not sink.getvalue().endswith(b"done") and not peer.stop.wait(0.05):
            pass
        pipe.end.set()  # ssh ends after the last byte of the machine, never before it.
        sock.sendall(frame(8, b""))
        while read_frame(sock)[0] != 8:  # The answers to our pings. Closing before them would cut off the end.
            pass

    sink, pipe = io.BytesIO(), Pipe(*[chunk] * 40)
    ended, result = pumped(quick(peer(session).port), pipe, sink, stall + 25)
    assert ended and sink.getvalue() == b"done" and result == [None]
    assert got.hexdigest() == hashlib.sha256(chunk * 40).hexdigest()


def test_our_own_blocked_output_is_not_the_silence_of_the_peer(peer, quick):
    writing, sent = threading.Event(), threading.Event()

    class Slow(io.BytesIO):
        def write(self, data):
            writing.set()
            assert sent.wait(20)
            return super().write(data)

    def session(peer, sock):
        sock.sendall(frame(2, b"one"))
        assert writing.wait(10)
        # Leave the peer silent for longer than its budget while stdout is blocked.
        # Pings are sent by the real watchdog's connection, even without a pong.
        for _ in range(5):
            assert read_frame(sock)[0] == 9
        sock.sendall(frame(2, b"two") + frame(8, b""))
        sent.set()
        while read_frame(sock)[0] != 8:
            pass

    sink = Slow()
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


@pytest.mark.parametrize("ends", ["never", "a moment later"])
def test_a_normal_close_before_ssh_has_ended_is_a_lost_connection(peer, quick, ends):
    """The relay says 1000 also to a client that it takes for dead, for example after this PC slept."""

    def session(peer, sock):
        read_frame(sock)
        sock.sendall(frame(8, b"\x03\xe8"))
        peer.stop.wait(30)

    stdin = Pipe(b"typed")
    if ends != "never":
        threading.Timer(0.3, stdin.end.set).start()  # A login that the server refused: ssh ends right after it.
    ended, result = pumped(quick(peer(session).port), stdin, io.BytesIO(), 10)
    stdin.end.set()
    assert ended and result == ["the lease ended the connection before ssh did" if ends == "never" else None]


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


def test_proxy_exits_cleanly_after_receiver_closes_its_pipe():
    import subprocess
    import sys

    program = """
import io, os, sys
from unittest.mock import Mock
from dot_bridge.compute_socket import pump
reader, writer = os.pipe()
os.close(reader)
os.dup2(writer, sys.stdout.fileno())
os.close(writer)
pump(Mock(recv=lambda: b"ssh"), io.BytesIO(), sys.stdout.buffer, 1024)
"""
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, timeout=15)
    assert (done.returncode, done.stderr) == (0, b"")
