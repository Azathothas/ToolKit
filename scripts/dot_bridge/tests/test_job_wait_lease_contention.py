# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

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
