import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_lifecycle as lifecycle


def test_corrected_clock_before_a_short_grant_expires():
    hour = 3600
    start = 1800000000
    grant = start + 6 * hour
    member = dict(ttl_seconds=8 * hour, grant=grant, service_allocated_at=start)
    row = dict(state="running", create_at=start - 8 * hour, compute=member)
    assert lifecycle.timer_renewal_due(row, grant - 90, 1)
    assert not lifecycle.timer_renewal_due(row, grant, 1)
    assert not lifecycle.timer_renewal_due(row, start, 1)
    member["grant"] = start + 9 * hour
    assert not lifecycle.timer_renewal_due(row, member["grant"] - 90, 1)
    del member["service_allocated_at"]
    row["create_at"] = start
    member["grant"] = grant
    assert lifecycle.timer_renewal_due(row, grant - 90, 1)


def test_allocation_survives_a_clock_correction_in_the_same_process(lease, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from dot_bridge import compute_draft, env_access, runtime_env

    start = 1800000000
    hour = 3600
    wall = [start - 8 * hour]
    elapsed = [0]
    clock = SimpleNamespace(time=lambda: wall[0], monotonic=lambda: elapsed[0])
    monkeypatch.setattr(runtime_env, "time", clock)
    monkeypatch.setattr(env_access, "time", clock)
    runtime_env.note_clock_offset(8 * hour, "date_header")

    # Capture the durable create intent before any allocation RPC.
    class IntentSaved(Exception):
        pass

    def save():
        raise IntentSaved

    row = lease.m.record(HANDLE)
    monkeypatch.setattr(compute_draft, "check_dispatch", lambda *args: None)
    monkeypatch.setattr(compute_draft, "publication", lambda *args: row["compute"]["publication"])
    lease.service.read.return_value = dict(lease.cfg, draft=None)
    with pytest.raises(IntentSaved):
        lease.m._create(None, row, save)
    assert row["create_at"] == start - 8 * hour
    assert row["compute"]["service_allocated_at"] == start
    grant = start + 6 * hour
    elapsed[0] = 6 * hour - 90
    wall[0] = grant - 90
    row["compute"].update(grant=grant, ttl_seconds=8 * hour)
    assert lifecycle.timer_renewal_due(row, wall[0], 1)


def test_partial_clock_correction_does_not_skip_renewal(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import runtime_env

    allocated = 1800000000
    hour = 3600
    grant = allocated + 6 * hour
    wall = [allocated - 8 * hour]
    elapsed = [0]
    monkeypatch.setattr(runtime_env, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: elapsed[0]))
    runtime_env.note_clock_offset(8 * hour, "date_header")
    elapsed[0] = 6 * hour - 90
    wall[0] = grant - 90 - hour
    row = dict(
        state="running",
        create_at=allocated - 8 * hour,
        compute=dict(ttl_seconds=8 * hour, grant=grant, service_allocated_at=allocated),
    )
    assert lifecycle.timer_renewal_due(row, wall[0], 1)


def test_sleep_with_a_synchronized_clock_does_not_cancel_an_urgent_renewal(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import runtime_env

    start = 1800000000
    elapsed = [0]
    clock = SimpleNamespace(
        time=lambda: start + elapsed[0],
        monotonic=lambda: 0,
        CLOCK_BOOTTIME=7,
        clock_gettime=lambda clock_id: elapsed[0],
    )
    monkeypatch.setattr(runtime_env, "time", clock)
    runtime_env.note_clock_offset(0, "date_header")
    grant = start + 4 * 3600
    row = dict(state="running", create_at=start, compute=dict(ttl_seconds=8 * 3600, grant=grant))
    elapsed[0] = grant - start - 90
    assert lifecycle.timer_renewal_due(row, clock.time(), 1)


def test_short_grant_text_and_warning_use_the_service_clock(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_record, runtime_env

    start = 1800000000
    grant = start + 6 * 3600
    local_now = grant - 90 - 8 * 3600
    clock = SimpleNamespace(time=lambda: local_now, monotonic=lambda: 0)
    monkeypatch.setattr(runtime_env, "time", clock)
    monkeypatch.setattr(compute_record, "time", clock)
    runtime_env.note_clock_offset(8 * 3600, "date_header")
    row = dict(
        create_at=start - 8 * 3600, compute=dict(service_allocated_at=start, ttl_seconds=8 * 3600, admission="admitted")
    )
    text = lifecycle.lifetime_text(row, grant, local_now)
    assert text.startswith("expires in 1 min, ") and text.endswith("(in 2 h)")
    assert lifecycle.expiry_warning(row, grant, local_now)
