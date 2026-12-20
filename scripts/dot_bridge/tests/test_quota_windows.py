# SPDX-License-Identifier: 0BSD
import json

import pytest
from conftest import write_auth_json
from test_fix29_m4b import typed
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services

from dot_bridge import status
from dot_bridge.cli import main


def test_windows_and_cached_display(tmp_path, capsys, services):
    backend, asb = services
    backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.return_value = {
        "rate_limit": {
            "limit_reached": True,
            "primary_window": {"used_percent": 100, "reset_at": 2051222400, "limit_window_seconds": 604800},
            "secondary_window": {"used_percent": 0, "reset_at": 2051136000, "limit_window_seconds": 18000},
        }
    }
    asb.read_account_rate_limits.return_value = {
        "rateLimits": {"primary": {"usedPercent": None, "windowDurationMins": None}}
    }
    code, snap = invoke(tmp_path, capsys, "quota")
    assert code == 0
    summary = snap["codex"]
    assert summary["window_5h"] == dict(used_percent=0, resets_at="2034-12-31T00:00:00Z", limit_reached=False)
    assert summary["window_week"] == dict(used_percent=100, resets_at="2035-01-01T00:00:00Z", limit_reached=True)
    assert summary["limit_reached"] and summary["asb_nulls"]
    assert status._codex_summary(tmp_path)["limit_reached"]
    for command in ("quota", "doctor", "status"):
        main(["--codex-home", str(tmp_path), command])
        output = capsys.readouterr().out
        assert "5h 0%" in output and "weekly 100%" in output
        assert "limit reached" in output and "ASB" in output and "null" in output
    main(["--codex-home", str(tmp_path), "doctor", "--json"])
    assert json.loads(capsys.readouterr().out)["codex"]["window_week"]["limit_reached"]


def test_missing_windows_are_not_zero():
    from dot_bridge.analytics import codex_summary

    summary = codex_summary({}, {"rateLimits": {"primary": {"usedPercent": 0}}})
    assert summary["window_week"]["used_percent"] is None
    assert summary["window_5h"]["limit_reached"] is None
    assert not summary["asb_nulls"]


@pytest.mark.parametrize(
    ("position", "seconds", "five", "week"),
    [
        ("primary", 604800, None, 69),
        ("secondary", 18000, 69, None),
    ],
)
def test_one_classified_window_and_alternate_asb(tmp_path, capsys, services, position, seconds, five, week):
    backend, asb = services
    backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    backend.get_usage.return_value = {
        "rate_limit": {position + "_window": dict(used_percent=69, limit_window_seconds=seconds)}
    }
    primary = {"usedPercent": None, "windowDurationMins": None}
    asb.read_account_rate_limits.return_value = {
        "rateLimitsByLimitId": {
            "values": {
                "codex": {"primary": primary, "account_id": "private"},
                "private": {"primary": {"usedPercent": 99}},
            }
        }
    }
    _, quota = invoke(tmp_path, capsys, "quota")
    assert quota["asb_rate_limits"] == {"rateLimits": {"primary": primary}}
    _, doctor = invoke(tmp_path, capsys, "doctor")
    for doc in (quota, doctor):
        assert doc["codex"]["asb_nulls"]
        assert doc["codex"]["window_5h"]["used_percent"] == five
        assert doc["codex"]["window_week"]["used_percent"] == week
    _, screen = invoke(tmp_path, capsys, "status")
    cached = screen["quota"]["Codex"]
    assert cached["asb_nulls"]
    assert cached["five_hour"]["used_percent"] == five
    assert cached["weekly"]["used_percent"] == week


def test_positional_cache_still_works(tmp_path):
    from dot_bridge.analytics import codex_summary
    from dot_bridge.quota_cache import store_preflight

    old = dict(primary_used_percent=0, secondary_used_percent=69)
    store_preflight(tmp_path, old)
    assert codex_summary(old)["window_5h"]["used_percent"] == 0
    assert status._codex_summary(tmp_path)["weekly"]["used_percent"] == 69


def test_retry_evidence_survives_expiry(tmp_path, capsys, services, monkeypatch):
    from unittest.mock import Mock

    from dot_bridge import dot_limits

    write_auth_json(tmp_path)
    clock = Mock(return_value=1800000000)
    monkeypatch.setattr(dot_limits, "time", Mock(time=clock))
    backend, asb = services
    backend.get_usage.return_value = backend.get_rate_limit_reset_credits.return_value = {}
    backend.get_last_codex_rate_limit_headers.return_value = ({}, 0)
    asb.read_account_rate_limits.return_value = {}
    dot_limits.remember_worker(tmp_path, typed("limit"))
    for elapsed in (90, 3600):
        clock.return_value = 1800000000 + elapsed
        for command, key in (("quota", "dot"), ("doctor", "dot_quota")):
            _, doc = invoke(tmp_path, capsys, command)
            row = doc[key]["planes"]["worker"]
            assert row["retry_after"] == dot_limits._stamp(1800000600)
            assert row["retry_after_source"] == "bridge backoff"
            if elapsed == 3600:
                assert row["probe_due"] and row["probe_command"] == "dot_bridge workers probe"
