# SPDX-License-Identifier: 0BSD
import json
import socket
from http.client import HTTPResponse

import pytest
from provider_harness import Harness


@pytest.fixture
def gateway(tmp_path):
    server = Harness(tmp_path)
    try:
        yield server.server.server_address
    finally:
        server.stop()


@pytest.mark.parametrize(
    ("wire", "status"),
    [
        (b"POST /v1/responses BAD", 400),
        (b"POST /v1/responses HTTP/2.0", 505),
        (b"GET /" + b"x" * 65536, 414),
        (b"POST /v1/responses HTTP/1.1\r\n" + b"X: x\r\n" * 101, 431),
        (b"PATCH /v1/responses HTTP/1.1", 501),
        (b"HEAD /v1/responses HTTP/1.1", 501),
    ],
    ids=["version", "major", "target", "headers", "method", "head"],
)
def test_protocol_refusal(gateway, wire, status):
    method = wire.split(b" ", 1)[0].decode()
    with socket.create_connection(gateway, timeout=10) as sock:
        sock.sendall(wire + b"\r\n\r\n")
        with HTTPResponse(sock, method=method) as response:
            response.begin()
            assert response.status == status
            assert response.headers.get_content_type() == "application/json"
            assert response.headers["Connection"] == "close"
            body = response.read()
            if method == "HEAD":
                assert not body and int(response.headers["Content-Length"]) > 0
            else:
                assert len(body) == int(response.headers["Content-Length"])
                assert json.loads(body)["error"]["code"] == "invalid_http_request"


def test_invalid_version_on_head_sends_only_headers(gateway):
    with socket.create_connection(gateway, timeout=10) as sock:
        sock.sendall(b"HEAD /invalid BAD\r\n\r\n")
        with sock.makefile("rb") as stream:
            headers, separator, body = stream.read().partition(b"\r\n\r\n")
    assert headers.startswith(b"HTTP/1.")
    assert separator and b"application/json" in headers and not body
