# SPDX-License-Identifier: 0BSD
import json
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from test_fix29_m4b import typed

from dot_bridge import dot_limits as limits


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=1800000000)
    monkeypatch.setattr(limits, "time", Mock(time=now))
    return now


@pytest.mark.parametrize("signed_in", [True, False])
def test_expired_refusal_is_actionable(tmp_path, clock, signed_in):
    if signed_in:
        write_auth_json(tmp_path)
    assert limits.snapshot(tmp_path)["state"] == "unknown"
    limits.remember_worker(tmp_path, typed("limit"))
    clock.return_value += 3600
    snap = limits.snapshot(tmp_path)
    assert snap["state"] == "probe_due"
    for row in (snap["planes"]["worker"], limits.quota(tmp_path)["limits"]["worker"]):
        assert row["probe_due"] and row["probe_command"] == "dot_bridge dot-worker probe"
    assert "retry_after" not in limits.quota(tmp_path)["limits"]["worker"]
    if signed_in:
        with limits.request():
            limits.admit(tmp_path, claim=True)
            assert not limits.snapshot(tmp_path)["planes"]["worker"]["probe_due"]
            assert limits.snapshot(tmp_path)["state"] == "probing"


def test_workspace_refusal(tmp_path, clock, monkeypatch):
    a, b, other = (tmp_path / name for name in ("a", "b", "other"))
    for home in (a, b, other):
        write_auth_json(home, user_id=home.name, account_id="elsewhere" if home == other else "workspace")
    config = tmp_path / "profiles.json"
    config.write_text(
        json.dumps(
            {
                "profiles": {
                    key: {"codexHomeDir": str(home)}
                    for key, home in [("first", a), ("alias", a), ("second", b), ("other", other)]
                }
            }
        )
    )
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(config))
    limits.remember_worker(a, typed("Try again at 10:00 AM."))
    assert "workspace" not in limits.snapshot(a)
    clock.return_value += 60
    error = typed("limit")
    limits.remember_worker(b, error)
    workspace = limits.snapshot(a)["workspace"]
    assert workspace == limits.quota(b)["workspace"] == error.limit_fields["workspace"]
    assert workspace["all_refused"] and len(workspace["members"]) == 2
    assert workspace["earliest_recovery"] == limits.health(b)["retry_after"]
    for data in (error.limit_fields, limits.refusal(limits.health(a)).limit_fields):
        text = limits.refusal_text(data, option="x-dot-bridge-force: 1")
        assert "All known workspace members" in text and "dot-pool" not in text
        assert "earliest likely recovery" in text.lower()
        for row in workspace["members"]:
            assert row["next_check"] in text
        assert "elsewhere" not in text and "tester@" not in text
    limits.remember_success(b, limits.scope(b))
    assert "workspace" not in limits.snapshot(a)


def test_elapsed_workspace_hint_is_evidence_only(two_profiles_env, clock):
    from datetime import UTC, datetime

    a, b = two_profiles_env["alpha"], two_profiles_env["beta"]
    for home in (a, b):
        write_auth_json(home, user_id=home.parent.name, account_id="workspace")
    clock.return_value = datetime(2026, 12, 10, 8, tzinfo=UTC).timestamp()
    limits.remember_worker(a, typed("Try again at 8:01 AM."))
    limits.remember_worker(b, typed("limit"))
    clock.return_value += 120
    group = limits.snapshot(a)["workspace"]
    assert group["earliest_recovery"] == "2026-12-10T08:02:00+00:00"
    assert "probe due now" in group["message"]
    assert sorted(row["next_check"] for row in group["members"]) == [
        "2026-12-10T08:02:00+00:00",
        "2026-12-10T08:10:00+00:00",
    ]
    assert any(r["reset_at"] == "2026-12-10T08:01:00+00:00" for r in group["members"])


@pytest.mark.parametrize("command", ["stats", "analytics"])
def test_reports_hide_workspace_member_keys(two_profiles_env, clock, command):
    from datetime import UTC, datetime

    from test_usage_windows import report

    a, b = two_profiles_env["alpha"], two_profiles_env["beta"]
    for name, home in (("alpha", a), ("beta", b)):
        write_auth_json(home, user_id=name, account_id="workspace")
        limits.remember_worker(home, typed("limit"))
        clock.return_value += 60
    original = limits.snapshot(a)["workspace"]
    doc = report(a, command=command, now=datetime.fromtimestamp(clock.return_value, UTC))
    workspace = doc["dot"]["workspace"]
    for i, (local, public) in enumerate(zip(original["members"], workspace["members"], strict=True), 1):
        assert local["member"] not in json.dumps(doc)
        assert public == dict(local, member=f"Member {i}")
        assert f"Member {i} next check {local['next_check']}" in workspace["message"]
    assert workspace["earliest_recovery"] == original["earliest_recovery"]


def test_scoped_worker_recovery_bounds(tmp_path, clock):
    from datetime import UTC, datetime

    write_auth_json(tmp_path, user_id="member", account_id="workspace")
    key = limits.scope(tmp_path)
    assert key
    limits.remember_worker(tmp_path, typed("limit"))
    clock.return_value += 30
    limits.remember_worker(tmp_path, typed("limit"))
    last_refusal = datetime.fromtimestamp(clock.return_value, UTC).isoformat()
    clock.return_value += 60
    limits.remember_success(tmp_path, key)
    first_success = datetime.fromtimestamp(clock.return_value, UTC).isoformat()
    clock.return_value += 120
    limits.remember_success(tmp_path, key)
    assert limits.snapshot(tmp_path)["planes"]["worker"]["last_recovery_bounds"] == [last_refusal, first_success]
