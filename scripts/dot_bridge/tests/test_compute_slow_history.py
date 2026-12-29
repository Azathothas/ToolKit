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
