# SPDX-License-Identifier: 0BSD
"""A timer lock alone is not proof of visits."""

import threading
import time
from types import SimpleNamespace

import pytest

from dot_bridge import compute_maintenance as timer
from dot_bridge import compute_record


def row(now):
    return dict(
        state="running",
        create_at=now - 3600,
        compute=dict(schema=2, admission="admitted", alias="box", timer={"last_tick": now - 1500}),
    )


@pytest.mark.parametrize("ended", [True, False])
def test_new_generation_gets_the_next_pass(tmp_path, monkeypatch, ended):
    now = time.time()
    rows = {str(i): row(now) for i in range(4)}
    release = threading.Event()
    ready = {key: threading.Event() for key in rows}
    seen = threading.Event()
    notes = {}

    def check(worker, record, **kw):
        if worker == "new":
            seen.set()
            return
        compute_record.step("checking the machine")
        ready[worker].set()
        release.wait(10)

    manager = SimpleNamespace(home=tmp_path, records=lambda **kw: rows, _check_lease=check)
    visits = timer.Visits(lambda: manager)
    monkeypatch.setattr(timer, "note", lambda m, w, **kw: notes.update({w: kw}))
    try:
        visits.look()
        assert all(event.wait(3) for event in ready.values())
        if ended:
            rows.clear()
        else:
            for worker in visits.started:
                visits.started[worker] -= 25 * 60
        rows["new"] = row(now)
        visits.look()
        assert seen.wait(1)
        if not ended:
            assert len(notes) == 4
            assert "checking the machine" in timer.problem_text(notes["0"])
    finally:
        release.set()
        for thread in visits.threads.values():
            thread.join(3)


def test_visit_leaves_a_hung_renewal(tmp_path, monkeypatch):
    calls = []
    manager = SimpleNamespace(home=tmp_path, _check_lease=lambda *a, **kw: calls.append("checked"))
    visits = timer.Visits(lambda: manager)
    renewal = SimpleNamespace(
        join=lambda timeout=None: calls.append(timeout), is_alive=lambda: True, failed=None, unavailable=False
    )
    monkeypatch.setattr(timer, "note", lambda *a, **kw: calls.append(kw))
    visits.visit("box", row(time.time()), renewal)
    assert calls[0] == timer.RENEW_BUDGET_S
    assert calls[1]["failed"]["step"] == "renewal"


def test_resolver_obeys_deadline(monkeypatch):
    from dot_bridge.upstream import request_deadline
    import socket

    release = threading.Event()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: release.wait(5))
    try:
        with timer.bounded_dns(), request_deadline(time.monotonic() + 0.05), pytest.raises(TimeoutError):
            socket.getaddrinfo("example.invalid", 443)
    finally:
        release.set()
