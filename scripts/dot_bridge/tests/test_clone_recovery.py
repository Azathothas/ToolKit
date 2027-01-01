# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

import pytest

from dot_bridge import compute_clone_operation as op
from dot_bridge.errors import BridgeError


def test_cancel_recovers_bound_handles_and_releases_source_last(monkeypatch):
    item = dict(
        id="operation",
        handle="old",
        winner="winner",
        names=["winner", "spare"],
        candidates={"winner": {"handle": "new"}, "spare": {}},
        stage="copy",
    )
    rows = {
        h: dict(state="running", compute=dict(alias=n, generation=h, replacement_id="operation", fleet="operation"))
        for h, n in (("new", "winner"), ("other", "spare"))
    }
    rows["old"] = dict(state="running", compute=dict(generation="old", workspace_id="original"))
    released = {}
    manager = SimpleNamespace(records=lambda: rows, record=rows.get, released_status=released.get)
    events = []

    def end(manager, item, name, handle):
        events.append(handle)
        released[handle] = dict(status="released", replacement_id=item["id"])
        rows.pop(handle)

    monkeypatch.setattr(op, "discard", end)
    monkeypatch.setattr(op.replace, "release_source_claim", lambda *a: events.append("release source"))
    op.cancel(manager, item, lambda: None)
    assert set(events[:-1]) == {"new", "other"} and events[-1] == "release source"
    assert item["stage"] == "complete" and item["outcome"] == "cancelled"


def test_cancel_rejects_a_slot_pointing_at_the_source(monkeypatch):
    item = dict(
        id="operation", handle="source", names=["spare"], candidates={"spare": {"handle": "source"}}, stage="admit"
    )
    manager = SimpleNamespace(records=lambda: {}, record=lambda h: {}, released_status=lambda h: {})
    with pytest.raises(BridgeError):
        op.cancel(manager, item, lambda: None)


def test_cancel_preserves_the_only_copied_disk_when_source_has_gone(monkeypatch):
    item = dict(
        id="operation",
        handle="old",
        disk="old-disk",
        winner="spare",
        names=["spare"],
        candidates={"spare": {"handle": "new", "disk": "new-disk"}},
        stage="copy",
    )
    rows = {
        "new": dict(
            state="running",
            compute=dict(
                alias="spare", generation="new", workspace_id="new-disk", replacement_id="operation", fleet="operation"
            ),
        )
    }
    manager = SimpleNamespace(records=lambda: rows, record=rows.get, released_status=lambda _: None)
    monkeypatch.setattr(op, "discard", lambda *a: pytest.fail("discarded sole copy"))
    with pytest.raises(BridgeError) as why:
        op.cancel(manager, item, lambda: None)
    assert why.value.code == "source_gone"


def test_withdrawn_group_keeps_source_identity_for_cancellation(tmp_path):
    from dot_bridge import compute_clone_group
    from contextlib import nullcontext

    top = tmp_path / "group"
    top.mkdir()
    for name in ("host", "client", "authorized_keys", "pair", "known_hosts", "pairs"):
        (top / name).write_text("fixture")
    left = []
    (top / "podnet").touch()
    group = SimpleNamespace(
        TOP=top,
        UNIT="fixture.service",
        SYSTEMD=tmp_path / "absent",
        PODNET=top / "podnet",
        podnet=lambda *args: left.append(args) or SimpleNamespace(returncode=0),
        stored=lambda name: {"name": "primary", "login": {"name": "login"}},
        alone=nullcontext,
        shut=lambda: left.append("stopped"),
        running=lambda: None,
        dials=lambda: iter(()),
        ssh_config=lambda spec: left.append("config"),
    )
    group.door = SimpleNamespace(
        clear=lambda path: path.unlink(missing_ok=True), end=lambda fn: (0, set(fn())), descendants=lambda p: p
    )
    compute_clone_group.park(group)
    assert (top / "host").read_text() == (top / "client").read_text() == "fixture"
    assert not (top / "authorized_keys").exists() and not (top / "pairs").exists()
    assert left == [("stop", "primary"), ("stop", "login"), "stopped", "config"]


def test_cancel_preserves_winner_with_stale_running_source_record(monkeypatch):
    from dot_bridge import compute_clone_transport as transport, compute_writers
    from contextlib import nullcontext

    item = dict(
        id="op",
        handle="old",
        disk="source-disk",
        winner="spare",
        names=["spare"],
        candidates={"spare": {"handle": "new", "disk": "winner-disk"}},
        stage="copy",
        copy_attempted=True,
    )
    rows = {
        "old": dict(state="running", compute=dict(generation="old", workspace_id="source-disk")),
        "new": dict(state="running", compute=dict(alias="spare", generation="new", replacement_id="op", fleet="op")),
    }
    manager = SimpleNamespace(records=lambda: rows, record=rows.get)
    monkeypatch.setattr(compute_writers, "activity", lambda *a: nullcontext())

    def missing(manager, receipt, worker, verb, data):
        assert receipt is item and worker == "old" and verb == "ping"
        raise BridgeError("Disk changed.", code="clone_disk_changed")

    monkeypatch.setattr(transport, "disk_call", missing)
    monkeypatch.setattr(op, "discard", lambda *a: pytest.fail("released the only reachable copy"))
    with pytest.raises(BridgeError, match="candidate") as why:
        op.cancel(manager, item, lambda: None)
    assert why.value.code == "clone_disk_changed" and not item["candidates"]["spare"].get("ended")
