# SPDX-License-Identifier: 0BSD
"""The transfer must use the configured proxy even when the target has a local bypass rule."""

import http.server
import json
import subprocess
import sys
import threading

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="lease-side download program")
def test_refused_connect_never_measures_as_zero_bandwidth():
    from dot_bridge import compute_download as download

    paths = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_CONNECT(self):
            paths.append(self.path)
            self.send_response(503)
            self.end_headers()

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Proxy) as server:
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            result = subprocess.check_output(
                [sys.executable, "-IB", "-c", download.GET, "https://127.0.0.1:1/", str(download.SIZE)],
                env={"HTTPS_PROXY": f"http://127.0.0.1:{server.server_port}", "NO_PROXY": "*"},
                timeout=10,
            )
        finally:
            server.shutdown()
            serving.join()
    sample = download.observation([0, json.loads(result)], download.DEFAULT_URL, 100)
    assert paths == ["127.0.0.1:1"] and sample["state"] == "unavailable" and sample["mb_s"] is None
