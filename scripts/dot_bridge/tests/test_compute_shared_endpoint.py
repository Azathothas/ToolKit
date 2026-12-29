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
