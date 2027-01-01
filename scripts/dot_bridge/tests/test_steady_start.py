"""A fault of the moment does not cost a new machine: `compute up` repeats a step on the same one, within a bound."""

import errno
import time
from contextlib import nullcontext, suppress
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import machine  # noqa: F401

from dot_bridge import cloud_worker_env, compute_machine, compute_repeat, env_access, worker_plane
from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import AsbRpcError, AuthError, BridgeError, CloudEnvBusyError

NAME = cloud_worker_env.COMPUTE_CONFIG_NAME


def would_block():
    """WinError 10035, as the network client reports it."""
    error = AsbRpcError("ASB WriteFile transport error: [WinError 10035]", method="WriteFile")
    error.__cause__ = httpx.WriteError("[WinError 10035] A non-blocking socket operation could not be completed")
    return error


def unreachable():
    error = AsbRpcError("ASB read disconnected.", method="CreateOnboardingDraft")
    error.__cause__ = httpx.ConnectError("no route")
    return error


FAULTS = {
    "server error": lambda: AsbRpcError("The service is down.", status_code=503),
    "WinError 10035": would_block,
    "a bare 10035": lambda: BlockingIOError(errno.EWOULDBLOCK, "would block"),
    "no connection": lambda: httpx.ConnectError("no route"),
}


@pytest.fixture
def start(lease, monkeypatch):  # noqa: F811
    """The real start of a compute lease. Only the replies of the service are stand-ins."""
    f, approved = lease, lease.row["compute"]["publication"]
    f.m._store(HANDLE, None)
    f.cfg.pop("draft", None)
    f.cfg["name"] = approved["name"] = NAME
    creates, said, faults = [], [], {}

    def reply(step, value):
        def call(*args, **options):
            if faults.get(step):
                fault = faults[step].pop(0)
                if isinstance(fault, dict):
                    return fault
                raise fault
            return value

        return call

    def service_call(name, request, **options):
        if name == "CREATE_ONBOARDING":
            creates.append(request)
            return reply("create", dict(lease.row["compute"]["response"]))()
        return f.reply

    f.slot.note_refused.side_effect = lambda delay: delay
    f.service.named_id.side_effect = reply("name", f.cfg["id"])
    f.service.read.side_effect = reply("read", f.cfg)
    f.service._call.side_effect = service_call
    f.backend.list_computers.side_effect = reply("computers", {"items": []})
    f.m.service.status.side_effect = reply("status", {"phase": "running", "status": "connected"})
    for module, name, value in (
        (env_access, "compute_root", lambda *a: f.m.home / f.row["account"]),
        (env_access, "secrets", SimpleNamespace(token_hex=lambda n: HANDLE[4:])),
        (env_access, "draft_mutex", lambda *a: nullcontext()),
        (worker_plane, "WorkerPool", lambda *a, **k: SimpleNamespace(close=lambda: None)),
        (cloud_worker_env, "ConfigService", lambda _: f.service),
        (draft, "publication", lambda *a: approved),
        (f.m, "_claim", lambda pool, worker, row, root, configs, *_: claim(row, configs)),
        (compute_repeat, "WAITS", (0, 0, 0)),
        (admission, "ADMIT_WAITS", (0, 0)),
    ):
        monkeypatch.setattr(module, name, value)

    def claim(row, configs):
        row["environment_config_id"] = configs[0]
        row["compute"]["reservation"] = dict(f.slot.holder.return_value)
        f.m._store(HANDLE, row)
        return f.slot

    def run(**more):
        with compute_repeat.telling(said.append):
            return f.m.start(
                draft=True,
                compute_config=NAME,
                compute_request={"ttl_seconds": 7200, "outputs": ["outputs"], "route": "auto", **more},
            )

    return SimpleNamespace(m=f.m, run=run, faults=faults, creates=creates, said=said, service=f.service)


@pytest.mark.parametrize("step", ["name", "read", "status", "computers"])
@pytest.mark.parametrize("fault", FAULTS)
def test_one_machine_in_spite_of_faults_at_every_step(start, step, fault):
    start.faults[step] = [FAULTS[fault](), FAULTS[fault]()]
    assert start.run()["worker"] == HANDLE and len(start.creates) == 1
    assert start.m.record(HANDLE)["state"] == "running"
    assert step == "status" or any("Trying again in" in text for text in start.said), start.said


def test_a_machine_carries_the_mark_of_its_call_before_it_exists(start):
    start.faults["create"] = [TimeoutError("the reply was lost")]
    with pytest.raises(TimeoutError, match="the reply was lost"):
        start.run(fleet="work-1")
    assert start.m.record(HANDLE)["compute"]["fleet"] == "work-1"


@pytest.mark.parametrize("partial", [{"items": [], "has_more": True}, {"items": [], "error": "x"}, {}])
def test_a_partial_list_of_computers_is_read_again(start, partial):
    start.faults["computers"] = [partial, partial]
    assert start.run()["worker"] == HANDLE and len(start.creates) == 1
    assert "Incomplete computer inventory" in start.said[0]


def test_a_request_that_never_arrived_is_sent_again(start):
    start.faults["create"] = [unreachable(), unreachable()]
    assert start.run()["worker"] == HANDLE and len(start.creates) == 3
    assert start.creates[0] == start.creates[2]


@pytest.mark.parametrize(
    "lost",
    [
        AsbRpcError("The service is down.", status_code=503),
        TimeoutError("the reply was lost"),
        AsbRpcError("conflict", status_code=409, rpc_code="ABORTED"),
        CloudEnvBusyError("Cloud session limit reached."),
    ],
    ids=["503", "lost reply", "conflict", "capacity"],
)
def test_a_request_that_can_have_made_a_machine_is_never_sent_twice(start, monkeypatch, lost):
    monkeypatch.setattr(start.m, "settle", lambda *a: None)
    start.faults["create"] = [lost]
    with pytest.raises(type(lost)):
        start.run()
    assert len(start.creates) == 1


def test_a_lasting_fault_ends_within_the_bound_and_a_refusal_at_once(start, monkeypatch):
    start.faults["name"] = [AsbRpcError("The service is down.", status_code=503) for _ in range(9)]
    with pytest.raises(AsbRpcError) as failed:
        start.run()
    assert failed.value.compute_tries == 4 and len(start.faults["name"]) == 5 and not start.creates
    start.faults["name"] = [AuthError("Sign in again.")]
    with pytest.raises(AuthError):
        start.run()
    assert len(start.said) == 3
    assert sum((1, 3, 7, 15)) < 30


def test_the_report_says_how_often_it_tried(tmp_path, monkeypatch):
    failure = AsbRpcError("The service is down.", status_code=503)
    failure.compute_tries = 5
    manager = SimpleNamespace(home=tmp_path, asb=None, start=Mock(side_effect=failure))
    monkeypatch.setattr(admission, "allocation_recovery", lambda *a: ["dot_bridge"])
    args = SimpleNamespace(resume=None, config_name=NAME, ttl="2h", route="auto", output=None)
    out, code = admission.launch(manager, args)
    assert code == 1 and out["detail"] == "The service is down. Tried 5 times." and out["error_class"] == "transient"


@pytest.fixture
def first(machine, monkeypatch):  # noqa: F811
    """A new machine before its first admission, and the timer that ticks when `up` waits for it."""
    row = machine.m.record(HANDLE)
    row["compute"].update(admission="allocating", checks={}, routes={}, checks_completed_at=0)
    for key in ("proof", "admitted_at"):
        row["compute"].pop(key, None)
    machine.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "ADMIT_WAITS", (0, 0))

    def tick(manager, worker, timer):
        row = manager.record(worker)
        row["compute"]["timer"] = {"last_tick": admission.time.time()}
        manager._store(worker, row)
        return row

    monkeypatch.setattr(admission, "wait_for_timer", tick)
    machine.said = []
    machine.up = lambda: admission.launch(
        machine.m, SimpleNamespace(resume=HANDLE, config_name=None, progress=machine.said.append)
    )
    return machine


def test_the_checks_of_a_new_machine_are_made_again_after_a_fault(first, monkeypatch):
    setup, faults = session.setup, [would_block()]

    def flaky(*args):
        if faults:
            raise faults.pop()
        return setup(*args)

    monkeypatch.setattr(session, "setup", flaky)
    out, code = first.up()
    assert code == 0 and out["state"] == "ready" and out["handle"] == HANDLE, out
    assert any("The checks stopped" in text and "(2 of 3)" in text for text in first.said)


def test_a_route_that_fails_for_a_moment_is_checked_again(first, monkeypatch):
    certify, faults = admission.certify, [httpx.ConnectError("no route")]

    def flaky(*args):
        certify(*args)
        if faults:
            raise faults.pop()

    monkeypatch.setattr(admission, "certify", flaky)
    out, code = first.up()
    assert code == 0 and out["state"] == "ready" and first.passes == 2, out


def test_a_check_that_fails_for_good_is_not_repeated(first):
    first.failing = ("R6",)
    out, code = first.up()
    assert code == 1 and out["reason"] == "admission_incomplete" and first.passes == 1, out


def test_a_start_names_the_foreign_timer_and_goes_on_after_its_end(first, monkeypatch):
    """Seen live: the timer of an old build held the lock. The start said only `timer_unobserved`."""
    ticks = admission.wait_for_timer
    monkeypatch.setattr(admission, "wait_for_timer", lambda manager, worker, timer: manager.record(worker))
    monkeypatch.setattr(admission, "R8_WAIT_S", 0)
    row = first.m.record(HANDLE)
    del row["compute"]["timer"]
    first.m._store(HANDLE, row)
    out, code = first.up()
    assert code == 1 and out["reason"] == "admission_incomplete", out
    assert "timer_unobserved: Another program holds the lease timer" in out["detail"]
    assert "Its process number is unknown. This command shows it: " in out["warning"]
    assert out["warning"].endswith(f"End that process, then run dot_bridge compute up --resume {HANDLE}.")
    # That process has ended, and the user runs the command. No timer of this build has come yet.
    monkeypatch.setattr(admission, "R8_WAIT_S", 75)
    monkeypatch.setattr(admission, "wait_for_timer", ticks)
    out, code = first.up()
    assert code == 0 and out["state"] == "ready" and "warning" not in out, out


def stored(first, monkeypatch, change, *, late=False):
    """Another process, for example an app from before an update, stores `change` when the checks have passed: while
    `up` waits for the timer, or `late`, between its last look and its last store."""
    ticks, prove, left = admission.wait_for_timer, admission.live_proof, [change]

    def write():
        if left:
            row = first.m.record(HANDLE)
            left.pop()(row)
            first.m._store(HANDLE, row)

    def tick(manager, worker, timer):
        ticks(manager, worker, timer)
        if not late:
            write()
        return manager.record(worker)

    def proof(*args, **kwargs):
        seen = prove(*args, **kwargs)
        if late and first.m.record(HANDLE)["compute"].get("checks_completed_at"):
            write()
        return seen

    monkeypatch.setattr(admission, "wait_for_timer", tick)
    monkeypatch.setattr(admission, "live_proof", proof)
    return left


@pytest.mark.parametrize("late", [False, True], ids=["in the wait", "before the store"])
def test_a_start_goes_on_when_another_process_looked_at_the_same_machine(first, monkeypatch, late):
    """Seen live on 1 January: `up --resume` had passed every check in four minutes, then "retry the same command"."""

    def look(row):
        member, now = row["compute"], admission.time.time()
        member.update(
            network_hours={"1": {"at": now}},
            network_cursor={"boot": "b", "guest_at": 1},
            checks_completed_at=now,
            checks={k: {**v, "at": now} for k, v in member["checks"].items()},
            warned_deadline=1,
        )

    left = stored(first, monkeypatch, look, late=late)
    out, code = first.up()
    assert not left and code == 0 and out["state"] == "ready" and first.passes == 1, out
    saved = first.m.record(HANDLE)["compute"]
    assert saved["admission"] == "admitted" and saved["network_cursor"] == {"boot": "b", "guest_at": 1}


@pytest.mark.parametrize(
    "change",
    [
        lambda row: row.update(environment_id="another-machine"),
        lambda row: row["compute"].update(ssh={**row["compute"]["ssh"], "host_fingerprint": "SHA256:another"}),
        lambda row: row["compute"].update(uml_identity={"machine_id": "f" * 32}),
        lambda row: row["compute"].update(guest_options={"net": "passt"}),
        lambda row: row["compute"].update(guest_stopped=True),
        lambda row: row["compute"].update(admission_revision=row["compute"].get("admission_revision", 0) + 1),
        lambda row: row["compute"].update(a_field_that_nobody_knows=1),
    ],
    ids=["machine", "host key", "guest", "options", "stopped", "refusal", "unknown"],
)
def test_a_start_never_goes_on_over_a_real_change(first, monkeypatch, change):
    monkeypatch.setattr(admission.time, "sleep", lambda seconds: None)
    left = stored(first, monkeypatch, change)
    out, code = first.up()
    assert not left and code == 1 and out["state"] != "ready", out
    assert first.m.record(HANDLE)["compute"].get("admission") != "admitted"


def given_up(first, monkeypatch, minutes):
    """`compute up --keep` ended without a visit of the timer. So long ago its checks passed, and the timer is back."""
    with monkeypatch.context() as patch:
        patch.setattr(admission, "wait_for_timer", lambda manager, worker, timer: manager.record(worker))
        row = first.m.record(HANDLE)
        del row["compute"]["timer"]
        row["compute"]["keep"] = {"set_at": 1.0}
        first.m._store(HANDLE, row)
        assert first.up()[1] == 1
    row = first.m.record(HANDLE)
    row["compute"]["checks_completed_at"] -= 60 * minutes
    first.m._store(HANDLE, row)
    first.visit()
    return lifecycle.command(first.m, "status", HANDLE)


def test_a_start_that_was_never_finished_says_so_and_promises_nothing(first, monkeypatch):
    """Seen live: every check was good, no cause was named, and the end said `kept until you turn it off`."""
    out, code = given_up(first, monkeypatch, 11)
    assert code == 1 and out["reason"] == "admission_incomplete" and out["checks"]["R8"]["ok"], out
    assert out["detail"] == "All checks pass now, but the start was never finished."
    assert f"nothing renews the machine: it ends at {out['expires_at'][:19]}Z. Run dot_bridge" in out["warning"]
    assert out["warning"].endswith(f"compute up --resume {HANDLE}.")
    assert out["lifetime"].startswith("expires in 2 h") and out["kept_until"] is None
    assert not lifecycle.renewal_due(first.m.record(HANDLE), first.grant, first.grant - 60)
    shown = lifecycle.projection(first.m.home, HANDLE, first.m.record(HANDLE))
    listed = compute_machine.table({"resources": [{"kind": "lease", "name": HANDLE, "compute": shown}], "errors": {}})
    assert "All checks pass now, but the start was never finished" in listed and "kept until" not in listed
    out, code = first.up()
    assert code == 0 and out["state"] == "ready" and out["lifetime"] == "kept until you turn it off", out
    assert "warning" not in out


@pytest.mark.parametrize(
    "change",
    [
        {"checks": {"R2": {"ok": False}}},
        {"checks": {"R6": {"ok": False}}},
        {"admission": "certifying"},
        {"timer": {}},
        {"replaced": {"at": 1}},
        {"restart": {"at": 1}},
    ],
    ids=["a route", "a new machine", "still checked", "no visit", "replaced", "restarted"],
)
def test_only_a_start_without_any_other_fault_is_called_unfinished(first, monkeypatch, change):
    given_up(first, monkeypatch, 11)
    row = first.m.record(HANDLE)
    assert admission.unfinished(row, "box")
    checks = {**row["compute"]["checks"], **change.get("checks", {})}
    row["compute"].update({**change, "checks": checks})
    assert admission.unfinished(row, "box") is None


def test_the_timer_finishes_a_start_that_only_its_visit_was_missing_for(first, monkeypatch):
    """The scheduler brings a timer back within five minutes. Nobody has to run a command then."""
    out, code = given_up(first, monkeypatch, 5)
    assert code == 0 and out["state"] == "ready" and first.passes == 1, out  # Not one check was made again.
    assert out["lifetime"] == "kept until you turn it off" and "warning" not in out
    row = first.m.record(HANDLE)
    assert row["compute"]["admitted_at"] and lifecycle.renewal_due(row, first.grant, first.grant - 60)


@pytest.mark.parametrize("change", ["restarted", "another machine", "another check failed", "up works on it"])
def test_the_timer_admits_no_start_too_early(first, monkeypatch, change):
    given_up(first, monkeypatch, 11)
    row = first.m.record(HANDLE)
    row["compute"]["checks_completed_at"] = time.time() - 100
    if change == "another check failed":
        row["compute"]["checks"]["R7"]["ok"] = False
    elif change == "up works on it":
        row["compute"]["admission"] = "certifying"
    first.m._store(HANDLE, row)
    if change == "restarted":
        first.restart("boot-2")
    elif change == "another machine":
        first.seen.update(boot_id="boot-2", workspace="cd" * 16)
    for _ in range(2):
        with suppress(BridgeError):
            first.visit()
    member = first.m.record(HANDLE)["compute"]
    assert member["admission"] != "admitted" and "admitted_at" not in member
    assert admission.unfinished(first.m.record(HANDLE), "box") is None


def test_a_service_that_is_silent_at_the_last_step_is_asked_again(first, monkeypatch):
    given_up(first, monkeypatch, 11)
    row = first.m.record(HANDLE)
    row["compute"]["checks_completed_at"] = time.time() - 100
    first.m._store(HANDLE, row)
    real = admission.live_proof
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=unreachable()))
    with pytest.raises(AsbRpcError):
        first.visit()
    assert first.m.record(HANDLE)["compute"]["admission"] == "incomplete"
    monkeypatch.setattr(admission, "live_proof", real)
    first.visit()
    assert first.m.record(HANDLE)["compute"]["admission"] == "admitted"


def test_the_checks_end_within_the_bound(first, monkeypatch):
    setup = Mock(side_effect=BridgeError("offline", code="cloud_env_offline"))
    monkeypatch.setattr(session, "setup", setup)
    out, code = first.up()
    assert code == 1 and setup.call_count == 3 and out["detail"].startswith("offline. Tried 3 times. The machine "), out
    assert out["detail"].endswith(f"To end it now: dot_bridge compute down {HANDLE}.")
    assert out["next_argv"][-2:] == ["status", HANDLE]


def test_inventory_retry_explains_a_service_failure(start):
    start.faults["computers"] = [AsbRpcError("upstream payload", status_code=503)]
    assert start.run()["worker"] == HANDLE
    assert any("HTTP 503" in line and "Trying again" in line for line in start.said)
    assert all("upstream payload" not in line for line in start.said)
