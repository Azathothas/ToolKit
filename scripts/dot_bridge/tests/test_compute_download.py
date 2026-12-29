# SPDX-License-Identifier: 0BSD
import json
from test_compute_fleet import cloud  # noqa: F401

from dot_bridge import cli, compute_fleet_look as look


def test_download_option_measures_on_the_lease_and_keeps_the_rate(cloud, monkeypatch):  # noqa: F811
    name = cloud.lease("box")
    url = "https://example.org/sample"
    args = cli._build_parser().parse_args(["compute", "measure", name, "--download-url", url, "--json"])

    def execute(manager, row, argv, limit):
        assert url in argv
        result = dict(
            rounds=[1, 1],
            cpus=1,
            boot="a",
            download=[3, {"code": "200", "bytes": 1000000, "seconds": 0.2, "state": "complete"}],
        )
        return {"exit_code": 0, "stdout": json.dumps(result)}

    monkeypatch.setattr(look, "on_machine", execute)
    body, code = look.measure_command(cloud.manager, args)
    download = body["machines"][0]["download"]
    assert code == 0 and download["mb_s"] == 5.0
    assert cloud.manager.record(name)["compute"]["download_url"] == url


def test_lease_side_download_records_body_bytes_and_discards_error_pages(monkeypatch):
    import http.server
    import subprocess
    import sys
    import threading
    import pytest
    from dot_bridge import compute_download as download

    if sys.platform != "linux":
        pytest.skip("lease-side program")
    ranges = []

    class Source(http.server.BaseHTTPRequestHandler):
        status = 206

        def do_GET(self):
            ranges.append(self.headers["Range"])
            self.send_response(self.status)
            self.send_header("Content-Length", str(download.SIZE))
            self.send_header("Content-Range", f"bytes 0-{download.SIZE - 1}/{6 * download.SIZE}")
            self.end_headers()
            if self.status == 206:
                self.wfile.write(bytes(download.SIZE))

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Source) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for status in (206, 503):
                Source.status = status
                result = json.loads(
                    subprocess.check_output(
                        [
                            sys.executable,
                            "-IB",
                            "-c",
                            download.GET,
                            f"http://127.0.0.1:{server.server_port}/sample",
                            str(download.SIZE),
                        ],
                        env={},
                        timeout=12,
                    )
                )
                sample = download.observation([0, result], download.DEFAULT_URL, 120)
                assert sample["code"] == str(status)
                assert (
                    (sample["bytes"] == download.SIZE and sample["mb_s"] > 0)
                    if status == 206
                    else sample["mb_s"] is None
                )
        finally:
            server.shutdown()
            thread.join()
    assert ranges == ["bytes=0-999999"] * 2


def test_timer_charges_attempts_before_dispatch_across_restarts_and_url_changes(cloud):  # noqa: F811
    from dot_bridge import compute_download as download
    from concurrent.futures import ThreadPoolExecutor

    handle = cloud.lease("box")
    row = cloud.manager.record(handle)
    now = 90000

    def reserve(_):
        return download.reserve(cloud.manager, row, now)

    with ThreadPoolExecutor(4) as workers:
        attempts = list(workers.map(reserve, range(4)))
    assert sum(bool(a) for a in attempts) == 1
    look.change(cloud.manager, handle, lambda m: m.update(download_url="https://example.org/new"))
    assert not download.reserve(cloud.manager, row, now + 21599)
    assert sum(bool(download.reserve(cloud.manager, row, now + s)) for s in range(21600, 86400, 240)) == 3
    look.change(cloud.manager, handle, lambda m: m.update(quiet_until=now + 90000))
    assert not download.reserve(cloud.manager, row, now + 86400)


def test_download_history_deduplicates_each_look_and_expires(cloud):  # noqa: F811
    from dot_bridge import compute_download as download

    m = {}
    sample = dict(at=100, target="target", bytes=1000000, seconds=1, code="200", state="complete", mb_s=1.0)
    download.remember(m, sample, "boot", 105)
    download.remember(m, sample, "boot", 108)
    assert m["download_history"] == [dict(sample, boot="boot")]
    download.remember(m, {**sample, "at": 100000}, "new", 100000)
    assert len(m["download_history"]) == 1 and m["download_history"][0]["boot"] == "new"


def test_timer_returns_completed_download_through_next_observation(tmp_path):
    import os
    import subprocess
    import sys
    import pytest
    from dot_bridge import compute_download as download, compute_network as net

    if sys.platform != "linux":
        pytest.skip("lease-side timer")
    import fcntl

    url = "https://example.org/blob"
    source = (
        net.PROBE
        + download.TIMER
        + """
import threading
transfer_started = threading.Event()
def fetch_download(url):
    transfer_started.set()
    return time.monotonic(), dict(code="200", bytes=1000000, seconds=2, state="complete")
def probe_rounds(urls, count):
    if sys.argv[3]=="1" and not (Path.home()/"saw_first_download").exists():
        assert transfer_started.wait(1), "download was deferred until after the HEAD probes"
        (Path.home()/"saw_first_download").touch()
    return [(time.monotonic(), [["204", 10]])]
"""
        + net.TIMER_PROBE
        + '\nprint(json.dumps(globals().get("previous_download")))'
    )

    def visit(due):
        raw = subprocess.check_output(
            [sys.executable, "-IB", "-c", source, json.dumps(["https://example.org"]), url, str(due)],
            env={**os.environ, "HOME": str(tmp_path)},
            timeout=3,
        )
        with (tmp_path / ".cache/dot-bridge/network-probe").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        return json.loads(raw)

    assert visit(1) is None
    assert download.observation(visit(0), url, 100)["mb_s"] == 0.5
    assert visit(0) is None
    assert visit(1) is None  # A restored controller mistakenly authorizes another attempt.
    assert visit(0) is None
