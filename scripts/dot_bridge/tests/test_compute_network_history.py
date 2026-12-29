# SPDX-License-Identifier: 0BSD
from dot_bridge import compute_network as network


def test_faster_resource_visits_do_not_multiply_https_requests(monkeypatch):
    import json
    import time
    from types import SimpleNamespace
    from dot_bridge import compute_machine, compute_maintenance
    from test_machine_report import SEEN

    calls = []

    def execute(env, argv, **kwargs):
        calls.append(argv)
        return {"stdout": json.dumps(SEEN), "exit_code": 0}

    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    row = {"environment_id": "env", "compute": {"last_network_probe": time.time() - 60}}
    compute_machine.look(manager, row)
    assert len(calls) == 1 and "http_connect" not in calls[0][3]
    row["compute"]["last_network_probe"] = time.time() - compute_machine.OBSERVE_S
    compute_machine.look(manager, row)
    assert len(calls) == 2 and "http_connect" in calls[1][3]


def test_keep_daily_counts_without_a_day_of_requests_in_the_shared_lease_list():
    now = 48 * 3600
    member = {}
    for stamp in range(now - 86400 + 240, now + 1, 240):
        row = {"at": stamp, "targets": {"a": ["204", 20], "b": ["503", 5000]}}
        network.remember(member, [row], "boot", stamp)
    assert len(member["network_history"]) <= 8
    day = network.day_report(member, now)
    assert day["asked"] == 720 and day["failed"] == day["slow"] == 360 and day["worst_ms"] == 5000
    assert day["codes"] == {"204": 360, "503": 360}
    assert network.day_report(member, now + 90000) is None


def test_status_explains_an_intermittent_network_after_the_alarm_expires(tmp_path):
    import time
    from dot_bridge import compute_lifecycle, mcp_compute
    from dot_bridge.compute_draft import SCHEMA

    now = time.time()
    member = {"schema": SCHEMA, "alias": "box", "speed": {"boot": "a", "at": now - 7200}}
    network.remember(member, [{"at": now - 7200, "targets": {"a": ["503", 5001], "b": ["204", 20]}}], "a", now - 7200)
    row = {"state": "running", "mode": "draft", "compute": member}
    report = compute_lifecycle.projection(tmp_path, "env-" + "1" * 32, row)
    assert report["network_day"]["asked"] == 2 and report["network_day"]["failed"] == 1
    assert report["network_day"]["codes"] == {"503": 1, "204": 1}
    assert "unfit" not in report
    report["network_day"]["private"] = "omit"
    projected = mcp_compute.compact(report, 0, http=True)["network_day"]
    assert projected["slow"] == 1 and "private" not in projected


def test_guest_cpu_saturation_marks_background_samples_at_collection(monkeypatch):
    from types import SimpleNamespace
    import json
    from dot_bridge import compute_download as dl

    guest = {}
    exec(network.PROBE + dl.REMOTE, guest)
    guest["probe_quiet"] = lambda: False
    guest["probe_one"] = lambda url: ["503", 5000]
    # cgroup accounting consumed four processor-seconds per second in each transfer.
    samples = iter([(0, 0, 4), (5, 20, 4), (10, 20, 4), (11, 24, 4)])
    guest["cpu_snapshot"] = lambda: next(samples)
    urls = network.DEFAULT[:1]
    [row] = network.observations(guest["probe_ages"](guest["probe_rounds"](urls, 1)), urls, 100)
    assert row.get("busy") and network.summary([row])["failed"] == 1
    answer = dict(code="200", state="complete", bytes=1000000, seconds=1)
    monkeypatch.setitem(guest, "run_request", lambda *a, **k: SimpleNamespace(stdout=json.dumps(answer)))
    stamp, raw = guest["fetch_download"](dl.DEFAULT_URL)
    rate = dl.observation([0, raw], dl.DEFAULT_URL, 100)
    assert rate["mb_s"] == 1 and rate.get("busy")


def test_two_controllers_share_the_head_interval_and_count_each_round_once(tmp_path):
    import json
    import os
    import subprocess
    import sys

    import pytest

    if sys.platform != "linux":
        pytest.skip("lease-side timer")
    import fcntl

    urls = network.DEFAULT[:1]
    source = (
        network.PROBE
        + """
from types import SimpleNamespace
from pathlib import Path
time = SimpleNamespace(monotonic=lambda: float(os.environ["STAMP"]))
def probe_rounds(urls, count):
    with (Path.home()/"launches").open("a") as f: f.write("1")
    return [(time.monotonic(), [["204", 5]])]
"""
        + network.TIMER_PROBE
        + '\nprint(json.dumps([previous_probes, globals().get("previous_probe_ids")]))'
    )

    def visit(stamp):
        reply = subprocess.check_output(
            [sys.executable, "-IB", "-c", source, json.dumps(urls)],
            env={**os.environ, "HOME": str(tmp_path), "STAMP": str(stamp)},
            timeout=4,
        )
        with (tmp_path / ".cache/dot-bridge/network-probe").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        return json.loads(reply)

    visit(100)
    first, second = visit(110), visit(125)
    assert (tmp_path / "launches").read_text() == "1"
    member = {}
    for (rows, ids), received in ((first, 1010), (second, 1025.2)):
        assert rows
        samples = network.observations(rows, urls, received, probe_ids=ids)
        network.remember(member, samples, "boot", received)
    assert network.day_report(member, 1026)["asked"] == len(member["network_history"]) == 1
    visit(340)
    assert (tmp_path / "launches").read_text() == "11"


def test_guide_accounts_for_automatic_traffic_on_metered_connections():
    from dot_bridge import compute_machine, reference

    visits = 86400 // compute_machine.OBSERVE_S
    heads = visits * network.TIMER_REQUESTS
    ten_minute_samples = network.TIMER_REQUESTS * 600 // compute_machine.OBSERVE_S
    assert f"about {ten_minute_samples} HEAD requests in ten minutes" in reference.COMPUTE
    assert "With two leases, only one peer" in reference.COMPUTE
    assert f"{heads:,} HEAD requests" in reference.COMPUTE
    assert "4 MB of measured download bodies" in reference.COMPUTE and "metered" in reference.COMPUTE


def test_controller_collects_all_sixty_timer_answers(monkeypatch):
    from types import SimpleNamespace
    import json
    from dot_bridge import compute_machine, compute_maintenance
    from test_machine_report import SEEN

    raw = [[240 - 6 * i, [["200", 40], ["503", 5000]]] for i in range(30)]

    def execute(*args, **kwargs):
        return {"exit_code": 0, "stdout": json.dumps(dict(SEEN, probes=raw, probe_ids=list(range(30))))}

    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    facts = compute_machine.look(manager, {"compute": {}, "environment_id": "test"})
    assert network.summary(facts["network_rounds"])["asked"] == 60


def test_daily_report_accounts_for_observed_http_bytes_and_old_samples():
    urls = list(network.DEFAULT)
    member = {}
    # Two newer curl observations with byte counters, beside two older status-only observations.
    rows = network.observations(
        [[2, [["204", 50, 310], ["503", 5000, 191]]], [0, [["204", 50], ["204", 40]]]], urls, 120
    )
    network.remember(member, rows, "boot", 120, timer=True)
    report = network.day_report(member, 120)
    assert report["asked"] == 4 and report["http_bytes"] == 501 and report["byte_samples"] == 2


def test_early_control_arrival_reserves_next_due_batch_without_waiting(tmp_path):
    import json
    import os
    import subprocess
    import sys
    import pytest

    if sys.platform != "linux":
        pytest.skip("lease guest")
    import fcntl

    source = (
        network.PROBE
        + """
from types import SimpleNamespace
from pathlib import Path
clock = [float(os.environ["STAMP"])]
time = SimpleNamespace(monotonic=lambda:clock[0])
def probe_wait(stamp):
    clock[0]=max(clock[0],stamp)
    return True
def probe_rounds(urls,count):
    with (Path.home()/"starts").open("a") as f:f.write(str(clock[0])+"\\n")
    return [(clock[0],[["204",5]]*len(urls))]
"""
        + network.TIMER_PROBE
    )
    for stamp in (100, 220, 339, 340, 578):
        subprocess.run(
            [sys.executable, "-IB", "-c", source, json.dumps(network.DEFAULT)],
            env={**os.environ, "HOME": str(tmp_path), "STAMP": str(stamp)},
            check=True,
            timeout=3,
        )
        with (tmp_path / ".cache/dot-bridge/network-probe").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
    assert (tmp_path / "starts").read_text().splitlines() == ["100.0", "340.0", "580.0"]


def test_background_batch_yields_rounds_to_a_saturated_lease():
    from types import SimpleNamespace

    guest = {}
    exec(network.PROBE, guest)
    clock = [0.0]
    guest["time"] = SimpleNamespace(monotonic=lambda: clock[0])

    def wait(stamp):
        clock[0] = stamp
        return True

    guest["probe_wait"] = wait
    guest["cpu_snapshot"] = lambda: (clock[0], 4 * clock[0], 4)
    calls = []

    def probe(url, count_bytes=False):
        calls.append(url)
        return ["200", 25]

    guest["probe_one"] = probe
    guest["probe_rounds"](network.DEFAULT, 30)
    assert len(calls) == 2
