from copy import deepcopy
import pytest

from dot_bridge.errors import BridgeError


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
    assert rows["old"]["compute"]["alias"] == "dev-old"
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
    with pytest.raises(BridgeError) as caught:
        transfer(rows, receipt())
    assert caught.value.code == ("conflict" if "fleet" in change else "replacement_disk_changed")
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

    def read():
        return deepcopy(rows)

    manager = SimpleNamespace(home=tmp_path, lock=nullcontext(), records=read, _read_lease_map=read, _save=commit)
    monkeypatch.setattr(end.compute_draft, "state", lambda *a: nullcontext())
    monkeypatch.setattr(end.compute_draft, "local", lambda *a: None)
    end.handover(manager, item)


def test_a_replaced_machine_is_not_announced_as_fit_again():
    from dot_bridge.event_sources import lease_changes

    before = dict(alias="dev", event_state={"unfit": True})
    after = dict(before, alias="dev-old", event_state={"unfit": True}, replacement_old={"id": "op"})
    assert not [kind for kind, *_ in lease_changes("env-" + "a" * 32, before, after, 0) if "fit" in kind]
    assert "unfit" not in (after.get("event_state") or {})


def test_handover_keeps_what_the_registry_reserves_for_released_timers(tmp_path, monkeypatch):
    import json
    import time
    from contextlib import nullcontext
    from dot_bridge import compute_draft, compute_replace_end as end
    from dot_bridge.env_access import Environments

    old, new, other = ("env-" + letter * 32 for letter in "abc")
    rows, item = records(), receipt()
    item.update(handle=old, generation=old)
    item["candidates"]["spare"]["handle"] = new
    now = time.time()
    neighbour = dict(alias="other", ttl_seconds=3600, quiet_until=now + 86400)
    manager = Environments(tmp_path, None, None)
    for handle, member in ((old, rows["old"]["compute"]), (new, rows["new"]["compute"]), (other, neighbour)):
        member.update(schema=compute_draft.SCHEMA, generation=handle, grant=now + 7200)
        manager._store(handle, dict(mode="draft", state="running", compute=member))
    before = json.loads(manager.path.read_text())[other]
    assert "before_emergency" in before["compute"]["renewal"] and "before_quiet" in before["compute"]["keep"]
    monkeypatch.setattr(end.compute_draft, "state", lambda *a: nullcontext())
    monkeypatch.setattr(end.compute_draft, "local", lambda *a: None)
    end.handover(manager, item)
    stored = json.loads(manager.path.read_text())
    assert [stored[handle]["compute"]["alias"] for handle in (old, new)] == ["dev-old", "dev"]
    assert stored[other] == before
    assert "before_emergency" in stored[old]["compute"]["renewal"]


def test_a_held_lease_keeps_its_past_renewal_limit_after_handover():
    from dot_bridge import compute_lifecycle as life, compute_replace_end as end

    rows, item = records(), receipt()
    rows["old"]["compute"].update(service_allocated_at=1.75, ttl_seconds=3, keep={"until": None})
    end.transfer(rows, item)
    assert life.renewal_target(rows["new"]) == 4.75
    assert life.kept_until(rows["new"]) == life.FOREVER
    # An older sibling can extend the ordinary TTL and thereby supersede this receipt.
    rows["new"]["compute"]["ttl_seconds"] = 100
    assert life.renewal_target(rows["new"]) == 120


def test_unpublished_group_intent_moves_in_the_registry_transaction():
    from dot_bridge.compute_replace_end import transfer

    rows, item = records(), receipt()
    intent = {"name": "team", "since": 1.25, "by": None}
    rows["old"]["compute"]["group"] = intent.copy()
    item["group"] = intent.copy()
    assert transfer(rows, item)
    assert "group" not in rows["old"]["compute"]
    assert rows["new"]["compute"]["group"] == intent
    # A lost registry reply may be followed by the timer publishing the new door.
    rows["new"]["compute"]["group"].update(client="published", revision=2)
    assert not transfer(rows, item)


def test_group_changed_since_reserve_keeps_both_names():
    from dot_bridge.compute_replace_end import transfer

    rows, item = records(), receipt()
    rows["old"]["compute"]["group"] = {"name": "team", "revision": 2, "client": "published"}
    before = deepcopy(rows)
    with pytest.raises(BridgeError, match="changed"):
        transfer(rows, item)
    assert rows == before


def test_older_cleanup_cannot_remove_the_only_verified_copy():
    from dot_bridge import compute_draft, compute_replace_end as end

    rows, item = records(), receipt()
    for row in rows.values():
        row["compute"]["schema"] = compute_draft.SCHEMA
    end.transfer(rows, item)
    dest = rows["new"]
    assert dest["compute"]["schema"] != compute_draft.SCHEMA
    assert not compute_draft.other_build(dest)


def test_revoked_and_cleared_share_does_not_block_a_replacement():
    from dot_bridge.compute_replace_end import eligible

    eligible({"shares": {"old": {"ended": 1, "until": 1, "cleared": True}}})


def test_missing_source_row_does_not_confirm_a_release(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_fleet_look, compute_replace_end as end
    from dot_bridge.errors import BridgeError

    item = receipt()
    writes = []
    manager = SimpleNamespace(record=lambda _: None, released_status=lambda _: {"replacement_retire": "another"})
    monkeypatch.setattr(compute_fleet_look, "change", lambda *a: writes.append(a))
    with pytest.raises(BridgeError, match="release receipt"):
        end.finish_target(manager, item)
    assert not writes


def test_published_group_transfers_intent_and_keeps_source_pair_until_ack():
    from dot_bridge.compute_replace_end import transfer

    rows, item = records(), receipt()
    item["end_old"] = True
    intent = {"name": "team", "since": 10, "by": "owner"}
    rows["old"]["compute"]["group"] = dict(intent, revision=8, client="old-key", pair="old-pair", expires=100)
    item["group"] = intent.copy()
    assert transfer(rows, item)
    assert rows["new"]["compute"]["group"] == intent
    assert rows["old"]["compute"]["replacement_door"]["expires"] == 100
    from dot_bridge import compute_draft

    assert not compute_draft.other_build(rows["old"])
    assert rows["old"]["compute"]["schema"] != compute_draft.SCHEMA
    assert not transfer(rows, item)


def test_replayed_group_publication_requires_distinct_candidate_keys(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end

    rows, item = records(), receipt()
    item["group"] = dict(name="team")
    rows["old"]["compute"]["group"] = dict(
        name="team", client="source-client", host="source-host", revision=3, expires=1
    )
    end.transfer(rows, item)
    rows["new"]["compute"]["group"].update(host="source-host", client="other", told="updated")
    svc = SimpleNamespace(home="profile", record=rows.get)
    crew = {"dev": dict(worker="new", place="profile", host="source-host", client="other")}
    monkeypatch.setattr(end.compute_group, "members", lambda *a: (crew, True))
    monkeypatch.setattr(end.compute_group, "leases", lambda *a: ([("profile", "new", rows["new"])], True))
    monkeypatch.setattr(end.compute_group, "digest", lambda *_: "updated")
    with pytest.raises(BridgeError, match="key"):
        end.confirm_group(svc, item)


@pytest.mark.parametrize(
    "old_route,new_route", [("login_pair", "login_pair"), ("login_pair", "pair"), ("pair", "login_pair")]
)
def test_replacement_rejects_a_reused_login_route(monkeypatch, old_route, new_route):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end
    from dot_bridge.errors import BridgeError

    rows, item = records(), receipt()
    item["group"] = {"name": "team"}
    rows["old"]["compute"]["group"] = dict(name="team", revision=3, **{old_route: "reused-route"})
    end.transfer(rows, item)
    rows["new"]["compute"]["group"].update(
        host="fresh-host", client="fresh-client", told="ready", **{new_route: "reused-route"}
    )
    manager = SimpleNamespace(home="profile", record=rows.get)
    crew = {"dev": dict(worker="new", place="profile", host="fresh-host")}
    monkeypatch.setattr(end.compute_group, "members", lambda *a: (crew, True))
    monkeypatch.setattr(end.compute_group, "leases", lambda *a: ([("profile", "new", rows["new"])], True))
    monkeypatch.setattr(end.compute_group, "digest", lambda *a: "ready")
    with pytest.raises(BridgeError, match="own keys and pair") as caught:
        end.confirm_group(manager, item)
    assert caught.value.code == "replacement_unverified"


def test_publish_checks_the_ack_returned_by_this_sync(monkeypatch):
    from types import SimpleNamespace
    from copy import deepcopy
    from dot_bridge import compute_replace_end as end

    rows, item = records(), receipt()
    item["group"] = {"name": "team"}
    rows["new"]["compute"]["group"] = dict(name="team")
    svc = SimpleNamespace(home="profile", record=lambda w: deepcopy(rows[w]))
    note = rows["new"]["compute"]["group"]
    monkeypatch.setattr(end.compute_group, "sync", lambda *a: note.update(told="new", host="new-key", client="mine"))
    monkeypatch.setattr(end.compute_group, "spread", lambda *a: None)
    crew = {"dev": dict(worker="new", place="profile", host="new-key")}
    monkeypatch.setattr(end.compute_group, "members", lambda *a: (crew, True))
    monkeypatch.setattr(end.compute_group, "leases", lambda *a: ([("profile", "new", rows["new"])], True))
    monkeypatch.setattr(end.compute_group, "digest", lambda *_: "new")
    end.confirm_group(svc, item, publish=True)


def test_generated_guest_ssh_name_follows_handover_and_keeps_disk_identity():
    from dot_bridge import compute_session as session, compute_replace_end as end

    old, new = ("env-" + c * 32 for c in "ab")
    rows, item = records(), receipt()
    rows = {old: rows["old"], new: rows["new"]}
    original, fresh = ["2v4g8d-draft-" + n * 17 for n in "12"]
    for h, name in ((old, original), (new, fresh)):
        m = rows[h]["compute"]
        m.update(
            generation=h,
            guest_options={},
            guest_allocation=dict(cpus=1, mem_mib=1, disk_bytes=1),
            uml_identity=dict(name=name, machine_id=m["workspace_id"]),
        )
    rows[old]["compute"].pop("alias")
    rows[old]["compute"]["group"] = item["group"] = {"name": "team"}
    item.update(alias=None, handle=old)
    item["candidates"]["spare"]["handle"] = new
    end.transfer(rows, item)
    from dot_bridge import compute_group

    assert compute_group.label_of(new, rows[new]) == old
    assert session.guest_aliases(rows)[original] == new
    assert session.guest_aliases(rows)[fresh] == old
    assert rows[new]["compute"]["uml_identity"]["name"] == fresh


@pytest.mark.parametrize("expired", [False, True])
def test_absent_peer_delays_old_door_until_pair_expires(monkeypatch, expired):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end

    rows, item = records(), receipt()
    item["group"] = {"name": "team"}
    rows["old"]["compute"]["group"] = dict(name="team", revision=3, expires=100, others=["far"])
    end.transfer(rows, item)
    rows["new"]["compute"]["group"].update(told="ready", host="destination", client="own")
    crew = {"dev": dict(worker="new", place="profile", host="destination", client="own")}
    svc = SimpleNamespace(home="profile", record=rows.get)
    from dot_bridge import runtime_env

    monkeypatch.setattr(end.time, "time", lambda: 100 if expired else 99)
    monkeypatch.setattr(runtime_env, "_SKEW", {})
    monkeypatch.setattr(runtime_env, "_sample_clock", lambda: 0)
    runtime_env.note_clock_offset(0, "date_header")
    monkeypatch.setattr(end.compute_group, "members", lambda *a: (crew, True))
    monkeypatch.setattr(end.compute_group, "leases", lambda *a: ([("profile", "new", rows["new"])], True))
    monkeypatch.setattr(end.compute_group, "digest", lambda *_: "ready")
    if expired:
        end.confirm_group(svc, item)
    else:
        with pytest.raises(BridgeError, match="confirmed"):
            end.confirm_group(svc, item)


@pytest.mark.parametrize("action", ["replace", "down", "save"])
def test_second_pc_keeps_a_winner_while_handover_is_open(tmp_path, monkeypatch, action):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_end as end
    from dot_bridge.errors import BridgeError
    from dot_bridge import compute_lifecycle as life, compute_replace as swap, compute_session, compute_unsaved

    rows, item = records(), receipt()
    end.transfer(rows, item)
    manager = SimpleNamespace(path=tmp_path / "leases", home=tmp_path, record=rows.get, records=lambda: rows)
    monkeypatch.setattr(compute_session, "resolve_handle", lambda *args, **kw: "new")
    if action == "replace":
        with pytest.raises(BridgeError) as refused:
            swap.snapshot(manager, "dev")
        assert refused.value.code == "replacement_pending"
    else:
        monkeypatch.setattr(life, "command", lambda *a, **kw: pytest.fail("retired the active winner"))
        monkeypatch.setattr(compute_unsaved, "refusal", lambda m, r, w, reason, detail, step: ({"detail": detail}, 1))
        report, code = life.down(
            manager, "dev", lambda _: None, saved_source={"token": "saved"} if action == "save" else None
        )
        assert code and "handover" in report["detail"]


def test_switch_preserves_machine_definitions():
    from dot_bridge.compute_replace_end import transfer

    rows, item = records(), receipt()
    specs = {"machine_spec": {"files": ["eA=="]}, "machine_spec_created": {"files": ["eQ=="]}}
    rows["old"]["compute"].update(specs)
    assert transfer(rows, item)
    assert all(rows["new"]["compute"].get(key) == value for key, value in specs.items())
