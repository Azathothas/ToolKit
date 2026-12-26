# SPDX-License-Identifier: 0BSD
"""A login takes the connection that waits for it, if the helper of its profile holds one (compute_spare).

HELPER is False: the helper is not part of this release. Its tests switch it on. `stdio` and `plain` serve every login.

OpenSSH starts this for every connection, so it imports the standard library only, and little of it. Every answer but
a yes, and every fault before the first byte of the machine, returns None: then the login goes on as without a helper,
with the bytes that it took from OpenSSH meanwhile. So a connection that is dead without a sign costs FIRST_S.

The helper listens for this user alone: on a socket in the owner-only folder of the leases, or on Windows on a loopback
port. The secret beside it proves who is who, the helper first: after its crash another program can get that port, and a
login brings its ticket along.
"""

import os
import sys
import threading
import time

from . import __version__
from .registry import process as bridge_env

HELPER = False  # Both ends ask this first, before any file, lock, setting or import.
WAIT_S = 0.5  # Until the helper has proven who it is.
ANSWER_S = 1  # Then for its answer. It asks nobody, but a busy PC takes its time: 6 to 30 ms else (MEASURED).
FIRST_S = 1.5  # Until the first byte of the machine, one round trip away: 0.3 s in 160 logins (MEASURED).
CHUNK = 65536
TALK, DATA, SAY, END = range(4)
MOST = 8192  # Until the other side has proven who it is. On Windows every program of this PC can reach the port.
BUILD = f"{__version__} {os.path.dirname(os.path.abspath(__file__))}"
OPEN_AHEAD = False  # `open_ahead` under [dot_bridge.compute] in config.toml, if it does not say.
TICKET = "DOT_BRIDGE_COMPUTE_TICKET"
RETRY = 75  # As in compute_session.
left = None  # What a login that goes on without the helper reads first.


def folder(home):
    return os.path.join(home, ".dot_bridge", "env")


def opens_ahead(home):
    """A quick look, because the parser takes 20 ms. compute_spare.wanted reads the setting itself."""
    try:
        with open(os.path.join(home, "config.toml"), "rb") as stream:
            lines = stream.read().splitlines()
    except OSError:
        return OPEN_AHEAD
    for line in lines:
        before, name, after = line.partition(b"open_ahead")
        value = after.lstrip(b"\"' \t=")
        if name and b"#" not in before and value.startswith((b"true", b"false")):
            return value.startswith(b"true")
    return OPEN_AHEAD


def private(home):
    """Nobody else can put a door of his own into this home. Else there is no helper, and no login asks one."""
    from .owner_only import shared

    try:
        return not (
            shared(os.path.realpath(home), readers=False)
            or shared(os.path.join(home, ".dot_bridge"), readers=False)
            or shared(folder(home))
        )
    except OSError:
        return False


def reach(home, use):
    """`use` the socket of the helper. Its path can have 107 bytes, and a profile can lie deeper."""
    path = os.path.join(folder(home), "compute-spare.sock")
    if len(os.fsencode(path)) <= 100:
        return use(path)
    place = os.open(folder(home), os.O_RDONLY)
    try:
        return use(f"/proc/self/fd/{place}/compute-spare.sock")
    finally:
        os.close(place)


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


def read_frame(sock, most=None, until=None):
    """`until`: the end of the time for all of it. A time limit of the socket begins again with each byte."""
    import select

    def exactly(count):
        data = bytearray()
        while len(data) < count:
            if until is not None:
                rest = until - time.monotonic()
                if rest <= 0 or not select.select([sock], [], [], rest)[0]:
                    raise TimeoutError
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


def write_chunk(sink, data):
    try:
        sink.write(data)
        sink.flush()
    except OSError:
        if sink is getattr(sys.stdout, "buffer", None):
            # A failed flush can leave SSH bytes buffered. Python flushes stdout again at exit.
            with open(os.devnull, "wb") as discarded:
                os.dup2(discarded.fileno(), sink.fileno())
        raise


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

    from .owner_only import shared

    with open(os.path.join(folder(home), "compute-spare.door"), encoding="ascii") as stream:
        if not opens_ahead(home) or not private(home) or shared(stream.fileno()):
            raise PermissionError
        port, secret = stream.read().split()
    until = time.monotonic() + WAIT_S
    sock = socket.socket(socket.AF_INET if os.name == "nt" else socket.AF_UNIX)
    try:
        sock.settimeout(WAIT_S)
        if os.name == "nt":
            sock.connect(("127.0.0.1", int(port)))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        else:
            reach(home, sock.connect)
        # Each side answers to a new number of the other one, and says who it is, so no old or own word fits.
        once = os.urandom(16).hex()
        sock.sendall(frame(TALK, once.encode()))
        who, same, its = unpack(secret, read_frame(sock, MOST, until)[1])
        if (who, same) != ("helper", once):
            raise ValueError
        until = time.monotonic() + ANSWER_S
        sock.sendall(frame(TALK, pack(secret, "login", its, verb, host, bridge_env.get(TICKET) or "", BUILD)))
        who, same, answer, text = unpack(secret, read_frame(sock, MOST, until)[1])
        if (who, same, answer) != ("answer", once, "yes"):
            raise ValueError
        return sock, text
    except BaseException:
        sock.close()
        raise


def carry(sock):
    """The exit code, or None if no byte of the machine came."""
    global left
    source, sink = stdio()
    sock.settimeout(None)  # What is sent arrives as a whole, or the connection is broken.
    stdin, code = Stdin(source, sock), 0
    until = time.monotonic() + FIRST_S
    try:
        while True:
            kind, data = read_frame(sock, until=until)
            if kind == SAY:
                print(data.decode(), file=sys.stderr, flush=True)
                continue
            if kind != DATA:
                raise ConnectionError(data.decode())
            if until is not None:
                stdin.answered()
                until = None
            try:
                write_chunk(sink, data)
            except (OSError, ValueError):
                return 0  # The SSH client is gone.
    except OSError as exc:
        if until is not None:
            stdin.take_back()
            left = stdin
            return None
        if str(exc):
            print(f"dot_bridge compute proxy: connection_lost: {exc}. Try again.", file=sys.stderr)
            code = RETRY
    finally:
        try:
            sock.shutdown(2)  # Else a thread that still sends would wait for ever, and `Stdin.read` for the thread.
        except OSError:
            pass
        sock.close()
    return code


def login(argv):
    """The exit code of a login over the helper. None: there is no helper, or it holds nothing for this one."""
    if not HELPER or (asked := plain(argv)) is None or os.path.isdir(os.path.join(sys.prefix, ".bridge-versions")):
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
