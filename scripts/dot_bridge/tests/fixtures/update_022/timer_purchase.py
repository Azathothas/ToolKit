# SPDX-License-Identifier: 0BSD
"""Installed compute entry points with a local configuration and a counted purchase boundary."""

import json
import os
import time
from pathlib import Path

from dot_bridge import compute_admission, compute_configurations
from dot_bridge.env_access import Environments
from dot_bridge.errors import BridgeError

GUEST = "env-" + "c" * 32


def purchase(manager, *args, **kwargs):
    home = Path(os.environ["CODEX_HOME"])
    note = home / ".dot_bridge/env/compute-timer.work"
    with (home / "purchases").open("a") as out:
        print(json.loads(note.read_bytes()).get("version"), file=out)
    if os.environ.get("UPGRADE_TEST_PURCHASE") != "guest":
        raise BridgeError("Reached the stand-in service.", code="test_purchase")
    now = time.time()
    member = dict(kwargs["compute_request"], schema=2, generation=GUEST, admission="allocating", grant=now + 7200)
    member["route_requested"] = member["route"]
    manager._store(GUEST, dict(mode="draft", state="running", created=now, create_at=now, compute=member))
    return {"worker": GUEST}


def checks(manager, worker, row):
    member = row["compute"]
    member["checks"] = {key: {"ok": True} for key in compute_admission.core_names(member) if key != "R8"}
    member["checks"]["guest_tailnet"] = {"ok": False, "reason": "skipped_unconfigured"}
    member["routes"] = {route: {"ok": True} for route in compute_admission.ENABLED}
    member.update(admission="certifying", checks_completed_at=time.time())
    manager._store(worker, row)
    return True


def install():
    compute_configurations.allocate = lambda manager, start, **options: (options["name"], start(options["name"]))
    Environments.start = purchase
    compute_admission.check_row = compute_admission.local = lambda *args: None
    compute_admission.live_proof = lambda manager, worker, row: ({}, row["compute"]["grant"])
    compute_admission.admit_steadily = checks
