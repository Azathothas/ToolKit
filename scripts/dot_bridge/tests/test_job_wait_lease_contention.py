# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

import pytest

from dot_bridge import compute_admission, compute_calls, compute_job


def test_job_wait_does_not_spend_five_seconds_retrying_a_one_second_wait(monkeypatch):
    now = [10.0]

    def sleep(seconds):
        now[0] += seconds

    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(compute_job, "time", clock)
    monkeypatch.setattr(compute_calls, "time", clock)
    monkeypatch.setattr(compute_calls, "ensure_for_leases", lambda _: None)
    monkeypatch.setattr(
        compute_admission, "connect", lambda *args: ({"reason": "lease_busy", "error_class": "transient"}, 1)
    )
    out, _ = compute_job.tool(None, "dev", "wait", name="run", timeout_s=1)
    assert out["reason"] == "wait_timeout"
    assert now[0] <= 11


def test_job_wait_reports_expiry_during_service_lookup(monkeypatch):
    now = [10.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])

    def expired(*args):
        now[0] += 1
        return {"reason": "TimeoutError", "error_class": "refused"}, 1, None, None

    monkeypatch.setattr(compute_job, "time", clock)
    monkeypatch.setattr(compute_calls, "_connect", expired)
    out, _ = compute_job.tool(None, "dev", "wait", name="run", timeout_s=1)
    assert out["reason"] == "wait_timeout" and out["next"]["tool"] == "compute_job"


def test_job_wait_bounds_the_inner_admission_retry(tmp_path, monkeypatch):
    from filelock import Timeout
    from dot_bridge import compute_session

    now = [10.0]

    def sleep(seconds):
        now[0] += seconds

    def locked(*args):
        raise Timeout("lease")

    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    for module in (compute_job, compute_calls, compute_admission):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(compute_calls, "ensure_for_leases", lambda _: None)
    monkeypatch.setattr(compute_session, "resolve_handle", lambda *args: "env-" + "a" * 32)
    monkeypatch.setattr(compute_admission, "login_row", locked)
    report, _ = compute_job.tool(SimpleNamespace(home=tmp_path), "dev", "wait", name="run", timeout_s=1)
    assert report["reason"] == "wait_timeout"
    assert now[0] == 11


def test_busy_lease_lock_honors_remaining_connection_time(tmp_path, monkeypatch):
    from dot_bridge import compute_record
    from dot_bridge.upstream import request_deadline

    seen = []

    def acquire(self, timeout=None, *args, **kwargs):
        seen.append(self.timeout if timeout is None else timeout)
        raise compute_record.Timeout(self.lock_file)

    monkeypatch.setattr(compute_record.FileLock, "acquire", acquire)
    lock = compute_record.LeaseFileLock(str(tmp_path / "state.lock"), timeout=30)
    with request_deadline(compute_record.time.monotonic() + 1), pytest.raises(compute_record.Timeout):
        lock.acquire()
    assert 0 <= seen[0] <= 1


def test_timed_connection_shares_the_deadline_with_the_ssh_backend(monkeypatch):
    from dot_bridge.upstream import request_deadline

    now = [10.0]
    monkeypatch.setattr(compute_calls, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(compute_calls, "ensure_for_leases", lambda _: None)

    def connect(manager, args):
        now[0] += 0.75
        assert args.capture.remaining() == 0.25
        return {"reason": "test_refusal"}, 1

    monkeypatch.setattr(compute_admission, "connect", connect)
    with request_deadline(11):
        compute_calls.run(None, "dev", ["true"], timeout_ms=1000)
