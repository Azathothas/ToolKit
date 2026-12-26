"""A stand-in for the owner portal and the relay behind it, on the loopback. Speaks just enough of both."""

import base64
import hashlib
import socket
import struct
import threading

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def frame(opcode, payload):
    n = len(payload)
    size = bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n) if n < 65536 else b"\x7f" + struct.pack(">Q", n)
    return bytes([0x80 | opcode]) + size + payload


class Peer:
    """`session(peer, sock)` plays the machine after the upgrade. `answer(peer, head)` can refuse the upgrade."""

    def __init__(self, session, answer=None, cookie=b"Path=/; Secure; HttpOnly; Max-Age=7200", port=0):
        self.session, self.answer, self.cookie = session, answer, cookie
        self.logins, self.upgrades, self.stop = 0, [], threading.Event()
        self.away = lambda: False  # True: whoever asks gets no answer.
        self.lazy, self.ahead = False, 0  # podportal with `dial=lazy`, and how many asked for that.
        self.listener = socket.create_server(("127.0.0.1", port))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(sock,), daemon=True).start()

    def serve(self, sock):
        with sock:
            try:
                head = b""
                while b"\r\n\r\n" not in head:
                    head += sock.recv(1)
                if self.away():
                    return
                if head.startswith(b"POST"):
                    self.logins += 1
                    cookie = b"__Host-portals_native_0=session-%d; %s" % (self.logins, self.cookie)
                    sock.sendall(b"HTTP/1.1 204 No Content\r\nSet-Cookie: " + cookie + b"\r\n\r\n")
                    return
                rows = (line.split(b": ", 1) for line in head.split(b"\r\n")[1:] if b": " in line)
                headers = {name.lower().decode(): value.decode() for name, value in rows}
                self.upgrades.append(headers)
                ahead = b"?dial=lazy" in head.split(b"\r\n")[0]
                self.ahead += ahead
                if self.answer and (refusal := self.answer(self, headers)):
                    sock.sendall(refusal)
                    return
                accept = base64.b64encode(hashlib.sha1(headers["sec-websocket-key"].encode() + GUID).digest())
                sock.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    b"Sec-WebSocket-Accept: "
                    + accept
                    + (b"\r\nX-Podportal-Dial: lazy" if ahead and self.lazy else b"")
                    + b"\r\n\r\n"
                )
                self.session(self, sock)
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.listener.close()


def read_frame(sock):
    """(opcode, payload) of one client frame."""

    def exactly(n):
        data = bytearray()
        while len(data) < n:
            part = sock.recv(min(1 << 20, n - len(data)))
            if not part:
                raise ConnectionError
            data += part
        return bytes(data)

    first, second = exactly(2)
    n = second & 0x7F
    n = struct.unpack(">H", exactly(2))[0] if n == 126 else struct.unpack(">Q", exactly(8))[0] if n == 127 else n
    mask, data = exactly(4), exactly(n)
    whole = int.from_bytes(data, "big") ^ int.from_bytes((mask * (n // 4 + 1))[:n], "big")
    return first & 15, whole.to_bytes(n, "big")


def main():
    """The real command line, whose portal is the stand-in on a port of this PC: portal_peer.py PORT ARGS...

    With PEER_HOLDS the helper that holds connections ahead is part of the program. With PEER_PROOF_S the service
    proves the lease in so many seconds. Else no proof can be made. The arguments
    `--helper HOME HANDLE` are the helper that holds connections ahead. It writes one letter into HOME/placed for each
    one that waits."""
    import os
    import sys
    import time

    import db_offline_guard
    import httpx

    from dot_bridge import compute_admission, compute_ask, compute_socket, compute_spare
    from dot_bridge.__main__ import run

    db_offline_guard.install()  # Nothing here leaves the loopback.
    port = int(sys.argv.pop(1))
    compute_ask.HELPER = "PEER_HOLDS" in os.environ  # It is not part of this release.
    if os.environ.get("PEER_HELPER"):  # The real start, of a helper whose portal is this stand-in too.
        here = [sys.executable, os.path.abspath(__file__), str(port), "--helper"]
        compute_spare.command = lambda home, worker: [*here, str(home), worker]
    else:
        compute_spare.start = lambda *args: None  # Its process would ask the real service.
    dial, client = compute_socket.PortalSocket.__init__, httpx.Client

    class Local(httpx.HTTPTransport):
        def handle_request(self, request):
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)
            return super().handle_request(request)

    if seconds := os.environ.get("PEER_PROOF_S"):

        def proven(manager, worker, row, **options):
            time.sleep(float(seconds))
            return {"boot_id": row["compute"]["ssh"]["boot_id"]}, time.time() + 9000

        compute_admission.live_proof = proven
    httpx.Client = lambda **k: client(**{**k, "transport": Local()})
    compute_socket.PortalSocket.__init__ = lambda self, uri, **options: dial(
        self, f"ws://127.0.0.1:{port}/" + uri.split("/", 3)[3], **options
    )
    if sys.argv[1] == "--helper":
        prepare = compute_spare.Helper.prepare

        def noted(self, worker):
            before = self.spares.get(worker)
            prepare(self, worker)
            if self.spares.get(worker, before) is not before:
                with open(os.path.join(self.home, "placed"), "a") as stream:
                    stream.write("x")

        compute_spare.Helper.prepare = noted
        return compute_spare.main(sys.argv[2:])
    run()


if __name__ == "__main__":
    main()
