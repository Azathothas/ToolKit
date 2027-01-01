# SPDX-License-Identifier: 0BSD
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest
from machine_program import from_file
from test_compute_extend import HANDLE, lease, running  # noqa: F401

from dot_bridge import compute_lifecycle as life, compute_unsaved, events
from dot_bridge.event_sources import lease_changes


def member(files=2, complete=True):
    return dict(
        grant=2500,
        ttl_seconds=1000,
        admission="admitted",
        unsaved=dict(at=900, files=files, bytes=files * 12, complete=complete, other=False),
    )


def test_warning_and_event(tmp_path, monkeypatch):
    m = member(complete=False)
    monkeypatch.setattr(life.time, "time", lambda: 1000)
    row = dict(compute=m, create_at=500)
    message = life.expiry_warning(row, 2500, 1000, "dev")
    assert "24 bytes in 2 files" in message and "100 s ago, partial" in message
    assert "dot_bridge compute save dev" in message
    notified = Mock()
    monkeypatch.setattr(events, "notify_ending", notified)
    (change,) = lease_changes("dev", {}, m, 1000)
    assert events._append(tmp_path, *change)
    (event,) = events.read(tmp_path, None)
    assert event["unsaved"] == dict(bytes=24, files=2, age_seconds=100, complete=False, other=False)
    notified.assert_called_once()
    assert "24 bytes in 2 files" in notified.call_args.args[-1]
    assert not lease_changes("dev", m, m.copy(), 1001)


def test_renewing():
    m = member()
    m["keep"] = life.keep_request()
    assert not life.expiry_warning(dict(compute=m), 2500, 1000, "dev")
    assert not lease_changes("dev", {}, m, 1000)


def test_timer_budget_and_failed_attempt(tmp_path):
    manager = Mock()
    row = dict(state="running", environment_id="id", compute=dict(generation="dev", grant=5000, admission="admitted"))
    work = tmp_path / "work"
    work.mkdir()
    for i in range(55):
        (work / str(i)).write_bytes(b"xx")

    def answer(_, argv, **kwargs):
        assert 0 < kwargs["rpc_timeout"] <= 3
        return dict(
            exit_code=0,
            stdout=subprocess.check_output(
                from_file([sys.executable, *argv[1:], work, tmp_path / "empty"], tmp_path),
                env={**os.environ, "HOME": str(work), "USERPROFILE": str(work)},
            ),
        )

    manager.service.execute.side_effect = answer
    for now in [1000, 1899]:
        compute_unsaved.measure(manager, "dev", row, now)
    manager.service.execute.assert_called_once()
    assert row["compute"]["unsaved"] == dict(at=1000, files=55, bytes=110, complete=True, other=False)
    manager.service.execute.side_effect = TimeoutError()
    for now in [1900, 2000]:
        compute_unsaved.measure(manager, "dev", row, now)
    assert manager.service.execute.call_count == 2
    assert row["compute"]["unsaved"]["at"] == 1000
    row["compute"]["final_copy"] = True
    compute_unsaved.measure(manager, "dev", row, 3000)
    assert manager.service.execute.call_count == 2


def test_measured_after_first_unknown(monkeypatch):
    monkeypatch.setattr(life.time, "time", lambda: 1000)
    m = member()
    sample = m.pop("unsaved")
    lease_changes("dev", {}, m, 1000)
    newer = dict(m, unsaved=sample)
    (change,) = lease_changes("dev", m, newer, 1001)
    assert change[2]["bytes"] == 24
    assert not lease_changes("dev", newer, newer.copy(), 1002)


def test_list_status_login(running, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import owned_compute
    from test_compute_lifecycle import spec

    m, row = running.m, running.row
    row["compute"].update(admitted_at=1001, unsaved=member()["unsaved"])
    m._store(HANDLE, row)
    m.asb.unary.return_value = spec(row, 1600)
    status, _ = life.command(m, "status", HANDLE)
    monkeypatch.setattr(owned_compute, "Environments", lambda *args: m)
    report = owned_compute.inventory(m.home, running.backend, m.asb, offline=True)
    shown = next(entry["compute"] for entry in report["resources"] if entry["kind"] == "lease")
    with life.warn_during_command(m, HANDLE):
        line = capsys.readouterr().err.strip()
    assert shown["warning"] == status["warning"] == line
    assert "24 bytes in 2 files (200 s ago, complete)" in line
    assert status["unsaved"] == shown["unsaved"]


def test_scan_does_not_fence_an_unrelated_login():
    from dot_bridge.compute_admission import _authority

    row = member()
    measured = dict(row, unsaved_attempt=950)
    row.pop("unsaved")
    assert _authority({"compute": row}) == _authority({"compute": measured})


def test_quiet_renewal_and_refused_extension():
    m = dict(member(), quiet_until=3000)
    assert not life.expiry_warning({"compute": m}, 2500, 1000, "dev")
    m.update(renewal=dict(observed_grant=2500, verified_grant=2500))
    assert "compute save dev" in life.expiry_warning({"compute": m}, 2500, 1000, "dev")


def test_timer_visits_an_admitted_lease_after_the_checkpoint(monkeypatch):
    from dot_bridge import compute_checkpoint, compute_maintenance, compute_machine

    manager = Mock()
    manager.look_closely = False
    row = dict(
        state="running",
        environment_id="id",
        compute=dict(admission="admitted", generation="dev", grant=5000, proof=dict(wall=1000)),
    )
    monkeypatch.setattr(life, "grant_deadline", lambda *args: 5000)
    monkeypatch.setattr(life, "local", lambda *args: None)
    monkeypatch.setattr(life, "commit_recovery", lambda *args: None)
    monkeypatch.setattr(compute_machine, "observe", lambda *args: None)
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", lambda *args: dict(verified_at=1000))

    def sample(*args, **kwargs):
        assert row["compute"]["checkpoint"]["verified_at"] == 1000
        return dict(exit_code=0, stdout='{"files":2,"bytes":24,"complete":true,"other":false,"path":"private"}')

    manager.service.execute.side_effect = sample
    for now in (1000, 1050):
        life.maintain(manager, "dev", row, now=now)
    manager.service.execute.assert_called_once()
    assert "private" not in str(row)
    assert row["compute"]["unsaved"] == dict(member()["unsaved"], at=1000)


def test_save_an_event_by_handle_even_when_the_name_is_reused(tmp_path, monkeypatch, capsys):
    import json
    from dot_bridge import cli

    monkeypatch.setattr(life.time, "time", lambda: 1000)
    monkeypatch.delenv("MSYSTEM", raising=False)
    m = dict(member(), alias="dev")
    monkeypatch.setattr(events, "notify_ending", notify := Mock())
    (change,) = lease_changes(HANDLE, {}, m, 1000)
    assert events._append(tmp_path, *change)
    assert cli.main(["events", "--codex-home", str(tmp_path), "--json"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["subject"] == "dev" and row["next_argv"][-1] == HANDLE
    assert f"compute save {HANDLE}" in notify.call_args.args[-1]


def test_malformed_count_is_not_a_clean_look():
    row = dict(state="running", environment_id="id", compute=dict(member(), generation="dev"))
    manager = Mock()
    manager.service.execute.return_value = dict(
        exit_code=0, stdout='{"files":-1,"bytes":0,"complete":true,"other":false}'
    )
    compute_unsaved.measure(manager, "dev", row, 1000)
    assert row["compute"]["unsaved"] == member()["unsaved"]


@pytest.mark.parametrize("complete,attempt", [(True, 900), (True, 999), (False, 999)])
def test_zero_cannot_rule_out_later_or_unseen_work(complete, attempt):
    m = dict(member(0, complete=complete), unsaved_attempt=attempt)
    warning = life.expiry_warning({"compute": m}, m["grant"], 1000, "dev")
    assert warning and "compute save dev" in warning
    (change,) = lease_changes("dev", {}, m, 1000)
    assert change[2]["files"] == 0
    assert not lease_changes("dev", m, m.copy(), 1001)


@pytest.mark.parametrize("local_now", [1000, 8200])
def test_guest_warns_once_when_both_thresholds_are_due(monkeypatch, local_now):
    from dot_bridge import compute_guest

    manager = Mock()
    m = dict(member(), grant=1250, uml_identity={"name": "guest"})
    row = {"state": "running", "compute": m}
    manager.record.return_value = row
    monkeypatch.setattr(life, "service_time", lambda now: now + 1000 - local_now)
    monkeypatch.setattr(life, "local", lambda *_: None)
    wall = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(compute_guest, "direct", wall)
    for _ in range(2):
        life.warn_guest(manager, "dev", row, m["grant"], lambda: local_now)
    wall.assert_called_once()
    assert set(m["deadline_warnings"]) == {"30", "5"}


def test_timer_stops_inside_one_directory(tmp_path):
    import json

    work = tmp_path / "work"
    work.mkdir()
    for i in range(40):
        (work / f"sample-{i}").touch()
    # Advance the scan clock for each listed file, independent of disk speed.
    clock = """
import os,time
from contextlib import contextmanager
elapsed=[100.]
scandir=os.scandir
@contextmanager
def slow(path="."):
    def entries(listing):
        for entry in listing:
            if entry.name.startswith("sample-"): elapsed[0]+=0.25
            yield entry
    with scandir(path) as listing: yield entries(listing)
os.scandir=slow
time.monotonic=lambda:elapsed[0]
totals=True
"""
    result = subprocess.check_output(
        from_file(
            [sys.executable, "-IB", "-c", clock + compute_unsaved.LOOK, "[]", "2", "dev", work, tmp_path / "missing"],
            tmp_path,
        ),
        env={**os.environ, "HOME": str(work), "USERPROFILE": str(work)},
    )
    seen = json.loads(result)
    assert not seen["complete"] and 0 < seen["files"] <= 8


def test_failed_first_scan_notifies_with_the_profile_and_handle(tmp_path, monkeypatch):
    notify = Mock()
    monkeypatch.setattr(events, "notify_ending", notify)
    m = dict(member(), alias="dev", unsaved_attempt=999)
    del m["unsaved"]
    (change,) = lease_changes(HANDLE, {}, m, 1000)
    assert events._append(tmp_path, *change)
    notify.assert_called_once()
    message = notify.call_args.args[-1]
    assert "not been measured" in message and str(tmp_path) in message and HANDLE in message
    (saved,) = events.read(tmp_path, None)
    assert saved["handle"] == HANDLE and "unsaved" not in saved
    assert not lease_changes(HANDLE, m, m.copy(), 1001)


def test_printing_a_cached_warning_does_not_build_the_guest_scanner():
    program = """
import sys
from dot_bridge.compute_lifecycle import expiry_warning
member = dict(grant=2100, unsaved=dict(at=1000, bytes=2, files=1, complete=True, other=False))
assert "2 bytes" in expiry_warning({"compute": member}, 2100, 1000, "dev")
assert "dot_bridge.compute_unsaved" not in sys.modules
"""
    subprocess.run([sys.executable, "-I", "-c", program], check=True)


def test_clock_rollback_does_not_freeze_the_previous_measurement():
    manager = Mock()
    row = dict(
        state="running",
        environment_id="id",
        compute=dict(member(0), generation="dev", unsaved_attempt=900),
    )
    manager.service.execute.return_value = dict(
        exit_code=0, stdout='{"files":1,"bytes":20,"complete":true,"other":false}'
    )
    compute_unsaved.measure(manager, "dev", row, 500)
    assert row["compute"]["unsaved"]["at"] == 500
    assert row["compute"]["unsaved"]["bytes"] == 20
    compute_unsaved.measure(manager, "dev", row, 501)
    manager.service.execute.assert_called_once()


def test_guest_skips_a_deadline_extended_after_the_visit_read_it(running, monkeypatch):  # noqa: F811
    from dot_bridge import compute_guest

    manager = running.m
    row = manager.record(HANDLE)
    row["compute"].update(uml_identity={"name": "guest"}, unsaved=member()["unsaved"])
    manager._store(HANDLE, row)
    renewed = manager.record(HANDLE)
    renewed["compute"]["grant"] += 3600
    manager._store(HANDLE, renewed)
    wall = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(compute_guest, "direct", wall)
    life.warn_guest(manager, HANDLE, row, row["compute"]["grant"], lambda: 1100)
    wall.assert_not_called()
    assert not manager.record(HANDLE)["compute"].get("deadline_warnings")


@pytest.mark.parametrize(
    ("change", "action"),
    [
        ({"keep": {"until": 3000}, "renewal": {"failure_type": "timeout"}}, "compute extend dev --ttl 1h"),
        ({"replaced": {"at": 850}, "quiet_until": 3000}, "compute down dev"),
    ],
)
def test_measured_work_keeps_the_expiry_recovery(change, action):
    row = {"compute": member() | change}
    warning = life.expiry_warning(row, 2500, 1000, "dev")
    assert "24 bytes in 2 files" in warning
    assert action in warning
