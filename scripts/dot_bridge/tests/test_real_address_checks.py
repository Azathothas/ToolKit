# SPDX-License-Identifier: 0BSD
import io

import pytest

import test_real_addresses as checks


def test_checksum_list_refuses_duplicate_normalized_name(monkeypatch):
    from contextlib import nullcontext

    expected = "a" * 64
    data = f"{'b' * 64}  item\n{expected} *item\n".encode()
    monkeypatch.setattr(checks, "fetch", lambda url: nullcontext(io.BytesIO(data)))
    with pytest.raises(AssertionError, match="Duplicate checksum name"):
        checks.test_guest_checksums("https://example.invalid/SHA256SUMS", {"item": expected})


@pytest.mark.parametrize("method", ["HEAD", "GET"])
def test_guest_probe_refuses_redirect_before_following(method):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    visited = []

    class Redirect(BaseHTTPRequestHandler):
        def do_HEAD(self):
            visited.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/other")
            self.end_headers()

        do_GET = do_HEAD

    with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with pytest.raises(pytest.fail.Exception, match="HTTP 302"):
                url = f"http://127.0.0.1:{server.server_port}/first"
                if method == "HEAD":
                    checks.test_network_head(url)
                else:
                    checks.test_guest_connectivity(url, redirects=False)
        finally:
            server.shutdown()
            thread.join()
    assert visited == ["/first"]
