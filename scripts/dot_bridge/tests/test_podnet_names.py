# SPDX-License-Identifier: 0BSD
"""A name that stands for a closed address is refused, as the address is. With the real router and our own route file.

podnet before v0.4.0-beta.34 sent such a name on to the proxy (GHSA-r5cg-77x9-rx25). Run with PODNET_BIN_DIR containing
net34 from the pinned release. Loopback only: the proxy here is a stand-in."""

import contextlib
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_podnet_warp import ARGV, RUN

from dot_bridge.guest_kit import podnet

VERSION = os.environ.get("PODNET_NAMES_VERSION", "34")
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not (Path(os.environ.get("PODNET_BIN_DIR") or "/none") / f"net{VERSION}").is_file(),
    reason="needs the Linux podnet executable",
)
OWN = "203.0.113.9"  # An address of the container that no router closes by itself. Our rule closes it.
GUEST, GATEWAY, MAC = "192.168.127.2", "192.168.127.1", bytes.fromhex("5a94efe40cee")
CLOSED = (OWN, "169.254.169.254", "127.0.0.1", "10.1.2.3", "172.17.0.1", "192.168.127.1", "127.1", "2130706433")


def summed(data):
    data += b"\0" * (len(data) % 2)
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


class Guest:
    """As much of a guest as a name and the begin of a connection need: ARP, UDP, TCP."""

    def __init__(self, path):
        self.wire = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.wire.connect(str(path))
        self.port, self.router = 40000, None
        ask = struct.pack("!HHBBH", 1, 0x800, 6, 4, 1) + MAC + socket.inet_aton(GUEST)
        self.wire.send(b"\xff" * 6 + MAC + b"\x08\x06" + ask + bytes(6) + socket.inet_aton(GATEWAY))
        self.router = next(f[22:28] for f in self.frames(5) if f[12:14] == b"\x08\x06" and f[20:22] == b"\0\2")

    def frames(self, seconds):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and select.select([self.wire], [], [], left)[0]:
            yield self.wire.recv(65536)

    def send(self, protocol, target, body):
        head = struct.pack("!BBHHHBBH", 0x45, 0, 20 + len(body), 1, 0, 64, protocol, 0)
        ends = socket.inet_aton(GUEST) + socket.inet_aton(target)
        head = head[:10] + struct.pack("!H", summed(head + ends)) + ends
        self.wire.send(self.router + MAC + b"\x08\x00" + head + body)

    def packets(self, protocol, source, seconds):
        for frame in self.frames(seconds):
            if frame[12:14] == b"\x08\x00" and frame[23] == protocol and frame[26:30] == socket.inet_aton(source):
                yield frame[14 + (frame[14] & 15) * 4 :]

    def resolve(self, name):
        """The address that the guest's DNS gives this name, or None."""
        self.port += 1
        words = b"".join(bytes([len(w)]) + w.encode() for w in name.split(".")) + b"\0"
        query = struct.pack("!6H", self.port, 0x100, 1, 0, 0, 0) + words + struct.pack("!HH", 1, 1)
        self.send(17, GATEWAY, struct.pack("!4H", self.port, 53, 8 + len(query), 0) + query)
        for packet in self.packets(17, GATEWAY, 5):
            if struct.unpack("!H", packet[2:4])[0] == self.port:
                answer = packet[8:]
                found = struct.unpack("!H", answer[6:8])[0]
                return socket.inet_ntoa(answer[-4:]) if found and not answer[3] & 15 else None
        raise AssertionError("no DNS answer")

    def connect(self, target, port):
        """Begin a connection and send one byte, so that the router has a reason to go out."""
        self.port += 1
        ends = socket.inet_aton(GUEST) + socket.inet_aton(target)

        def tcp(sequence, answer, flags, data=b""):
            head = struct.pack("!HHIIBBHHH", self.port, port, sequence, answer, 0x50, flags, 65535, 0, 0) + data
            check = summed(ends + struct.pack("!BBH", 0, 6, len(head)) + head)
            self.send(6, target, head[:16] + struct.pack("!H", check) + head[18:])

        tcp(100, 0, 2)
        for packet in self.packets(6, target, 3):
            if packet[13] & 4 or struct.unpack("!H", packet[2:4])[0] != self.port:
                return
            if packet[13] & 18 == 18:
                tcp(101, struct.unpack("!I", packet[4:8])[0] + 1, 24, b"x")
                return


@pytest.fixture
def proxy():
    """Notes what each CONNECT asks for, and opens nothing."""
    asked, door = [], socket.create_server(("127.0.0.1", 0))

    def serve():
        with contextlib.suppress(OSError):
            while True:
                client = door.accept()[0]
                with client, contextlib.suppress(OSError):
                    client.settimeout(3)
                    asked.append(client.recv(4096).split(b"\r\n")[0].decode())
                    client.sendall(b"HTTP/1.1 502 no\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=serve, daemon=True).start()
    yield asked, f"http://127.0.0.1:{door.getsockname()[1]}"
    door.close()


@pytest.fixture
def guest(tmp_path_factory, proxy, monkeypatch):
    """A guest's wire on the router, with the route file that podnet.py writes for a container with an open address."""
    run = tmp_path_factory.mktemp("g") / "vm/run"
    run.mkdir(parents=True, mode=0o700)
    run.parent.chmod(0o700)
    (run.parent / podnet.ASKED).write_bytes(b"no")
    monkeypatch.setattr(podnet, "open_addresses", lambda: [OWN])
    argv = [str(run / "net.sock") if word == str(RUN / "net.sock") else word for word in ARGV]
    words = podnet.prepare(run, argv, "out", layered=True)
    binary, env = Path(os.environ["PODNET_BIN_DIR"]) / f"net{VERSION}", {"PATH": "/usr/bin:/bin", "HOME": str(run)}
    with (run / "log").open("wb") as log:
        router = subprocess.Popen(
            [binary, *words], env={**env, "HTTPS_PROXY": proxy[1], "https_proxy": proxy[1]}, stderr=log, stdout=log
        )
    try:
        for _ in range(200):
            if (run / podnet.READY).exists() and (run / "net.sock").exists():
                break
            assert router.poll() is None, (run / "log").read_text()
            time.sleep(0.05)
        yield Guest(run / "net.sock")
    finally:
        router.kill()
        router.wait()


def went_out(guest, asked, name, port=8022):
    """What the proxy was asked for when the guest connects to this name."""
    before = len(asked)
    if address := guest.resolve(name):
        guest.connect(address, port)
        end = time.monotonic() + 1.5
        while time.monotonic() < end and len(asked) == before:
            time.sleep(0.02)
    return asked[before:]


def test_a_usual_name_goes_the_way_of_the_guest(guest, proxy):
    assert went_out(guest, proxy[0], "example.org") == ["CONNECT example.org:8022 HTTP/1.1"]


@pytest.mark.parametrize("name", CLOSED)
def test_a_name_that_stands_for_a_closed_address_is_refused(guest, proxy, name):
    assert went_out(guest, proxy[0], name) == []
    assert went_out(guest, proxy[0], "example.org")  # The router still serves.


def test_a_closed_address_is_refused(guest, proxy):
    for address in (OWN, "169.254.169.254", "10.1.2.3"):
        guest.connect(address, 8022)
    time.sleep(1)
    assert proxy[0] == []
