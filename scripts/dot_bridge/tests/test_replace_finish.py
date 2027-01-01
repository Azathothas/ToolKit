# SPDX-License-Identifier: 0BSD
"""`--end-old` after a finished replacement, and the words before `compute down NAME-old`."""

import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from dot_bridge import compute_fleet_end, compute_lifecycle, compute_replace as swap, compute_replace_finish as finish
from dot_bridge import compute_replace_left as left, compute_unsaved
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit.save_rules import OWN_HOME

OLD, NEW = ("env-" + c * 32 for c in "ab")
SEEN = dict(paths=["/home/user/notes.txt"], more=0, complete=True, home="/home/user", stopped=["box (alpine:3)"])


@pytest.fixture
def swapped(tmp_path, monkeypatch):
    """dev was replaced: NEW has the name and OLD lives on as dev-old."""
    note = dict(id="op", handle=OLD, disk="d", files={"kept": "1"}, new=NEW, new_disk="new")
    rows = {
        NEW: dict(state="running", compute=dict(schema=2, alias="dev", generation=NEW, replacement_receipt="op")),
        OLD: dict(state="running", compute=dict(schema=2, alias="dev-old", generation=OLD, replacement_old=note)),
    }
    s = SimpleNamespace(rows=rows, seen=dict(SEEN), order=[], code=0)
    s.manager = SimpleNamespace(
        home=tmp_path, path=tmp_path / "leases.json", records=lambda **k: rows, record=lambda h, **k: rows.get(h)
    )

    def end(manager, worker, say, **options):
        worker = OLD if worker == "dev-old" else worker
        s.order.append("ended " + worker)
        if s.code:
            if "saved_source" in options:
                rows[worker]["compute"]["saved_source"] = options["saved_source"]
            return dict(reason="cleanup_pending", detail="Not confirmed."), 1
        rows.pop(worker)
        return dict(reason="lease_reconciled"), 0

    monkeypatch.setattr(compute_lifecycle, "down", end)
    monkeypatch.setattr(
        left, "look", lambda m, old, new, **k: s.seen if old == OLD and new in (None, NEW) else pytest.fail(new)
    )
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda *a: time.time() + 3600)
    s.files, s.jobs = {"kept": "1", "edited": "2", "late": "1"}, [["setup", False], ["build", False]]
    s.there = None

    def inventory(manager, item, worker):
        if worker == OLD:
            return s.files
        assert worker == NEW
        return {n: d for n, d in note["files"].items() if s.there is None or n in s.there}

    monkeypatch.setattr(swap.work, "inventory", inventory)
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (dict(jobs=s.jobs), None))
    monkeypatch.setattr(left, "has_copy", lambda *a, **k: True)
    monkeypatch.setattr(left, "pack", lambda *a: "/home/user/.cache/left.tar")
    monkeypatch.setattr(swap.work, "workspace_idle", lambda *a, **k: None)
    monkeypatch.setattr(swap, "answers", lambda *a: True)
    monkeypatch.setattr(swap.end, "holdings", lambda *a, **k: None)
    monkeypatch.setattr(swap.end.compute_writers, "activity", lambda *a, **k: nullcontext())
    for buying in ("reserve", "snapshot"):
        monkeypatch.setattr(swap, buying, lambda *a, **k: pytest.fail("went on to buy a batch"))
    return s


CLEAN = dict(paths=[], more=0, complete=True, home="/home/user", stopped=[])
has_copy = left.has_copy


@pytest.mark.parametrize("lost", ["ended", "other disk", "came back empty", "replaced", None])
def test_the_only_copy_of_the_workspace_is_never_ended(swapped, monkeypatch, lost):
    """A machine can end after the swap, or come back from an outage with an empty disk."""
    monkeypatch.setattr(left, "has_copy", has_copy)
    monkeypatch.setattr(left, "look", lambda *a, **k: CLEAN)
    monkeypatch.setattr(
        left.compute_fleet_look,
        "on_machine",
        lambda *a: dict(exit_code=1, stdout="") if lost == "came back empty" else dict(exit_code=0, stdout="new\n"),
    )
    member = swapped.rows[NEW]["compute"]
    member["workspace_id"] = "later" if lost == "other disk" else "new"
    swapped.rows[OLD]["compute"]["replacement_old"]["new_disk"] = "new"
    if lost == "replaced":
        member["replaced"] = {"reason": "new_disk"}
    if lost == "ended":
        swapped.rows.pop(NEW)
    swapped.files = {"kept": "1"}
    said = []
    lines, only, copied, _ = finish.before_end(swapped.manager, "dev-old", said.append)
    assert only == bool(lost) and copied == ([] if lost else ["kept"])
    assert ("only on dev-old: kept" in "\n".join(said)) == bool(lost)
    if lost in ("ended", "replaced"):  # The record tells it, before any look.
        with pytest.raises(BridgeError, match="cannot be verified"):
            swap.command(swapped.manager, "dev-old", yes=True, end_old=True)
        assert OLD in swapped.rows
        return
    report, code = swap.command(swapped.manager, "dev-old", yes=True, end_old=True)
    assert code == int(bool(lost)) and (OLD in swapped.rows) == bool(lost)
    if lost:
        assert report["machines"][0]["reason"] == "unsaved_work"


@pytest.mark.parametrize("remaining", [-60, 3600])
def test_winner_grant_at_retirement_uses_the_service_deadline(swapped, monkeypatch, remaining):
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    swapped.rows[NEW]["compute"].update(workspace_id="new", grant=time.time() + 7200)
    swapped.rows[OLD]["compute"]["replacement_old"]["new_disk"] = "new"
    monkeypatch.setattr(left, "has_copy", has_copy)
    monkeypatch.setattr(left.compute_fleet_look, "on_machine", lambda *args: dict(exit_code=0, stdout="new"))
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda m, row: time.time() + remaining)
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert bool(code) == (remaining < 0)
    assert (OLD in swapped.rows) == (remaining < 0)
    assert report["machines"][0]["source_retained"] == (remaining < 0)


@pytest.mark.parametrize("target", ["dev", "dev.dbr", "dev-old", OLD])
def test_it_ends_a_machine_that_has_nothing_of_its_own(swapped, target):
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    report, code = swap.command(swapped.manager, target, yes=True, end_old=True, say=swapped.order.append)
    machine = report["machines"][0]
    assert code == 0 and machine["state"] == "replaced" and not machine["candidates"]
    assert machine["source"] == OLD and OLD not in swapped.rows and NEW in swapped.rows
    assert swapped.order[0].startswith("This buys 0 machines.") and swapped.order[-1] == "ended " + OLD
    # Nobody records whether the output of a job was read, so it is named and stops nothing. The setup ran again.
    said = "\n".join(swapped.order)
    assert "1 finished job (build), output only on dev-old" in said and "compute job log dev-old build" in said
    assert "dev-old ended. dev stays, and nothing was bought." in swap.display(report)


@pytest.mark.parametrize(
    "outside,files,word,copies",
    [
        (
            dict(paths=["/home/user/notes.txt"]),
            {},
            "~/notes.txt",
            ["left.tar dev.dbr:/home/user/left-on-dev-old.tar"],
        ),
        (dict(paths=["/etc/app.conf"]), {}, "/etc/app.conf", ["left-on-dev-old.tar"]),
        (dict(stopped=["box (alpine:3)"]), {}, "stopped container box", []),
        ({}, {"edited": "2"}, "only on dev-old: edited", ["/workspace/edited dev.dbr:/workspace/edited-from-dev-old"]),
        (dict(complete=False), {}, "not complete", []),
    ],
)
def test_with_yes_it_ends_nothing_that_exists_only_there(swapped, outside, files, word, copies):
    if "edited" in files:
        swapped.rows[OLD]["compute"]["replacement_old"]["files"]["edited"] = "1"
    swapped.seen, swapped.files = {**CLEAN, **outside}, {"kept": "1", **files}
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True, say=swapped.order.append)
    machine = report["machines"][0]
    text = swap.display(report)
    assert code == 1 and machine["state"] == "kept" and machine["source_retained"]
    assert OLD in swapped.rows and not any(line.startswith("ended") for line in swapped.order)
    assert machine["reason"] == ("unsaved_unknown" if outside == dict(complete=False) else "unsaved_work")
    assert "nothing was ended" in text and word in text and "ends now" not in text
    assert len(machine["copy_commands"]) == len(copies) and all(
        part.replace('"', "") in text.replace('"', "") for part in copies
    )
    if not swapped.seen["complete"]:
        assert machine["end_command"] is None and "down dev-old --yes" not in text
    else:
        assert machine["end_command"].endswith("down dev-old --yes") and machine["end_command"] in text
    assert text.count("Only on dev-old") <= 1 and "raw" not in machine["left_behind"]
    json.dumps(report)


def test_the_preview_ends_nothing(swapped):
    for dry_run in (False, True):
        report, code = swap.command(swapped.manager, "dev", end_old=True, dry_run=dry_run)
        machine = report["machines"][0]
        assert code == int(not dry_run) and machine["detail"].startswith("This buys 0 machines. It ends dev-old")
        assert "~/notes.txt" in machine["detail"] and not swapped.order
        assert "With --yes it ends nothing" in machine["detail"] and "ends now" not in machine["detail"]
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    report, _ = swap.command(swapped.manager, "dev", end_old=True)
    assert "To end it, repeat with --yes" in report["machines"][0]["detail"]


def test_without_a_previous_machine_one_sentence_and_exit_0(swapped):
    swapped.rows.pop(OLD)
    for yes in (False, True):
        report, code = swap.command(swapped.manager, "dev", yes=yes, end_old=True)
        machine = report["machines"][0]
        assert code == 0 and machine["reason"] is None and not machine["candidates"] and not swapped.order
        assert "No previous machine of dev is left" in machine["detail"]


def test_a_machine_that_was_never_replaced_still_asks_for_a_batch(swapped):
    swapped.rows.pop(OLD)
    swapped.rows[NEW]["compute"].pop("replacement_receipt")
    assert finish.previous(swapped.manager, "dev") is None


def test_an_unfinished_replacement_goes_on_as_before(swapped):
    plan = swap.Plan(swapped.manager.path.parent)
    source = dict(handle=OLD, candidates={"slot": {"handle": NEW}})
    for data, expected in (
        (dict(target="dev", sources=[source]), True),
        (dict(target="dev", sources=[dict(source, stage="complete")], finished=True), False),
        (dict(target="other", sources=[dict(handle="else", candidates={})]), False),
    ):
        plan.path.write_text(json.dumps(data))
        assert finish.unfinished(plan, "dev", {OLD, NEW}) == expected


@pytest.mark.parametrize("problem", ["job", "silent"])
def test_running_work_keeps_it(swapped, monkeypatch, problem):
    def busy(*a, **k):
        raise BridgeError("These jobs still run: build.", code="job_runs")

    if problem == "job":
        monkeypatch.setattr(swap.end, "holdings", busy)
    else:
        monkeypatch.setattr(swap, "answers", lambda *a: False)
    with pytest.raises(BridgeError):
        swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert OLD in swapped.rows and not any(text.startswith("ended") for text in swapped.order)


def test_an_interrupted_end_is_taken_up_again(swapped):
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    swapped.code = 1
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert code == 1 and report["machines"][0]["next_argv"][-3:] == ["replace", "dev", "--end-old"]
    swapped.rows[OLD]["state"], swapped.code = "cleanup_pending", 0
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert code == 0 and OLD not in swapped.rows


@pytest.mark.parametrize("yes", [False, True])
def test_down_says_the_same_words_first(swapped, monkeypatch, yes):
    from dot_bridge import compute_calls, compute_draft, compute_session

    monkeypatch.setattr(compute_unsaved, "local", lambda *a: None)
    monkeypatch.setattr(compute_unsaved, "gone", lambda *a: False)
    monkeypatch.setattr(compute_session, "is_surely_empty", lambda member: False)
    monkeypatch.setattr(compute_draft, "other_build", lambda row: False)
    asked = []

    def look(manager, row, outputs, **k):
        asked.append(outputs)
        return dict(complete=True, data=[], repositories=[], looked_in=["/workspace"])

    monkeypatch.setattr(compute_unsaved, "look", look)
    monkeypatch.setattr(
        compute_unsaved, "refusal", lambda m, r, w, reason, detail, step, **f: (dict(reason=reason, detail=detail), 1)
    )
    monkeypatch.setattr(compute_calls.compute_lifecycle, "down", compute_lifecycle.down)
    report, code = compute_calls.down(swapped.manager, "dev-old", swapped.order.append, yes=yes)
    said = "\n".join(text for text in swapped.order if not text.startswith("ended"))
    assert "~/notes.txt" in said and "stopped container box" in said and "edited, late" in said
    assert (OLD in swapped.rows) == (not yes) and code == int(not yes)
    if not yes:  # The new machine has the unchanged entry, so it is not called lost.
        assert report["reason"] == "unsaved_work" and "kept" in asked[0] and "edited" not in asked[0]


def test_an_ordinary_lease_gets_no_such_words(swapped):
    assert finish.before_end(swapped.manager, "dev", pytest.fail) is None
    assert finish.before_end(swapped.manager, "nobody", pytest.fail) is None


@pytest.mark.parametrize(
    "stage,handles,words", [(None, 0, "4 machines"), ("admit", 3, "1 machine."), ("copy", 4, "0 machines")]
)
def test_each_preview_begins_with_what_it_buys(stage, handles, words):
    slots = {str(n): {"handle": str(n)} for n in range(handles)}
    assert swap.buys(dict(stage=stage, candidates=slots), []).startswith("This buys " + words)
    assert swap.buys(dict(stage=stage, candidates=slots), ["blocked"]).startswith("This buys 0 machines")


@pytest.mark.skipif(sys.platform == "win32", reason="Runs on a Linux lease")
def test_the_bridge_s_own_files_are_no_work_but_a_file_beside_them_is(tmp_path):
    """Each enrolled guest has 215 MB of them, so every end of one was refused."""
    from dot_bridge import replace_left

    home, work, shm = (tmp_path / name for name in ("home", "work", "shm"))
    for folder in (work, shm):
        folder.mkdir()
    big = b"x" * 21_000_000
    host = home / ".local/state/dot-bridge-cloud-worker/leases/none/host"  # The lease began a minute ago.
    host.parent.mkdir(parents=True)
    host.write_text("key")
    os.utime(host, (time.time() - 60,) * 2)
    own = [name for name in OWN_HOME if name not in (".codex/auth.json", ".dtn-tailbridge")]
    beside = [".dtn-notes/mine.bin", ".local/state/dot-bridge-groups/mine.bin", "notes.txt"]
    for name in [*(f"{name}/part.bin" for name in own), *beside]:
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(big)
    env = dict(os.environ, HOME=str(home))

    def run(program, *args):
        done = subprocess.run([sys.executable, "-IB", "-c", program, *args], env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    found = run(compute_unsaved.LOOK, "[]", "30", "none", str(work), str(shm))
    # Of .local only the one file beside ours: it is the user's, and the look for large files names it too.
    seen = {os.path.basename(entry["path"]): entry["files"] for entry in found["data"]}
    assert seen == {".dtn-notes": 1, ".local": 1, "notes.txt": 1}
    held = {
        name
        for name, _ in run(compute_fleet_end.HOLDINGS, "none", "30", str(home / "no.sock"), str(work))["files"]
        if name.startswith(str(home))
    }
    assert held == {str(home / name) for name in beside}
    paths, complete = replace_left.changed({home: (replace_left.HOME | set(OWN_HOME), 0)}, 0, float("inf"))
    assert set(map(str, paths)) == held and complete


def test_the_lost_answer_of_an_immediate_end_comes_again(swapped):
    swapped.rows.pop(OLD)
    item = dict(id="op", handle=OLD, alias="dev", names=["slot"], stage="complete", winner="slot", end_old=True)
    item["candidates"] = {"slot": {"handle": NEW}}
    swap.Plan(swapped.manager.path.parent).path.write_text(
        json.dumps(dict(target="dev", finished=True, sources=[item]))
    )
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    machine = report["machines"][0]
    assert code == 0 and (machine["source"], machine["replacement"]) == (OLD, NEW) and not swapped.order
    assert machine["detail"].startswith("This buys 0 machines")


def test_the_recheck_before_discard_uses_the_same_list(tmp_path, monkeypatch):
    """The tailnet identity of an enrolled guest changes all the time. It is no late work, a file beside it is."""
    from dot_bridge import compute_replace_end as end, compute_replace_tailnet

    files = {"/home/user/.dtn/state": "1", "/home/user/notes.txt": "1"}

    def ask(manager, handle, verb, *args, **options):
        if verb == "digests":
            return {}
        own = json.loads(args[1])
        mine = {n: d for n, d in files.items() if not any(n.startswith(f"/home/user/{o}/") for o in own)}
        return dict(files=mine, more=0, complete=True, home="/home/user", stopped=[])

    monkeypatch.setattr(left, "ask", ask)
    for name in ("require_fit", "eligible", "confirm_group", "holdings", "setup_digest"):
        monkeypatch.setattr(end, name, lambda *a, **k: None)
    monkeypatch.setattr(compute_replace_tailnet, "verify", lambda *a: None)
    for name in ("workspace_idle", "verify"):
        monkeypatch.setattr(end.work, name, lambda *a, **k: None)
    monkeypatch.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, data=[], repositories=[]))
    row = dict(state="running", compute=dict(replacement_retire="op", replacement_receipt="op"))
    manager = SimpleNamespace(home=tmp_path, record=lambda handle: row)
    item = dict(id="op", handle=OLD, files={}, end_old=True, stage="handover", winner="slot")
    item["candidates"] = {"slot": {"handle": NEW}}
    end.left_behind(manager, row, item)
    files["/home/user/.dtn/state"] = "2"
    end.before_discard(manager, OLD, row, item)
    files["/home/user/notes.txt"] = "2"
    with pytest.raises(BridgeError) as caught:
        end.before_discard(manager, OLD, row, item)
    assert caught.value.code == "saved_source_changed"


def test_confirmed_down_pins_the_inspected_handle(swapped, monkeypatch):
    from dot_bridge import compute_calls

    def renamed(text):
        swapped.rows[OLD]["compute"]["alias"] = "moved"
        swapped.rows[NEW]["compute"]["alias"] = "dev-old"

    monkeypatch.setattr(finish, "last_look", lambda *a, **k: (["read"], True, [], {}))
    ended = []
    monkeypatch.setattr(compute_lifecycle, "down", lambda m, worker, progress: ended.append(worker))
    compute_calls.down(swapped.manager, "dev-old", renamed, yes=True)
    assert ended == [OLD]


def test_failed_previous_scan_cannot_authorize_down(swapped, monkeypatch):
    from dot_bridge import compute_calls, compute_draft, compute_session

    monkeypatch.setattr(compute_unsaved, "local", lambda *a: None)
    monkeypatch.setattr(compute_unsaved, "gone", lambda *a: False)
    monkeypatch.setattr(compute_session, "is_surely_empty", lambda member: False)
    monkeypatch.setattr(compute_draft, "other_build", lambda row: False)
    monkeypatch.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, data=[], repositories=[], looked_in=[]))
    monkeypatch.setattr(compute_unsaved, "refusal", lambda m, r, w, reason, *a, **k: (dict(reason=reason), 1))
    monkeypatch.setattr(left, "look", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    report, code = compute_calls.down(swapped.manager, "dev-old", swapped.order.append)
    assert code == 1 and OLD in swapped.rows and report["reason"] == "unsaved_unknown"


@pytest.mark.parametrize("fault", ["hidden", "missing", "closing", "receipt", "restart", "ambiguous", "handle"])
def test_only_a_matching_pair_can_retire(swapped, fault):
    swapped.seen, swapped.files = CLEAN, {}
    rows = swapped.rows
    visible = None
    if fault == "hidden":
        visible = {OLD}
    elif fault == "missing":
        rows.pop(NEW)
    elif fault == "closing":
        rows[NEW]["state"] = "cleanup_pending"
    elif fault == "receipt":
        rows[NEW]["compute"]["replacement_receipt"] = "different"
    elif fault == "restart":
        rows[OLD]["compute"]["restart"] = {"pending": True}
    elif fault == "ambiguous":
        rows["env-" + "c" * 32] = dict(compute=dict(alias="dev-old"))
    else:
        rows[OLD]["compute"]["replacement_old"]["handle"] = NEW
    with pytest.raises(BridgeError):
        swap.command(swapped.manager, "dev-old", visible=visible, yes=True, end_old=True)
    assert OLD in rows


def test_second_swap_uses_the_direct_predecessor(swapped):
    older = "env-" + "c" * 32
    swapped.rows[older] = dict(compute=dict(alias="dev-old", replacement_old=dict(id="first", new=OLD)))
    swapped.rows[OLD]["compute"].update(alias="dev-old-2", replacement_receipt="first")
    swapped.rows[NEW]["compute"]["alias"] = "renamed"
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    report, code = swap.command(swapped.manager, "renamed", yes=True, end_old=True)
    assert not code and report["machines"][0]["source_name"] == "dev-old-2"
    assert set(swapped.rows) == {older, NEW}


@pytest.fixture
def unconfirmed(swapped, monkeypatch):
    """`compute down dev-old` without --yes, up to the look at the work folder."""
    from dot_bridge import compute_calls, compute_draft, compute_session

    monkeypatch.setattr(compute_unsaved, "local", lambda *a: None)
    monkeypatch.setattr(compute_unsaved, "gone", lambda *a: False)
    monkeypatch.setattr(compute_session, "is_surely_empty", lambda member: False)
    monkeypatch.setattr(compute_draft, "other_build", lambda row: False)
    monkeypatch.setattr(
        compute_unsaved, "refusal", lambda m, r, w, why, *a, **k: (dict(k, reason=why, next_argv=[]), 1)
    )
    swapped.outputs, swapped.repositories = [], []

    def look(manager, row, outputs):
        swapped.outputs += outputs
        return dict(complete=True, data=[], repositories=swapped.repositories, looked_in=["/workspace"])

    monkeypatch.setattr(compute_unsaved, "look", look)
    swapped.down = lambda: compute_calls.down(swapped.manager, "dev-old", swapped.order.append)
    return swapped


def test_an_incomplete_comparison_still_names_uncommitted_work(unconfirmed, monkeypatch):
    unconfirmed.repositories.append(dict(path="/workspace/app", uncommitted=1, files=["a.py"]))
    monkeypatch.setattr(left, "look", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    report, code = unconfirmed.down()
    assert code == 1 and report["reason"] == "unsaved_work" and OLD in unconfirmed.rows
    assert any("/workspace/app: 1 uncommitted file (a.py)" in text for text in unconfirmed.order)


def test_an_unconfirmed_down_refuses_the_only_copy(unconfirmed, monkeypatch):
    """With the new machine gone, the handed over files are nowhere else."""
    monkeypatch.setattr(left, "has_copy", has_copy)
    unconfirmed.rows.pop(NEW)
    unconfirmed.files = {"kept": "1"}
    monkeypatch.setattr(left, "look", lambda m, old, new, **k: CLEAN if new is None else pytest.fail(new))
    report, code = unconfirmed.down()
    assert code == 1 and OLD in unconfirmed.rows and "kept" not in unconfirmed.outputs
    assert any("only on dev-old: kept" in text for text in unconfirmed.order)


@pytest.mark.parametrize("yes", [False, True])
def test_end_old_accepts_removal_of_a_received_workspace_entry(swapped, yes):
    swapped.seen, swapped.files, swapped.there = CLEAN, {"kept": "1"}, []
    report, code = swap.command(swapped.manager, "dev", yes=yes, end_old=True)
    assert (code, OLD in swapped.rows) == (int(not yes), not yes)
    machine = report["machines"][0]
    assert machine["left_behind"]["changed"] == []
    assert machine["state"] == ("replaced" if yes else "preview")


def test_end_old_ends_nothing_while_the_new_machine_is_silent(swapped, monkeypatch):
    def silent(*args):
        raise BridgeError("No answer.", code="service_unavailable")

    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    swapped.rows[NEW]["compute"]["workspace_id"] = "new"
    monkeypatch.setattr(left, "has_copy", has_copy)
    monkeypatch.setattr(left.compute_fleet_look, "on_machine", silent)
    with pytest.raises(BridgeError):
        swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert OLD in swapped.rows


def test_a_pair_that_cannot_be_verified_names_the_way_to_end_it(swapped):
    swapped.rows.pop(NEW)
    with pytest.raises(BridgeError) as caught:
        swap.command(swapped.manager, "dev-old", yes=True, end_old=True)
    assert "Nothing was ended" in str(caught.value)
    assert str(caught.value).endswith("compute down dev-old") and len(str(caught.value)) < 500


def test_an_ambiguous_name_leaves_the_handle_as_a_way(swapped):
    from dot_bridge import compute_calls

    swapped.rows["env-" + "c" * 32] = dict(state="running", compute=dict(alias="dev-old"))
    with pytest.raises(BridgeError, match="env- handle"):
        swap.command(swapped.manager, "dev-old", yes=True, end_old=True)
    assert compute_calls.down(swapped.manager, OLD, swapped.order.append, yes=True)[1] == 0
    assert OLD not in swapped.rows


def test_an_older_previous_machine_is_not_forgotten(swapped):
    """Two swaps left two machines. After the end of the later one the first still costs."""
    swapped.rows.pop(OLD)
    first = dict(alias="dev-old", replacement_old=dict(id="first", new=OLD))
    swapped.rows["env-" + "c" * 32] = dict(state="running", compute=first)
    swapped.rows["env-" + "d" * 32] = dict(state="running", compute=dict(alias="dev-old-2"))
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    text = report["machines"][0]["detail"]
    assert not code and "compute down dev-old" in text and "dev-old-2" not in text and "nothing to end" not in text


def test_the_refusal_says_that_both_machines_cost(swapped):
    report, _ = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert "dev and dev-old both live and cost" in "\n".join(swap.display(report).splitlines()[-3:])


# Families of registry.FILES in the home folder of a lease that a look has to see, and why.
COMPARED = {
    "W/.profile and W/.bashrc": "a user changes them too, so their content is compared",
    "W/.local/{bin,opt}/ and W/.cargo/bin": "a user installs programs there too, so their content is compared",
    "W/.config/dot-bridge-cloud-worker/env.sh": "the same on each machine, compared by content",
    "W/.agents/skills/{cloud-worker-ops,tailbridge}/SKILL.md": "the same on each machine, compared by content",
}


def test_no_file_of_the_bridge_is_forgotten():
    """Seen live: three files of the enrollment counted as the user's, so --end-old never went through on a guest."""
    import itertools
    import re

    from dot_bridge import replace_left
    from dot_bridge.registry import FILES

    def spelled(name):
        parts = [
            p.split(",") if "," in p else ["{" + p + "}"] if i % 2 else [p]
            for i, p in enumerate(re.split(r"[{}]", name))
        ]
        return ["".join(words) for words in itertools.product(*parts)]

    left_out = set(OWN_HOME) | replace_left.HOME
    missing = []
    for family in FILES:
        for home in ("W/", "{remote-home}/"):
            if not family.startswith(home + ".") or family in COMPARED:
                continue
            for name in spelled(family.removeprefix(home).split("[")[0].rstrip("/")):
                known = any(name == own or name.startswith(own + "/") for own in left_out)
                if not known and "cloud-agent-" not in name and not name.endswith("tailscaled.log.conf"):
                    missing.append(family)
    assert not missing, "Put these into OWN_HOME, or into COMPARED with a reason"
    assert any("cloud-agent-" in f for f in FILES) and any("tailscaled.log.conf" in f for f in FILES)


@pytest.mark.skipif(sys.platform == "win32", reason="Runs on a Linux lease")
def test_content_decides_whose_unit_and_log_identity_it_is(tmp_path, monkeypatch):
    from dot_bridge import replace_left

    units, wants = tmp_path / ".config/systemd/user", tmp_path / ".config/systemd/user/default.target.wants"
    wants.mkdir(parents=True)
    (tmp_path / ".dtn/bin").mkdir(parents=True)
    (tmp_path / ".dtn/bin/tailscale").write_text("")
    texts = {
        "cloud-agent-0123456789ab.service": f"[Service]\nExecStart={tmp_path}/.dtn/bridge.sh up\nExecStop={tmp_path}/.dtn/bridge.sh down\n",
        "cloud-agent-aaaaaaaaaaaa.service": "[Service]\nExecStart=/home/user/mine.sh\n",
        "cloud-agent-bbbbbbbbbbbb.service": f"[Service]\nExecStartPre=/home/user/mine.sh\nExecStart={tmp_path}/.dtn/bridge.sh\n",
        "my-app.service": f"[Service]\nExecStart={tmp_path}/.dtn/bridge.sh\n",
    }
    for name, text in texts.items():
        (units / name).write_text(text)
        os.symlink(units / name, wants / name)
    conf = tmp_path / ".local/share/tailscale/tailscaled.log.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text('{"PrivateID": "x"}')
    # Each guest has /usr/sbin/tailscaled of its image on the path. That one runs as root and keeps its file elsewhere.
    monkeypatch.setattr(replace_left.shutil, "which", lambda name: "/usr/sbin/tailscaled")
    processes, real = tmp_path / "proc", replace_left.own_tailscaled

    def runs(number, uid, exe, name="tailscaled"):
        folder = processes / str(number)
        folder.mkdir(parents=True)
        (folder / "status").write_text(f"Name:\t{name}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        os.symlink(exe, folder / "exe")

    user = tmp_path.stat().st_uid
    runs(1, 0 if user else 1, "/usr/sbin/tailscaled")
    runs(2, user, tmp_path / ".dtn/releases/x/tailscale/tailscaled-full", "tailscaled-x86_")
    runs(3, user, "/usr/bin/bash", "bash")
    monkeypatch.setattr(replace_left, "own_tailscaled", lambda home: real(home, processes))

    def ours():
        return {
            p.relative_to(tmp_path).as_posix()
            for p in tmp_path.rglob("*")
            if replace_left.of_the_enrollment(p, tmp_path)
        }

    unit, log = "cloud-agent-0123456789ab.service", ".local/share/tailscale/tailscaled.log.conf"
    assert ours() == {f".config/systemd/user/{unit}", f".config/systemd/user/default.target.wants/{unit}", log}
    runs(4, user, "/usr/sbin/tailscaled")  # A user runs one of his own.
    assert log not in ours()
    (processes / "4/exe").unlink()
    assert log in ours()  # It ended.
    (tmp_path / ".dtn/bin/tailscale").unlink()
    assert log not in ours()  # Without an enrollment nothing of it is here.


def test_down_still_names_a_nested_winner_deletion(swapped, monkeypatch):
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    # The top-level directory still exists, but a file was removed from inside it.
    monkeypatch.setattr(
        swap.work, "inventory", lambda m, note, worker, *args, **kw: swapped.files if worker == OLD else {"kept": "2"}
    )
    lines, only, copied, seen = finish.before_end(swapped.manager, "dev-old", swapped.order.append)
    assert only and not copied and seen["changed"] == ["kept"]
    assert "no longer identical" in " ".join(lines)
    assert OLD in swapped.rows and NEW in swapped.rows


@pytest.mark.parametrize("lost", [False, True])
def test_delayed_retirement_rechecks_the_winner_at_discard(swapped, monkeypatch, lost):
    from dot_bridge import compute_save

    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    swapped.manager._store = lambda worker, row, **kw: swapped.rows.update({worker: row})

    def down(manager, worker, say, *, saved_source=None):
        assert saved_source is not None, "A later reap would discard without checking the winner"
        row = swapped.rows[worker]
        row["state"] = "cleanup_pending"
        row["compute"]["saved_source"] = saved_source
        if lost:
            swapped.files["late"] = "2"
        compute_save.check_before_discard(manager, worker, row)
        swapped.rows.pop(worker)
        return {}, 0

    monkeypatch.setattr(compute_lifecycle, "down", down)
    if lost:
        with pytest.raises(BridgeError) as caught:
            swap.command(swapped.manager, "dev", yes=True, end_old=True)
        assert caught.value.code == "saved_source_changed" and "--end-old" in str(caught.value)
        assert swapped.rows[OLD]["state"] == "running"
    else:
        report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
        assert code == 0 and report["machines"][0]["state"] == "replaced"
    assert NEW in swapped.rows and (OLD in swapped.rows) == lost


def test_end_old_cannot_resume_an_unverified_shutdown(swapped):
    swapped.rows[OLD]["state"] = "cleanup_pending"
    with pytest.raises(BridgeError) as caught:
        swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert caught.value.code == "replacement_unverified"
    assert OLD in swapped.rows and NEW in swapped.rows


def test_cancelled_final_check_reports_both_leases_kept(swapped, monkeypatch):
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}

    def cancelled(*args, **kwargs):
        return dict(reason="saved_source_changed", detail="Retirement was cancelled."), 1

    monkeypatch.setattr(compute_lifecycle, "down", cancelled)
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    result = report["machines"][0]
    assert code and result["state"] == "kept" and result["source_retained"]
    assert result["next_argv"][-3:] == ["replace", "dev", "--end-old"]


def test_empty_workspace_still_protects_home_files_when_the_winner_grant_ends(swapped, monkeypatch):
    swapped.files = {}
    monkeypatch.setattr(left, "has_copy", lambda *a, **kw: False)
    monkeypatch.setattr(
        left, "look", lambda m, old, new, **kw: CLEAN if new else dict(CLEAN, paths=["/home/user/note"])
    )
    report, code = swap.command(swapped.manager, "dev", yes=True, end_old=True)
    item = report["machines"][0]
    assert code and item["state"] == "kept" and OLD in swapped.rows
    assert item["left_behind"]["paths"] == ["~/note"] and not item["copy_commands"]


@pytest.mark.parametrize("scoped", [False, True])
def test_retirement_reports_earlier_copies_without_counting_them_as_current(swapped, scoped):
    member = swapped.rows[OLD]["compute"]
    member["verified_copies"] = [{"source": "/home/user/notes.txt", "destination": "/private/location"}]
    report, code = swap.command(
        swapped.manager, "dev", end_old=True, yes=True, visible=set(swapped.rows) if scoped else None
    )
    machine = report["machines"][0]
    assert code == 1 and machine["reason"] == "unsaved_work" and OLD in swapped.rows
    assert "Earlier copies were not rechecked" in machine["detail"]
    assert "has what no other machine has" not in machine["detail"]
    assert ("/private/location" in json.dumps(report)) == (not scoped)


@pytest.fixture
def disks(swapped, tmp_path, monkeypatch, request):
    """Run the workspace probes against two local disks. Only transport and lease operations are doubles."""
    from guest_files import linux_files
    from dot_bridge import replace_files

    roots = {h: tmp_path / h / "workspace" for h in (OLD, NEW)}
    project = roots[OLD] / "project"
    project.mkdir(parents=True)
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    def git(handle, *args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=fixture",
                "-c",
                "core.autocrlf=false",
                "-c",
                "maintenance.auto=false",
                "-c",
                "gc.auto=0",
                "-C",
                str(roots[handle] / "project"),
                *args,
            ],
            env=env,
        )

    if hasattr(request, "param"):
        algorithm, version, skip_hash = request.param
        git(OLD, "init", "-q", "--object-format=" + algorithm)
        git(OLD, "config", "index.version", str(version))
        git(OLD, "config", "index.skipHash", str(skip_hash).lower())
    else:
        git(OLD, "init", "-q")
    (project / "tracked").write_bytes(b"first")
    git(OLD, "add", "tracked")
    git(OLD, "commit", "-qm", "base")
    os.utime(project / "tracked", (1_600_000_000, 1_600_000_000))
    shutil.copytree(roots[OLD], roots[NEW])
    manifest = tmp_path / "handover-files.json"

    def remote(manager, note, worker, verb, *args):
        if verb == "baseline":
            return replace_files.save_baseline(roots[worker], manifest, *args)
        if verb == "retirement":
            return replace_files.retirement_changes(roots[worker], manifest, *args)
        if verb == "changes":
            changed = replace_files.changed_paths(roots[worker], manifest, notice=args[0])
            return dict(paths=changed[:5], total=len(changed))
        assert verb == "inventory"
        return replace_files.inventory(roots[worker], selected=args)

    monkeypatch.setattr(swap.work, "remote", remote)
    monkeypatch.setattr(swap.work, "inventory", real_inventory)
    swapped.seen = CLEAN
    note = swapped.rows[OLD]["compute"]["replacement_old"]
    item = dict(note, stage="handover", renew_until_verified=True)
    with linux_files():
        item["files"] = real_inventory(swapped.manager, item, OLD)
        source = swapped.rows[OLD]["compute"]
        swap.compute_replace_old.retain(
            swapped.rows,
            dict(item, alias="dev", winner="slot", candidates={"slot": {"handle": NEW, "disk": "new"}}),
            source,
        )
        source["alias"] = "dev-old"
        yield roots, git


@pytest.mark.parametrize("disks", [("sha1", 4, True), ("sha256", 4, True), ("sha256", 3, False)], indirect=True)
def test_index_refresh_preserves_the_staged_tree_in_each_object_format(swapped, disks):
    roots, git = disks
    index = roots[OLD] / "project/.git/index"
    before = index.read_bytes()
    assert not git(OLD, "status", "--porcelain") and index.read_bytes() != before
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    assert not code and OLD not in swapped.rows and NEW in swapped.rows, report


@pytest.mark.parametrize("source_change", ["none", "edit", "delete"])
def test_cleaned_handover_cache_falls_back_to_the_verified_tree(swapped, disks, tmp_path, source_change):
    roots, _ = disks
    (tmp_path / "handover-files.json").unlink()
    if source_change == "edit":
        (roots[OLD] / "project/tracked").write_bytes(b"late")
    if source_change == "delete":
        # Rename the whole tree out of the workspace to represent a deletion, including on Windows.
        (roots[OLD] / "project").rename(tmp_path / "removed")
    (roots[NEW] / "project/tracked").write_bytes(b"new work")
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    machine = report["machines"][0]
    assert (code, OLD in swapped.rows) == (int(source_change != "none"), source_change != "none")
    if code:
        assert machine["left_behind"]["changed"] == ["project"]
        assert bool(machine["copy_commands"]) == (source_change == "edit")


def test_receipt_without_the_winner_disk_identity_cannot_end_its_only_copy(swapped, disks, monkeypatch):
    roots, _ = disks
    swapped.rows[OLD]["compute"]["replacement_old"].pop("new_disk")
    swapped.rows[NEW]["compute"]["workspace_id"] = "unbound-disk"
    (roots[NEW] / "project/tracked").unlink()
    monkeypatch.setattr(left, "has_copy", has_copy)
    monkeypatch.setattr(left.compute_fleet_look, "on_machine", lambda *a: dict(exit_code=0, stdout="unbound-disk"))
    with pytest.raises(BridgeError) as error:
        swap.command(swapped.manager, "dev", end_old=True, yes=True)
    assert error.value.code == "replacement_disk_changed"
    assert OLD in swapped.rows and (roots[OLD] / "project/tracked").read_bytes() == b"first"


real_inventory = swap.work.inventory


@pytest.mark.parametrize("change", ["index", "edit", "no manifest", "unread"])
def test_the_timer_compares_the_previous_disk_as_the_end_does(swapped, disks, tmp_path, monkeypatch, change):
    roots, git = disks
    swapped.seen = CLEAN
    monkeypatch.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, data=[], repositories=[]))
    index = roots[OLD] / "project/.git/index"
    before = index.read_bytes()
    assert not git(OLD, "status", "--porcelain") and index.read_bytes() != before
    if change == "edit":
        (roots[OLD] / "project/tracked").write_bytes(b"late")
    if change == "no manifest":
        (tmp_path / "handover-files.json").unlink()
    probe = swap.work.remote

    def remote(manager, note, worker, verb, *args):
        if verb == "changes" or verb == "retirement" and change == "unread":
            raise BridgeError("No answer.", code="replacement_unverified")
        return probe(manager, note, worker, verb, *args)

    monkeypatch.setattr(swap.work, "remote", remote)
    row = swapped.rows[OLD]
    row["compute"]["grant"] = time.time() + 600  # The timer looks only at a lease with a grant.
    found = swap.compute_replace_old.check(swapped.manager, OLD, row, row["compute"]["replacement_old"])
    expected = {
        "index": None,
        "edit": "workspace changed: /workspace/project/tracked",
        "no manifest": "workspace changed: /workspace/project",
        "unread": "incomplete inspection",
    }
    assert found == expected[change]


@pytest.mark.parametrize(
    "action", ["index", "source-index", "commit", "delete", "old-only", "old-commit", "old-staged"]
)
def test_end_old_uses_the_verified_git_copy(swapped, disks, action):
    roots, git = disks
    winner = roots[NEW] / "project"
    if action in ("index", "source-index"):
        handle = OLD if action == "source-index" else NEW
        index = roots[handle] / "project/.git/index"
        before = index.read_bytes()
        assert not git(handle, "status", "--porcelain")
        assert index.read_bytes() != before
    elif action == "commit":
        (winner / "tracked").write_bytes(b"second")
        git(NEW, "commit", "-qam", "second")
    elif action == "delete":
        (winner / "tracked").unlink()
    elif action == "old-only":
        (roots[OLD] / "project/late").write_bytes(b"old only")
    elif action == "old-commit":
        git(OLD, "commit", "--allow-empty", "-qm", "late")
    else:
        git(OLD, "update-index", "--assume-unchanged", "tracked")
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    kept = action.startswith("old-")
    assert (code, OLD in swapped.rows) == (int(kept), kept), report
    assert NEW in swapped.rows


@pytest.mark.parametrize("received", [False, True])
def test_retirement_remembers_which_home_files_the_new_machine_received(swapped, disks, monkeypatch, received):
    name = "/home/user/notes"
    there = {name: "first"} if received else {}

    def ask(manager, handle, verb, *args, **kwargs):
        if handle == NEW:
            assert verb == "digests"
            return there
        return dict(files={name: "first"}, more=0, complete=True, home="/home/user", stopped=[])

    monkeypatch.setattr(left, "ask", ask)
    monkeypatch.setattr(left, "look", real_look)
    source = swapped.rows[OLD]["compute"]
    item = dict(
        source["replacement_old"],
        stage="handover",
        alias="dev",
        winner="slot",
        candidates={"slot": {"handle": NEW, "disk": "new"}},
    )
    swap.end.left_behind(swapped.manager, swapped.rows[OLD], item)
    swap.compute_replace_old.retain(swapped.rows, item, source)
    source["alias"] = "dev-old"
    there[name] = "new version"
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    assert (code, OLD in swapped.rows) == (int(not received), not received), report


real_look = left.look


@pytest.mark.parametrize("count", [1, 7])
def test_conflicting_files_are_named_with_a_way_to_keep_both_versions(swapped, disks, count):
    roots, _ = disks
    names = ["tracked", *(f"tracked-{i}" for i in range(1, count))]
    for name in names:
        for handle, data in ((OLD, b"old edit"), (NEW, b"new edit")):
            (roots[handle] / "project" / name).write_bytes(data)
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    result = report["machines"][0]
    assert code == 1 and result["reason"] == "unsaved_work" and set(swapped.rows) == {OLD, NEW}
    shown = ["project/" + name for name in names[:3]]
    assert result["left_behind"]["changed"] == shown
    assert result["left_behind"]["changed_more"] == max(0, count - 3)
    text = swap.display(report)
    assert all(name in text for name in shown)
    source = "project" if count > 3 else shown[0]
    assert len(result["copy_commands"]) == 1
    cmd = result["copy_commands"][0]
    assert f"dev-old.dbr:/workspace/{source}" in cmd and f"dev.dbr:/workspace/{source}-from-dev-old" in cmd
    if count > 3:
        assert "and 4 more" in text and names[-1] not in text
    assert (roots[OLD] / "project/tracked").read_bytes() == b"old edit"
    assert (roots[NEW] / "project/tracked").read_bytes() == b"new edit"


def test_an_old_deletion_offers_no_copy_of_the_absent_file(swapped, disks):
    roots, _ = disks
    (roots[OLD] / "project/tracked").unlink()
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    result = report["machines"][0]
    assert code and result["left_behind"]["changed"] == ["project/tracked"]
    assert not result["copy_commands"] and "down dev-old --yes" in result["end_command"]


def test_refusal_limits_workspace_and_outside_paths_together(swapped):
    swapped.files = {"kept": "1", "late": "1"}
    swapped.seen = dict(CLEAN, paths=[f"/opt/app-{i}/config" for i in range(9)])
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    result = report["machines"][0]
    assert code and result["left_behind"]["changed"] == ["late"]
    assert result["left_behind"]["paths"] == ["/opt/app-0/config", "/opt/app-1/config", "and 7 more"]


def test_silent_old_disk_keeps_its_receipt_and_both_leases(swapped, disks, monkeypatch):
    old, new = disks[0][OLD], disks[0][NEW]
    before = json.dumps(swapped.rows, sort_keys=True)
    monkeypatch.setattr(swap, "answers", lambda *args: False)
    monkeypatch.setattr(left, "has_copy", lambda *a, **kw: pytest.fail("inspected an unreachable source"))
    with pytest.raises(BridgeError) as error:
        swap.command(swapped.manager, "dev", yes=True, end_old=True)
    assert error.value.code == "replacement_unverified"
    assert "does not answer" in str(error.value) and "nothing was ended" in str(error.value)
    assert json.dumps(swapped.rows, sort_keys=True) == before
    assert (old / "project/.git/index").read_bytes() == (new / "project/.git/index").read_bytes()


@pytest.mark.parametrize("count", [1, 3, 4, 40])
@pytest.mark.parametrize("manifest", [True, False])
def test_all_changed_entries_have_copy_commands(swapped, disks, count, manifest):
    import shlex

    if not manifest:
        swapped.rows[OLD]["compute"]["replacement_old"].pop("handover_manifest")
    names = [f"-edit {i} 'quoted'" for i in range(count)]
    for name in names:
        (disks[0][OLD] / name).write_bytes(b"work")
    report, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    result = report["machines"][0]
    assert code and len(result["copy_commands"]) == count
    assert result["left_behind"]["changed_paths"] == sorted(names)
    for name, cmd in zip(sorted(names), result["copy_commands"], strict=True):
        assert cmd in swap.display(report)
        if os.name != "nt":
            assert shlex.split(cmd)[-2:] == [
                f"dev-old.dbr:/workspace/{name}",
                f"dev.dbr:/workspace/{name}-from-dev-old",
            ]


def test_timer_uses_the_verified_manifest_after_git_refresh(swapped, disks, monkeypatch):
    from dot_bridge import compute_replace_old as old

    roots, git = disks
    row = swapped.rows[OLD]
    note = row["compute"]["replacement_old"]
    monkeypatch.setattr(old, "other_finding", lambda *args: None)
    index = roots[OLD] / "project/.git/index"
    before = index.read_bytes()
    assert not git(OLD, "status", "--porcelain")
    assert index.read_bytes() != before
    assert old.check(swapped.manager, OLD, row, note) is None
    (roots[OLD] / "project/tracked").write_text("new work")
    assert "/workspace/project/tracked" in old.check(swapped.manager, OLD, row, note)


def test_retirement_reports_a_top_level_deletion_from_a_legacy_handover(swapped, disks):
    roots, _ = disks
    swapped.rows[OLD]["compute"]["replacement_old"].pop("handover_manifest")
    for path in (roots[OLD] / "project").rglob("*"):
        path.chmod(0o700)  # Windows deletes no read-only file, and Git makes its objects read-only.
    shutil.rmtree(roots[OLD] / "project")
    result, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    assert code == 1 and OLD in swapped.rows
    assert result["machines"][0]["left_behind"]["changed_paths"] == ["project"]
    assert not result["machines"][0]["copy_commands"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux byte filenames")
def test_retirement_refuses_an_unencodable_nested_copy_operand(swapped, disks):
    path = disks[0][OLD] / "project" / os.fsdecode(b"late-\xff")
    path.write_bytes(b"late work")
    with pytest.raises(BridgeError) as caught:
        swap.command(swapped.manager, "dev", end_old=True, yes=True)
    assert caught.value.code == "replacement_unverified"
    assert r"late-\udcff" in str(caught.value)
    assert OLD in swapped.rows and path.read_bytes() == b"late work"


def test_expiry_guard_requires_the_handover_disk_identity(swapped, monkeypatch):
    row = swapped.rows[OLD]
    note = row["compute"]["replacement_old"]
    note.pop("new_disk")
    row["compute"]["grant"] = time.time() + 600
    swapped.rows[NEW]["compute"]["workspace_id"] = "different"
    swapped.seen, swapped.files, swapped.there = CLEAN, dict(note["files"]), []
    monkeypatch.setattr(left, "has_copy", has_copy)
    monkeypatch.setattr(left.compute_fleet_look, "on_machine", lambda *a: dict(exit_code=0, stdout="different"))
    monkeypatch.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, data=[], repositories=[]))
    finding = swap.compute_replace_old.check(swapped.manager, OLD, row, note)
    assert finding == "no verified replacement disk with a grant beyond this one"


@pytest.mark.skipif(os.name == "nt", reason="The replacement workspace is on Linux")
def test_late_internal_symlink_has_a_copyable_source(swapped, disks):
    from dot_bridge import copy_files

    project = disks[0][OLD] / "project"
    (project / "latest").symlink_to("tracked")
    result, code = swap.command(swapped.manager, "dev", end_old=True, yes=True)
    machine = result["machines"][0]
    assert code and machine["left_behind"]["changed_paths"] == ["project/latest"]
    (command,) = machine["copy_commands"]
    source = command.split("dev-old.dbr:/workspace/", 1)[1].split()[0]
    rows = copy_files.inventory(disks[0][OLD] / source)
    assert ["latest"] in [parts for parts, _, _ in rows]


def test_retirement_cannot_silently_ignore_requested_setup(swapped, tmp_path):
    swapped.seen, swapped.files = CLEAN, {"kept": "1"}
    script = tmp_path / "setup.sh"
    script.write_bytes(b"exit 1")
    with pytest.raises(BridgeError, match="--setup"):
        swap.command(swapped.manager, "dev", yes=True, end_old=True, setup_file=script)
    assert OLD in swapped.rows and NEW in swapped.rows and not swapped.order
