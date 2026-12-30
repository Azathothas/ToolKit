#!/usr/bin/env python3
# SPDX-License-Identifier: 0BSD
"""Loopback stand-in for `podnet relay`. RELAY_HUB is the folder that stands for the relay.

A file there changes what happens: `refuse` (its text is the answer to `pair`), `full` (a node ends each connection
without a byte, as a node without a free place does) and `cut` (all connections break after so many bytes, once)."""

import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

HUB = Path(os.environ["RELAY_HUB"])
STATE = Path(os.environ["PODNET_STATE_DIR"]) / "relay"


def pair():
    if (HUB / "refuse").exists():
        sys.exit((HUB / "refuse").read_text())
    name, token = "p-" + secrets.token_hex(16), secrets.token_hex(24)
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / f"pair-{name}.json").write_text("{}")
    extra = {}
    if (HUB / "two").exists():
        token = "layer-ways1+\n" + token
        extra["relay_token"] = "relay-only"
    (HUB / f"{name}.token").write_text(token)
    print(
        json.dumps(
            {**extra, "name": name, "connect_token": token, "relay": os.environ.get("RELAY_URL", "http://127.0.0.1:1")}
        )
    )


def pump(source, sink, passed):
    try:
        while data := source(65536):
            passed(len(data))
            sink(data)
    except OSError:
        pass


def node(name, target):
    total, live, lock = [0], [], threading.Lock()

    def passed(size):
        with lock:
            total[0] += size
            cut = HUB / "cut"
            if cut.exists() and total[0] > int(cut.read_text()):
                cut.unlink()
                (HUB / "was-cut").touch()
        # Let both handshakes through, but pause a large transfer while the target holds its lock.
        while total[0] > 1 << 20 and (HUB / "hold").exists():
            time.sleep(0.01)
        if (HUB / "slow").exists():
            time.sleep(size / 4e6)
        if (HUB / "was-cut").exists():
            os._exit(1)

    def serve(sock):
        token = sock.recv(100).decode()
        if token != (HUB / f"{name}.token").read_text() or (HUB / "full").exists():
            sock.close()
            return
        inner = socket.socket(socket.AF_UNIX)
        inner.connect(target)
        live.append(inner)

        def back():
            pump(inner.recv, sock.sendall, passed)
            sock.close()

        threading.Thread(target=back, daemon=True).start()
        pump(sock.recv, inner.sendall, passed)
        try:
            inner.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(HUB / f"{name}.sock"))
        server.listen(64)
        (HUB / "was-cut").unlink(missing_ok=True)
        print(json.dumps({"pair": name}), flush=True)
        while True:
            threading.Thread(target=serve, args=(server.accept()[0],), daemon=True).start()


def connect(name, token_file):
    with (HUB / "dials").open("a") as file:
        file.write(name + "\n")
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.connect(str(HUB / f"{name}.sock"))
    except OSError:
        sys.exit(69)
    sock.sendall(Path(token_file).read_text().encode())
    time.sleep(0.05)

    def send():
        pump(lambda size: os.read(0, size), sock.sendall, lambda size: None)
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=send, daemon=True).start()
    pump(sock.recv, lambda data: sys.stdout.buffer.write(data) and sys.stdout.buffer.flush(), lambda size: None)
    os._exit(0)


def stop(name):
    for file in (STATE / f"pair-{name}.json", HUB / f"{name}.token", HUB / f"{name}.sock"):
        file.unlink(missing_ok=True)


verb, words = sys.argv[2], sys.argv[3:]
if verb == "pair":
    pair()
elif verb == "node":
    node(words[0], words[2].removeprefix("unix:"))
elif verb == "connect":
    connect(words[0], words[2])
elif verb == "stop":
    stop(words[0])
