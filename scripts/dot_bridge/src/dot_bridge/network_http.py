# SPDX-License-Identifier: 0BSD
"""Synchronous HTTP transport for the socket race. Loaded when an HTTP client needs a connection."""

import socket
import threading
import time

import httpcore
from httpcore._backends.sync import SyncStream

from . import network


class Backend(httpcore.SyncBackend):
    def __init__(self, family=None):
        self.family = family

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            sock = network.connect(host, port, timeout, family=self.family, local_address=local_address)
            try:
                for option in socket_options or ():
                    sock.setsockopt(*option)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return SyncStream(sock)
            except BaseException:
                sock.close()
                raise
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("TCP connection timed out") from exc
        except OSError as exc:
            raise httpcore.ConnectError("TCP connection failed") from exc


# The connection itself failed, or nothing came. The other idle ones probably died with it.
_LOST = (httpcore.NetworkError, httpcore.TimeoutException, httpcore.RemoteProtocolError)


class _LentStream:
    """The body of an answer. Its connection is free again only after the body was read to its end."""

    def __init__(self, stream, give_back):
        self._stream, self._give_back = stream, give_back
        self._read, self._fault = False, None

    def __iter__(self):
        try:
            yield from self._stream
        except _LOST as exc:
            self._fault = exc
            raise
        self._read = True

    def close(self):
        try:
            if close := getattr(self._stream, "close", None):
                close()
        finally:
            self._give_back(self._read, self._fault)


class OneCall(httpcore.ConnectionInterface):
    """Lend a pooled connection to one call at a time.

    The library puts parallel HTTP/2 calls of all threads on one connection, but takes the stream ID, packs
    the headers and collects the bytes to send without a lock. Two threads can then send broken frames, and a
    read timeout of one call ends every other call. With one call for each connection no state is shared."""

    def __init__(self, inner, lost):
        self._inner, self._lost = inner, lost
        # End of the last call. A connection that never carried one is not suspect.
        self._used = float("inf")
        self._lock = threading.Lock()
        self._busy = False
        # An answer that was not read to its end can still arrive, so this connection serves no other call.
        self._spent = False

    def _give_back(self, clean, fault=None):
        with self._lock:
            self._spent = self._spent or not clean
            self._busy = False
            self._used = time.monotonic()
            if isinstance(fault, _LOST):
                self._lost["at"] = self._used

    def _retired(self):
        """After a transport fault, the idle connections from before it serve no other call."""
        return self._spent or self._used <= self._lost["at"]

    def handle_request(self, request):
        with self._lock:
            if self._busy or self._retired():
                raise httpcore.ConnectionNotAvailable  # The pool looks for another one. Nothing was sent.
            self._busy = True
        try:
            response = self._inner.handle_request(request)
            response.stream = _LentStream(response.stream, self._give_back)
            return response
        except BaseException as exc:
            self._give_back(False, exc)
            raise

    def is_available(self):
        return not self._busy and not self._retired() and self._inner.is_available()

    def is_idle(self):
        return not self._busy and self._inner.is_idle()

    def has_expired(self):
        with self._lock:
            # The pool closes an expired connection a moment later. No call may take it in between.
            self._spent = self._spent or (not self._busy and (self._retired() or self._inner.has_expired()))
            return self._spent and not self._busy

    def is_closed(self):
        return self._inner.is_closed()

    def can_handle_request(self, origin):
        return self._inner.can_handle_request(origin)

    def close(self):
        self._inner.close()

    def info(self):
        return self._inner.info()


def one_call_each(pool):
    """Make a pool of the HTTP library lend each connection to one call at a time."""
    create, lost = pool.create_connection, {"at": 0.0}
    if (tls := pool._ssl_context) is not None and pool._http2:
        # The library sets this list again for each connection, while another thread can be reading it.
        tls.set_alpn_protocols(["http/1.1", "h2"])
        tls.set_alpn_protocols = lambda protocols: None
    pool.create_connection = lambda origin: OneCall(create(origin), lost)
