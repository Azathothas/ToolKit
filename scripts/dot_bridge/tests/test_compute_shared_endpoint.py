# SPDX-License-Identifier: 0BSD
from dot_bridge import compute_network as net


def test_shared_failure_names_the_endpoint_and_requires_overlapping_observations():
    def speed(at, code):
        return {
            "network": {
                "rounds": [{"at": at, "targets": {"a": [code, 5100 if code == "503" else 80], "b": ["204", 40]}}]
            }
        }

    speeds = {"first": speed(100, "503"), "second": speed(105, "503")}
    [outage] = net.shared_endpoints(speeds)
    assert outage == {
        "target": "a",
        "since": 100,
        "at": 105,
        "machines": 2,
        "participants": 2,
        "asked": 2,
        "failed": 2,
        "slow": 2,
    }
    assert not net.shared_endpoints({**speeds, "second": speed(160, "503")})
    assert net.shared_endpoints({**speeds, "third": speed(106, "204")})[0]["participants"] == 3
    healthy = {str(i): speed(106, "204") for i in range(3)}
    assert not net.shared_endpoints(speeds | healthy)


def test_alternating_endpoint_incidents_without_a_peer_cannot_identify_a_lease():
    from dot_bridge import compute_fitness as fitness

    rows = [
        {"at": t, "boot": "b", "targets": {"a": [a, 20], "b": [b, 20]}}
        for t, a, b in [(100, "503", "200"), (107, "200", "503"), (114, "503", "200")]
    ]
    subject = {"machine": {"boot": "b"}}
    for peers in ([], [[{**row, "at": row["at"] + 120} for row in rows]]):
        fault, _ = fitness.compare_history(subject, rows, peers, 130)
        assert fault is None


def test_two_leases_cannot_establish_a_majority_for_slow_successes():
    from dot_bridge import compute_fitness as fitness

    def rounds(ms):
        return [{"at": t, "boot": "b", "targets": {"a": ["200", ms]}} for t in (100, 107, 114)]

    subject = {"machine": {"boot": "b"}}
    slower, faster = rounds(5000), rounds(200)
    assert fitness.compare_history(subject, slower, [faster], 120)[0] is None
    assert fitness.compare_history(subject, slower, [faster, faster], 120)[0]["slow"] == 3


def test_shared_latency_report_and_fitness_use_the_same_outage_threshold():
    from dot_bridge import compute_fitness as fitness

    speeds = {
        i: {"network": {"rounds": [{"at": t, "boot": "b", "targets": {"a": ["200", ms]}} for t in (100, 107, 114)]}}
        for i, ms in enumerate([5000] * 3 + [200] * 4)
    }
    incident = net.shared_endpoints(speeds)
    assert len(incident) == 1 and incident[0]["machines"] == 3
    rows = [v["network"]["rounds"] for v in speeds.values()]
    assert fitness.compare_history({"machine": {"boot": "b"}}, rows[0], rows[1:], 120)[0] is None


def test_earlier_successes_cannot_identify_a_machine_during_a_new_outage():
    from dot_bridge import compute_fitness as fitness

    def row(at, code, ms):
        return {"at": at, "boot": "b", "targets": {"a": [code, ms]}}

    # The last peer requests finished before the endpoint stopped responding.
    peers = [[row(98, "200", 50)], [row(99, "200", 80)]]
    rows = [row(at, "503", 5000) for at in (100, 107, 114)]
    assert fitness.compare_history({"machine": {"boot": "b"}}, rows, peers, 120)[0] is None


def test_one_failing_participant_is_insufficient_to_report_a_shared_endpoint():
    def speed(code):
        return {"network": {"rounds": [{"at": 100, "targets": {"a": [code, 50]}}]}}

    assert net.shared_endpoints({"one": speed("503"), "two": speed("200")}) == []
    assert net.shared_endpoints({"one": speed("503"), "two": speed("503")})[0]["machines"] == 2


def test_a_minority_account_outage_is_visible_among_healthy_accounts():
    speeds = {
        n: {"network": {"rounds": [{"at": 100 + n, "targets": {"a": ["401" if n < 6 else "200", 1]}}]}}
        for n in range(16)
    }
    accounts = {n: "private-group-1" if n < 6 else "private-group-2" for n in speeds}
    [incident] = net.shared_endpoints(speeds, accounts=accounts)
    assert incident["scope"] == "account" and incident["machines"] == incident["participants"] == 6
    assert "one account" in net.shared_text(incident)
    assert "private-group" not in str(incident)
