# SPDX-License-Identifier: 0BSD
import json

from test_compute_fleet import cloud  # noqa: F401

from dot_bridge import cli, compute_fleet_look as look


def test_measure_uses_the_selected_targets_on_the_machine(cloud, monkeypatch):  # noqa: F811
    name = cloud.lease("box")
    targets = ["https://example.org/", "https://example.net/"]
    args = cli._build_parser().parse_args(
        ["compute", "measure", name, "--json", *sum((["--probe-url", url] for url in targets), [])]
    )

    def execute(manager, row, argv, limit):
        assert json.loads(argv[-1]) == targets
        assert "http_connect" in argv[-2]
        result = dict(
            rounds=[1, 1],
            cpus=1,
            boot="a",
            probes=[[10, [["503", 5100], ["204", 150]]], [2, [["curl_28", 6000], ["204", 130]]]],
        )
        return {"exit_code": 0, "stdout": json.dumps(result)}

    monkeypatch.setattr(look, "on_machine", execute)
    report, code = look.measure_command(cloud.manager, args)
    assert code == 0
    net = report["machines"][0]["network"]
    assert [net[k] for k in ("asked", "failed", "slow", "worst_ms")] == [4, 2, 2, 6000]
    assert net["codes"] == {"503": 1, "204": 2, "curl_28": 1}
    assert cloud.manager.record(name)["compute"]["speed"]["network"] == net


def test_timer_samples_on_existing_visit_and_skips_quiet_and_save(monkeypatch):
    import time
    from types import SimpleNamespace
    from dot_bridge import compute_machine, compute_maintenance
    from test_machine_report import SEEN

    calls = []

    def execute(env, argv, **kwargs):
        calls.append(argv)
        seen = {**SEEN, "probes": [[240, [["503", 5100], ["200", 15]]]]}
        return {"exit_code": 0, "stdout": json.dumps(seen)}

    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    row = {"compute": {}, "environment_id": "env"}
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    facts = compute_machine.look(manager, row)
    assert len(calls) == 1 and "http_connect" in calls[0][3]
    assert len(facts["network_rounds"]) == 1
    for quiet, saving in ((time.time() + 60, False), (0, True)):
        row["compute"]["quiet_until"] = quiet
        compute_machine.look(manager, row, read_only=saving)
        assert "http_connect" not in calls[-1][3]


def test_history_merges_concurrent_rounds_and_expires_old_evidence():
    from dot_bridge import compute_network, compute_record
    import time

    now = time.time()

    def one(at):
        return {"at": at, "boot": "a", "targets": {"x": ["200", 1]}}

    old, first, second = (one(now - age) for age in (86401, 20, 10))
    row = compute_record.LeaseRow({"compute": {"network_history": [old]}})
    compute_network.remember(row["compute"], [first], "a", now)
    assert compute_record.reconcile(row, {"compute": {"network_history": [old, second]}})
    assert row["compute"]["network_history"] == [first, second]


def test_remote_visit_collects_last_probe_without_waiting_for_the_next(tmp_path):
    import os
    import subprocess
    import sys
    import time
    import pytest
    from dot_bridge import compute_network as network

    if sys.platform != "linux":
        pytest.skip("lease-side program")
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\nwhile [ ! -f "$HOME/allow" ]; do sleep 0.05; done\nprintf "000 503"\n')
    curl.chmod(0o755)
    source = network.PROBE + network.TIMER_PROBE + "\nprint(json.dumps(previous_probes))"

    def visit():
        return json.loads(
            subprocess.check_output(
                [sys.executable, "-IB", "-c", source, json.dumps(network.DEFAULT)],
                env={"HOME": str(tmp_path), "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
                timeout=3,
            )
        )

    try:
        assert visit() == []
        assert visit() == []  # Probes still running; a second visitor does not launch more.
    finally:
        (tmp_path / "allow").touch()
    deadline = time.monotonic() + 3
    while not (answer := visit()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [code for code, _ in answer[0][1]] == ["503", "503"]
