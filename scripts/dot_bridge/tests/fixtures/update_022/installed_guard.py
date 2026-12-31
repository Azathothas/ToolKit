# SPDX-License-Identifier: 0BSD
"""Keep installed gateway children offline even when started with Python's -I option."""

import os
import socket
import subprocess
import sys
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
        fault = os.environ.get("DOT_BRIDGE_TEST_FAILURE")
        if "update" in sys.argv and fault and fault != "network":
            from faults import arm

            arm(fault, "dot-bridge-v0.2.3")
    if "dot_bridge.compute_maintenance" in sys.orig_argv:
        from dot_bridge import __version__, compute_maintenance

        # Only local observations replace the service visits. The lock, loop, build check
        # and successor launch all come from the installed distribution.
        def look(self):
            manager = self.manager()
            with (manager.home / "timer-visits").open("a", encoding="ascii") as log:
                print(__version__, os.getpid(), len(self.leases()), file=log)
            return True

        compute_maintenance.Visits.look = look
