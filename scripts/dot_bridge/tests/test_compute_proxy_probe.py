# SPDX-License-Identifier: 0BSD
import json
from test_compute_fleet import cloud  # noqa: F401


def test_probe_measures_the_configured_https_proxy_even_with_a_bypass_rule(tmp_path):
    import http.server
    import os
    import shutil
    import subprocess
    import sys
    import threading
    import pytest
    from dot_bridge import compute_network

    if not shutil.which("curl") or sys.platform != "linux":
        pytest.skip("lease-side curl")
    paths = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_CONNECT(self):
            paths.append(self.path)
            self.send_response(503)
            self.end_headers()

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Proxy) as server:
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        proxy = f"http://127.0.0.1:{server.server_port}"
        try:
            result = subprocess.check_output(
                [
                    sys.executable,
                    "-IB",
                    "-c",
                    compute_network.PROBE + '\nprint(json.dumps(probe_one("https://127.0.0.1:1/")))',
                ],
                env={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "HTTPS_PROXY": proxy, "NO_PROXY": "*"},
                timeout=10,
            )
        finally:
            server.shutdown()
            t.join()
    assert json.loads(result)[0] == "503" and paths == ["127.0.0.1:1"]


def test_fleet_check_uses_the_requested_endpoints_as_well_as_the_benchmark(cloud, monkeypatch):  # noqa: F811
    from dot_bridge import compute_calls
    from test_compute_fleet import GOOD

    url = "https://example.org/health"
    endpoints = []

    def check(manager, handle, argv, **options):
        web = json.loads(argv[-1])["web"]
        endpoints.extend(web.values())
        reply = {**GOOD, "web": dict.fromkeys(web, 204)}
        return {"exit_code": 0, "stdout": json.dumps(reply)}, 0

    monkeypatch.setattr(compute_calls, "run", check)
    report, code = cloud.up("sample", "--count", "1", "--over", "1", "--probe-url", url)
    assert endpoints == [url]
    assert code == 0 and report["given_out"] == ["sample-1"]
