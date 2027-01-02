# SPDX-License-Identifier: 0BSD
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from dot_bridge import compute_clone, compute_clone_operation as op, compute_clone_services, compute_clone_transport
from dot_bridge import compute_fleet_look, compute_replace_end as end, compute_session
from test_replace_handover import records


@pytest.fixture
def rig(tmp_path, monkeypatch):
    rows = records()
    old, new = ["env-" + letter * 32 for letter in ("a", "b")]
    for key, handle in (("old", old), ("new", new)):
        rows[handle] = rows.pop(key)
        rows[handle]["compute"]["generation"] = handle
    dest = rows.pop(new)
    m = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", records=lambda **kw: rows, record=rows.get)
    monkeypatch.setattr(compute_clone, "OFFERED", True)
    monkeypatch.setattr(compute_clone, "inspect", lambda *a: {})
    monkeypatch.setattr(
        op.replace, "snapshot", lambda *a: [dict(handle=old, generation=old, alias="dev", disk="disk1", deadline=900)]
    )

    def reserve(manager, item):
        rows[old]["compute"]["replacement_source_claim"] = item["id"]

    monkeypatch.setattr(op.replace, "reserve", reserve)
    monkeypatch.setattr(op.replace.compute_replace_old, "refresh_grant", lambda *a: None)
    starts = []

    def admit(manager, item, save, say):
        starts.append(item["id"])
        rows[new] = dest
        name = item["names"][0]
        dest["compute"].update(alias=name, fleet=item["id"], replacement_id=item["id"])
        for n in item["names"]:
            item["candidates"][n] = dict(handle=new if n == name else n, disk="disk2", ready=True)
        save()

    monkeypatch.setattr(op.candidates, "admit", admit)
    monkeypatch.setattr(op.candidates, "measure", lambda m, i: i.update(winner=i["names"][0]))

    def spares(m, i, save):
        for n in i["names"][1:]:
            i["candidates"][n]["ended"] = True

    monkeypatch.setattr(op.candidates, "spares", spares)
    monkeypatch.setattr(end, "exclusion", lambda *a: nullcontext())
    monkeypatch.setattr(op.replace.work, "workspace_idle", lambda *a: None)
    monkeypatch.setattr(
        compute_clone_transport, "stage", lambda *a: dict(activation=dict(state="verified", name_moved=False))
    )
    monkeypatch.setattr(compute_clone_transport, "pause_writers", lambda *a: nullcontext(({}, lambda: None)))
    monkeypatch.setattr(compute_clone_transport, "clean_source", lambda manager, item: None)
    monkeypatch.setattr(compute_clone_services, "prove", lambda m, i, c: c["activation"])
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(rows[h]["compute"]))
    monkeypatch.setattr(compute_session, "write_ssh_names", lambda *a: None)
    return m, rows, old, new, starts


@pytest.mark.parametrize("name", [None, "branch"])
def test_lost_registry_ack_replays_publication_without_another_batch(rig, monkeypatch, name):
    m, rows, old, new, starts = rig

    def handover(manager, item):
        assert end.transfer(rows, item)
        raise KeyboardInterrupt

    monkeypatch.setattr(end, "handover", handover)
    interrupted, code = compute_clone.command(m, "dev", yes=True, name=name)
    assert code == 130 and interrupted["stage"] == "handover"
    for _ in range(2):
        result, code = compute_clone.command(m, "dev", yes=True, name=name)
        assert code == 0 and result["state"] == "cloned" and result["new_handle"] == new
    assert len(starts) == 1
    assert rows[old]["compute"]["alias"] == ("dev" if name else "dev-old")
    assert rows[new]["compute"]["alias"] == (name or "dev")


@pytest.mark.parametrize("name", [None, "branch"])
def test_cancel_after_lost_registry_ack_restores_the_source(rig, monkeypatch, name):
    m, rows, old, new, starts = rig
    from dot_bridge import compute_writers

    monkeypatch.setattr(compute_writers, "activity", lambda *args: nullcontext())
    monkeypatch.setattr(compute_clone_transport, "disk_call", lambda *args: True)
    prior = dict(rows[old]["compute"])
    releases = {}
    m.released_status = releases.get

    def handover(manager, item, *, change=None):
        if change:
            assert change(rows, item)
        else:
            assert end.transfer(rows, item)
            raise KeyboardInterrupt

    monkeypatch.setattr(end, "handover", handover)

    def discard(manager, item, candidate, handle):
        assert handle == new and rows[new]["compute"]["alias"] == candidate
        releases[handle] = dict(status="released", replacement_id=item["id"])
        del rows[handle]

    monkeypatch.setattr(op, "discard", discard)
    _, code = compute_clone.command(m, "dev", yes=True, name=name)
    assert code == 130
    # Publication makes the new disk writable even if acknowledgement was lost.
    rows[new]["work"] = "written after publication"
    for options in ({}, {"cancel_handle": old}):
        report, code = compute_clone.command(m, "dev", cancel=True, name=name, **options)
        assert code == 1 and report["reason"] == "conflict"
        assert new in report["detail"] and rows[new]["compute"]["alias"] == (name or "dev")
        assert rows[new]["work"] and not releases
        assert not op.journal(m.path.parent, "dev", name).read()["sources"][0].get("cancelling")
    for _ in range(2):
        report, code = compute_clone.command(m, "dev", cancel=True, name=name, cancel_handle=new)
        assert code == 0 and report["state"] == "cancelled"
        assert all(c.get("ended") for c in report["candidates"])
    assert len(starts) == 1
    for k, v in prior.items():
        assert rows[old]["compute"][k] == v


@pytest.mark.parametrize("name", [None, "branch"])
def test_completed_clone_keeps_original_until_person_ends_it(rig, monkeypatch, name):
    from dot_bridge import compute_lifecycle as life

    m, rows, old, new, _ = rig
    monkeypatch.setattr(end, "handover", lambda manager, item: end.transfer(rows, item))
    report, code = compute_clone.command(m, "dev", yes=True, name=name)
    assert code == 0 and report["state"] == "cloned"
    assert life.kept_until(rows[old]) == life.FOREVER


@pytest.mark.parametrize("name", [None, "branch"])
def test_completed_receipt_reports_when_person_has_ended_original(rig, monkeypatch, name):
    m, rows, old, new, starts = rig
    monkeypatch.setattr(end, "handover", lambda manager, item: end.transfer(rows, item))
    _, code = compute_clone.command(m, "dev", yes=True, name=name)
    assert code == 0
    del rows[old]
    result, code = compute_clone.command(m, "dev", yes=True, name=name)
    assert code == 0 and result["new_handle"] == new and len(starts) == 1
    assert result["source_state"] == "unrecorded" and result["destination_state"] == "running"
    assert "Both leases remain running" not in result["detail"]


def test_only_final_pass_and_handover_exclude(rig, monkeypatch):
    from contextlib import contextmanager

    seen = []

    @contextmanager
    def exclude(*args, **kw):
        seen.append("locked")
        yield
        seen.append("released")

    def stage(manager, item, final):
        seen.append("first")
        final()
        seen.append("second")
        return dict(activation=dict(state="verified", name_moved=False))

    monkeypatch.setattr(end, "exclusion", exclude)
    monkeypatch.setattr(compute_clone_transport, "stage", stage)

    def handover(manager, item):
        seen.append("handover")
        assert end.transfer(rig[1], item)

    monkeypatch.setattr(end, "handover", handover)
    assert compute_clone.command(rig[0], "dev", yes=True)[1] == 0
    assert seen == ["first", "locked", "second", "handover", "released"]


def test_job_started_during_bulk_copy_blocks_final_ack(rig, monkeypatch):
    from dot_bridge.errors import BridgeError

    manager, rows, old, _, _ = rig
    monkeypatch.setattr(end, "exclusion", lambda *args, **kwargs: nullcontext())

    def stage(manager, item, final):
        rows[old]["compute"]["job_generation"] = 1
        final()
        pytest.fail("final pass acknowledged with a running job")

    def holdings(manager, row, files):
        assert row == rows[old]
        raise BridgeError("A job still runs.", code="job_runs")

    monkeypatch.setattr(compute_clone_transport, "stage", stage)
    monkeypatch.setattr(end, "holdings", holdings)
    report, code = compute_clone.command(manager, "dev", yes=True)
    assert code == 1 and report["reason"] == "job_runs" and report["stage"] == "copy"


def test_list_names_resume_after_registry_handover(rig, monkeypatch):
    from dot_bridge.compute_replace_plan import clone_notice

    manager, rows, old, new, _ = rig

    def interrupted(manager, item):
        assert end.transfer(rows, item)
        raise KeyboardInterrupt

    monkeypatch.setattr(end, "handover", interrupted)
    _, code = compute_clone.command(manager, "dev", yes=True)
    assert code == 130
    for handle in (old, new):
        assert "compute clone dev --yes" in (clone_notice(manager.path.parent, rows[handle]["compute"]) or "")


def test_guest_writers_held_through_handover(rig, monkeypatch):
    from contextlib import contextmanager

    events = []

    @contextmanager
    def pause(manager, item):
        events.append("paused")
        try:
            yield {"unpaused": ["busy.service"]}, lambda: events.append("checked")
        finally:
            events.append("released")

    def stage(manager, item, final):
        final()
        events.append("copy")
        return dict(activation=dict(state="verified", name_moved=False))

    def interrupted(manager, item):
        events.append("handover")
        raise KeyboardInterrupt

    monkeypatch.setattr(end, "exclusion", lambda *a, **k: nullcontext())
    monkeypatch.setattr(compute_clone_transport, "pause_writers", pause, raising=False)
    monkeypatch.setattr(compute_clone_transport, "stage", stage)
    monkeypatch.setattr(end, "handover", interrupted)
    report, code = compute_clone.command(rig[0], "dev", yes=True)
    assert events == ["paused", "copy", "checked", "handover", "released"]
    assert code == 130 and report["writers"]["unpaused"] == ["busy.service"]


def test_resume_only_our_units_on_interruption():
    from dot_bridge.compute_clone_pause import pause

    calls = []

    def control(*args):
        if args[0] == "--user":
            return None
        if args[0] == "list-units":
            return (
                "build.timer active"
                if args[-1] == "--type=timer"
                else "build.service active\nssh.service active\nbusy.service active\nprior.service active"
            )
        if args[0] == "show":
            if "FragmentPath" in args:
                return "/etc/systemd/system/" + args[-1]
            return "frozen" if args[-1] == "prior.service" else "running"
        calls.append((args[0], args[-1]))
        return None if args[-1] == "busy.service" else ""

    with pytest.raises(KeyboardInterrupt), pause(control) as report:
        assert report["paused"] == ["system build.timer", "system build.service"]
        assert {"system busy.service", "system ssh.service", "system prior.service"} <= set(report["unpaused"])
        raise KeyboardInterrupt
    assert calls == [
        ("stop", "build.timer"),
        ("freeze", "build.service"),
        ("freeze", "busy.service"),
        ("thaw", "build.service"),
        ("start", "build.timer"),
    ]
