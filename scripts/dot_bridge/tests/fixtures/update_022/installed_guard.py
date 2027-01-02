# SPDX-License-Identifier: 0BSD
"""Keep installed gateway children offline even when started with Python's -I option."""

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

# Load the guard without installing the offline directory's automatic sitecustomize.
sys.path.insert(0, str(Path(__file__).parents[2] / "offline"))
try:
    import db_offline_guard
finally:
    sys.path.pop(0)


def protect(prefix):
    site = prefix / ("Lib/site-packages" if os.name == "nt" else "lib/python3.13/site-packages")
    path = site / "upgrade-test.pth"
    if not path.exists():
        path.write_text(
            f"{Path(__file__).parent}\nimport installed_guard; installed_guard.install()\n", encoding="utf-8"
        )

    if folder := os.environ.get("UPGRADE_TEST_SHARED"):
        (site / "upgrade-turn-service.pth").write_text(
            f"import mixed_runtime; mixed_runtime.install({folder!r})\n", encoding="utf-8"
        )


def install():
    for (module, attr), replacement in db_offline_guard.replacements().items():
        if module in (socket, socket.socket):
            setattr(module, attr, replacement)
    which = shutil.which
    # Whether the computer has this client must not change the test.
    shutil.which = lambda cmd, *a, **k: None if Path(str(cmd)).stem.lower() == "claude" else which(cmd, *a, **k)
    start = subprocess.Popen.__init__

    def local_start(self, argv, *args, **kwargs):
        name = Path(str(argv[0])).stem.lower() if isinstance(argv, (tuple, list)) else ""
        if name in {"codex", "claude"}:
            raise FileNotFoundError("The upgrade test has no external client")
        if name in {"schtasks", "systemctl", "launchctl"}:
            raise OSError("The upgrade test has no user scheduler")
        return start(self, argv, *args, **kwargs)

    subprocess.Popen.__init__ = local_start
    if os.environ.get("UPGRADE_TEST_ROOT"):
        from release_transport import mirror

        mirror(protect)
        if os.environ.get("UPGRADE_TEST_TASKS"):
            windows_tasks(Path(os.environ["UPGRADE_TEST_TASKS"]))
        fault = os.environ.get("DOT_BRIDGE_TEST_FAILURE")
        if "update" in sys.argv and fault and fault != "network":
            from faults import arm

            arm(fault, "dot-bridge-v0.2.6")
    if os.environ.get("UPGRADE_TEST_PURCHASE") and "up" in sys.argv:
        from timer_purchase import install as install_purchase

        install_purchase()
    if "dot_bridge.compute_maintenance" in sys.orig_argv:
        from dot_bridge import __version__, compute_maintenance

        # Only local observations replace the service visits. The lock, loop, build check
        # and successor launch all come from the installed distribution.
        def look(self):
            manager = self.manager()
            leases = self.leases()
            if os.environ.get("UPGRADE_TEST_RENEWAL") and __version__ == "0.2.2":
                self.begin_renewals(leases, time.time())
            if os.environ.get("UPGRADE_TEST_RENEWAL") or os.environ.get("UPGRADE_TEST_PURCHASE"):
                for worker, row in leases.items():
                    if row["compute"].get("checks_completed_at"):
                        compute_maintenance.note(manager, worker, last_tick=time.time(), visitor=__version__)
            with (manager.home / "timer-visits").open("a", encoding="ascii") as log:
                print(__version__, os.getpid(), time.time(), len(leases), file=log)
            return True

        compute_maintenance.Visits.look = look

        if os.environ.get("UPGRADE_TEST_RENEWAL") and __version__ == "0.2.2":
            from dot_bridge import compute_lifecycle

            def renew(manager, worker, now, ahead):
                (manager.home / "renewing").touch()
                until = time.monotonic() + 100
                while not (manager.home / "finish-renewal").exists():
                    if time.monotonic() >= until:
                        raise TimeoutError("Test renewal was never released")
                    time.sleep(0.05)
                row = manager.record(worker)
                row["compute"]["grant"] += 21600
                manager._store(worker, row)
                with (manager.home / "renewed").open("a") as receipt:
                    print(os.getpid(), file=receipt)

            compute_lifecycle.renew = renew


def windows_tasks(folder):
    """Persist Task Scheduler XML across launches without touching the host scheduler."""
    import xml.etree.ElementTree as ET
    from types import SimpleNamespace
    from dot_bridge import user_scheduler as scheduler

    scheduler.sys = SimpleNamespace(platform="win32", base_prefix=sys.base_prefix)
    scheduler.os = SimpleNamespace(name="nt", path=os.path, fsencode=os.fsencode, replace=os.replace)

    def run(argv, **kwargs):
        if argv[0] == "whoami":
            return SimpleNamespace(stdout='"user","SID"')
        assert argv[:3] == ["schtasks.exe", "/Create", "/TN"]
        (folder / argv[3]).write_bytes(Path(argv[5]).read_bytes())

    def read_task(name):
        path = folder / name
        return (ET.fromstring(path.read_bytes()), True) if path.exists() else None

    scheduler.run = run
    scheduler.read_task = read_task
