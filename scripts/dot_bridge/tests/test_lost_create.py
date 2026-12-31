"""The service made a container, or not, and its reply was lost. Nothing stays stuck, and nothing is made twice."""

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_steady_start import NAME, start  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_session as session
from dot_bridge import env_access, runtime_env
from dot_bridge.cloud_worker_env import SHARE_PRIVATE
from dot_bridge.env_access import DRAFT_SETTLE_S
from dot_bridge.errors import AsbRpcError, BridgeError

LOST = TimeoutError("the reply was lost")


@pytest.fixture
def lost(start, lease, monkeypatch):  # noqa: F811
    """`compute up dev` whose create request got no reply. `later()` moves the clock behind the settling time."""
    clock = [0.0]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + clock[0])
    monkeypatch.setattr(maintenance, "spawn", lambda home: None)
    monkeypatch.setattr(maintenance, "alive", lambda home: True)
    monkeypatch.setattr(session.compute_keys, "erase", lambda *a: None)
    start.faults["create"] = [LOST]
    args = SimpleNamespace(
        resume=None, config_name=NAME, name="dev", plain=True, ttl="2h", route="auto", output=None, keep=None
    )
    start.up = lambda: admission.launch(start.m, args)
    start.first = start.up()
    start.later = lambda seconds=DRAFT_SETTLE_S + 60: clock.__setitem__(0, seconds)
    start.lease = lease
    start.calls = lambda: [call.args[0] for call in start.service._call.call_args_list]
    inside(start.m)
    return start


def made(lost, at, ident="draft", env="env-id"):
    """The configuration shows a draft that was made at this time."""
    created = datetime.fromtimestamp(at, UTC).isoformat()
    lost.lease.cfg["draft"] = {
        "id": ident,
        "environment_id": env,
        "revision": "1",
        "base_version_id": lost.lease.cfg["version_id"],
        "created_at": created,
    }


def inside(m, **facts):
    """What the look into the container finds. Without facts: started with the request, not marked and not used."""

    def answer(*args, **options):
        (row,) = m.records().values()
        seen = {"marks": [], "older": 0, "late": 0, "changed": 0, "age": time.time() - row["create_at"] - 5, **facts}
        return {"exit_code": 0, "stdout": json.dumps(seen)}

    m.service.execute = Mock(side_effect=answer)
    return m.service.execute


def gone_after_discard(lost, monkeypatch):
    monkeypatch.setattr(lost.m, "_wait", lambda env, starting, **options: {"phase": "deleted"})


@pytest.fixture
def plain(tmp_path, monkeypatch):
    """`env start --draft` whose create request got no reply, with the same handles as `lost`."""
    from test_w3_c import Compute, FakeBackend

    m = env_access.Environments(tmp_path, FakeBackend(), Compute())
    config, calls = {"is_owner": True, "share_settings": SHARE_PRIVATE}, []
    real = m.asb.unary

    def unary(method, request=None, **options):
        calls.append(method.rsplit("/", 1)[1])
        if method.endswith("CreateOnboardingDraft"):
            raise LOST
        if method.endswith("ReadConfig"):
            return {"config": {"id": request["environment_config_id"], **config}}
        if method.endswith("ReadOnboardingDraft"):
            if "draft" not in config:
                raise AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)
            return {"config": {"id": request["environment_config_id"], **config}}
        if method.endswith("DiscardOnboardingDraft"):
            config.pop("draft")
            return {}
        return real(method, request, **options)

    monkeypatch.setattr(m.asb, "unary", unary)
    with pytest.raises(TimeoutError):
        m.start(draft=True)
    ((worker, row),) = m.records().items()
    m.service.status = lambda env, **options: {"phase": "running" if "draft" in config else "deleted"}
    inside(m)

    def made(at):
        created = datetime.fromtimestamp(at, UTC).isoformat()
        config["draft"] = {"id": "draft", "environment_id": "env-id", "revision": "1", "created_at": created}

    def later(seconds):
        rows = m.records()
        for key in ("create_at", "created", "create_ended_at"):
            rows[worker][key] -= seconds
        m._save(rows)

    return SimpleNamespace(
        m=m,
        worker=worker,
        made=made,
        later=later,
        config=config,
        visit=lambda: m.gc(recheck=worker) if m.record(worker) else None,
        discarded=lambda: calls.count("DiscardOnboardingDraft"),
    )


@pytest.fixture(params=["compute up", "env start --draft"])
def start_of(request):
    """One lost start of each kind, with the same handles."""
    if request.param == "env start --draft":
        return request.getfixturevalue("plain")
    lost = request.getfixturevalue("lost")
    monkeypatch = request.getfixturevalue("monkeypatch")
    gone_after_discard(lost, monkeypatch)

    real = lost.service._call.side_effect

    def call(name, request, **options):
        if name == "DISCARD_ONBOARDING":
            lost.lease.cfg.pop("draft")
        elif name == "READ_ONBOARDING" and "draft" not in lost.lease.cfg:
            raise AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)
        return real(name, request, **options)

    lost.service._call.side_effect = call

    def later(seconds):
        row = lost.m.record(HANDLE)
        for key in ("create_at", "created", "create_ended_at"):
            row[key] -= seconds
        lost.m._store(HANDLE, row)

    return SimpleNamespace(
        m=lost.m,
        worker=HANDLE,
        made=lambda at: made(lost, at),
        later=later,
        config=lost.lease.cfg,
        visit=lambda: lifecycle.command(lost.m, "reap", HANDLE),
        discarded=lambda: lost.calls().count("DISCARD_ONBOARDING"),
    )


# --- two PCs on one account ---------------------------------------------------------------------------------


OTHER_PC = {
    "its lease": dict(marks=["env-" + "b" * 32], late=3, changed=2),
    "its lease, nothing running": dict(marks=["env-" + "b" * 32]),
    "a program": dict(late=1),
    "a new file": dict(changed=1),
    "its lease, then a restart by the platform": dict(older=1, age=35_700.0),
    "restarted, and its programs are gone": dict(age=20_000.0),
    "restarted within ten minutes": dict(age=35_410.0),
    "older than the request": dict(age=40_000.0),
    "just started": dict(age=60.0),
    "no answer": BridgeError("offline", code="cloud_env_offline"),
    "a login text": {"exit_code": 0, "stdout": "motd"},
    "no Python": {"exit_code": 127, "stdout": ""},
}


@pytest.mark.parametrize("state", OTHER_PC)
def test_the_machine_of_another_pc_is_never_ended(start_of, state):
    """The request of this PC went into a dead network. Within two minutes another PC of the same account started on
    the same configuration. The timer of this PC runs again ten hours later."""
    row = start_of.m.record(start_of.worker)
    start_of.m._store(start_of.worker, {**row, "create_ended_at": row["create_at"] + 120})
    start_of.made(row["create_at"] + 40 - 36_000)
    start_of.later(36_000)
    found = OTHER_PC[state]
    if isinstance(found, BridgeError):
        asked = start_of.m.service.execute = Mock(side_effect=found)
    elif "exit_code" in found:
        asked = start_of.m.service.execute = Mock(return_value=found)
    else:
        asked = inside(start_of.m, **found)
    for _ in range(3):
        start_of.visit()
    assert not start_of.discarded() and asked.called
    left = start_of.m.record(start_of.worker)
    if "marks" in (found if isinstance(found, dict) else ()):
        assert left is None  # the one container of the configuration is not ours, so this start has none
        return
    text = env_access.cleanup_report(left, start_of.worker)["recovery"]
    assert "draft_id" not in left and ("left alone" in text or "looks again" in text), text
    start_of.config.pop("draft")  # the other PC ended it
    start_of.visit()
    assert start_of.m.record(start_of.worker) is None and not start_of.discarded()


def ended_before_the_look(start_of, phase, grant=None):
    """No command runs in the container any more: the service answers 409, or that it does not know it."""

    def status(env, **options):
        runtime_env.note_clock_offset(0, "date_header")  # As the Date of every answer does.
        if phase == "absent" and "draft" in start_of.config:
            raise AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)
        return {"phase": phase if "draft" in start_of.config and phase != "absent" else "deleted"}

    real = start_of.m.asb.unary

    def unary(method, request=None, **options):
        if not method.endswith("ReadEnvironmentSpec"):
            return real(method, request, **options)
        runtime_env.note_clock_offset(0, "date_header")
        if grant is None:
            raise AsbRpcError("not running", status_code=409)
        return {"spec": {"leaseExpiresAt": {"seconds": str(int(grant))}}}

    start_of.m.asb.unary = unary
    start_of.m.service.status = status
    start_of.m.service.execute = Mock(side_effect=BridgeError("offline", code="cloud_env_offline"))


@pytest.mark.parametrize("guest", [False, True], ids=["plain", "guest"])
@pytest.mark.parametrize("phase", ["stopped", "deleted"])
def test_a_container_that_ended_before_the_look_is_settled_at_once(start_of, phase, guest):
    """The reply was lost, the laptop slept past the grant, and the configuration still shows the draft."""
    row = start_of.m.record(start_of.worker)
    if guest and "compute" in row:
        row["compute"]["guest_options"] = {}
        start_of.m._store(start_of.worker, row)
    start_of.made(row["create_at"] + 1 - 36_000)
    start_of.later(36_000)
    ended_before_the_look(start_of, phase, grant=time.time() - 14_400)
    start_of.visit()
    assert start_of.m.record(start_of.worker) is None and not start_of.m.service.execute.called
    assert start_of.discarded() == int(phase == "stopped" or "compute" not in row)


@pytest.mark.parametrize("phase", ["stopped", "deleted"])
def test_an_ended_container_of_another_time_only_frees_the_start(start_of, phase):
    start_of.made(start_of.m.record(start_of.worker)["create_at"] - 50_000)
    start_of.later(36_000)
    ended_before_the_look(start_of, phase, grant=time.time() - 14_400)
    start_of.visit()
    assert start_of.m.record(start_of.worker) is None and not start_of.discarded()


@pytest.mark.parametrize(
    "phase,grant,bound", [("stopped", 7200, 7200), ("stopped", None, 21_600), ("absent", None, 900)]
)
def test_a_stopped_container_is_left_alone_until_it_cannot_come_back(start_of, monkeypatch, phase, grant, bound):
    """The platform can start a stopped container again with all its files. The wait has an end that the user reads."""
    start_of.made(start_of.m.record(start_of.worker)["create_at"] + 1 - 3600)
    start_of.later(3600)
    now = time.time()
    ended_before_the_look(start_of, phase, grant and now + grant)
    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    for passed in (*range(0, bound - 30, 600), bound - 30):  # The timer looks all the time.
        clock[0] = now + passed
        start_of.visit()
        left = start_of.m.record(start_of.worker)
        assert left and not start_of.discarded() and abs(left["create_look"]["due"] - now - bound) < 2, passed
    text = env_access.cleanup_report(left, start_of.worker)["recovery"]
    assert "left alone" in text and lifecycle.clock_text(left["create_look"]["due"]) in text
    assert "start with another name" in text
    clock[0] = now + bound + 5
    start_of.visit()
    assert start_of.m.record(start_of.worker) is None and start_of.discarded() == int(phase == "stopped")


def test_the_time_stopped_counts_only_while_somebody_looks(start_of, monkeypatch):
    """The service names no end, and the PC slept. The container can have run in between, so the time counts anew."""
    start_of.made(start_of.m.record(start_of.worker)["create_at"] + 1 - 3600)
    start_of.later(3600)
    now = time.time()
    ended_before_the_look(start_of, "stopped")
    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    start_of.visit()
    clock[0] = now + 7 * 3600
    start_of.visit()
    left = start_of.m.record(start_of.worker)
    assert left and not start_of.discarded() and abs(left["create_look"]["due"] - clock[0] - 6 * 3600) < 2


def test_a_container_that_came_back_is_looked_into_again(start_of):
    start_of.made(start_of.m.record(start_of.worker)["create_at"] + 1 - 3600)
    start_of.later(3600)
    ended_before_the_look(start_of, "stopped", time.time() + 7200)
    start_of.visit()
    start_of.m.service.status = lambda env, **options: {"phase": "running"}
    asked = inside(start_of.m, late=1)
    start_of.visit()
    left = start_of.m.record(start_of.worker)
    assert asked.called and left["create_look"]["found"] == "in_use" and not start_of.discarded()


def test_the_user_reads_what_was_found_and_what_to_do(lost):
    made(lost, lost.m.record(HANDLE)["create_at"] + 1)
    lost.later()
    inside(lost.m, late=1)
    out, code = lifecycle.command(lost.m, "reap", HANDLE)
    assert code == 1 and "somebody uses, so it is left alone" in out["detail"], out
    assert "End it where it was started, or start with another name and configuration" in out["detail"]
    assert "a container that is left alone" in lost.up()[0]["detail"]
    inside(lost.m, marks=["env-" + "b" * 32])
    out, code = lifecycle.command(lost.m, "reap", HANDLE)
    assert code == 0 and out["state"] == "released" and "lease of another computer" in out["detail"], out
    assert "env-" + "b" * 32 not in json.dumps(out)


def test_an_unused_container_of_this_request_is_ended(start_of):
    start_of.made(start_of.m.record(start_of.worker)["create_at"] + 1 - 3600)
    start_of.later(3600)
    asked = inside(start_of.m)
    for _ in range(3):
        start_of.visit()
    assert start_of.discarded() == 1 and asked.called


@pytest.mark.parametrize("ahead", [3600, -3600])
def test_a_wrong_clock_of_the_pc_does_not_hide_its_own_container(start_of, ahead):
    """The service writes its own time on the container."""
    start_of.made(start_of.m.record(start_of.worker)["create_at"] + 1 - ahead - 7200)
    start_of.later(7200)
    inside(start_of.m)
    runtime_env.note_clock_offset(-ahead, "date_header")
    for call in (start_of.m.service.status, start_of.m.asb.unary):
        call.service_offset = lambda: -ahead  # Each later answer has the same clock.
    for _ in range(3):
        start_of.visit()
    assert start_of.discarded() == 1


def test_a_container_that_was_taken_after_the_look_is_given_up(lost, monkeypatch):
    """The discard fails, and the next try comes an hour later. Somebody can have used the container since then."""
    gone_after_discard(lost, monkeypatch)
    made(lost, lost.m.record(HANDLE)["create_at"] + 1)
    lost.later(900)
    inside(lost.m)
    real = lost.service._call.side_effect

    def call(name, request, **options):
        if name == "DISCARD_ONBOARDING":
            raise BridgeError("no route", code="upstream_unavailable")
        return real(name, request, **options)

    lost.service._call.side_effect = call
    assert lifecycle.command(lost.m, "reap", HANDLE)[1] == 1
    assert lost.calls().count("DISCARD_ONBOARDING") == 1 and lost.m.record(HANDLE)["draft_id"] == "draft"
    clock = time.time()
    monkeypatch.setattr(time, "time", lambda: clock + 3600)
    lost.service._call.side_effect = real
    inside(lost.m, late=1)
    out, code = lifecycle.command(lost.m, "reap", HANDLE)
    assert code == 1 and "somebody uses" in out["detail"], out
    row = lost.m.record(HANDLE)
    assert lost.calls().count("DISCARD_ONBOARDING") == 1 and draft.create_unconfirmed(row) and "draft_id" not in row


@pytest.mark.parametrize("fault", [None, BridgeError("offline", code="cloud_env_offline")])
def test_an_ordinary_draft_is_marked_and_a_failed_mark_costs_nothing(tmp_path, fault):
    from test_w3_c import Compute, FakeBackend

    m = env_access.Environments(tmp_path, FakeBackend(), Compute())
    m.service.execute = Mock(side_effect=fault, return_value={"exit_code": 0, "stdout": ""})
    worker = m.start(draft=True)["worker"]
    ((_, argv), _) = m.service.execute.call_args_list[-1]
    assert argv[-1] == worker and "dot-bridge-cloud-worker/leases" in argv[2]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_the_look_on_linux(tmp_path):
    from dot_bridge import found_container as found

    home, work = tmp_path / "home", tmp_path / "workspace"
    (home / ".local/state").mkdir(parents=True)
    work.mkdir()
    for path in (work, home, home / ".local", home / ".local/state"):
        os.utime(path, (1, 1))

    def run(program, *args):
        env = {**os.environ, "HOME": str(home)}
        done = subprocess.run([*program, *args], env=env, capture_output=True, text=True, check=True)
        return done.stdout

    def look():
        return json.loads(run([sys.executable, "-IB", "-c", found.LOOK], "20", found.LEASES, str(work)))

    assert not look()["marks"] and look()["age"] > 0
    assert look()["late"]  # this test itself runs there
    run(["/bin/sh", "-c", found.MARK, "sh"], HANDLE)
    assert look()["marks"] == [HANDLE]
    os.utime(home / found.LEASES / HANDLE, (1, 1))  # from before a restart of the container
    assert not look()["marks"] and look()["older"] == 1
    (work / "a").mkdir()
    (work / "a/file").write_text("x")
    assert look()["changed"]


def utc(seconds):
    return datetime.fromtimestamp(seconds, UTC).strftime("%H:%M UTC")


UNSEEN = "The start got no answer. A machine may exist that nobody can find. It ends by itself at "


def test_the_refusal_says_what_happens_next_and_when(lost):
    out, code = lost.first
    row = lost.m.record(HANDLE)
    due = lifecycle.clock_text(row["create_at"] + DRAFT_SETTLE_S)
    assert code == 1 and len(lost.creates) == 1 and draft.create_unconfirmed(row)
    end, free = utc(row["create_at"] + DRAFT_SETTLE_S + 6 * 3600), utc(row["create_at"] + DRAFT_SETTLE_S)
    assert f"{UNSEEN}{end} (in 6 h) at the latest. From {free} (in 3 min) on, " in out["detail"], out
    assert f"compute reap {HANDLE} frees its name and its configuration" in out["detail"]
    assert "start again now" not in out["detail"]  # They are held for these minutes.
    out, code = lost.up()  # the same command again makes no second container
    assert code == 1 and out["reason"] == "compute_name_taken" and due in out["detail"] and len(lost.creates) == 1
    assert lifecycle.projection(lost.m.home, HANDLE, row)["condition"] == "unconfirmed"


@pytest.mark.parametrize("way", ["timer", "reap", "sweep", "down", "up"])
def test_a_request_that_made_nothing_frees_name_and_configuration(lost, monkeypatch, way):
    gone_after_discard(lost, monkeypatch)  # `up` starts a second container, which fails here later
    lost.later()
    if way == "timer":
        assert HANDLE in maintenance.Visits(lambda: lost.m).leases()
        assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    elif way == "up":
        assert lost.up()[0]["reason"] != "compute_name_taken" and len(lost.creates) == 2
        return
    else:
        action, handle = {"reap": ("reap", HANDLE), "sweep": ("reap", None), "down": ("down", HANDLE)}[way]
        assert lifecycle.command(lost.m, action, handle)[1] == 0
    assert lost.m.record(HANDLE) is None and lost.lease.slot.release.called
    assert "DISCARD_ONBOARDING" not in lost.calls() and len(lost.creates) == 1


@pytest.mark.parametrize("way", ["reap", "down", "timer"])
def test_who_ends_a_start_without_an_answer_reads_that_a_machine_may_run_unseen(lost, way):
    """The service names no draft for a configuration whose machine runs. So the read is no proof of anything."""
    end = lost.m.record(HANDLE)["create_at"] + DRAFT_SETTLE_S + 6 * 3600
    lost.later(DRAFT_SETTLE_S + 600)
    if way == "timer":
        assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    else:
        out, code = lifecycle.command(lost.m, way, HANDLE)
        assert code == 0 and out["state"] == "released", out
        assert out["detail"] == f"{UNSEEN}{utc(end)} (in 6 h) at the latest. You can start again now."
    assert lost.m.released_status(HANDLE)["unseen_until"] == end
    # The timer can have been first. Then nobody has read it yet.
    assert lifecycle.command(lost.m, "reap", HANDLE)[0]["detail"].startswith(UNSEEN)
    assert not env_access.doctor_cleanup(lost.m.home, None)["pending"]
    lost.later(DRAFT_SETTLE_S + 6 * 3600 + 60)
    assert not lifecycle.command(lost.m, "reap", HANDLE)[0].get("detail")
    (lost.m.path.parent / "released" / HANDLE).write_text("{")
    assert lifecycle.command(lost.m, "reap", HANDLE)[1] == 0


def test_a_request_that_never_left_this_pc_says_nothing_of_a_machine(start):  # noqa: F811
    away = AsbRpcError("The service is not reachable.")
    away.__cause__ = httpx.ConnectError("no route")
    start.faults["create"] = [away] * 20
    args = dict(config_name=NAME, name="dev", plain=True, ttl="2h", route="auto", output=None, keep=None, resume=None)
    out, code = admission.launch(start.m, SimpleNamespace(**args))
    assert code == 1 and "may exist" not in out["detail"], out
    assert not any(draft.create_unconfirmed(row) for row in start.m.records().values())


@pytest.mark.parametrize("way", ["timer", "reap", "down"])
def test_a_container_of_this_request_is_ended(lost, monkeypatch, way):
    gone_after_discard(lost, monkeypatch)
    made(lost, lost.m.record(HANDLE)["create_at"] + 0.001)
    lost.m._store(HANDLE, {**lost.m.record(HANDLE), "create_ended_at": lost.m.record(HANDLE)["create_at"] + 5})
    lost.later(900)
    if way == "timer":
        assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    else:
        assert lifecycle.command(lost.m, way, HANDLE)[1] == 0
    discarded = [c.args[1] for c in lost.service._call.call_args_list if c.args[0] == "DISCARD_ONBOARDING"]
    assert [d["draft_id"] for d in discarded] == ["draft"] and lost.m.record(HANDLE) is None


@pytest.mark.parametrize("offset", [-60, DRAFT_SETTLE_S + 30, None], ids=["before", "after", "no time"])
def test_a_container_of_somebody_else_is_never_touched(lost, offset):
    made(lost, lost.m.record(HANDLE)["create_at"] + (offset or 0), "other", "foreign")
    if offset is None:
        del lost.lease.cfg["draft"]["created_at"]
    lost.later()
    with pytest.raises(BridgeError) as open_:
        lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    assert open_.value.details["reason"] == "create_unconfirmed"
    row = lost.m.record(HANDLE)
    assert draft.create_unconfirmed(row) and "DISCARD_ONBOARDING" not in lost.calls()
    lost.lease.cfg.pop("draft")  # it has ended: now nothing of ours can be there
    assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE)) and lost.m.record(HANDLE) is None


def test_nothing_is_decided_before_the_service_can_know(lost):
    reads = lost.service.read.call_count
    out, code = lifecycle.command(lost.m, "reap", HANDLE)
    assert code == 1 and out["reason"] == "cleanup_pending" and UNSEEN in out["detail"], out
    assert lost.service.read.call_count == reads and draft.create_unconfirmed(lost.m.record(HANDLE))


@pytest.mark.parametrize("way", ["timer", "reap"])
def test_a_start_that_was_killed_during_the_request_is_settled_too(lost, way):
    row = {**lost.m.record(HANDLE), "state": "starting"}
    row.pop("create_ended_at")
    lost.m._store(HANDLE, row)
    lost.later()
    if way == "timer":
        assert lost.m._check_lease(HANDLE, lost.m.record(HANDLE))
    else:
        assert lifecycle.command(lost.m, "reap", HANDLE)[1] == 0
    assert lost.m.record(HANDLE) is None


def test_a_running_start_is_left_alone(lost):
    """The creator holds the lock of the lease while its request runs."""
    row = {**lost.m.record(HANDLE), "state": "starting"}
    lost.m._store(HANDLE, row)
    lost.later()
    with lost.m._operation(HANDLE):
        from filelock import Timeout

        with pytest.raises(Timeout):
            lost.m._check_lease(HANDLE, lost.m.record(HANDLE), wait=0.1)
    assert lost.m.record(HANDLE)["state"] == "starting"


def test_another_start_says_that_the_first_one_is_still_open(lost, monkeypatch):
    from dot_bridge import compute_configurations as configurations

    said = []
    monkeypatch.setattr(configurations, "candidates", lambda manager, name, blocked: (["dot-bridge compute 2"], 2))
    configurations.allocate(lost.m, lambda name: name, name=NAME, named=False, adding=False, say=said.append)
    assert "did not confirm an earlier start" in said[0] and HANDLE not in said[0]


def test_a_start_that_still_waits_for_its_reply_is_not_called_lost(lost, monkeypatch):
    """Two `compute up` at once: the record of the first one looks like a lost reply while its request runs."""
    from dot_bridge import compute_configurations as configurations

    row = {**lost.m.record(HANDLE), "state": "starting"}
    row.pop("create_ended_at")
    lost.m._store(HANDLE, row)
    said = []
    monkeypatch.setattr(configurations, "candidates", lambda manager, name, blocked: (["dot-bridge compute 2"], 2))
    configurations.allocate(lost.m, lambda name: name, name=NAME, named=False, adding=False, say=said.append)
    assert not said and lifecycle.projection(lost.m.home, HANDLE, row)["condition"] != "unconfirmed"
    assert "did not confirm" not in lost.up()[0]["detail"]
    assert lifecycle.command(lost.m, "reap", None)[1] == 0 and lost.m.record(HANDLE)
    lost.later()  # its process was killed
    assert lifecycle.projection(lost.m.home, HANDLE, row)["condition"] == "unconfirmed"
