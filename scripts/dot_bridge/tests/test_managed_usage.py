import datetime as dt
import json

import pytest
from test_compute_draft import lease as lease
from test_fix26_l4 import manager as manager

from dot_bridge import cli
from dot_bridge.errors import ValidationError


def utc(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC)


def test_managed_usage_survives_stop(manager, tmp_path, monkeypatch):
    from dot_bridge import managed_usage

    now = utc("2026-06-01T23:00")
    monkeypatch.setattr(managed_usage, "clock", lambda: now.timestamp())
    handle = manager.start()["worker"]
    now = utc("2026-06-02T02:00")
    assert managed_usage.report(manager.home, now=now)["total_s"] == 10800
    manager.stop(handle)
    now = utc("2026-06-03T03:00")
    report = managed_usage.report(manager.home, since="2026-06-01T23:30:00Z", until="2026-06-02T01:00:00Z", now=now)
    assert report["total_s"] == 5400
    assert report["days_utc"] == {"2026-06-01": 1800, "2026-06-02": 3600}
    (lease,) = report["leases"]
    assert lease["ended_at"] == "2026-06-02T02:00:00Z" and lease["size"] is None
    assert handle not in json.dumps(report)
    assert report["limit_s"] is None and report["reset_at"] is None
    manager._store(handle, None)
    assert managed_usage.report(manager.home, now=now)["total_s"] == 10800


def test_unknown_and_legacy(manager):
    from dot_bridge import managed_usage

    stamp = utc("2026-06-01T10:00").timestamp()
    for suffix, state in [("0", "starting"), ("1", "running")]:
        manager._store("env-" + suffix * 32, dict(mode="fork", state=state, created=stamp))
    report = managed_usage.report(manager.home, now=utc("2026-06-01T11:00"))
    assert report["total_s"] == 3600
    assert report["leases"][0]["start_source"] == "creation_estimate"
    with pytest.raises(ValidationError):
        managed_usage.report(manager.home, since="bad-date")


def test_empty_command(tmp_path, capsys):
    assert cli.main(["usage", "--codex-home", str(tmp_path), "--managed", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total_s"] == 0 and report["remaining_s"] is None


def test_capacity_evidence_survives_failed_start(manager, monkeypatch):
    from dot_bridge import dot_limits, managed_usage
    from dot_bridge.errors import CloudEnvBusyError

    def refused(*args, **kwargs):
        raise CloudEnvBusyError("private diagnostic", status_code=429, retry_after=30)

    monkeypatch.setattr(manager, "_create", refused)
    with pytest.raises(CloudEnvBusyError):
        manager.start()
    limits = dot_limits.quota(manager.home)["limits"]["managed_compute"]
    refusal = limits["last_refusal"]
    assert refusal["http_status"] == 429 and refusal["retry_after_s"] == 30
    assert refusal["error_code"] == "cloud_env_busy" and refusal["mode"] == "fork"
    assert "private diagnostic" not in json.dumps(limits)
    assert managed_usage.quota(manager.home)["last_refusal"] == refusal
    assert managed_usage.report(manager.home)["total_s"] == 0


def test_legacy_release_without_running_observation(manager):
    from dot_bridge import managed_usage
    from dot_bridge.sessions import _atomic_write_json

    _atomic_write_json(
        manager.path.parent / "released" / ("env-" + "f" * 32),
        {"owner": "digest", "released_at": 1000, "lifecycle": {"mode": "draft", "age_s": 60}},
    )
    assert managed_usage.report(manager.home)["total_s"] == 0


def test_stop_retry_preserves_observed_end(manager, monkeypatch):
    from dot_bridge import managed_usage
    from dot_bridge.errors import BridgeError

    now = utc("2026-06-01T22:00")
    monkeypatch.setattr(managed_usage, "clock", lambda: now.timestamp())
    handle = manager.start()["worker"]
    now = utc("2026-06-01T23:00")

    def full(path, row):
        raise OSError("no room for receipt")

    with monkeypatch.context() as failed_disk:
        failed_disk.setattr(managed_usage, "_atomic_write_json", full)
        with pytest.raises(BridgeError) as error:
            manager.stop(handle)
        assert error.value.code == "cleanup_pending"
    now = utc("2026-06-02T01:00")
    assert managed_usage.report(manager.home, now=now)["days_utc"] == {"2026-06-01": 3600}
    manager.stop(handle)
    assert managed_usage.report(manager.home, now=now)["total_s"] == 3600


def test_overlapping_leases_keep_fractional_time_at_midnight(manager):
    from dot_bridge import managed_usage

    start = utc("2026-06-01T23:59:59.999800").timestamp()
    end = utc("2026-06-02T00:00:00.000200").timestamp()
    for digit, mode in (("1", "draft"), ("2", "fork")):
        manager._store("env-" + digit * 32, dict(mode=mode, managed_started_at=start, managed_ended_at=end))
    report = managed_usage.report(manager.home, now=utc("2026-06-03"))
    assert report["days_utc"] == {"2026-06-01": 0.0004, "2026-06-02": 0.0004}
    assert [lease["duration_s"] for lease in report["leases"]] == [0.0004, 0.0004]
    assert report["total_s"] == 0.0008


@pytest.mark.parametrize(("day", "hours"), [("2026-03-08", 23), ("2026-11-01", 25)])
def test_date_filter_counts_a_whole_local_day(manager, monkeypatch, day, hours):
    import time
    from dot_bridge import managed_usage

    if not hasattr(time, "tzset"):
        pytest.skip("Needs POSIX local timezone rules")
    manager._store("env-" + "a" * 32, dict(mode="fork", state="running", created=utc("2026-01-01").timestamp()))
    try:
        with monkeypatch.context() as zone:
            zone.setenv("TZ", "EST5EDT,M3.2.0/2,M11.1.0/2")
            time.tzset()
            data = managed_usage.report(manager.home, since=day, until=day, now=utc("2026-12-01"))
        assert data["total_s"] == hours * 3600
    finally:
        time.tzset()


@pytest.mark.parametrize("closed", [True, False])
def test_backwards_clock_reports_unknown_duration(manager, monkeypatch, closed):
    from dot_bridge import managed_usage
    from dot_bridge.errors import BridgeError

    now = utc("2026-06-02T00:01")
    monkeypatch.setattr(managed_usage, "clock", lambda: now.timestamp())
    handle = manager.start()["worker"]
    now = utc("2026-06-01T23:59")
    if closed:
        manager.stop(handle)
        now = utc("2026-06-02T01:00")
    with pytest.raises(BridgeError, match="clock") as error:
        managed_usage.report(manager.home, now=now)
    assert error.value.code == "invalid_registry"


def test_text_report_identifies_legacy_estimates_and_scope(manager):
    from dot_bridge import managed_usage

    manager._store("env-" + "c" * 32, dict(mode="fork", state="running", created=utc("2026-06-01").timestamp()))
    report = managed_usage.report(manager.home, now=utc("2026-06-02"))
    text = managed_usage.render(report)
    assert report["scope"] in text
    assert "creation estimate" in text


def test_interrupted_slot_settlement_does_not_extend_lease(manager, monkeypatch):
    from dot_bridge import managed_usage

    now = utc("2026-06-01T22:00")
    monkeypatch.setattr(managed_usage, "clock", lambda: now.timestamp())
    handle = manager.start()["worker"]
    row = manager.record(handle)
    store = manager._store

    def fail_final_write(worker, record):
        if record.get("reservation_released"):
            raise OSError("cannot finish the release receipt")
        store(worker, record)

    now = utc("2026-06-01T23:00")
    with monkeypatch.context() as disk:
        disk.setattr(manager, "_store", fail_final_write)
        with pytest.raises(OSError):
            manager._settle_stopped(handle, row)
    now = utc("2026-06-02T01:00")
    manager._settle_stopped(handle, manager.record(handle))
    assert managed_usage.report(manager.home, now=now)["days_utc"] == {"2026-06-01": 3600}


def test_renewed_compute_grant_is_outside_standalone_totals(lease):
    from test_compute_draft import HANDLE
    from test_compute_lifecycle import spec
    from dot_bridge import compute_lifecycle, managed_usage

    row = lease.row
    start = row["created"]
    row["create_at"] = start
    row["compute"]["ttl_seconds"] = 7200
    lease.m._store(HANDLE, row)
    lease.m._store("env-" + "1" * 32, dict(mode="fork", state="running", created=start))
    lease.m.asb.unary.return_value = spec(row, start + 5000)
    assert compute_lifecycle.renew_if_due(lease.m, HANDLE, row, start + 1000, start + 500) == start + 5000
    report = managed_usage.report(lease.m.home, now=dt.datetime.fromtimestamp(start + 600, dt.UTC))
    assert report["total_s"] == 600
    assert [item["mode"] for item in report["leases"]] == ["fork"]


def test_future_bounds_do_not_invert_the_observed_window(manager):
    from dot_bridge import managed_usage

    with pytest.raises(ValidationError):
        managed_usage.report(manager.home, since="2026-06-02T00:00Z", until="2026-06-03T00:00Z", now=utc("2026-06-01"))


def test_refusal_survives_both_audit_tail_limits(manager, monkeypatch):
    from dot_bridge import managed_usage
    from dot_bridge.env_access import AuditLog
    from dot_bridge.errors import CloudEnvBusyError

    def refused(*args, **kwargs):
        raise CloudEnvBusyError("fixture", status_code=429, retry_after=30)

    monkeypatch.setattr(manager, "_create", refused)
    with pytest.raises(CloudEnvBusyError):
        manager.start()
    expected = managed_usage.last_refusal(manager.home)
    assert expected["retry_after_s"] == 30
    audit = AuditLog(manager.home)
    with audit.path.open("ab") as stream:
        ordinary = json.dumps(dict(v=1, verb="other", padding="." * 256)).encode()
        stream.write((ordinary + b"\n") * 4097)
    assert managed_usage.report(manager.home)["last_refusal"] == expected


def test_lease_map_replacement_with_an_open_reader(tmp_path):
    import os
    from dot_bridge import managed_usage
    from dot_bridge.env_access import Environments
    from dot_bridge.fileio import open_shared

    manager = Environments(tmp_path / "home with spaces", None, None)
    worker = "env-" + "5" * 32
    start = utc("2026-06-01").timestamp()
    manager._store(worker, dict(mode="draft", state="running", managed_started_at=start, managed_ended_at=start + 60))
    with os.fdopen(open_shared(manager.path), "rb") as reader:
        manager._store(worker, None)
        assert worker in json.load(reader)
        assert worker not in manager.records()
        assert managed_usage.report(manager.home)["total_s"] == 60


def test_lease_lock_excludes_a_second_process_in_a_spaced_home(tmp_path):
    import subprocess
    import sys
    from dot_bridge.env_access import Environments

    home = tmp_path / "shared test home"
    manager = Environments(home, None, None)
    manager._store("env-" + "6" * 32, dict(mode="draft", state="starting"))
    code = """
import sys
from pathlib import Path
from filelock import Timeout
from dot_bridge.env_access import Environments
lock = Environments(Path(sys.argv[1]), None, None).lock
try:
    with lock.acquire(timeout=0):
        print('available')
except Timeout:
    print('busy')
"""

    def probe():
        return subprocess.check_output([sys.executable, "-c", code, str(home)], timeout=20, text=True).strip()

    with manager.lock:
        assert probe() == "busy"
    assert probe() == "available"


def test_archiving_keeps_existing_profile_directory_permissions(tmp_path):
    import stat
    import sys
    from dot_bridge import owner_only
    from dot_bridge.env_access import Environments

    manager = Environments(tmp_path / "private profile", None, None)
    directory = manager.path.parent / "managed-usage"
    directory.mkdir(mode=0o750, parents=True)
    before = stat.S_IMODE(directory.stat().st_mode)
    worker = "env-" + "7" * 32
    manager._store(worker, dict(mode="draft", state="running", created=1000))
    manager._store(worker, None)
    assert stat.S_IMODE(directory.stat().st_mode) == before
    (receipt,) = directory.iterdir()
    assert json.loads(receipt.read_bytes())["started_at"] == 1000
    assert not owner_only.shared(receipt)
    if sys.platform.startswith("linux"):
        assert receipt.stat().st_mode & 0o077 == 0


def test_complete_last_refusal_without_line_ending(tmp_path):
    from dot_bridge.env_access import AuditLog
    from dot_bridge.managed_usage import last_refusal

    audit = AuditLog(tmp_path)
    audit.record(dict(verb="managed_start_refused", error_code="cloud_env_busy", retry_after_s=17))
    audit.path.write_bytes(audit.path.read_bytes().rstrip(b"\r\n"))
    assert audit.tail(1)[0]["retry_after_s"] == 17
    assert last_refusal(tmp_path)["retry_after_s"] == 17
