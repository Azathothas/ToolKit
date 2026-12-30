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
    for _ in range(2):
        report, code = compute_clone.command(m, "dev", cancel=True, name=name)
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
