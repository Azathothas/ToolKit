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
