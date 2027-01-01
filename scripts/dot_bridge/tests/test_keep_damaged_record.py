# SPDX-License-Identifier: 0BSD
"""A damaged lead in a lease record must never cost the lease its renewals."""

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import running  # noqa: F401

from dot_bridge import compute_autostart
from dot_bridge import compute_lifecycle as life

BAD = [-1, float("nan"), float("inf"), 0, 1799, 19_801, True, "5h", None, [3600]]


def damaged(value):
    keep = {"set_at": 10_000, "lead_seconds": value}
    return {"compute": {"admission": "admitted", "grant": 20_800, "ttl_seconds": 3600, "keep": keep}}


@pytest.mark.parametrize("value", BAD, ids=repr)
def test_a_damaged_lead_renews_as_without_one(value):
    assert life.renewal_due(damaged(value), 10_000 + life.KEEP_LEAD_S, 10_000)
    assert life.keep_lead({"lead_seconds": value}) == life.KEEP_LEAD_S


def test_a_damaged_lead_gives_way_to_the_setting(tmp_path):
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nkeep_lead = "5h"\n')
    assert life.keep_lead({"lead_seconds": -1}, tmp_path) == 18_000
    assert life.keep_lead({"lead_seconds": 1800.0}, tmp_path) == 1800


def test_the_timer_renews_when_the_lead_cannot_be_chosen(monkeypatch):
    def broken(*args):
        raise RuntimeError("unforeseen")

    monkeypatch.setattr(life, "chosen_lead", broken)
    assert life.renewal_due(damaged(3600), 10_000 + life.KEEP_LEAD_S, 10_000)
    assert not life.renewal_due(damaged(3600), 10_001 + life.KEEP_LEAD_S, 10_000)


def test_doctor_and_a_second_keep_bear_a_damaged_lead(running):  # noqa: F811
    manager = running.m
    row = manager.record(HANDLE)
    row["compute"]["keep"] = {"set_at": 10_000, "lead_seconds": "5h"}
    manager._store(HANDLE, row)
    assert compute_autostart.timer_health(manager.home)["before_pause"]
    assert not life.keep(manager, HANDLE)[1]
    assert "lead_seconds" not in manager.record(HANDLE)["compute"]["keep"]
