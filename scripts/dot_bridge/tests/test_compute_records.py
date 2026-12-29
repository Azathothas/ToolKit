import json

import pytest

from dot_bridge.env_access import Environments
from dot_bridge.errors import BridgeError

FIRST = "env-" + "a" * 32
SECOND = "env-" + "b" * 32


@pytest.mark.parametrize("damaged", [[], None, 17, {"mode": "draft", "compute": []}])
def test_damaged_neighbor_survives_update_and_removal(tmp_path, damaged):
    manager = Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True)
    row = {"mode": "draft", "state": "unverified_stopped"}
    manager.path.write_text(json.dumps({FIRST: row, SECOND: damaged}))

    errors = {}
    assert manager.records(errors=errors) == {FIRST: dict(row, state="cleanup_pending", release_pending=True)}
    assert errors == {"lease " + SECOND: "invalid_registry"}
    with pytest.raises(BridgeError):
        manager.records()
    with pytest.raises(BridgeError):
        manager.record(SECOND)
    manager._store(FIRST, dict(manager.record(FIRST), last_phase="deleted"))
    assert json.loads(manager.path.read_text())[SECOND] == damaged
    with pytest.raises(BridgeError):
        manager._store(SECOND, None)
    manager._store(FIRST, None)
    assert json.loads(manager.path.read_text()) == {SECOND: damaged}


@pytest.mark.parametrize("raw", ["[]", "{", "null"])
def test_unreadable_lease_file_preserved(tmp_path, raw):
    manager = Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True)
    manager.path.write_text(raw)
    with pytest.raises(BridgeError):
        manager.records(errors={})
    with pytest.raises(BridgeError):
        manager._store(FIRST, {"mode": "draft"})
    assert manager.path.read_text() == raw


@pytest.mark.parametrize(
    "neighbor",
    [
        [],
        None,
        5,
        {"mode": "draft", "compute": 7},
        {"mode": "draft", "compute": {"schema": "future", "guest_options": [3], "uml_identity": 8}},
    ],
)
def test_named_lease_lookup_is_independent_of_a_neighbour(tmp_path, neighbor):
    from dot_bridge import compute_session

    m = Environments(tmp_path, None, None)
    m.path.parent.mkdir(parents=True)
    good = {"mode": "draft", "state": "cleanup_pending", "compute": {"alias": "test-lease"}}
    m.path.write_text(json.dumps({FIRST: good, SECOND: neighbor}))
    assert compute_session.resolve_handle(m, "test-lease") == FIRST
    assert m._read_lease_map()[SECOND] == neighbor


def test_an_unreadable_claim_to_the_same_name_is_not_ignored(tmp_path):
    from dot_bridge import compute_session

    m = Environments(tmp_path, None, None)
    m.path.parent.mkdir(parents=True)
    member = {"alias": "test-lease"}
    rows = {FIRST: {"mode": "draft", "compute": member}, SECOND: {"mode": "unknown", "compute": member}}
    m.path.write_text(json.dumps(rows))
    with pytest.raises(BridgeError):
        compute_session.resolve_handle(m, "test-lease")
