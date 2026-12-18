import json

import pytest

from dot_bridge.env_access import Environments
from dot_bridge.errors import BridgeError

FIRST = "env-" + "a" * 32
SECOND = "env-" + "b" * 32


def test_damaged_neighbor_survives_update_and_removal(tmp_path):
    manager = Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True)
    row = {"mode": "draft", "state": "unverified_stopped"}
    manager.path.write_text(json.dumps({FIRST: row, SECOND: []}))

    errors = {}
    assert manager.records(errors=errors) == {FIRST: dict(row, state="cleanup_pending", release_pending=True)}
    assert errors == {"lease " + SECOND: "invalid_registry"}
    with pytest.raises(BridgeError):
        manager.records()
    with pytest.raises(BridgeError):
        manager.record(SECOND)
    manager._store(FIRST, dict(manager.record(FIRST), last_phase="deleted"))
    assert json.loads(manager.path.read_text())[SECOND] == []
    with pytest.raises(BridgeError):
        manager._store(SECOND, None)
    manager._store(FIRST, None)
    assert json.loads(manager.path.read_text()) == {SECOND: []}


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
