# SPDX-License-Identifier: 0BSD
"""A least time is promised only when the timer will keep it."""

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import running  # noqa: F401

from dot_bridge import compute_autostart, compute_top
from dot_bridge import compute_lifecycle as life
from dot_bridge import compute_maintenance as timer

PROMISE = "are always left"


def views(manager, monkeypatch):
    """The lease as status, top and doctor report it."""
    status = life.projection(manager.home, HANDLE, manager.record(HANDLE))
    monkeypatch.setattr(life, "_command", lambda *args: (dict(status), 0))
    monkeypatch.setattr(compute_top, "homes", lambda home: {home: "current"})
    told = life.command(manager, "status", HANDLE)[0]
    top = compute_top.look(manager.home)
    return told, top, compute_autostart.timer_health(manager.home)


def arrange(running, monkeypatch, left, *, living=True, **member):  # noqa: F811
    manager = running.m
    row = manager.record(HANDLE)
    row["compute"].update(grant=10_000 + left, keep={"set_at": 10_000}, **member)
    manager._store(HANDLE, row)
    monkeypatch.setattr(timer, "alive", lambda home: living)
    monkeypatch.setattr(timer, "held", lambda *args: None)  # The timer that runs is one of this build.
    return manager


def expect_no_promise(manager, monkeypatch, why):
    end = life.utc(manager.record(HANDLE)["compute"]["grant"])
    for report in views(manager, monkeypatch):
        assert report["ends_if_pc_off_at"] == end
        assert "least_left_seconds" not in report
        assert PROMISE not in report["before_pause"] and "If this PC goes off now" in report["before_pause"]
        assert "No least time is promised" in report["before_pause"]
    told = views(manager, monkeypatch)[0]
    assert why in told["before_pause"], told["before_pause"]


def test_the_promise_is_made_when_it_holds(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 21_600)
    for report in views(manager, monkeypatch):
        assert report["least_left_seconds"] == life.KEEP_LEAD_S
        assert PROMISE in report["before_pause"]


def test_a_keep_that_ends_before_the_grant(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 21_600)
    report, code = life.keep(manager, HANDLE, duration="1h")
    assert not code and "least_left_seconds" not in report and PROMISE not in report["before_pause"]
    expect_no_promise(manager, monkeypatch, "the keep ends")


def test_a_failing_renewal(running, monkeypatch):  # noqa: F811
    failed = {"failure_type": "ConnectError", "attempt_at": 9_990, "observed_grant": 11_200, "dispatched": True}
    manager = arrange(running, monkeypatch, 1200, renewal=failed)
    expect_no_promise(manager, monkeypatch, "the last renewal failed")


def test_a_renewal_that_failed_before_it_was_sent(running, monkeypatch):  # noqa: F811
    failed = {"step": "renewal", "at": 9_990, "reason": "reauth_required", "detail": "sign in"}
    manager = arrange(running, monkeypatch, 20_000, timer={"failed": failed, "last_tick": 9_000, "next_due": 9_060})
    expect_no_promise(manager, monkeypatch, "the last renewal failed")


def test_no_timer(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 1200, living=False)
    expect_no_promise(manager, monkeypatch, "no lease timer runs")


def test_a_timer_that_another_program_holds(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 21_600)
    monkeypatch.setattr(timer, "held", lambda *args: "held")
    expect_no_promise(manager, monkeypatch, "another program holds the lease timer")


def test_less_than_the_lead_is_left(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 1200)
    expect_no_promise(manager, monkeypatch, "less than 3 h are left")


def test_an_end_that_has_begun(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 21_600)
    manager._stop_request(HANDLE).write_text("")
    expect_no_promise(manager, monkeypatch, "its end has begun")


@pytest.mark.parametrize("names", [None, "dev"])
def test_one_unpromised_machine_takes_the_least_time_from_the_summary(names):
    rows = [
        dict(ends_if_pc_off_at=life.utc(30_000), least_left_seconds=10_800),
        dict(ends_if_pc_off_at=life.utc(20_000), least_left_reason="the last renewal failed"),
    ]
    summary = life.pause_summary(rows, names)
    assert summary["ends_if_pc_off_at"] == life.utc(20_000) and "least_left_seconds" not in summary
    assert "No least time is promised" in summary["before_pause"] and PROMISE not in summary["before_pause"]


def answered_unchanged(asked, grant):
    return {"dispatched": True, "attempt_at": asked, "observed_grant": grant, "verified_grant": grant}


def test_an_end_that_was_at_the_most_is_no_failed_renewal(running, monkeypatch):  # noqa: F811
    # `extend --to-most` just after a renewal: asked at 9_990, and the end stayed. An hour of the grant is gone since.
    grant = 9_990 + 21_590
    running.now[0] = 13_600
    manager = arrange(running, monkeypatch, grant - 10_000, renewal=answered_unchanged(9_990, grant))
    for report in views(manager, monkeypatch):
        assert report["least_left_seconds"] == life.KEEP_LEAD_S, report["before_pause"]


def test_an_end_that_stayed_below_the_most_is_a_failed_renewal(running, monkeypatch):  # noqa: F811
    grant = 10_000 + 12_000
    manager = arrange(running, monkeypatch, 12_000, renewal=answered_unchanged(9_990, grant))
    expect_no_promise(manager, monkeypatch, "the last renewal failed")


def test_keep_says_that_no_timer_lives(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 21_600, living=False)
    report, code = life.keep(manager, HANDLE)
    assert not code and "least_left_seconds" not in report
    assert "no lease timer runs" in report["before_pause"], report["before_pause"]


def test_keep_waits_for_the_timer_that_it_has_just_started(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 21_600)
    looks = iter([False, False])
    monkeypatch.setattr(timer, "ensure", lambda home: "started")
    monkeypatch.setattr(timer, "alive", lambda home: next(looks, True))
    report, code = life.keep(manager, HANDLE)
    assert not code and report["least_left_seconds"] == life.KEEP_LEAD_S, report["before_pause"]


def test_a_released_timer_cannot_promise_a_five_hour_lead(running, monkeypatch):  # noqa: F811
    manager = arrange(running, monkeypatch, 21_600)
    monkeypatch.setattr(timer, "holder", lambda path: {"action": "lease timer", "version": "0.2.4", "schema": 2})
    report, code = life.keep(manager, HANDLE, renew_below="5h")
    assert code == 0 and "least_left_seconds" not in report
    assert "0.2.4" in report["least_left_reason"]
