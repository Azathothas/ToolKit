# SPDX-License-Identifier: 0BSD
"""Historical clients may still manage neighbouring leases during a replacement retirement."""

import subprocess
import sys

import history
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_draft, compute_lifecycle


@pytest.mark.parametrize(
    "ref",
    ["dot-bridge-v0.1.17", "dot-bridge-v0.1.18", "dot-bridge-v0.1.19", "dot-bridge-v0.2.0", "c921732b", "d59e44d1"],
)
@pytest.mark.parametrize("publishing", [False, True])
def test_older_client_preserves_the_guard_and_can_write_a_neighbour(lease, tmp_path, ref, publishing):  # noqa: F811
    m = lease.m
    token = "a" * 24
    row = m.record(HANDLE)
    row["compute"]["replacement_retire"] = token
    if publishing:
        row["compute"].update(schema=compute_draft.REPLACEMENT_SOURCE, replacement_access="work")
    m._store(HANDLE, row)
    source = {"replacement": {"id": token, "handle": HANDLE}}
    if not publishing:
        compute_lifecycle.request_retirement(m, HANDLE, False, saved_source=source)
    before = m.record(HANDLE)
    assert not compute_draft.other_build(before)
    folder = tmp_path / "release"
    history.unpack(folder, ref, "src/dot_bridge", "cloud_worker")
    other = "env-" + "f" * 32
    script = """
from pathlib import Path
import sys
sys.path.insert(0,sys.argv[1])
from dot_bridge.env_access import Environments
m=Environments(Path(sys.argv[2]),None,None)
row=m.records()[sys.argv[3]]
try:
    from dot_bridge import compute_draft
except ImportError:
    assert row['identity_conflict']
else:
    assert compute_draft.other_build(row), "older timer can claim this retirement"
m._store(sys.argv[4],dict(mode="draft",state="starting",created=1))
"""
    subprocess.run([sys.executable, "-IB", "-c", script, str(folder / "src"), str(m.home), HANDLE, other], check=True)
    assert m.record(HANDLE) == before and m.record(other)["state"] == "starting"


def test_changed_source_at_final_discard_cancels_the_durable_retirement(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_save, compute_replace_end as end
    from dot_bridge.errors import BridgeError

    m = lease.m
    token = "b" * 24
    target = "env-" + "f" * 32
    row = m.record(HANDLE)
    row["compute"].update(workspace_id="s", replacement_retire=token)
    m._store(HANDLE, row)
    member = dict(row["compute"], generation=target, workspace_id="d", replacement_id=token, replacement_receipt=token)
    m._store(target, dict(mode="draft", state="running", compute=member))
    source = {
        "replacement": dict(
            id=token,
            handle=HANDLE,
            target="--unfit",
            disk="s",
            winner="spare",
            candidates={"spare": {"handle": target, "disk": "d"}},
            files={"work": "a" * 64},
        )
    }
    compute_lifecycle.request_retirement(m, HANDLE, False, saved_source=source)
    monkeypatch.setattr(end.compute_unsaved, "look", lambda *a: dict(complete=True, repositories=[], data=[]))
    monkeypatch.setattr(end, "holdings", lambda *a: None)
    monkeypatch.setattr(end.work, "workspace_idle", lambda *a: None)
    monkeypatch.setattr(end.work, "remote", lambda *a: {})
    monkeypatch.setattr(end.work, "inventory", lambda m, i, w: {"work": ("a" if w == target else "b") * 64})
    with pytest.raises(BridgeError) as exc:
        compute_save.check_before_discard(m, HANDLE, m.record(HANDLE))
    assert exc.value.code == "saved_source_changed" and exc.value.details["replacement_target"] == "--unfit"
    row = m.record(HANDLE)
    assert row["state"] == "running" and row["compute"]["schema"] == compute_draft.SCHEMA
    assert "saved_source" not in row["compute"] and "discard_revision" not in row
    assert m.record(target)["state"] == "running"


def test_later_reap_protects_the_verified_destination_until_discard(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_writers
    from dot_bridge.errors import BridgeError

    m = lease.m
    target = "env-" + "f" * 32
    row = m.record(HANDLE)
    token = "b" * 24
    row["compute"].update(replacement_retire=token)
    m._store(HANDLE, row)
    m._store(
        target,
        dict(row, compute=dict(row["compute"], generation=target, replacement_receipt=token, workspace_id="disk")),
    )
    item = dict(id=token, handle=HANDLE, winner="candidate", candidates={"candidate": dict(handle=target, disk="disk")})
    compute_lifecycle.request_retirement(m, HANDLE, False, saved_source={"replacement": item})

    class Checked(Exception):
        pass

    def discard_path(manager, worker, row):
        with pytest.raises(BridgeError, match="inspecting"):
            with compute_writers.activity(manager, target, "copy"):
                pass
        with pytest.raises(BridgeError, match="still running"):
            compute_writers.require_idle(manager, target)
        raise Checked()

    monkeypatch.setattr(compute_draft, "settle_lost_create", discard_path)
    with pytest.raises(Checked):
        compute_draft.stop(m, HANDLE, m.record(HANDLE))
    with compute_writers.activity(m, target, "copy"):
        pass


def test_final_scan_rechecks_writers_that_open_during_hashing(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end
    from dot_bridge.errors import BridgeError

    item = dict(id="op", handle="old", winner="spare", candidates={"spare": {"handle": "new"}}, files={})
    manager = SimpleNamespace(record=lambda _: {"state": "running", "compute": {"replacement_receipt": "op"}})
    source = {"compute": {"replacement_retire": "op"}}
    monkeypatch.setattr(end.compute_unsaved, "look", lambda *a: dict(repositories=[], data=[], complete=True))
    monkeypatch.setattr(end, "holdings", lambda *a: None)
    monkeypatch.setattr(end, "check_stopped", lambda *a: None)
    opened = []
    monkeypatch.setattr(end.work, "verify", lambda *a: opened.append("writer"))

    def idle(*args):
        if opened:
            raise BridgeError("A writer opened the workspace.", code="lease_writer_active")

    monkeypatch.setattr(end.work, "workspace_idle", idle)
    with pytest.raises(BridgeError, match="writer opened"):
        end.before_discard(manager, "old", source, item)


def test_external_publication_reserves_source_retirement_for_the_journal(lease):  # noqa: F811
    from dot_bridge.errors import BridgeError

    m = lease.m
    row = m.record(HANDLE)
    row["compute"].update(replacement_retire="op", replacement_access="work")
    m._store(HANDLE, row)
    with pytest.raises(BridgeError, match="replace work"):
        compute_lifecycle.request_retirement(m, HANDLE, False)
    assert m.record(HANDLE)["state"] == "running"


def test_a_replacement_can_end_a_source_on_which_jobs_ran(lease):  # noqa: F811
    from dot_bridge.errors import BridgeError

    m = lease.m
    row = m.record(HANDLE)
    row["compute"].update(replacement_retire="c" * 24, job_generation=3)
    m._store(HANDLE, row)
    with pytest.raises(BridgeError) as refused:
        compute_lifecycle.request_retirement(m, HANDLE, False, saved_source={"token": "d" * 32})
    assert refused.value.code == "saved_job_changed" and m.record(HANDLE)["state"] == "running"
    item = dict(id="c" * 24, handle=HANDLE, winner="new", candidates={"new": dict(handle="env-" + "f" * 32, disk="d")})
    compute_lifecycle.request_retirement(m, HANDLE, False, saved_source={"replacement": item})
    assert m.record(HANDLE)["state"] == "cleanup_pending"


@pytest.mark.parametrize("answer", [(["box"], True), ([], False)])
def test_stopped_container_or_unknown_scan_blocks_later_discard(monkeypatch, answer):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end, compute_replace_left as left
    from dot_bridge.errors import BridgeError

    item = dict(id="op", handle="old", winner="spare", candidates={"spare": {"handle": "new"}}, files={})
    manager = SimpleNamespace(record=lambda _: {"state": "running", "compute": {"replacement_receipt": "op"}})
    source = {"compute": {"replacement_retire": "op"}}
    monkeypatch.setattr(end.compute_unsaved, "look", lambda *a: dict(repositories=[], data=[], complete=True))
    monkeypatch.setattr(end, "holdings", lambda *a: None)
    monkeypatch.setattr(end.work, "workspace_idle", lambda *a: None)
    monkeypatch.setattr(end.work, "verify", lambda *a: None)
    monkeypatch.setattr(left, "ask", lambda *a: answer)
    with pytest.raises(BridgeError, match="container"):
        end.before_discard(manager, "old", source, item)


@pytest.mark.parametrize("change", ["new", "edited", "incomplete", "truncated", "unchanged"])
def test_later_discard_checks_outside_files_again(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end, compute_replace_left as left
    from dot_bridge.errors import BridgeError

    item = dict(
        id="op",
        handle="old",
        winner="spare",
        candidates={"spare": dict(handle="new", disk="n")},
        disk="o",
        setup=None,
        stage="handover",
        end_old=True,
        files={},
    )
    member = {"state": "running", "compute": {"replacement_receipt": "op"}}
    manager = SimpleNamespace(home=tmp_path, record=lambda _: member)
    source = {"compute": {"replacement_retire": "op"}}
    monkeypatch.setattr(end.compute_unsaved, "look", lambda *a: dict(repositories=[], data=[], complete=True))
    monkeypatch.setattr(end, "holdings", lambda *a: None)
    monkeypatch.setattr(end.work, "workspace_idle", lambda *a: None)
    monkeypatch.setattr(end.work, "verify", lambda *a: None)
    seen = dict(home="/data", files={"/data/note": "one"}, complete=True, more=0)

    def ask(manager, worker, verb, *args):
        return {"list": seen, "digests": {}, "stopped": ([], True)}[verb]

    monkeypatch.setattr(left, "ask", ask)
    item["left_behind"] = end.left_behind(manager, source, item)
    saved = end.saved_source(item)["replacement"]
    if change == "unchanged":
        end.before_discard(manager, "old", source, saved)
        return
    if change == "new":
        seen["files"]["/data/late"] = "new"
    if change == "edited":
        seen["files"]["/data/note"] = "two"
    seen.update(complete=change != "incomplete", more=int(change == "truncated"))
    with pytest.raises(BridgeError, match="outside"):
        end.before_discard(manager, "old", source, saved)


@pytest.mark.parametrize("problem", [dict(complete=False), dict(more=1), dict(stopped=["box"])])
def test_unverifiable_outside_work_blocks_immediate_handover(tmp_path, monkeypatch, problem):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end, compute_replace_left as left
    from dot_bridge.errors import BridgeError

    item = dict(handle="old", winner="spare", candidates={"spare": dict(handle="new")}, stage="handover", end_old=True)
    seen = dict(home="/data", files={}, complete=True, more=0)
    seen.update(problem)
    monkeypatch.setattr(left, "ask", lambda *a: seen)
    with pytest.raises(BridgeError, match="outside|container"):
        end.left_behind(SimpleNamespace(home=tmp_path), {}, item)


def test_handover_refuses_a_writer_that_opened_during_comparison(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end
    from dot_bridge.errors import BridgeError

    item = dict(handle="old", disk="d", files={}, stage="handover")
    manager = SimpleNamespace(record=lambda _: {"compute": {}})
    sequence = []
    monkeypatch.setattr(end, "identity", lambda *a: None)
    monkeypatch.setattr(end, "holdings", lambda *a, **kw: None)
    monkeypatch.setattr(end, "left_behind", lambda *a: {})
    monkeypatch.setattr(end.work, "verify", lambda *a: sequence.append("compared"))

    def idle(*args):
        if sequence:
            raise BridgeError("Workspace writer active.", code="lease_writer_active")

    monkeypatch.setattr(end.work, "workspace_idle", idle)
    with pytest.raises(BridgeError, match="writer active"):
        end.inspect(manager, item)


@pytest.mark.parametrize("kind", ["source", "destination", "retirement"])
def test_current_client_can_read_a_matching_version_one_receipt(kind):
    member = dict(schema="compute-replace-" + kind + "/1", generation=HANDLE, replacement_retire="op")
    if kind == "source":
        member["replacement_access"] = "work"
    if kind == "destination":
        member.update(replacement_id="op", replacement_receipt="op")
    if kind == "retirement":
        member["saved_source"] = {"replacement": {"id": "op", "handle": HANDLE}}
    assert not compute_draft.other_build(
        dict(state="cleanup_pending" if kind == "retirement" else "running", compute=member)
    )
