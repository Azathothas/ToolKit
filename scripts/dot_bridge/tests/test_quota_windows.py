# SPDX-License-Identifier: 0BSD
import json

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
