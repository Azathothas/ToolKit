# SPDX-License-Identifier: 0BSD
"""Short-lived copy endpoint launched on stdin over SSH, or as a local module."""

import contextlib
import hmac
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__:
    from . import copy_files as files
else:
    import copy_files as files

TIMEOUT = 120


class Channel:
    def __init__(self, read, write):
        self.read = read
        self.write = write

    def exact(self, n):
        parts = bytearray()
        while len(parts) < n:
            data = self.read(n - len(parts))
            if not data:
                raise EOFError("Copy stream ended early")
            parts.extend(data)
        return bytes(parts)

    def recv(self):
        (size,) = struct.unpack("!I", self.exact(4))
        if size > files.PIECE + 32:
            raise ValueError("Oversized copy frame")
        return self.exact(size)

    def send(self, data):
        self.write(struct.pack("!I", len(data)) + data)


def certificate():
    # Generated only on the lease. Delete both files before admitting a stream.
    with tempfile.TemporaryDirectory() as directory:
        cert, key = (str(Path(directory) / leaf) for leaf in ("cert", "key"))
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=copy",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        return ctx, Path(cert).read_text()


def relay_channel(stack, cfg, ctx):
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import ClientConnection, connect

    class RoleConnection(ClientConnection):
        def handshake(self, *args, **kwargs):
            try:
                return super().handshake(*args, **kwargs)
            except InvalidStatus as exc:
                # A redirect must never forward the role token to a second origin.
                raise OSError(f"Rendezvous refused the stream (HTTP {exc.response.status_code})") from None

    ws = stack.enter_context(
        connect(
            cfg["url"],
            additional_headers={"X-DBR-Token": cfg["token"]},
            create_connection=RoleConnection,
            compression=None,
            open_timeout=30,
            close_timeout=2,
        )
    )
    if ws.recv(timeout=TIMEOUT) != ("go" if cfg["server"] else "paired"):
        raise OSError("Unexpected rendezvous pairing")
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ctx.wrap_bio(incoming, outgoing, server_side=cfg["server"], server_hostname=None if cfg["server"] else "copy")

    def flush():
        while outgoing.pending:
            ws.send(outgoing.read(256 << 10))

    def run(operation, *args):
        while True:
            try:
                result = operation(*args)
                flush()
                return result
            except ssl.SSLWantReadError:
                flush()
                frame = ws.recv(timeout=TIMEOUT)
                if not isinstance(frame, bytes) or not frame:
                    raise OSError("Unexpected rendezvous frame")
                incoming.write(frame)

    run(tls.do_handshake)
    return Channel(lambda n: run(tls.read, n), lambda b: run(tls.write, b))


def json_line():
    return json.loads(sys.stdin.buffer.readline())


def lost_control():
    # EOF includes a dead SSH connection. No helper or forwarding stays running.
    os.read(sys.stdin.fileno(), 1)
    os._exit(75)


def stop(process):
    # Its input is closed by now. A moment later the last frame is through, and it ends by itself.
    try:
        process.wait(1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def endpoint(cfg):
    root = Path(cfg["path"])
    rows = files.inventory(root) if cfg["source"] else None
    ready = {}
    if rows is not None:
        ready["manifest"] = {"name": root.resolve().name, "entries": [(p, s) for p, s, _ in rows]}
    with contextlib.ExitStack() as resources:
        ctx = None
        if cfg["server"]:
            if cfg["relay"]:
                ctx, ready["cert"] = certificate()
            else:
                listener = resources.enter_context(socket.socket())
                listener.bind(("127.0.0.1", 0))
                listener.listen(cfg["streams"])
                listener.settimeout(TIMEOUT)
                ready["port"] = listener.getsockname()[1]
        files.message(ready)
        peer = json_line()
        threading.Thread(target=lost_control, daemon=True).start()
        if cfg["relay"] and not cfg["server"]:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_verify_locations(cadata=peer["cert"])

        def open_stream(_):
            stack = contextlib.ExitStack()
            resources.callback(stack.close)
            if cfg["relay"]:
                channel = relay_channel(stack, cfg, ctx)
            elif cfg["server"]:
                sock, _ = listener.accept()
                stack.enter_context(sock)
                sock.settimeout(TIMEOUT)
                channel = Channel(sock.recv, sock.sendall)
            else:
                argv = cfg["forward"] + ["-W", f"127.0.0.1:{peer['port']}", cfg["host"]]
                proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                stack.callback(stop, proc)
                stack.enter_context(proc.stdout)
                out = stack.enter_context(proc.stdin)

                def write(data):
                    out.write(data)
                    out.flush()

                channel = Channel(proc.stdout.read, write)
            secret = cfg["secret"].encode()
            if cfg["server"]:
                if not hmac.compare_digest(channel.recv(), secret):
                    raise OSError("Copy stream authentication failed")
                channel.send(b"ready")
            else:
                channel.send(secret)
                if channel.recv() != b"ready":
                    raise OSError("Copy stream refused")
            return channel

        with ThreadPoolExecutor(max_workers=cfg["streams"]) as pool:
            channels = list(pool.map(open_stream, range(cfg["streams"])))
            if rows is None:
                try:
                    files.receive(channels, root, peer["manifest"], files.message)
                except Exception as exc:
                    with contextlib.suppress(OSError):
                        files.message({"error": str(exc)[:1024]})
                    raise
            else:

                def serve(channel):
                    try:
                        files.serve(channel, root, rows)
                    except Exception as exc:
                        fail(exc)

                list(pool.map(serve, channels))


def fail(exc):
    print(f"compute copy: {exc}", file=sys.stderr, flush=True)
    transient = isinstance(exc, (ConnectionError, EOFError, TimeoutError))
    if type(exc).__module__.startswith("websockets."):
        from websockets.exceptions import ConnectionClosed

        transient = isinstance(exc, ConnectionClosed)
    os._exit(75 if transient else 1)


def main():
    try:
        endpoint(json_line())
    except Exception as exc:
        fail(exc)


if __name__ == "__main__":
    main()
