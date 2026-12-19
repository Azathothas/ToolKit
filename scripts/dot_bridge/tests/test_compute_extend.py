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
    assert out["handle"] == HANDLE and out["expires_at"] == lifecycle.utc(2900)
    assert out["service_expires_at"] == lifecycle.utc(9000)
    assert [call.args[0].split("/")[-1] for call in m.asb.unary.call_args_list] == [
        "ReadEnvironmentSpec",
        "ResumeManagedEnvironment",
        "ReadEnvironmentSpec",
    ]
    assert m.record(HANDLE)["compute"]["ttl_seconds"] == 1900


def test_extend_reuses_sufficient_grant_without_shortening(running):
    m, row = running.m, running.row
    m.asb.unary.return_value = spec(row, 2000)
    out, code = lifecycle.compute_extend(m, HANDLE, "1m")
    assert code == 0 and out["expires_at"] == lifecycle.utc(1500)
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


def test_expired_grant_and_skew(running):
    m, row = running.m, running.row
    m.asb.unary.return_value = spec(row, 1099)
    out, code = lifecycle.compute_extend(m, HANDLE, "1h")
    assert code and "expired" in out["detail"] and m.asb.unary.call_count == 1
    runtime_env.note_clock_offset(120, "fixture")
    out, code = lifecycle.compute_extend(m, HANDLE, "1h")
    assert code and "clock skew" in out["detail"] and m.asb.unary.call_count == 1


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
