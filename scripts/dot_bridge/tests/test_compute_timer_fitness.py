# SPDX-License-Identifier: 0BSD
"""Exercise the complete background data path, including delayed collection and offset peer visits."""

from dot_bridge import compute_fitness as fitness, compute_network as net
from test_compute_fleet import cloud  # noqa: F401
from dot_bridge import compute_fleet_look as look


def record_look(manager, handle, start, failures):
    rows = []
    for i in range(30):
        values = {target: ["503", 5000] if (target, i) in failures else ["204", 50] for target in ("a", "b")}
        rows.append(dict(at=start + i * 6, targets=values, guest_at=start + i * 6))

    def edit(member):
        member["machine"] = {"at": start + 240, "boot": "boot"}
        net.remember(member, rows, "boot", start + 240, timer=True)

    look.change(manager, handle, edit)


def test_staggered_peers_confirm_sparse_failures_and_all_shared_failures_are_excluded(cloud):  # noqa: F811
    handles = [cloud.lease(f"sample-{i}") for i in range(3)]
    for i in range(8):
        start = 100000 + 240 * i
        for j, key in enumerate(handles):
            failures = {("a", 9), ("b", 23)} if j == 0 else set()
            record_look(cloud.manager, key, start + 24 * j, failures)
        found = fitness.assess(cloud.manager, cloud.manager.records(), now=start + 288)
    assert found[handles[0]]["causes"]["network"]["witness"] == "peers"
    assert not any(found[k] for k in handles[1:])
    for i in range(8):
        start = 200000 + 240 * i
        for j, key in enumerate(handles):
            record_look(cloud.manager, key, start + 24 * j, {("a", n) for n in range(30)})
        found = fitness.assess(cloud.manager, cloud.manager.records(), now=start + 288)
        assert not any(found.values())


def test_single_lease_needs_independent_addresses_and_discloses_confidence(cloud):  # noqa: F811
    key = cloud.lease("one")
    for i in range(8):
        start = 100000 + 240 * i
        record_look(cloud.manager, key, start, {("a", n) for n in range(30)})
        assert not fitness.assess(cloud.manager, cloud.manager.records(), now=start + 240)[key]
    for i in range(8):
        start = 200000 + 240 * i
        record_look(cloud.manager, key, start, {("a", 4), ("b", 19)})
        verdict = fitness.assess(cloud.manager, cloud.manager.records(), now=start + 240)[key]
    assert verdict["causes"]["network"]["witness"] == "addresses"
    assert "lower confidence" in fitness.description(verdict)


def test_outage_start_after_the_peers_last_request_is_inconclusive(cloud):  # noqa: F811
    keys = [cloud.lease(f"sample-{i}") for i in range(3)]
    start = 100000
    for key in keys[1:]:
        record_look(cloud.manager, key, start - 90, set())
    # Both peers finished before the endpoint went down.
    record_look(cloud.manager, keys[0], start, {("a", i) for i in range(19, 30)})
    assert not fitness.assess(cloud.manager, cloud.manager.records(), now=start + 240)[keys[0]]


def test_six_hours_of_timer_comparisons_stay_compact_and_readable():
    import json
    from dot_bridge import compute_network_trials as trials

    member = {}
    for i in range(90):
        start = 100000 + i * 240
        rows = [
            dict(at=start + round(j * 224 / 29), targets={"a": ["503" if j == i % 30 else "200", 50], "b": ["200", 50]})
            for j in range(30)
        ]
        net.remember(member, rows, "boot", start + 240, timer=True)
    stats = member["network_trials"]
    assert len(json.dumps(stats)) < 5000
    found = trials.Series(stats, "boot", start + 240)
    assert len(found.looks) == 90 and sum(r.masks["a"].failed.bit_count() for r in found.looks) == 90


def test_damaged_optional_trial_hour_does_not_block_a_healthy_neighbor(cloud):  # noqa: F811
    keys = [cloud.lease(n) for n in ("one", "two")]
    look.change(
        cloud.manager,
        keys[0],
        lambda m: m.update(
            machine={"boot": "boot"}, network_trials={"boot": "boot", "targets": ["a"], "hours": {"27": "incomplete"}}
        ),
    )
    assert fitness.assess(cloud.manager, cloud.manager.records(), now=100000) == dict.fromkeys(keys)


def test_shared_intermittent_errors_at_different_seconds_name_nobody(cloud):  # noqa: F811
    keys = [cloud.lease(f"peer-{n}") for n in range(3)]
    for i in range(12):
        start = 100000 + i * 240
        for j, key in enumerate(keys):
            # Each lease has the same error rate over adjacent looks, at different instants.
            failures = {("a", 3 + j), ("a", 16 + j), ("b", 6 + j), ("b", 21 + j)} if (i % 2) == (j != 0) else set()
            record_look(cloud.manager, key, start + 18 * j, failures)
        found = fitness.assess(cloud.manager, cloud.manager.records(), now=start + 276)
        assert not any(found.values())
