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
        size = download.SIZE

        def do_GET(self):
            ranges.append(self.headers["Range"])
            self.send_response(self.status)
            self.send_header("Content-Length", str(self.size))
            self.send_header("Content-Range", f"bytes 0-{download.SIZE - 1}/{6 * download.SIZE}")
            self.end_headers()
            if self.status < 300:
                self.wfile.write(bytes(self.size))

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Source) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for status, size in ((206, download.SIZE), (200, 256000), (503, download.SIZE)):
                Source.status, Source.size = status, size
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
                assert (sample["bytes"] == size and sample["mb_s"] > 0) if status < 300 else sample["mb_s"] is None
        finally:
            server.shutdown()
            thread.join()
    assert ranges == ["bytes=0-999999"] * 3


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


def test_three_of_46_can_be_slow_without_losing_requests():
    from dot_bridge import compute_download as download

    rates = [0, 0.5, 1] + [5] * 43

    def sample(stamp, rate):
        return dict(
            at=stamp, mb_s=rate, target="x", boot="a", code="200", state="body_timeout" if rate == 0 else "complete"
        )

    histories = {i: [sample(100, r)] for i, r in enumerate(rates)}
    for i in histories:
        marked = download.compare(i, histories, {})
        assert download.fault(marked, 120) is None
    for i, r in enumerate(rates):
        histories[i].append(sample(700, r))
    for i in histories:
        marked = download.compare(i, histories, {})
        assert marked[-1]["comparison"]["median_mb_s"] == 5
        fault = download.fault(marked, 730)
        assert bool(fault) == (i < 3)
        if fault:
            assert fault["since"] == 100 and fault["looks"] == 2


def test_download_uses_same_target_daily_peers_once_each_and_clears_on_recovery():
    from dot_bridge import compute_download as download

    def s(t, r, target="blob"):
        return dict(at=t, mb_s=r, target=target, boot="a", state="complete")

    histories = {
        "bad": [s(601, 1), s(1201, 1)],
        "one": [s(20, 5)] * 15,
        "two": [s(30, 7)],
        "other": [s(40, 90, "other")],
    }
    result = download.compare("bad", histories, {})
    assert result[-1]["comparison"] == {"median_mb_s": 5, "machines": 3, "scope": "day"}
    assert download.fault(result, 1250) is None
    histories["bad"].append(s(1501, 6))
    assert not download.fault(download.compare("bad", histories, {}), 1550)
    assert not download.fault(result, 90000)


def test_outage_boundary_includes_the_machine_being_judged():
    from dot_bridge.compute_fitness import controls

    def row(code):
        return {"at": 100, "targets": {"a": [code, 20], "b": ["204", 20]}}

    # Two failures in five can identify an individual. Three in seven have a healthy majority but exceed 40%.
    assert controls("a", row("503"), [[row(c)] for c in ["503", "204", "204", "204"]])[0]
    assert not controls("a", row("503"), [[row(c)] for c in ["503", "503", "204", "204", "204", "204"]])[0]


def test_same_call_controls_precede_daily_speed_and_failed_downloads_exclude_a_look():
    from dot_bridge import compute_download as download

    def s(at, rate):
        return dict(at=at, mb_s=rate, target="blob", boot="a", state="complete" if rate is not None else "unavailable")

    speeds = {"bad": s(1000, 1), "fast": s(980, 5), "other": s(990, 5)}
    histories = {k: [s(100, 0.1), v] for k, v in speeds.items()}
    row = download.compare("bad", histories, speeds)[-1]
    assert row["comparison"] == {"scope": "call", "machines": 3, "median_mb_s": 5}
    speeds["fast"], speeds["other"] = s(1000, None), s(1000, None)
    [row] = download.compare("bad", {k: [v] for k, v in speeds.items()}, speeds)
    assert row["comparison"]["outage"] and not download.fault([row], 1000)


def test_two_failed_looks_count_at_three_percent_over_ten_minutes():
    from dot_bridge.compute_fitness import burst

    for number, expected in ((101, False), (100, True), (99, True)):
        rows = [{"at": t, "targets": dict.fromkeys(range(number)), "boot": "a"} for t in (100, 700)]
        hits = [dict(at=t, target="x", code="503", ms=50, peer=True) for t in (100, 700) for _ in range(3)]
        assert bool(burst(rows, hits)) == expected


def test_download_verdict_reaches_cli_reports_mcp_doctor_and_events(cloud, monkeypatch):  # noqa: F811
    import time
    from dot_bridge import compute_autostart, compute_lifecycle, compute_machine, compute_top, events, mcp_compute

    names = ("first", "second", "third", "fourth")
    handles = []
    for name in names:
        key = cloud.lease(name)
        row = cloud.manager.record(key)
        row["create_at"] = time.time()
        cloud.manager._store(key, row)
        handles.append(key)
    ages = [30, 2]

    def execute(manager, row, argv, limit):
        seconds = 1 if row["compute"]["alias"] == "first" else 0.2
        result = dict(
            rounds=[1, 1],
            cpus=1,
            boot="b",
            download=[ages[0], dict(code="200", bytes=1000000, seconds=seconds, state="complete")],
        )
        return {"exit_code": 0, "stdout": json.dumps(result)}

    monkeypatch.setattr(look, "on_machine", execute)
    args = cli._build_parser().parse_args(["compute", "measure", *names, "--json"])
    first, _ = look.measure_command(cloud.manager, args)
    assert first["machines"][0]["unfit"] is None
    ages.pop(0)
    report, _ = look.measure_command(cloud.manager, args)
    measured = report["machines"][0]
    assert measured["download"]["comparison"]["median_mb_s"] == 5
    assert "1.00 MB/s" in look.measure_table(report)
    handle = handles[0]
    source = cloud.manager.record(handle)
    lease = compute_lifecycle.projection(cloud.home, handle, source)
    assert lease["download"]["mb_s"] == 1 and lease["unfit"]["causes"]["download"]["looks"] == 2
    assert "1.00 MB/s" in compute_machine.table(
        {"resources": [{"kind": "lease", "name": "first", "state": "running", "compute": lease}], "errors": {}}
    )
    top = compute_top.machine(cloud.home, "test", handle, source, time.time())
    assert "1.00 MB/s" in " ".join(compute_top.cells(top))
    view = mcp_compute.compact(lease, 0, http=True)
    assert view["download"]["comparison"]["median_mb_s"] == 5 and view["unfit"]["causes"]["download"]["mb_s"] == 1
    monkeypatch.setattr(compute_autostart, "leases", lambda home: cloud.manager.records())
    assert "1.00 MB/s" in compute_autostart.timer_health(cloud.home)["unfit"][0]
    check, _ = look.check_command(
        cloud.manager, cli._build_parser().parse_args(["compute", "check", "first", "--json"])
    )
    assert check["machines"][0]["download"]["mb_s"] == 1
    [alarm] = [r for r in events.read(cloud.home, None, fitness=True) if r["kind"] == "machine.unfit"]
    assert alarm["download"]["mb_s"] == 1 and alarm["download"]["median_mb_s"] == 5


def test_historical_fast_peers_cannot_identify_the_lease_during_an_endpoint_slowdown():
    from dot_bridge import compute_download as download

    def samples(times, rate):
        return [dict(at=t, mb_s=rate, target="blob", boot="b", state="complete") for t in times]

    histories = {"subject": samples([500, 800], 1), "peer1": samples([100], 5), "peer2": samples([100], 5)}
    compared = download.compare("subject", histories, {})
    assert compared[-1]["comparison"]["median_mb_s"] == 5
    assert download.fault(compared, 810) is None


def test_backward_controller_clock_defers_to_the_guest_download_budget(cloud):  # noqa: F811
    from dot_bridge import compute_download as download

    handle = cloud.lease("box")
    row = cloud.manager.record(handle)
    assert download.reserve(cloud.manager, row, 200000)
    row = cloud.manager.record(handle)
    assert download.reserve(cloud.manager, row, 100000)
    assert not download.reserve(cloud.manager, row, 100001)


def test_delayed_members_of_one_call_cannot_turn_daily_rates_into_live_controls():
    from dot_bridge import compute_download as download

    def sample(at, rate):
        return dict(at=at, mb_s=rate, target="blob", boot="b", state="complete")

    samples = {"subject": sample(1000, 1), "earlier": sample(900, 5), "first": sample(800, 5)}
    result = download.compare("subject", {k: [v] for k, v in samples.items()}, samples)
    assert result[0]["comparison"] == {"scope": "day", "median_mb_s": 5, "machines": 3}


def test_late_download_reply_is_historical_even_in_the_same_call():
    from dot_bridge import compute_download as download

    samples = {
        n: dict(at=200, mb_s=rate, timing_error_s=uncertainty, target="blob", boot="b", state="complete")
        for n, rate, uncertainty in (("subject", 1, 60), ("peer-a", 5, 1), ("peer-b", 5, 1))
    }
    [result] = download.compare("subject", {n: [s] for n, s in samples.items()}, samples)
    assert result["comparison"]["scope"] == "day"


def test_explicit_busy_looks_preserve_rates_without_declaring_the_lease_slow(cloud, monkeypatch):  # noqa: F811
    names = ("busy", "peer-a", "peer-b")
    for name in names:
        cloud.lease(name)
    age = 20

    def execute(manager, row, argv, limit):
        busy = row["compute"]["alias"] == "busy"
        data = dict(
            boot="b",
            cpus=1,
            load=2 if busy else 0,
            rounds=[1, 1],
            download=[age, dict(code="200", bytes=1000000, seconds=1 if busy else 0.2, state="complete")],
            probes=[[age, [["503", 5000] if busy else ["200", 50]] * 2]],
        )
        return {"exit_code": 0, "stdout": json.dumps(data)}

    monkeypatch.setattr(look, "on_machine", execute)
    args = cli._build_parser().parse_args(["compute", "measure", *names, "--json"])
    look.measure_command(cloud.manager, args)
    age = 1
    report, code = look.measure_command(cloud.manager, args)
    subject = report["machines"][0]
    assert code == 0 and subject["download"]["mb_s"] == 1 and subject["network"]["failed"] == 2
    assert subject["unfit"] is None


def test_startup_measurements_show_rates_without_counting_as_slow_controls(cloud, monkeypatch):  # noqa: F811
    import time

    names = ["new", "peer-a", "peer-b", "peer-c"]
    for name in names:
        key = cloud.lease(name)
        if name == "new":
            look.change(cloud.manager, key, lambda m: m.update(admitted_at=time.time() - 20))
    age = 15

    def execute(manager, row, argv, limit):
        new = row["compute"]["alias"] == "new"
        seconds = 5 if new else 1
        speed = dict(
            rounds=[seconds, seconds],
            cpu="cpu",
            cpus=1,
            boot="b",
            download=[age, dict(code="200", bytes=1000000, seconds=1 if new else 0.2, state="complete")],
        )
        return {"exit_code": 0, "stdout": json.dumps(speed)}

    monkeypatch.setattr(look, "on_machine", execute)
    args = cli._build_parser().parse_args(["compute", "measure", *names, "--json"])
    look.measure_command(cloud.manager, args)
    age = 1
    results, code = look.measure_command(cloud.manager, args)
    new = results["machines"][0]
    assert code == 0 and new["seconds"] == 5 and new["download"]["mb_s"] == 1
    assert new["ratio"] is None and new["unfit"] is None


def test_default_samples_a_locked_package_and_upgrades_saved_default():
    from pathlib import Path
    import tomllib
    from dot_bridge import compute_download as download

    lock = tomllib.loads((Path(__file__).resolve().parents[1] / "uv.lock").read_text("utf-8"))
    assert any(
        file["url"] == download.target(None) and file["size"] >= download.SIZE
        for package in lock["package"]
        for file in package.get("wheels", [])
    )
    old = "https://speed.cloudflare.com/__down?bytes=1000000"
    assert download.target(old) == download.DEFAULT_URL
    sample = dict(at=100, boot="b", target=download.compute_network.target_id(download.DEFAULT_URL), mb_s=5)
    assert download.latest({"download_url": old, "download_history": [sample]}, 101, "b")["mb_s"] == 5


def test_proxy_range_and_mirror_evidence():
    import http.server
    import subprocess
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import pytest
    from dot_bridge import compute_download as download

    if sys.platform != "linux":
        pytest.skip("lease-side program")
    ranges = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_CONNECT(self):
            self.send_error(403)

        def do_GET(self):
            ranges.append(self.headers.get("Range"))
            if self.path.endswith("/refused"):
                self.send_error(416)
                return
            self.send_response(206)
            start = 1 if self.path.endswith("/shifted") else 0
            size = download.SIZE
            self.send_header("Content-Range", f"bytes {start}-{start + size - 1}/{2 * size}")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            try:
                self.wfile.write(bytes(size))
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
        proxy = f"http://127.0.0.1:{server.server_port}"

        def fetch(path, scheme="http"):
            raw = subprocess.check_output(
                [sys.executable, "-IB", "-c", download.GET, f"{scheme}://mirror.invalid/{path}", str(download.SIZE)],
                env={"http_proxy": proxy, "https_proxy": proxy},
                timeout=12,
            )
            return download.observation([0, json.loads(raw)], download.DEFAULT_URL, 10)

        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with ThreadPoolExecutor(18) as pool:
                samples = list(pool.map(fetch, ["sample"] * 18))
            assert ranges == ["bytes=0-999999"] * 18
            assert sum(sample["bytes"] for sample in samples) == 18_000_000
            assert fetch("refused")["code"] == "416"
            assert fetch("sample", "https")["mb_s"] is None
            bad = fetch("shifted")
            assert bad["state"] == "wrong_size" and bad["mb_s"] is None
        finally:
            server.shutdown()
            thread.join()
    assert fetch("offline")["mb_s"] is None


def test_shared_outage_does_not_erase_a_separate_host_fault(cloud):  # noqa: F811
    import time
    from dot_bridge import compute_fitness, compute_network

    handles = [cloud.lease(f"work-{i}") for i in range(4)]
    shared = set(range(48, 54))
    for index, separate in enumerate((set(range(12, 24)), set(range(63, 75)), set())):
        now = time.time()
        boot = f"boot-{index}"
        for handle in handles:
            bad = shared | separate if handle == handles[0] else shared
            rows = []
            for i in range(108):
                second = i * 80 / 107
                rows.append({"at": now - 80 + second, "targets": {"a": ["503" if int(second) in bad else "200", 20]}})

            def save(member):
                member["speed"] = {"at": now, "boot": boot}
                compute_network.remember(member, rows, boot, now)

            look.change(cloud.manager, handle, save)
        verdicts = compute_fitness.assess(cloud.manager, cloud.manager.records(), now=now)
        assert bool(verdicts[handles[0]]) == bool(separate)
        assert all(verdicts[h] is None for h in handles[1:])


def test_separate_incident_needs_peer_samples_inside_the_clean_interval():
    from dot_bridge import compute_network as net, compute_network_trials as trials

    def sample(subject=False, missed_prefix=False):
        rows = []
        for i in range(108):
            sec = i * 80 / 107
            targets = {"other": ["200", 20]}
            if not missed_prefix or sec > 45:
                bad = 48 <= sec < 53 or subject and 12 <= sec < 24
                targets["a"] = ["503" if bad else "200", 20]
            rows.append(dict(at=1000 + sec, targets=targets))
        record = {}
        trials.remember(record, rows, "boot", 1080, measurement=True)
        return trials.Series(record["network_measurements"], "boot", 1080, max_rounds=net.MEASURE_REQUESTS)

    peers = [sample(), sample(missed_prefix=True), sample(missed_prefix=True)]
    assert trials.evaluate(sample(subject=True), peers, 1080, measurement=True) is None
