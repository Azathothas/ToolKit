# SPDX-License-Identifier: 0BSD
"""A damaged end of keep in a lease record must never cost the lease its renewals, and the user hears of it."""

import json

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import running, spec  # noqa: F401

from dot_bridge import compute_lifecycle as life
from dot_bridge import compute_top

BAD = {
    "text": ("2027-01-01T18:00Z", "a text"),
    "nan": (float("nan"), "NaN"),
    "infinite": (float("inf"), "a number outside the calendar"),
    "minus infinite": (float("-inf"), "a number outside the calendar"),
    "huge": (10**400, "a number outside the calendar"),
    "bool": (False, "true or false"),
    "list": ([3600], "a list"),
    "object": ({"at": 1}, "an object"),
}


def damage(running, value):  # noqa: F811
    manager = running.m
    rows = json.loads(manager.path.read_text())
    rows[HANDLE]["compute"]["keep"] = {"set_at": 9_000, "until": value}
    manager.path.write_text(json.dumps(rows))
    return manager


@pytest.mark.parametrize("bad", BAD)
def test_a_damaged_end_is_renewed_and_named(running, monkeypatch, bad):  # noqa: F811
    value, kind = BAD[bad]
    manager = damage(running, value)
    grant = int(running.row["compute"]["grant"])
    manager.asb.unary.side_effect = [spec(running.row, grant), {}, spec(running.row, 31_600)]
    assert life.renew(manager, HANDLE) and manager.record(HANDLE)["compute"]["grant"] == 31_600

    row = manager.record(HANDLE)
    status = life.projection(manager.home, HANDLE, row)
    assert status["kept_until"] == "until turned off" and status["lifetime"] == "kept until you turn it off"
    monkeypatch.setattr(compute_top, "homes", lambda home: {home: "current"})
    top = compute_top.look(manager.home)
    assert not top["errors"] and [one["reason"] for one in top["machines"][0]["warnings"]].count("keep_damaged") == 1
    for text in (status["warning"], compute_top.table(top)):
        for part in (f"is {kind}, not a time", "compute keep", "--for 48h", "--off"):
            assert part in text, (part, text)

    report, code = life.keep(manager, HANDLE, off=True)
    assert not code and "stored end of keep" not in (report.get("warning") or "")
    assert not life.is_kept(manager.record(HANDLE), 10_000)


def test_a_good_end_counts_as_before(running):  # noqa: F811
    for until, kept in ((50_000, 50_000), (50_000.5, 50_000.5), (None, life.FOREVER), (9_999, 9_999)):
        row = damage(running, until).record(HANDLE)
        assert life.kept_until(row) == kept and life.damaged_keep(row, "dev") is None
        assert life.is_kept(row, 10_000) == (kept > 10_000)
