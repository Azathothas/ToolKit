# SPDX-License-Identifier: 0BSD
"""Programs of 0.2.4 that stay open after an update check each lease every 30 s. They do not know the guest kit of a
later version, take that for a refusal, delete the proof and the tickets and raise the revision of the admission."""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import history
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_guest_reboot import Guest
from test_lease_repair import machine  # noqa: F401
from test_steady_start import first, stored  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_guest as guest
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance, compute_record, env_access
from dot_bridge.errors import BridgeError


def visit_of_024(row):
    """What 0.2.4 stored in the record of a 0.2.5 guest (measured 1 January 2027): it names no reason."""
    member = row["compute"]
    for key in ("proof", "tickets"):
        member.pop(key, None)
    member["admission_revision"] = member.get("admission_revision", 0) + 1


@pytest.mark.parametrize("late", [False, True], ids=["in the wait", "before the store"])
@pytest.mark.parametrize("visits", [1, 3])
def test_a_first_start_goes_on_after_visits_of_an_older_program(first, monkeypatch, late, visits):  # noqa: F811
    left = stored(first, monkeypatch, visit_of_024, late=late)
    if late:  # One more at each new proof.
        left *= visits
    out, code = first.up()
    assert not left and code == 0 and out["state"] == "ready" and first.passes == 1, out
    saved = first.m.record(HANDLE)["compute"]
    assert saved["admission"] == "admitted" and saved["admission_revision"] == (visits if late else 1)
    assert saved["proof"]["live"] and saved["proof"]["admission_revision"] == saved["admission_revision"]


def test_after_such_a_visit_the_machine_is_proven_again_before_anybody_logs_in(first, monkeypatch):  # noqa: F811
    """The checks stand, but the last word has a new proof: here the machine is another one by then."""

    def visit(row):
        visit_of_024(row)
        first.seen.update(boot_id="boot-2", workspace="cd" * 16)

    left = stored(first, monkeypatch, visit)
    out, code = first.up()
    assert not left and code == 1 and out["state"] != "ready", out
    saved = first.m.record(HANDLE)["compute"]
    assert saved["admission"] != "admitted" and "admitted_at" not in saved and "proof" not in saved


def refuse(row, reason="wrong_client_key_accepted"):
    exc = BridgeError("The portal accepted another key.", code="environment_unverified", details={"reason": reason})
    member = row["compute"]
    member["admission_revision"] = member.get("admission_revision", 0) + 1
    member["refusal"] = {
        "revision": member["admission_revision"],
        "reason": admission.reason_of(exc),
        "at": time.time(),
    }


@pytest.mark.parametrize(
    "change",
    [
        refuse,
        lambda row: (refuse(row), visit_of_024(row)),
        lambda row: (visit_of_024(row), row["compute"].update(restart={"at": time.time()})),
        lambda row: (visit_of_024(row), row["compute"].update(guest_kit="f" * 64)),
        lambda row: (visit_of_024(row), row["compute"].update(guest_stopped=True)),
        lambda row: (visit_of_024(row), row["compute"].update(uml_identity={"machine_id": "f" * 32})),
        lambda row: (visit_of_024(row), row.update(environment_id="another-machine")),
        lambda row: (visit_of_024(row), row.update(state="cleanup_pending")),
        lambda row: (visit_of_024(row), row["compute"].update(checks_completed_at=time.time() + 1)),
        lambda row: (visit_of_024(row), row["compute"]["checks"]["R7"].update(ok=False)),
    ],
    ids=[
        "refused by this version",
        "refused by this version and visited",
        "restarted",
        "another kit",
        "stopped",
        "another guest",
        "another machine",
        "closed",
        "a second up",
        "a second up that failed",
    ],
)
def test_a_start_is_refused_where_the_admission_really_changed(first, monkeypatch, change):  # noqa: F811
    monkeypatch.setattr(lifecycle, "ROW_CHANGE_TRIES", 2)
    left = stored(first, monkeypatch, change)
    out, code = first.up()
    assert not left and code == 1 and out["state"] != "ready", out
    assert (first.m.record(HANDLE)["compute"]).get("admission") != "admitted"


def test_the_refusal_names_the_command_that_helps_before_the_end_of_the_machine(first, monkeypatch):  # noqa: F811
    stored(first, monkeypatch, refuse)
    out, code = first.up()
    assert code == 1 and out["cause"] == "admission_changed" and out["error_class"] == "transient", out
    assert out["next_argv"][-3:] == ["up", "--resume", HANDLE]
    helps, ends = (out["detail"].index(f"compute {word} ") for word in ("up --resume", "down"))
    assert helps < ends and "retry the same command" not in out["detail"]
    out, code = first.up()
    assert code == 0 and out["state"] == "ready", out


def left_certifying(first, minutes):  # noqa: F811
    """`up` ended after its checks, and its state is still `certifying`, as 0.2.5 leaves it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(admission, "usable", lambda *args: None)  # 0.2.5 had no early admission to close on refusal.
        stored(first, patch, refuse)
        assert first.up()[1] == 1
    row = first.m.record(HANDLE)
    member = row["compute"]
    assert member["admission"] in ("certifying", "incomplete")
    member["admission"] = "certifying"
    del member["refusal"]
    member["checks_completed_at"] = time.time() - 60 * minutes
    first.m._store(HANDLE, row)
    return member


@pytest.mark.parametrize("killed", [False, True])
def test_the_timer_finishes_a_start_that_stayed_certifying(first, killed):  # noqa: F811
    member = left_certifying(first, 3)
    if killed:  # The ticket of its pass is still there.
        row = first.m.record(HANDLE)
        admission.issue(row["compute"], "certify")
        first.m._store(HANDLE, row)
    first.visit()
    member = first.m.record(HANDLE)["compute"]
    assert member["admission"] == "admitted" and member["admitted_at"] and first.passes == 1


@pytest.mark.parametrize(
    "what, early",
    [
        ("up still waits", False),
        *((w, e) for w in ("refused", "another check failed", "restarted") for e in (False, True)),
    ],
)
def test_the_timer_leaves_every_other_start_alone(first, what, early):  # noqa: F811
    """`early`: a login could use the machine before the checks were complete, and then the timer does not wait."""
    left_certifying(first, 1 if what == "up still waits" else 3)
    row = first.m.record(HANDLE)
    if early:
        member = row["compute"]
        member.update(usable_at=member["checks_completed_at"] - 5, usable_revision=member.get("admission_revision", 0))
    if what == "refused":
        refuse(row)
    elif what == "another check failed":
        row["compute"]["checks"]["R7"]["ok"] = False
    first.m._store(HANDLE, row)
    if what == "restarted":
        first.restart("boot-2")
    for _ in range(2):
        try:
            first.visit()
        except BridgeError:
            pass
    member = first.m.record(HANDLE)["compute"]
    assert member["admission"] != "admitted" and "admitted_at" not in member


def test_status_calls_no_start_unfinished_while_its_pass_runs(first):  # noqa: F811
    left_certifying(first, 3)
    row = first.m.record(HANDLE)
    assert admission.unfinished(row, "box")
    admission.issue(row["compute"], "certify")
    assert admission.unfinished(row, "box") is None


@pytest.mark.parametrize("reason", ["guest_kit_changed", "guest_listener_changed"])
def test_a_refusal_of_this_version_leaves_its_reason(lease, reason):  # noqa: F811
    from test_compute_routes import admitted_row

    row = admitted_row(lease, guest_options={})
    exc = BridgeError("refused", code="environment_unverified", details={"reason": reason})
    admission.record_failure(lease.m, HANDLE, row, exc)
    saved = lease.m.record(HANDLE)["compute"]
    assert saved["admission_revision"] == 1
    assert (saved["refusal"]["reason"], saved["refusal"]["revision"]) == (reason, 1)


def test_a_replaced_machine_is_called_replaced_also_after_a_foreign_visit(first, monkeypatch):  # noqa: F811
    def replaced(row):
        visit_of_024(row)
        row["compute"]["replaced"] = {"at": time.time(), "changed": ["host_key"]}

    left = stored(first, monkeypatch, replaced)
    out, code = first.up()
    assert not left and code == 1 and out["next_argv"][-2:] == ["down", HANDLE], out
    assert out["reason"] == "environment_replaced" and out.get("cause") != "admission_changed"


# --- a lease timer of an older version -------------------------------------------------------------------------------


@pytest.fixture
def running_guest(lease, monkeypatch):  # noqa: F811
    return Guest(lease, monkeypatch)


@pytest.fixture
def old_timer(running_guest, monkeypatch):
    """A guest before its first admission. The timer of 0.2.4 holds the lock of this home."""
    f = running_guest
    row = f.m.record(HANDLE)
    row["compute"].update(admission="allocating", checks={}, routes={}, checks_completed_at=0, timer={})
    for key in ("proof", "admitted_at", "checkpoint", "checkpoint_required"):
        row["compute"].pop(key, None)
    f.m._store(HANDLE, row)
    f.takes = 0
    f.up = lambda: admission.launch(f.m, SimpleNamespace(resume=HANDLE, config_name=None, progress=lambda text: None))
    for name in ("HAND_OVER_S", "SUCCESSOR_S", "PASS_S"):
        monkeypatch.setattr(compute_maintenance, name, 0)
    lock = compute_maintenance.timer_lock(f.m.home)
    f.timer = dict(schema=2, version="0.2.4", build="old")
    with lock:
        f.held = lambda: compute_record.noted(lock.lock_file, "lease timer", **f.timer)
        with f.held():
            yield f


def refused_visit(manager, worker, timer):
    row = manager.record(worker)
    visit_of_024(row)
    manager._store(worker, row)
    return row


@pytest.mark.parametrize("version", ["0.2.7", "0.2.9"])
def test_a_timer_that_knows_the_kit_is_waited_for_whoever_started_it(old_timer, monkeypatch, version):
    """Of another installation, or of a newer release than an app that is still open."""
    old_timer.timer["version"] = version

    def tick(manager, worker, timer):
        row = manager.record(worker)
        row["compute"]["timer"] = {"last_tick": admission.time.time()}
        manager._store(worker, row)
        return row

    monkeypatch.setattr(admission, "wait_for_timer", tick)
    with old_timer.held():
        out, code = old_timer.up()
    assert code == 0 and out["state"] == "ready" and old_timer.passes == 1, out


@pytest.mark.parametrize("version", ["0.2.4", "0.2.5", "0.2.7"])
def test_a_check_that_failed_is_not_hidden_behind_the_timer(old_timer, monkeypatch, version):
    old_timer.timer["version"] = version
    monkeypatch.setattr(compute_maintenance, "before_purchase", lambda *a, **k: None)
    monkeypatch.setattr(admission, "wait_for_timer", refused_visit)
    old_timer.broken = 9  # No pass of the portal is good.
    with old_timer.held():
        out, code = old_timer.up()
    assert code == 1 and "R2" in out["detail"] and out.get("cause") != "lease_timer_incompatible", out
    assert "autostart stop" not in out["detail"]


def test_the_first_release_with_our_kit_is_named(tmp_path):
    """After a change of the kit, KIT_SINCE is the next release. Else a start trusts a timer that refuses its guest."""
    name = "src/dot_bridge/compute_guest.py"
    for tag in ("dot-bridge-v0.2.3", "dot-bridge-v0.2.4", "dot-bridge-v0.2.5"):
        text = (history.unpack(tmp_path / tag, tag, name) / name).read_text(encoding="utf8")
        known = re.search(r'^KIT_DIGEST = "(\w+)"', text, re.M)[1] == guest.KIT_DIGEST
        assert known is (tuple(map(int, tag.rpartition("v")[2].split("."))) >= guest.KIT_SINCE), tag


def test_up_resume_beside_an_older_timer_names_it_before_it_checks_anything(old_timer):
    out, code = old_timer.up()
    assert code == 1 and out["cause"] == "lease_timer_incompatible" and old_timer.passes == 0, out
    assert "has not handed this profile to" in out["detail"] and "did not begin" in out["detail"]
    assert f"process {os.getpid()}" in out["detail"] and out["next_argv"][-3:] == ["compute", "autostart", "stop"]


def test_a_start_that_an_older_timer_refuses_says_who_and_what_to_do(old_timer, monkeypatch):
    """That timer came while the checks ran, so the look before them found none (seen live on 1 January)."""

    monkeypatch.setattr(compute_maintenance, "before_purchase", lambda *a, **k: None)
    monkeypatch.setattr(admission, "wait_for_timer", refused_visit)
    out, code = old_timer.up()
    assert code == 1 and out["cause"] == "lease_timer_incompatible", out
    assert f"(process {os.getpid()}) runs dot_bridge 0.2.4" in out["detail"] and "autostart stop" in out["detail"]
    assert out["detail"].index(f"up --resume {HANDLE}") < out["detail"].index("compute down")
    assert out["next_argv"][-3:] == ["compute", "autostart", "stop"]
    assert old_timer.m.record(HANDLE)["compute"]["admission"] == "incomplete"  # The next timer finishes it.


def test_our_own_timer_is_in_nobodys_way(tmp_path, monkeypatch):
    from dot_bridge import __version__, distribution

    monkeypatch.setattr(distribution, "running_build", lambda: "ours")
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    assert compute_maintenance.in_the_way(tmp_path, "box") is None
    lock = compute_maintenance.timer_lock(tmp_path)
    with lock, compute_record.noted(lock.lock_file, "lease timer", schema=2, version=__version__, build="ours"):
        assert compute_maintenance.in_the_way(tmp_path, "box") is None


# --- a kit that this version does not know -----------------------------------------------------------------------

ANOTHER, UNCONFIRMED = 78, 79  # compute_guest.KIT_ANOTHER_EXIT and KIT_UNCONFIRMED_EXIT
NEWER_FILES = {"guest_up.py": b"def main(receipt): print('{}')", "one_more_file.py": b"new"}


def verify(tmp_path, noted, kits=("a" * 64,), files=("guest_up.py",)):
    """The real check on the machine, with the files of a later version in the kit folder."""
    root = tmp_path / HANDLE / "kit"
    root.mkdir(parents=True, exist_ok=True)
    for name, body in NEWER_FILES.items():
        (root / name).write_bytes(body)
        (root / name).chmod(0o600)
    code = guest.VERIFY.replace('Path("/workspace")', f"Path({str(tmp_path)!r})")
    asked = json.dumps({"files": files, "kits": kits, "noted": noted})
    return subprocess.run([sys.executable, "-IB", "-c", code, HANDLE, asked, "ident"], capture_output=True, text=True)


def newer_kit():
    return guest.kit_digest({name: hashlib.sha256(body).hexdigest() for name, body in NEWER_FILES.items()})


@pytest.mark.skipif(os.name != "posix", reason="it runs on the machine")
def test_the_kit_that_this_pc_wrote_down_is_no_changed_guest(tmp_path):
    noted = {"kit": newer_kit(), "files": list(NEWER_FILES)}
    assert verify(tmp_path, noted).returncode == ANOTHER
    assert verify(tmp_path, {**noted, "kit": "unconfirmed"}).returncode == UNCONFIRMED
    for other in ({**noted, "kit": "b" * 64}, {**noted, "files": ["guest_up.py"]}, {**noted, "files": ["gone"]}, {}):
        assert verify(tmp_path, other).returncode == guest.KIT_CHANGED_EXIT, other
    names = {"../kit/guest_up.py": NEWER_FILES["guest_up.py"]}  # Right in every other way, but outside its folder.
    escaped = guest.kit_digest({name: hashlib.sha256(body).hexdigest() for name, body in names.items()})
    assert verify(tmp_path, {"kit": escaped, "files": list(names)}).returncode == guest.KIT_CHANGED_EXIT
    known = guest.kit_digest({"guest_up.py": hashlib.sha256(NEWER_FILES["guest_up.py"]).hexdigest()})
    assert verify(tmp_path, {"kit": "unconfirmed", "files": []}, kits=(known,)).returncode == 0


def of_newer(f, kit="e" * 64, status=ANOTHER):
    """A newer program put its kit into the guest, and its timer has proven it two minutes ago."""
    row = f.m.record(HANDLE)
    row["compute"].update(guest_kit=kit, guest_kit_files=["guest_up.py", "one_more_file.py"])
    for clock in ("wall", "mono"):
        row["compute"]["proof"][clock] -= 130
    f.m._store(HANDLE, row)
    answer, f.asked = f.execute, []

    def execute(env_id, argv, **options):
        f.asked.append(argv)
        if argv[3:4] == [guest.VERIFY]:
            return {"exit_code": status, "stdout": "", "stderr": "unknown kit"}
        return answer(env_id, argv, **options)

    f.m.service.execute.side_effect = execute
    return f.member


def kept(f, before):
    after = f.member
    return all(after.get(key) == before.get(key) for key in ("proof", "tickets", "admission", "admission_revision"))


def test_an_open_app_leaves_the_guest_of_a_newer_version_alone(running_guest, monkeypatch):
    before, locks = of_newer(running_guest), []
    operation = running_guest.m._operation
    monkeypatch.setattr(running_guest.m, "_operation", lambda worker: locks.append(worker) or operation(worker))
    for task in env_access.ManagedRecovery(running_guest.m, threading.Event()).tick():
        task.join(30)
    assert not locks and kept(running_guest, before) and not running_guest.asked
    monkeypatch.undo()
    shown, _ = lifecycle.command(running_guest.m, "status", HANDLE)
    assert "Looked after by a newer version of dot_bridge on this PC" in shown["warning"]


@pytest.mark.parametrize(
    ("kit", "status"),
    [("e" * 64, ANOTHER), ("unconfirmed", UNCONFIRMED)],
    ids=["newer", "unconfirmed"],
)
def test_a_timer_that_does_not_know_the_kit_deletes_nothing(running_guest, monkeypatch, kit, status):
    before = of_newer(running_guest, kit, status)
    monkeypatch.setattr(compute_record, "in_timer", True)
    for _ in range(2):
        running_guest.visit()
    assert running_guest.noted and kept(running_guest, before)
    assert all(argv[6] != "restart" for argv in running_guest.asked if argv[3:4] == [guest.VERIFY])
    assert running_guest.passes == 0


def test_a_repair_that_a_newer_program_waits_for_stays_noted(running_guest, monkeypatch):
    of_newer(running_guest)
    row = running_guest.m.record(HANDLE)
    row["compute"]["guest_repair_pending"] = True
    running_guest.m._store(HANDLE, row)
    monkeypatch.setattr(compute_record, "in_timer", True)
    running_guest.visit()
    assert running_guest.noted and running_guest.member["guest_repair_pending"] is True


def test_a_guest_that_was_really_changed_is_still_refused(running_guest, monkeypatch):
    before = of_newer(running_guest, guest.KIT_DIGEST, guest.KIT_CHANGED_EXIT)
    running_guest.visit()
    after = running_guest.member
    assert "proof" not in after and after["admission_revision"] == before.get("admission_revision", 0) + 1


def test_a_login_of_an_older_program_goes_on_with_the_proof_of_the_newer_one(running_guest):
    row = of_newer(running_guest) and running_guest.m.record(HANDLE)
    exc = BridgeError("unknown", code="environment_unverified", details={"reason": "guest_kit_of_another_version"})
    evidence = admission.AdmissionEvidence.failed(row["compute"], exc)
    assert evidence.for_session(running_guest.m, HANDLE, row)
    row["compute"]["proof"]["wall"] -= admission.PROOF_WINDOW_S
    with pytest.raises(BridgeError, match="unknown"):
        evidence.for_session(running_guest.m, HANDLE, row)


def test_staging_under_a_guest_of_a_newer_version_keeps_what_was_written_down(running_guest, monkeypatch):
    before = of_newer(running_guest)
    monkeypatch.setattr(guest, "look_at_image", lambda *a, **k: ("f" * 64, None))
    monkeypatch.setattr(guest, "packed_kit", lambda *a: "kit")
    running_guest.m.service.execute.side_effect = lambda *a, **k: {"exit_code": 76, "stdout": "", "stderr": "unknown"}
    with pytest.raises(BridgeError, match="Looked after by a newer version") as refused:
        guest.stage_inputs(running_guest.m, HANDLE, running_guest.m.record(HANDLE), "podnet")
    assert admission.not_ours(refused.value) and running_guest.member["guest_kit"] == before["guest_kit"]


def test_a_newer_guest_that_was_really_changed_is_not_called_well_looked_after(running_guest):
    of_newer(running_guest, status=guest.KIT_CHANGED_EXIT)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(compute_record, "in_timer", True)
        running_guest.visit()
    row = running_guest.m.record(HANDLE)
    assert "proof" not in row["compute"] and not guest.of_another_version(row["compute"])
    shown, _ = lifecycle.command(running_guest.m, "status", HANDLE)
    assert "newer version" not in (shown.get("warning") or "")
    row["compute"]["admission_revision"] += 1  # The newer program worked on it since.
    assert guest.of_another_version(row["compute"])


def test_a_machine_of_a_newer_version_that_ended_gives_its_name_free(lease):  # noqa: F811
    from test_compute_routes import admitted_row

    admitted_row(lease, clock=time.time() - 9100, guest_options={}, guest_kit="e" * 64)
    lease.m.service.status.return_value = {"phase": "deleted"}
    lease.m._check_lease(HANDLE, lease.m.record(HANDLE))
    assert lease.m.record(HANDLE)  # An open app leaves it alone.
    env_access.free_ended(lease.m, only=HANDLE)
    assert lease.m.record(HANDLE) is None


def test_the_machine_is_asked_with_what_this_pc_wrote_down(running_guest):
    """Else the check on the machine cannot tell a newer kit from a changed guest."""
    of_newer(running_guest)
    with pytest.raises(BridgeError):
        guest.control(running_guest.m, HANDLE, running_guest.m.record(HANDLE), "ident")
    asked = next(json.loads(argv[5]) for argv in running_guest.asked if argv[3:4] == [guest.VERIFY])
    assert asked["noted"] == {"kit": "e" * 64, "files": ["guest_up.py", "one_more_file.py"]}


@pytest.mark.parametrize("newer", [True, False])
def test_staging_writes_down_the_kit_and_its_files(running_guest, monkeypatch, newer):
    monkeypatch.setattr(guest, "look_at_image", lambda *a, **k: ("f" * 64, None))
    monkeypatch.setattr(guest, "packed_kit", lambda *a: "kit")
    running_guest.m.service.execute.side_effect = lambda *a, **k: {"exit_code": 0, "stdout": "f" * 64 + " " + "c" * 64}
    guest.stage_inputs(running_guest.m, HANDLE, running_guest.m.record(HANDLE), "podnet")
    member = running_guest.member
    assert member["guest_kit"] == "c" * 64 and member["guest_kit_files"] == list(guest.FILES)
    row = running_guest.m.record(HANDLE)
    row["compute"]["guest_kit"] = "e" * 64 if newer else guest.PREVIOUS_KITS[0]
    running_guest.m.service.execute.side_effect = lambda *a, **k: {"exit_code": 76, "stdout": "", "stderr": "unknown"}
    with pytest.raises(BridgeError) as refused:
        guest.stage_inputs(running_guest.m, HANDLE, row, "podnet")
    wanted = "guest_kit_of_another_version" if newer else "guest_kit_changed"
    assert refused.value.details["reason"] == wanted


def test_an_app_still_ends_a_machine_that_its_owner_ends(running_guest):
    """`down` leaves a request if it cannot store the state. Any program that sees it goes on with the end."""
    of_newer(running_guest)
    assert env_access.newer_looks_after(running_guest.m, HANDLE)
    running_guest.m._stop_request(HANDLE).touch()
    assert not env_access.newer_looks_after(running_guest.m, HANDLE)


@pytest.mark.parametrize("ours_first", [True, False])
def test_the_note_of_a_refusal_survives_two_writers(lease, ours_first):  # noqa: F811
    """A visit has the record for minutes and stores it over what others wrote."""
    from test_compute_routes import admitted_row

    def noted(row, revision):
        row["compute"]["admission_revision"] = revision
        row["compute"]["refusal"] = {"revision": revision, "reason": f"r{revision}", "at": float(revision)}

    row = admitted_row(lease)
    noted(row, 1)
    lease.m._store(HANDLE, row)
    slow, quick = lease.m.record(HANDLE), lease.m.record(HANDLE)
    noted(quick, 2 if ours_first else 3)
    lease.m._store(HANDLE, quick)
    noted(slow, 3 if ours_first else 2)
    lease.m._store(HANDLE, slow)
    saved = lease.m.record(HANDLE)["compute"]
    assert saved["refusal"]["revision"] == saved["admission_revision"] == 3


def test_known_kits_belong_to_no_newer_version():
    member = {"guest_options": {}, "publication": {}}
    assert not any(guest.of_another_version({**member, "guest_kit": kit}) for kit in guest.known_kits({}))
    assert not any(guest.of_another_version({**member, "guest_kit": kit}) for kit in (None, "unconfirmed"))
    assert not guest.of_another_version({"guest_kit": "e" * 64}) and guest.of_another_version(
        {**member, "guest_kit": "e" * 64}
    )


@pytest.mark.parametrize("tag", ["dot-bridge-v0.2.4", "dot-bridge-v0.2.5"])
def test_earlier_versions_read_and_keep_the_new_fields(running_guest, tmp_path_factory, tag):
    row = running_guest.m.record(HANDLE)
    refuse(row)
    row["compute"]["guest_kit_files"] = list(guest.FILES)
    running_guest.m._store(HANDLE, row)
    before = running_guest.member
    source = history.unpack(tmp_path_factory.mktemp(tag), tag, "src/dot_bridge") / "src"
    code = """
import json, sys
from pathlib import Path
from dot_bridge import compute_draft, compute_lifecycle
from dot_bridge.env_access import Environments
manager, errors = Environments(Path(sys.argv[1]), None, None), {}
row = manager.records(errors=errors)[sys.argv[2]]
shown = compute_lifecycle.projection(manager.home, sys.argv[2], row)
row["compute"]["unsaved_attempt"] = 1
manager._store(sys.argv[2], row)
print(json.dumps([errors, compute_draft.other_build(row), shown["condition"]]))
"""
    done = subprocess.run(
        [sys.executable, "-c", code, str(running_guest.m.home), HANDLE],
        env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0 and json.loads(done.stdout)[:2] == [{}, False], done
    after = running_guest.member
    assert after.pop("unsaved_attempt") == 1 and after == before


@pytest.mark.skipif(os.name != "posix", reason="the verifier runs on Linux")
def test_previous_verifier_leaves_a_staged_kit_with_one_more_file_alone(running_guest, monkeypatch, tmp_path):
    from importlib.util import module_from_spec, spec_from_file_location

    path = "src/dot_bridge/compute_guest.py"
    source = history.unpack(tmp_path / "previous", "8d1ba88f1", path, "src/dot_bridge/guest_kit") / path
    spec = spec_from_file_location("dot_bridge.previous_guest", source)
    previous = module_from_spec(spec)
    spec.loader.exec_module(previous)
    files = {name: (previous.KIT / name).read_bytes() for name in previous.FILES}
    files["additional.py"] = b""
    digest = guest.kit_digest({name: hashlib.sha256(body).hexdigest() for name, body in files.items()})
    root = tmp_path / HANDLE / "kit"
    root.mkdir(parents=True)
    for name, body in files.items():
        (root / name).write_bytes(body)
        (root / name).chmod(0o600)
    monkeypatch.setattr(guest, "FILES", tuple(files))
    monkeypatch.setattr(guest, "read_kit", lambda: (files, "stage"))
    monkeypatch.setattr(guest, "look_at_image", lambda *a: ("f" * 64, None))
    monkeypatch.setattr(guest, "packed_kit", lambda *a: "kit")
    monkeypatch.setattr(guest, "execute", lambda *a: "f" * 64 + " " + digest)
    guest.stage_inputs(running_guest.m, HANDLE, running_guest.m.record(HANDLE), "podnet")
    member = running_guest.member
    asked = json.dumps(
        dict(files=previous.FILES, kits=previous.known_kits(member), noted=previous.kit_on_record(member))
    )
    code = previous.VERIFY.replace('Path("/workspace")', f"Path({str(tmp_path)!r})")
    result = subprocess.run([sys.executable, "-IB", "-c", code, HANDLE, asked, "ident"], capture_output=True)
    assert result.returncode == previous.KIT_ANOTHER_EXIT, result.stderr
    assert previous.of_another_version(member)
