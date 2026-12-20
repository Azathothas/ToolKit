"""Regressions for the second compute dogfood fix round (CMP-17 to CMP-25)."""

import subprocess
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from filelock import Timeout
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as life
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import guest_up

REFUSED = "Guest kit operation failed. ConnectionRefusedError: [Errno 111] Connection refused"


def _never_admitted(f):
    row = f.m.record(HANDLE)
    row["compute"].update(guest_options={}, admission="certifying", checkpoint_required=True)
    f.m._store(HANDLE, row)
    return row


def _deleted_after_discard(f, monkeypatch):
    proofs = iter([(1, {"phase": "running"}), (1, {"phase": "running"}), (None, {"phase": "deleted"})])
    monkeypatch.setattr(draft, "proof", lambda *a, **kw: next(proofs))
    monkeypatch.setattr(f.service, "_call", lambda *a, **kw: {})
    monkeypatch.setattr(f.m, "_wait", lambda *a, **kw: {"phase": "deleted"})


def test_cmp24_never_admitted_lease_retires_when_the_supervisor_is_gone(lease, monkeypatch):
    f = lease
    row = _never_admitted(f)
    _deleted_after_discard(f, monkeypatch)
    monkeypatch.setattr(checkpoint, "copy_outputs", Mock(side_effect=BridgeError(REFUSED, code="environment_unverified")))
    result = draft.stop(f.m, HANDLE, row)
    assert result["incomplete_copy"]["reason"] == "never_admitted_guest_unreachable"
    assert "Connection refused" in result["incomplete_copy"]["detail"]
    assert result["lifecycle"]["state"] == "released"
    assert f.m.record(HANDLE) is None
    receipt = f.m.home / ".dot_bridge/compute-output" / HANDLE / HANDLE / "retirement.json"
    assert receipt.is_file()


def test_cmp24_a_refusal_that_is_not_a_transport_loss_still_blocks(lease, monkeypatch):
    f = lease
    row = _never_admitted(f)
    _deleted_after_discard(f, monkeypatch)
    monkeypatch.setattr(checkpoint, "copy_outputs", Mock(side_effect=BridgeError("Compute lease changed.")))
    with pytest.raises(BridgeError, match="lease changed"):
        draft.stop(f.m, HANDLE, row)
    assert f.m.record(HANDLE)["state"] == "cleanup_pending"


def test_cmp24_admitted_lease_gets_bounded_attempts_before_giving_up(lease):
    f = lease
    row = f.m.record(HANDLE)
    row["compute"].update(guest_options={}, admission="admitted")
    f.m._store(HANDLE, row)
    lost = BridgeError(REFUSED, code="environment_unverified")
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1000) is None
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1010) is None
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1050) is None  # three tries but under patience
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1200) == "guest_unreachable"
    assert draft.abandon_final_copy(f.m, HANDLE, row, BridgeError("Invalid checkpoint archive member.")) is None


def test_cmp19_timer_lock_contention_is_transient_and_retried(lease, monkeypatch):
    f = lease

    @contextmanager
    def busy(*_a, **_kw):
        raise Timeout("lease.lock")
        yield

    monkeypatch.setattr(life, "operation", busy)
    report, code = life.command(f.m, "down", HANDLE)
    assert code == 1
    assert report["state"] == "pending" and report["reason"] == "lease_busy"
    assert report["error_class"] == "transient" and report["retry_after_s"] == life.LEASE_BUSY_RETRY_S
    assert report["cleanup_wait"] is True
    assert ".lock" not in report["detail"]


def test_cmp19_down_repeats_down_through_contention_then_reaps(monkeypatch):
    calls = []
    replies = iter(
        [
            ({"reason": "lease_busy", "cleanup_wait": True, "retry_after_s": 0, "handle": HANDLE, "detail": "busy"}, 1),
            ({"reason": "environment_unverified", "cleanup_wait": True, "handle": HANDLE, "detail": "wait"}, 1),
            ({"state": "released", "handle": HANDLE}, 0),
        ]
    )

    def command(manager, action, worker, **kw):
        calls.append(action)
        return next(replies)

    monkeypatch.setattr(life, "command", command)
    monkeypatch.setattr(life.time, "sleep", lambda s: None)
    report, code = life.down(Mock(), HANDLE, lambda message: None)
    assert code == 0 and calls == ["down", "down", "reap"]


def test_cmp17_supervisor_reply_names_step_program_and_scrubbed_stderr():
    error = subprocess.CalledProcessError(
        60,
        ["/usr/bin/ssh", "-p", "2022", "root@127.0.0.1", "curl -fsSL https://pypi.org/simple/pip/"],
        stderr=b"curl: (60) SSL certificate problem via http://user:pw@10.1.2.3:3128\n",
    )
    detail = guest_up.describe(error)
    assert detail.startswith("ssh curl exited 60: curl: (60) SSL certificate problem")
    assert "10.1.2.3" not in detail and "pw@" not in detail and "http://" not in detail
    wrapped = guest_up.PodnetUnavailable("podnet egress unavailable")
    wrapped.__cause__ = error
    assert "cause: CalledProcessError: ssh curl exited 60" in guest_up.describe(wrapped)
    with pytest.raises(RuntimeError, match=r"ValueError at proxy forward \(passt\): passt requires"):
        guest_up.raise_for(
            {"error": "ValueError", "step": "proxy forward (passt)", "detail": "passt requires an HTTP forward proxy"}
        )
    with pytest.raises(guest_up.PodnetUnavailable, match="at guest HTTPS egress"):
        guest_up.raise_for({"error": "PodnetUnavailable", "step": "guest HTTPS egress (podnet)", "detail": "x"})


def test_cmp17_kit_detail_survives_the_client_boundary(monkeypatch):
    from dot_bridge import compute_guest

    tail = "RuntimeError: guest operation failed: CalledProcessError at guest trust: " + "x" * 450 + " END"
    manager = Mock()
    manager.service.execute.return_value = {"exit_code": 1, "stderr": "Traceback\n" + tail}
    with pytest.raises(BridgeError) as refusal:
        compute_guest.execute(manager, {"environment_id": "e"}, ["true"], 5)
    assert "at guest trust" in str(refusal.value) and "END" in str(refusal.value)


def test_cmp23_extend_renews_the_service_grant_when_the_guest_is_unreachable(lease, monkeypatch):
    from test_compute_lifecycle import spec

    from dot_bridge import compute_admission as admission

    m, row = lease.m, lease.row
    row.update(create_at=1000)
    row["compute"].update(
        ttl_seconds=500, grant=1600, admission="incomplete", guest_options={"alias": "dev"}, ssh={"port": 2022}
    )
    row["compute"]["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
    m._store(HANDLE, row)
    monkeypatch.setattr(life.time, "time", lambda: 1100)

    def supervisor_gone(*args):
        raise BridgeError(REFUSED, code="environment_unverified")

    monkeypatch.setattr(admission, "live_proof", supervisor_gone)
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
    out, code = life.compute_extend(m, HANDLE, "30m")
    assert code == 0, out
    assert out["reason"] == "lease_extended" and out["service_expires_at"] == life.utc(9000)
    assert "Guest unreachable" in out["guest"]
    assert m.record(HANDLE)["compute"]["ttl_seconds"] == 1900


def test_cmp23_status_of_a_live_lease_is_degraded_not_refused(lease, monkeypatch):
    m = lease.m

    def changed(*args, **kwargs):
        raise BridgeError("Compute admission changed.", code="environment_unverified")

    monkeypatch.setattr(life, "check_row", changed)
    out, code = life.command(m, "status", HANDLE)
    assert code == 1 and out["state"] == "degraded" and "admission changed" in out["detail"]


def test_cmp22_lease_row_change_is_retryable(lease, monkeypatch):
    from dot_bridge import compute_admission as admission
    from dot_bridge.compute_draft import LeaseRowChanged

    m = lease.m
    sampled = m.record(HANDLE)
    current = dict(sampled, state="cleanup_pending")
    m._store(HANDLE, current)
    with pytest.raises(LeaseRowChanged):
        admission.current_observation(m, HANDLE, sampled)
    assert admission.classify_failure(LeaseRowChanged("Compute lease changed.")).value != "definitive_refusal"


def test_cmp18_resume_ends_leftover_namespaces_of_this_lease_only(tmp_path, monkeypatch):
    import signal

    root = tmp_path / "workspace" / HANDLE
    proc = tmp_path / "proc"

    def task(pid, ppid, argv):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (proc / str(pid) / "stat").write_text(f"{pid} (x y) S {ppid} 1 1 0")

    task(100, 1, ["/workspace/compute-guest-in/bwrap", "--bind", str(root / "tmp"), "/tmp"])
    task(101, 100, ["bash", "dot-bridge-guest", "_decoys"])
    task(300, 1, ["/workspace/compute-guest-in/bwrap", "--bind", str(root / "tmp"), "/tmp"])
    task(301, 300, ["python3", "-IB", "/kit/guest_up.py", "_serve"])
    task(200, 1, ["/usr/bin/bwrap", "--bind", "/workspace/env-other/tmp", "/tmp"])
    task(201, 200, ["bash"])
    monkeypatch.setattr(guest_up.os, "getuid", lambda: (proc / "100").stat().st_uid, raising=False)
    killed = []
    assert guest_up.stale_namespaces(root, proc) == [100, 300]
    assert guest_up.reap_namespaces(root, proc, kill=lambda pid, sig: killed.append((pid, sig))) == [100, 300]
    assert sorted(killed) == [(p, getattr(signal, "SIGKILL", 9)) for p in (100, 101, 300, 301)]
