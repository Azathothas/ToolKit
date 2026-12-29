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


def test_custom_fleet_check_uses_the_bounded_head_probe(cloud, monkeypatch, tmp_path):  # noqa: F811
    import os
    import subprocess
    import sys
    from dot_bridge import compute_calls
    from test_compute_fleet import GOOD

    observed = []
    url = "https://example.invalid/health"

    def check(manager, handle, argv, **options):
        # Exercise selection of the HTTP client without opening a socket.
        prefix = """
import os, sys, urllib.request, subprocess
from types import SimpleNamespace
# A guest has all of these, a PC with Windows does not. This test is about the choice of the HTTP client.
sys.modules["resource"] = SimpleNamespace()
for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
    vars(os).setdefault(flag, 0)
def curl(argv, **kwargs):
    assert "--head" in argv and "--location" not in argv
    return SimpleNamespace(stdout=b"204 200 0.05", returncode=0)
subprocess.run = curl
class OtherClient:
    status = 418
urllib.request.urlopen = lambda *a, **k: OtherClient()
"""
        source = (
            prefix
            + argv[3].split('out={"missing"')[0]
            + '\nrun_request=curl\nprint(json.dumps(web(next(iter(asked["web"].values())))))'
        )
        # An empty home: a quiet mark of the real one would forbid the request.
        env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
        status = json.loads(subprocess.check_output([sys.executable, "-IB", "-c", source, argv[4]], env=env))
        observed.append(status)
        return {"exit_code": 0, "stdout": json.dumps({**GOOD, "web": {"probe_1": status}})}, 0

    monkeypatch.setattr(compute_calls, "run", check)
    report, code = cloud.up("sample", "--count", "1", "--over", "1", "--probe-url", url)
    assert code == 0 and observed == [204]


def test_scheduling_delay_before_curl_does_not_count_as_https_time(monkeypatch):
    import time
    from types import SimpleNamespace
    from dot_bridge import compute_network

    guest = {}
    exec(compute_network.PROBE, guest)
    elapsed = 100.0

    def execute(argv, **options):
        nonlocal elapsed
        elapsed += 5
        fmt = argv[argv.index("--write-out") + 1]
        output = fmt.replace("%{http_code}", "200").replace("%{http_connect}", "200").replace("%{time_total}", "0.050")
        return SimpleNamespace(stdout=output.encode(), returncode=0)

    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    monkeypatch.setitem(guest, "run_request", execute)
    assert guest["probe_one"](compute_network.DEFAULT[0]) == ["200", 50]


def test_outer_process_timeout_supplies_no_curl_outcome(monkeypatch):
    import subprocess
    from dot_bridge import compute_network

    guest = {}
    exec(compute_network.PROBE, guest)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("curl", 7)

    monkeypatch.setitem(guest, "run_request", timeout)
    assert guest["probe_one"](compute_network.DEFAULT[0])[0] == "unavailable"


def test_custom_readiness_check_keeps_transport_diagnostics_private(cloud, monkeypatch):  # noqa: F811
    from dot_bridge import compute_calls, compute_fleet_look as look
    from dot_bridge.errors import BridgeError

    handle = cloud.lease("sample")
    marker = "fixture-private-object"
    url = look.network.DEFAULT[0] + marker

    for raised in (False, True):

        def run(*args, **kwargs):
            if raised:
                raise BridgeError("not confirmed: " + url, code="env_bad_response")
            return {"transport_failure": True, "detail": "not confirmed: " + url}, 1

        monkeypatch.setattr(compute_calls, "run", run)
        result = look.check(cloud.manager, handle, [], urls=[url])
        assert not result["ok"] and marker not in json.dumps(result)
        assert "compute check" in result["faults"][0]
