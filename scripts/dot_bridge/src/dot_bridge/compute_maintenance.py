"""One local maintenance loop for the profile's compute drafts, exiting with the last lease."""

import os
import subprocess
import sys
import time
from pathlib import Path

from filelock import FileLock, Timeout

from .asb import AsbClient
from .auth import AuthManager
from .backend import DotsBackendClient
from .compute_admission import FAILURES
from .env_access import Environments


def spawn(home):
    # Check the same profile-wide lock held by run(), across installations.
    # Simultaneous starts are arbitrated again inside the child before any work.
    try:
        with FileLock(str(home.resolve() / ".dot_bridge/env/compute-timer.lock"), timeout=0):
            pass
    except Timeout:
        return None
    kwargs = (
        {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    return subprocess.Popen(
        [sys.executable, "-I", "-m", "dot_bridge.compute_maintenance", str(home.resolve())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(Path(sys.executable).absolute().parent),
        close_fds=True,
        **kwargs,
    )


def run(home):
    root = home / ".dot_bridge/env"
    lock = FileLock(str(root / "compute-timer.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return
    try:
        auth = AuthManager(home)
        with DotsBackendClient(auth) as backend, AsbClient(auth) as asb:
            manager = Environments(home, backend, asb)
            while True:
                rows = manager.records(errors={})
                active = [
                    (w, r)
                    for w, r in rows.items()
                    if isinstance(r.get("compute"), dict) and "admission" in r["compute"]
                ]
                if not active:
                    return
                for worker, row in active:
                    due = (row["compute"].get("timer") or {}).get("next_due", 0)
                    if row.get("state") == "running" and time.time() < due <= time.time() + 30:
                        continue
                    try:
                        manager._check_lease(worker, row)
                    except (*FAILURES, Timeout):
                        # Authority failures have already been committed under the lease lock.
                        continue
                time.sleep(5)
    finally:
        lock.release()


if __name__ == "__main__":
    run(Path(sys.argv[1]))
