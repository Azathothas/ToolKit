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


@pytest.mark.parametrize("skew", [-8 * 3600, 8 * 3600])
def test_running_record_gives_both_timer_versions_the_same_deadline(lease, skew):  # noqa: F811
    now = 1800000000
    row = lease.m.record(HANDLE)
    row["create_at"] = now + skew
    row["compute"].update(service_allocated_at=now, ttl_seconds=8 * 3600)
    lease.m._store(HANDLE, row)
    stored = lease.m.record(HANDLE)
    # Both released compute timers read exactly these fields in renewal_due.
    assert stored["create_at"] + stored["compute"]["ttl_seconds"] == now + 8 * 3600


def test_timer_recovers_after_verification_before_grant_publication(lease):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row

    manager = lease.m
    now = 1800000000
    grant = now + 1200
    renewed = grant + 21600
    row = admitted_row(lease, clock=now - 3600, grant=grant, ttl_seconds=12 * 3600)
    row["compute"]["renewal"] = dict(
        attempt_at=now - 180, observed_grant=grant, dispatched=True, verified_grant=renewed
    )
    manager._store(HANDLE, row)

    def read(method, request, **options):
        assert method.endswith("/ReadEnvironmentSpec"), method
        return spec(row, renewed)

    manager.asb.unary.side_effect = read
    assert lifecycle.renew(manager, HANDLE, now, ahead=3600)
    assert manager.record(HANDLE)["compute"]["grant"] == renewed


@pytest.mark.parametrize("verified", [False, True])
def test_restart_after_original_deadline_finds_the_live_quiet_grant(lease, verified):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row

    now = 1800000000
    stale, actual = now - 5, now + 21600
    row = admitted_row(lease, clock=now - 3600, grant=stale, quiet_until=now + 43200)
    previous = dict(dispatched=True, attempt_at=now - 90, observed_grant=stale)
    if verified:
        previous["verified_grant"] = actual
    row["compute"]["renewal"] = previous
    lease.m._store(HANDLE, row)

    def read(method, *args, **kwargs):
        assert method.endswith("/ReadEnvironmentSpec")
        return spec(row, actual)

    lease.m.asb.unary.side_effect = read
    assert lifecycle.renew(lease.m, HANDLE, now, ahead=3600)
    assert lease.m.record(HANDLE)["compute"]["grant"] == actual


def test_expired_attempt_without_extension_is_checked_once(lease):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row

    now = 1800000000
    grant = now - 5
    row = admitted_row(lease, clock=now - 3600, grant=grant, quiet_until=now + 43200)
    row["compute"]["renewal"] = dict(dispatched=True, attempt_at=now - 90, observed_grant=grant)
    lease.m._store(HANDLE, row)
    lease.m.asb.unary.side_effect = [spec(row, grant)]
    for clock in (now, now + 5):
        assert not lifecycle.renew(lease.m, HANDLE, clock, ahead=3600)
    assert lease.m.asb.unary.call_count == 1


def test_bad_service_timestamp_does_not_destroy_a_legacy_deadline(lease):  # noqa: F811
    row = lease.m.record(HANDLE)
    row.update(create_at=1800000000)
    row["compute"].update(service_allocated_at="unreadable")
    lease.m._store(HANDLE, row)
    assert lease.m.record(HANDLE)["create_at"] == 1800000000


@pytest.mark.parametrize("setting", ["quiet", "keep"])
def test_clock_step_on_wake_preserves_requested_renewal(monkeypatch, setting):
    from types import SimpleNamespace
    from dot_bridge import runtime_env

    start = 1800000000
    elapsed = 0
    wall = start
    clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: 0, CLOCK_BOOTTIME=7, clock_gettime=lambda _: elapsed)
    monkeypatch.setattr(runtime_env, "time", clock)
    monkeypatch.setattr(runtime_env, "_SKEW", {})
    runtime_env.note_clock_offset(0, "date_header")
    grant = start + 5 * 3600 + 1200
    member = dict(ttl_seconds=3600, grant=grant)
    if setting == "quiet":
        member["quiet_until"] = grant + 3600
    else:
        member["keep"] = {"until": grant + 3600, "set_at": start}
    row = dict(state="running", create_at=start, compute=member)
    elapsed = 5 * 3600
    wall += elapsed + 3 * 3600
    assert lifecycle.service_time(wall) == grant - 1200
    assert lifecycle.timer_renewal_due(row, wall, 5400)


def test_a_timed_out_dispatch_can_take_ninety_seconds_to_become_visible(lease):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row

    now = 1800000000
    grant = now + 1200
    row = admitted_row(lease, clock=now - 3600, grant=grant, ttl_seconds=43200)
    sent = []

    def rpc(method, request, **options):
        if method.endswith("/ReadEnvironmentSpec"):
            return spec(row, grant + 21600 if elapsed >= 90 else grant)
        assert method.endswith("/ResumeManagedEnvironment")
        sent.append(elapsed)
        raise TimeoutError

    lease.m.asb.unary.side_effect = rpc
    for elapsed in (0, 30, 70, 95):
        try:
            lifecycle.renew(lease.m, HANDLE, now + elapsed, ahead=5400)
        except TimeoutError:
            pass
    assert sent == [0]
    assert lease.m.record(HANDLE)["compute"]["grant"] == grant + 21600


def test_missing_service_date_cannot_end_an_ordinary_lease(monkeypatch):
    from dot_bridge import compute_draft, runtime_env

    runtime_env.reset_clock_skew()
    monkeypatch.setattr(lifecycle.time, "time", lambda: 90000)
    assert not compute_draft.confirmed_expiry({"compute": {}}, 10000)


@pytest.mark.parametrize("skew", [-8 * 3600, 8 * 3600])
def test_timer_queries_missing_date_before_skipping_a_kept_lease(lease, monkeypatch, skew):  # noqa: F811
    from dot_bridge import runtime_env
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row

    start = 1800000000
    grant = start + 2400
    monkeypatch.setattr(lifecycle.time, "time", lambda: start + skew)
    row = admitted_row(lease, clock=start - 3600, grant=grant, ttl_seconds=43200)
    runtime_env.reset_clock_skew()
    lease.m.service.status.service_offset = lease.m.asb.unary.service_offset = lambda: -skew
    lease.m.asb.unary.side_effect = [spec(row, grant), {}, spec(row, start + 21600)]
    assert lifecycle.timer_renewal_due(row, start + skew, 5400)
    assert lifecycle.renew(lease.m, HANDLE, ahead=5400)
    assert lease.m.record(HANDLE)["compute"]["grant"] == start + 21600


def test_legacy_stop_time_from_a_slow_clock_cannot_end_a_lease(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_draft, runtime_env

    row = lease.m.record(HANDLE)
    row["compute"].update(grant=86400, stopped_since=1000)
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(lifecycle.time, "time", lambda: 2000)
    runtime_env.note_clock_offset(28000, "date_header")
    assert not compute_draft.has_ended(lease.m, HANDLE, row, "stopped", patience=True)


@pytest.fixture(params=[-5 * 3600, 0, 5 * 3600], ids=["slow", "accurate", "fast"])
def undated(monkeypatch, request):
    from test_compute_draft import DatedReply
    from dot_bridge import runtime_env

    wall = [1800000000 + request.param]
    monkeypatch.setattr(lifecycle.time, "time", lambda: wall[0])
    monkeypatch.setattr(DatedReply, "response_date", lambda self: None)
    runtime_env.reset_clock_skew()
    return wall


@pytest.mark.parametrize("action", ["timer", "extend"])
@pytest.mark.parametrize("phase", ["running", "deleted"])
def test_undated_renewal_obeys_service_phase(lease, undated, action, phase):  # noqa: F811
    from test_compute_lifecycle import spec
    from test_compute_routes import admitted_row
    from dot_bridge.errors import BridgeError

    start = 1800000000
    grant = start + 5 * 3600 + 600
    lease.row["compute"]["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
    row = admitted_row(lease, clock=start - 6 * 3600, grant=grant, ttl_seconds=24 * 3600)
    lease.m.service.status.return_value = {"phase": phase, "status": "connected"}
    resumed = []

    def rpc(method, request, **options):
        if method.endswith("/ReadEnvironmentSpec"):
            return spec(row, grant + 600 if resumed else grant)
        assert method.endswith("/ResumeManagedEnvironment")
        resumed.append(request)
        return {}

    lease.m.asb.unary.side_effect = rpc
    if action == "extend":
        out, code = lifecycle.compute_extend(lease.m, HANDLE)
        assert (code == 0) == (phase == "running"), out
    elif phase == "running":
        assert lifecycle.renew(lease.m, HANDLE, ahead=11 * 3600)
    else:
        with pytest.raises(BridgeError, match="deleted"):
            lifecycle.renew(lease.m, HANDLE, ahead=11 * 3600)
    assert len(resumed) == int(phase == "running")
    if resumed:
        assert lease.m.record(HANDLE)["compute"]["grant"] == grant + 600
        if action == "extend":
            # The two ownership checks already received a service response.
            assert lease.m.service.status.call_count == 2


@pytest.mark.parametrize("option", ["duration", "until"])
def test_undated_keep_records_deadline(lease, monkeypatch, undated, option):  # noqa: F811
    from test_compute_routes import admitted_row
    from dot_bridge import compute_maintenance

    admitted_row(lease)
    monkeypatch.setattr(compute_maintenance, "ensure", lambda home: {})
    end = undated[0] + 3600 if option == "duration" else 1800000000 + 6 * 3600
    value = "1h" if option == "duration" else lifecycle.utc(end)
    out, code = lifecycle.keep(lease.m, HANDLE, **{option: value})
    assert code == 0, out
    assert lease.m.record(HANDLE)["compute"]["keep"]["until"] == end


def test_undated_down_waits_for_stopped_machine(lease, undated):  # noqa: F811
    from test_compute_routes import admitted_row
    from dot_bridge.compute_draft import STOPPED_PATIENCE_S

    admitted_row(lease, clock=1800000000, grant=1800000000 + 6 * 3600, checkpoint_required=True)
    lease.m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    out, code = lifecycle.command(lease.m, "down", HANDLE)
    assert code == 1 and lease.m.record(HANDLE)["compute"].get("stopped_since") == undated[0], out
    undated[0] += STOPPED_PATIENCE_S
    out, code = lifecycle.command(lease.m, "down", HANDLE)
    assert code == 0 and out["state"] == "released", out


def test_switching_clock_source_restarts_stop_patience(lease, monkeypatch, caplog):  # noqa: F811
    from dot_bridge import compute_draft, runtime_env

    row = lease.m.record(HANDLE)
    wall = 1800000000
    row["compute"]["grant"] = wall + 86400
    monkeypatch.setattr(lifecycle.time, "time", lambda: wall)
    monkeypatch.setattr(compute_draft, "_undated_notice_logged", False, raising=False)
    caplog.set_level("INFO", logger=compute_draft.__name__)
    for offset in (None, 5 * 3600, None):
        if offset is None:
            runtime_env.reset_clock_skew()
        else:
            runtime_env.note_clock_offset(offset, "date_header")
        assert not compute_draft.has_ended(lease.m, HANDLE, row, "stopped", patience=True)
        assert row["compute"]["stopped_since"] == pytest.approx(wall + (offset or 0), abs=1, rel=0)
    assert sum("without a usable Date" in record.message for record in caplog.records) == 1
