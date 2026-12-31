# SPDX-License-Identifier: 0BSD
"""Installed compute entry points with a local configuration and a counted purchase boundary."""

import json
import os
import sys
import time
from pathlib import Path

from dot_bridge import compute_admission, compute_configurations, compute_draft, compute_replace_candidates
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


def candidate(action):
    home = Path(os.environ["CODEX_HOME"])
    manager = Environments(home, None, None)
    plan = dict(operation=action, id="test", names=["candidate"], deadline=time.time() + 7200, candidates={})
    try:
        if action == "resume-candidate":
            worker = "env-" + "b" * 32
            member = dict(schema=2, generation=worker, alias="candidate", replacement_id="test", fleet="test")
            manager._store(worker, dict(state="starting", mode="draft", create_intent=False, compute=member))
            compute_draft.local = lambda *args: None
            manager._create = purchase
            compute_replace_candidates.resume_start(manager, worker, "candidate", "test")
        else:
            compute_replace_candidates.admit(manager, plan, lambda: None, source={"ttl_seconds": 7200})
    except BridgeError as exc:
        print(
            json.dumps(
                dict(
                    reason=exc.code,
                    detail=str(exc),
                    cause=exc.details.get("reason"),
                    next_argv=exc.details.get("next_argv"),
                )
            )
        )
        raise SystemExit(1)


if __name__ == "__main__":
    install()
    candidate(sys.argv[1])
