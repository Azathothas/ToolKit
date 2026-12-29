# SPDX-License-Identifier: 0BSD
from test_compute_fleet import cloud  # noqa: F401

from dot_bridge import compute_fleet_look as look, compute_network as network


def test_scattered_failures_accumulate_only_with_contemporaneous_controls(cloud):  # noqa: F811
    import time
    from dot_bridge import compute_fitness as fitness

    keys = [cloud.lease(name) for name in ("bad", "peer", "shared")]
    start = int(time.time()) - 8 * 3600
    for hour in range(8):
        at = start + hour * 3600
        for key in keys:

            def save(member, key=key):
                member["machine"] = {"boot": "boot"}
                rounds = [
                    {
                        "at": at - 7 * i,
                        "targets": {
                            "a": ["503" if i == 0 and key == keys[0] else "204", 80],
                            "b": ["503" if i == 0 else "204", 80],
                        },
                    }
                    for i in range(30)
                ]
                network.remember(member, rounds, "boot", at)

            look.change(cloud.manager, key, save)
        found = fitness.assess(cloud.manager, cloud.manager.records(), now=at)
        assert not found[keys[1]] and not found[keys[2]]
    fault = found[keys[0]]["causes"]["network"]
    assert fault["since"] == start and fault["failed"] == 8 and fault["asked"] == 480
    assert not fitness.assess(cloud.manager, cloud.manager.records(), now=at + 86401)[keys[0]]


def test_exactly_three_percent_across_ten_minutes_with_peer_controls():
    from dot_bridge import compute_fitness as fitness

    # One request per endpoint per round, three failed requests spread across 100.
    rows = [
        {
            "at": 100 + 12.5 * i,
            "boot": "b",
            "targets": {"a": ["503" if i in (0, 24, 48) else "200", 20], "b": ["200", 20]},
        }
        for i in range(50)
    ]
    peers = [{**row, "targets": {"a": ["200", 20], "b": ["200", 20]}} for row in rows]
    fault, _ = fitness.compare_history({"machine": {"boot": "b"}}, rows, [peers, peers], 720)
    assert fault["asked"] == 100 and fault["failed"] == 3


def test_ignore_startup_probes_for_attribution_but_retain_the_counts():
    from dot_bridge import compute_fitness as fitness

    for start_fields in ({"admitted_at": 100}, {"admitted_at": 1, "restarted": {"at": 100}}):
        member = {"machine": {"boot": "b"}, **start_fields}
        peers = []
        for start in (100, 160):
            rows = []
            for t in (start, start + 7, start + 14):
                rows.append({"at": t, "targets": {"a": ["503", 5000]}})
                peers.append({"at": t, "boot": "p", "targets": {"a": ["200", 50]}})
            network.remember(member, rows, "b", start + 14)
            fault, _ = fitness.compare_history(member, fitness.recent(member, start + 14), [peers, peers], start + 14)
            assert bool(fault) == (start == 160)
        assert fault["since"] == 160 and network.day_report(member, 180)["failed"] == 6
