from copy import deepcopy
import pytest


def records():
    return {
        "old": dict(
            state="running",
            compute=dict(
                alias="dev",
                generation="old",
                workspace_id="disk1",
                assigned_to="task",
                quiet_until=100,
                keep={"until": 100},
                ttl_seconds=900,
                service_allocated_at=10,
                admission="admitted",
            ),
        ),
        "new": dict(
            state="running",
            compute=dict(
                alias="spare",
                generation="new",
                workspace_id="disk2",
                fleet="op",
                replacement_id="op",
                ttl_seconds=1000,
                service_allocated_at=20,
                admission="admitted",
            ),
        ),
    }


def receipt():
    return dict(
        id="op",
        handle="old",
        generation="old",
        disk="disk1",
        alias="dev",
        winner="spare",
        candidates={"spare": dict(handle="new", disk="disk2")},
        deadline=910,
    )


def test_switch_preserves_absolute_deadline_and_recovers_ack():
    from dot_bridge.compute_replace_end import transfer

    rows, item = records(), receipt()
    assert transfer(rows, item)
    assert rows["old"]["compute"]["alias"] == "spare"
    got = rows["new"]["compute"]
    assert got["alias"] == "dev" and got["ttl_seconds"] == 890
    assert got["assigned_to"] == "task" and got["quiet_until"] == 100
    assert got["keep"] == {"until": 100}
    assert not transfer(rows, item)


@pytest.mark.parametrize("change", [{"fleet": None}, {"replaced": {"changed": ["boot"]}}, {"workspace_id": "other"}])
def test_foreign_candidate_never_takes_over(change):
    from dot_bridge.compute_replace_end import transfer

    rows = records()
    rows["new"]["compute"].update(change)
    before = deepcopy(rows)
    with pytest.raises(Exception):
        transfer(rows, receipt())
    assert rows == before


def test_registry_write_sees_both_ssh_identities(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end, compute_session as session

    rows, item = records(), receipt()
    for key in ("old", "new"):
        handle = "env-" + ("a" if key == "old" else "b") * 32
        rows[handle] = rows.pop(key)
        rows[handle]["compute"]["generation"] = handle
        if key == "old":
            item["handle"] = item["generation"] = handle
        else:
            item["candidates"]["spare"]["handle"] = handle
    names = session.names_file(tmp_path)
    names.parent.mkdir(parents=True)
    names.write_text(session.ssh_names(tmp_path, rows))

    def commit(updated):
        transition = names.read_text()
        block = [part for part in transition.split("Host ") if part.startswith("dev.dbr\n")]
        for handle in rows:
            assert any(handle in part for part in block), "missing cutover identity"

    manager = SimpleNamespace(home=tmp_path, lock=nullcontext(), records=lambda: deepcopy(rows), _save=commit)
    monkeypatch.setattr(end.compute_draft, "state", lambda *a: nullcontext())
    monkeypatch.setattr(end.compute_draft, "local", lambda *a: None)
    end.handover(manager, item)
