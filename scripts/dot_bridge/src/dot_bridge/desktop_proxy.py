# SPDX-License-Identifier: 0BSD
"""Loopback backend-api relay. One fixed origin, no redirect following, cookie jar or ambient auth."""

from __future__ import annotations

import gzip
import http.client
import io
import json
import re
import time
import zlib
from collections.abc import Callable, Iterable, Iterator
from http.server import BaseHTTPRequestHandler
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from .desktop_usage import dot_snapshot
from .errors import ValidationError
from .routes import TEMPLATES

PREFIX = TEMPLATES["relay"].removesuffix("*")
USAGE = TEMPLATES["usage"]
BLOCK = 64 * 1024
MAX_USAGE = 2 * 1024 * 1024
HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
# Only fixed route words may reach the log, including for future endpoints.
ROUTE_WORDS = frozenset({"wham", "usage", "models", "threads", "tasks", "plan_limit_history", "credits", "estimate"})


def upstream_base(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValidationError("Invalid desktop upstream URL.") from exc
    if (
        not host
        or parts.username is not None
        or parts.query
        or parts.fragment
        or port == 0
        or (parts.scheme != "https" and not (parts.scheme == "http" and host in ("127.0.0.1", "::1")))
    ):
        raise ValidationError(
            "The backend-api upstream requires HTTPS or loopback HTTP, without user info, query or fragment."
        )
    return url.rstrip("/")


def _headers(headers: http.client.HTTPMessage, omit: set[str]) -> Iterator[tuple[str, str]]:
    excluded = HOP | omit
    for value in headers.get_all("Connection", []):
        excluded.update(name.strip().lower() for name in value.split(","))
    for name, value in headers.items():
        if name.lower() not in excluded and "\r" not in value and "\n" not in value:
            yield name, value


class BadBody(ValueError):
    """Ambiguous or incomplete downstream request framing."""


def _body(handler: BaseHTTPRequestHandler, length: int, chunked: bool) -> Iterator[bytes]:
    stream = handler.rfile
    while True:
        if chunked:
            line = stream.readline(8193)
            size = line[:-2].split(b";", 1)[0]
            if not line.endswith(b"\r\n") or len(line) > 8192 or not re.fullmatch(rb"[0-9a-fA-F]{1,16}", size):
                raise BadBody
            length = int(size, 16)
            if not length:
                # Trailer fields are hop-local.
                http.client.parse_headers(stream)
                return
        while length:
            data = stream.read1(min(length, BLOCK))
            if not data:
                raise BadBody
            length -= len(data)
            yield data
        if not chunked:
            return
        if stream.read(2) != b"\r\n":
            raise BadBody


def _request(conn: http.client.HTTPConnection, handler: BaseHTTPRequestHandler, path: str, patch: bool) -> None:
    headers = handler.headers
    lengths = headers.get_all("Content-Length", [])
    transfers = headers.get_all("Transfer-Encoding", [])
    if transfers and (lengths or len(transfers) != 1 or transfers[0].lower() != "chunked"):
        raise BadBody
    if lengths and (len(lengths) != 1 or not re.fullmatch("[0-9]{1,19}", lengths[0])):
        raise BadBody
    length = int(lengths[0]) if lengths else 0
    conn.putrequest(handler.command, path, skip_accept_encoding=True)
    omit = {"host", "expect", "content-length"}
    if patch:
        omit.update(("accept-encoding", "if-none-match", "if-modified-since"))
        conn.putheader("Accept-Encoding", "identity")
    for key, value in _headers(headers, omit):
        conn.putheader(key, value)
    if transfers:
        conn.putheader("Transfer-Encoding", "chunked")
    elif lengths:
        conn.putheader("Content-Length", str(length))
    conn.endheaders(_body(handler, length, bool(transfers)), encode_chunked=bool(transfers))


def _usage(response: http.client.HTTPResponse, first_byte=None) -> dict[str, Any]:
    if response.status != 200:
        return {}
    if first_byte is None:
        data = response.read(MAX_USAGE + 1)
    else:
        data = response.read1(1)
        if data:
            first_byte()
            data += response.read(MAX_USAGE)
    if len(data) > MAX_USAGE:
        return {}
    if response.getheader("Content-Encoding", "").lower() == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(MAX_USAGE + 1)
    if len(data) > MAX_USAGE:
        return {}
    result = json.loads(data)
    return result if isinstance(result, dict) else {}


def _relay(handler: BaseHTTPRequestHandler, response: http.client.HTTPResponse, first_byte=None) -> None:
    handler.send_response_only(response.status)
    for key, value in _headers(response.headers, {"content-length"}):
        handler.send_header(key, value)
    empty = handler.command == "HEAD" or response.status in (204, 304)
    chunked = not empty and response.length is None and handler.request_version == "HTTP/1.1"
    if chunked:
        handler.send_header("Transfer-Encoding", "chunked")
    elif not empty and response.length is not None:
        handler.send_header("Content-Length", str(response.length))
    elif empty and (length := response.getheader("Content-Length", "")).isdigit():
        handler.send_header("Content-Length", length)
    handler.send_header("Connection", "close")
    handler.end_headers()
    if not empty:
        # read1 returns a short SSE event as soon as it arrives.
        while data := response.read1(BLOCK):
            if first_byte:
                first_byte()
                first_byte = None
            if chunked:
                data = f"{len(data):x}\r\n".encode() + data + b"\r\n"
            handler.wfile.write(data)
        if chunked:
            handler.wfile.write(b"0\r\n\r\n")


def forward(
    handler: BaseHTTPRequestHandler,
    base: str,
    quota: Callable[[], dict[str, Any]],
    log: Callable[[dict[str, Any]], None],
) -> None:
    import logging

    from . import network, rpc_log

    row = token = None
    started = time.monotonic()

    def first_byte():
        row["first_byte_ms"] = network.elapsed(started)

    handler.close_connection = True
    method = handler.command
    target = handler.path
    route = target.partition("?")[0]
    patch = method == "GET" and route == USAGE
    upstream: dict[str, Any] = {}
    status = 502
    responding = False
    metadata: Iterable[tuple[str, str]] = ()

    def reply(code: int, payload: dict) -> None:
        nonlocal status, responding
        body = json.dumps(payload).encode()
        status = code
        responding = True
        handler.send_response_only(status)
        for name, value in metadata:
            handler.send_header(name, value)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        if method != "HEAD":
            handler.wfile.write(body)

    def refuse(status: int, code: str, message: str) -> None:
        kind = "server_error" if status >= 500 else "invalid_request_error"
        reply(status, {"error": {"type": kind, "code": code, "message": message}})

    try:
        if not ip_address(handler.client_address[0]).is_loopback:
            return refuse(403, "loopback_required", "This relay accepts local connections only. Connect over loopback.")
        if handler.headers.get("Upgrade") or method == "CONNECT":
            return refuse(
                502,
                "unsupported_upgrade",
                "The relay cannot upgrade or tunnel this connection. Use a regular HTTP request.",
            )
        parts = urlsplit(base)
        connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        handler.connection.settimeout(600)
        conn = connection(parts.netloc, timeout=5 if patch else 20)
        # Preserve http.client TLS verification, host headers and streaming semantics.
        from .network import http_connection_socket

        conn._create_connection = http_connection_socket
        outgoing_path = parts.path + "/" + target[len(PREFIX) :]
        if rpc_log.logger.isEnabledFor(logging.DEBUG):
            row = rpc_log.request_record(outgoing_path.partition("?")[0], handler.headers)
            row["connect_timeout_s"] = conn.timeout
            token = network.observation.set(row)
        try:
            conn.connect()
            if row and parts.scheme == "https" and row.get("tcp_started") is not None:
                row["tls_ms"] = max(0, round(network.elapsed(row["tcp_started"]) - row["connect_ms"], 2))
            if conn.sock is not None and not patch:
                conn.sock.settimeout(600)
            _request(conn, handler, outgoing_path, patch)
            headers_start = time.monotonic()
            with conn.getresponse() as response:
                if row:
                    row.update(
                        status=response.status,
                        http_version=f"HTTP/{response.version // 10}.{response.version % 10}",
                        headers_ms=network.elapsed(headers_start),
                    )
                if not patch:
                    status = response.status
                    responding = True
                    return _relay(handler, response, first_byte if row else None)
                upstream = _usage(response, first_byte if row else None)
                if response.status == 200:
                    # Keep repeated fields including Set-Cookie, but drop validators and
                    # framing for the upstream representation once we replace the body.
                    metadata = _headers(
                        response.headers,
                        {
                            "content-type",
                            "content-length",
                            "content-encoding",
                            "content-range",
                            "cache-control",
                            "etag",
                            "last-modified",
                            "expires",
                            "digest",
                            "content-digest",
                            "content-md5",
                        },
                    )
        except BadBody:
            return refuse(
                400, "invalid_request_framing", "Invalid request framing. Correct the body length or transfer encoding."
            )
        except (OSError, http.client.HTTPException, ValueError, EOFError, RecursionError, zlib.error) as exc:
            if row:
                row["end"] = type(exc).__name__
            # Never include an exception string: it can contain the URL, headers, or body.
            if responding:
                return
            if not patch:
                return refuse(
                    502, "upstream_unavailable", "The backend-api upstream is unavailable. Try the request again."
                )
        finally:
            if token is not None:
                network.observation.reset(token)
                rpc_log.finish(row, started)
            conn.close()
        payload = dot_snapshot(upstream, quota(), int(time.time()))
        reply(200, payload)
    except OSError:
        # The client disconnected during a write. No second response is possible.
        return
    finally:
        template = PREFIX + "/".join(
            word if word in ROUTE_WORDS else "{id}" for word in route[len(PREFIX) :].split("/")
        )
        log(
            {
                "method": method if re.fullmatch("[A-Z]{1,16}", method) else "OTHER",
                "path": template,
                "status": status,
                "wall_ms": int((time.monotonic() - started) * 1000),
            }
        )
