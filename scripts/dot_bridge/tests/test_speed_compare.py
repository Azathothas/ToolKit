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
    assert list(speed.schedule(3)) == ["baseline", "candidate"] * 3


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
    assert seen[2:] == [("cli", "baseline"), ("cli", "candidate")] * 3
    assert report["rows"]["cli ms"]["verdict"] == "same"
    assert report["errors"][0]["group"] == "mcp"
