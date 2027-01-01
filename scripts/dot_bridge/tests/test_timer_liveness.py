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
        assert seen.wait(10)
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


@pytest.mark.parametrize("case", ["silent", "new", "quiet", "visited", "repair", "copy", "other", "outage"])
def test_check_and_doctor_use_visit_age(tmp_path, monkeypatch, case):
    import sys
    import psutil
    from dot_bridge import compute_autostart as auto

    now = time.time()
    lease = row(now)
    worker = "env-" + "a" * 32
    rows = {worker: lease}
    directory = tmp_path / ".dot_bridge/env"
    directory.mkdir(parents=True)
    owner = dict(pid=123, since=now - (10 if case == "new" else 3600), action="lease timer", schema=2)
    if case == "visited":
        lease["compute"]["timer"]["last_tick"] = now
    if case == "quiet":
        lease["compute"]["quiet_until"] = now + 600
    if case == "outage":
        lease["compute"]["timer"]["failed"] = {"step": "check", "at": now}
    work = {
        "pid": 123,
        "since": now - 1200,
        "timer": True,
        "step": "copying the declared outputs" if case == "copy" else "starting the guest",
        "repairing": case == "repair",
    }
    monkeypatch.setattr(
        timer,
        "holder",
        lambda path: (
            owner if str(path).endswith("compute-timer.lock") else work if case in ("repair", "copy") else None
        ),
    )
    monkeypatch.setattr(timer, "alive", lambda home: True)
    monkeypatch.setattr(auto, "state", lambda home: auto.ON)
    monkeypatch.setattr(auto, "leases", lambda home: rows)
    python = str(tmp_path / "other/python") if case == "other" else sys.executable
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(
            cmdline=lambda: [python, "-I", "-m", "dot_bridge.compute_maintenance", str(tmp_path.resolve())]
        ),
    )
    health = auto.timer_health(tmp_path)
    assert ("box" in health.get("held", "")) == (case in ("silent", "other"))
    status = auto.Leases.check(tmp_path, None)
    assert status["timer"] == ("restart_requested" if case == "silent" else "running")
    if case == "silent":
        assert timer.ensure(tmp_path, rows) == "restart_requested"
        assert (directory / "compute-timer.restart").is_file()
    else:
        assert not (directory / "compute-timer.restart").exists()


def test_healthy_check_reuses_snapshot_and_skips_work_files(tmp_path, monkeypatch):
    from dot_bridge import compute_autostart as auto
    from dot_bridge import compute_draft

    now = time.time()
    rows = {str(i): row(now) for i in range(100)}
    for lease in rows.values():
        lease["compute"]["timer"]["last_tick"] = now
    reads = []
    monkeypatch.setattr(auto, "leases", lambda home: reads.append(home) or rows)
    monkeypatch.setattr(timer, "spawn", lambda home: None)
    monkeypatch.setattr(timer, "holder", lambda path: pytest.fail("healthy timer needs no process inspection"))
    monkeypatch.setattr(compute_draft, "service_time", lambda t: pytest.fail("no quiet lease needs the service clock"))
    assert auto.Leases.check(tmp_path, None)["timer"] == "running"
    assert reads == [tmp_path]


def test_restart_waits_for_progress_but_not_forever_for_renewal(tmp_path, monkeypatch):
    import os
    import json

    worker = "env-" + "c" * 32
    now = time.time()
    rows = {worker: row(now)}
    timer.restart_path(tmp_path).parent.mkdir(parents=True)
    request = dict(pid=os.getpid(), since=now - 4000, workers=[worker])
    timer.restart_path(tmp_path).write_text(json.dumps(request))
    monkeypatch.setattr(
        timer,
        "holder",
        lambda path: dict(request, action="lease timer") if str(path).endswith("compute-timer.lock") else None,
    )
    manager = SimpleNamespace(home=tmp_path, records=lambda **kw: rows)
    visits = timer.Visits(lambda: manager)
    attempt = SimpleNamespace(is_alive=lambda: True, begun=now)
    visits.renewals[worker] = attempt
    assert not timer.restart_due(tmp_path, visits)
    attempt.begun -= 1500
    assert timer.restart_due(tmp_path, visits)
    visits.renewals.clear()
    visits.threads[worker] = attempt
    visits.started[worker] = time.monotonic() - 3000
    progress = visits.progress[worker] = {"step": "copying the declared outputs", "protected": time.monotonic() - 1}
    copy = rows[worker]["compute"]["copy_progress"] = {"archive": "archive", "hashes": ["a"]}
    assert not timer.restart_due(tmp_path, visits)
    progress["protected"] = time.monotonic() - 1
    copy["hashes"].append("b")
    assert not timer.restart_due(tmp_path, visits)
    progress["protected"] = time.monotonic() - 1
    assert timer.restart_due(tmp_path, visits)


def test_finished_renewal_does_not_block_the_visit(tmp_path):
    calls = []
    manager = SimpleNamespace(home=tmp_path, _check_lease=lambda *a, **kw: calls.append("checked"))
    visits = timer.Visits(lambda: manager)
    renewal = SimpleNamespace(
        join=lambda timeout: calls.append("joined"), is_alive=lambda: False, failed=None, unavailable=False
    )
    visits.visit("box", row(time.time()), renewal)
    assert calls == ["checked"]


def test_overdue_request_waits_for_other_lease_progress(tmp_path, monkeypatch):
    import os
    from dot_bridge import compute_autostart as auto

    now = time.time()
    rows = {"silent": row(now), "busy": row(now)}
    busy = rows["busy"]["compute"]
    busy["timer"]["last_tick"] = now
    owner = dict(pid=123, action="lease timer", since=now - 5000)
    work = dict(pid=123, since=now - 4000, repairing=True, step="starting the guest")
    path = timer.restart_path(tmp_path)
    path.parent.mkdir(parents=True)

    def holder(lock):
        if str(lock).endswith("compute-timer.lock"):
            return owner
        if str(lock).endswith("busy.lock"):
            return work

    stopped = []
    monkeypatch.setattr(timer, "spawn", lambda home: None)
    monkeypatch.setattr(timer, "our_timer", lambda *args: True)
    monkeypatch.setattr(timer, "holder", holder)
    monkeypatch.setattr(auto, "leases", lambda home: rows)
    monkeypatch.setattr(auto, "stop_timer", lambda *a, expected: stopped.append(expected) or {"timer": "running"})

    def age():
        os.utime(path, (now - 600, now - 600))

    assert timer.ensure(tmp_path, rows) == "restart_requested"
    age()
    work.update(step="copying the declared outputs", repairing=False)
    busy["copy_progress"] = {"archive": "one", "hashes": ["first"]}
    assert timer.ensure(tmp_path, rows) == "restart_requested"
    age()
    busy["copy_progress"]["hashes"].append("second")
    assert timer.ensure(tmp_path, rows) == "restart_requested"
    age()
    busy["renewal"] = {"attempt_at": now}
    assert timer.ensure(tmp_path, rows) == "restart_requested"
    assert not stopped
    busy["renewal"]["attempt_at"] -= 600
    assert timer.ensure(tmp_path, rows) == "running"
    assert stopped == [owner]


@pytest.mark.parametrize("changed", ["birth", "command", "holder", "lock"])
def test_forced_stop_rechecks_timer_identity(tmp_path, monkeypatch, changed):
    import json
    import psutil
    import sys
    from dot_bridge import compute_autostart as auto, worker_plane

    owner = dict(pid=123, action="lease timer", since=time.time() - 5000)
    note = compute_record.note_path(timer.timer_lock(tmp_path).lock_file)
    note.parent.mkdir(parents=True)
    note.write_text(json.dumps(dict(owner, birth="first")))
    command = [sys.executable, "-I", "-m", "dot_bridge.compute_maintenance", str(tmp_path.resolve())]
    commands = iter([command, ["other", *command[1:]] if changed == "command" else command])
    held = iter([owner, dict(owner, since=owner["since"] + 1) if changed == "holder" else owner])
    locked = iter([True, changed != "lock"])
    process = SimpleNamespace(pid=123, cmdline=lambda: next(commands), terminate=lambda: pytest.fail("unsafe stop"))
    monkeypatch.setattr(psutil, "Process", lambda pid: process)
    monkeypatch.setattr(worker_plane, "_process_start", lambda pid: "second" if changed == "birth" else "first")
    monkeypatch.setattr(compute_record, "holder", lambda path: next(held))
    monkeypatch.setattr(timer, "alive", lambda home: next(locked))
    assert auto.stop_timer(tmp_path, False, expected=owner)["timer"] == "running"


@pytest.mark.parametrize("recent", [{}, {"other": 1234}])
def test_recovered_timer_stops_rereading_the_journal(tmp_path, recent):
    import json
    import os

    now = time.time()
    rows = {"box": row(now)}
    rows["box"]["compute"]["timer"]["last_tick"] = now
    path = timer.restart_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(dict(pid=os.getpid(), since=now - 4000, workers=["box"], recent=recent)))
    reads = []
    manager = SimpleNamespace(home=tmp_path, records=lambda **kw: reads.append(1) or rows)
    visits = timer.Visits(lambda: manager)
    assert not timer.restart_due(tmp_path, visits)
    assert not timer.restart_due(tmp_path, visits)
    assert len(reads) == 1
    if recent:
        assert json.loads(path.read_text())["recent"] == recent
    else:
        assert not path.exists()


def test_overdue_step_is_retried_after_a_failed_note(tmp_path, monkeypatch):
    import errno
    from dot_bridge.env_access import Environments

    worker = "env-" + "a" * 32
    manager = Environments(tmp_path, None, None)
    manager._store(worker, dict(row(time.time()), mode="draft"))
    visits = timer.Visits(lambda: manager)
    visits.threads[worker] = SimpleNamespace(is_alive=lambda: True)
    visits.started[worker] = time.monotonic() - timer.VISIT_BUDGET_S - 1
    visits.progress[worker] = {"step": "checking the machine"}

    def full(*args):
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_save", full)
        visits.look()
    assert "skipped" not in manager.record(worker)["compute"]["timer"]
    visits.look()
    assert manager.record(worker)["compute"]["timer"]["skipped"]["reason"] == "lease_visit_overdue"
