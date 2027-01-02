# SPDX-License-Identifier: 0BSD
"""`up --resume` of a lease that logins use: the timer goes on with its visits, and it measures the machine."""

import ast
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_guest_reboot import Guest
from test_compute_routes import args_for
from test_machine_report import SEEN

from dot_bridge import compute_admission as admission
from dot_bridge import compute_fitness, compute_guest, compute_lifecycle, compute_maintenance, compute_record
from dot_bridge import compute_session as session

SOURCE = Path(admission.__file__).parent


@pytest.fixture
def guest(lease, monkeypatch):  # noqa: F811
    """Admitted, and a login has just seen that it restarted. Every measurement of the timer is due."""
    f = Guest(lease, monkeypatch)
    f.takes = 0
    row = f.m.record(HANDLE)
    row["compute"]["restart"] = {"at": f.now - 60, "reason": "restarted"}
    row["compute"]["checkpoint"]["verified_at"] = f.now - 900
    f.m._store(HANDLE, row)
    answer = f.execute
    failed = [[age, [["503", 5100], ["503", 5100]]] for age in (150, 100, 50, 10)]
    seen = {**SEEN, "boot": "b", "probes": failed, "probe_ids": [10, 60, 110, 150]}
    seen["download"] = [5, {"bytes": 1000, "seconds": 60, "state": "body_timeout", "code": "200"}]

    def execute(env_id, argv, **options):
        if any("memory_bytes" in str(word) for word in argv):
            return {"exit_code": 0, "stdout": json.dumps(seen)}
        return answer(env_id, argv, **options)

    def direct(manager, row, argv, **options):
        return execute(None, argv, **options)

    f.m.service.execute.side_effect = execute
    monkeypatch.setattr(compute_guest, "direct", direct)
    f.changed = set()

    def visit(*args):
        """The real visit and the real comparison, as the process of the timer makes them."""
        before = f.m.record(HANDLE)
        with monkeypatch.context() as patch:
            patch.setattr(compute_record, "in_timer", True)
            patch.setattr(compute_maintenance, "_in_timer", True)
            f.visit()
            compute_fitness.assess(f.m, f.m.records(), now=time.time())
        f.note(before)
        return f.m.record(HANDLE)

    def note(before):
        old, new = before["compute"], f.member
        f.changed |= {key for key in {*old, *new} if old.get(key) != new.get(key)}

    f.timer, f.note = visit, note
    f.up = lambda: admission.launch(f.m, SimpleNamespace(resume=HANDLE, config_name=None, progress=lambda text: None))
    return f


def test_a_resume_ends_ready_although_the_timer_measures_at_its_end(guest, monkeypatch):
    """Seen live on 1 January: every check passed, then "retry the same command", four times against the same record."""
    monkeypatch.setattr(admission, "wait_for_timer", guest.timer)
    out, code = guest.up()
    assert code == 0 and out["state"] == "ready" and guest.passes == 1, out
    wanted = {"last_network_probe", "network_trials", "download_attempt_at", "download_history", "machine", "timer"}
    assert wanted <= guest.changed and not guest.noted, (guest.changed, guest.noted)


# The other fields that our programs change, and why a start ends if one changes while it waits.
MUST_REFUSE = {
    **dict.fromkeys(("ssh", "host_ssh", "portal_host_key", "workspace_id", "uml_identity"), "another machine or guest"),
    **dict.fromkeys(("guest_kit", "guest_kit_files", "guest_ca", "guest_ca_sha256"), "another kit in the guest"),
    **dict.fromkeys(("guest_options", "guest_allocation", "guest_node"), "another guest than the checked one"),
    **dict.fromkeys(("guest_stopped", "guest_repair_pending", "restarted", "guest_end"), "the guest had an end"),
    **dict.fromkeys(
        ("closing", "closing_ssh_planes", "allow_ssh_loss", "saved_source", "fleet_ending"), "its owner ends it"
    ),
    **dict.fromkeys(("skip_final_copy", "final_copy", "schema"), "its owner ends it"),
    **dict.fromkeys(("quiet_until", "probe_quiet_pending", "probe_quiet_token"), "the timer stops its visits"),
    **dict.fromkeys(("final_copy_failures", "final_copy_first_failure", "incomplete_copy"), "its owner ends it"),
    **dict.fromkeys(("service_stopped_since", "rejected", "unseen_until", "draft_listed"), "the service ended it"),
    "service_ended": "the service ended it",
    **dict.fromkeys(("machine_spec", "machine_spec_created"), "the user asked for another setup of the machine"),
    **dict.fromkeys(("fleet", "fleet_was", "assigned_to", "alias"), "it has another name or another use"),
    **dict.fromkeys(("replacement_access", "replacement_door", "replacement_old"), "another machine takes its place"),
    **dict.fromkeys(("replacement_receipt", "replacement_retire"), "another machine takes its place"),
    **dict.fromkeys(("replacement_source_claim", "notice_digest"), "another machine takes its place"),
    # These say nothing against a start. They end it as before; a later release can allow them.
    **dict.fromkeys(("job_generation", "pending_job_starts", "setup_requests", "verified_copies"), "not decided yet"),
    "checkpoint_required": "another start set this machine up",
    "recovery_certifying": "another pass waits for its own end",
    "tailscale_credential_file": "another command joins it to a tailnet",
}
ALLOWED = {*admission.PARALLEL, *admission.OF_ANOTHER_LOOK}


def test_what_the_timer_a_copy_and_a_login_store_ends_no_start(guest):
    row = guest.m.record(HANDLE)
    del row["compute"]["restart"]
    guest.m._store(HANDLE, row)
    guest.timer()
    for login in (lambda: admission.connect(guest.m, args_for()), lambda: session.run_proxy(guest.m, HANDLE)):
        row = guest.m.record(HANDLE)
        row["compute"].pop("proof")
        guest.m._store(HANDLE, row)
        login()
        guest.note(row)
    assert {"checkpoint", "proof", "tickets", "last_network_probe"} <= guest.changed
    assert not guest.changed - ALLOWED


def member_of(node):
    if isinstance(node, ast.Name):
        return node.id in ("member", "compute", "current")
    return isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "compute"


def written(tree):
    """The fields of a lease record that this code sets or removes by their names."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AugAssign | ast.Delete):
            for target in [node.target] if isinstance(node, ast.AugAssign) else node.targets:
                for part in ast.walk(target):
                    if (
                        isinstance(part, ast.Subscript)
                        and member_of(part.value)
                        and isinstance(part.slice, ast.Constant)
                    ):
                        yield part.slice.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and member_of(node.func.value):
            if node.func.attr == "update":
                yield from (keyword.arg for keyword in node.keywords if keyword.arg)
            elif node.func.attr in ("pop", "setdefault") and isinstance(node.args[0], ast.Constant):
                yield node.args[0].value


# `compute_job` and `compute_download` have other records in a variable of such a name.
OTHER_RECORDS = {"compute", "failed", "history", "phase", "result"}
# Their names are in a variable where they are written.
BY_VARIABLE = {"network_trials", "network_measurements", "network_evidence", "network_fault"}


def test_each_field_that_a_program_writes_is_allowed_or_refused_with_a_reason():
    files = [*SOURCE.glob("compute_*.py")]
    files += [SOURCE / name for name in ("direct_tailnet.py", "podssh_login.py", "fitness_delivery.py")]
    found = {key for file in files for key in written(ast.parse(file.read_text(encoding="utf8")))} - OTHER_RECORDS
    assert len(found) > 80 and not (found | BY_VARIABLE) - ALLOWED - MUST_REFUSE.keys(), (
        "Does a change of this field end a start that waits for the timer? If not, it goes into PARALLEL or "
        "OF_ANOTHER_LOOK. If so, into MUST_REFUSE with the reason."
    )
    assert not ALLOWED & MUST_REFUSE.keys() and all(MUST_REFUSE.values())


def resume_beside(guest, monkeypatch, change):
    def tick(manager, worker, timer):
        row = guest.timer()
        if not row["compute"].get("restart"):
            return row
        change(row)
        manager._store(worker, row)
        return manager.record(worker)

    monkeypatch.setattr(admission, "wait_for_timer", tick)
    return guest.up()


@pytest.mark.parametrize("field", sorted(MUST_REFUSE))
def test_a_real_change_still_ends_a_resume(guest, monkeypatch, field):
    monkeypatch.setattr(compute_lifecycle, "ROW_CHANGE_TRIES", 2)
    member = guest.member
    other = {**member[field], "other": 1} if isinstance(member.get(field), dict) else "other"
    out, code = resume_beside(guest, monkeypatch, lambda row: row["compute"].update({field: other}))
    assert code == 1 and out["state"] != "ready", out
