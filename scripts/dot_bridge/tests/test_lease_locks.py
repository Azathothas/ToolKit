"""One lease, several writers: logins, status and extend beside a repair, and what a waiting command says."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_compute_routes import args_for, with_pin

from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft as draft
from dot_bridge import compute_host, env_access, fileio
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

SRC = str(Path(admission.__file__).parents[1])
HOLD = """
import os, sys
from pathlib import Path
from dot_bridge.env_access import Environments
lock = Environments(Path(sys.argv[1]), None, None)._operation(sys.argv[2])
lock.timeout = 10
if len(sys.argv) > 3: lock.action = sys.argv[3]
with lock:
    print(os.getpid(), flush=True)
    sys.stdin.read()
"""


@contextmanager
def work_lock_elsewhere(home, *action):
    """Another process works on the lease: a repair, a checkpoint or a visit of the timer."""
    argv = [sys.executable, "-c", f"import sys; sys.path.insert(0, {SRC!r})\n" + HOLD, str(home), HANDLE, *action]
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        # The Python of a virtual environment on Windows starts the interpreter as a child.
        pid = int(proc.stdout.readline())
        yield pid
    finally:
        proc.stdin.close()
        proc.wait(20)
        proc.stdout.close()


def soon(fn, seconds=10):
    """The call answers although the work lock is taken."""
    pool = ThreadPoolExecutor(1)
    try:
        return pool.submit(fn).result(timeout=seconds)
    finally:
        pool.shutdown(wait=False)


@pytest.fixture
def live(lease, monkeypatch):  # noqa: F811
    row, host = with_pin(lease)
    seen = {"boot_id": "boot-1", "host_fingerprint": session.compute_keys.fingerprint(host)}
    row["compute"]["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    grant = row["compute"]["grant"]
    monkeypatch.delenv(session.TICKET_ENV, raising=False)
    monkeypatch.setattr(admission, "live_proof", lambda *a: (seen, grant))
    monkeypatch.setattr(session, "identity", lambda *a: seen)
    monkeypatch.setattr(session, "ssh", Mock(return_value=subprocess.CompletedProcess([], 0, b"", b"")))
    monkeypatch.setattr(maintenance, "spawn", lambda home: None)
    lease.m.asb.unary.return_value = spec(row, int(grant))
    return lease


def test_logins_status_and_extend_never_wait_for_the_work_lock(live):
    m = live.m
    with work_lock_elsewhere(m.home):
        assert soon(lambda: admission.connect(m, args_for())) == (None, 0)
        assert soon(lambda: admission.authorize(m, HANDLE, purpose="proxy"))[0] == HANDLE
        assert soon(lambda: session.known_host(m, HANDLE + ".dbr")).startswith(HANDLE)
        out, code = soon(lambda: lifecycle.command(m, "status", HANDLE))
        assert code == 0 and out["expires_at"], out
        out, code = soon(lambda: lifecycle.compute_extend(m, HANDLE, "2h"))
        assert code == 0 and out["reason"] == "lease_extended", out


def test_a_refusal_names_the_holder_and_since_when(live, monkeypatch):
    real = draft.operation
    monkeypatch.setattr(lifecycle, "operation", lambda m, w, wait=30, action="x": real(m, w, 0.2, action))
    with work_lock_elsewhere(live.m.home, "admission") as pid:
        out, code = lifecycle.command(live.m, "down", HANDLE)
        assert code == 1 and out["reason"] == "lease_busy" and out["cleanup_wait"]
        assert f"admission (process {pid}) since 20" in out["detail"]
        assert lifecycle.command(live.m, "status", HANDLE)[0]["work"]["pid"] == pid
    assert live.m.work_holder(HANDLE) is None


@pytest.mark.parametrize("named", [True, False])
def test_a_refusal_says_that_the_holder_runs_another_build(live, monkeypatch, named):
    """The lock is held by a real process of this installation. After an update a new command has another build."""
    from dot_bridge import distribution

    real = draft.operation
    monkeypatch.setattr(lifecycle, "operation", lambda m, w, wait=30, action="x": real(m, w, 0.2, action))
    with work_lock_elsewhere(live.m.home, "admission") as pid:
        path = live.m.path.with_name(HANDLE + ".work")
        note = json.loads(path.read_text())
        assert note["build"] == distribution.running_build() == live.m.work_holder(HANDLE)["build"]
        assert "timer" not in note
        if named:
            monkeypatch.setattr(distribution, "running_build", lambda: "after-update")
        else:  # A build from before this rule.
            path.write_text(json.dumps({k: v for k, v in note.items() if k != "build"}))
        detail = lifecycle.command(live.m, "down", HANDLE)[0]["detail"]
        assert f"admission (process {pid}, another build of dot_bridge) since 20" in detail


def test_the_repair_of_programs_names_itself_and_whoever_it_waits_for(live, monkeypatch):
    m, seen = live.m, []
    real = draft.operation
    monkeypatch.setattr(compute_host, "operation", lambda m, w, wait=30, action="x": real(m, w, 0.2, action))
    monkeypatch.setattr(compute_host, "proof", lambda *a, **k: seen.append(m.work_holder(HANDLE)))
    monkeypatch.setattr(compute_host, "inspect", lambda *a: {"manifest": "ok", "differences": [], "contents": {}})
    monkeypatch.setattr(compute_host, "installer", lambda *a: {})
    out, code = compute_host.repair(m, HANDLE)
    assert code == 0 and seen[0]["action"] == "program repair", (out, seen)
    with work_lock_elsewhere(m.home, "admission") as pid:
        out, code = compute_host.repair(m, HANDLE)
    assert code == 1 and out["reason"] == "lease_busy" and f"admission (process {pid}) since 20" in out["detail"], out


def test_a_note_of_a_dead_process_names_nobody(live):
    with work_lock_elsewhere(live.m.home, "admission") as pid:
        os.kill(pid, signal.SIGTERM)
        until = time.monotonic() + 20
        while live.m.work_holder(HANDLE) and time.monotonic() < until:
            time.sleep(0.1)
        assert live.m.path.with_name(HANDLE + ".work").exists()
        assert live.m.work_holder(HANDLE) is None


def test_the_long_job_keeps_what_logins_and_extend_stored(live):
    m = live.m
    job = m.record(HANDLE)  # a certification reads the record and works on it for minutes
    login = m.record(HANDLE)
    admission.stamp(login["compute"], HANDLE, {"boot_id": "boot-1"})
    token = admission.issue(login["compute"], "session")
    m._store(HANDLE, login)
    extended = m.record(HANDLE)
    extended["compute"].update(ttl_seconds=90_000, grant=extended["compute"]["grant"] + 500)
    m._store(HANDLE, extended)
    job["compute"]["checks"] = {"R1": {"ok": True, "by": "job"}}
    m._store(HANDLE, job)
    saved = m.record(HANDLE)["compute"]
    assert saved["checks"] == {"R1": {"ok": True, "by": "job"}}
    assert admission.valid_ticket(saved, token) and saved["proof"] == login["compute"]["proof"]
    assert saved["ttl_seconds"] == 90_000 and saved["grant"] == extended["compute"]["grant"]


def test_a_refusal_beats_a_proof_of_the_older_revision(live):
    m = live.m
    job, refusing = m.record(HANDLE), m.record(HANDLE)
    admission.record_failure(m, HANDLE, refusing, BridgeError("owner refused"))
    admission.stamp(job["compute"], HANDLE, {"boot_id": "boot-1"})
    admission.issue(job["compute"], "session")
    m._store(HANDLE, job)
    saved = m.record(HANDLE)["compute"]
    assert saved["admission_revision"] == 1 and "proof" not in saved and "tickets" not in saved


def test_a_job_on_another_machine_generation_is_stopped(live):
    m = live.m
    job, other = m.record(HANDLE), m.record(HANDLE)
    other["state"] = "cleanup_pending"
    m._store(HANDLE, other)
    job["compute"]["checks"] = {}
    with pytest.raises(draft.LeaseRowChanged):
        m._store(HANDLE, job)
    with pytest.raises(draft.LeaseRowChanged):
        draft.check_row(m, HANDLE, job)
    assert m.record(HANDLE)["state"] == "cleanup_pending"


WRITER = """
import sys
from pathlib import Path
from dot_bridge import compute_admission as admission
from dot_bridge.compute_draft import state
from dot_bridge.env_access import Environments
m = Environments(Path(sys.argv[1]), None, None)
for _ in range(int(sys.argv[3])):
    with state(m, sys.argv[2]):
        row = m.record(sys.argv[2])
        print(admission.issue(row["compute"], "session"), flush=True)
        m._store(sys.argv[2], row)
"""


def test_processes_and_a_long_job_lose_no_ticket(live):
    m, count = live.m, 8
    argv = [sys.executable, "-c", f"import sys; sys.path.insert(0, {SRC!r})\n" + WRITER, str(m.home), HANDLE]
    writers = [subprocess.Popen([*argv, str(count)], stdout=subprocess.PIPE, text=True) for _ in range(3)]
    job = m.record(HANDLE)
    rounds = 0
    while any(w.poll() is None for w in writers) or rounds < 3:
        rounds += 1
        job["compute"]["checkpoint"] = {"round": rounds}
        m._store(HANDLE, job)
        time.sleep(0.02)
    tokens = [line for w in writers for line in w.communicate()[0].split()]
    saved = m.record(HANDLE)["compute"]
    assert all(w.returncode == 0 for w in writers) and len(tokens) == 3 * count
    assert all(admission.ticket_entry(saved, t) for t in tokens) and saved["checkpoint"] == {"round": rounds}


def test_resume_joins_the_running_repair_and_shows_its_progress(live, monkeypatch):
    m = live.m
    row = m.record(HANDLE)
    row["compute"].update(admission="incomplete", guest_repair_pending=True)
    m._store(HANDLE, row)
    monkeypatch.setattr(admission, "admit", Mock(side_effect=AssertionError("a second repair started")))
    holding, seen = threading.Event(), threading.Event()

    def timer():
        with draft.operation(m, HANDLE, 5, lifecycle.CHECK_WORK):
            draft.step("the guest restarted; admitting it again", repairing=True)
            holding.set()
            assert seen.wait(20)
            repaired = m.record(HANDLE)
            repaired["compute"].pop("guest_repair_pending")
            repaired["compute"]["admission"] = "admitted"
            m._store(HANDLE, repaired)

    lines = []

    def progress(text):
        lines.append(text)
        seen.set()

    worker = threading.Thread(target=timer)
    worker.start()
    assert holding.wait(10)
    args = SimpleNamespace(resume=HANDLE, config_name=None, progress=progress)
    out, code = admission.launch(m, args)
    worker.join(10)
    assert code == 0 and out["state"] == "ready", out
    assert "joined: lease check by the timer (process " in lines[0] and "admitting it again" in lines[0]


def test_resume_of_an_admitted_lease_returns_at_once(live, monkeypatch):
    monkeypatch.setattr(admission, "admit", Mock(side_effect=AssertionError("certified again")))
    with work_lock_elsewhere(live.m.home):
        out, code = soon(lambda: admission.launch(live.m, SimpleNamespace(resume=HANDLE, config_name=None)))
    assert code == 0 and out["state"] == "ready" and out["ssh_argv"]


def test_a_login_that_fails_beside_a_certification_does_not_end_it(live, monkeypatch):
    m = live.m
    row = m.record(HANDLE)
    certify = admission.issue(row["compute"], "certify")
    other = admission.issue(row["compute"], "session")
    m._store(HANDLE, row)
    listener = BridgeError("Lease SSH listener isolation is unverified.", code="environment_unverified")
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=listener))
    with pytest.raises(BridgeError):
        admission.authorize(m, HANDLE, purpose="proxy")
    saved = m.record(HANDLE)["compute"]
    assert "proof" not in saved and not admission.valid_ticket(saved, other)
    assert admission.valid_ticket(saved, certify)["kind"] == "certify"


def test_status_beside_a_repair_says_so(live, monkeypatch):
    m = live.m
    failure = BridgeError("Guest router restarted.", code="environment_unverified")
    monkeypatch.setattr(session, "identity", Mock(side_effect=failure))
    with draft.operation(m, HANDLE, 5, lifecycle.CHECK_WORK):
        draft.step("the guest restarted; admitting it again", repairing=True)
        out, code = lifecycle.command(m, "status", HANDLE)
    assert code == 1 and out["reason"] == "lease_repairing" and out["error_class"] == "transient"
    assert "since 20" in out["detail"] and "Guest router restarted." in out["detail"]
    assert out["next_argv"][-2:] == ["--resume", HANDLE] and out["expires_at"]


def test_the_lease_map_is_read_again_after_a_sharing_violation(live, monkeypatch):
    monkeypatch.setattr(env_access, "REGISTRY_READ_WAIT_S", 0, raising=False)
    real, failures = fileio.open_shared, [PermissionError(13, "sharing violation"), PermissionError(13, "again")]

    def open_shared(path):
        if path == live.m.path and failures:
            raise failures.pop()
        return real(path)

    monkeypatch.setattr(fileio, "open_shared", open_shared)
    assert live.m.record(HANDLE)["compute"]["generation"] == HANDLE and not failures


def test_leases_of_another_build_are_refused_and_kept(live, monkeypatch):
    m = live.m
    data = json.loads(m.path.read_text())
    data[HANDLE]["compute"]["schema"] = 1
    m.path.write_text(json.dumps(data))
    before = m.path.read_bytes()
    for action in ("status", "down", "reap", "checkpoint"):
        out, code = lifecycle.command(m, action, HANDLE)
        assert code == 1 and out["state"] == "refused" and out["reason"] == "lease_from_other_build", out
        assert out["error_class"] == "definitive_refusal"
        assert "Another build of dot_bridge created this lease" in out["detail"]
    assert lifecycle.compute_extend(m, HANDLE, "1h")[0]["reason"] == "lease_from_other_build"
    assert lifecycle.keep(m, HANDLE)[0]["reason"] == "lease_from_other_build"
    assert maintenance.Visits(lambda: m).leases() == {}
    with pytest.raises(BridgeError):
        m._check_lease(HANDLE, m.record(HANDLE))
    assert m.path.read_bytes() == before
    live.slot.release.assert_not_called()


def test_down_interrupts_a_running_repair(live, monkeypatch):
    m = live.m
    m._wait = Mock(return_value={"phase": "deleted"})
    working, stopped = threading.Event(), []

    def repair():
        with draft.operation(m, HANDLE, 5, lifecycle.CHECK_WORK):
            row = m.record(HANDLE)
            working.set()
            try:
                for n in range(2000):
                    row["compute"]["checks"] = {"round": n}
                    m._store(HANDLE, row)
                    time.sleep(0.01)
            except draft.LeaseRowChanged as exc:
                stopped.append(exc)

    worker = threading.Thread(target=repair)
    worker.start()
    assert working.wait(10)
    out, code = soon(lambda: lifecycle.command(m, "down", HANDLE))
    worker.join(30)
    assert code == 0 and out["state"] == "released" and stopped, out


def test_the_timer_never_writes_into_a_lease_that_is_being_created(live):
    m = live.m
    creator = json.loads(json.dumps(m.record(HANDLE)))
    creator["state"] = "starting"
    m._store(HANDLE, creator)
    maintenance.note(m, HANDLE, skipped={"at": time.time(), "reason": "lease_busy"})
    draft.check_dispatch(m, HANDLE, creator)


def test_late_renewal_note_preserves_completed_visit(live):
    m = live.m
    visit = m.record(HANDLE)
    note = m.record(HANDLE)
    tick = time.time()
    visit["compute"]["timer"] = dict(last_tick=tick, next_due=tick + 30)
    note["compute"]["timer"] = {
        **(note["compute"].get("timer") or {}),
        "noted_at": tick + 1,
        "failed": dict(at=tick + 1, step="renewal"),
    }
    m._store(HANDLE, note)
    m._store(HANDLE, visit)
    timer = m.record(HANDLE)["compute"]["timer"]
    assert timer["last_tick"] == tick and timer["next_due"] == tick + 30
    assert timer["failed"]["step"] == "renewal"


@pytest.mark.parametrize("race", ["generation", "admission", "save", "retirement"])
def test_changed_lease_write_points_to_current_status(live, race):
    manager = live.m
    row = manager.record(HANDLE)
    options = {}
    if race == "generation":
        current = manager.record(HANDLE)
        current["state"] = "cleanup_pending"
        manager._store(HANDLE, current)
        row["compute"]["checks"] = {}
    elif race == "admission":
        row = dict(row)
        row["compute"]["admission_revision"] = -1
    elif race == "save":
        row["compute"]["saved_source"] = {"token": "stale"}
    else:
        options["cancel_saved_retirement"] = {"token": "stale"}

    with pytest.raises(BridgeError, match=f"compute status {HANDLE}") as error:
        manager._store(HANDLE, row, **options)
    assert error.value.code == "environment_unverified"


def test_foreign_lease_inventory_offers_no_local_retirement(live):
    from dot_bridge.owned_compute import inventory

    m = live.m
    data = json.loads(m.path.read_text())
    data[HANDLE]["compute"]["schema"] = 1
    m.path.write_text(json.dumps(data))
    rows = inventory(m.home, m.backend, m.asb, offline=True)["resources"]
    entries = [r for r in rows if r["name"] == HANDLE]
    assert entries and all(r["action_argv"] is None for r in entries)
    assert all(r["compute"]["next_argv"] is None for r in entries if "compute" in r)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
@pytest.mark.parametrize("kind", ["registry", "work", "state"])
@pytest.mark.parametrize("legacy", [False, True], ids=["new", "existing"])
def test_lease_lock_files_are_private(tmp_path, kind, legacy):
    manager = env_access.Environments(tmp_path, None, None)
    if kind == "registry":
        lock, path = manager.lock, Path(manager.lock.lock_file)
    elif kind == "work":
        lock = manager._operation(HANDLE)
        path = lock.path
    else:
        lock = manager._lease_lock(HANDLE, kind)
        path = Path(lock.lock_file)
    if legacy:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        path.chmod(0o644)
        inode = path.stat().st_ino
    previous = os.umask(0o022)
    try:
        with lock:
            assert path.stat().st_mode & 0o777 == 0o600
            if legacy:
                assert path.stat().st_ino == inode
    finally:
        os.umask(previous)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux descriptor permission recovery")
@pytest.mark.parametrize("kind", ["registry", "state", "work", "timer"])
def test_lock_creator_killed_under_closed_umask(tmp_path, kind):
    manager = env_access.Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True)
    child = """
import os, sys
from pathlib import Path
from dot_bridge.env_access import Environments
from dot_bridge.compute_record import LeaseFileLock
manager = Environments(Path(sys.argv[1]), None, None)
def die_before_chmod(self, fd):
    os._exit(97)
LeaseFileLock._apply_explicit_mode = die_before_chmod
os.umask(0o777)
kind = sys.argv[3]
lock = manager.lock if kind == "registry" else manager._operation(sys.argv[2], None if kind == "work" else kind)
if kind == "timer":
    from dot_bridge.compute_maintenance import timer_lock
    lock = timer_lock(manager.home)
lock.acquire()
"""
    done = subprocess.run([sys.executable, "-c", child, str(tmp_path), HANDLE, kind], timeout=15)
    assert done.returncode == 97
    lock = manager.lock if kind == "registry" else manager._operation(HANDLE, None if kind == "work" else kind)
    if kind == "timer":
        lock = maintenance.timer_lock(manager.home)
    path = lock.path if kind == "work" else Path(lock.lock_file)
    before = path.stat()
    assert before.st_mode & 0o777 == 0
    with lock:
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.stat().st_ino == before.st_ino


@pytest.mark.skipif(sys.platform != "linux", reason="Linux descriptor permission recovery")
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "nonempty"])
def test_recovery_leaves_unrelated_inodes_private(tmp_path, kind):
    manager = env_access.Environments(tmp_path, None, None)
    lock = manager._lease_lock(HANDLE, "inspection")
    marker = Path(lock.lock_file)
    marker.parent.mkdir(parents=True)
    target = tmp_path / "unrelated"
    target.write_bytes(b"data" if kind == "nonempty" else b"")
    target.chmod(0)
    if kind == "nonempty":
        target.rename(marker)
        target = marker
    elif kind == "hardlink":
        os.link(target, marker)
    else:
        marker.symlink_to(target)
    assert not lock._repair_interrupted_creation()
    assert target.stat().st_mode & 0o777 == 0
