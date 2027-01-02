"""What a user asks for goes before the lease timer's own check.

Seen live on 2 January 2027: some minutes after a restart the same command ended after 30 s with "The lease is busy",
because the timer was still making its checks."""

import hashlib
import json
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from filelock import Timeout
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import zip_bytes
from test_guest_restart_login import Counted, login
from test_lease_locks import work_lock_elsewhere

from dot_bridge import compute_admission as admission
from dot_bridge import compute_checkpoint, compute_draft, compute_guest, compute_maintenance, compute_record, env_access
from dot_bridge import compute_lifecycle as lifecycle

JOIN = 60  # Only a test that hangs gets here.
REAL_CHECKS = admission.guest_checks


@pytest.fixture
def guest(lease, monkeypatch):  # noqa: F811
    return Counted(lease, monkeypatch)


@pytest.fixture
def timer(monkeypatch):
    """The work of this process counts as that of the lease timer, while it is asked to."""

    @contextmanager
    def on():
        with monkeypatch.context() as patch:
            patch.setattr(compute_record, "in_timer", True)
            patch.setattr(compute_maintenance, "_in_timer", True)
            yield

    return on


STEPS = (
    "starting the guest",
    "checking the owner of the machine",
    "checking the portal route",
    "checking tools, network and clock",
    "checking TLS clients and the tailnet",
)


@pytest.mark.parametrize("text", STEPS)
def test_the_check_gives_way_at_each_of_its_steps(guest, timer, monkeypatch, text):
    guest.run("restart")
    asked, write = compute_draft.side_lock(guest.m, HANDLE, "first", 0), compute_record.WorkLock.write
    at = []

    def noted(self, **fields):
        write(self, **fields)
        if fields.get("step") == text and not at:
            asked.acquire()  # From here on a command waits.
            at.append(len(guest.logins))

    with monkeypatch.context() as patch, timer():
        patch.setattr(compute_record.WorkLock, "write", noted)
        with pytest.raises(compute_record.HandedOver):
            guest.visit()
    assert at and len(guest.logins) - at[0] <= 1  # One login at the most was still on its way.
    asked.release()
    assert compute_record.holder(guest.m._operation(HANDLE).path) is None
    out, code = guest.run("restart")
    assert code == 0 and "a login works" in out["detail"] and login(guest) == 0
    with timer():
        guest.visit()  # The check begins again and ends well.
    assert guest.member["admission"] == "admitted" and "restart" not in guest.member, guest.noted


def test_a_copy_of_the_outputs_that_has_begun_ends_first(guest, timer, monkeypatch):
    row = guest.m.record(HANDLE)
    row["compute"]["checkpoint"]["verified_at"] = guest.now - 900
    guest.m._store(HANDLE, row)
    asked, copies = compute_draft.side_lock(guest.m, HANDLE, "first", 0), []

    def copy(*args):
        asked.acquire()
        copies.append(guest.now)
        return {"verified_at": guest.now, "files": 1}

    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy)
    with timer():
        guest.visit()
    asked.release()
    assert copies and guest.member["checkpoint"]["verified_at"] == copies[0]


def test_a_command_is_no_timer(guest):
    """Only the timer gives way. The work of a command, for example `up --resume`, is what somebody asked for."""
    with compute_draft.side_lock(guest.m, HANDLE, "first", 0), compute_draft.operation(guest.m, HANDLE, 0, "admission"):
        compute_draft.step("checking the portal route")
        compute_record.boundary()


def waiting(guest, said, entered, go):
    def command():
        with compute_record.before_the_timer(
            compute_draft.operation(guest.m, HANDLE, JOIN, "guest restart"),
            compute_draft.side_lock(guest.m, HANDLE, "first", 0),
            said.append,
        ):
            entered.append(threading.get_ident())
            assert go.wait(JOIN)

    thread = threading.Thread(target=command, daemon=True)
    thread.start()
    return thread


def until(true):
    for _ in range(JOIN * 20):
        if true():
            return
        threading.Event().wait(0.05)
    raise AssertionError("It never came.")


def test_two_commands_wait_and_each_gets_its_turn(guest, timer):
    said, entered, go = [], [], threading.Event()
    gave_way = []

    def visit():
        try:
            with compute_draft.operation(guest.m, HANDLE, 0, lifecycle.CHECK_WORK):
                compute_draft.step("checking the portal route")
                until(lambda: len(said) >= 2)
                compute_record.boundary()
        except compute_record.HandedOver:
            gave_way.append(True)

    with timer():
        check = threading.Thread(target=visit, daemon=True)
        check.start()
        until(lambda: compute_record.holder(guest.m._operation(HANDLE).path))
        commands = [waiting(guest, said, entered, go) for _ in range(2)]
        check.join(JOIN)
        until(lambda: len(entered) == 1)
        go.set()
        for command in commands:
            command.join(JOIN)
    assert gave_way and len(set(entered)) == 2
    assert any("checking the portal route" in text for text in said), said


def test_a_timer_that_dies_lets_the_waiting_command_go_on(guest):
    said, entered, go = [], [], threading.Event()
    go.set()
    with work_lock_elsewhere(guest.m.home, lifecycle.CHECK_WORK):
        command = waiting(guest, said, entered, go)
        until(lambda: said)
        assert not entered
    command.join(JOIN)
    assert entered


def test_a_command_waits_for_another_command_only_as_long_as_before(guest):
    with work_lock_elsewhere(guest.m.home, "admission"), pytest.raises(compute_record.LeaseBusy):
        with compute_record.before_the_timer(
            compute_draft.operation(guest.m, HANDLE, 0, "guest stop"),
            compute_draft.side_lock(guest.m, HANDLE, "first", 0),
            lambda text: None,
        ):
            raise AssertionError("It went in beside another command.")


@pytest.mark.parametrize("action", ["restart", "stop", "kill", "up"])
def test_the_guest_commands_ask_the_timer(guest, monkeypatch, action):
    asked, real = [], compute_record.before_the_timer

    def before(*args):
        asked.append(action)
        return real(*args)

    monkeypatch.setattr(compute_record, "before_the_timer", before)
    guest.run(action)
    assert asked == [action]


def test_a_look_does_not_disturb_the_timer(guest, monkeypatch):
    monkeypatch.setattr(compute_record, "before_the_timer", None)
    guest.run("ident")
    assert admission.session_admitted(guest.member)


# --- a copy of the outputs ----------------------------------------------------------------------------------


@pytest.fixture
def copying(lease, monkeypatch):  # noqa: F811
    """The real copy of the outputs of a guest. Its disk is a stand-in, in parts of 64 bytes."""
    monkeypatch.setattr(compute_checkpoint.compute_checkpoint_guest, "PART", 64)
    box = SimpleNamespace(m=lease.m, payload=b"", removed=[], at=None)
    lease.row["compute"].update(guest_options={}, routes={}, grant=time.time() + 9000)
    lease.m._store(HANDLE, lease.row)

    def direct(manager, row, argv, **options):
        if argv[0] == "rm":
            box.removed.append(argv[-1])
            return {"exit_code": 0, "stdout": ""}
        found = dict(bytes=len(box.payload), files=1, sha256=hashlib.sha256(box.payload).hexdigest())
        return {"exit_code": 0, "stdout": "/home/user" if argv[0] == "sh" else json.dumps(found)}

    def read(manager, worker, row, path, size):
        index = int(path.rsplit("/", 1)[1])
        if box.at and index == 1:
            box.at("the transfer")
        return box.payload[index * 64 : index * 64 + size]

    def verified(*args):
        real(*args)
        if box.at:
            box.at("the storing")

    real = compute_checkpoint.verify_archive
    monkeypatch.setattr(compute_guest, "direct", direct)
    monkeypatch.setattr(compute_checkpoint, "read_part", read)
    monkeypatch.setattr(compute_checkpoint, "verify_archive", verified)

    def copy():
        with compute_draft.operation(box.m, HANDLE, 0, lifecycle.CHECK_WORK):
            row = box.m.record(HANDLE)
            row["compute"]["checkpoint"] = compute_checkpoint.copy_outputs(box.m, HANDLE, row)
            box.m._store(HANDLE, row)
            return row["compute"]["checkpoint"]

    box.copy = copy
    return box


@pytest.mark.parametrize("where", ["the transfer", "the storing"])
def test_a_cut_copy_leaves_the_last_verified_one_and_the_next_is_complete(copying, timer, where):
    box, cut = copying, compute_draft.side_lock(copying.m, HANDLE, "cut", 0)
    first = box.payload = zip_bytes(data=b"first" * 64)
    with timer():
        kept = box.copy()
        names = {path.name for path in Path(kept["path"]).parent.iterdir()}
        box.payload = zip_bytes(data=b"second" * 64)
        box.at = lambda place: cut.acquire() if place == where and not cut.is_locked else None
        with pytest.raises(compute_record.HandedOver):
            box.copy()
        box.at = None
        cut.release()
        assert box.m.record(HANDLE)["compute"]["copy_progress"]["interrupted"]
        assert box.m.record(HANDLE)["compute"]["checkpoint"] == kept and Path(kept["path"]).read_bytes() == first
        assert {path.name for path in Path(kept["path"]).parent.iterdir()} == names  # No half archive is left.
        assert len(box.removed) == 2 and len(set(box.removed)) == 2  # Nor one in the guest.
        last = box.copy()
    assert Path(last["path"]).read_bytes() == box.payload and last["path"] != kept["path"]
    assert Path(kept["path"]).read_bytes() == first and "copy_progress" not in box.m.record(HANDLE)["compute"]
    assert not list((Path(last["path"]).parent / "transfer").glob("part-*"))


@pytest.mark.parametrize("why", ["a stop waits", "the machine ends soon", "the lease retires", "a command copies"])
def test_a_copy_that_may_be_the_last_one_is_not_cut(copying, timer, why):
    box = copying
    box.payload = zip_bytes(data=b"data" * 64)
    row = box.m.record(HANDLE)
    if why == "the machine ends soon":
        row["compute"]["grant"] = time.time() + 30
    if why == "the lease retires":
        row["state"] = "cleanup_pending"
    box.m._store(HANDLE, row)
    kind = "first" if why == "a stop waits" else "cut"
    asked = compute_draft.side_lock(box.m, HANDLE, kind, 0)
    box.at = lambda place: None if asked.is_locked else asked.acquire()
    with nullcontext() if why == "a command copies" else timer():
        assert Path(box.copy()["path"]).read_bytes() == box.payload
    asked.release()


@pytest.mark.parametrize("action, cuts", [("restart", True), ("kill", True), ("stop", False), ("up", False)])
def test_only_a_restart_and_a_kill_cut_a_copy(guest, action, cuts):
    held = []
    with work_lock_elsewhere(guest.m.home, lifecycle.CHECK_WORK):
        command = threading.Thread(target=guest.run, args=(action,), daemon=True)
        command.start()
        probe = {kind: compute_draft.side_lock(guest.m, HANDLE, kind, 0) for kind in ("first", "cut")}

        def taken(kind):
            try:
                with probe[kind]:
                    return False
            except Timeout:
                return True

        until(lambda: taken("first"))
        if cuts:
            until(lambda: taken("cut"))
        held.append(taken("cut"))
    command.join(JOIN)
    assert held == [cuts]


# --- the checks of MCP servers and gateways -----------------------------------------------------------------


def server(guest):
    """One look of a program that is not the timer. Returns whether it visited the lease."""
    tasks = env_access.ManagedRecovery(guest.m, threading.Event()).tick()
    for task in tasks:
        task.join(JOIN)
    return any(task.name == "managed-recheck-lease" for task in tasks)


def ticked(guest, ago, **fields):
    row = guest.m.record(HANDLE)
    row["compute"]["timer"] = dict(last_tick=guest.now - ago, next_due=guest.now)
    row["compute"].update(fields)
    guest.m._store(HANDLE, row)


def test_a_server_leaves_a_lease_to_a_timer_that_looks_after_it(guest):
    ticked(guest, 20)
    assert not server(guest)


@pytest.mark.parametrize("why", ["no timer", "it hangs", "it never came", "it cannot look", "the lease retires"])
def test_a_server_looks_when_no_timer_does(guest, monkeypatch, why):
    ticked(guest, 600 if why in ("it hangs", "it cannot look") else 20)
    row = guest.m.record(HANDLE)
    if why == "no timer":
        monkeypatch.setattr(compute_maintenance, "alive", lambda home: False)
    if why == "it never came":
        del row["compute"]["timer"]
    if why == "it cannot look":  # A timer of an older build notes each time why, and never ticks.
        row["compute"]["timer"]["failed"] = {"at": guest.now - 5, "step": "check", "reason": "guest_kit_changed"}
    if why == "the lease retires":
        row["state"] = "cleanup_pending"
    guest.m._store(HANDLE, row)
    monkeypatch.setattr(guest.m, "_recheck", lambda *args: None)
    assert server(guest)


def test_a_server_gives_way_to_a_command(guest):
    ticked(guest, 600)
    guest.now += lifecycle.PROOF_S + 1  # So old that the visit proves the machine again.
    with compute_draft.side_lock(guest.m, HANDLE, "first", 0):
        assert server(guest) and not guest.kit
    assert server(guest) and guest.kit


def test_restart_behind_stop_cannot_cut_its_copy(guest):
    class Observed(Exception):
        pass

    def observe(text):
        with compute_draft.side_lock(guest.m, HANDLE, "cut", 0):
            raise Observed

    with compute_draft.operation(guest.m, HANDLE, 0, "copy"), compute_draft.side_lock(guest.m, HANDLE, "first", 0):
        with (
            pytest.raises(Observed),
            compute_record.before_the_timer(
                compute_draft.operation(guest.m, HANDLE, JOIN, "guest restart"),
                compute_draft.side_lock(guest.m, HANDLE, "first", 0),
                observe,
                compute_draft.side_lock(guest.m, HANDLE, "cut", 0),
            ),
        ):
            pytest.fail("entered during the copy")


def test_parallel_checks_do_not_mistake_each_other_for_a_user(guest, timer, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    meet = threading.Barrier(2, timeout=JOIN)
    real = compute_record.LeaseFileLock.__enter__

    def overlap(lock):
        held = real(lock)
        threading.Event().wait(0.05)  # Keep the probe open while the other thread arrives.
        return held

    def check():
        meet.wait()
        compute_record.boundary()

    with timer(), compute_draft.operation(guest.m, HANDLE, 0, "check") as work, ThreadPoolExecutor(2) as pool:
        work.path.with_suffix(compute_record.FIRST).touch()
        monkeypatch.setattr(compute_record.LeaseFileLock, "__enter__", overlap)
        checks = [pool.submit(copy_context().run, check) for _ in range(2)]
        for future in checks:
            future.result()


@pytest.mark.parametrize("same,limit", [(True, 300), (False, 30)])
def test_timer_wait_limit_depends_on_build(guest, monkeypatch, same, limit):
    from dot_bridge.distribution import running_build

    clock = iter([10, 10, 10 + limit - 1, 10 + limit])
    monkeypatch.setattr(compute_record, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    busy = dict(timer=True, build=running_build() if same else "previous")
    attempts = []

    def acquire(timeout):
        attempts.append(timeout)
        raise compute_record.LeaseBusy("work", busy)

    work = SimpleNamespace(acquire=acquire, timeout=30)
    with (
        pytest.raises(compute_record.LeaseBusy),
        compute_record.before_the_timer(work, compute_draft.side_lock(guest.m, HANDLE, "first", 0), lambda text: None),
    ):
        pytest.fail("the timer never left")
    assert attempts == [0, 1, 1]


def test_the_request_ends_before_the_work(guest, monkeypatch):
    work = compute_draft.operation(guest.m, HANDLE, JOIN, "restart")
    acquire = work.acquire
    attempts = []

    def once(timeout):
        if not attempts:
            attempts.append(True)
            raise compute_record.LeaseBusy("work")
        return acquire(timeout)

    monkeypatch.setattr(work, "acquire", once)
    first, cut = [compute_draft.side_lock(guest.m, HANDLE, kind, 0) for kind in ("first", "cut")]
    with compute_record.before_the_timer(work, first, lambda text: None, cut):
        assert work.is_locked and not first.is_locked and not cut.is_locked


def test_a_failed_probe_and_an_update_leave_the_copy_running(guest, timer, monkeypatch):
    with timer(), compute_draft.operation(guest.m, HANDLE, 0, "copy") as work:
        work.path.with_suffix(compute_record.FIRST).touch()

        def unreadable(*args, **kwargs):
            raise PermissionError

        monkeypatch.setattr(compute_record, "LeaseFileLock", unreadable)
        compute_record.boundary()
        leaving = threading.Event()
        leaving.set()
        monkeypatch.setattr(compute_record, "leaving", leaving)
        compute_record.boundary(compute_record.CUT)
        with pytest.raises(compute_record.HandedOver):
            compute_record.boundary()


def test_a_server_checks_a_different_build_even_after_a_tick(guest):
    ticked(guest, 20)
    row = guest.m.record(HANDLE)
    row["compute"]["schema"] = "unknown"
    assert not compute_maintenance.looked_after(guest.m, row)


def test_server_catches_a_handover(guest, monkeypatch):
    ticked(guest, 600)
    errors = []

    def interrupted(*args):
        raise compute_record.HandedOver

    monkeypatch.setattr(threading, "excepthook", errors.append)
    monkeypatch.setattr(guest.m, "_recheck", interrupted)
    assert server(guest) and not errors


def test_cut_before_reading_the_next_range(guest, timer, monkeypatch):
    import base64

    row = guest.m.record(HANDLE)
    cut = compute_draft.side_lock(guest.m, HANDLE, "cut", 0)

    def read(manager, row, argv, **options):
        assert not cut.is_locked
        cut.acquire()
        return {"exit_code": 0, "stdout": base64.b64encode(bytes(int(argv[-2])))}

    monkeypatch.setattr(compute_checkpoint, "run_in_target", read)
    try:
        with timer(), compute_draft.operation(guest.m, HANDLE, 0, "copy"), pytest.raises(compute_record.HandedOver):
            compute_checkpoint.read_part(guest.m, HANDLE, row, "part", 192 * 1024 + 1)
    finally:
        cut.release()


def test_cut_between_parts_precedes_the_next_read(copying, timer):
    copying.payload = zip_bytes(data=bytes(range(256)))
    cut = compute_draft.side_lock(copying.m, HANDLE, "cut", 0)

    def interrupt(place):
        assert place == "the transfer"
        cut.acquire()

    copying.at = interrupt
    try:
        with timer(), pytest.raises(compute_record.HandedOver):
            copying.copy()
        assert len(copying.m.record(HANDLE)["compute"]["copy_progress"]["hashes"]) == 2
    finally:
        cut.release()


@pytest.mark.parametrize("after", ["id", "nonce", "wrong key", "control", "allocation", "tls", "wall"])
def test_no_next_drill_after_a_request(guest, timer, monkeypatch, after):
    from dot_bridge import compute_guest_tailnet

    guest.run("restart")
    asked = compute_draft.side_lock(guest.m, HANDLE, "first", 0)
    trace = []

    def reached(name):
        trace.append(name)
        if name == after:
            asked.acquire()

    def observe(module, name, label):
        real = getattr(module, name)

        def wrapped(*a, **kw):
            try:
                return real(*a, **kw)
            finally:
                reached(label)

        monkeypatch.setattr(module, name, wrapped)

    observe(compute_guest, "reserve_allocation", "allocation")
    observe(compute_guest, "seen", "guest")
    observe(compute_guest, "wall", "wall")
    observe(compute_guest_tailnet, "enroll", "enroll")

    def logged():
        label = guest.logins[-1]
        if label == "printf":
            label = "control" if "wrong key" in trace else "nonce"
        if label == "sh" and "control" in trace and "transfer" in trace:
            label = "tls"
        reached(label)

    guest.on_login = logged
    observe(admission.compute_session, "transfer_probe", "transfer")
    try:
        with timer(), pytest.raises(compute_record.HandedOver):
            guest.visit()
        assert trace[-1] == after, trace
    finally:
        asked.release()


def test_guest_checks_yield_before_the_first_command(guest, timer, monkeypatch):
    monkeypatch.setattr(admission, "remote", lambda *a, **kw: pytest.fail("started another command"))
    with (
        timer(),
        compute_draft.operation(guest.m, HANDLE, 0, "check"),
        compute_draft.side_lock(guest.m, HANDLE, "first", 0),
    ):
        with pytest.raises(compute_record.HandedOver):
            REAL_CHECKS(guest.m, HANDLE, guest.m.record(HANDLE), "portal")
