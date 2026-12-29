# SPDX-License-Identifier: 0BSD
from test_compute_fleet import cloud  # noqa: F401

from dot_bridge import cli, compute_fleet_look


def test_repeated_slow_measurements_keep_the_original_start(cloud):  # noqa: F811
    names = ["first", "second", "third", "fourth"]
    for name in names:
        cloud.lease(name)
    args = cli._build_parser().parse_args(["compute", "measure", *names, "--json"])
    cloud.seconds = {"fourth": 3}

    def measure():
        result, code = compute_fleet_look.measure_command(cloud.manager, args)
        assert code == 0
        return result["machines"][-1]

    first = measure()["unfit"]
    second = measure()["unfit"]
    assert second["since"] == first["since"]
    assert second["causes"]["slow"]["at"] > first["causes"]["slow"]["at"]
    cloud.seconds.clear()
    assert measure()["unfit"] is None


def test_busy_lease_cannot_cast_or_receive_a_cpu_vote(cloud, monkeypatch):  # noqa: F811
    import json

    original = compute_fleet_look.on_machine
    names = ["idle-a", "idle-b", "idle-c", "busy"]
    for name in names:
        cloud.lease(name)
    cloud.seconds = {"busy": 5}

    def execute(manager, row, argv, limit):
        reply = original(manager, row, argv, limit)
        speed = json.loads(reply["stdout"])
        if row["compute"]["alias"] == "busy":
            speed["load"] = speed["cpus"] * 2
        return {**reply, "stdout": json.dumps(speed)}

    monkeypatch.setattr(compute_fleet_look, "on_machine", execute)
    args = cli._build_parser().parse_args(["compute", "measure", *names, "--json"])
    result, code = compute_fleet_look.measure_command(cloud.manager, args)
    assert code == 0
    assert all(row["unfit"] is None and row["ratio"] is None for row in result["machines"])
