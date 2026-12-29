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
