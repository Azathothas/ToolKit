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
