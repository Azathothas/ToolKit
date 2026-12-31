import errno
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec

from dot_bridge import cli, owned_compute, runtime_env
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge.errors import AuthError


@pytest.fixture
def running(lease, monkeypatch):  # noqa: F811
    row = lease.row
    row.update(create_at=1000)
    member = row["compute"]
    member.update(ttl_seconds=500, grant=1600, admission="incomplete", guest_options={"alias": "dev"})
    member["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(lifecycle.time, "time", lambda: 1100)
    return lease


@pytest.mark.parametrize("handle", [HANDLE, HANDLE + ".dbr", "dev", "dev.dbr"])
def test_extend_reads_back_one_resume(running, handle):
    m, row = running.m, running.row
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
    out, code = lifecycle.compute_extend(m, handle, "30m")
    assert code == 0, out
    assert out["handle"] == HANDLE and out["requested_expires_at"] == lifecycle.utc(2900)
    # The service ends the machine, not the requested lifetime.
    assert out["expires_at"] == out["service_expires_at"] == lifecycle.utc(9000)
    assert [call.args[0].split("/")[-1] for call in m.asb.unary.call_args_list] == [
        "ReadEnvironmentSpec",
        "ResumeManagedEnvironment",
        "ReadEnvironmentSpec",
    ]
    assert m.record(HANDLE)["compute"]["ttl_seconds"] == 1900
    from dot_bridge.events import read

    assert [r["kind"] for r in read(m.home, None)].count("lease.renewed") == 1


def test_extend_reuses_sufficient_grant_without_shortening(running):
    m, row = running.m, running.row
    m.asb.unary.return_value = spec(row, 2000)
    out, code = lifecycle.compute_extend(m, HANDLE, "1m")
    assert code == 0 and out["expires_at"] == lifecycle.utc(2000) and out["requested_expires_at"] == lifecycle.utc(1500)
    assert m.asb.unary.call_count == 1


def test_short_grant_and_refusal(running):
    m, row = running.m, running.row
    m.asb.unary.side_effect = [spec(row, 1600), AuthError("Renewal denied by owner.")]
    out, code = lifecycle.compute_extend(m, HANDLE, "30m")
    assert code == 1 and out["error_class"] == "definitive_refusal" and "denied by owner" in out["detail"]
    member = m.record(HANDLE)["compute"]
    assert member["admission_revision"] == 1 and member["ttl_seconds"] == 500
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 1700)]
    out, code = lifecycle.compute_extend(m, HANDLE, "30m")
    assert code == 1 and out["short_grant"] and out["expires_at"] == lifecycle.utc(1700)
    assert out["requested_expires_at"] == lifecycle.utc(2900)
    assert out["state"] == "degraded" and out["code"] == out["error_code"] == "short_grant"
    assert out["error"] == out["detail"] and out["next_argv"][-2:] == ["checkpoint", HANDLE]


def test_expired_grant_and_skew(running):
    m, row = running.m, running.row
    m.asb.unary.return_value = spec(row, 1099)
    out, code = lifecycle.compute_extend(m, HANDLE, "1h")
    assert code and "expired" in out["detail"] and m.asb.unary.call_count == 1
    m.asb.unary.service_offset = lambda: 120
    out, code = lifecycle.compute_extend(m, HANDLE, "1h")
    assert code and "expired" in out["detail"] and m.asb.unary.call_count == 2


def test_list_and_session_share_warning(running, capsys, monkeypatch):
    m, row = running.m, running.row
    row["compute"]["route_requested"] = "auto"
    m._store(HANDLE, row)
    m.asb.unary.return_value = spec(row, 1450)
    status, _ = lifecycle.command(m, "status", HANDLE)
    monkeypatch.setattr(owned_compute, "Environments", lambda *args: m)
    listing = owned_compute.inventory(m.home, running.backend, m.asb, offline=True)
    view = next(entry["compute"] for entry in listing["resources"] if entry["kind"] == "lease")
    assert view["expires_at"] == status["expires_at"] == lifecycle.utc(1450)
    assert view["warning"] == status["warning"]
    assert view["holder"] == status["holder"] == dict(handle=HANDLE, kind="draft", profile="current")
    with lifecycle.warn_during_command(m, HANDLE):
        captured = capsys.readouterr()
        assert not captured.out and view["warning"] in captured.err
    parser = cli._build_parser()
    assert parser.parse_args(["compute", "list", "--offline"]).offline
    assert parser.parse_args(["compute", "extend", HANDLE, "--ttl", "2h"]).ttl == "2h"


def test_warning_crosses_threshold_during_command(running, monkeypatch, capsys):
    import threading

    now = [1100]
    row = running.m.record(HANDLE)
    row["compute"].update(grant=3000, ttl_seconds=4000)
    running.m._store(HANDLE, row)
    monkeypatch.setattr(lifecycle.time, "time", lambda: now[0])
    printed = threading.Event()
    real_print = print

    def observed_print(*args, **kwargs):
        real_print(*args, **kwargs)
        printed.set()

    monkeypatch.setattr(lifecycle, "print", observed_print, raising=False)
    with lifecycle.warn_during_command(running.m, HANDLE):
        assert not printed.is_set()
        now[0] = 1201
        assert printed.wait(10)
    captured = capsys.readouterr()
    assert not captured.out and captured.err.count(lifecycle.utc(3000)) == 1


def test_lost_resume_reply_reconciled_before_retry(running):
    m, row = running.m, running.row
    m.asb.unary.side_effect = [spec(row, 1600), TimeoutError("Resume reply timed out."), spec(row, 9000)]
    failed, code = lifecycle.compute_extend(m, HANDLE, "30m")
    assert code and failed["error_class"] == "transient"
    assert m.record(HANDLE)["compute"]["ttl_seconds"] == 500
    confirmed, code = lifecycle.compute_extend(m, HANDLE, "30m")
    assert code == 0 and confirmed["requested_expires_at"] == lifecycle.utc(2900)
    assert m.asb.unary.call_count == 3


def test_admitted_lease_requires_fresh_live_evidence(running, monkeypatch):
    from dot_bridge import compute_admission as admission

    m = running.m
    row = m.record(HANDLE)
    row["compute"]["ssh"] = {"port": 2022}
    m._store(HANDLE, row)

    def denied(*args):
        raise AuthError("Fresh ownership proof denied.")

    monkeypatch.setattr(admission, "live_proof", denied)
    out, code = lifecycle.compute_extend(m, HANDLE, "30m")
    assert code and out["error_class"] == "definitive_refusal" and "proof denied" in out["detail"]
    assert m.record(HANDLE)["compute"]["admission_revision"] == 1
    m.asb.unary.assert_not_called()


def test_clock_step_after_ownership_proof_preserves_admission(running, monkeypatch):
    from dot_bridge import compute_admission as admission

    m, row = running.m, running.row
    member = row["compute"]
    member.update(ssh={"port": 2022}, admission="admitted", admission_revision=4)
    admission.stamp(member, HANDLE, {"boot_id": "fixture-boot"})
    admission.issue(member, "session")
    m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({"boot_id": "fixture-boot"}, 1600))
    m.asb.unary.side_effect = [{}, spec(row, 9000)]
    proof = lifecycle.proof

    def changed(*args, **kwargs):
        proof(*args, **kwargs)
        monkeypatch.setattr(lifecycle.time, "time", lambda: 1100 + 28800)
        m.asb.unary.service_offset = lambda: -28800

    monkeypatch.setattr(lifecycle, "proof", changed)
    out, code = lifecycle.compute_extend(m, HANDLE, "30m")
    assert code == 0, out
    after = m.record(HANDLE)["compute"]
    assert after["renewal"]["verified_grant"] == 9000
    assert after["admission_revision"] == 4 and after["tickets"]


@pytest.mark.parametrize("sample", ["missing", "stale"])
def test_extend_explains_clock_check_scope(running, monkeypatch, capsys, sample):
    if sample == "stale":
        with monkeypatch.context() as patch:
            patch.setattr(runtime_env, "_sample_clock", lambda: -runtime_env.CLOCK_SKEW_TTL_SECONDS - 1)
            runtime_env.note_clock_offset(120, "fixture")
    running.m.asb.unary.return_value = spec(running.row, 3000)
    out, code = lifecycle.compute_extend(running.m, HANDLE, "30m")
    assert code == 0
    assert "missing or stale" in out["clock_check_scope"]
    with pytest.raises(SystemExit) as help_exit:
        cli._build_parser().parse_args(["compute", "extend", "--help"])
    assert help_exit.value.code == 0
    assert out["clock_check_scope"] in " ".join(capsys.readouterr().out.split())


def test_renewal_refusal_redacts_private_address(running):
    from ipaddress import IPv4Address

    address = str(IPv4Address(0x0A000007))
    running.m.asb.unary.side_effect = [spec(running.row, 1600), AuthError(f"Renewal denied by {address}")]
    out, code = lifecycle.compute_extend(running.m, HANDLE, "30m")
    assert code == 1 and out["error_class"] == "definitive_refusal"
    assert out["detail"] == "Renewal denied by [redacted]"


def test_quiet_lease_skips_visit_and_renews_beyond_original_lifetime(running, monkeypatch):
    from dot_bridge import compute_maintenance, events

    m, row = running.m, running.row
    row["compute"].update(admission="admitted", keep={"off": True})
    m._store(HANDLE, row)
    monkeypatch.setattr(compute_maintenance, "ensure", lambda home: True)
    from dot_bridge import compute_fleet_look
    import json

    calls = []

    def confirm(manager, row, argv, limit, **opts):
        calls.append((limit, opts))
        return {"exit_code": 0, "stdout": json.dumps({"id": argv[-1], "state": "drained", "wait_s": 0.05})}

    monkeypatch.setattr(compute_fleet_look, "on_machine", confirm)
    receipt, code = lifecycle.quiet(m, HANDLE, lifecycle.utc(5000))
    assert calls == [(5, {"strict": True})] and receipt["probes_drained"]
    assert code == 0, receipt
    row = m.record(HANDLE)
    assert row["compute"]["keep"] == {"off": True}
    assert m._check_lease(HANDLE, row) is False
    assert lifecycle.command(m, "status", HANDLE)[0]["quiet_until"] == lifecycle.utc(5000)
    assert "lease.quiet" in [event["kind"] for event in events.read(m.home, None)]
    m.asb.unary.assert_not_called()
    m.asb.unary.side_effect = [spec(row, int(row["compute"]["grant"])), {}, spec(row, 6000)]
    assert lifecycle.renew(m, HANDLE, 1100, 1)
    assert m.record(HANDLE)["compute"]["grant"] == 6000
    monkeypatch.setattr(lifecycle.time, "time", lambda: 5001)
    runtime_env.note_clock_offset(0, "date_header")
    assert "quiet_until" not in lifecycle.projection(m.home, HANDLE, m.record(HANDLE))


def test_list_and_doctor_warn_from_44_lease_hours_after_a_recent_restart(running, monkeypatch):
    from dot_bridge import compute_autostart

    m, row = running.m, running.row
    now = 200000
    monkeypatch.setattr(lifecycle.time, "time", lambda: now)
    row["create_at"] = 1
    row["compute"].update(grant=now + 9000, admission="admitted", restarted={"count": 1, "container": True})
    monkeypatch.setattr(owned_compute, "Environments", lambda *args: m)
    for elapsed in (44 * 3600 - 1, 44 * 3600, 48 * 3600):
        row["create_at"] = now - elapsed
        row["compute"]["restarted"]["at"] = now - 3.6 * 3600
        m._store(HANDLE, row)
        listing = owned_compute.inventory(m.home, running.backend, m.asb, offline=True)
        view = next(item["compute"] for item in listing["resources"] if item["kind"] == "lease")
        warnings = compute_autostart.timer_health(m.home).get("uptime_warnings", [])
        assert bool(warnings) == ("outages may" in (view.get("warning") or "")) == (elapsed >= 44 * 3600)
        if warnings:
            assert "compute save" in view["warning"] and "fresh" in view["warning"]


def test_quiet_lease_refuses_job_queries_worker_polls_and_program_repair(running, monkeypatch):
    from dot_bridge import compute_calls, compute_host, compute_job, machines
    from dot_bridge.errors import BridgeError

    manager, row = running.m, running.row
    row["compute"].update(quiet_until=5000, admission="admitted")
    manager._store(HANDLE, row)

    def unexpected(*args, **kwargs):
        pytest.fail("quiet machine received an inspection")

    monkeypatch.setattr(compute_calls, "run", unexpected)
    monkeypatch.setattr(compute_host, "proof", unexpected)
    monkeypatch.setattr(
        machines, "machine", lambda home, name: {"host": HANDLE + ".dbr", "lease": "dev", "dir": "/work"}
    )
    monkeypatch.setattr(machines, "_by_tunnel", unexpected)
    report, code = compute_job.ask(manager, "dev", "list")
    assert code and report["reason"] == "lease_quiet"
    with pytest.raises(BridgeError, match="Quiet until"):
        machines.call(manager.home, "registered", "poll")
    report, code = compute_host.repair(manager, "dev", apply=True)
    assert code and report["reason"] == "lease_quiet"


@pytest.mark.parametrize("kept", [False, True])
def test_expiry_warning_has_a_runnable_renewal(running, monkeypatch, kept):
    from dot_bridge import compute_maintenance

    m, row = running.m, running.row
    row["compute"]["admitted_at"] = 1001
    if kept:
        row["compute"]["keep"] = lifecycle.keep_request()
    m._store(HANDLE, row)
    warning = lifecycle.projection(m.home, HANDLE, row)["warning"]
    command = warning.split("dot_bridge ")[1].split(".")[0]
    args = cli._build_parser().parse_args(command.split())
    assert args.handle == HANDLE
    if kept:
        m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
        assert args.compute_action == "extend" and args.ttl
        result, code = lifecycle.compute_extend(m, args.handle, args.ttl)
        assert not code and result["reason"] == "lease_extended"
    else:
        monkeypatch.setattr(compute_maintenance, "ensure", lambda home: None)
        assert args.compute_action == "keep" and args.keep_for
        result, code = lifecycle.keep(m, args.handle, duration=args.keep_for)
        assert not code and lifecycle.is_kept(m.record(HANDLE), 1600)


def test_expiry_warning_for_never_admitted_start(running):
    warning = lifecycle.projection(running.m.home, HANDLE, running.row)["warning"]
    assert "compute keep" not in warning
    args = cli._build_parser().parse_args(warning.split("dot_bridge ")[1].split(".")[0].split())
    assert args.compute_action == "up" and args.resume == HANDLE


@pytest.mark.parametrize("skew", [-28800, 28800])
def test_extend_uses_date_from_first_reply(running, monkeypatch, skew):
    manager, row = running.m, running.row
    monkeypatch.setattr(lifecycle.time, "time", lambda: 1100 + skew)
    grant = 1600
    sent = []

    def reply(method, request, **kwargs):
        nonlocal grant
        runtime_env.note_clock_offset(-skew, "date_header")
        if method.endswith("/ReadEnvironmentSpec"):
            return spec(row, grant)
        sent.append(request)
        grant = 9000
        return {}

    manager.service.status.service_offset = manager.asb.unary.service_offset = lambda: -skew
    manager.asb.unary.side_effect = reply
    out, code = lifecycle.compute_extend(manager, HANDLE, "30m")
    assert code == 0, out
    assert sent == [{"environment_id": row["environment_id"]}]
    assert abs(lifecycle.timestamp(out["requested_expires_at"]) - 2900) <= 1


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EIO])
def test_extend_sends_even_when_journal_cannot_be_written(running, monkeypatch, number):
    manager, row = running.m, running.row
    grant = 1590

    def reply(method, *args, **kwargs):
        nonlocal grant
        if method.endswith("/ResumeManagedEnvironment"):
            grant = 9000
            return {}
        return spec(row, grant)

    manager.asb.unary.side_effect = reply

    def fail(*args):
        raise OSError(number, "write failed")

    monkeypatch.setattr(manager, "_save", fail)
    out, code = lifecycle.compute_extend(manager, HANDLE)
    assert code and any(c.args[0].endswith("/ResumeManagedEnvironment") for c in manager.asb.unary.call_args_list), out
    assert out["service_expires_at"] == lifecycle.utc(9000)


@pytest.mark.parametrize("storage", ["state_lock", "map"])
def test_keep_attempts_one_grant_when_keep_cannot_be_stored(running, monkeypatch, storage):
    from unittest.mock import Mock
    from dot_bridge import compute_draft

    manager, row = running.m, running.row
    grant = 1600

    def reply(method, *args, **kwargs):
        nonlocal grant
        if method.endswith("/ResumeManagedEnvironment"):
            grant = 9000
            return {}
        return spec(row, grant)

    manager.asb.unary.side_effect = reply
    fail = Mock(side_effect=OSError(errno.ENOSPC, "full"))
    if storage == "state_lock":
        monkeypatch.setattr(compute_draft, "state", fail)
    else:
        monkeypatch.setattr(manager, "_save", fail)
    report, code = lifecycle.keep(manager, HANDLE)
    assert code and report["reason"] == "keep_unconfirmed"
    assert report["service_expires_at"] == lifecycle.utc(9000)
    assert "keep" not in manager.record(HANDLE)["compute"]


def test_keep_reports_offline_deadline_and_exact_command(running, monkeypatch):
    from dot_bridge import compute_maintenance

    monkeypatch.setattr(compute_maintenance, "ensure", lambda _: "running")
    out, code = lifecycle.keep(running.m, "dev")
    assert code == 0
    assert out["offline_until"] == out["service_expires_at"] == lifecycle.utc(1600)
    assert out["offline_extend_argv"][-3:] == ["extend", "dev", "--to-most"]
    assert out["offline_until"] in out["detail"] and "PC is off" in out["detail"]
