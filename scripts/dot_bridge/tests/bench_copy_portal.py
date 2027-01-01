# SPDX-License-Identifier: 0BSD
"""Exercise the local-to-lease transport with a shared, shaped TCP forwarding proxy.

Run with the development Python from scripts/dot_bridge. The stdio forward
below stands in for ssh -W. Both helpers run their ordinary protocol.
"""

import argparse
import contextlib
import hashlib
import json
import os
import queue
import socket
import struct
import sys
import tempfile
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from dot_bridge import copy_files


def pump(reader, write, eof):
    try:
        while data := reader(65536):
            write(data)
    finally:
        eof()


def forward():
    port = int(sys.argv[2])
    with socket.create_connection(("127.0.0.1", port)) as sock:
        sock.sendall((sys.argv[-2].split(":")[-1] + "\n").encode())
        sender = threading.Thread(
            target=pump,
            args=(sys.stdin.buffer.raw.read, sock.sendall, lambda: sock.shutdown(socket.SHUT_WR)),
            daemon=True,
        )
        sender.start()
        with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
            while data := sock.recv(65536):
                output.write(data)
                output.flush()


def helper():
    from dot_bridge import compute_copy, copy_peer

    # Count actual calls, including writes of the staging marker.
    fsync = os.fsync
    count = 0

    def sync(fd):
        nonlocal count
        count += 1
        fsync(fd)

    os.fsync = sync
    if sys.argv[3] == "remote":
        time.sleep(float(sys.argv[4]))
        if os.name == "nt":
            # Exercise the Linux bundle on a host without /proc/self/fd.
            size = int(sys.stdin.buffer.readline())
            with tempfile.TemporaryDirectory() as directory:
                bundle = Path(directory, "helper.zip")
                bundle.write_bytes(sys.stdin.buffer.read(size))
                sys.path.insert(0, str(bundle))
                import copy_peer as bundled

                bundled.main()
        else:
            exec(compute_copy.BOOT)
    else:
        copy_peer.main()
    if sys.argv[3] == "remote":
        with Path(sys.argv[2]).open("a") as report:
            print(count, file=report)


class Portal:
    def __init__(self, delay, rate, login):
        self.delay = delay
        self.rate = rate
        self.login = login
        self.lock = threading.Lock()
        self.available = 0
        self.stats = Counter()
        self.file_bytes = Counter()

    def account(self, port, outstanding, request, payload):
        if request:
            if payload and payload != b"ready":
                asked = list(copy_files.REQUEST.iter_unpack(payload))
                # A comparison has one reply for the whole batch.
                outstanding.extend(asked[:1] if asked[0][1] == copy_files.DESCRIBE else asked)
            return
        # The source authenticates before the first request, and one zero byte says that it still compares.
        if not outstanding or payload == b"\x00":
            return
        index, offset, _ = outstanding.popleft()
        if offset in (copy_files.VERIFY, copy_files.DESCRIBE):
            return
        if offset != getattr(copy_files, "WHOLE", None):
            self.file_bytes[port, index] += len(payload) - 32
            return
        # A complete small-file batch has one length-prefixed reply per file.
        pos = 0
        while True:
            length = struct.unpack_from("!I", payload, pos)[0]
            self.file_bytes[port, index] += length - 32
            pos += 4 + length
            if pos == len(payload):
                return
            index, _, _ = outstanding.popleft()

    def frames(self, source, dest, request, port, outstanding):
        pending = queue.Queue(16)

        def deliver():
            while item := pending.get():
                arrival, frame = item
                time.sleep(max(0, arrival - time.monotonic()))
                dest.sendall(frame)
            dest.shutdown(socket.SHUT_WR)

        with ThreadPoolExecutor(1) as sender:
            delivery = sender.submit(deliver)
            try:
                with source.makefile("rb") as stream:
                    while header := stream.read(4):
                        size = struct.unpack("!I", header)[0]
                        payload = stream.read(size)
                        assert len(payload) == size
                        with self.lock:
                            self.account(port, outstanding, request, payload)
                            self.stats["wire_bytes"] += size + 4
                            if request and size:
                                self.stats["exchanges"] += 1
                            now = time.monotonic()
                            self.available = max(now, self.available) + (size + 4) / self.rate
                            arrival = self.available + self.delay / 2
                        pending.put((arrival, header + payload))
            finally:
                pending.put(None)
                delivery.result()

    def handle(self, sock):
        with sock, sock.makefile("rb", buffering=0) as preamble:
            port = int(preamble.readline())
            with self.lock:
                self.stats["forwards"] += 1
            time.sleep(self.login)
            with socket.create_connection(("127.0.0.1", port)) as peer, ThreadPoolExecutor(2) as pool:
                # Source is the SSH client. Its first frame authenticates, then it answers pulls.
                outstanding = deque()
                futures = [
                    pool.submit(self.frames, reader, writer, request, port, outstanding)
                    for reader, writer, request in ((sock, peer, False), (peer, sock, True))
                ]
                for future in futures:
                    future.result()

    @contextlib.contextmanager
    def listen(self):
        with socket.socket() as listener, ThreadPoolExecutor(max_workers=64) as pool:
            listener.bind(("127.0.0.1", 0))
            listener.listen(32)
            listener.settimeout(0.05)
            stopped = threading.Event()
            connections = []

            def accept():
                while not stopped.is_set():
                    try:
                        client, _ = listener.accept()
                    except TimeoutError:
                        continue
                    connections.append(pool.submit(self.handle, client))

            thread = threading.Thread(target=accept)
            thread.start()
            try:
                yield listener.getsockname()[1]
            finally:
                stopped.set()
                thread.join()
                for conn in connections:
                    conn.result()


def measure(root, source, login=2, rtt=0.3, rate=5_000_000):
    from dot_bridge import compute_copy
    from dot_bridge.cli import _build_parser

    portal = Portal(rtt, rate, login)
    script = str(Path(__file__).resolve())
    py = sys.executable
    places = [f"{name}.dbr:{root / name}" for name in ("first", "second")]
    args = _build_parser().parse_args(["compute", "copy", str(source), places[0], "--to", places[1], "--json"])

    with tempfile.TemporaryDirectory(dir=root) as logs, portal.listen() as port:

        def argv(end):
            return [
                py,
                script,
                "helper",
                str(Path(logs, end.host or "local")),
                "local" if end.kind == "local" else "remote",
                str(login),
            ]

        routes = (argv, [py, script, "forward", str(port)])
        start = time.monotonic()
        with patch.object(compute_copy, "routes", return_value=contextlib.nullcontext(routes)):
            result, code = compute_copy.command(None, args)
        elapsed = time.monotonic() - start
        assert code == 0, result
        sync_counts = [int(line) for log in Path(logs).iterdir() for line in log.read_text().splitlines()]
    payload = sum(r["sent"] for r in result["receivers"])
    assert sum(portal.file_bytes.values()) == payload
    files = sum(size is not None for _, size, _ in copy_files.inventory(source)) * len(places)
    histogram = Counter(portal.file_bytes.values())
    histogram[0] += files - len(portal.file_bytes)
    return dict(
        seconds=round(elapsed, 3),
        control_logins=len(sync_counts),
        **portal.stats,
        fsyncs=sum(sync_counts),
        payload=payload,
        files_by_payload_bytes=histogram,
    )


def fixture(root, size, tiny):
    source = root / "src"
    source.mkdir()
    (source / "empty").touch()
    (source / "folder").mkdir()
    small = source / "small"
    small.mkdir()
    for i in range(tiny):
        (small / str(i)).write_bytes(i.to_bytes(8))
    with (source / "large").open("wb") as output:
        while size:
            amount = min(size, 1 << 20)
            output.write(os.urandom(amount))
            size -= amount
    return source


def snapshot(root):
    def content(path):
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").digest()

    return {p.relative_to(root): None if p.is_dir() else content(p) for p in root.rglob("*")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tiny", type=int, default=500)
    parser.add_argument("--size", type=int, default=100_000_000)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=".") as directory:
        root = Path(directory).resolve()
        source = fixture(root, args.size, args.tiny)
        expected = snapshot(source)
        for run in ("first", "repeat"):
            result = measure(root, source)
            assert expected == snapshot(root / "first") == snapshot(root / "second")
            print(run, json.dumps(result), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["forward"]:
        forward()
    elif sys.argv[1:2] == ["helper"]:
        helper()
    else:
        main()
