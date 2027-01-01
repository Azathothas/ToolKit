# SPDX-License-Identifier: 0BSD
"""A renewal brings a deleted machine back at the service. Nobody may find that out by its bill."""

import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_compute_routes import admitted_row

from dot_bridge import compute_draft, compute_lifecycle, compute_maintenance, events
from dot_bridge.errors import AsbRpcError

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
import sys
from pathlib import Path
from dot_bridge.compute_record import LeaseFileLock
with LeaseFileLock(sys.argv[1], timeout=5, mode=0o600):
    print("held", flush=True)
    sys.stdin.readline()
    Path(sys.argv[2]).touch()
"""


def test_the_end_waits_for_the_renewal_of_another_process(service, tmp_path, monkeypatch):
    from dot_bridge import compute_revive

    s, mark = service, tmp_path / "answered"
    path = s.m.path.parent / f"{HANDLE}.renewal.lock"
    with subprocess.Popen(
        [sys.executable, "-c", OTHER_PROCESS, str(path), str(mark)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other:
        assert other.stdout.readline().strip() == "held"
        seen, waits = [], []

        def waiting(text):
            """The other process gets its answer only when the end waits for it."""
            if not waits:
                other.stdin.write("go\n")
                other.stdin.flush()
            waits.append(text)

        monkeypatch.setattr(compute_revive, "step", waiting)
        real = s.lease.service._call.side_effect

        def call(name, request):
            if name == "DISCARD_ONBOARDING":
                seen.append(mark.exists())
            return real(name, request)

        s.lease.service._call.side_effect = call
        assert s.down(skip_copy=True)[1] == 0
    assert seen == [True] and waits


def test_an_end_without_a_renewal_costs_no_time_and_no_read(service, monkeypatch):
    from dot_bridge import compute_revive

    s, waits = service, []
    monkeypatch.setattr(compute_revive, "step", waits.append)  # Said before each pause.
    assert s.down(skip_copy=True)[1] == 0 and not waits
    asked = [call.args[0].rsplit("/", 1)[1] for call in s.m.asb.unary.call_args_list]
    assert "ReadEnvironmentSpec" not in asked and s.log == ["discard"]


def kinds(s):
    return [row["kind"] for row in events.read(s.m.home, None, fitness="route")]


@pytest.mark.parametrize("asleep", [0, 8 * HOUR], ids=["awake", "the PC slept"])
def test_a_renewal_that_arrives_after_the_end_is_ended_again(service, asleep):
    """From another PC, or from a network that held it back for 3 seconds. No journal of this PC names it."""
    s = service
    assert s.down(skip_copy=True)[1] == 0 and s.started == [s.m.home]
    assert s.visit() and s.log == ["discard"]  # The last lease is gone, and the timer stays.
    s.clock[0] += 3
    s.arrive()
    assert s.visit(2 + asleep) and s.log == ["discard", "resume", "discard"] and s.phase == "deleted"
    assert kinds(s) == ["lease.revived"]
    for _ in range(3):
        assert s.visit(31)
    assert not s.visit(31) and s.log.count("discard") == 2 and kinds(s) == ["lease.revived"]


@pytest.mark.parametrize("when", [1, 2])
def test_the_next_two_visits_look_again(service, when):
    s = service
    s.down(skip_copy=True)
    assert s.visit(5)
    for _ in range(when - 1):
        assert s.visit(30)
    s.arrive()
    s.visit(30)
    assert s.phase == "deleted" and s.log.count("discard") == 2


def test_an_ended_machine_is_looked_at_three_times(service):
    s = service
    s.down(skip_copy=True)
    before = s.m.service.status.call_count
    for later in (5, 1, 30, 1, 30, 1, 30):
        s.visit(later)
    assert s.m.service.status.call_count - before == 3


def test_the_commands_name_a_machine_that_cannot_be_ended(service, monkeypatch):
    from dot_bridge import compute_calls, compute_machine, owned_compute

    s = service
    s.down(skip_copy=True)
    s.arrive()
    s.fault = AsbRpcError("busy", status_code=503)
    assert s.visit(5) and s.phase == "running"
    out, code = compute_lifecycle.command(s.m, "status", HANDLE)
    assert code == 1 and out["reason"] == "ended_machine_runs" and out["next_argv"][-2:] == ["down", HANDLE]
    monkeypatch.setattr(owned_compute, "Environments", lambda *a: s.m)
    for offline in (True, False):
        report = owned_compute.inventory(s.m.home, s.lease.backend, s.m.asb, offline=offline)
        (row,) = [row for row in report["resources"] if row["kind"] == "ended_machine"]
        assert row["action_argv"][-2:] == ["down", HANDLE] and HANDLE in report["warning"]
        assert f"compute down {HANDLE}" in compute_machine.table(report)
    # The exit code says only whether the listing is complete.
    assert compute_calls.inventory(s.m, offline=True)[1] == 0
    out, code = s.down()
    assert code == 1 and out["state"] == "pending"
    s.fault = None
    out, code = s.down()
    assert code == 0 and out["reason"] == "machine_ended_again" and s.phase == "deleted"
    assert compute_lifecycle.command(s.m, "status", HANDLE)[1] == 0


def answered(listing):
    """The listing with the answers to all its questions. It never waits for them by itself."""
    for thread in threading.enumerate():
        if thread.name == "ended-check":
            thread.join(20)
    return listing


def listed(s, monkeypatch):
    from dot_bridge import compute_revive, container_lock, owned_compute

    running = compute_revive.Listing.running
    monkeypatch.setattr(compute_revive.Listing, "running", lambda self: running(answered(self)))
    monkeypatch.setattr(owned_compute, "Environments", lambda *a: s.m)
    monkeypatch.setattr(owned_compute, "compute_root", container_lock.compute_root)
    report = owned_compute.inventory(s.m.home, s.lease.backend, s.m.asb)
    return [row["name"] for row in report["resources"] if row["kind"] == "ended_machine"]


def test_the_list_finds_a_machine_that_came_back_between_two_looks(service, monkeypatch):
    s = service
    s.down(skip_copy=True)
    assert s.visit(5)
    s.started.clear()  # No timer runs now.
    s.arrive()
    assert listed(s, monkeypatch) == [HANDLE]
    assert s.started == [s.m.home]
    assert s.visit(5) and s.phase == "deleted"  # Its user has already asked for the end.


def test_the_list_asks_nothing_about_a_confirmed_end(service, monkeypatch):
    s = service
    s.down(skip_copy=True)
    while s.visit(31):
        pass
    before = s.m.service.status.call_count
    assert listed(s, monkeypatch) == [] and s.m.service.status.call_count == before


def test_the_list_asks_about_all_open_ends_at_once_and_waits_for_none(tmp_path):
    from dot_bridge import compute_revive

    names = [f"env-{n:032x}" for n in range(1, 11)]
    for folder in ("released", "ended"):
        (tmp_path / ".dot_bridge/env" / folder).mkdir(parents=True)
    for n, name in enumerate(names):
        known = dict(environment_id=name, draft_id="d", environment_config_id="c", account="mine", name=f"m{n}")
        known["account"] = "other" if n == 9 else "mine"
        (tmp_path / ".dot_bridge/env/released" / name).write_text(json.dumps({"machine": known}))
        (tmp_path / ".dot_bridge/env/ended" / name).write_text(json.dumps({"since": n, "left": 3}))
    together, go = threading.Barrier(9), threading.Event()

    def status(env_id, **options):
        together.wait(20)  # It opens only if eight questions are on their way at the same time.
        go.wait(20)
        return {"phase": "deleted"}

    manager = SimpleNamespace(home=tmp_path, service=SimpleNamespace(status=status))
    listing = compute_revive.Listing(manager, SimpleNamespace(name="mine"), {names[8]: {}}, offline=False)
    try:
        together.wait(20)
        assert listing.running() == [] and not listing.phases  # Nobody has answered yet.
    finally:
        go.set()
    assert set(answered(listing).phases) == set(names[:8])


def test_the_receipt_names_the_machine_and_an_old_one_stays_readable(service):
    s = service
    s.down(skip_copy=True)
    path = s.m.path.parent / "released" / HANDLE
    saved = json.loads(path.read_text())
    assert saved["machine"] == dict(
        environment_id="env-id",
        draft_id="draft",
        environment_config_id=s.lease.cfg["id"],
        account=s.lease.row["account"],
        name="dev",
    )
    assert "machine" not in s.m.released_status(HANDLE)
    del saved["machine"]
    path.write_text(json.dumps(saved))
    s.arrive()
    for action in ("status", "down"):
        out, code = compute_lifecycle.command(s.m, action, HANDLE)
        assert code == 0 and out["reason"] == "no_active_record"
    s.visit(5)  # It finds nothing to look at and closes its file.
    assert not s.visit(5) and s.log.count("discard") == 1


def test_another_account_cannot_end_the_machine(service):
    s = service
    s.down(skip_copy=True)
    s.arrive()
    s.lease.credentials.account_id = s.lease.credentials.claims.chatgpt_account_id = "other"
    assert s.visit(5) and s.log.count("discard") == 1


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


def test_a_renewal_that_outlives_its_lease_asks_for_another_look(service, monkeypatch):
    """Its PC slept in the middle of the request, and all looks are over."""
    from dot_bridge import compute_revive

    passed = [time.monotonic()]
    clock = SimpleNamespace(
        time=time.time, monotonic=lambda: passed[0], sleep=lambda s: passed.__setitem__(0, passed[0] + s)
    )
    monkeypatch.setattr(compute_revive, "time", clock)
    s = service
    sent = renewal(s)
    s.down(skip_copy=True)
    while s.visit(31):
        pass
    sent.go.set()
    sent.thread.join(30)
    assert s.phase == "running"
    assert s.visit(5) and s.phase == "deleted"


def test_the_scheduler_entry_waits_for_the_last_look(service, monkeypatch):
    from dot_bridge import compute_autostart

    s, removed = service, []
    path = s.m.home / "receipt.json"
    path.touch()
    monkeypatch.setattr(compute_autostart, "receipt", lambda home: path)
    monkeypatch.setattr(compute_autostart, "registration", lambda home, verb, **options: removed.append(verb))
    s.down(skip_copy=True)
    compute_autostart.settle(s.m.home)
    assert not removed
    while s.visit(31):
        pass
    compute_autostart.settle(s.m.home)
    assert removed == ["disable"]


@pytest.mark.parametrize("end", ["nobody", "a request", "another PC", "down"])
def test_a_long_lead_renews_no_machine_that_ended(service, end):
    """`compute keep --renew-below 330m` asks for a renewal almost all the time, and a renewal revives a machine."""
    s = service
    row = s.m.record(HANDLE)
    s.grant = int(time.time()) + 19_000
    row["compute"].update(grant=s.grant, keep={"set_at": time.time(), "lead_seconds": 19_800})
    s.m._store(HANDLE, row)
    renew = lambda: compute_lifecycle.renew(s.m, HANDLE, time.time(), compute_maintenance.VISIT_WORK_S)  # noqa: E731
    if end == "nobody":
        assert renew() and s.log == ["resume"]
        return
    if end == "another PC":
        s.phase = "deleted"
        with pytest.raises(Exception, match="machine"):
            renew()
    elif end == "a request":
        compute_lifecycle.request_retirement(s.m, HANDLE, True)
        assert not renew()
    else:
        s.down(skip_copy=True)
        assert not renew()
    assert "resume" not in s.log


def test_the_receipt_of_a_strict_guest_has_its_way_and_its_machine(service):
    """One file ends the machine again and describes its replacement."""
    from dot_bridge import compute_revive

    s = service
    row = s.m.record(HANDLE)
    way = {"net": "podnet", "ram_percent": 80, "via": "warp", "fallback": False}
    row["compute"]["guest_options"] = way
    s.m._store(HANDLE, row)
    s.down(skip_copy=True)
    s.arrive()
    assert s.visit(5) and s.phase == "deleted"
    found = compute_revive.receipt(s.m.home, HANDLE)
    assert found["replacement_template"]["guest_options"] == way and compute_revive.machine(s.m.home, HANDLE)


def test_timer_visit_between_release_receipt_and_registry_removal(service, monkeypatch):
    from dot_bridge import compute_revive

    s = service
    arm = compute_revive.arm

    def interleave(manager, worker):
        arm(manager, worker)
        s.clock[0] += compute_revive.FIRST_LOOK_S
        compute_revive.look(s.m, worker)

    monkeypatch.setattr(compute_revive, "arm", interleave)
    assert s.down(skip_copy=True)[1] == 0
    s.arrive()
    assert s.visit(31) and s.phase == "deleted"


@pytest.mark.parametrize("directory", ["released", "ended"])
def test_transient_read_error_does_not_consume_the_remaining_looks(service, monkeypatch, directory):
    import errno
    from dot_bridge import compute_revive

    s = service
    assert s.down(skip_copy=True)[1] == 0
    read = compute_revive.read_shared

    def fault(path):
        if path.parent.name == directory:
            raise OSError(errno.EIO, "read failed")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(compute_revive, "read_shared", fault)
        assert s.visit(5)
    s.arrive()
    assert s.visit(61) and s.phase == "deleted"


@pytest.mark.parametrize("sender", ["goes on", "is killed"])
def test_a_024_program_that_ends_the_lease_cannot_hide_the_machine(service, monkeypatch, sender):
    """It does not wait for a renewal of this version, and its receipt names no machine. The renewal arrives last."""
    from dot_bridge import compute_revive

    s = service

    def end_by_024():
        s.phase = "deleted"
        s.log.append("ended by 0.2.4")
        released = s.m.home / ".dot_bridge/env/released"
        released.mkdir(exist_ok=True)
        (released / HANDLE).write_text(json.dumps({"worker": HANDLE, "owner": None, "status": "released"}))
        s.m._store(HANDLE, None)

    s.on_resume = end_by_024
    if sender == "is killed":
        monkeypatch.setattr(compute_revive, "after_sending", lambda *args: None)
    compute_lifecycle.compute_extend(s.m, HANDLE)
    s.on_resume = lambda: None
    assert s.phase == "running" and s.m.record(HANDLE) is None
    s.visit(5 if sender == "goes on" else compute_revive.SENT_S + 1)
    assert s.phase == "deleted" and s.log == ["ended by 0.2.4", "resume", "discard"]


def test_a_renewal_leaves_no_look_behind(service):
    from dot_bridge import compute_revive

    s = service
    out, code = compute_lifecycle.compute_extend(s.m, HANDLE)
    assert code == 0 and not compute_revive.entries(s.m.home), out


def test_failed_watch_write_leaves_retirement_retryable(service, monkeypatch):
    import errno
    from dot_bridge import compute_revive

    s = service
    with monkeypatch.context() as patch:

        def full(*args, **kwargs):
            raise OSError(errno.ENOSPC, "full")

        patch.setattr(compute_revive, "arm", full)
        report, code = s.down(skip_copy=True)
    assert code and s.m.record(HANDLE)["release_pending"], report
    assert s.down(skip_copy=True)[1] == 0
    assert s.m.record(HANDLE) is None
    s.arrive()
    assert s.visit(6) and s.phase == "deleted"


def test_down_preserves_an_unconfirmed_revival_after_an_incomplete_reply(service):
    s = service
    assert s.down(skip_copy=True)[1] == 0
    s.arrive()
    s.fault = AsbRpcError("busy", status_code=503)
    assert s.visit(5) and s.phase == "running"
    s.m.service.status.side_effect = lambda *a, **kw: {"phase": None}
    out, code = s.down()
    assert code == 1 and out["state"] == "pending"
    assert out["next_argv"][-2:] == ["down", HANDLE]


@pytest.mark.parametrize("reply", ["unavailable", "running"])
def test_clock_jump_does_not_cancel_an_unconfirmed_discard(service, reply):
    from dot_bridge import compute_revive

    s = service
    s.down(skip_copy=True)
    s.arrive()
    s.fault = AsbRpcError("busy", status_code=503)
    s.visit(5)
    if reply == "unavailable":
        s.m.service.status.side_effect = TimeoutError()
    s.visit(compute_revive.GRANT_S + 1)  # Only the PC wall clock changed.
    assert compute_revive.entry(s.m.home, HANDLE)["runs"]
    s.m.service.status.side_effect = lambda *a, **kw: {"phase": s.phase}
    s.fault = None
    assert s.visit(61) and s.phase == "deleted"


def test_a_stuck_optional_status_cannot_hold_the_listing_process_open(tmp_path):
    code = """
import sys, threading
from pathlib import Path
from types import SimpleNamespace
from dot_bridge import compute_revive

checking = threading.Event()

def status(*args, **kwargs):
    print("checking", flush=True)
    checking.set()
    threading.Event().wait()

compute_revive.Listing.unconfirmed = lambda *args: [("ended", {"environment_id": "test"})]
manager = SimpleNamespace(home=Path(sys.argv[1]), service=SimpleNamespace(status=status))
listing = compute_revive.Listing(manager, object(), {}, offline=False)
checking.wait()
assert listing.running() == []
print("listed", flush=True)
"""
    completed = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=20)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.splitlines() == ["checking", "listed"]


def test_sender_rearms_between_final_status_sample_and_commit(service, monkeypatch):
    from dot_bridge import compute_revive

    s = service
    assert s.down(skip_copy=True)[1] == 0
    assert s.visit(5) and s.visit(31)
    assert compute_revive.entry(s.m.home, HANDLE)["left"] == 1
    status = compute_revive.phase_of

    def final_sample(*args):
        phase = status(*args)
        assert phase == "deleted"
        s.arrive()
        compute_revive.after_sending(s.m, HANDLE, True)
        assert compute_revive.entry(s.m.home, HANDLE)["left"] == 3
        return phase

    with monkeypatch.context() as patch:
        patch.setattr(compute_revive, "phase_of", final_sample)
        assert s.visit(31)
    assert s.visit(6) and s.phase == "deleted"


def test_listing_reports_a_live_machine_even_when_it_cannot_schedule_the_discard(service, monkeypatch):
    import errno
    from dot_bridge import compute_revive

    s = service
    s.down(skip_copy=True)
    assert s.visit(5)
    s.arrive()

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(compute_revive, "arm", full)
    account = SimpleNamespace(name=s.lease.row["account"])
    listing = compute_revive.Listing(s.m, account, {}, offline=False)
    assert answered(listing).running() == [(HANDLE, "dev")]


def test_down_reports_a_journal_failure_before_the_revived_machine_is_ended(service, monkeypatch):
    import errno
    from dot_bridge import compute_revive

    s = service
    s.down(skip_copy=True)
    s.arrive()

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(compute_revive, "atomic_write_text", full)
    out, code = s.down()
    assert s.phase == "running"
    assert code and out["state"] == "pending" and out["next_argv"][-2:] == ["down", HANDLE]
    assert "volume" in out["detail"]


def test_live_listing_supersedes_the_last_negative_sample(service, monkeypatch):
    from dot_bridge import compute_revive

    s = service
    s.down(skip_copy=True)
    s.visit(5)
    s.visit(31)
    phase_of = compute_revive.phase_of

    def interleave(manager, known, *args, **options):
        phase = phase_of(manager, known, *args, **options)
        if not options.get("optional"):
            assert phase == "deleted"
            s.arrive()
            account = SimpleNamespace(name=s.lease.row["account"])
            assert answered(compute_revive.Listing(s.m, account, {}, offline=False)).running() == [(HANDLE, "dev")]
        return phase

    with monkeypatch.context() as patch:
        patch.setattr(compute_revive, "phase_of", interleave)
        s.visit(31)
    assert s.visit(6) and s.phase == "deleted"
