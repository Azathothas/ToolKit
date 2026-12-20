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
