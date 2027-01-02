"""The lease timer, restarts, retirement and the reasons that a user reads."""

import errno
import itertools
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import threading
import time
from contextlib import nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from filelock import FileLock
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import OTHER, collection, spec, zip_bytes
from test_compute_routes import ORIGIN, admitted_row, args_for, parse, with_pin
from test_lease_locks import SRC, live, work_lock_elsewhere  # noqa: F401

from dot_bridge import (
    cli,
    compute_checkpoint,
    compute_guest,
    compute_portal,
    container_lock,
    env_access,
    owned_compute,
    runtime_env,
)
from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge.cloud_worker_env import CloudEnvConfigError
from dot_bridge.errors import AsbRpcError, BridgeError, CloudEnvBusyError, ValidationError
from dot_bridge.upstream import current_deadline, request_deadline

MARK = "ab" * 16
RESUME = SimpleNamespace(resume=HANDLE, config_name=None)


# --- the timer ----------------------------------------------------------------------------------------------


def visit_one(visits, worker, row):
    visits.visit(worker, row, visits.renewal(worker, row, time.time()))


def run_timer(monkeypatch, manager):
    for name in ("backend.DotsBackendClient", "asb.AsbClient"):
        monkeypatch.setattr("dot_bridge." + name, lambda auth: nullcontext())
    monkeypatch.setattr(maintenance, "AuthManager", lambda home: None)
    if not hasattr(manager, "path"):
        manager.path = maintenance.Environments(manager.home, None, None).path
    monkeypatch.setattr(maintenance, "Environments", lambda *a: manager)
    thread = threading.Thread(target=maintenance.run, args=(manager.home,), daemon=True)
    thread.start()
    return thread


def test_one_dead_lease_does_not_delay_four_others(tmp_path, monkeypatch):
    handles = ["env-" + str(n) * 32 for n in range(5)]
    dead, released, visited = handles[0], threading.Event(), set()
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    leases = {
        h: {"state": "running", "mode": "draft", "compute": {"schema": 2, "admission": "admitted"}} for h in handles
    }

    class Manager:
        home = tmp_path

        def records(self, errors=None):
            return dict(leases)

        def record(self, worker):
            return None

        def _lease_lock(self, worker, kind):
            return nullcontext()

        def _check_lease(self, worker, row, **options):
            if worker == dead:
                assert released.wait(60)
                leases.clear()
            else:
                visited.add(worker)

    thread = run_timer(monkeypatch, Manager())
    until = time.monotonic() + 6
    while len(visited) < 4 and time.monotonic() < until:
        time.sleep(0.05)
    seen = set(visited)
    released.set()
    thread.join(20)
    assert seen == set(handles[1:]) and not thread.is_alive()


def test_a_skipped_lease_is_reported_with_the_holder(live, monkeypatch):  # noqa: F811
    m = live.m
    row = m.record(HANDLE)
    row["compute"]["timer"] = {"last_tick": time.time() - 500, "next_due": 0}
    m._store(HANDLE, row)
    monkeypatch.setattr(maintenance, "LOCK_WAIT_S", 0.2)
    with work_lock_elsewhere(m.home, "admission") as pid:
        visit_one(maintenance.Visits(lambda: m), HANDLE, m.record(HANDLE))
    timer = m.record(HANDLE)["compute"]["timer"]
    assert timer["skipped"]["reason"] == "lease_busy" and f"process {pid}" in timer["skipped"]["holder"]
    monkeypatch.setattr(maintenance, "alive", lambda home: True)
    out, code = lifecycle.command(m, "status", HANDLE)
    assert code == 1 and "skipped at 20" in out["detail"] and f"process {pid}" in out["detail"]


def test_a_failing_lease_is_visited_less_often_and_says_why(live, monkeypatch):  # noqa: F811
    m = live.m
    visits = maintenance.Visits(lambda: m)
    monkeypatch.setattr(m, "_check_lease", Mock(side_effect=AsbRpcError("The service is down.", status_code=503)))
    waits = []
    for _ in range(4):
        visit_one(visits, HANDLE, m.record(HANDLE))
        waits.append(visits.due[HANDLE] - time.time())
    from dot_bridge.events import read

    assert [r["kind"] for r in read(m.home, None)].count("machine.lost") == 1
    assert waits == sorted(waits) and waits[0] <= 10 < 60 < waits[-1] <= maintenance.BACKOFF_S
    failed = m.record(HANDLE)["compute"]["timer"]["failed"]
    assert failed["reason"] == "asb_rpc_error" and failed["detail"] == "The service is down."
    monkeypatch.setattr(m, "_check_lease", Mock(return_value=False))
    visit_one(visits, HANDLE, m.record(HANDLE))
    assert HANDLE not in visits.due and HANDLE not in visits.failures


def test_a_repair_or_copy_has_more_time_than_a_check(monkeypatch):
    short = time.monotonic() + 5
    with request_deadline(short):
        with maintenance.long_work():
            assert current_deadline() == short  # a command keeps the budget of its caller
        monkeypatch.setattr(maintenance, "_in_timer", True)
        with maintenance.long_work():
            assert current_deadline() > short + 1000
            time.sleep(0.3)
        assert short + 0.3 <= current_deadline() < short + 3  # The check has the time that it had before.
    assert current_deadline() is None


def test_the_timer_process_ends_without_a_lease(tmp_path):
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    argv = [sys.executable, "-m", "dot_bridge.compute_maintenance", str(tmp_path)]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([SRC, os.environ.get("PYTHONPATH", "")])}
    assert subprocess.run(argv, env=env, timeout=60, capture_output=True).returncode == 0
    assert not maintenance.alive(tmp_path)


def test_the_timer_ends_when_its_home_is_deleted_during_a_visit(lease, monkeypatch):  # noqa: F811
    m, visiting, released = lease.m, threading.Event(), threading.Event()
    admitted_row(lease)
    monkeypatch.setattr(maintenance, "PASS_S", 0.05)
    monkeypatch.setattr(lifecycle, "renew", lambda *a: False)
    monkeypatch.setattr(m, "_check_lease", lambda *a, **k: visiting.set() or released.wait(60))
    thread = run_timer(monkeypatch, m)
    try:
        assert visiting.wait(20)
        shutil.rmtree(m.home / ".dot_bridge", ignore_errors=True)  # Windows keeps the open lock file
        thread.join(10)
        assert not thread.is_alive()
    finally:
        released.set()
        thread.join(20)


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps an open lock file in its place")
def test_the_timer_of_a_deleted_home_does_not_serve_the_new_one(lease, monkeypatch):  # noqa: F811
    m, looks = lease.m, []
    admitted_row(lease)
    folder, leases = m.path.parent, m.path.read_bytes()

    def look(visits):
        looks.append(1)
        if len(looks) == 3:
            shutil.rmtree(folder)
            folder.mkdir()
            m.path.write_bytes(leases)
            (folder / "compute-timer.lock").touch()
        return len(looks) < 100

    monkeypatch.setattr(maintenance, "PASS_S", 0.05)
    monkeypatch.setattr(maintenance.Visits, "look", look)
    thread = run_timer(monkeypatch, m)
    thread.join(20)
    assert not thread.is_alive() and len(looks) < 10


def test_a_timer_that_starts_after_its_home_was_deleted_leaves_no_folder(tmp_path, monkeypatch):
    home = tmp_path / "deleted"
    thread = run_timer(monkeypatch, SimpleNamespace(home=home, records=lambda errors=None: {}))
    thread.join(10)
    assert not thread.is_alive() and not home.exists()


def test_no_test_can_start_a_timer_that_outlives_it(tmp_path):
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="lease timer"):
        maintenance.spawn(tmp_path)
    child = f"import sys; sys.path.insert(0, {SRC!r})\nfrom pathlib import Path\n"
    child += "from dot_bridge.compute_maintenance import spawn; spawn(Path(sys.argv[1]))"
    ran = subprocess.run([sys.executable, "-c", child, str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert ran.returncode and "lease timer" in ran.stderr


def test_one_look_without_a_lease_does_not_end_the_timer(tmp_path, monkeypatch):
    """On Windows one look can miss the lease map while another process replaces it."""
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    replies, looks = [True, False, True, False, False], []
    monkeypatch.setattr(maintenance, "PASS_S", 0.01)
    monkeypatch.setattr(maintenance.Visits, "look", lambda visits: looks.append(1) or replies.pop(0))
    thread = run_timer(monkeypatch, SimpleNamespace(home=tmp_path, records=lambda **options: {}))
    thread.join(20)
    assert not thread.is_alive() and len(looks) == 5 and not replies


def test_the_timer_outlives_an_unreadable_lease_map(tmp_path, monkeypatch):
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    replies = [BridgeError("Cannot read environment leases.", code="invalid_registry"), {}, {}, {}]
    reads = []

    def records(errors=None):
        reads.append(1)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(maintenance.time, "sleep", lambda s: None)
    thread = run_timer(monkeypatch, SimpleNamespace(home=tmp_path, records=records))
    thread.join(10)
    # Two looks without a lease end it. One more comes after its lock is free.
    assert len(reads) == 4 and not thread.is_alive()


def test_freshness_follows_the_number_of_leases(live, monkeypatch):  # noqa: F811
    m = live.m
    row = m.record(HANDLE)
    row["compute"].update(timer={"last_tick": time.time() - 100}, checks_completed_at=time.time() - 200)
    m._store(HANDLE, row)
    monkeypatch.setattr(maintenance, "alive", lambda home: True)
    alone = admission.derive(m, HANDLE, m.record(HANDLE))
    assert alone["reason"] == "readiness_stale" and parse(alone["next_argv"]).compute_action == "status"
    leases = m.records()
    monkeypatch.setattr(m, "records", lambda errors=None: {**leases, **{f"env-{n}": row for n in range(4)}})
    assert admission.derive(m, HANDLE, m.record(HANDLE))["state"] == "ready"


def test_status_says_that_the_timer_is_down_and_a_command_starts_it(live, monkeypatch):  # noqa: F811
    m = live.m
    row = m.record(HANDLE)
    row["compute"]["timer"] = {"last_tick": time.time() - 5000}
    m._store(HANDLE, row)
    out, code = lifecycle.command(m, "status", HANDLE)
    assert code == 1 and out["reason"] == "lease_timer_down" and "timer is not running" in out["detail"]
    assert out["ssh_argv"] and parse(out["next_argv"]).resume == HANDLE
    started = Mock(return_value=object())
    monkeypatch.setattr(maintenance, "spawn", started)
    assert maintenance.ensure_for_leases(m) == "started"
    started.assert_called_once_with(m.home)
    m._store(HANDLE, None)
    assert maintenance.ensure_for_leases(m) is None and started.call_count == 1


# --- restart is not replacement -----------------------------------------------------------------------------


def test_only_the_same_workspace_makes_a_new_boot_a_restart(live):  # noqa: F811
    member = live.m.record(HANDLE)["compute"]
    seen = {**session.identity(None, None), "boot_id": "boot-2", "workspace": MARK}
    with pytest.raises(session.Replaced):
        session.same_machine(member, seen)
    member["workspace_id"] = MARK
    with pytest.raises(session.Restarted) as restarted:
        session.same_machine(member, seen)
    assert restarted.value.code == "lease_restarted"
    for change in ({"workspace": "cd" * 16}, {"workspace": None}, {"host_fingerprint": "SHA256:other"}):
        with pytest.raises(session.Replaced):
            session.same_machine(member, {**seen, **change})


def restarted_lease(live, monkeypatch):  # noqa: F811
    m = live.m
    row = m.record(HANDLE)
    row["compute"].update(workspace_id=MARK, checkpoint_required=True, checkpoint={"verified_at": time.time()})
    m._store(HANDLE, row)
    seen = {**session.identity(None, None), "boot_id": "boot-2", "workspace": MARK}
    monkeypatch.setattr(session, "identity", lambda *a: session.same_machine(m.record(HANDLE)["compute"], seen) or seen)

    def live_proof(manager, worker, sampled):
        return session.identity(manager, sampled), sampled["compute"]["grant"]

    monkeypatch.setattr(admission, "live_proof", live_proof)
    return m


def test_the_timer_admits_a_restarted_machine_again(live, monkeypatch):  # noqa: F811
    m = restarted_lease(live, monkeypatch)
    out, code = lifecycle.command(m, "status", HANDLE)
    assert code == 1 and out["reason"] == "lease_restarted", out
    saved = m.record(HANDLE)["compute"]
    assert "replaced" not in saved and saved["restart"]["changed"] == ["boot_id"] and "proof" not in saved

    def admit(manager, worker, row):
        member = row["compute"]
        member["ssh"]["boot_id"] = "boot-2"
        member["restarted"] = {"at": member.pop("restart")["at"], "count": 1}
        member["checks_completed_at"] = time.time()
        manager._store(worker, row)
        return True

    monkeypatch.setattr(admission, "admit", admit)
    assert not m._check_lease(HANDLE, m.record(HANDLE))
    out, code = lifecycle.command(m, "status", HANDLE)
    assert code == 0 and out["state"] == "ready" and out["restarted"]["count"] == 1, out


def test_extend_works_on_a_restarted_machine(live, monkeypatch):  # noqa: F811
    m = restarted_lease(live, monkeypatch)
    out, code = lifecycle.compute_extend(m, HANDLE, "2h")
    assert code == 0 and "restarted" in out["guest"], out
    assert not m.record(HANDLE)["compute"].get("replaced")


def test_setup_accepts_the_new_boot_and_opens_the_portal_again(live, monkeypatch):  # noqa: F811
    m = live.m
    client = session.compute_keys.identity(m.home, HANDLE)
    row = m.record(HANDLE)
    host = row["compute"]["ssh"]["host_key"]
    pin = session.compute_keys.fingerprint(client)
    row["compute"]["ssh"].update(client_pin=pin, pid=7, birth="1", port=20480)
    row["compute"].update(workspace_id=MARK, restart={"at": 5.0})
    m._store(HANDLE, row)
    seen = {**session.identity(None, None), "boot_id": "boot-2", "workspace": MARK, "pid": 9, "birth": "2"}
    monkeypatch.setattr(session, "identity", lambda *a: seen)
    receipt = dict(handle=HANDLE, host_key=host, fingerprint=seen["host_fingerprint"], port=20480, boot_id="boot-2")

    def shell(manager, sampled, argv):
        return "256 " + seen["host_fingerprint"] if argv[2] == session.HOST else json.dumps(receipt)

    monkeypatch.setattr(session, "shell", shell)
    # The key was read before the machine restarted. The one that is stored is never older than the boot beside it.
    monkeypatch.setattr(compute_portal, "host_key_pin", lambda *a: "platform-key-of-boot-2")
    session.setup_container(m, HANDLE, row, "platform-key-of-boot-1")
    saved = m.record(HANDLE)["compute"]
    assert (saved["ssh"]["boot_id"], saved["ssh"]["pid"], saved["ssh"]["host_key"]) == ("boot-2", 9, host)
    assert "origin" not in saved["ssh"] and saved["portal_host_key"] == "platform-key-of-boot-2"
    assert saved["restart"] == {"at": 5.0} and "restarted" not in saved  # until the new boot is admitted


@pytest.fixture
def machine(lease, monkeypatch):  # noqa: F811
    """A machine behind the real admission, proof, timer visit, status and login. Only its replies are stand-ins."""
    m = lease.m
    row, host = with_pin(lease)
    row["compute"]["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
    client = session.compute_keys.fingerprint(session.compute_keys.identity(m.home, HANDLE))
    row["compute"]["ssh"].update(client_pin=client, pid=7, birth="1", port=20480, origin=ORIGIN)
    row["compute"].update(
        workspace_id=MARK,
        portal_host_key="platform-key-of-boot-1",
        checkpoint_required=True,
        checkpoint={"verified_at": time.time(), "files": 1},
    )
    m._store(HANDLE, row)
    grant = row["compute"]["grant"]
    pin = session.compute_keys.fingerprint(host)
    seen = {"boot_id": "boot-1", "host_fingerprint": pin, "workspace": MARK, "pid": 7, "birth": "1"}
    state = SimpleNamespace(
        m=m, seen=seen, outages=0, passes=0, failing=(), service=lease.service, platform=None, ran=[], grant=grant
    )
    real_proof = admission.proof

    def proof(*args, **options):
        if state.outages and seen["boot_id"] == m.record(HANDLE)["compute"]["ssh"]["boot_id"]:
            state.outages -= 1  # the service goes away after the setup of the new boot
            raise httpx.ConnectError("no route")
        return real_proof(*args, **options)

    def platform_key(*_):
        """The platform makes a new key for its own SSH server at each start of the container (measured)."""
        return state.platform or "platform-key-of-" + seen["boot_id"]

    def shell(manager, sampled, argv):
        state.ran.append(argv)
        if session.GUEST_IDENTITY in argv:
            return json.dumps(seen)
        if argv[2:3] == [session.HOST]:
            return "256 " + pin
        if argv[2:3] == [session.START]:
            return json.dumps(dict(handle=HANDLE, host_key=host, fingerprint=pin, port=20480, boot_id=seen["boot_id"]))
        return ""

    def certify(manager, worker, sampled, route, wrong, prepare):
        state.passes += 1
        prepare()
        if "R2" in state.failing:
            raise BridgeError("SSH login failed.", code="upstream_unavailable")

    def guest_checks(*args, **options):
        return {f"R{n}": {"ok": f"R{n}" not in state.failing, "reason": "stand-in"} for n in range(3, 8)}

    def identity(manager, sampled, worker=None):
        session.same_machine(sampled["compute"], seen)
        return dict(seen)

    for module, name, value in (
        (admission, "proof", proof),
        (admission, "certify", certify),
        (admission, "guest_checks", guest_checks),
        (admission, "R1_WAIT_S", 0),
        (lifecycle, "grant_deadline", lambda *a: state.grant),
        (draft, "lease_manifest", lambda *a: None),
        (compute_portal, "host_key_pin", platform_key),
        (session, "shell", shell),
        (session, "identity", identity),
        (session, "origin", lambda *a: ORIGIN),
        (session, "guest_home", lambda *a: "/home/user"),
        (session, "write_guest", lambda *a: None),
        (session, "ssh", Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))),
        (compute_checkpoint, "copy_outputs", lambda *a, **k: {"verified_at": time.time(), "files": 1}),
        (maintenance, "spawn", lambda home: None),
        (maintenance, "alive", lambda home: True),
    ):
        monkeypatch.setattr(module, name, value)
    monkeypatch.delenv(session.TICKET_ENV, raising=False)
    state.compute = lambda: m.record(HANDLE)["compute"]
    state.visit = lambda: m._check_lease(HANDLE, m.record(HANDLE))
    state.restart = lambda boot: seen.update(boot_id=boot, pid=seen["pid"] + 2, birth=boot)
    return state


def test_a_machine_with_a_new_platform_key_comes_back_by_the_timer_and_by_up(machine, monkeypatch):
    def timer(manager, worker, process):
        machine.visit()
        return manager.record(worker)

    monkeypatch.setattr(admission, "wait_for_timer", timer)
    for number, back in ((2, machine.visit), (3, lambda: admission.launch(machine.m, RESUME))):
        machine.restart(f"boot-{number}")
        with pytest.raises(session.Restarted):
            admission.live_proof(machine.m, HANDLE, machine.m.record(HANDLE))
        back()
        saved = machine.compute()
        assert saved["admission"] == "admitted" and "restart" not in saved, saved.get("restart")
        assert (
            saved["portal_host_key"] == f"platform-key-of-boot-{number}" and saved["ssh"]["boot_id"] == f"boot-{number}"
        )
        admission.live_proof(machine.m, HANDLE, machine.m.record(HANDLE))


@pytest.mark.parametrize(
    "change, code",
    [
        ({}, "environment_unverified"),  # Only the key of the platform: no restart, so nobody knows why.
        ({"boot_id": "boot-2", "workspace": "cd" * 16}, "environment_replaced"),
        ({"boot_id": "boot-2", "workspace": None}, "environment_replaced"),
        ({"boot_id": "boot-2", "host_fingerprint": "SHA256:another"}, "environment_replaced"),
        ({"boot_id": "boot-2", "host_fingerprint": None}, "environment_replaced"),
    ],
    ids=["same boot", "another workspace", "no workspace", "another host key", "no host key"],
)
def test_a_new_platform_key_is_accepted_for_nothing_but_our_machine_in_a_new_boot(machine, change, code):
    m, before = machine.m, machine.compute()
    machine.platform = "another-platform-key"
    machine.seen.update(change)
    machine.ran.clear()
    row = m.record(HANDLE)
    with pytest.raises(BridgeError) as refused:
        session.setup(m, HANDLE, row)
    assert refused.value.code == code and admission.classify_failure(refused.value) == admission.Outcome.REFUSED
    # Only the look at its identity ran there: no key of ours, no server, and nothing is stored.
    assert machine.ran and all(session.GUEST_IDENTITY in argv for argv in machine.ran)
    assert machine.compute() == before
    out, exit_code = admission.launch(m, RESUME)
    assert exit_code == 1 and "--resume" not in out["next_argv"], out
    assert machine.compute()["portal_host_key"] == before["portal_host_key"]


@pytest.mark.parametrize("back", ["the timer", "up"])
def test_a_platform_key_that_comes_after_the_admission_is_accepted_once(machine, monkeypatch, back):
    """Not seen on a real machine: the platform still shows the key of the boot before when the new boot answers."""
    monkeypatch.setattr(admission, "wait_for_timer", lambda m, worker, _: machine.visit() or m.record(worker))
    machine.platform = "platform-key-of-boot-1"
    machine.restart("boot-2")
    machine.visit()
    saved = machine.compute()
    assert saved["admission"] == "admitted" and saved["portal_host_key"] == "platform-key-of-boot-1"
    machine.platform = None  # Now it is the one of boot 2.
    with pytest.raises(session.Restarted, match="wrote its new SSH key"):
        admission.live_proof(machine.m, HANDLE, machine.m.record(HANDLE))
    row = machine.m.record(HANDLE)
    row["compute"]["proof"]["wall"] -= 300  # The timer proves a lease again every two minutes.
    machine.m._store(HANDLE, row)
    machine.visit() if back == "the timer" else admission.launch(machine.m, RESUME)
    saved = machine.compute()
    assert saved["portal_host_key"] == "platform-key-of-boot-2" and "restart" not in saved, saved.get("restart")
    assert saved["restarted"]["count"] == 1 and "platform_key_of_last_boot" not in saved
    from dot_bridge.events import read

    assert [r["value"] for r in read(machine.m.home, None) if r["kind"] == "machine.restarted"] == [1]
    admission.live_proof(machine.m, HANDLE, machine.m.record(HANDLE))
    machine.platform = "a-third-key"  # Once, and not again.
    for look in (admission.live_proof, session.setup):
        with pytest.raises(BridgeError) as refused:
            look(machine.m, HANDLE, machine.m.record(HANDLE))
        assert admission.classify_failure(refused.value) == admission.Outcome.REFUSED
    assert machine.compute()["portal_host_key"] == "platform-key-of-boot-2"


@pytest.mark.parametrize("change", [{"workspace": "cd" * 16}, {"workspace": None}, {"host_fingerprint": "SHA256:x"}])
def test_a_late_platform_key_goes_only_with_our_machine(machine, change):
    machine.platform = "platform-key-of-boot-1"
    machine.restart("boot-2")
    machine.visit()
    machine.platform = None
    machine.seen.update(change)
    machine.ran.clear()
    for look in (admission.live_proof, session.setup):
        with pytest.raises(BridgeError) as refused:
            look(machine.m, HANDLE, machine.m.record(HANDLE))
        assert admission.classify_failure(refused.value) == admission.Outcome.REFUSED
    assert all(session.GUEST_IDENTITY in argv for argv in machine.ran)
    assert machine.compute()["portal_host_key"] == "platform-key-of-boot-1"


def test_a_command_beside_the_new_admission_of_a_guest_hears_that_it_comes_back(machine):
    """A guest is not admitted in these minutes, and `compute ssh` said only that its admission is incomplete."""
    row = machine.m.record(HANDLE)
    row["compute"].update(admission="certifying", admitted_at=1.0, restart={"at": time.time(), "reason": "restarted"})
    machine.m._store(HANDLE, row)
    out, code = admission.connect(machine.m, args_for())
    assert code and out["reason"] == "lease_restarted" and "timer admits it again. This takes minutes" in out["detail"]


def test_another_setup_in_the_same_boot_goes_on_waiting_for_the_late_key(machine):
    machine.platform = "platform-key-of-boot-1"
    machine.restart("boot-2")
    machine.visit()
    session.setup(machine.m, HANDLE, machine.m.record(HANDLE))  # compute up --resume, for example
    machine.platform = None
    with pytest.raises(session.Restarted, match="wrote its new SSH key"):
        admission.live_proof(machine.m, HANDLE, machine.m.record(HANDLE))
    session.setup(machine.m, HANDLE, machine.m.record(HANDLE))
    saved = machine.compute()
    assert saved["portal_host_key"] == "platform-key-of-boot-2" and "platform_key_of_last_boot" not in saved


def test_nothing_of_ours_starts_on_an_empty_machine_behind_the_old_platform_key(machine):
    before = machine.compute()
    machine.platform = "platform-key-of-boot-1"
    machine.seen.update(boot_id="boot-2", workspace=None, host_fingerprint=None)
    machine.ran.clear()
    with pytest.raises(session.Replaced):
        session.setup(machine.m, HANDLE, machine.m.record(HANDLE))
    assert machine.ran and all(session.GUEST_IDENTITY in argv for argv in machine.ran)
    assert machine.compute() == before


def test_another_client_key_does_not_go_with_a_new_boot(machine):
    machine.restart("boot-2")
    row = machine.m.record(HANDLE)
    row["compute"]["ssh"]["client_pin"] = "SHA256:another"
    machine.m._store(HANDLE, row)
    with pytest.raises(BridgeError, match="client key"):
        session.setup(machine.m, HANDLE, machine.m.record(HANDLE))
    assert session.START not in [argv[2] for argv in machine.ran if len(argv) > 2]


def test_a_new_platform_key_without_the_boot_beside_it_is_no_refusal(machine, monkeypatch):
    """Right after a start the machine answers one question and not yet the other one."""
    machine.restart("boot-2")
    away = BridgeError("The lease is busy.", code="cloud_env_busy")
    monkeypatch.setattr(session, "identity", Mock(side_effect=away))
    with pytest.raises(BridgeError) as failed:
        admission.live_proof(machine.m, HANDLE, machine.m.record(HANDLE))
    assert failed.value is away


@pytest.mark.parametrize("workspace", [MARK, None])
@pytest.mark.parametrize("boot", ["boot-1", "boot-2"])
def test_a_container_without_a_record_never_gets_a_new_platform_key_accepted(machine, workspace, boot):
    """Nothing says what is behind the new key: not the boot, not the host key. The guest is refused, with a way out."""
    m = machine.m
    row = m.record(HANDLE)
    row["compute"].update(guest_options={"net": "podnet"}, uml_identity={"name": "g"}, workspace_id=workspace)
    m._store(HANDLE, row)
    machine.restart(boot)
    machine.platform = "another-platform-key"
    machine.ran.clear()
    for admitting in (False, True):
        with pytest.raises(BridgeError, match="compute down copies the outputs") as refused:
            draft.access(m, HANDLE, m.record(HANDLE), admitting=admitting)
        assert admission.classify_failure(refused.value) == admission.Outcome.REFUSED
    assert not machine.ran and machine.compute()["portal_host_key"] == "platform-key-of-boot-1"


def test_the_container_of_a_guest_has_a_new_platform_key_too(machine):
    m = machine.m
    row = m.record(HANDLE)
    member = row["compute"]
    member.update(guest_options={"net": "podnet"}, uml_identity={"name": "g"}, host_ssh=dict(member["ssh"]))
    m._store(HANDLE, row)
    machine.restart("boot-2")
    with pytest.raises(session.Restarted):  # `compute ssh --host` and `compute guest`, until the timer was there.
        draft.access(m, HANDLE, m.record(HANDLE))
    assert draft.access(m, HANDLE, m.record(HANDLE), admitting=True) == "platform-key-of-boot-2"
    machine.seen["workspace"] = "cd" * 16
    with pytest.raises(session.Replaced):
        draft.access(m, HANDLE, m.record(HANDLE), admitting=True)
    machine.seen.update(workspace=MARK, boot_id="boot-1")
    machine.platform = "another-platform-key"
    with pytest.raises(BridgeError, match="without a restart"):
        draft.access(m, HANDLE, m.record(HANDLE), admitting=True)


@pytest.mark.parametrize(
    "what", ["another PC extends it", "compute extend", "the clock jumps", "the service is silent"]
)
def test_an_end_from_before_a_long_repair_ends_no_lease(machine, monkeypatch, what):
    m, start, clock, silent = machine.m, time.time(), [0], []
    monkeypatch.setattr(time, "time", lambda: start + clock[0])
    if what != "the clock jumps":  # Time really passes, so the clock that no correction moves goes on too.
        monkeypatch.setattr(runtime_env, "_sample_clock", lambda: clock[0])
    m._stop = Mock()
    row = m.record(HANDLE)
    row["create_at"] = start - 7200
    row["compute"]["grant"] = machine.grant = start + 1500
    m._store(HANDLE, row)

    def grant_deadline(*_):
        if silent:
            raise httpx.ConnectError("no route")
        runtime_env.note_clock_offset(-36_000 if what == "the clock jumps" and clock[0] else 0, "date_header")
        return machine.grant

    def certify(*args):
        monkeypatch.setattr(admission, "certify", whole)
        if what == "the clock jumps":
            clock[0] = 36_600  # ten minutes in truth
        else:
            clock[0] = 1600
        if what == "the service is silent":
            silent.append(True)
        elif what != "the clock jumps":
            machine.grant = start + 9000
        if what == "compute extend":
            stored = m.record(HANDLE)
            stored["compute"]["grant"] = machine.grant
            m._store(HANDLE, stored)
        return whole(*args)

    whole = admission.certify
    monkeypatch.setattr(lifecycle, "grant_deadline", grant_deadline)
    monkeypatch.setattr(admission, "certify", certify)
    machine.restart("boot-2")
    if what == "the service is silent":
        with pytest.raises(httpx.ConnectError):
            machine.visit()
        assert m.record(HANDLE)["state"] == "running" and not m._stop.called
        silent.clear()
        machine.grant = start + 9000
    assert not machine.visit()
    saved = machine.compute()
    assert m.record(HANDLE)["state"] == "running" and not m._stop.called
    assert machine.passes == 1 and saved["grant"] == machine.grant
    if what != "the clock jumps":  # With such a clock nothing is admitted, but nothing ends either.
        assert saved["admission"] == "admitted" and "restart" not in saved
    clock[0] += 20_000  # Now it is over at the service, too.
    assert machine.visit() and m._stop.call_count == 1 and m.record(HANDLE)["state"] == "cleanup_pending"


@pytest.mark.parametrize("look", ["a sweep", "the timer before the first admission", "the timer at a stopped machine"])
def test_a_stored_end_that_is_over_ends_no_lease_that_the_service_extended(lease, look):  # noqa: F811
    from dot_bridge.events import read

    m = lease.m
    first = look == "the timer before the first admission"
    row = admitted_row(lease, checkpoint_required=not first, grant=time.time() - 60)
    if first:
        row["compute"]["admission"] = "incomplete"
        m._store(HANDLE, row)
    m.asb.unary.return_value = spec(row, int(time.time()) + 9000)
    if look == "a sweep":
        assert lifecycle.command(m, "reap", HANDLE)[1] == 0
    else:
        if not first:
            m.service.status.return_value = {"phase": "stopped", "status": "offline"}
        assert not m._check_lease(HANDLE, m.record(HANDLE))
    assert m.record(HANDLE)["state"] == "running" and not discards(lease)
    if look != "the timer at a stopped machine":
        return
    m.asb.unary.side_effect = httpx.ConnectError("no route")
    assert not m._check_lease(HANDLE, m.record(HANDLE)) and m.record(HANDLE)["state"] == "running"
    assert not any(r["kind"] == "lease.ended" for r in read(m.home, None))
    m.asb.unary.side_effect = None
    m.asb.unary.return_value = spec(row, int(time.time()) - 60)
    assert m._check_lease(HANDLE, m.record(HANDLE)) and m.record(HANDLE) is None
    assert [r["kind"] for r in read(m.home, None)].count("lease.ended") == 1


def test_a_clock_that_jumps_does_not_end_a_machine_that_is_stopped_for_a_moment(lease, monkeypatch):  # noqa: F811
    m, real = lease.m, time.time
    admitted_row(lease, checkpoint_required=True)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    assert not m._check_lease(HANDLE, m.record(HANDLE))
    monkeypatch.setattr(time, "time", lambda: real() + 7200)
    runtime_env.note_clock_offset(-7200, "test")
    assert not m._check_lease(HANDLE, m.record(HANDLE)) and m.record(HANDLE)["state"] == "running"


def test_a_clock_that_goes_back_hides_no_restart_and_no_new_file(machine, monkeypatch):
    real = time.time
    machine.visit()
    monkeypatch.setattr(time, "time", lambda: real() - 18_000)
    machine.restart("boot-2")
    assert not machine.visit()
    saved = machine.compute()
    assert machine.passes == 1 and saved["ssh"]["boot_id"] == "boot-2" and "restart" not in saved
    assert saved["checkpoint"]["verified_at"] <= time.time()


@pytest.mark.parametrize("case", ["at work", "at work and to be stopped", "cleanup"])
def test_doctor_calls_a_machine_at_work_healthy_and_a_cleanup_pending(live, monkeypatch, case):  # noqa: F811
    """Seen live: 11 of 23 runs met the lock of the timer or of a login, and called the machine a pending cleanup."""
    m = live.m
    monkeypatch.setattr(env_access.Environments, "_check_fork", lambda *a, **k: None)
    if case == "cleanup":
        row = m.record(HANDLE)
        row["state"] = "cleanup_pending"
        m._store(HANDLE, row)
    elif case == "at work and to be stopped":
        m._stop_request(HANDLE).write_text("1")
    with work_lock_elsewhere(m.home):
        report = env_access.doctor_environments(m.home, m.backend, m.asb)
    if case == "at work":
        assert report["active"] == [HANDLE] and not report["pending"] and "recovery" not in report, report
    else:
        assert report["pending"] == [HANDLE] and "cleanup remains pending" in report["recovery"], report


def test_a_pause_of_the_timer_ends_when_the_clock_goes_back(live):  # noqa: F811
    visits = maintenance.Visits(lambda: live.m)
    visits.visit = Mock()
    for pause, visited in ((100, False), (18_000, True)):
        visits.due[HANDLE] = time.time() + pause
        assert visits.look()
        for thread in visits.threads.values():
            thread.join(30)
        assert visits.visit.called is visited


def test_a_request_of_eight_hours_starts_with_a_first_grant_of_six(machine, monkeypatch):
    """`compute up --ttl 8h`: the service gives 6 hours at first. The start was never admitted, and so never renewed."""
    m, now = machine.m, time.time()
    monkeypatch.setattr(
        admission, "wait_for_timer", lambda manager, worker, _: machine.visit() or manager.record(worker)
    )
    row = m.record(HANDLE)
    row["create_at"] = now
    for key in ("admitted_at", "checks", "routes", "checks_completed_at"):
        row["compute"].pop(key, None)
    machine.grant = now + 6 * 3600
    row["compute"].update(admission="allocating", ttl_seconds=8 * 3600, grant=machine.grant)
    m._store(HANDLE, row)
    out, code = admission.launch(m, RESUME)
    assert code == 0 and out["state"] == "ready" and out["short_grant"] and machine.passes == 1, out
    until = f"renewed by itself until {time.strftime('%H:%M', time.gmtime(now + 8 * 3600))} UTC (in 8 h)"
    assert out["lifetime"].endswith(until) and f"| expires {out['expires_at']}, {until}" in admission.ready_line(out)
    assert until in lifecycle.command(m, "status", HANDLE)[0]["lifetime"]
    assert admission.connect(m, args_for()) == (None, 0)
    row = m.record(HANDLE)
    assert not lifecycle.renewal_due(row, machine.grant, now + 60)
    assert lifecycle.renewal_due(row, machine.grant, machine.grant - 500)  # Then the rest of the 8 hours.


@pytest.mark.parametrize(
    "command, code, told",
    [
        (["echo ok $(id -un)"], 127, True),
        (["echo", "ok"], 127, False),
        (["echo ok"], 1, False),
        (["nosuch"], 127, False),
    ],
)
def test_one_quoted_command_is_explained_when_the_machine_does_not_find_it(machine, capsys, command, code, told):
    """`compute ssh dev -- 'echo ok'` looks for a program with a space in its name."""
    session.ssh.return_value = subprocess.CompletedProcess([], code, b"", b"")
    assert admission.connect(machine.m, args_for(command=command)) == (None, code)
    said = capsys.readouterr()
    assert ("as the name of one program" in said.err and "sh -c '" in said.err) is told and not said.out
    assert list(session.ssh.call_args.args[4]) == command  # What runs is not changed.


def test_after_an_extension_to_eight_hours_logins_go_on(machine):
    row = machine.m.record(HANDLE)
    row["compute"]["ttl_seconds"] = 48 * 3600
    machine.m._store(HANDLE, row)
    assert admission.connect(machine.m, args_for()) == (None, 0)


UNREADABLE = [{}, {"spec": {}}, {"spec": {"install_script": "x", "lease_expires_at": "soon"}}]


@pytest.mark.parametrize("phase", ["stopped", None])
@pytest.mark.parametrize("answer", [*UNREADABLE, "later", "refused", "outage"], ids=str)
def test_an_answer_that_nobody_can_read_ends_no_machine(lease, phase, answer):  # noqa: F811
    """Another PC has extended the lease, so the stored end is an old one."""
    m = lease.m
    row = admitted_row(lease, checkpoint_required=True, grant=time.time() - 120)
    m.service.status.return_value = {"status": "unknown", "phase": phase}
    faults = {
        "refused": AsbRpcError("no", rpc_code="PERMISSION_DENIED", status_code=403),
        "outage": httpx.ConnectError("no route"),
    }
    m.asb.unary.side_effect = faults.get(answer) if isinstance(answer, str) else None
    m.asb.unary.return_value = spec(row, int(time.time()) + 9000) if answer == "later" else answer
    for ends in (lambda: m._check_lease(HANDLE, m.record(HANDLE)), lambda: lifecycle.command(m, "reap", HANDLE)):
        with suppress(BridgeError, httpx.HTTPError):
            ends()
        assert m.record(HANDLE)["state"] == "running" and not discards(lease)
    # The service says itself that the end has passed, or that it knows no such machine.
    gone = AsbRpcError("unknown", rpc_code="NOT_FOUND", status_code=404)
    for m.asb.unary.side_effect in (None, gone):
        m.asb.unary.return_value = spec(row, int(time.time()) - 60)
        assert draft.has_ended(m, HANDLE, row, draft.environment_status(m, row, "env-id", running=False)["phase"])


def test_a_fault_of_this_program_is_no_end_and_no_silence(lease, monkeypatch):  # noqa: F811
    """A name that is not there looked like "the grant is over", and at another place like a silent service."""
    row = admitted_row(lease, grant=time.time() - 120)
    monkeypatch.setattr(lifecycle, "grant_deadline", Mock(side_effect=NameError("a lost import")))
    with pytest.raises(NameError):
        draft.grant_over(lease.m, row)
    row.update(discard_ack=True, discard_revision=1)
    lease.service.read.side_effect = AttributeError("a lost method")
    with pytest.raises(AttributeError):
        draft.draft_ended(lease.m, row, {"phase": "deleted"})


@pytest.mark.parametrize("over", [False, True], ids=["grant runs", "grant is over"])
def test_the_end_of_a_stopped_machine_without_a_draft_is_not_claimed(lease, over):  # noqa: F811
    """Its configuration was deleted while the platform had stopped it. It can come back until its grant is over."""
    m = lease.m
    grant = time.time() + (-120 if over else 9000)
    row = admitted_row(lease, grant=grant)
    gone = AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)
    lease.service._call.side_effect = gone
    lease.service.read.side_effect = gone
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    m.asb.unary.return_value = spec(row, int(grant))
    out, code = lifecycle.command(m, "down", HANDLE, skip_copy=True)
    assert code == 0 and out["state"] == "released" and m.record(HANDLE) is None, out
    said = out.get("detail") or ""
    assert ("there was nothing to end" in said) is not over
    assert over or f"it ends by itself with its grant, at {lifecycle.clock_text(int(grant))}"[:-4] in said, said


def test_a_visit_renews_before_work_that_can_outlast_the_grant(running, monkeypatch):
    """31 minutes are left, so no renewal is due yet. A repair of 45 minutes begins, and nothing renews meanwhile."""
    m = running.m
    row = m.record(HANDLE)
    row["compute"].update(guest_options={}, ttl_seconds=30_000, grant=10_000 + 1860)
    m._store(HANDLE, row)
    assert not lifecycle.renewal_due(row, 11_860, 10_000)
    m.asb.unary.side_effect = [spec(row, int(row["compute"]["grant"])), {}, spec(row, 31_600)]
    seen = []
    monkeypatch.setattr(m, "_check_lease", lambda *a, **k: seen.append(m.record(HANDLE)["compute"]["grant"]))
    visits = maintenance.Visits(lambda: m)
    visit_one(visits, HANDLE, m.record(HANDLE))
    assert seen == [31_600]
    # A service that does not extend it is not asked at every visit while there is time.
    row = m.record(HANDLE)
    row["compute"].update(grant=10_000 + 5000, renewal={})
    m._store(HANDLE, row)
    m.asb.unary.side_effect = lambda method, *a, **k: spec(row, 15_000) if "Read" in method else {}
    m.asb.unary.reset_mock()
    for _ in range(5):
        visit_one(visits, HANDLE, m.record(HANDLE))
        running.now[0] += 30
    assert sum("Resume" in call.args[0] for call in m.asb.unary.call_args_list) == 1


@pytest.fixture
def cut_off(running, monkeypatch):
    """The PC wakes with this much left of the grant, and its network is not there yet."""
    m, seen = running.m, []
    monkeypatch.setattr(m, "_check_lease", lambda *a, **k: seen.append(m.record(HANDLE)["compute"]["grant"]))
    visits = maintenance.Visits(lambda: m)

    def wake(left, fault):
        row = m.record(HANDLE)
        row["compute"].update(guest_options={}, ttl_seconds=30_000, grant=running.now[0] + left, renewal={})
        m._store(HANDLE, row)
        m.asb.unary.side_effect = fault
        return row

    def visit():
        visit_one(visits, HANDLE, m.record(HANDLE))

    return SimpleNamespace(m=m, seen=seen, visits=visits, wake=wake, visit=visit, now=running.now)


@pytest.mark.parametrize("lost", ["request", "answer"])
def test_no_long_work_begins_while_the_renewal_fails(cut_off, lost):
    """75 minutes are left, and a repair and a copy can take 90. Nothing renews meanwhile."""
    row = cut_off.wake(4500, None)
    fault = httpx.ConnectError("no route")
    sent = False

    def lose_reply(method, *args, **kwargs):
        nonlocal sent
        if method.endswith("/ResumeManagedEnvironment"):
            sent = True
            return {}
        if sent:
            sent = False
            raise fault
        return spec(row, int(row["compute"]["grant"]))

    cut_off.m.asb.unary.side_effect = fault if lost == "request" else lose_reply
    for pause in (10, 20, 40, 60, 60):
        cut_off.visit()
        assert not cut_off.seen and abs(cut_off.visits.due[HANDLE] - time.time() - pause) < 2
        cut_off.now[0] += pause
    timer = cut_off.m.record(HANDLE)["compute"]["timer"]
    assert timer["failed"]["step"] == "renewal"  # `status` shows why the timer waits.
    cut_off.m.asb.unary.side_effect = lambda method, *a, **k: {} if "Resume" in method else spec(row, 31_600)
    cut_off.visit()
    assert cut_off.seen == [31_600] and HANDLE not in cut_off.visits.due


@pytest.mark.parametrize(
    "left, fault, why",
    [
        (1500, httpx.ConnectError("no route"), "the outputs are copied in the last half hour"),
        (4500, AsbRpcError("no", rpc_code="PERMISSION_DENIED", status_code=403), "another try cannot help"),
        (4500, "stop", "its user ends it"),
    ],
    ids=["emergency", "refused", "stop"],
)
def test_the_work_goes_on_although_the_renewal_failed(cut_off, left, fault, why):
    if fault == "stop":
        cut_off.m._stop_request(HANDLE).write_text("1")
        fault = httpx.ConnectError("no route")
    cut_off.wake(left, fault)
    cut_off.visit()
    assert len(cut_off.seen) == 1, why


def test_a_restarted_machine_whose_last_step_failed_is_tried_again(machine, monkeypatch):
    """The last step finds no tick of the timer (R8). The pass ends incomplete, and a later visit begins another one."""
    real = admission.lease_timer_check
    stale = {"ok": False, "at": time.time(), "reason": "timer_stale"}
    monkeypatch.setattr(admission, "lease_timer_check", lambda *a: dict(stale))
    machine.restart("boot-2")
    assert not machine.visit()
    saved = machine.compute()
    assert machine.passes == 1 and saved["restart"]["incomplete"] == 1 and "recovery_certifying" not in saved
    assert saved["admission"] == "admitted"  # A machine without a guest keeps this word, so the gate stays open.
    monkeypatch.setattr(admission, "lease_timer_check", real)
    row = machine.m.record(HANDLE)
    for record, key in ((row["compute"]["restart"], "at"), (row["compute"], "checks_completed_at")):
        record[key] -= 1000
    machine.m._store(HANDLE, row)
    assert not machine.visit() and machine.passes == 2 and "restart" not in machine.compute()


@pytest.mark.parametrize("by", ["prove", "standing_proof"])
def test_a_login_that_a_restart_overtakes_gets_no_session(machine, monkeypatch, by):
    """Somebody sees the restart between the proof of this login and its ticket."""
    m, real = machine.m, getattr(admission, by)
    if by == "standing_proof":
        assert admission.connect(m, args_for()) == (None, 0)

    def then_it_restarts(*args, **options):
        found = real(*args, **options)
        monkeypatch.setattr(admission, by, real)
        machine.restart("boot-2")
        with pytest.raises(session.Restarted):
            admission.prove(m, HANDLE, m.record(HANDLE))
        return found

    monkeypatch.setattr(admission, by, then_it_restarts)
    session.ssh.reset_mock()
    out, code = admission.connect(m, args_for())
    assert not session.ssh.called and code == 1 and out["reason"] == "lease_restarted", out
    assert not machine.compute().get("tickets")


def test_two_restarts_in_a_row_during_a_setup_are_not_lost(machine, monkeypatch):
    real, boots = session.shell, ["boot-4", "boot-3"]

    def shell(manager, row, argv):
        reply = real(manager, row, argv)
        if argv[2:3] == [session.START] and boots:
            machine.restart(boots.pop())
        return reply

    monkeypatch.setattr(session, "shell", shell)
    machine.restart("boot-2")
    for _ in range(2):
        with pytest.raises(BridgeError, match="boot identity"):
            machine.visit()
        assert machine.compute()["restart"] and machine.passes == 0
    assert not machine.visit()
    saved = machine.compute()
    assert saved["ssh"]["boot_id"] == "boot-4" and saved["portal_host_key"] == "platform-key-of-boot-4"
    assert machine.passes == 1 and "restart" not in saved and saved["restarted"]["count"] == 1


def test_an_interrupted_admission_of_a_restarted_machine_is_repeated(machine):
    machine.restart("boot-2")
    machine.outages = admission.R1_TRIES
    with pytest.raises(httpx.ConnectError):
        machine.visit()
    assert machine.passes == 0 and machine.compute()["ssh"]["boot_id"] == "boot-2"
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    assert code == 1 and out["reason"] == "lease_restarted" and out["ssh_argv"] is None, out
    out, code = admission.connect(machine.m, args_for())
    assert code == 1 and out["reason"] == "lease_restarted" and "portal is not open again" in out["detail"], out
    assert not machine.visit()
    assert machine.passes == 1
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    assert code == 0 and out["state"] == "ready" and out["restarted"]["count"] == 1, out
    assert "restart" not in machine.compute() and admission.connect(machine.m, args_for()) == (None, 0)
    assert not machine.visit() and machine.passes == 1


def test_resume_repeats_an_interrupted_admission(machine, monkeypatch):
    machine.restart("boot-2")
    machine.outages = admission.R1_TRIES
    with pytest.raises(httpx.ConnectError):
        machine.visit()

    def timer(manager, worker, process):
        assert not machine.visit()  # the timer ticks, and leaves the waiting pass to its owner
        return manager.record(worker)

    monkeypatch.setattr(admission, "wait_for_timer", timer)
    out, code = admission.launch(machine.m, SimpleNamespace(resume=HANDLE, config_name=None))
    assert code == 0 and out["state"] == "ready" and machine.passes == 1, out
    assert admission.connect(machine.m, args_for()) == (None, 0)


def test_the_gateway_leaves_a_repair_to_the_timer(machine):
    """No timer has looked at it for a while, so the gateway looks. It notes the restart and repairs nothing."""
    machine.restart("boot-2")
    row = machine.m.record(HANDLE)
    row["compute"].pop("timer", None)
    machine.m._store(HANDLE, row)
    recovery = env_access.ManagedRecovery(machine.m, threading.Event())
    for _ in range(2):
        for task in recovery.tick():
            task.join(30)
    saved = machine.compute()
    assert machine.passes == 0 and saved["restart"] and saved["ssh"]["boot_id"] == "boot-1"
    assert not machine.visit() and machine.passes == 1 and "restart" not in machine.compute()


def test_a_restarted_machine_that_fails_a_check_is_admitted_again_later(machine):
    machine.failing = ("R2",)
    machine.restart("boot-2")
    assert not machine.visit() and not machine.visit()
    assert machine.passes == 1  # not again at once
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    assert code == 1 and out["reason"] == "no_verified_route" and out["ssh_argv"] is None, out
    row = machine.m.record(HANDLE)
    for record, key in ((row["compute"]["restart"], "at"), (row["compute"], "checks_completed_at")):
        record[key] -= 1000
    machine.m._store(HANDLE, row)
    machine.failing = ()
    assert not machine.visit() and machine.passes == 2 and "restart" not in machine.compute()


def test_a_lasting_failure_is_certified_less_and_less_often(machine, monkeypatch):
    machine.failing = ("R2",)
    machine.restart("boot-2")
    start, clock, ticks = time.time(), [0], itertools.count()
    monkeypatch.setattr(time, "time", lambda: start + clock[0] + next(ticks) / 1e6)
    passes = []
    for clock[0] in range(0, 7200, 30):  # within the grant of the stand-in
        before = machine.passes
        assert not machine.visit()
        if machine.passes > before:
            passes.append(clock[0])
    waits = [b - a for a, b in zip(passes, passes[1:], strict=False)]
    assert len([p for p in passes if p < 3600]) <= 5, passes
    assert waits == sorted(waits) and 120 <= waits[0] <= 180, waits
    assert admission.REPEAT_LIMIT_S <= waits[-1] <= admission.REPEAT_LIMIT_S + 60, waits
    machine.failing = ()
    machine.restart("boot-3")  # another restart does not wait
    clock[0] = passes[-1] + 60
    assert not machine.visit() and "restart" not in machine.compute()


def test_the_status_of_a_restarted_lease_names_a_missing_timer(machine, monkeypatch):
    machine.outages = admission.R1_TRIES
    machine.restart("boot-2")
    with pytest.raises(httpx.ConnectError):
        machine.visit()
    out, _ = lifecycle.command(machine.m, "status", HANDLE)
    assert out["reason"] == "lease_restarted" and "The lease timer repeats the admission" in out["detail"], out
    monkeypatch.setattr(maintenance, "alive", lambda home: False)
    out, _ = lifecycle.command(machine.m, "status", HANDLE)
    assert out["reason"] == "lease_restarted" and "timer is not running" in out["detail"], out
    assert "repeats the admission" not in out["detail"] and parse(out["next_argv"]).resume == HANDLE


def test_a_second_restart_during_the_admission_is_not_lost(machine):
    machine.failing = ("R2",)
    machine.restart("boot-2")
    machine.visit()
    machine.failing = ()
    machine.restart("boot-3")
    assert not machine.visit()
    saved = machine.compute()
    assert machine.passes == 2 and saved["ssh"]["boot_id"] == "boot-3" and "restart" not in saved


def test_outputs_that_cannot_be_copied_do_not_hold_back_the_admission(machine, monkeypatch):
    row = machine.m.record(HANDLE)
    row["compute"]["checkpoint"]["verified_at"] -= 1000
    machine.m._store(HANDLE, row)
    broken = BridgeError("Guest checkpoint collection failed.", code="environment_unverified")
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", Mock(side_effect=broken))
    machine.restart("boot-2")
    with pytest.raises(BridgeError, match="collection failed"):
        machine.visit()
    assert machine.passes == 1 and "restart" not in machine.compute()


def test_resume_returns_early_only_if_a_login_would_pass(machine, monkeypatch):
    certified = Mock(side_effect=BridgeError("certified again", code="environment_unverified"))
    monkeypatch.setattr(admission, "admit", certified)
    args = SimpleNamespace(resume=HANDLE, config_name=None)
    out, code = admission.launch(machine.m, args)
    assert code == 0 and out["state"] == "ready" and not certified.called
    monkeypatch.setattr(session, "origin", lambda *a: "https://other.chatgpt.site")
    out, code = admission.launch(machine.m, args)
    assert code == 1 and out["detail"].startswith("certified again. ") and certified.called
    assert out["next_argv"][-2:] == ["status", HANDLE] and "compute down" not in out["detail"]


CHANGED = CloudEnvConfigError("Changed since the bake: rootbox (content). Run compute repair.")


def test_a_restarted_plain_machine_with_a_changed_program_is_admitted_after_the_repair(machine, monkeypatch):
    whole = session.access
    monkeypatch.setattr(session, "access", Mock(side_effect=CHANGED))
    monkeypatch.setattr(maintenance, "_in_timer", True)
    machine.restart("boot-2")
    visits = maintenance.Visits(lambda: machine.m)
    for _ in range(2):
        visit_one(visits, HANDLE, machine.m.record(HANDLE))
    saved = machine.compute()
    assert saved["restart"] and not saved.get("replaced") and "compute repair" in saved["timer"]["failed"]["detail"]
    assert lifecycle.keep(machine.m, HANDLE, duration="48h")[1] == 0
    monkeypatch.setattr(session, "access", whole)  # compute repair --apply
    visit_one(visits, HANDLE, machine.m.record(HANDLE))
    out, code = lifecycle.command(machine.m, "status", HANDLE)
    assert code == 0 and out["state"] == "ready" and out["restarted"]["count"] == 1 and out["kept_until"], out


def test_a_plain_machine_with_a_changed_program_still_gives_its_files_at_the_end(lease, monkeypatch):  # noqa: F811
    _, payload = retirable(lease, **RESTARTED)
    monkeypatch.setattr(draft, "lease_manifest", Mock(side_effect=CHANGED))
    out, code = lifecycle.command(lease.m, "down", HANDLE)
    assert code == 0 and out["state"] == "released" and copies(lease.m) == [payload], out


def test_the_status_of_a_plain_machine_has_its_lifetime_and_its_processes(live, monkeypatch):  # noqa: F811
    monkeypatch.setattr(session, "shell", lambda *a: json.dumps({"count": 20_000, "zombies": 3, "reaped": True}))
    monkeypatch.setattr(maintenance, "alive", lambda home: True)
    out, code = lifecycle.command(live.m, "status", HANDLE)
    assert code == 0 and out["processes"]["percent"] == 62 and "expires in" in out["lifetime"], out
    assert "20000 of about 32000 processes" in out["warning"] and out["holder"]["handle"] == HANDLE


def test_the_timer_process_knows_that_it_is_the_timer(tmp_path, monkeypatch):
    """`python -m` loads the module as __main__. The repairs ask the imported module."""
    ran = Mock()
    monkeypatch.setattr(maintenance, "run", ran)
    monkeypatch.setattr(sys, "argv", ["compute_maintenance", str(tmp_path)])
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    runpy.run_module("dot_bridge.compute_maintenance", run_name="__main__")
    ran.assert_called_once_with(tmp_path)


def test_the_workspace_keeps_its_first_name(tmp_path):
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("No POSIX shell")
    script = session.WORKSPACE_MARK.replace("/workspace/", tmp_path.as_posix() + "/")
    names = {subprocess.run([shell, "-c", script], capture_output=True, text=True).stdout for _ in range(3)}
    assert len(names) == 1 and re.fullmatch("[0-9a-f]{32}", names.pop())
    assert [p.name for p in tmp_path.iterdir()] == [".dot-bridge-lease"]


# --- a lease can always be ended ------------------------------------------------------------------------------


def replaced_lease(lease, **compute):  # noqa: F811
    row = admitted_row(lease, checkpoint_required=True, **compute)
    row["compute"]["replaced"] = {"at": 1, "changed": ["boot_id", "host_key"]}
    lease.m._store(HANDLE, row)
    lease.m._wait = Mock(return_value={"phase": "deleted"})
    return lease.m


@pytest.mark.parametrize("legacy_disk", [False, True])
def test_a_replaced_machine_is_salvaged_and_retired(lease, legacy_disk):  # noqa: F811
    m, payload = replaced_lease(lease), zip_bytes()
    if legacy_disk:
        row = m.record(HANDLE)
        row["compute"].pop("workspace_id", None)
        row["compute"]["replaced"]["reason"] = "new_disk"
        m._store(HANDLE, row)
    collection(lease, payload)
    out, code = lifecycle.command(m, "down", HANDLE)
    assert code == 0 and out["state"] == "released", out
    assert Path(out["checkpoint"]["path"]).read_bytes() == payload
    assert m.record(HANDLE) is None
    lease.slot.release.assert_called_once()


def test_a_replaced_machine_without_readable_files_waits_for_consent(lease):  # noqa: F811
    m = replaced_lease(lease, checkpoint={"path": "earlier.zip", "files": 3, "verified_at": 5})
    lease.m.service.execute.side_effect = lambda *a, **k: {"exit_code": 1, "stdout": "", "stderr": ""}
    for action in ("down", "reap"):
        out, code = lifecycle.command(m, action, HANDLE)
        assert code and not discards(lease) and f"compute down {HANDLE} --skip-copy" in out["detail"]
        assert m.record(HANDLE)["compute"]["checkpoint"]["path"] == "earlier.zip"
    out, code = lifecycle.command(m, "down", HANDLE, skip_copy=True)
    assert code == 0 and out["state"] == "released" and discards(lease)


def discards(lease):  # noqa: F811
    return [c for c in lease.service._call.call_args_list if c.args[0] == "DISCARD_ONBOARDING"]


@pytest.mark.parametrize(
    "failure", ["damaged transfer", "full disk here", "a file that cannot be copied", "a killed read"]
)
def test_a_failed_copy_keeps_a_replaced_machine_with_its_files(lease, monkeypatch, failure):  # noqa: F811
    m = replaced_lease(lease)
    collection(lease, zip_bytes())
    if failure == "damaged transfer":
        m.service.read_file.return_value = b"damaged"
    elif failure == "full disk here":
        full = OSError(errno.ENOSPC, "No space left on device")
        monkeypatch.setattr(compute_checkpoint, "copy_outputs", Mock(side_effect=full))
    elif failure == "a killed read":
        m.service.execute.side_effect = lambda *a, **k: {"exit_code": 137, "stdout": "", "stderr": ""}
    else:
        answer = m.service.execute.side_effect
        m.service.execute.side_effect = lambda env, argv, **k: (
            {"exit_code": 1, "stdout": "", "stderr": ""} if argv[0] == "python3" else answer(env, argv, **k)
        )
    out, code = lifecycle.command(m, "down", HANDLE)
    assert code == 1 and "--skip-copy" in out["detail"] and m.record(HANDLE), out
    assert not discards(lease)
    out, code = lifecycle.command(m, "down", HANDLE, skip_copy=True)
    assert code == 0 and out["state"] == "released" and discards(lease)


def test_an_empty_new_workspace_never_replaces_the_last_copy(lease, monkeypatch):  # noqa: F811
    m = replaced_lease(lease, checkpoint={"path": "earlier.zip", "files": 3, "verified_at": 5})
    empty = Mock(return_value={"path": "new.zip", "files": 0, "verified_at": 9})
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", empty)
    out, code = lifecycle.command(m, "down", HANDLE)
    assert code == 0 and empty.call_args.kwargs == {"salvage": True}
    assert out["checkpoint"]["path"] == "earlier.zip" and "its workspace is empty" in out["detail"]


@pytest.mark.parametrize("replaced", [False, True])
def test_an_expired_lease_frees_its_slot_without_a_command(lease, replaced):  # noqa: F811
    row = admitted_row(lease, clock=time.time() - 9100, checkpoint_required=True)
    if replaced:
        row["compute"]["replaced"] = {"at": 1, "changed": ["boot_id"]}
        lease.m._store(HANDLE, row)
    lease.m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    lease.m.asb.unary.return_value = spec(row, int(row["compute"]["grant"]))
    lease.service._call.side_effect = lambda name, req: lease.reply if name == "READ_ONBOARDING" else {}
    assert lease.m._check_lease(HANDLE, lease.m.record(HANDLE))
    assert lease.m.record(HANDLE) is None
    lease.slot.release.assert_called_once()


def test_an_environment_that_the_service_forgot_after_expiry_is_gone(lease):  # noqa: F811
    admitted_row(lease, clock=time.time() - 9100, checkpoint_required=True)
    gone = AsbRpcError("not found", rpc_code="NOT_FOUND", status_code=200)
    lease.m.service.status.side_effect = gone
    lease.service._call.side_effect = gone
    out, code = lifecycle.command(lease.m, "reap", HANDLE)
    assert code == 0 and out["state"] == "released" and "already deleted the machine" in out["detail"], out


def test_a_short_stop_of_the_platform_ends_nothing(lease, monkeypatch):  # noqa: F811
    m = lease.m
    admitted_row(lease, checkpoint_required=True)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    assert not m._check_lease(HANDLE, m.record(HANDLE))
    since = m.record(HANDLE)["compute"]["stopped_since"]
    lease.slot.release.assert_not_called()
    m.service.status.return_value = {"phase": "running", "status": "connected"}
    with pytest.raises(BridgeError):  # the stand-in machine has no listener; the stop is over
        m._check_lease(HANDLE, m.record(HANDLE))
    assert "stopped_since" not in m.record(HANDLE)["compute"]
    assert since


@pytest.mark.parametrize("service", ["a later end", "no answer", "over"])
@pytest.mark.parametrize("stored", ["running", "over", "unknown"])
@pytest.mark.parametrize("how", ["timer", "reap", "up"])
def test_a_machine_that_stays_stopped_keeps_its_lease_until_its_grant_is_over(lease, how, stored, service):  # noqa: F811
    """The platform can start it again with its files. Another PC can have extended it, and only the service knows."""
    m, now = lease.m, time.time()
    admitted_row(lease, checkpoint_required=True, stopped_since=now - 5 * draft.STOPPED_PATIENCE_S)
    row = m.record(HANDLE)
    row["compute"]["grant"] = now + 3000 if stored == "running" else now - 100
    if stored == "unknown":  # The start ended after its machine was made, and before it read the grant.
        del row["compute"]["grant"]
    m._store(HANDLE, row)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    end = int(now) + 3000 if service == "a later end" else int(now) - 100
    silent = AsbRpcError("The service did not answer.", method="ReadEnvironmentSpec")
    silent.__cause__ = httpx.ConnectError("no route")
    m.asb.unary.side_effect = silent if service == "no answer" else lambda *a, **k: spec(row, end)
    for _ in range(3):
        if how == "timer":
            with suppress(BridgeError):
                m._check_lease(HANDLE, m.record(HANDLE) or row)
        elif how == "reap":
            lifecycle.command(m, "reap", None)
        else:
            env_access.free_ended(m, row["environment_config_id"])
    ended = service == "over" and (stored != "running" or how == "reap")
    assert (m.record(HANDLE) is None) is ended and bool(discards(lease)) is ended
    if not ended:
        assert m.record(HANDLE)["state"] == "running"


def test_the_sweep_keeps_a_machine_that_is_stopped_for_a_moment(lease):  # noqa: F811
    m = lease.m
    admitted_row(lease, checkpoint_required=True)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    m.asb.unary.return_value = spec(m.record(HANDLE), int(time.time()) + 9000)
    for worker in (None, HANDLE):
        for dry_run in (True, False):
            assert lifecycle.command(m, "reap", worker, dry_run=dry_run)[1] == 0
            assert m.record(HANDLE)["state"] == "running" and not discards(lease)
    m.asb.unary.return_value = spec(m.record(HANDLE), int(time.time()) - 100)
    out, code = lifecycle.command(m, "reap", None)
    assert code == 0 and m.record(HANDLE) is None and discards(lease)
    assert "already stopped the machine" in out["results"][0]["detail"]


NO_PROGRAMS = dict(daemon=False, lease_listening=False, lease_loopback_only=False, lease_socket_owned=False)
RESTARTED = {**NO_PROGRAMS, "boot_id": "boot-2"}


def retirable(lease, **seen):  # noqa: F811
    """An admitted lease whose machine answers the exec channel with its outputs, and `seen` for its identity."""
    row, host = with_pin(lease, checkpoint_required=True, workspace_id=MARK)
    row["compute"]["ssh"].update(pid=7, birth="1")
    lease.m._store(HANDLE, row)
    payload = zip_bytes()
    collection(lease, payload)
    machine = dict(
        daemon=True,
        complete_tables=True,
        lease_listening=True,
        lease_loopback_only=True,
        lease_socket_owned=True,
        penalty_exempt=[",".join(session.EXEMPT)],
        port=20480,
        pid=7,
        birth="1",
        boot_id="boot-1",
        workspace=MARK,
        host_fingerprint=session.compute_keys.fingerprint(host),
    )
    machine.update(seen)
    answer = lease.m.service.execute.side_effect
    lease.m.service.execute.side_effect = lambda env, argv, **k: (
        {"exit_code": 0, "stdout": json.dumps(machine)} if session.GUEST_IDENTITY in argv else answer(env, argv, **k)
    )
    lease.m._wait = Mock(return_value={"phase": "deleted"})
    return machine, payload


def copies(m):
    return [c.read_bytes() for c in (m.home / ".dot_bridge/compute-output").rglob("checkpoint-*.zip")]


@pytest.mark.parametrize("back", [{}, NO_PROGRAMS, RESTARTED], ids=["as it was", "same boot", "new boot"])
def test_down_waits_for_the_files_of_a_stopped_machine(lease, monkeypatch, back):  # noqa: F811
    m = lease.m
    started = Mock()
    monkeypatch.setattr(maintenance, "spawn", started)
    machine, payload = retirable(lease)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    out, code = lifecycle.down(m, HANDLE, lambda text: None)
    assert code == 1 and out["state"] == "pending" and out["reason"] == "cloud_env_offline", out
    assert "can start it again with its files" in out["detail"] and "--skip-copy" in out["detail"]
    assert m.record(HANDLE)["state"] == "cleanup_pending" and not discards(lease)
    started.assert_called_once_with(m.home)  # the timer completes it
    m.service.status.return_value = {"phase": "running", "status": "connected"}
    machine.update(back)
    assert m._check_lease(HANDLE, m.record(HANDLE)) and m.record(HANDLE) is None
    assert copies(m) == [payload]


@pytest.mark.parametrize("seen", [NO_PROGRAMS, RESTARTED], ids=["same boot", "new boot"])
def test_down_copies_the_files_of_a_restarted_lease(lease, seen):  # noqa: F811
    _, payload = retirable(lease, **seen)
    out, code = lifecycle.command(lease.m, "down", HANDLE)
    assert code == 0 and out["state"] == "released" and "incomplete_copy" not in out["retirement"], out
    assert copies(lease.m) == [payload] and lease.m.record(HANDLE) is None


def test_down_still_tells_another_workspace_from_the_files_of_the_lease(lease):  # noqa: F811
    retirable(lease, **RESTARTED, workspace="cd" * 16)
    out, code = lifecycle.command(lease.m, "down", HANDLE)
    assert code == 1 and out["reason"] == "environment_replaced" and not discards(lease), out
    assert lease.m.record(HANDLE)["compute"]["replaced"]["changed"] == ["boot_id", "workspace"]
    out, code = lifecycle.command(lease.m, "reap", HANDLE)  # from now on as a replaced machine
    assert code == 0 and out["state"] == "released" and discards(lease), out


GUEST_OFF = "Guest kit operation failed. FileNotFoundError: supervisor.sock"


@pytest.mark.parametrize("case", ["restarted", "router", "early", "stopped by the user", "outage", "cannot start"])
def test_the_final_copy_starts_the_guest_of_a_restarted_container(lease, monkeypatch, case):  # noqa: F811
    m, calls = lease.m, []
    row = admitted_row(lease, guest_options={}, uml_identity={"name": "guest"})
    row["state"] = "cleanup_pending"
    if case == "early":
        row["compute"].update(admission="incomplete", admitted_at=None, usable_at=time.time() - 60)
    row["compute"]["ssh"].update(pid=7, birth="1")
    row["compute"]["guest_stopped"] = case == "stopped by the user"
    m._store(HANDLE, row)
    off = BridgeError(GUEST_OFF, code="environment_unverified")

    def seen(manager, worker, sampled, action="ident"):
        calls.append(action)
        if case == "outage":
            raise httpx.ConnectError("no route")
        if case != "router" and (action == "ident" or case == "cannot start"):
            raise off if action == "ident" else BridgeError("no memory", code="environment_unverified")
        return {"pid": 9, "birth": "2", "port": 2022}

    monkeypatch.setattr(compute_guest, "seen", seen)
    works = case in ("restarted", "router", "early")
    expected = nullcontext() if works else pytest.raises(httpx.ConnectError if case == "outage" else BridgeError)
    with expected as failure:
        compute_checkpoint.check_machine(m, HANDLE, row)
    assert calls == (["ident", "up"] if case in ("restarted", "cannot start", "early") else ["ident"])
    if not works and case != "outage":
        assert failure.value is off  # which bounds the attempts


@pytest.mark.parametrize("back", [100, 320, 620])
@pytest.mark.parametrize("kind", ["plain", "guest"])
def test_the_timer_copies_a_stopped_lease_beside_the_gateway(lease, monkeypatch, kind, back):  # noqa: F811
    """The real schedules of both processes on a simulated clock. The copy needs a minute, the gateway has 10 s."""
    m, start = lease.m, time.time()
    clock, copied, guest = [start], [], {"on": False}
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(maintenance, "ensure", Mock(return_value="running"))
    retirable(lease, **RESTARTED)
    row = m.record(HANDLE)
    row["compute"]["grant"] = start + 5 * 3600
    if kind == "guest":
        row["compute"].update(guest_options={}, uml_identity={"name": "guest"})
    m._store(HANDLE, row)
    m.service.status.side_effect = lambda *a, **k: (
        {"phase": "stopped", "status": "offline"}
        if clock[0] < start + back
        else {"phase": "running", "status": "connected"}
    )

    def seen(manager, worker, sampled, action="ident"):
        guest["on"] = guest["on"] or action == "up"
        if not guest["on"]:
            raise BridgeError(GUEST_OFF, code="environment_unverified")
        return {"pid": 9, "birth": "2", "port": 2022}

    def copy(manager, worker, row, **options):
        compute_checkpoint.check_machine(manager, worker, row)
        if current_deadline() is not None and current_deadline() - time.monotonic() < 60:
            raise AsbRpcError("The collection takes longer.", status_code=504)
        copied.append(clock[0] - start)
        return {"path": "final.zip", "files": 1, "verified_at": clock[0]}

    monkeypatch.setattr(compute_guest, "seen", seen)
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy)
    assert lifecycle.command(m, "down", HANDLE)[1] == 1
    visits = maintenance.Visits(lambda: m)
    gateway = env_access.ManagedRecovery(m, threading.Event())
    while not copied and m.record(HANDLE) and clock[0] < start + 1000:
        clock[0] += maintenance.PASS_S
        if (clock[0] - start) % env_access.RECHECK_S == 0:
            for task in gateway.tick():
                task.join(30)
        monkeypatch.setattr(maintenance, "_in_timer", True)
        visits.look()
        visits.threads[HANDLE].join(30)
        monkeypatch.setattr(maintenance, "_in_timer", False)
    assert copied and back <= copied[0] <= back + env_access.RECHECK_S + maintenance.PASS_S


def test_a_short_check_leaves_the_final_copy_to_the_timer(lease, monkeypatch):  # noqa: F811
    m = lease.m
    _, payload = retirable(lease)
    started = Mock(return_value="started")
    monkeypatch.setattr(maintenance, "ensure", started)
    lifecycle.request_retirement(m, HANDLE, False)
    with request_deadline(time.monotonic() + 10), pytest.raises(BridgeError, match="lease timer") as refused:
        m._check_lease(HANDLE, m.record(HANDLE))
    assert refused.value.code == "cleanup_pending" and not copies(m) and not discards(lease)
    assert "final_copy_failures" not in m.record(HANDLE)["compute"]
    started.assert_called_once_with(m.home, m.records())  # The copy does not depend on a timer that is still there.
    monkeypatch.setattr(maintenance, "_in_timer", True)
    with request_deadline(time.monotonic() + 10):
        assert m._check_lease(HANDLE, m.record(HANDLE))
    assert copies(m) == [payload] and m.record(HANDLE) is None


def test_failures_before_a_stop_do_not_count_after_it(lease):  # noqa: F811
    m = lease.m
    row = admitted_row(lease, checkpoint_required=True, final_copy_failures=2, final_copy_first_failure=1.0)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    assert lifecycle.command(m, "down", HANDLE)[1] == 1
    row = m.record(HANDLE)
    assert not {"final_copy_failures", "final_copy_first_failure"} & set(row["compute"])
    assert draft.abandon_final_copy(m, HANDLE, row, httpx.ConnectError("no route")) is None


@pytest.mark.parametrize("answer", ["guest off", "guest busy"])
@pytest.mark.parametrize("state", ["admitted", "certifying", "incomplete"])
def test_one_failed_copy_never_ends_a_guest_that_was_admitted(lease, monkeypatch, state, answer):  # noqa: F811
    m = lease.m
    admitted_row(
        lease,
        guest_options={},
        uml_identity={"name": "guest"},
        checkpoint_required=True,
        admission=state,
        admitted_at=time.time() - 3600,
    )
    off = BridgeError(GUEST_OFF, code="environment_unverified")
    failure = CloudEnvBusyError("The guest is busy.") if answer == "guest busy" else off
    monkeypatch.setattr(compute_guest, "seen", Mock(side_effect=failure))
    m._wait = Mock(return_value={"phase": "deleted"})
    out, code = lifecycle.command(m, "down", HANDLE)
    assert code == 1 and not discards(lease), out
    assert m.record(HANDLE)["compute"]["final_copy_failures"] == 1


@pytest.mark.parametrize("how", ["skip", "later"])
def test_a_stopped_machine_can_be_ended_without_a_copy(lease, how):  # noqa: F811
    m = lease.m
    row = admitted_row(lease, checkpoint_required=True)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    if how == "later":
        row["compute"]["service_stopped_since"] = row["compute"]["stopped_since"] = (
            time.time() - draft.STOPPED_PATIENCE_S
        )
        m._store(HANDLE, row)
    out, code = lifecycle.command(m, "down", HANDLE, skip_copy=how == "skip")
    assert code == 0 and out["state"] == "released" and discards(lease), out


def test_a_stopped_machine_is_not_checked_on_every_pass(lease, monkeypatch):  # noqa: F811
    admitted_row(lease, checkpoint_required=True)
    lease.m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    visits = maintenance.Visits(lambda: lease.m)
    checked = Mock(wraps=lease.m._check_lease)
    monkeypatch.setattr(lease.m, "_check_lease", checked)
    for _ in range(5):
        assert visits.look()
        visits.threads[HANDLE].join(30)
    assert checked.call_count == 1


def test_down_without_a_copy(lease):  # noqa: F811
    m = lease.m
    admitted_row(lease, checkpoint_required=True)
    m._wait = Mock(return_value={"phase": "deleted"})
    collection(lease, zip_bytes())
    m.service.read_file.return_value = b"damaged"
    out, code = lifecycle.command(m, "down", HANDLE)
    assert code == 1 and "--skip-copy" in out["detail"] and m.record(HANDLE)
    out, code = lifecycle.command(m, "down", HANDLE, skip_copy=True)
    assert code == 0 and out["state"] == "released" and "you asked for no copy" in out["detail"]
    assert cli._build_parser().parse_args(["compute", "down", HANDLE, "--skip-copy"]).skip_copy


# --- keep -------------------------------------------------------------------------------------------------------


@pytest.fixture
def running(lease, monkeypatch):  # noqa: F811
    now = [10_000.0]
    row = admitted_row(lease, clock=1_000)
    row["compute"].update(ttl_seconds=3600, grant=15_000)
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(maintenance, "spawn", lambda home: None)
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(runtime_env, "_sample_clock", lambda: now[0])
    runtime_env.note_clock_offset(0, "date_header")
    return SimpleNamespace(m=lease.m, now=now, row=row, lease=lease)


def test_the_timer_renews_a_kept_lease_even_beside_a_repair(running):
    m = running.m
    m.asb.unary.side_effect = [spec(running.row, int(running.row["compute"]["grant"])), {}, spec(running.row, 31_600)]
    assert not lifecycle.renew(m, HANDLE)  # nobody asked to keep it
    out, code = lifecycle.keep(m, HANDLE, duration="48h")
    assert code == 0 and out["reason"] == "lease_kept" and out["kept_until"] == lifecycle.utc(10_000 + 48 * 3600)
    assert out["lifetime"] == "kept until " + out["kept_until"] and "warning" not in out
    with work_lock_elsewhere(m.home):
        assert lifecycle.renew(m, HANDLE)
    methods = [c.args[0].split("/")[-1] for c in m.asb.unary.call_args_list]
    assert methods == ["ReadEnvironmentSpec", "ResumeManagedEnvironment", "ReadEnvironmentSpec"]
    assert m.record(HANDLE)["compute"]["grant"] == 31_600
    assert not lifecycle.renew(m, HANDLE)  # six hours are left
    out, code = lifecycle.keep(m, HANDLE, off=True)
    assert out["reason"] == "keep_off" and out["kept_until"] is None and out["lifetime"] == "expires in 6 h 0 min"
    running.now[0] = 31_000
    assert not lifecycle.renew(m, HANDLE) and m.asb.unary.call_count == 3


@pytest.mark.parametrize("wrong", [18_000, -9_000], ids=["ahead", "behind"])
def test_a_wrong_clock_does_not_keep_the_timer_from_renewing(running, wrong):
    m = running.m
    assert lifecycle.keep(m, HANDLE, duration="48h")[1] == 0
    m.asb.unary.side_effect = [spec(running.row, int(running.row["compute"]["grant"])), {}, spec(running.row, 31_600)]
    running.now[0] += wrong
    m.service.status.service_offset = m.asb.unary.service_offset = lambda: -wrong
    runtime_env.note_clock_offset(-wrong, "date_header")
    assert lifecycle.renew(m, HANDLE) and m.record(HANDLE)["compute"]["grant"] == 31_600


@pytest.mark.parametrize("guest", [False, True])
def test_the_timer_renews_at_the_same_moment_whatever_the_clock_of_the_pc_says(running, guest):
    row, grant = running.m.record(HANDLE), 40_000
    row["compute"].update(keep={"set_at": 1.0}, **({"guest_options": {}} if guest else {}))

    def decisions(wrong):
        runtime_env.note_clock_offset(-wrong, "test")
        found = []
        for left, ago in itertools.product((-1, 1, 30, 1799, 1801, 5399, 5401), (None, 5, 61, 599, 601)):
            now = grant - left + wrong
            tried = {"attempt_at": now - (ago or 0), "observed_grant": grant, "dispatched": True}
            row["compute"]["renewal"] = {} if ago is None else tried
            found.append(lifecycle.renewal_due(row, grant, now))
        return found

    right = decisions(0)
    assert set(right) == {True, False} and decisions(18_000) == decisions(-18_000) == right
    runtime_env.note_clock_offset(4, "test")
    assert draft.service_time(10_000) == 10_000  # A clock that is right to some seconds is taken as it is.


def test_a_service_that_does_not_extend_is_not_asked_every_visit(running):
    m = running.m
    m.asb.unary.side_effect = lambda method, *a, **k: spec(running.row, 15_000) if "Read" in method else {}
    lifecycle.keep(m, HANDLE)
    for _ in range(3):
        assert not lifecycle.renew(m, HANDLE)
        running.now[0] += 30
    assert sum("Resume" in c.args[0] for c in m.asb.unary.call_args_list) == 1
    running.now[0] = 13_500  # the end is near: a warning, and more attempts
    assert (
        "It is to be kept, but the timer has not renewed it"
        in lifecycle.projection(m.home, HANDLE, m.record(HANDLE))["warning"]
    )


def test_the_requested_lifetime_never_ends_a_granted_machine(running, monkeypatch):
    m = running.m
    row = m.record(HANDLE)
    row["compute"].update(checkpoint_required=True, checkpoint={"verified_at": 9_990}, proof={"wall": 9_990})
    m._store(HANDLE, row)
    m.asb.unary.side_effect = None
    m.asb.unary.return_value = spec(running.row, 15_000)
    m._stop = Mock(side_effect=AssertionError("ended a machine that the service still grants"))
    assert not lifecycle.maintain(m, HANDLE, m.record(HANDLE), now=10_000)
    out = lifecycle.projection(m.home, HANDLE, m.record(HANDLE))
    assert out["expires_at"] == lifecycle.utc(15_000) and out["lifetime"] == "expires in 1 h 23 min"


def test_the_timer_never_renews_a_start_that_did_not_pass_its_checks(running):
    """It would go on to the end of --ttl, and with --keep without an end, although nobody can use it."""
    m = running.m
    m.asb.unary.side_effect = lambda method, *a, **k: spec(running.row, 31_600) if "Read" in method else {}
    member = m.record(HANDLE)["compute"]
    assert lifecycle.keep(m, HANDLE)[1] == 0
    row = m.record(HANDLE)
    member = row["compute"]
    member.pop("admitted_at", None)
    member["admission"] = "incomplete"
    m._store(HANDLE, row)
    m.asb.unary.reset_mock()
    assert lifecycle.renew(m, HANDLE) is False and not m.asb.unary.called
    assert (
        admission.what_stays(m, HANDLE, None)
        .split(". It ends by itself ")[1]
        .startswith(f"at {lifecycle.utc(15_000)}, unless it passes its checks before. To end it now: ")
    )
    row = m.record(HANDLE)
    row["compute"]["admission"] = "admitted"
    m._store(HANDLE, row)
    assert lifecycle.renew(m, HANDLE)


def test_an_unkept_lease_warns_before_its_end(running):
    running.now[0] = 14_000
    warning = lifecycle.projection(running.m.home, HANDLE, running.m.record(HANDLE))["warning"]
    assert lifecycle.utc(15_000) in warning and "compute keep" in warning


def test_keep_arguments(running):
    parser = cli._build_parser()
    assert parser.parse_args(["compute", "up", "--keep", "48h"]).keep == "48h"
    assert parser.parse_args(["compute", "up", "--keep"]).keep is True
    assert parser.parse_args(["compute", "up"]).keep is None
    assert parser.parse_args(["compute", "keep", HANDLE, "--for", "2d"]).keep_for == "2d"
    with pytest.raises(SystemExit):
        parser.parse_args(["compute", "keep", HANDLE, "--for", "2d", "--off"])
    assert lifecycle.keep_request(until="1970-01-02T00:00Z")["until"] == 86_400
    for bad in ({"until": "1970-01-01T00:00Z"}, {"until": "tomorrow"}, {"duration": "soon"}):
        out, code = lifecycle.keep(running.m, HANDLE, **bad)
        assert code == 1 and out["state"] == "refused" and "keep" not in running.m.record(HANDLE)["compute"]


def test_up_keep_is_stored_with_the_allocation(tmp_path, monkeypatch):
    manager = SimpleNamespace(home=tmp_path, start=Mock(side_effect=CloudEnvBusyError("stop here", retry_after=7)))
    args = cli._build_parser().parse_args(["compute", "up", "--plain", "--keep", "48h"])
    out, code = admission.launch(manager, args)
    keep = manager.start.call_args.kwargs["compute_request"]["keep"]
    assert keep["until"] == pytest.approx(time.time() + 48 * 3600, abs=60)
    assert code == 1 and out["retry_after_s"] == 7 and parse(out["next_argv"]).compute_action == "list"


# --- what went wrong ------------------------------------------------------------------------------------------


def test_the_owner_check_repeats_an_outage_and_reports_the_real_cause(live, monkeypatch):  # noqa: F811
    monkeypatch.setattr(admission, "R1_WAIT_S", 0, raising=False)
    outage = httpx.ConnectError("no route")
    proof = Mock(side_effect=[outage, outage, None])
    monkeypatch.setattr(admission, "proof", proof)
    row = live.m.record(HANDLE)
    monkeypatch.setattr(admission.subprocess, "run", Mock(side_effect=RuntimeError("R1 passed")))
    with pytest.raises(RuntimeError, match="R1 passed"):
        admission.certification(live.m, HANDLE, row)
    proof.side_effect = outage
    with pytest.raises(httpx.ConnectError):
        admission.certification(live.m, HANDLE, row)
    proof.reset_mock()
    proof.side_effect = BridgeError("Draft owner, config or version changed.", code="environment_unverified")
    with pytest.raises(BridgeError, match="Draft owner, config or version changed"):
        admission.certification(live.m, HANDLE, row)
    proof.assert_called_once()


@pytest.fixture
def claim(lease, monkeypatch, tmp_path):  # noqa: F811
    root = tmp_path / "account"
    row = json.loads(json.dumps(lease.row))
    row.update(state="starting", create_intent=False)
    for key in ("draft_id", "environment_id"):
        row.pop(key)
    for key in ("request", "response", "reservation"):
        row["compute"].pop(key)
    row["compute"]["generation"] = OTHER
    row["compute"]["publication"]["name"] = "dot-bridge compute 4"
    config = row["environment_config_id"]
    slot = container_lock.ContainerLock.compute(root, config)
    row["account"] = root.name
    return SimpleNamespace(m=lease.m, slot=slot, go=lambda: lease.m._claim(None, OTHER, row, root, [config]))


def test_a_local_pause_is_not_called_an_account_limit(claim):
    claim.m._store(HANDLE, None)
    claim.slot.dir.mkdir(parents=True)
    claim.slot.note_refused(90)
    with pytest.raises(CloudEnvBusyError) as refused:
        claim.go()
    text = str(refused.value)
    assert "Configuration 'dot-bridge compute 4' waits" in text and "not a limit of the service" in text
    assert re.search(r"until \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ, because the service refused capacity at", text)
    assert 80 <= refused.value.retry_after <= 90 and claim.m.record(OTHER) is None


@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, "running, expires in"),
        ({"replaced": {"at": 1}}, "its machine was replaced by the platform"),
        ({"schema": 1}, "made by another build of dot_bridge"),
    ],
)
def test_a_taken_configuration_names_its_lease(claim, lease, change, expected):  # noqa: F811
    admitted_row(lease)
    data = json.loads(lease.m.path.read_text())
    data[HANDLE]["compute"].update(change)
    lease.m.path.write_text(json.dumps(data))
    with pytest.raises(BridgeError) as refused:
        claim.go()
    text = str(refused.value)
    assert refused.value.code == "compute_slot_held" and refused.value.details["holder"] == HANDLE
    assert HANDLE in text and expected in text and "not a limit of the service" in text


def test_up_ends_an_expired_lease_before_it_asks_for_the_slot(lease):  # noqa: F811
    admitted_row(lease, clock=time.time() - 9100, checkpoint_required=True)
    lease.m.service.status.return_value = {"phase": "deleted"}
    env_access.free_ended(lease.m, lease.row["environment_config_id"])
    assert lease.m.record(HANDLE) is None


def test_ls_shows_a_paused_reservation(live, monkeypatch, tmp_path):  # noqa: F811
    root = tmp_path / live.row["account"]
    monkeypatch.setattr(owned_compute, "compute_root", lambda *a: root)
    config = live.cfg["id"]
    slot = container_lock.ContainerLock.compute(root, config)
    slot.dir.mkdir(parents=True)
    slot.note_refused(60)
    live.m._store(HANDLE, None)
    listing = owned_compute.inventory(live.m.home, live.backend, live.m.asb, offline=True)
    row = next(r for r in listing["resources"] if r.get("source") == "local draft reservation")
    assert (
        row["state"] == "cooldown" and 0 < row["retry_after_s"] <= 60 and "not a limit of the service" in row["reason"]
    )


def portal_error(status):
    error = ValidationError(f"Portal session refused (HTTP {status}).")
    error.status_code = status
    return error


@pytest.mark.parametrize(
    "error,code,text,again",
    [
        (portal_error(429), "portal_busy", "HTTP 429", True),
        (portal_error(503), "machine_offline", "HTTP 503", True),
        (portal_error(403), "portal_refused", "HTTP 403", False),
        (httpx.ConnectError("x"), "service_unreachable", "ConnectError", True),
        (BridgeError("Cannot read environment leases.", code="invalid_registry"), "invalid_registry", "Cannot", True),
        (session.Replaced("Replaced.", code="environment_replaced"), "environment_replaced", "compute down", False),
    ],
)
def test_a_failed_login_says_why_and_whether_to_try_again(live, monkeypatch, capsys, error, code, text, again):  # noqa: F811
    monkeypatch.setattr(session, "PORTAL_RETRY_SECONDS", 0, raising=False)
    monkeypatch.setattr(cli, "resolve_profile", lambda **kwargs: SimpleNamespace(codex_home=live.m.home))
    for verb, name in (("proxy", "proxy"), ("known-host", "known_host")):
        monkeypatch.setattr(session, name, Mock(side_effect=error))
        assert cli.main(["--codex-home", str(live.m.home), "compute", verb, HANDLE + ".dbr"]) == (75 if again else 77)
        captured = capsys.readouterr()
        assert not captured.out and captured.err.count("\n") == 1
        assert captured.err.startswith(f"dot_bridge compute {verb}: {code}: ") and text in captured.err
        assert ("Try again." in captured.err) == again
        assert ("does not help" in captured.err) != again


def test_the_portal_handshake_is_repeated_until_it_succeeds(live, monkeypatch):  # noqa: F811
    monkeypatch.setattr(session.time, "sleep", lambda s: None)
    monkeypatch.setattr(session, "portal_token", lambda directory: "a" * 64)
    opened = Mock(side_effect=[portal_error(429), httpx.ConnectError("x"), "socket"])
    monkeypatch.setattr(session.compute_transport, "portal_socket", opened)
    monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
    pump = Mock()
    monkeypatch.setattr(session.compute_transport, "pump", pump)
    session.proxy(live.m, HANDLE)
    assert opened.call_count == 3 and pump.call_args.args[0] == "socket"
    opened.reset_mock()
    opened.side_effect = portal_error(403)
    with pytest.raises(ValidationError):
        session.proxy(live.m, HANDLE)
    assert opened.call_count == 2  # Once more after a new proof, and no more.


def test_compute_ssh_forwards_only_what_the_user_asks_for(live, monkeypatch):  # noqa: F811
    parser = cli._build_parser()
    args = parser.parse_args(
        ["compute", "ssh", HANDLE, "-L", "8080:127.0.0.1:80", "-R", "9000:localhost:9000", "-N", "--"]
    )
    run = session.ssh
    admission.connect(live.m, args)
    forwards = run.call_args.kwargs["forwards"]
    assert forwards == ["-L", "8080:127.0.0.1:80", "-R", "9000:localhost:9000", "-N"]
    assert run.call_args.kwargs["tty"] is False
    row = live.m.record(HANDLE)
    argv, _ = session.ssh_invocation(live.m, HANDLE, row, "portal", [], forwards=forwards)
    assert "ClearAllForwardings=yes" not in argv and "ExitOnForwardFailure=yes" in argv
    assert argv[argv.index("-L") + 1] == "8080:127.0.0.1:80" and argv[-1].startswith("agent@")
    plain, _ = session.ssh_invocation(live.m, HANDLE, row, "portal", [])
    assert "ClearAllForwardings=yes" in plain
    assert "ClearAllForwardings" not in session.ssh_config(live.m.home)
    with pytest.raises(BridgeError):
        session.forwarding(SimpleNamespace(local_forward=["-oProxyCommand=x"]))


def test_replacement_does_not_inherit_unlimited_renewal(lease, monkeypatch):  # noqa: F811
    now = time.time()
    m = replaced_lease(lease, keep={"until": None, "set_at": now - 600})
    row = m.record(HANDLE)
    grant = row["compute"]["grant"] = now + 1000
    m._store(HANDLE, row)
    renew = Mock(return_value=grant)
    monkeypatch.setattr(lifecycle, "resume_grant", renew)
    lifecycle.renew(m, HANDLE, now)
    renew.assert_not_called()
    assert not lifecycle.renewal_due(row, grant, now)
    assert lifecycle.projection(m.home, HANDLE, row)["kept_until"] is None


def test_temporarily_stopped_replacement_preserves_unread_outputs(lease):  # noqa: F811
    m = replaced_lease(lease)
    m.service.execute.side_effect = lambda *a, **k: {"exit_code": 1, "stdout": "", "stderr": ""}
    assert lifecycle.command(m, "down", HANDLE)[1]
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    row = m.record(HANDLE)
    row["compute"]["stopped_since"] = time.time() - 1800
    m._store(HANDLE, row)
    out, code = lifecycle.command(m, "reap", HANDLE)
    assert code and m.record(HANDLE) and not discards(lease), out
    assert "--skip-copy" in out["detail"]


@pytest.mark.parametrize("host", ["-missing", "two words", "two\nlines", "build.dbr"])
def test_failed_ssh_never_suggests_retiring_a_reusable_or_invalid_name(tmp_path, host):
    err = session.Replaced("Lease was replaced.", code="environment_replaced")
    line = session.failure_line("proxy", err, tmp_path, host)
    assert "compute down" not in line and len(line.splitlines()) == 1
    if host == "build.dbr":
        assert "compute status build" in line


def test_slow_pc_still_retries_within_a_minute(cut_off):
    cut_off.wake(6000, httpx.ConnectError("no route"))
    cut_off.m.service.status.service_offset = cut_off.m.asb.unary.service_offset = lambda: 1200
    runtime_env.note_clock_offset(1200, "date_header")
    cut_off.visits.failures[HANDLE] = 6
    cut_off.visit()
    assert abs(cut_off.visits.due[HANDLE] - time.time() - 60) < 2


def test_timer_bounds_and_rotates_thirty_due_leases():
    visits = maintenance.Visits(None)
    rows = {str(i): {"compute": {}} for i in range(30)}
    visits.leases = lambda: rows
    release = threading.Event()
    visits.visit = lambda *_: release.wait(5)
    try:
        visits.look()
        assert sum(t.is_alive() for t in visits.threads.values()) == 4
        release.set()
        for _ in range(8):
            for thread in visits.threads.values():
                thread.join()
            visits.look()
        assert set(visits.threads) == set(rows)
    finally:
        release.set()


@pytest.mark.parametrize("outage", [False, True], ids=["healthy", "outage"])
def test_renewals_continue_during_two_hours_of_blocked_repairs(tmp_path, monkeypatch, outage):
    start = 1_000_000
    clock = [start]
    # All 30 enter the three-hour renewal window after four checks are already stuck.
    original = start + lifecycle.KEEP_LEAD_S + lifecycle.KEEP_QUEUE_S + maintenance.PASS_S
    rows = {
        str(i): dict(
            state="running",
            create_at=start,
            compute=dict(
                schema=draft.SCHEMA, admission="admitted", ttl_seconds=86400, keep={"set_at": start}, grant=original
            ),
        )
        for i in range(30)
    }
    release, four = threading.Event(), threading.Event()
    gap = maintenance.CALM_GAP_S  # They all are due in the same second, hours before their end, and go one by one.
    checked, attempts = [], {worker: [] for worker in rows}

    def check(worker, row, **kwargs):
        checked.append(worker)
        if len(checked) == 4:
            four.set()
        release.wait(20)

    # Stand in for the ownership proof and service. The timer still dispatches Resume, rereads
    # the service grant and commits the observed deadline through the normal renewal path.
    grants = dict.fromkeys(rows, original)

    def unary(method, request, **kwargs):
        assert method.endswith("/ResumeManagedEnvironment")
        worker = request["environment_id"]
        attempts[worker].append(clock[0])

        if outage and clock[0] < start + 3600:
            raise httpx.ConnectError("service unavailable")
        grants[worker] = clock[0] + 6 * 3600
        return {}

    for worker, row in rows.items():
        row["environment_id"] = worker
    manager = SimpleNamespace(
        home=tmp_path,
        records=lambda **kw: rows,
        record=rows.get,
        _store=rows.__setitem__,
        _stop_request=lambda worker: tmp_path / (worker + ".stop"),
        _lease_lock=lambda worker, kind: FileLock(tmp_path / f"{worker}.{kind}.lock"),
        _check_lease=check,
        asb=SimpleNamespace(unary=unary),
    )
    visits = maintenance.Visits(lambda: manager)
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(runtime_env, "_sample_clock", lambda: clock[0])
    runtime_env.note_clock_offset(0, "date_header")
    monkeypatch.setattr(maintenance, "note", lambda *a, **kw: None)
    monkeypatch.setattr(lifecycle, "proof", lambda *a, **kw: None)
    monkeypatch.setattr(lifecycle, "local", lambda *a: None)
    monkeypatch.setattr(admission, "local", lambda *a: None)
    monkeypatch.setattr(admission, "authority_check", lambda *a: nullcontext())
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda manager, row: grants[row["environment_id"]])

    def settle_renewals():
        for thread in visits.renewals.values():
            thread.join(5)
            assert not thread.is_alive()

    try:
        visits.look()
        assert four.wait(5) and not any(attempts.values())
        begun = clock[0]
        while not all(attempts.values()) and clock[0] < begun + 31 * gap:
            clock[0] += maintenance.PASS_S
            visits.look()
            settle_renewals()
        assert (
            sorted(times[0] for times in attempts.values()) == [begun + maintenance.PASS_S + n * gap for n in range(30)]
            or outage
            and all(attempts.values())
        )
        if outage:
            assert all(row["compute"]["grant"] == original for row in rows.values())
            # A failed renewal waits before retrying, including on leases still waiting for a check.
            assert all(b - a >= 10 for times in attempts.values() for a, b in itertools.pairwise(times))
            # Look on every timer tick for the full outage. No lease loses its turn or hammers the service.
            while clock[0] < start + 3600:
                clock[0] += maintenance.PASS_S
                visits.look()
                settle_renewals()
            assert all(3 < len(times) < 30 for times in attempts.values())
            while (
                any(grant == original for grant in grants.values())
                and clock[0] < start + 3600 + maintenance.BACKOFF_S + 30 * gap
            ):
                clock[0] += maintenance.PASS_S
                visits.look()
                settle_renewals()
        assert all(row["compute"]["grant"] == grants[w] > original for w, row in rows.items())
        clock[0] = start + 2 * 3600
        visits.look()
        assert len(checked) == 4
    finally:
        release.set()
        for thread in visits.threads.values():
            thread.join(5)
    for _ in range(7):
        visits.look()
        for thread in visits.threads.values():
            thread.join(5)
    assert set(checked) == set(rows)


@pytest.mark.parametrize("journal_fault", ["locked", "broken", "slow", "full"], indirect=True)
def test_timer_renews_with_a_faulty_journal(cut_off, journal_fault):
    row = cut_off.wake(4500, None)
    cut_off.m.asb.unary.side_effect = [spec(row, int(row["compute"]["grant"])), {}, spec(row, 31_600)]
    with journal_fault(cut_off.m.home):
        start = time.monotonic()
        cut_off.visit()
        assert time.monotonic() - start < 1
        assert cut_off.seen == [31_600]
        assert cut_off.visits.renewals[HANDLE].failed is None


def test_timer_reports_failure_before_a_new_resume(cut_off):
    from dot_bridge.events import read

    row = cut_off.wake(4500, httpx.ConnectError("offline"))
    row["compute"]["renewal"] = {"observed_grant": row["compute"]["grant"], "dispatched": True}
    cut_off.m._store(HANDLE, row)
    for _ in range(2):
        cut_off.visit()
        cut_off.now[0] += 60
    assert cut_off.m.record(HANDLE)["compute"]["timer"]["failed"]["step"] == "renewal"
    assert [r["kind"] for r in read(cut_off.m.home, None)].count("lease.renewal_failed") == 1


def test_a_note_for_the_feed_is_no_change_of_the_lease():
    from dot_bridge.compute_record import LeaseRow, reconcile

    row = LeaseRow(dict(state="running", compute=dict(event_state={"lost_pending": True}, first_look_missed_at=1)))
    stored = dict(state="running", compute=dict(event_state={"lost": True}, first_look_missed_at=2))
    row["compute"].update(event_state={}, first_look_missed_at=3, admission="admitted")
    assert reconcile(row, stored)
    assert row["compute"] == dict(event_state={"lost": True}, first_look_missed_at=3, admission="admitted")
    assert {"event_state", "first_look_missed_at"} <= set(admission.PARALLEL)


def test_damaged_event_state_cannot_change_renewal(cut_off):
    from dot_bridge.events import read

    row = cut_off.wake(4500, None)
    saved = cut_off.m._read_lease_map()
    saved[HANDLE]["compute"]["event_state"] = 1
    cut_off.m._save(saved)
    cut_off.m.asb.unary.side_effect = [spec(row, int(row["compute"]["grant"])), {}, spec(row, 31_600)]
    cut_off.visit()
    assert cut_off.visits.renewals[HANDLE].failed is None
    assert cut_off.seen == [31_600]
    assert read(cut_off.m.home, None)[-1]["kind"] == "lease.renewed"


def test_timer_retries_when_network_returns_on_last_tick(cut_off):
    row = cut_off.wake(8, httpx.ConnectError("no route"))
    cut_off.visit()
    cut_off.now[0] += maintenance.PASS_S
    cut_off.m.asb.unary.side_effect = lambda method, *a, **kw: spec(row, 31600) if "Read" in method else {}
    cut_off.visit()
    assert cut_off.m.record(HANDLE)["compute"]["grant"] == 31600


@pytest.mark.parametrize("damaged", ["old", {"next_due": None}, {"next_due": "later"}])
def test_invalid_timer_schedule_cannot_stop_other_leases(tmp_path, damaged):
    rows = {"first": {"state": "running", "compute": {"timer": damaged}}, "next": {"state": "running", "compute": {}}}
    visits = maintenance.Visits(lambda: SimpleNamespace(home=tmp_path))
    visits.leases = lambda: rows
    checked = []
    visits.visit = lambda worker, *args: checked.append(worker)
    assert visits.look()
    for thread in visits.threads.values():
        thread.join()
    assert set(checked) == set(rows)


def test_malformed_renewal_does_not_stop_other_leases(tmp_path, monkeypatch):
    rows = {
        "first": {
            "state": "running",
            "create_at": 0,
            "compute": {"ttl_seconds": 86400, "grant": 3000, "admission": "admitted", "renewal": "old"},
        },
        "next": {"state": "running", "compute": {}},
    }
    runtime_env.note_clock_offset(0, "date_header")
    manager = SimpleNamespace(home=tmp_path, record=rows.get)
    visits = maintenance.Visits(lambda: manager)
    visits.leases = lambda: rows
    monkeypatch.setattr(maintenance, "note", lambda *a, **kw: None)
    checked = []
    visits.visit = lambda worker, *args: checked.append(worker)
    assert visits.look()
    for thread in [*visits.threads.values(), *visits.renewals.values()]:
        thread.join()
    assert set(checked) == set(rows)
    assert visits.renewals["first"].failed["reason"] == "AttributeError"


def test_guest_visit_does_not_repeat_a_renewal_already_in_flight(running, monkeypatch):
    manager, now = running.m, running.now
    row = manager.record(HANDLE)
    grant = now[0] + 21600
    row["compute"].update(guest_options={}, grant=grant, ttl_seconds=86400)
    manager._store(HANDLE, row)
    visit_started, allow_visit, proof_started, allow_renewal = (threading.Event() for _ in range(4))
    dispatches = []

    def check(worker, snapshot, **options):
        visit_started.set()
        assert allow_visit.wait(5)
        lifecycle.guest_deadline(manager, worker, manager.record(worker), grant, time.time)

    proof = lifecycle.proof

    def check_proof(*args, **kwargs):
        if isinstance(threading.current_thread(), maintenance.Renewal):
            proof_started.set()
            assert allow_renewal.wait(5)
        return proof(*args, **kwargs)

    def answer(method, *args, **kwargs):
        if "Resume" in method:
            dispatches.append(now[0])
            return {}
        return spec(row, int(now[0] + 21600 if dispatches else grant))

    manager.asb.unary.side_effect = answer
    monkeypatch.setattr(manager, "_check_lease", check)
    monkeypatch.setattr(lifecycle, "proof", check_proof)
    monkeypatch.setattr(maintenance, "_in_timer", True)
    visits = maintenance.Visits(lambda: manager)
    try:
        visits.look()
        assert visit_started.wait(5) and not visits.renewals
        now[0] = grant - 300
        visits.look()
        assert proof_started.wait(5)
        allow_visit.set()
        visits.threads[HANDLE].join(5)
        assert not visits.threads[HANDLE].is_alive()
    finally:
        allow_visit.set()
        allow_renewal.set()
        for thread in [*visits.threads.values(), *visits.renewals.values()]:
            thread.join(5)
    assert dispatches == [now[0]]
    assert manager.record(HANDLE)["compute"]["grant"] == now[0] + 21600


@pytest.mark.parametrize("quiet", [None, "damaged"])
def test_damaged_quiet_time_does_not_stop_neighbor_visits(tmp_path, quiet):
    rows = {
        "first": {"state": "running", "compute": {"quiet_until": quiet}},
        "next": {"state": "running", "compute": {}},
    }
    visits = maintenance.Visits(lambda: SimpleNamespace(home=tmp_path))
    visits.leases = lambda: rows
    checked = []
    visits.visit = lambda worker, *args: checked.append(worker)
    assert visits.look()
    for thread in visits.threads.values():
        thread.join()
    assert "next" in checked


@pytest.mark.parametrize("marker", [True, False], ids=["stored-stop", "closing"])
def test_quiet_visit_completes_an_interrupted_retirement(running, monkeypatch, marker):
    m = running.m
    row = m.record(HANDLE)
    row["compute"].update(quiet_until=running.now[0] + 7200, keep={"set_at": running.now[0]})
    m._store(HANDLE, row)
    if marker:
        assert m._ask_stop(HANDLE, None)
    else:
        lifecycle.request_retirement(m, HANDLE, False)
    ended = []
    monkeypatch.setattr(m, "_stop", lambda worker, current: ended.append(current["state"]))
    visits = maintenance.Visits(lambda: m)
    assert visits.look()
    for thread in [*visits.threads.values(), *visits.renewals.values()]:
        thread.join(5)
    assert ended == ["cleanup_pending"]
    assert not any("Resume" in call.args[0] for call in m.asb.unary.call_args_list)


@pytest.mark.parametrize("quiet", [None, "damaged"])
def test_kept_lease_renews_with_a_damaged_quiet_deadline(running, quiet):
    m = running.m
    row = m.record(HANDLE)
    row["compute"].update(quiet_until=quiet, keep={"set_at": running.now[0]}, grant=running.now[0] + 90)
    m._store(HANDLE, row)
    m.asb.unary.side_effect = [spec(row, int(row["compute"]["grant"])), {}, spec(row, 31_600)]
    assert lifecycle.renew(m, HANDLE, ahead=maintenance.VISIT_WORK_S)
    assert m.record(HANDLE)["compute"]["grant"] == 31_600
