# SPDX-License-Identifier: 0BSD
"""Interrupt only the public updater under test at a named filesystem operation."""

import errno
import json
import os
import subprocess
import signal
import sys
from pathlib import Path


def arm(fault, tag):
    versions = Path(sys.prefix, ".bridge-versions")
    candidate = versions / tag
    home = Path(os.environ["CODEX_HOME"])
    marker = home / "fault-hit"

    def terminate():
        marker.write_text(fault)
        if os.name == "nt":
            import ctypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetCurrentProcess.restype = ctypes.c_void_p
            kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            kernel.TerminateProcess(kernel.GetCurrentProcess(), 97)
        else:
            os.kill(os.getpid(), signal.SIGKILL)

    if fault == "client-repair":
        run = subprocess.run

        def repaired(argv, *args, **kwargs):
            result = run(argv, *args, **kwargs)
            if (
                isinstance(argv, (list, tuple))
                and Path(str(argv[-1])).name == "update_clients.py"
                and result.returncode == 0
                and json.loads(kwargs["input"])["apply"]
            ):
                terminate()
            return result

        subprocess.run = repaired
        return

    if fault == "uv-child":
        # The test process releases only its own installer after killing its parent.
        import psutil

        start = subprocess.Popen.__init__

        def suspend_install(self, argv, *rest, **kwargs):
            start(self, argv, *rest, **kwargs)
            # Windows counts suspensions, and site can load this fault twice. One resume has to wake the installer.
            installs = isinstance(argv, (tuple, list)) and list(argv[1:5]) == ["tool", "install", "--python", "3.13"]
            if installs and not (home / "installer-pid").exists():
                psutil.Process(self.pid).suspend()
                note = home / "installer-pid.tmp"
                note.write_text(str(self.pid))
                note.replace(home / "installer-pid")

        subprocess.Popen.__init__ = suspend_install
        return
    events = {
        "stopped-gateway": ("os.remove", home / ".dot_bridge/gateway-release.json"),
        "stage": ("os.mkdir", candidate),
        "lease": ("os.link", candidate / "lease"),
        "owner": ("os.rename", versions / f".{tag}.owner.json"),
        "installer": ("open", candidate / "installing"),
        "payload": ("os.remove", candidate / "installing"),
        "verified": ("os.rename", versions / "previous"),
        "switch": ("os.rename", versions / "current"),
        "commit": ("os.remove", versions / "previous"),
        "enospc": ("os.rename", versions / "current"),
    }
    event, target = events[fault]

    def cut(action, args):
        if action != event:
            return
        path = args[1] if action in ("os.rename", "os.link") else args[0]
        if not isinstance(path, (str, bytes)) or os.fsdecode(path) != str(target) or marker.exists():
            return
        if fault == "enospc":
            marker.write_text(fault)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        terminate()

    sys.addaudithook(cut)
