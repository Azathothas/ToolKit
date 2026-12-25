# SPDX-License-Identifier: 0BSD
"""Socket racing shared by the synchronous HTTP and WebSocket transports."""

import errno
import logging
import selectors
import socket
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

import httpcore
from httpcore._backends.sync import SyncStream

from .registry import process

FAMILY = {"auto": socket.AF_UNSPEC, "4": socket.AF_INET, "6": socket.AF_INET6}
_preferred = {}
_lock = threading.Lock()
observation = ContextVar("network_observation", default=None)
attach_phase = ContextVar("attach_phase", default=None)


@lru_cache(maxsize=4)
def _warn_setting(key, fallback):
    logging.getLogger(__name__).warning("Invalid %s. Using %s.", key, fallback)


def setting(key, allowed, default, value=None):
    value = (value if value is not None else process.get(key) or "").strip().lower() or default
    if value not in allowed:
        _warn_setting(key, default)
        return default
    return value


def address_family():
    return setting("DOT_BRIDGE_ADDRESS_FAMILY", (*FAMILY, "system"), "auto")


def progress(phase, **fields):
    for row in (observation.get(), attach_phase.get()):
        if row is not None:
            row.update(phase=phase, **fields)


class _ConnectTimeout(TimeoutError):
    """A socket or WebSocket connection timed out."""


@contextmanager
def _connection_timeout():
    try:
        yield
    except TimeoutError as exc:
        raise _ConnectTimeout(str(exc)) from exc


def failure(exc, phase="request"):
    """Recover transport evidence through client, strategy and pool wrappers."""
    import httpx

    seen = set()
    while isinstance(exc, BaseException) and id(exc) not in seen:
        seen.add(id(exc))
        details = getattr(exc, "details", {}) or {}
        if details.get("fault_code") == "upstream_unreachable":
            return {
                "fault_code": "upstream_unreachable",
                "upstream": "network",
                "phase": details.get("phase") or phase,
                **{k: details[k] for k in ("address_family", "connect_ms", "remote_turn_created") if k in details},
            }
        if isinstance(exc, (httpcore.PoolTimeout, httpx.PoolTimeout)):
            # Waiting for a free client slot is local, even inside a transport wrapper.
            return {}
        if isinstance(
            exc,
            (
                socket.gaierror,
                ConnectionRefusedError,
                _ConnectTimeout,
                httpcore.ConnectTimeout,
                httpx.ConnectError,
                httpx.ConnectTimeout,
            ),
        ):
            phase = "connect"
        elif isinstance(exc, (httpcore.ReadTimeout, httpx.ReadError, httpx.ReadTimeout)):
            phase = "read"
        elif isinstance(exc, (httpcore.WriteTimeout, httpx.WriteError, httpx.WriteTimeout)):
            phase = "write"
        elif not isinstance(
            exc, (ConnectionError, httpx.TransportError, httpcore.NetworkError, httpcore.TimeoutException)
        ):
            exc = exc.__cause__
            continue
        return dict(fault_code="upstream_unreachable", upstream="network", phase=phase)
    return {}


def elapsed(start):
    return round((time.monotonic() - start) * 1000, 2)


def connect(host, port, timeout, *, family=None, local_address=None):
    mode = address_family()
    if family is None and mode == "system":
        start = time.monotonic()
        progress("connect")
        try:
            sock = socket.create_connection((host, port), timeout, (local_address, 0) if local_address else None)
        finally:
            progress("connect", native_connect_ms=elapsed(start))
        progress("headers", address_family="6" if sock.family == socket.AF_INET6 else "4")
        return sock
    family = FAMILY[mode] if family is None else family
    start = time.monotonic()
    end = start + timeout if timeout is not None else float("inf")
    progress("connect")
    try:
        infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
    finally:
        progress("connect", dns_ms=elapsed(start))
    number = {socket.AF_INET: "4", socket.AF_INET6: "6"}
    with _lock:
        first, expiry = _preferred.get(host, (socket.AF_INET6, 0))
    if expiry <= start:
        first = socket.AF_INET6
    unique = list(dict.fromkeys((af, addr) for af, _, _, _, addr in infos if af in number))
    groups = [[v for v in unique if (v[0] == first) == match] for match in (True, False)]
    addresses = [group[i] for i in range(max(map(len, groups))) for group in groups if i < len(group)]
    pending = {}
    delay_until = 0
    last_error = OSError("No usable TCP address")
    attempts = []
    tcp_start = time.monotonic()

    def won(sock):
        with _lock:
            if family == socket.AF_UNSPEC:
                if host not in _preferred and len(_preferred) >= 1024:
                    _preferred.pop(next(iter(_preferred)))
                previous, expires = _preferred.get(host, (None, 0))
                now = time.monotonic()
                if previous != sock.family or expires <= now:
                    _preferred[host] = sock.family, now + 600
        sock.settimeout(timeout)
        progress("headers", address_family=number[sock.family], connect_ms=elapsed(tcp_start))
        pending.pop(sock)
        return sock

    progress("connect", tcp_started=tcp_start)
    with selectors.DefaultSelector() as selector:
        try:
            while addresses or pending:
                now = time.monotonic()
                if now >= end:
                    raise TimeoutError("TCP connection deadline expired")
                if addresses and (not pending or now >= delay_until):
                    af, addr = addresses.pop(0)
                    sock = None
                    attempt = {"family": number[af], "address": addr[0], "ms": None}
                    attempts.append(attempt)
                    progress("connect", address_family=number[af], addresses=attempts)
                    try:
                        sock = socket.socket(af, socket.SOCK_STREAM)
                        pending[sock] = (now, attempt)
                        sock.setblocking(False)
                        if local_address:
                            sock.bind((local_address, 0))
                        code = sock.connect_ex(addr)
                        if code in (0, errno.EISCONN):
                            attempt["ms"] = elapsed(now)
                            return won(sock)
                        if code not in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR, 10035):
                            raise OSError(code, "TCP connection failed")
                        selector.register(sock, selectors.EVENT_WRITE)
                        delay_until = now + 0.25
                    except OSError as exc:
                        last_error = exc
                        if sock is not None:
                            pending.pop(sock, None)
                            sock.close()
                        attempt.update(ms=elapsed(now), result="failed")
                        delay_until = 0
                    continue
                until = min(end, delay_until) if addresses else end
                wait = None if until == float("inf") else max(0, until - now)
                for key, _ in selector.select(wait):
                    sock = key.fileobj
                    selector.unregister(sock)
                    began, attempt = pending[sock]
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    attempt["ms"] = elapsed(began)
                    if not code:
                        return won(sock)
                    attempt["result"] = "failed"
                    last_error = OSError(code, "TCP connection failed")
                    pending.pop(sock)
                    sock.close()
                    delay_until = 0
            raise last_error
        except OSError:
            with _lock:
                if family == socket.AF_UNSPEC:
                    _preferred.pop(host, None)
            raise
        finally:
            if observation.get() is not None and observation.get().get("phase") == "connect":
                progress("connect", connect_ms=elapsed(tcp_start))
            for sock, (began, attempt) in pending.items():
                attempt.update(ms=elapsed(began), result="closed")
                sock.close()


def http_connection_socket(address, timeout, source_address=None):
    with _connection_timeout():
        return connect(*address, timeout, local_address=source_address[0] if source_address else None)


class Backend(httpcore.SyncBackend):
    def __init__(self, family=None):
        self.family = family

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            sock = connect(host, port, timeout, family=self.family, local_address=local_address)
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


@_connection_timeout()
def websocket(url, **kwargs):
    from websockets.sync.client import connect as ws_connect
    from websockets.sync.client import get_proxy
    from websockets.uri import parse_uri

    uri = parse_uri(url)
    if address_family() == "system":
        return ws_connect(url, **kwargs)
    proxy = kwargs.pop("proxy", True)
    if proxy is True:
        from urllib.request import getproxies, proxy_bypass

        proxy = get_proxy(uri)
        if not proxy and not proxy_bypass(f"{uri.host}:{uri.port}"):
            proxy = getproxies().get("all")
    if proxy:
        # Keep the library's CONNECT / SOCKS negotiation, credentials, destination DNS
        # policy and TLS verification. Pin only its local TCP hop to the winning address.
        from urllib.parse import urlsplit, urlunsplit

        from websockets.proxy import parse_proxy

        parsed = parse_proxy(proxy)
        started = time.monotonic()
        timeout = kwargs.pop("open_timeout", 15)
        with connect(parsed.host, parsed.port, timeout) as probe:
            address = probe.getpeername()[0]
        parts = urlsplit(proxy)
        authority = parts.netloc.rpartition("@")[0]
        host = f"[{address}]" if ":" in address else address
        proxy = urlunsplit(parts._replace(netloc=(authority + "@" if authority else "") + f"{host}:{parsed.port}"))
        if parsed.scheme == "https":
            kwargs.setdefault("proxy_server_hostname", parsed.host)
        return ws_connect(url, proxy=proxy, open_timeout=max(0, timeout - (time.monotonic() - started)), **kwargs)
    started = time.monotonic()
    timeout = kwargs.pop("open_timeout", 15)
    sock = connect(uri.host, uri.port, timeout)
    try:
        return ws_connect(
            url, sock=sock, proxy=None, open_timeout=max(0, timeout - (time.monotonic() - started)), **kwargs
        )
    except BaseException:
        sock.close()
        raise


async def async_websocket(connector, url, *, open_timeout, **kwargs):
    """Use the same TCP race for the app-server's direct WebSocket relay."""
    with _connection_timeout():
        return await _async_websocket(connector, url, open_timeout=open_timeout, **kwargs)


async def _async_websocket(connector, url, *, open_timeout, **kwargs):
    import asyncio

    from websockets.uri import parse_uri

    if address_family() == "system":
        return await connector(url, open_timeout=open_timeout, **kwargs)
    uri = parse_uri(url)
    started = time.monotonic()
    task = asyncio.create_task(asyncio.to_thread(connect, uri.host, uri.port, open_timeout))
    try:
        sock = await asyncio.shield(task)
    except asyncio.CancelledError:

        def close_late(result):
            if not result.cancelled() and result.exception() is None:
                result.result().close()

        task.add_done_callback(close_late)
        raise
    try:
        sock.setblocking(False)
        remaining = max(0, open_timeout - (time.monotonic() - started))
        return await connector(url, sock=sock, open_timeout=remaining, **kwargs)
    except BaseException:
        sock.close()
        raise
