"""What the evening of 27 December 2026 taught: a machine that is away is not lost, and a new disk is told loudly."""

import importlib
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_guest_reboot import OFF, guest, reboot  # noqa: F401
from test_compute_lifecycle import spec
from test_compute_routes import args_for
from test_lease_locks import live  # noqa: F401
from test_lease_repair import machine, running  # noqa: F401

from dot_bridge import (
    cli,
    compute_checkpoint,
    compute_errors,
    compute_guest,
    compute_machine,
    compute_platform,
    compute_top,
    errors,
    events,
    redaction,
    work_placement,
)
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.rendezvous import rdvlib
from dot_bridge.upstream import current_deadline

KIT = str(compute_guest.KIT)
# Some tests put a stand-in in the place of Environments. A module that is imported for the first time meanwhile would keep
# it, and tests of other files would then fail.
for name in ("compute_each", "compute_maintenance", "owned_compute", "worker_plane"):
    importlib.import_module("dot_bridge." + name)


def kinds(home):
    return [row["kind"] for row in events.read(home, None)]


# --- a new disk ----------------------------------------------------------------------------------------------


def wiped(machine):  # noqa: F811
    machine.restart("boot-2")
    machine.seen.update(workspace=None, host_fingerprint=None, pid=None, port=None)
    machine.ran.clear()
    machine.visit()


def test_a_new_disk_is_a_state_an_event_and_a_text(machine, monkeypatch):  # noqa: F811
    m = machine.m
    wiped(machine)
    row = m.record(HANDLE)
    assert not any(session.START in argv for argv in machine.ran)  # Nothing of ours starts there by itself.
    assert compute_machine.condition(row) == "new disk" and row["compute"]["replaced"]["reason"] == "new_disk"
    assert kinds(m.home).count("machine.new_disk") == 1 and "machine.replaced" not in kinds(m.home)
    out, code = lifecycle.command(m, "status", HANDLE)
    assert code and (out["state"], out["reason"]) == ("new_disk", "new_disk")
    assert out["detail"].startswith("NEW DISK: everything that was on it is gone.") and "unchanged" not in str(out)
    assert out["next_argv"][-2:] == ["down", HANDLE]
    listed = lifecycle.projection(m.home, HANDLE, row)
    assert listed["condition"] == "new disk" and "NEW DISK" in listed["warning"]
    found = compute_top.machine(m.home, "p", HANDLE, row, time.time())
    assert found["warnings"][0]["reason"] == "new_disk"
    for call in (
        lambda: admission.connect(m, args_for()),
        lambda: admission.launch(m, SimpleNamespace(resume=HANDLE, config_name=None)),
    ):
        out, code = call()
        assert code and out["reason"] == "new_disk" and "NEW DISK" in out["detail"], out
    with pytest.raises(session.NewDisk) as refused:
        session.require_same_disk(row["compute"])
    # Stock ssh gets the reason and the code that tells a client to stop dialing.
    assert (session.failure(refused.value)[0], session.failure(refused.value)[2]) == ("new_disk", session.REFUSED)


def test_the_grant_of_a_machine_with_a_new_disk_goes_on_and_its_empty_disk_is_no_copy(machine, monkeypatch):  # noqa: F811
    from dot_bridge import compute_draft

    m = machine.m
    wiped(machine)
    row = m.record(HANDLE)
    row["compute"].update(grant=time.time() + 3000, ttl_seconds=86_400, renewal={})
    m._store(HANDLE, row)
    assert lifecycle.timer_renewal_due(m.record(HANDLE), time.time(), maintenance.VISIT_WORK_S)
    row["compute"]["replaced"]["reason"] = "replaced"  # Another machine in its place is not renewed.
    assert not lifecycle.timer_renewal_due(row, time.time(), maintenance.VISIT_WORK_S)
    copied = Mock(side_effect=AssertionError("a copy of an empty disk"))
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copied)
    kept = []
    real = compute_checkpoint.incomplete_final_copy

    def incomplete(*args, **options):
        kept.append(options["reason"])
        return real(*args, **options)

    monkeypatch.setattr(compute_checkpoint, "incomplete_final_copy", incomplete)
    monkeypatch.setattr(m, "_wait", lambda environment, starting: {"phase": "deleted"})
    lifecycle.request_retirement(m, HANDLE, False)
    done = compute_draft.stop(m, HANDLE, m.record(HANDLE))
    assert kept == ["new_disk"] and done["incomplete_copy"]["reason"] == "new_disk" and not copied.called


@pytest.mark.parametrize("workspace, new", [(None, True), ("ab" * 16, False)], ids=["empty disk", "only the kit"])
def test_a_guest_without_its_kit_has_a_new_disk_only_if_its_mark_is_gone_too(guest, workspace, new):  # noqa: F811
    real = guest.execute

    def execute(env, argv, **options):
        if argv[3:4] == [compute_guest.VERIFY]:
            missing = "FileNotFoundError: guest kit file missing"
            return {"exit_code": compute_guest.KIT_CHANGED_EXIT, "stdout": "", "stderr": missing}
        reply = real(env, argv, **options)
        if session.GUEST_IDENTITY in argv:
            reply["stdout"] = json.dumps({**json.loads(reply["stdout"]), "workspace": workspace})
        return reply

    guest.m.service.execute.side_effect = execute
    guest.now += 200
    guest.visit()
    assert session.has_new_disk(guest.member) is new
    assert (type(guest.noted[-1]) is session.NewDisk) is new
    assert guest.passes == 0 and ("machine.new_disk" in kinds(guest.m.home)) is new


@pytest.mark.parametrize("key", [None, "kept"], ids=["the key is gone too", "only a new boot"])
def test_a_machine_without_a_mark_is_renewed_and_says_what_is_known(machine, key):  # noqa: F811
    """A machine that could not store a mark. In doubt its lease goes on, and nobody calls its files gone."""
    m = machine.m
    row = m.record(HANDLE)
    row["compute"].pop("workspace_id", None)
    m._store(HANDLE, row)
    if key is None:
        wiped(machine)
    else:
        machine.restart("boot-2")
        machine.seen["workspace"] = None
        machine.visit()
    row = m.record(HANDLE)
    row["compute"].update(grant=time.time() + 3000, ttl_seconds=86_400, renewal={}, keep={"until": None, "set_at": 1.0})
    m._store(HANDLE, row)
    assert lifecycle.timer_renewal_due(m.record(HANDLE), time.time(), maintenance.VISIT_WORK_S)
    assert lifecycle.kept_until(m.record(HANDLE)) == lifecycle.FOREVER
    said = str(admission.replaced_error(row["compute"]))
    assert "it has no mark to compare" in said and "The lease is renewed as before" in said and "is gone." not in said
    assert not session.is_surely_empty(row["compute"])  # So `compute down` looks for the outputs.
    told = "machine.disk_unknown" if key is None else "machine.replaced"
    assert told in kinds(m.home) and "machine.new_disk" not in kinds(m.home)
    assert compute_machine.condition(row) == ("new disk" if key is None else "replaced")
    assert session.failure(admission.replaced_error(row["compute"]))[2] == session.REFUSED
    row["compute"]["replaced"].pop("unmarked")
    row["compute"]["replaced"]["reason"] = "replaced"
    assert not lifecycle.timer_renewal_due(row, time.time(), maintenance.VISIT_WORK_S)  # Surely another machine.


@pytest.mark.parametrize("there", [True, False], ids=["the disk of the guest is there", "it is gone"])
def test_a_guest_without_a_mark_and_without_its_kit(guest, there):  # noqa: F811
    real = guest.execute
    row = guest.m.record(HANDLE)
    row["compute"].pop("workspace_id")
    guest.m._store(HANDLE, row)

    def execute(env, argv, **options):
        if argv[3:4] == [compute_guest.VERIFY]:
            missing = "FileNotFoundError: guest kit file missing"
            return {"exit_code": compute_guest.KIT_CHANGED_EXIT, "stdout": "", "stderr": missing}
        if argv[-1].endswith("/vm/root.ext4"):
            return {"exit_code": 0, "stdout": "there\n" if there else "", "stderr": ""}
        reply = real(env, argv, **options)
        if session.GUEST_IDENTITY in argv:
            reply["stdout"] = json.dumps({**json.loads(reply["stdout"]), "workspace": None})
        return reply

    guest.m.service.execute.side_effect = execute
    guest.now += 200
    guest.visit()
    assert session.has_new_disk(guest.member) is not there and not session.is_surely_empty(guest.member)
    assert guest.passes == 0 and guest.m.record(HANDLE)["state"] == "running"


def test_extend_renews_a_machine_with_a_new_disk(running, monkeypatch):  # noqa: F811
    m, row, now = running.m, m_row(running), running.now[0]
    row["compute"]["ssh"] = {"port": 20480, "host_key": None, "boot_id": "b"}
    m._store(HANDLE, row)
    ends = [int(now) + 4000]
    m.asb.unary.side_effect = lambda method, *a, **k: (
        spec(row, ends[-1]) if "Read" in method else ends.append(int(now) + 21_600) or {}
    )
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=session.NewDisk(["boot_id"], "dev")))
    out, _ = lifecycle.compute_extend(m, HANDLE, "3h")
    assert out["expires_at"] == lifecycle.utc(int(now) + 21_600) and out["condition"] == "new disk", out
    assert "NEW DISK" in out["warning"]


def test_the_exit_code_of_a_new_disk_is_its_own(live, monkeypatch, capsys):  # noqa: F811
    m = live.m
    monkeypatch.setattr("dot_bridge.env_access.Environments", lambda *a: m)
    row = m.record(HANDLE)
    row["compute"]["replaced"] = {"at": time.time(), "reason": "new_disk", "changed": ["boot_id"]}
    m._store(HANDLE, row)
    for words in (["status", HANDLE], ["ssh", HANDLE, "--", "true"], ["job", "list", HANDLE]):
        assert cli.main(["--codex-home", str(m.home), "compute", *words]) == cli.NEW_DISK_EXIT == 79, words
        said = capsys.readouterr()
        assert "NEW DISK" in said.out + said.err


NAMED = [
    *("status N", "ssh N -- true", "ssh N --ssh-target container -- true", "up --resume N", "extend N --ttl 2h"),
    *("extend N --to-most", "keep N --for 2h", "quiet N --until 2099-01-01T00:00Z", "checkpoint N", "save N DIR"),
    *("copy FILE N:/workspace/f", "grow N 60", "share N", "share N --to bob", "measure N", "check N", "repair N"),
    *("repair N --apply", "guest status N", "job list", "job list N", "job start N -- true", "unsaved N", "unsaved"),
    *("check", "each -- true", "extend N OTHER --ttl 2h", "quiet N OTHER --until 2099-01-01T00:00Z"),
]


@pytest.mark.parametrize("words", NAMED)
def test_each_command_that_meets_a_new_disk_says_so_and_exits_with_79(live, monkeypatch, capsys, tmp_path, words):  # noqa: F811
    m = live.m
    monkeypatch.setattr("dot_bridge.env_access.Environments", lambda *a: m)
    monkeypatch.setattr(m.service, "write_file", Mock(side_effect=AssertionError("a file for a new disk")))
    row = m.record(HANDLE)
    row["compute"]["replaced"] = {"at": time.time(), "reason": "new_disk", "changed": ["boot_id"]}
    if "guest" in words:
        row["compute"]["guest_options"] = {"net": "podnet"}
    m._store(HANDLE, row)
    file = tmp_path / "f"
    file.write_text("x")
    names = {"N": HANDLE, "DIR": str(tmp_path / "saved"), "FILE": str(file)}
    argv = [names.get(w, w.replace("N:", HANDLE + ":") if w.startswith("N:") else w) for w in words.split()]
    code = cli.main(["--codex-home", str(m.home), "compute", *argv])
    said = capsys.readouterr()
    assert code == 79 and "NEW DISK" in said.out + said.err, (code, said.out[-600:], said.err[-600:])


def test_an_unexpected_fault_names_the_step_and_the_next_command(live, monkeypatch):  # noqa: F811
    """On a Windows PC `up --resume` said only "RuntimeError": what registers the lease timer had failed first."""
    from dot_bridge import compute_up

    m, said = live.m, []
    broken = Mock(side_effect=RuntimeError("the scheduler is not there"))
    monkeypatch.setattr(compute_up, "register", broken)
    row = m.record(HANDLE)
    row["compute"]["replaced"] = {"at": time.time(), "reason": "new_disk", "changed": ["boot_id"]}
    m._store(HANDLE, row)
    args = cli._build_parser().parse_args(["compute", "up", "--resume", HANDLE])
    out, code = compute_up.command(m, args)
    assert code and out["reason"] == "new_disk" and not broken.called
    row = m.record(HANDLE)
    row["compute"].pop("replaced")
    m._store(HANDLE, row)
    monkeypatch.setattr(admission, "resume", Mock(side_effect=KeyError("grant")))
    args = SimpleNamespace(resume=HANDLE, config_name=None, on_lease=broken, progress=said.append)
    out, code = admission.launch(m, args)
    assert any("was not registered" in text and "the scheduler is not there" in text for text in said), said
    for detail in (
        out["detail"],
        lifecycle._refused({"handle": HANDLE}, RuntimeError())["detail"],
        compute_errors.told(ConnectionError(), "copying", HANDLE),
    ):
        assert f"dot_bridge compute status {HANDLE}" in detail and "repeat the command" in detail, detail
    assert out["detail"].startswith('The step "') and "KeyError" in out["detail"]


def test_repair_puts_nothing_on_a_new_disk(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_host

    m = live.m
    row = m.record(HANDLE)
    row["compute"]["replaced"] = {"at": time.time(), "reason": "new_disk"}
    m._store(HANDLE, row)
    for name in ("inspect", "installer", "restore", "proof"):
        monkeypatch.setattr(compute_host, name, Mock(side_effect=AssertionError(name)))
    out, code = compute_host.repair(m, HANDLE, apply=True)
    assert code and out["reason"] == "new_disk" and "NEW DISK" in out["detail"]


def test_lists_and_the_idle_choice_name_a_new_disk(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_group, compute_share, compute_top, machines

    m = live.m
    row = m.record(HANDLE)
    share = {
        "id": "1",
        "as": "box",
        "way": "pc",
        "until": time.time() + 900,
        "key": "k",
        "host_key": "h",
        "folder": "f",
    }
    row["compute"].update(
        alias="dev",
        replaced={"at": time.time(), "reason": "new_disk"},
        shares={"bob": share},
        group={"name": "team", "client": "c", "since": 1.0},
    )
    m._store(HANDLE, row)
    shown = compute_share.table(compute_share.listing(m.home, m.records()))
    assert "share with bob does not work any more. NEW DISK" in shown
    monkeypatch.setattr(compute_top, "homes", lambda home: {m.home: "p"})
    assert "out of the group team. NEW DISK" in compute_group.table(compute_group.listing(m.home))
    monkeypatch.setattr(machines, "load", lambda home: {})
    with pytest.raises(BridgeError, match="dev: NEW DISK"):
        work_placement.choose(m, False)


def test_a_list_of_all_jobs_names_the_machine_whose_jobs_are_gone(live):  # noqa: F811
    from dot_bridge import compute_job

    row = live.m.record(HANDLE)
    row["compute"]["replaced"] = {"at": time.time(), "reason": "new_disk"}
    live.m._store(HANDLE, row)
    found, code = compute_job._list(live.m, SimpleNamespace(lease=None))
    assert code == 1 and [(one["handle"], one["reason"]) for one in found["machines"]] == [(HANDLE, "new_disk")]


# --- renewals ------------------------------------------------------------------------------------------------


def test_a_machine_that_is_away_is_renewed_and_a_deleted_one_is_not(running):  # noqa: F811
    m, row = running.m, m_row(running)
    m.service.status.return_value = {"phase": "running", "status": "connecting"}
    now = running.now[0]
    m.asb.unary.side_effect = lambda method, *a, **k: spec(row, int(now) + 21_600) if "Read" in method else {}
    assert lifecycle.resume_grant(m, HANDLE, m.record(HANDLE), row["compute"]["grant"], now) == int(now) + 21_600
    m.asb.unary.reset_mock()
    m.service.status.return_value = {"phase": "deleted"}
    with pytest.raises(BridgeError, match="deleted"):
        lifecycle.resume_grant(m, HANDLE, m.record(HANDLE), row["compute"]["grant"], now)
    assert not any("Resume" in call.args[0] for call in m.asb.unary.call_args_list)


def m_row(running):  # noqa: F811
    row = running.m.record(HANDLE)
    row["compute"]["publication"]["name"] = "dot-bridge compute"
    running.m._store(HANDLE, row)
    return running.m.record(HANDLE)


REFUSED = "ResumeManagedEnvironment error: environment registry rejected the acquisition request"


@pytest.mark.parametrize(
    "options",
    [
        {"rpc_code": "FAILED_PRECONDITION", "status_code": 400},
        {"rpc_code": "9"},
        {"status_code": 422},
        {},
    ],
    ids=str,
)
def test_a_refusal_of_the_moment_is_no_lost_lease(running, options):  # noqa: F811
    m, row, now = running.m, m_row(running), running.now[0]
    row["compute"].pop("ssh", None)
    m._store(HANDLE, row)
    refusal = AsbRpcError(REFUSED, method="x/ResumeManagedEnvironment", **options)

    def unary(method, *args, **kwargs):
        if "Resume" in method:
            raise refusal
        return spec(row, int(now) + 4000)

    m.asb.unary.side_effect = unary
    out, code = lifecycle.compute_extend(m, HANDLE, "3h")
    assert code == 1 and out["state"] == "pending" and out["reason"] == "renewal_refused", out
    assert out["error_class"] == "transient" and out["retry_after_s"] == 120
    assert "The lease is not lost: it runs until " in out["detail"] and lifecycle.utc(int(now) + 4000) in out["detail"]
    assert out["next_argv"][-4:] == ["extend", HANDLE, "--ttl", "3h"]
    member = m.record(HANDLE)["compute"]
    assert member.get("admission_revision", 0) == row["compute"].get("admission_revision", 0)
    assert member["renewal"]["passing"] and "lease.renewal_failed" not in kinds(m.home)


def test_a_denied_renewal_stays_a_refusal(running):  # noqa: F811
    m, row, now = running.m, m_row(running), running.now[0]

    def unary(method, *args, **kwargs):
        if "Resume" in method:
            raise AsbRpcError("denied", rpc_code="PERMISSION_DENIED", status_code=403)
        return spec(row, int(now) + 4000)

    m.asb.unary.side_effect = unary
    out, code = lifecycle.compute_extend(m, HANDLE, "3h")
    assert code == 1 and out["state"] == "refused" and out["error_class"] == "definitive_refusal"


class Many:
    """Renewals of many leases on a clock of the test. Only the request to the service is a stand-in."""

    def __init__(self, monkeypatch, tmp_path, grants):
        self.now, self.begun, self.grants = [1_000_000], [], dict(grants)
        self.rows = {
            worker: dict(
                state="running",
                create_at=0,
                compute=dict(schema=2, admission="admitted", ttl_seconds=10**8, keep={"set_at": 0}, grant=grant),
            )
            for worker, grant in grants.items()
        }
        many = self

        def run(attempt):
            many.begun.append((many.now[0], attempt.worker))
            assert many.rows[attempt.worker]["compute"]["grant"] > many.now[0], "a grant was lost"
            many.rows[attempt.worker]["compute"]["grant"] = many.now[0] + 21_600

        monkeypatch.setattr(time, "time", lambda: self.now[0])
        monkeypatch.setattr(maintenance.Renewal, "start", run)
        monkeypatch.setattr(maintenance.Renewal, "is_alive", lambda attempt: False)
        self.visits = maintenance.Visits(lambda: SimpleNamespace(home=tmp_path))
        self.visits.leases = lambda: self.rows
        self.visits.visit = lambda *args: None

    def run(self, seconds):
        for _ in range(0, seconds, maintenance.PASS_S):
            self.visits.look()
            self.now[0] += maintenance.PASS_S

    def most_within(self, seconds):
        times = [at for at, _ in self.begun]
        return max(sum(0 <= other - at < seconds for other in times) for at in times)


def test_a_hundred_leases_of_one_minute_are_renewed_one_after_the_other(monkeypatch, tmp_path):
    first = 1_000_000 + 21_600
    many = Many(monkeypatch, tmp_path, {f"w{n}": first + n % 60 for n in range(100)})
    many.run(21_600)
    assert len(many.begun) >= 100 and len({worker for _, worker in many.begun[:100]}) == 100
    assert many.most_within(120) <= 22 and many.most_within(maintenance.PASS_S) == 1
    assert many.begun[99][0] < first - 7200  # All of them long before the end.


def test_after_a_long_sleep_the_most_urgent_leases_go_first_and_none_is_lost(monkeypatch, tmp_path):
    now = 1_000_000
    grants = {f"calm{n}": now + 9000 for n in range(40)} | {f"soon{n}": now + 3000 + n for n in range(30)}
    many = Many(monkeypatch, tmp_path, grants | {f"last{n}": now + 300 + n for n in range(30)})
    many.run(1200)
    order = [worker for _, worker in many.begun]
    assert len(set(order)) == 100
    assert [w[:4] for w in order[:60]] == ["last"] * 30 + ["soon"] * 30
    assert order[:30] == [f"last{n}" for n in range(30)] and many.begun[29][0] - now <= 15
    assert many.most_within(maintenance.PASS_S) <= 10


def denied():
    return AsbRpcError("denied", rpc_code="PERMISSION_DENIED", status_code=403)


FAULTS = {
    "refused": lambda: compute_errors.RenewalRefused("refused for the moment"),
    "cut": lambda: ConnectionError("cut"),
    "denied": denied,
}


@pytest.mark.parametrize("left", [30, 65, 90, 110, 119, 200, 400])
@pytest.mark.parametrize("fault", FAULTS)
def test_failures_near_the_end_never_leave_a_lease_without_another_try(monkeypatch, tmp_path, fault, left):
    """The real schedule and the real attempt. The service fails until 12 s before the end, and then it renews."""
    now, tries, end = [1_000_000.0], [], 1_000_000 + left
    row = dict(state="running", create_at=0, compute=dict(schema=2, admission="admitted", ttl_seconds=10**8, grant=end))

    def renew(manager, worker, *args):
        tries.append(now[0])
        if now[0] < end - 12:
            row["compute"]["renewal"] = dict(attempt_at=now[0], observed_grant=end, dispatched=True)
            raise FAULTS[fault]()
        row["compute"]["grant"] = now[0] + 21_600

    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(lifecycle, "renew", renew)
    monkeypatch.setattr(maintenance, "note", lambda *a, **k: None)
    monkeypatch.setattr(maintenance.Renewal, "start", maintenance.Renewal.run)
    visits = maintenance.Visits(lambda: SimpleNamespace(home=tmp_path))
    visits.leases, visits.visit = lambda: {"a": row}, lambda *args: None
    while now[0] < end and row["compute"]["grant"] == end:
        visits.look()
        now[0] += maintenance.PASS_S
    assert row["compute"]["grant"] > end, [round(at - end) for at in tries]
    assert all(after - at <= max(maintenance.PASS_S * 2, (end - at) / 2) for at, after in zip(tries, tries[1:]))


def test_a_refused_lease_at_its_end_does_not_wait_behind_leases_that_have_minutes(monkeypatch, tmp_path):
    """One of 91 has 40 s left and is refused once. The others have 9 minutes and were never tried."""
    now = 1_000_000
    many = Many(monkeypatch, tmp_path, {"last": now + 40} | {f"soon{n}": now + 540 + n for n in range(90)})
    begin, tries = maintenance.Renewal.start, []

    def start(attempt):
        if attempt.worker == "last" and not tries:
            tries.append(many.now[0])
            attempt.failed = {"reason": "renewal_refused"}
            attempt.retry_at = many.now[0] + maintenance.next_try(120, 40)
            return
        begin(attempt)

    monkeypatch.setattr(maintenance.Renewal, "start", start)
    many.run(120)
    again = [at for at, worker in many.begun if worker == "last"]
    assert tries == [now] and again and again[0] <= now + 10, many.begun[:12]
    assert len({worker for _, worker in many.begun}) == 91


def test_a_renewal_that_hangs_leaves_time_for_the_next_one(monkeypatch, tmp_path):
    budgets = []
    monkeypatch.setattr(maintenance, "note", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "renew", lambda *a: budgets.append(current_deadline() - time.monotonic()))
    for left in (90, 70, 30, 180, 6000):
        row = {"compute": {"grant": time.time() + left}}
        maintenance.Renewal(lambda: SimpleNamespace(home=tmp_path), "a", row, 1).run()
    assert [round(budget) for budget in budgets] == [45, 45, 30, 60, 90]


def test_a_slow_service_still_renews_a_lease_near_its_end(monkeypatch, tmp_path):
    """The service needs 25 s, and 70 s are left. A try that gets less is cut each time."""
    now, end = [1_000_000.0], 1_000_070
    row = dict(state="running", create_at=0, compute=dict(schema=2, admission="admitted", ttl_seconds=10**8, grant=end))
    clock = SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
    clock.time, clock.monotonic = lambda: now[0], lambda: now[0]
    cuts = []

    def renew(*args):
        budget = current_deadline() - now[0]
        now[0] += min(25, budget)
        if budget < 25:
            cuts.append(budget)
            raise TimeoutError
        assert now[0] < end
        row["compute"]["grant"] = now[0] + 21_600

    monkeypatch.setattr(maintenance, "time", clock)
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(lifecycle, "renew", renew)
    monkeypatch.setattr(maintenance, "note", lambda *a, **k: None)
    monkeypatch.setattr(maintenance.Renewal, "start", maintenance.Renewal.run)
    visits = maintenance.Visits(lambda: SimpleNamespace(home=tmp_path))
    visits.leases, visits.visit = lambda: {"a": row}, lambda *args: None
    while now[0] < end and row["compute"]["grant"] == end:
        visits.look()
        now[0] += maintenance.PASS_S
    assert row["compute"]["grant"] > end, cuts


# --- a list of computers that came in part ---------------------------------------------------------------------


def test_a_neighbour_that_restarts_makes_no_other_machine_degraded(machine):  # noqa: F811
    m = machine.m
    machine.visit()
    assert lifecycle.command(m, "status", HANDLE)[1] == 0
    m.backend.list_computers.return_value = {"items": [], "partial": True}
    out, code = lifecycle.command(m, "status", HANDLE)
    assert code == 0 and out["state"] == "ready" and "no fault of this machine" in out["warning"], out
    assert "proof" in machine.compute()
    visits = maintenance.Visits(lambda: m)
    for _ in range(3):
        visits.visit(HANDLE, m.record(HANDLE), None)
    failed = machine.compute()["timer"]["failed"]
    assert "contact_lost" not in failed and "machine.lost" not in kinds(m.home)
    row = m.record(HANDLE)
    row["compute"]["proof"]["wall"] -= 400  # Without a proof of the last minutes nobody can say that all is well.
    m._store(HANDLE, row)
    out, code = lifecycle.command(m, "status", HANDLE)
    assert code == 1 and out["error_class"] == "transient", out


# --- contact, and one event for many machines --------------------------------------------------------------------


def test_the_end_of_a_connection_brings_two_looks_within_two_minutes(tmp_path):
    folder = tmp_path / ".dot_bridge/env"
    folder.mkdir(parents=True)
    now, looks = time.time(), []
    rows = {w: {"state": "running", "compute": {"timer": {"last_tick": now, "next_due": now + 29}}} for w in ("a", "b")}
    visits = maintenance.Visits(lambda: SimpleNamespace(home=tmp_path))
    visits.leases, visits.home = lambda: rows, tmp_path
    visits.visit = lambda worker, *args: looks.append((worker, worker in visits.asked)) or visits.asked.discard(worker)

    def look():
        visits.look()
        for thread in visits.threads.values():
            thread.join(10)

    look()
    assert looks == []  # Both have a visit planned.
    maintenance.look_soon(tmp_path, "a")
    look()
    look()
    assert looks == [("a", True)]
    file = maintenance.look_file(tmp_path, "a")
    broke = file.stat().st_mtime
    os.utime(file, (broke - 61, broke - 61))
    visits.looked["a"] = file.stat().st_mtime
    look()
    look()
    assert looks == [("a", True)] * 2 and not file.exists()


def test_a_broken_connection_asks_the_timer_and_a_finished_one_does_not(live, monkeypatch, capsys):  # noqa: F811
    asked = []
    monkeypatch.setattr(maintenance, "look_soon", lambda home, worker: asked.append(worker))
    monkeypatch.setattr(admission, "authorize", lambda m, host, purpose: (HANDLE, m.record(HANDLE)))
    monkeypatch.setattr(compute_platform, "race", lambda *a: "socket")
    monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
    for ended, wanted in ((None, []), ("the connection broke", [HANDLE])):
        monkeypatch.setattr(session.compute_transport, "pump", lambda *a, ended=ended: ended)
        assert session.proxy(live.m, HANDLE) == (session.RETRY if ended else 0)
        assert asked == wanted


def hit(at, count=1, **more):
    return {"state": "running", "compute": {"restarted": {"at": at, "count": count, **more}}}


def test_many_machines_of_one_wave_are_one_event(tmp_path):
    now = time.time()
    (tmp_path / ".dot_bridge").mkdir()
    visits = maintenance.Visits(None)
    visits.home = tmp_path
    two = {"a": hit(now - 60), "b": hit(now - 30), "damaged": {"state": "running", "compute": {"timer": "old"}}}
    visits.tell_outage(two, now)
    assert kinds(tmp_path) == []
    # The network of this PC is down: no machine answers, and the service says nothing. That is no outage of its.
    away = {"timer": {"failed": {"at": now, "contact_lost": True}}}
    visits.tell_outage({w: {"state": "running", "compute": away} for w in "abcdef"}, now)
    assert kinds(tmp_path) == []
    three = {**two, "c": hit(now - 10, 3, series={"since": now - 900, "count": 3})}
    for later in (0, 5, 600):
        visits.tell_outage(three, now + later)
    after = maintenance.Visits(None)  # The timer of an update goes on with the same evening.
    after.home = tmp_path
    after.tell_outage(three, now + 605)
    assert kinds(tmp_path) == ["service.outage"]
    visits.tell_outage(three, now + 2000)
    assert kinds(tmp_path) == ["service.outage", "service.outage_ended"]
    told = [row for row in events.read(tmp_path, None)]
    assert told[0]["value"] == 3 and "3 of them" in events.MESSAGES["service.outage"].format(told[0]["value"])


def test_the_restarts_of_one_evening_are_counted_with_their_beginning():
    member = {}
    for at in (1000, 90_000, 91_200, 92_400):
        session.count_restart(member, at)
    assert member["restarted"]["count"] == 4 and member["restarted"]["series"] == {"since": 90_000, "count": 3}
    said = compute_machine.restarts(member)["detail"]
    assert f"(restart 4 of this lease, 3 since {lifecycle.utc(90_000)})" in said and "its disk are the same" in said


def test_a_guest_that_restarts_in_the_pause_after_a_failed_pass_does_not_wait_for_its_end(guest):  # noqa: F811
    guest.broken = 3
    reboot(guest)
    while guest.passes < 3:
        guest.now += 30
        guest.visit()
    assert guest.member["restart"]["incomplete"] >= 2
    guest.now += 60
    guest.why = OFF
    before = guest.now
    while guest.member["admission"] != "admitted" and guest.now < before + 3600:
        guest.now += 30
        guest.visit()
    assert guest.passes == 4 and guest.now - before <= 300, guest.now - before


# --- names, ports and words ------------------------------------------------------------------------------------


def test_the_name_of_a_silent_machine_stays_taken(live):  # noqa: F811
    m = live.m
    row = m.record(HANDLE)
    row["compute"].update(alias="dev", grant=time.time() + 5000, timer={"last_tick": time.time() - 9000})
    m._store(HANDLE, row)
    args = SimpleNamespace(lease_name="dev", name=None, resume=None)
    for status in ({"phase": "running", "status": "connecting"}, {"phase": "stopped", "status": "offline"}):
        m.service.status.return_value = status
        with pytest.raises(BridgeError) as taken:
            admission.new_name(m, args)
        assert taken.value.code == "compute_name_taken" and m.record(HANDLE)["state"] == "running"


def test_a_new_port_is_read_at_each_connection_and_stands_in_no_file(live, tmp_path):  # noqa: F811
    m, seen = live.m, []
    row = m.record(HANDLE)
    row["compute"]["alias"] = "dev"
    for port in (20480, 31_000):
        row["compute"]["ssh"]["port"] = port
        m._store(HANDLE, row)
        row = m.record(HANDLE)
        seen.append(compute_platform.server_argv(["codex"], m.record(HANDLE))[-2])
        saved = session.ssh_config(m.home) + session.ssh_names(m.home, m.records())
        saved += session.ssh_config(m.home, host="dev", worker=HANDLE)
        assert str(port) not in saved.replace(HANDLE, "") and "compute proxy" in saved
        assert str(port) not in " ".join(session.proxy_argv(m.home, HANDLE)).replace(HANDLE, "")
    assert seen == ["127.0.0.1:20480", "127.0.0.1:31000"]


TIMES = ["2026-12-27T05:12:33Z", "2026-12-27T05:12:33.123+00:00", "at 05:12:33 it ended", "[ 9:59:59] halted"]


@pytest.mark.parametrize("text", TIMES)
def test_no_filter_for_secrets_cuts_a_time(text, monkeypatch):
    monkeypatch.syspath_prepend(KIT)
    import guest_up

    filters = {
        "kit": guest_up.scrubbed,
        "text": errors.redact_text,
        "addresses": compute_errors.redact_addresses,
        "stderr": compute_errors.stderr_detail,
        "mapping": lambda t: errors.redact_mapping({"at": t})["at"],
        "output": lambda t: redaction.redact_output({"at": t})["at"],
        "rendezvous": rdvlib.redact,
    }
    assert {name: clean(text) for name, clean in filters.items()} == dict.fromkeys(filters, text)
    assert "fe80" not in guest_up.scrubbed("peer fe80::1:2 at 05:12:33") and "5a:94" not in guest_up.scrubbed(
        "mac 5a:94:ef:e4:0c:ee"
    )


def test_the_end_of_a_guest_says_why_also_without_a_file():
    end = {"at": "2026-12-27T05[redact", "cause": "its supervisor was ended from outside", "lived_s": 9, "evidence": ""}
    told = compute_guest.guest_end(end)
    assert "at" not in told and told["evidence"].startswith("none: ")
    member = {"guest_end": told, "restarted": {"at": 1.0, "count": 1, "container": True}}
    assert compute_machine.guest_end(member)["cause"] == compute_guest.BY_CONTAINER
    member["restarted"].pop("container")
    assert compute_machine.guest_end(member)["cause"] == "its supervisor was ended from outside"
    whole = {**end, "at": "2026-12-27T05:12:33Z", "evidence": "20261227T051233Z.txt"}
    assert {k: compute_guest.guest_end(whole)[k] for k in ("at", "evidence")} == {
        "at": "2026-12-27T05:12:33Z",
        "evidence": "20261227T051233Z.txt",
    }


def test_an_unobserved_timer_names_the_process_that_holds_its_lock(live, monkeypatch):  # noqa: F811
    from dot_bridge.compute_record import noted

    m = live.m
    row = m.record(HANDLE)
    row["compute"].pop("timer", None)
    m._store(HANDLE, row)
    check = admission.lease_timer_check(m, HANDLE, m.record(HANDLE))
    assert check["reason"] == "timer_unobserved" and "No process holds compute-timer.lock" in check["detail"]
    lock = maintenance.timer_lock(m.home)
    with lock, noted(lock.lock_file, "lease timer", schema=2):
        check = admission.lease_timer_check(m, HANDLE, m.record(HANDLE))
    assert f"Process {os.getpid()} holds compute-timer.lock since 20" in check["detail"]


# --- several leases at once, and an end on purpose --------------------------------------------------------------


def test_extend_and_quiet_take_a_list_and_give_one_table(monkeypatch, tmp_path):
    asked = []

    def extend(manager, name, ttl):
        asked.append((name, ttl))
        ok = name != "b"
        ends = dict(previous_expires_at="2026-12-28T10:00:00Z", service_expires_at="2026-12-28T16:00:00Z")
        report = {"name": name, "remaining_seconds": 21_600, **ends, "reason": "lease_extended"}
        return (report, 0) if ok else ({"name": None, "reason": "renewal_refused", "detail": "Wait."}, 1)

    manager = SimpleNamespace(home=tmp_path, backend=None, asb=None)
    report, code = lifecycle.for_each(manager, ["a", "b", "c"], lambda own, name: extend(own, name, None))
    assert code == 1 and [row["exit_code"] for row in report["machines"]] == [0, 1, 0]
    table = lifecycle.ends_table(report).splitlines()
    assert table[0].split() == ["NAME", "ENDED", "BEFORE", "ENDS", "NOW", "LEFT", "RESULT"]
    assert "6h00m" in table[1] and "renewal_refused" in table[2] and table[-1] == "b: Wait."
    with pytest.raises(BridgeError, match="once"):
        lifecycle.for_each(manager, ["a", "a.dbr"], extend)
    parse = cli._build_parser().parse_args
    args = parse(["compute", "extend", "a", "b", "--to-most"])
    assert (args.handle, args.more_handles, args.ttl, args.to_most) == ("a", ["b"], None, True)
    args = parse(["compute", "quiet", "a", "b", "--until", "2026-12-31T18:00"])
    assert [args.handle, *args.more_handles] == ["a", "b"]
    for wrong in (["a"], ["a", "--ttl", "1h", "--to-most"]):
        with pytest.raises(SystemExit):
            parse(["compute", "extend", *wrong])


@pytest.mark.parametrize("how", ["to most", "quiet"])
def test_a_renewal_on_request_asks_no_machine(running, how):  # noqa: F811
    m, now = running.m, running.now[0]
    row = m_row(running)
    row["compute"].update(ssh={"port": 20480, "host_key": None, "boot_id": "b"}, quiet_until=now + 7200)
    if how == "to most":
        row["compute"].pop("quiet_until")
    m._store(HANDLE, row)
    ends = [int(now) + 9000]

    def unary(method, *args, **kwargs):
        if "Resume" in method:
            ends.append(int(now) + 21_600)
            return {}
        return spec(row, ends[-1])

    m.asb.unary.side_effect = unary
    m.service.execute.side_effect = AssertionError("the machine was asked")
    out, code = lifecycle.compute_extend(m, HANDLE, None if how == "to most" else "5h")
    assert code == 0 and out["expires_at"] == lifecycle.utc(int(now) + 21_600), out
    assert out["previous_expires_at"] == lifecycle.utc(int(now) + 9000) and not out["short_grant"]


@pytest.mark.parametrize("left, reason, wanted", [(21_590, "lease_at_most", 0), (4000, "lease_not_extended", 1)])
def test_to_most_says_what_happened_when_the_end_did_not_move(running, left, reason, wanted):  # noqa: F811
    m, row, now = running.m, m_row(running), running.now[0]
    row["compute"].pop("ssh", None)
    m._store(HANDLE, row)
    m.asb.unary.side_effect = lambda method, *a, **k: spec(row, int(now) + left) if "Read" in method else {}
    out, code = lifecycle.compute_extend(m, HANDLE)
    assert (out["reason"], code) == (reason, wanted) and lifecycle.utc(int(now) + left) in out["detail"], out
    assert out["previous_expires_at"] == out["service_expires_at"]
    shown = lifecycle.ends_table({"machines": [{**out, "name": "a", "exit_code": code}]})
    assert ("already at the most" if not code else "lease_not_extended") in shown.splitlines()[1]


def test_a_machine_that_its_owner_ends_is_closing_and_raises_no_alarm(live):  # noqa: F811
    m = live.m
    for _ in range(2):
        lifecycle.request_retirement(m, HANDLE, False)
    row = m.record(HANDLE)
    assert compute_machine.condition(row) == "closing" and kinds(m.home).count("lease.closing") == 1
    found = compute_top.machine(m.home, "p", HANDLE, row, time.time())
    assert found["state"] == "closing" and not any("disk" in w["reason"] for w in found["warnings"])
    maintenance.note(m, HANDLE, failed=dict(at=time.time(), step="check", reason="x", contact_lost=True))
    maintenance.note(m, HANDLE, failed=dict(at=time.time() + 1, step="check", reason="x", contact_lost=True))
    assert "machine.lost" not in kinds(m.home)
    row["compute"].pop("closing")  # The grant was over, or an earlier version began the end.
    assert compute_machine.condition(row) == "ending"


# --- the processor ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model, short",
    [
        ("AMD EPYC 9V74 80-Core Processor", "EPYC 9V74"),
        ("INTEL(R) XEON(R) PLATINUM 8573C", "XEON 8573C"),
        ("Intel(R) Xeon(R) Platinum 8370C CPU @ 2.80GHz", "Xeon 8370C"),
        ("", None),
        (None, None),
    ],
)
def test_the_short_name_of_a_processor(model, short):
    assert compute_machine.chip(model) == short


def test_list_and_top_show_the_processor_and_the_idle_choice_takes_it(live, monkeypatch, tmp_path):  # noqa: F811
    from dot_bridge import compute_job, machines, owned_compute

    m = live.m
    row = m.record(HANDLE)
    facts = dict(cpus=4, memory_bytes=1 << 30, disk_bytes=10**9, disk_used_bytes=1, disk_free_bytes=10**9)
    facts.update(processes=1, process_limit=9, kernel="6", at=time.time(), cpu_model="AMD EPYC 9V74 80-Core Processor")
    row["compute"]["machine"] = facts
    m._store(HANDLE, row)
    top = compute_top.machine(m.home, "p", HANDLE, m.record(HANDLE), time.time())
    assert (top["cpu_type"], top["cpu_model"]) == ("EPYC 9V74", facts["cpu_model"])
    assert "EPYC 9V74" in compute_top.table({"machines": [top], "errors": {}})
    monkeypatch.setattr(owned_compute, "Environments", lambda *a: m)
    listing = owned_compute.inventory(m.home, m.backend, m.asb, offline=True)
    assert "PROCESSOR" in compute_machine.table(listing) and "EPYC 9V74" in compute_machine.table(listing)
    monkeypatch.setattr(machines, "load", lambda home: {})
    monkeypatch.setattr(compute_job, "ask", lambda *a: ({"jobs": []}, 0))
    assert work_placement.choose(m, False, cpu="9v74")["machine"] == HANDLE
    with pytest.raises(BridgeError, match="8573C"):
        work_placement.choose(m, False, cpu="8573C")


def test_a_computer_with_a_slow_clock_gives_work_again_when_the_quiet_time_is_over(live, monkeypatch):  # noqa: F811
    """The end of a quiet time is a time of the service."""
    from dot_bridge import compute_draft, compute_job, machines

    row = live.m.record(HANDLE)
    row["compute"].update(quiet_until=time.time() + 3600, grant=time.time() + 21600)
    live.m._store(HANDLE, row)
    monkeypatch.setattr(machines, "load", lambda home: {})
    monkeypatch.setattr(compute_job, "ask", lambda *a: ({"jobs": []}, 0))
    with pytest.raises(BridgeError, match="No available machine"):
        work_placement.choose(live.m, False)
    monkeypatch.setattr(compute_draft, "server_clock_offset", lambda: 10800)
    assert work_placement.choose(live.m, False)["machine"] == HANDLE


@pytest.mark.parametrize(
    "jobs, workers, shown",
    [
        (2, 1, "2j 1w"),
        (0, 0, "-"),
        (None, None, "?"),
        (None, 1, "?j 1w"),
        (0, None, "?w"),
        (3, 0, "3j"),
        (None, 0, "?j"),
    ],
)
def test_the_work_column_tells_none_from_unknown(jobs, workers, shown):
    assert compute_top.work_text({"jobs_running": jobs, "workers_running": workers}) == shown


def test_a_look_without_a_job_is_an_answer_and_no_look_is_none(live, monkeypatch):  # noqa: F811
    m = live.m
    row = m.record(HANDLE)
    seen = dict(cpus=4, memory_bytes=1 << 30, disk_bytes=10**9, disk_used_bytes=1, disk_free_bytes=10**9, processes=1)
    seen.update(process_limit=9, kernel="6", portal=True, boot="b", grows=False)
    for jobs, wanted in (({}, 0), (None, None)):
        monkeypatch.setattr(
            m.service,
            "execute",
            lambda *a, jobs=jobs, **k: {"exit_code": 0, "stdout": json.dumps({**seen, "jobs": jobs})},
        )
        row["compute"]["machine"] = compute_machine.look(m, row)
        assert compute_machine.report(row["compute"], time.time()).get("jobs_running") == wanted


def test_top_shows_the_work_the_measured_speed_and_what_is_not_given_out(live, monkeypatch):  # noqa: F811
    from dot_bridge import machine_workers, machines

    m = live.m
    row = m.record(HANDLE)
    facts = dict(cpus=4, memory_bytes=1 << 30, disk_bytes=10**9, disk_used_bytes=1, disk_free_bytes=10**9)
    facts.update(processes=1, process_limit=9, kernel="6", at=time.time(), boot="boot-1")
    jobs = {"0000000a": ["build", "running"], "0000000b": ["test", "running"], "0000000c": ["old", 0]}
    row["compute"].update(machine={**facts, "jobs": jobs}, speed={"seconds": 0.834, "boot": "boot-1"}, fleet="f1")
    m._store(HANDLE, row)
    monkeypatch.setattr(
        machines, "load", lambda home: {"box": {"lease": True, "host": HANDLE + ".dbr"}, "own": {"host": "x"}}
    )
    monkeypatch.setattr(machine_workers, "running_on", lambda home, name: ["w1"] if name == "box" else ["w2", "w3"])
    (found,), errors = compute_top.profile_machines(m.home, "p", time.time())
    assert not errors and (found["jobs_running"], found["workers_running"]) == (2, 1)
    assert found["speed_seconds"] == 0.834 and found["given_out"] is False
    shown = compute_top.table({"machines": [found], "errors": {}})
    assert "0.83s" in shown and "2j 1w" in shown and "spare, will be ended" in shown
    row = m.record(HANDLE)
    row["compute"]["machine"]["boot"] = "boot-2"  # It started again, perhaps on another host.
    row["compute"].pop("fleet")
    m._store(HANDLE, row)
    monkeypatch.setattr(machines, "load", lambda home: 1 / 0)
    (found,), errors = compute_top.profile_machines(m.home, "p", time.time())
    assert not errors and found["speed_seconds"] is None and found["workers_running"] is None and found["given_out"]


@pytest.mark.skipif(sys.platform == "win32", reason="The program runs on Linux")
def test_the_look_reads_the_processor_of_a_real_machine():
    import subprocess

    done = subprocess.run([sys.executable, "-IB", "-c", compute_machine.OBSERVE], capture_output=True, text=True)
    with open("/proc/cpuinfo") as text:
        assert json.loads(done.stdout)["cpu_model"] in text.read()


@pytest.mark.parametrize("since", ["unknown", -(10**40)])
def test_damaged_start_of_restart_series_keeps_the_last_observation(tmp_path, since):
    now = time.time()
    (tmp_path / ".dot_bridge").mkdir()
    visits = maintenance.Visits(None)
    visits.home = tmp_path
    rows = {"a": hit(now - 60), "b": hit(now - 20), "c": hit(now - 30, series={"since": since})}
    visits.tell_outage(rows, now)
    assert visits.outage == now - 60
    assert kinds(tmp_path) == ["service.outage"]
