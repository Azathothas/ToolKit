# SPDX-License-Identifier: 0BSD
"""A login takes the connection that waits for it, if the helper of its profile holds one (compute_spare).

OpenSSH starts this for every connection, so it imports the standard library only, and little of it. Every answer but
a yes, and every fault before the first byte of the machine, returns None: then the login goes on as without a helper,
with the bytes that it took from OpenSSH meanwhile. So a connection that is dead without a sign costs FIRST_S.

The helper listens for this user alone: on a socket in the owner-only folder of the leases, or on Windows on a loopback
port. Both sides prove that they read the secret in that folder.
"""

import os
import sys
import threading

from . import __version__
from .registry import process as bridge_env

WAIT_S = 0.5  # For the answer of the helper, which asks nobody.
FIRST_S = 1.5  # For the first byte of the machine, which is one round trip away: 0.3 s in 160 logins (MEASURED).
CHUNK = 65536
TALK, DATA, SAY, END = range(4)
MOST = 8192  # Until the other side has proven itself. On Windows every program of this PC can reach the port.
BUILD = f"{__version__} {os.path.dirname(os.path.abspath(__file__))}"
TICKET = "DOT_BRIDGE_COMPUTE_TICKET"
RETRY = 75  # As in compute_session.
left = None  # What a login that goes on without the helper reads first.


def folder(home):
    return os.path.join(home, ".dot_bridge", "env")


def address(home):
    """The socket of the helper. Its path can have 107 bytes, and a profile can lie deeper."""
    path = os.path.join(folder(home), "compute-spare.sock")
    if len(os.fsencode(path)) > 100:
        path = f"/proc/self/fd/{os.open(folder(home), os.O_RDONLY)}/compute-spare.sock"
    return path


def pack(secret, *words):
    """The words in lines, and a last one that only somebody with the secret can write. No word has a line break."""
    import hashlib

    text = "\n".join(words)
    return f"{text}\n{hashlib.blake2b(text.encode(), key=bytes.fromhex(secret)).hexdigest()}".encode()


def unpack(secret, data):
    from hmac import compare_digest

    words = data.decode().split("\n")[:-1]
    if not compare_digest(data, pack(secret, *words)):
        raise ValueError
    return words


def frame(kind, data):
    return bytes([kind]) + len(data).to_bytes(4, "big") + data


def read_frame(sock, most=None):
    def exactly(count):
        data = bytearray()
        while len(data) < count:
            try:
                part = sock.recv(min(count - len(data), 1 << 20))
            except ConnectionError:
                part = b""
            if not part:
                raise ConnectionError("the helper that held the connection ended")
            data += part
        return bytes(data)

    head = exactly(5)
    if most is not None and int.from_bytes(head[1:], "big") > most:
        raise ConnectionError("this is no helper and no login")
    return head[0], exactly(int.from_bytes(head[1:], "big"))


class Stdin:
    """What OpenSSH sends. It is kept until the machine has answered, so another connection can begin with it."""

    def __init__(self, raw, sock):
        self.raw, self.sock, self.kept, self.lock = raw, sock, [], threading.Lock()
        self.thread = threading.Thread(target=self._send, daemon=True)
        self.thread.start()

    def _send(self):
        data = True
        while data and self.sock:
            try:
                data = self.raw.read(CHUNK)
            except (OSError, ValueError):
                data = b""
            with self.lock:
                if self.kept is not None:
                    self.kept.append(data)
                sock = self.sock
            try:
                if sock and data:
                    sock.sendall(data)
                elif sock:
                    sock.shutdown(1)  # SHUT_WR
            except OSError:
                pass  # The reader notices it.

    def answered(self):
        with self.lock:
            self.kept = None

    def take_back(self):
        with self.lock:
            self.sock = None

    def read(self, size):
        """After take_back: first what was sent for nothing, then the rest."""
        if not self.kept:
            self.thread.join()  # It hands over the chunk that it waits for.
        return self.kept.pop(0) if self.kept else self.raw.read(size)


def stdio():
    """Unbuffered binary stdio, as OpenSSH expects from a ProxyCommand."""
    if left:  # Its thread reads stdin already, and on Windows setmode would wait until that read ends: for ever.
        return left, sys.stdout.buffer
    source = sys.stdin.buffer.raw if hasattr(sys.stdin.buffer, "raw") else sys.stdin.buffer
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    return source, sys.stdout.buffer


def plain(argv):
    """(home, verb, host) of the command lines that the bridge itself writes into the settings of OpenSSH."""
    if len(argv) != 5 or (argv[0], argv[2]) != ("--codex-home", "compute") or argv[3] not in ("proxy", "known-host"):
        return None
    if argv[4].startswith("-") or not os.path.isabs(argv[1]) or argv[1].startswith("/") and os.name == "nt":
        return None
    return argv[1], argv[3], argv[4]


def ask(home, verb, host):
    """(socket, text) of a helper that says yes."""
    import socket

    with open(os.path.join(folder(home), "compute-spare.door"), encoding="ascii") as stream:
        port, secret = stream.read().split()
    sock = socket.socket(socket.AF_INET if os.name == "nt" else socket.AF_UNIX)
    try:
        sock.settimeout(WAIT_S)
        sock.connect(("127.0.0.1", int(port)) if os.name == "nt" else address(home))
        if os.name == "nt":
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        once = os.urandom(16).hex()
        sock.sendall(frame(TALK, pack(secret, once, verb, host, bridge_env.get(TICKET) or "", BUILD)))
        same, answer, text = unpack(secret, read_frame(sock, MOST)[1])
        if (same, answer) != (once, "yes"):
            raise ValueError
        return sock, text
    except BaseException:
        sock.close()
        raise


def carry(sock):
    """The exit code, or None if no byte of the machine came."""
    global left
    source, sink = stdio()
    stdin, code = Stdin(source, sock), 0
    sock.settimeout(FIRST_S)
    try:
        while True:
            kind, data = read_frame(sock)
            if kind == SAY:
                print(data.decode(), file=sys.stderr, flush=True)
                continue
            if kind != DATA:
                raise ConnectionError(data.decode())
            if stdin.kept is not None:
                stdin.answered()
                sock.settimeout(None)
            try:
                sink.write(data)
                sink.flush()
            except (OSError, ValueError):
                return 0  # The SSH client is gone.
    except OSError as exc:
        if stdin.kept is not None:
            stdin.take_back()
            left = stdin
            return None
        if str(exc):
            print(f"dot_bridge compute proxy: connection_lost: {exc}. Try again.", file=sys.stderr)
            code = RETRY
    finally:
        sock.close()
    return code


def login(argv):
    """The exit code of a login over the helper. None: there is no helper, or it holds nothing for this one."""
    if (asked := plain(argv)) is None or os.path.isdir(os.path.join(sys.prefix, ".bridge-versions")):
        return None
    try:
        try:
            sock, text = ask(*asked)
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if asked[1] == "proxy":
            return carry(sock)
        sock.close()
        sys.stdout.write(text + "\n")
        return 0
    except KeyboardInterrupt:
        return 130
