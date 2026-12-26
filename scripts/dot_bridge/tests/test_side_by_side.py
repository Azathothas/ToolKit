# SPDX-License-Identifier: 0BSD
"""A release before 0.2.0 on the same home, for example under a tool that extends its drafts. It does not know the
outputs of a leased machine, so its cleanup must leave such a machine alone."""

import io
import json
import subprocess
import sys
import tarfile
import time

import pytest
from test_compute_draft import HANDLE
from test_compute_draft import lease as lease
from test_lease_repair import machine as machine
from test_setup_recipe import PACKAGE, TAG, tags
from test_steady_start import start as start

from dot_bridge import env_access
from dot_bridge.container_lock import ContainerLock

OLD = """import json,sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path("src").resolve()))
from dot_bridge import env_access as e
from dot_bridge.errors import BridgeError
calls=[]
def unary(method, request=None, **kw):
    calls.append(method.split("/")[-1])
    name, env = calls[-1], (request or {}).get("environment_ids", {}).get("values", ["machine"])[0]
    if name == "ReadOnboardingDraft":
        return {"config": {"draft": {"id": "draft", "revision": 17}}}
    if name == "ReadEnvironmentStatuses":
        gone = "DiscardOnboardingDraft" in calls
        status = "ENVIRONMENT_REGISTRY_STATUS_" + ("OFFLINE" if gone else "CONNECTED")
        observed = {"phase": "deleted" if gone else "running"}
        return {"data": {"values": [{"environmentId": env, "status": status, "observations": observed}]}}
    return {}
home, act, handle = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
backend = SimpleNamespace(list_computers=lambda: {"items": []})
m = e.Environments(home, backend, SimpleNamespace(unary=unary))
try:
    done = m.gc(automatic=act == "doctor") if act != "stop" else m.stop(handle)
except BridgeError as exc:
    done = {"refused": exc.code}
print(json.dumps([calls, m.records().get(handle), done]))"""


def test_a_new_machine_carries_the_mark_and_reports_no_conflict(start):
    assert start.run()["worker"] == HANDLE
    row = start.m.record(HANDLE)
    assert row["identity_conflict"] == env_access.OTHER_RELEASES
    assert "conflict" not in env_access.cleanup_report(row, HANDLE)["recovery"]


@pytest.mark.parametrize("release", ["0.1.17", "0.1.19"])
@pytest.mark.parametrize("act", ["gc", "doctor", "stop"])
@pytest.mark.parametrize("marked", [True, False])
def test_an_older_release_never_ends_a_machine_with_outputs(tmp_path, release, act, marked):
    if TAG + release not in tags():
        pytest.skip("release tag unavailable")
    data = subprocess.check_output(["git", "archive", "--format=tar", TAG + release, "src/dot_bridge"], cwd=PACKAGE)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(tmp_path, filter="data")
    home = tmp_path / "home"
    slot = ContainerLock.compute(home / ".dot_bridge" / "compute" / "offline", "asenvcfg_one")
    slot.acquire(client="env", session=HANDLE, worker=HANDLE)
    row = dict(mode="draft", state="cleanup_pending", created=time.time(), account="offline", owner=None)
    row.update(environment_config_id="asenvcfg_one", environment_id="machine", draft_id="draft", create_intent=True)
    row["compute"] = {"final_copy": False}
    if marked:
        row["identity_conflict"] = env_access.OTHER_RELEASES
    leases = home / ".dot_bridge" / "env" / "leases.json"
    leases.parent.mkdir(parents=True)
    leases.write_text(json.dumps({HANDLE: row}))
    argv = [sys.executable, "-IB", "-c", OLD, str(home), act, HANDLE]
    calls, left, _ = json.loads(subprocess.check_output(argv, cwd=tmp_path, text=True).splitlines()[-1])
    # Without the mark the older release ends the machine and forgets it.
    assert ("DiscardOnboardingDraft" in calls) != marked and bool(left) == marked
    assert not marked or (left["compute"] == row["compute"] and slot.owns(HANDLE))
