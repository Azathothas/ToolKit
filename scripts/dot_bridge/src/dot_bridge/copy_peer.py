# SPDX-License-Identifier: 0BSD
"""Short-lived copy endpoint launched on stdin over SSH, or as a local module."""

import contextlib
import errno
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
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__:
    from . import copy_files as files, ssh_family
else:
    import copy_files as files, ssh_family

TIMEOUT = 120
UNREACHED = 69  # The way did not come up and no byte of the copy has moved.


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


def request_window(streams):
    """(requests under way, pieces of each) for one of these streams: at most 20 MiB for a leg and 44 MiB for all."""
    if streams == 1:
        return 4, 5
    each = 44 // streams
    return (each, 1) if each % 2 and each < 8 else (2, max(1, each // 2))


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
    channel = Channel(lambda n: run(tls.read, n), lambda b: run(tls.write, b))
    # Each new request after the initial burst acknowledges a completed batch.
    # Keep TLS and framing inside the Worker's 24 MiB per leg and 48 MiB total.
    channel.request_window = request_window(cfg["streams"])
    return channel


def sealed(link, ctx):
    """TLS over the two pipes of a podnet connection: the relay sees no content."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ctx.wrap_bio(incoming, outgoing, server_hostname="copy")

    def run(operation, *args):
        while True:
            try:
                result = operation(*args)
            except ssl.SSLWantReadError:
                result = None
            while outgoing.pending:
                link.write(outgoing.read(256 << 10))
            if result is not None:
                return result
            data = link.read(256 << 10)
            if not data:
                raise EOFError("Copy stream ended early")
            incoming.write(data)

    def shake():
        tls.do_handshake()
        return True

    run(shake)
    return Channel(lambda n: run(tls.read, n), lambda b: run(tls.write, b))


def json_line():
    return json.loads(sys.stdin.buffer.readline())


def lost_control(leave=os._exit):
    # EOF includes a dead SSH connection. No helper or forwarding stays running.
    os.read(sys.stdin.fileno(), 1)
    leave(75)


def stop(process):
    # Its input is closed by now. A moment later the last frame is through, and it ends by itself.
    try:
        process.wait(1)
    except subprocess.TimeoutExpired:
        ssh_family.stop(process)
        process.wait()


def show_secret(channel, secret):
    channel.send(secret)
    if channel.recv() != b"ready":
        raise OSError("Copy stream refused")


def ask_secret(channel, secret):
    if not hmac.compare_digest(channel.recv(), secret):
        raise OSError("Copy stream authentication failed")
    channel.send(b"ready")


def place(cfg):
    path = cfg["path"]
    if cfg.get("home") and (path == "~" or path.startswith("~/")):
        return Path.home() / path[2:]
    return Path(path)


def listed(root, replacement=None, state_directory=None):
    metadata, omitted, state = {}, [], []
    warnings = {}
    rows = files.inventory(root, metadata, omitted, state, warnings, state_directory, replacement=replacement)
    return rows, {
        "name": root.resolve().name,
        "source_path": str(root.resolve()),
        "entries": [(p, s) for p, s, _ in rows],
        "metadata": metadata,
        "piece_inventory": True,
        "omitted_links": omitted,
        "omitted_state": state,
        **warnings,
    }


def fetch(channels, root, manifest, replacement=None):
    try:
        files.receive(channels, root, manifest, files.message, replacement=replacement)
    except Exception as exc:
        report(exc)  # At once: the streams can take a while to close.
        raise


def over_relay(cfg):
    """Both ends of the relay way. The working part runs in a second process, see relay_copy.guarded."""
    import relay_copy as relay

    spoken = [0.0]

    def busy():
        if time.monotonic() - spoken[0] > 4:
            spoken[0] = time.monotonic()
            files.message({"busy": "downloading podnet"})

    def work(folder, leave):
        if cfg.get("mine"):
            threading.Thread(target=give_way, args=(cfg["mine"], leave), daemon=True).start()
        try:
            (relay_source if cfg["source"] else relay_target)(relay, cfg, program, folder, leave)
        except Exception as exc:
            leave(report(exc))

    root = place(cfg)
    if cfg["source"]:
        cfg["rows"], cfg["manifest"] = listed(
            root, cfg.get("replacement"), cfg.get("state_directory")
        )  # A wrong path is said before anything else happens.
    program = relay.podnet(cfg["podnet"]["sha256"], cfg["podnet"]["sources"], busy)
    relay.guarded(program, work)


def relay_source(relay, cfg, program, folder, leave):
    root, rows, secret = place(cfg), cfg["rows"], cfg["secret"].encode()
    streams = relay.connections(cfg["streams"], [size or 0 for _, size, _ in rows])
    try:
        ctx, cert = certificate()
    except (OSError, subprocess.SubprocessError) as exc:
        raise relay.Unreached(f"the source could not make a certificate with openssl ({type(exc).__name__})") from None
    door, pairs = relay.nodes(program, folder, -(-streams // relay.SHARE))
    files.message({"manifest": cfg["manifest"], "cert": cert, "pairs": pairs, "streams": streams})
    json_line()
    threading.Thread(target=lost_control, args=(leave,), daemon=True).start()
    sums = files.Sums([size for _, size, _ in rows])
    active, over = [0, 0], threading.Condition()

    def answer(sock):
        with contextlib.ExitStack() as stack:
            stack.enter_context(sock)
            try:
                sock.settimeout(relay.ANSWER_S)
                tls = stack.enter_context(ctx.wrap_socket(sock, server_side=True))
                channel = Channel(tls.recv, tls.sendall)
                ask_secret(channel, secret)
            except (OSError, EOFError, ValueError):
                return  # Not a connection of this copy, or one that the target tries again.
            tls.settimeout(None)  # The PC looks after both ends.
            with over:
                active[0] += 1
            try:
                files.serve(channel, root, rows, sums, squeeze=True)
            except Exception as exc:
                leave(report(exc))
        with over:
            active[0] -= 1
            active[1] += 1
            over.notify()

    def admit():
        while True:
            threading.Thread(target=answer, args=(door.accept()[0],), daemon=True).start()

    threading.Thread(target=admit, daemon=True).start()
    with over:
        over.wait_for(lambda: active[1] and not active[0])


def relay_target(relay, cfg, program, folder, leave):
    files.message({})
    peer = json_line()
    threading.Thread(target=lost_control, args=(leave,), daemon=True).start()
    pairs, secret = peer["pairs"], cfg["secret"].encode()
    (folder / "names").write_text("\n".join(one["name"] for one in pairs))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=peer["cert"])
    streams, opened = min(peer["streams"], relay.connections(cfg["streams"])), {}

    def greet(link):
        channel = sealed(link, ctx)
        show_secret(channel, secret)
        return channel

    def reach(number):
        try:
            return relay.connect(program, folder, pairs[number % len(pairs)], opened, greet)
        except relay.Unreached as exc:
            return exc

    with ThreadPoolExecutor(max_workers=streams) as pool:
        tried = list(pool.map(reach, range(streams)))
        found = [one for one in tried if isinstance(one, tuple)]
        if not found:
            raise tried[0]
        files.message({"open": len(found), "pairs": len(opened)})
        fetch([channel for _, channel in found], place(cfg), peer["manifest"], cfg.get("replacement"))
        list(pool.map(lambda one: one[0].close(), found))


def endpoint(cfg):
    root = place(cfg)
    rows, ready = None, {}
    if cfg["source"]:
        rows, ready["manifest"] = listed(root, cfg.get("replacement"), cfg.get("state_directory"))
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
                proc = stack.enter_context(ssh_family.open_ssh(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
                stack.callback(stop, proc)
                stack.enter_context(proc.stdout)
                out = stack.enter_context(proc.stdin)

                def write(data):
                    out.write(data)
                    out.flush()

                channel = Channel(proc.stdout.read, write)
            secret = cfg["secret"].encode()
            (ask_secret if cfg["server"] else show_secret)(channel, secret)
            if cfg["server"] and not cfg["relay"]:
                sock.settimeout(None)  # A stream can be idle while others work. The PC looks after both ends.
            return channel

        with ThreadPoolExecutor(max_workers=cfg["streams"]) as pool:
            channels = list(pool.map(open_stream, range(cfg["streams"])))
            if rows is None:
                fetch(channels, root, peer["manifest"], cfg.get("replacement"))
            else:
                sums = files.Sums([size for _, size, _ in rows])

                def serve(channel):
                    try:
                        files.serve(channel, root, rows, sums)
                    except Exception as exc:
                        fail(exc)

                list(pool.map(serve, channels))


TAKE_OVER_S = 30


def take_over(cfg):
    """The line of the PC can break and come back while the helper of the try before still runs here: its SSH server has
    not noticed anything, and it holds the target. All tries of one copy have the same name, so the new one ends the old
    one, waits until that has tidied up, and goes on with what is there.

    The name is a socket without a file. It is gone with its last process, also after a kill."""
    if not hasattr(socket, "AF_UNIX"):
        return None  # Not Linux. The lock of the target still protects it.
    name = f"\0dot-bridge-copy-{cfg['copy']}-{'source' if cfg['source'] else 'target'}"
    until = time.monotonic() + TAKE_OVER_S
    while True:
        mine = socket.socket(socket.AF_UNIX)
        try:
            mine.bind(name)
            mine.listen()
            return mine
        except OSError as exc:
            mine.close()
            if exc.errno != errno.EADDRINUSE:
                return None  # No such sockets here. The lock of the target still protects it.
        if time.monotonic() > until:
            raise TimeoutError(f"The try before still runs on this machine and did not end within {TAKE_OVER_S} s")
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as other:
            other.settimeout(max(0.1, until - time.monotonic()))
            other.connect(name)
            other.recv(1)  # Nothing comes. It returns when the old helper has ended.
        time.sleep(0.05)


def give_way(mine, leave):
    """End when a later try of this copy asks for it. Only a process of the same user can."""
    while True:
        other = mine.accept()[0]
        _, user, _ = struct.unpack("3i", other.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if user in (0, os.getuid()):
            leave(75)  # `other` stays open until this process is gone.
        other.close()


def report(exc):
    """The PC gets the reason on the same way as the progress and says it once. It goes to stderr if that is closed."""
    transient = isinstance(exc, (ConnectionError, EOFError, TimeoutError))
    # TLS has its own errors for a connection that ended or was damaged on the way.
    transient |= isinstance(exc, ssl.SSLError) and not isinstance(exc, ssl.SSLCertVerificationError)
    if type(exc).__module__.startswith("websockets."):
        from websockets.exceptions import ConnectionClosed

        transient = isinstance(exc, ConnectionClosed)
    code = UNREACHED if type(exc).__name__ == "Unreached" else 75 if transient else 1
    if not getattr(exc, "reported", False):
        exc.reported = True
        text = str(exc) or type(exc).__name__
        if isinstance(exc, OSError) and exc.errno and exc.strerror:
            text = exc.strerror + (f": {exc.filename}" if exc.filename else "")
        try:
            files.message({"error": text[:1024], "exit": code})
        except OSError:
            print(f"compute copy: {exc}", file=sys.stderr, flush=True)
    return code


def fail(exc):
    os._exit(report(exc))


def main():
    try:
        cfg = json_line()
        if cfg.get("copy") and (mine := take_over(cfg)):
            cfg["mine"] = mine
            if not cfg.get("podnet"):  # The relay way starts a second process first.
                threading.Thread(target=give_way, args=(mine, os._exit), daemon=True).start()
        over_relay(cfg) if cfg.get("podnet") else endpoint(cfg)
    except Exception as exc:
        fail(exc)


if __name__ == "__main__":
    main()
