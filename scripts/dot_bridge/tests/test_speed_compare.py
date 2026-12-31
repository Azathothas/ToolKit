# SPDX-License-Identifier: 0BSD
"""The release gate must preserve ordering, units, failure evidence and the noise floor."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import speed_compare as speed


@pytest.mark.parametrize(
    "baseline,candidate,higher,expected",
    [
        ([100] * 5, [105] * 5, False, "same"),
        ([100] * 5, [106] * 5, False, "WORSE"),
        ([100] * 5, [94] * 5, True, "WORSE"),
        ([100] * 5, [106] * 5, True, "better"),
        ([80, 90, 100, 110, 120], [106] * 5, False, "same"),
        ([0] * 5, [1] * 5, False, "WORSE"),
    ],
)
def test_compare_with_measured_noise(baseline, candidate, higher, expected):
    row = speed.compare(baseline, candidate, higher)
    assert row["verdict"] == expected
    assert row["baseline"]["best"] == (max if higher else min)(baseline)
    assert row["baseline"]["median"] == sorted(baseline)[2]
    assert row["candidate"]["samples"] == candidate


def test_pair_order():
    assert list(speed.schedule(3)) == ["baseline", "candidate", "candidate", "baseline", "baseline", "candidate"]


def test_private_environment_drops_user_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_HTTP_TOKEN", "private")
    monkeypatch.setenv("HTTPS_PROXY", "private")
    monkeypatch.setenv("HOME", "/home/user")
    env = speed.environment(tmp_path, tmp_path)
    assert env["HOME"] != "/home/user"
    assert env["CODEX_HOME"].startswith(str(tmp_path))
    assert "private" not in env.values()


def test_mcp_counts_fresh_and_reused_listing(tmp_path):
    rows = speed.run_group(speed.PROJECT, "mcp", tmp_path)
    for profile in ("fresh", "repeat"):
        assert rows[f"MCP {profile} first call ms"] >= rows[f"MCP {profile} tools/list ms"] > 0
        assert rows[f"MCP {profile} tools/list MiB"] > 0
        assert rows[f"MCP {profile} first call MiB"] > 0


def test_failed_pair_cannot_pass_or_hide_the_remaining_groups(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(speed, "revision", lambda ref: ref)
    monkeypatch.setattr(speed, "snapshot", lambda commit, path: path)
    seen = []

    def sample(path, group, folder):
        seen.append((group, path.name))
        if group == "mcp" and path.name == "candidate":
            raise ValueError("Workload failed")
        return {"cli ms": 10}

    monkeypatch.setattr(speed, "run_group", sample)
    report = speed.measure("HEAD", ["mcp", "cli"], 3)
    assert seen[:2] == [("mcp", "baseline"), ("mcp", "candidate")]
    assert seen[2:] == [("cli", side) for side in speed.schedule(3)]
    assert report["rows"]["cli ms"]["verdict"] == "same"
    assert report["errors"][0]["group"] == "mcp"


def test_mcp_returns_the_saved_comparison_without_rerunning_it(tmp_path):
    import json
    import subprocess

    report = dict(
        revisions=dict(baseline="a" * 40, candidate="b" * 40),
        pairs=3,
        python="3.13",
        rows={"quota ms": speed.compare([10] * 3, [12] * 3)},
        errors=[],
    )
    saved = tmp_path / "result.json"
    saved.write_text(json.dumps(report), encoding="utf-8")
    messages = [
        dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18")),
        dict(method="notifications/initialized"),
        dict(id=2, method="tools/list"),
        dict(id=3, method="tools/call", params=dict(name="speed_compare", arguments={})),
        dict(id=4, method="tools/call", params=dict(name="speed_compare", arguments=dict(file="other"))),
    ]
    proc = subprocess.run(
        [sys.executable, str(speed.__file__), "--mcp", str(saved)],
        input="".join(json.dumps(dict(jsonrpc="2.0", **msg)) + "\n" for msg in messages),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0
    hello, listed, called, invalid = map(json.loads, proc.stdout.splitlines())
    assert hello["result"]["protocolVersion"] == "2025-06-18"
    assert listed["result"]["tools"][0]["name"] == "speed_compare"
    assert called["result"]["structuredContent"] == report
    assert json.loads(called["result"]["content"][0]["text"]) == report
    assert invalid["error"]["code"] == -32602


def test_exact_fractional_threshold_is_same():
    for higher in (False, True):
        for boundary in (0.95, 1.05):
            assert speed.compare([1.0] * 3, [boundary] * 3, higher)["verdict"] == "same"


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -1])
def test_invalid_measurement_cannot_clear_the_gate(tmp_path, monkeypatch, invalid):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(speed, "revision", lambda ref: ref)
    monkeypatch.setattr(speed, "snapshot", lambda commit, path: path)
    monkeypatch.setattr(speed, "run_group", lambda root, group, folder: {"quota ms": invalid})
    report = speed.measure("HEAD", ["cli"], 3)
    assert report["errors"] and not report["rows"]


def test_gateway_turn_is_written_to_measured_profile(tmp_path):
    import json
    import subprocess

    import httpx
    from provider_harness import TOKEN
    from dot_bridge.analytics import AnalyticsLedger

    with subprocess.Popen(
        [sys.executable, "-P", speed.WORKER, "gateway-server"],
        cwd=tmp_path,
        env=speed.environment(tmp_path, speed.PROJECT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as server:
        try:
            url = server.stdout.readline().decode().strip()
            reply = httpx.post(
                url + "/v1/responses",
                headers={"Authorization": "Bearer " + TOKEN},
                json=dict(model="gpt-6.3-astra", input="sample"),
                timeout=30,
            )
            assert reply.json()["status"] == "completed"
            ledger = AnalyticsLedger(tmp_path / "codex")
            assert any(
                json.loads(line)["status"] == "completed" for line in ledger.ledger_path.read_bytes().splitlines()
            )
        finally:
            server.stdin.close()
            server.wait(20)


def test_change_equal_to_decimal_noise_is_same():
    assert speed.compare([3.2, 3.8, 4.4], [4.4] * 3)["verdict"] == "same"


def test_cpu_intervals_keep_the_precision_of_process_counters(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    import speed_workloads

    times = iter([SimpleNamespace(user=2.1, system=1.2), SimpleNamespace(user=2.11, system=1.22)])
    monkeypatch.setattr(speed_workloads, "processes", lambda pid: [SimpleNamespace(cpu_times=lambda: next(times))])
    before = speed_workloads.cpu_nanoseconds(1)
    assert speed_workloads.cpu_nanoseconds(1) - before == 30_000_000


def test_login_measures_live_lease_checks(tmp_path, monkeypatch):
    import speed_compute
    from dot_bridge import compute_admission

    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    observed = []
    prove = compute_admission.live_proof

    def check(*args):
        result = prove(*args)
        observed.append(result)
        return result

    monkeypatch.setattr(compute_admission, "live_proof", check)
    assert speed_compute.compute()["compute login ms"] > 0
    assert observed


def test_cpu_noise_is_compared_before_dividing_by_completed_turns():
    def sample(ns):
        return {"cpu_ns": ns, "turns": 48}

    baseline = [sample(360_000_000)] * 3
    candidate = [sample(ns) for ns in (260_000_000, 310_000_000, 360_000_000)]
    row = speed.compare(baseline, candidate)
    assert row["verdict"] == "same"
    assert row["candidate"]["counters"] == candidate
    assert row["candidate"]["median"] == pytest.approx(310 / 48)
