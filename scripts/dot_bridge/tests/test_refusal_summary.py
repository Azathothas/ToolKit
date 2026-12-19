# SPDX-License-Identifier: 0BSD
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
        assert row["probe_due"] and row["probe_command"] == "dot_bridge workers probe"
        assert "retry_after" not in row
    if signed_in:
        with limits.request():
            limits.admit(tmp_path, claim=True)
            assert not limits.snapshot(tmp_path)["planes"]["worker"]["probe_due"]
