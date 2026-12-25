"""The lease timer, restarts, retirement and the reasons that a user reads."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import OTHER, collection, spec, zip_bytes
from test_compute_routes import admitted_row, parse
from test_lease_locks import SRC, live, work_lock_elsewhere  # noqa: F401

from dot_bridge import cli, container_lock, env_access, owned_compute
from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge.errors import AsbRpcError, BridgeError, CloudEnvBusyError, ValidationError

MARK = "ab" * 16


# --- the timer ----------------------------------------------------------------------------------------------


def run_timer(monkeypatch, manager):
    for name in ("DotsBackendClient", "AsbClient"):
        monkeypatch.setattr(maintenance, name, lambda auth: nullcontext())
    monkeypatch.setattr(maintenance, "AuthManager", lambda home: None)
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
        maintenance.Visits(lambda: m).visit(HANDLE, m.record(HANDLE))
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
        visits.visit(HANDLE, m.record(HANDLE))
        waits.append(visits.due[HANDLE] - time.time())
    assert waits == sorted(waits) and waits[0] <= 10 < 60 < waits[-1] <= maintenance.BACKOFF_S
    failed = m.record(HANDLE)["compute"]["timer"]["failed"]
    assert failed["reason"] == "asb_rpc_error" and failed["detail"] == "The service is down."
    monkeypatch.setattr(m, "_check_lease", Mock(return_value=False))
    visits.visit(HANDLE, m.record(HANDLE))
    assert HANDLE not in visits.due and HANDLE not in visits.failures


def test_a_repair_or_copy_has_more_time_than_a_check(monkeypatch):
    from dot_bridge.upstream import current_deadline, request_deadline

    short = time.monotonic() + 5
    with request_deadline(short):
        with maintenance.long_work():
            assert current_deadline() == short  # a command keeps the budget of its caller
        monkeypatch.setattr(maintenance, "_in_timer", True)
        with maintenance.long_work():
            assert current_deadline() > short + 1000
        assert current_deadline() == short


def test_the_timer_process_ends_without_a_lease(tmp_path):
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    argv = [sys.executable, "-m", "dot_bridge.compute_maintenance", str(tmp_path)]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([SRC, os.environ.get("PYTHONPATH", "")])}
    assert subprocess.run(argv, env=env, timeout=60, capture_output=True).returncode == 0
    assert not maintenance.alive(tmp_path)


def test_the_timer_outlives_an_unreadable_lease_map(tmp_path, monkeypatch):
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    replies = [BridgeError("Cannot read environment leases.", code="invalid_registry"), {}]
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
    assert len(reads) == 2 and not thread.is_alive()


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
    session.setup_container(m, HANDLE, row, "platform-pin")
    saved = m.record(HANDLE)["compute"]
    assert (saved["ssh"]["boot_id"], saved["ssh"]["pid"], saved["ssh"]["host_key"]) == ("boot-2", 9, host)
    assert "origin" not in saved["ssh"] and "restart" not in saved
    assert saved["restarted"] == {"at": 5.0, "count": 1} and saved["portal_host_key"] == "platform-pin"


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


def test_a_replaced_machine_is_salvaged_and_retired(lease):  # noqa: F811
    m = replaced_lease(lease)
    collection(lease, zip_bytes())
    out, code = lifecycle.command(m, "down", HANDLE)
    assert code == 0 and out["state"] == "released", out
    assert Path(out["checkpoint"]["path"]).read_bytes() == zip_bytes()
    assert m.record(HANDLE) is None
    lease.slot.release.assert_called_once()


def test_a_replaced_machine_without_readable_files_is_retired_and_said_so(lease):  # noqa: F811
    m = replaced_lease(lease, checkpoint={"path": "earlier.zip", "files": 3, "verified_at": 5})
    lease.m.service.execute.side_effect = lambda *a, **k: {"exit_code": 1, "stdout": "", "stderr": ""}
    out, code = lifecycle.command(m, "down", HANDLE)
    assert code == 0 and out["state"] == "released", out
    assert "No final copy of the outputs: the platform replaced the machine" in out["detail"]
    assert "earlier.zip" in out["detail"] and out["retirement"]["incomplete_copy"]["reason"] == "environment_replaced"


def test_an_empty_new_workspace_never_replaces_the_last_copy(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_checkpoint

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
    row = m.record(HANDLE)
    row["compute"]["stopped_since"] = since - draft.STOPPED_PATIENCE_S
    m._store(HANDLE, row)
    m.service.status.return_value = {"phase": "stopped", "status": "offline"}
    assert m._check_lease(HANDLE, m.record(HANDLE)) and m.record(HANDLE) is None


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
    return SimpleNamespace(m=lease.m, now=now, row=row, lease=lease)


def test_the_timer_renews_a_kept_lease_even_beside_a_repair(running):
    m = running.m
    m.asb.unary.side_effect = [{}, spec(running.row, 31_600)]
    assert not lifecycle.renew(m, HANDLE)  # nobody asked to keep it
    out, code = lifecycle.keep(m, HANDLE, duration="48h")
    assert code == 0 and out["reason"] == "lease_kept" and out["kept_until"] == lifecycle.utc(10_000 + 48 * 3600)
    assert out["lifetime"] == "kept until " + out["kept_until"] and "warning" not in out
    with work_lock_elsewhere(m.home):
        assert lifecycle.renew(m, HANDLE)
    methods = [c.args[0].split("/")[-1] for c in m.asb.unary.call_args_list]
    assert methods == ["ResumeManagedEnvironment", "ReadEnvironmentSpec"]
    assert m.record(HANDLE)["compute"]["grant"] == 31_600
    assert not lifecycle.renew(m, HANDLE)  # six hours are left
    out, code = lifecycle.keep(m, HANDLE, off=True)
    assert out["reason"] == "keep_off" and "kept_until" not in out and out["lifetime"] == "expires in 6 h 0 min"
    running.now[0] = 31_000
    assert not lifecycle.renew(m, HANDLE) and m.asb.unary.call_count == 2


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
    assert code == 1 and out["retry_after_s"] == 7 and parse(out["next_argv"]).compute_action == "ls"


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
        assert cli.main(["--codex-home", str(live.m.home), "compute", verb, HANDLE + ".dbr"]) in (1, 255)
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
    opened.assert_called_once()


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
