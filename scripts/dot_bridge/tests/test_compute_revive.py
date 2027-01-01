# SPDX-License-Identifier: 0BSD
"""A renewal brings a deleted machine back at the service. Nobody may find that out by its bill."""

import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_compute_routes import admitted_row

from dot_bridge import compute_draft, compute_lifecycle, compute_maintenance

HOUR = 3600
SAVED = {"replacement": {"id": "r1", "handle": HANDLE}}


@pytest.fixture
def service(lease, monkeypatch):  # noqa: F811
    """The service as it was measured: deleted, with an end in the future. A renewal then makes it run again."""
    clock, real = [0.0], time.time
    monkeypatch.setattr(time, "time", lambda: real() + clock[0])
    started = []
    monkeypatch.setattr(compute_maintenance, "spawn", lambda home: started.append(home))
    f, m = lease, lease.m
    s = SimpleNamespace(m=m, lease=lease, clock=clock, started=started, phase="running", grant=int(time.time()) + 5000)
    s.log, s.on_resume, s.fault = [], lambda: None, None
    f.row["compute"]["publication"]["name"] = f.cfg["name"] = "dot-bridge compute"
    row = admitted_row(f, grant=s.grant, ttl_seconds=12 * HOUR, alias="dev")

    def arrive():
        """The renewal reaches the service."""
        s.phase, s.grant = "running", int(time.time()) + 6 * HOUR
        s.log.append("resume")

    def unary(method, request, **options):
        if method.endswith("ResumeManagedEnvironment"):
            s.on_resume()
            arrive()
            return {}
        assert method.endswith("ReadEnvironmentSpec"), method
        return spec(row, s.grant)

    def call(name, request):
        if s.fault:
            raise s.fault
        if name == "DISCARD_ONBOARDING":
            assert request["expected_revision"] == int(f.live["draft"]["revision"])
            s.phase = "deleted"
            s.log.append("discard")
            return {}
        return f.reply

    s.arrive = arrive
    m.asb.unary.side_effect = unary
    f.service._call.side_effect = call
    m.service.status.side_effect = lambda *a, **k: {
        "phase": s.phase,
        "status": "connected" if s.phase == "running" else "offline",
    }
    s.down = lambda **options: compute_lifecycle.down(m, HANDLE, lambda text: None, **options)
    s.visits = compute_maintenance.Visits(lambda: m)

    def visit(later=0):
        clock[0] += later
        again = s.visits.look()
        for thread in getattr(s.visits, "ended", {}).values():
            thread.join(20)
        return again

    s.visit = visit
    return s


def renewal(s):
    """`compute extend` in a thread, as far as its request. Its answer waits for `go`."""
    sent, go = threading.Event(), threading.Event()

    def hold():
        sent.set()
        assert go.wait(30)

    s.on_resume = hold
    done = []
    thread = threading.Thread(target=lambda: done.append(compute_lifecycle.compute_extend(s.m, HANDLE)))
    thread.start()
    assert sent.wait(20), done
    return SimpleNamespace(thread=thread, go=go, done=done)


def end_by(s, monkeypatch, who):
    if who == "down":
        return s.down(skip_copy=True)
    if who == "replace --end-old":
        from dot_bridge import compute_save

        monkeypatch.setattr(compute_save, "check_before_discard", lambda *a: None)
        monkeypatch.setattr(compute_draft, "stop", compute_draft._stop)  # Without the other machine.
        monkeypatch.setattr("dot_bridge.compute_replace.after_end", lambda *a: None)
        return s.down(skip_copy=True, saved_source=SAVED)
    compute_lifecycle.request_retirement(s.m, HANDLE, True)
    if who == "reap":
        return compute_lifecycle.command(s.m, "reap", HANDLE)
    return s.m._check_lease(HANDLE, s.m.record(HANDLE)), 0


@pytest.mark.parametrize("who", ["down", "replace --end-old", "reap", "timer"])
@pytest.mark.parametrize("answer", ["given", "lost"])
def test_the_end_waits_for_a_renewal_that_was_sent(service, monkeypatch, who, answer):
    s = service
    if who.startswith("replace"):
        row = s.m.record(HANDLE)
        row["compute"]["replacement_retire"] = "r1"
        s.m._store(HANDLE, row)
    sent = renewal(s)
    if answer == "lost":
        hold, s.on_resume = s.on_resume, None

        def lose():
            raise TimeoutError("The answer was lost.")

        real = s.m.asb.unary.side_effect

        def unary(method, request, **options):
            reply = real(method, request, **options)
            return lose() if method.endswith("ResumeManagedEnvironment") else reply

        s.m.asb.unary.side_effect = unary
        s.on_resume = hold
    timer = threading.Timer(1, sent.go.set)
    timer.start()
    ended = end_by(s, monkeypatch, who)
    sent.thread.join(30)
    assert s.log == ["resume", "discard"] and s.phase == "deleted", (s.log, ended)
    assert s.m.record(HANDLE) is None


def test_the_journal_of_a_killed_renewal_is_waited_for(service, monkeypatch):
    """Its program ended after the request. Nobody holds the lock, and the request arrives two seconds later."""
    s = service
    row = s.m.record(HANDLE)
    row["compute"]["renewal"] = dict(attempt_at=time.time(), observed_grant=s.grant, dispatched=True)
    s.m._store(HANDLE, row)
    arrival = threading.Timer(2, s.arrive)
    arrival.start()
    assert s.down(skip_copy=True)[1] == 0
    arrival.join()
    assert s.log == ["resume", "discard"] and s.phase == "deleted"


OTHER_PROCESS = """
import sys, time
from pathlib import Path
from dot_bridge.compute_record import LeaseFileLock
with LeaseFileLock(sys.argv[1], timeout=5, mode=0o600):
    print("held", flush=True)
    sys.stdin.readline()
    time.sleep(1)
    Path(sys.argv[2]).touch()
"""


def test_the_end_waits_for_the_renewal_of_another_process(service, tmp_path):
    s, mark = service, tmp_path / "answered"
    path = s.m.path.parent / f"{HANDLE}.renewal.lock"
    with subprocess.Popen(
        [sys.executable, "-c", OTHER_PROCESS, str(path), str(mark)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other:
        assert other.stdout.readline().strip() == "held"
        other.stdin.write("go\n")
        other.stdin.flush()
        seen = []
        real = s.lease.service._call.side_effect

        def call(name, request):
            if name == "DISCARD_ONBOARDING":
                seen.append(mark.exists())
            return real(name, request)

        s.lease.service._call.side_effect = call
        assert s.down(skip_copy=True)[1] == 0
    assert seen == [True]


def test_an_end_without_a_renewal_costs_no_time_and_no_read(service):
    s = service
    begun = time.monotonic()
    assert s.down(skip_copy=True)[1] == 0
    assert time.monotonic() - begun < 4
    asked = [call.args[0].rsplit("/", 1)[1] for call in s.m.asb.unary.call_args_list]
    assert "ReadEnvironmentSpec" not in asked and s.log == ["discard"]


@pytest.mark.parametrize("phase", ["deleted", "deleting"])
def test_no_renewal_of_a_machine_that_is_being_ended(service, phase):
    """Another PC ended it. The proof that precedes every renewal reads its phase already."""
    s = service
    s.phase = phase
    out, code = compute_lifecycle.compute_extend(s.m, HANDLE)
    assert code == 1 and not s.log and "machine" in out["detail"], out
    s.clock[0] += 4000
    with pytest.raises(Exception, match="machine"):
        compute_lifecycle.renew(s.m, HANDLE, None, compute_maintenance.VISIT_WORK_S)
    assert not s.log
