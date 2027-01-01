# SPDX-License-Identifier: 0BSD
"""Programs of 0.2.4 that stay open after an update check each lease every 30 s. They do not know the guest kit of a
later version, take that for a refusal, delete the proof and the tickets and raise the revision of the admission."""

import time

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import machine  # noqa: F401
from test_steady_start import first, stored  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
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
    member["refusal"] = {"revision": member["admission_revision"], "reason": admission.reason_of(exc), "at": time.time()}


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
        stored(first, patch, refuse)
        assert first.up()[1] == 1
    row = first.m.record(HANDLE)
    member = row["compute"]
    assert member["admission"] == "certifying"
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


@pytest.mark.parametrize("what", ["up still waits", "refused", "another check failed", "restarted"])
def test_the_timer_leaves_every_other_start_alone(first, what):  # noqa: F811
    left_certifying(first, 1 if what == "up still waits" else 3)
    row = first.m.record(HANDLE)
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


def test_a_refusal_of_this_version_leaves_its_reason_and_an_unknown_kit_does_not(lease):  # noqa: F811
    from test_compute_routes import admitted_row

    for reason, noted in (("guest_kit_changed", False), ("guest_listener_changed", True)):
        row = admitted_row(lease, guest_options={})
        row["compute"].pop("refusal", None)
        exc = BridgeError("refused", code="environment_unverified", details={"reason": reason})
        before = row["compute"].get("admission_revision", 0)
        admission.record_failure(lease.m, HANDLE, row, exc)
        saved = lease.m.record(HANDLE)["compute"]
        assert saved["admission_revision"] == before + 1 and ("refusal" in saved) is noted
    assert saved["refusal"]["reason"] == reason and saved["refusal"]["revision"] == before + 1
