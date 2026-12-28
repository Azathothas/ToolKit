# SPDX-License-Identifier: 0BSD
"""Run with the installed release's interpreter, including versions from before compute jobs."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

from dot_bridge.env_access import Environments
from dot_bridge.gateway import GatewaySettings, _save_settings

home = Path(os.environ["CODEX_HOME"])
manager = Environments(home, None, None)
fixtures = Path(__file__).parent / "fixtures/upgrade"
with ZipFile(fixtures / sys.argv[1]) as archive:
    saved = archive.read(".dot_bridge/env/leases.json").decode().replace("@HOME@", str(home))
handle, lease = next(iter(json.loads(saved).items()))

if sys.argv[2] == "job":
    from dot_bridge import compute_job, compute_machine

    # Use the shipped job runner in a local guest home. No SSH channel or machine lease.
    guest = home.parent / "guest"
    guest.mkdir()
    env = dict(HOME=str(guest), PATH=os.environ["PATH"])

    def run_job(verb, **spec):
        argv = compute_job.remote_argv(verb, spec)
        return json.loads(subprocess.check_output([sys.executable, *argv[1:]], env=env, timeout=15))

    job = run_job("start", argv=["/bin/true"], dir=str(guest), name="check")
    deadline = time.monotonic() + 15
    while (result := run_job("log", name="check")["job"])["state"] == "running":
        if time.monotonic() >= deadline:
            raise TimeoutError("Local job did not finish")
        time.sleep(0.05)
    assert result["state"] == "ended" and result["exit_code"] == 0
    # Return a full observation through the normal reader. Old inventory reports also read disk and RAM.
    observation = dict(
        cpus=2,
        memory_bytes=2**30,
        disk_bytes=2**32,
        disk_free_bytes=2**31,
        disk_used_bytes=2**31,
        processes=3,
        process_limit=1024,
        kernel="linux",
        portal=True,
        jobs={job["id"]: [job["name"], result["exit_code"]]},
    )
    transport = Mock()
    transport.service.execute.return_value = {"exit_code": 0, "stdout": json.dumps(observation)}
    lease["compute"]["machine"] = compute_machine.look(transport, lease)
    compute_job.note_seen(home, job["id"], 0)

manager._save({**manager.records(), handle: lease})
_save_settings(home / ".dot_bridge", GatewaySettings("subagent", 18123))
print(handle)
