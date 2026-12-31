# SPDX-License-Identifier: 0BSD
"""Use the installed release's own registry reader and writer for overlap checks."""

import json
import os
import sys
from pathlib import Path

from dot_bridge import __version__
from dot_bridge.compute_draft import LeaseRowChanged
from dot_bridge.compute_top import assign
from dot_bridge.env_access import Environments
from dot_bridge.errors import ValidationError
from dot_bridge.sessions import ProjectSessionRegistry
from filelock import FileLock

home = Path(os.environ["CODEX_HOME"])
manager = Environments(home, None, None)
info = json.loads((home / "made.json").read_bytes())
first = info["handles"][info["names"][0]]
foreign = "env-" + "e" * 32
marker = {"extension": [23, {"preserve": True}]}
action = sys.argv[1]
if action == "stale":
    assert __version__ == "0.2.2"
    row = manager.record(first)
    print("ready", flush=True)
    assert sys.stdin.readline().strip() == "write"
    row["compute"]["assigned_to"] = "retained-client"
    try:
        manager._store(first, row)
    except LeaseRowChanged as exc:
        assert exc.code == "environment_unverified" and "compute status" in str(exc)
        assign(home, first, "retained-client")
    print("stored", flush=True)
elif action == "extend-schema":
    assert __version__ == "0.2.3"
    row = manager.record(first)
    row["future_fields"] = row["compute"]["future_fields"] = marker
    manager._store(first, row)
    unknown = json.loads(json.dumps(row))
    unknown["compute"].update(generation=foreign, schema=991, alias="future-lease")
    manager._store(foreign, unknown)
    sessions = ProjectSessionRegistry(home)
    with FileLock(str(sessions.lock_path)):
        data = sessions._read_locked()
        data["projects"]["future-project"] = {"project_id": "future-project", "new_record": marker}
        sessions._write_locked(data)
elif action == "refuse":
    assert __version__ == "0.2.2"
    try:
        assign(home, foreign, "cannot-take")
    except ValidationError as exc:
        assert "managed by this build" in str(exc)
    else:
        raise AssertionError("The old writer accepted an unknown lease schema")
else:
    assert action == "check"
    row = manager.record(first)
    assert row["future_fields"] == row["compute"]["future_fields"] == marker
    assert row["compute"]["assigned_to"] == "retained-client"
    assert manager.record(foreign)["compute"]["schema"] == 991
    data = json.loads(ProjectSessionRegistry(home).store_path.read_bytes())
    assert data["projects"]["future-project"] == {"project_id": "future-project", "new_record": marker}
