# SPDX-License-Identifier: 0BSD
from dot_bridge import __version__, compute_autostart, compute_lifecycle as life, compute_maintenance, compute_top
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import running  # noqa: F401


def test_keep_pause_views(running, monkeypatch):  # noqa: F811
    manager = running.m
    monkeypatch.setattr(compute_top, "homes", lambda home: {home: "current"})
    # The promise needs a timer that lives and at least the lead left.
    monkeypatch.setattr(compute_maintenance, "alive", lambda home: True)
    monkeypatch.setattr(compute_maintenance, "holder", lambda path: {"version": __version__})
    monkeypatch.setattr(compute_maintenance, "held", lambda *args: None)
    row = manager.record(HANDLE)
    row["compute"]["grant"] = 30_000
    manager._store(HANDLE, row)
    report, code = life.keep(manager, HANDLE, renew_below="5h")
    assert not code
    assert report["ends_if_pc_off_at"] == life.utc(30_000)
    assert report["least_left_seconds"] == 18000
    assert "If this PC goes off now" in report["before_pause"]
    assert "--to-most" in report["before_pause"]
    status = life.projection(manager.home, HANDLE, manager.record(HANDLE))
    assert status["ends_if_pc_off_at"] == report["ends_if_pc_off_at"]
    monkeypatch.setattr(life, "_command", lambda *args: (status, 0))
    assert life.command(manager, "status", HANDLE)[0]["before_pause"] == report["before_pause"]
    top = compute_top.look(manager.home)
    assert top["ends_if_pc_off_at"] == report["ends_if_pc_off_at"]
    (row,) = top["machines"]
    assert row["ends_if_pc_off_at"] == report["ends_if_pc_off_at"]
    assert row["least_left_seconds"] == 18000
    text = compute_top.table(top)
    assert text.count("If this PC goes off now") == 1
    info = compute_autostart.timer_health(manager.home)
    assert info["before_pause"] in text and info["ends_if_pc_off_at"] == life.utc(30_000)
    assert info["least_left_seconds"] == 18000


def test_earliest_end_and_lowest_lead_are_independent():
    rows = [
        dict(ends_if_pc_off_at=life.utc(20000), least_left_seconds=10800),
        dict(ends_if_pc_off_at=life.utc(30000), least_left_seconds=1800),
        {},
    ]
    summary = life.pause_summary(rows)
    assert summary["ends_if_pc_off_at"] == rows[0]["ends_if_pc_off_at"]
    assert summary["least_left_seconds"] == 1800
    assert "30 min" in summary["before_pause"]


def test_signed_out_doctor_prints_the_pause_line(tmp_path, monkeypatch, capsys):
    from dot_bridge import cli

    text = "If this PC goes off now, the earliest kept machine ends at noon."
    monkeypatch.setattr(
        cli,
        "_run_doctor",
        lambda *_: dict(auth={"error": "missing"}, lease_timer={"before_pause": text}, issues=["missing"]),
    )
    assert cli.main(["--codex-home", str(tmp_path), "doctor"]) == 1
    assert text in capsys.readouterr().out
