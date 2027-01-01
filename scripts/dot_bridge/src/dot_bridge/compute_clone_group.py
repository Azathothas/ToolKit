# SPDX-License-Identifier: 0BSD
"""Withdraw group access while retaining this disk's own SSH identity."""

from pathlib import Path
import subprocess
import sys


def park(group):
    with group.alone():
        pair = group.stored("pair")
        for name in ("authorized_keys", "tokens", "pairs", "known_hosts"):
            group.door.clear(group.TOP / name)
        if pair and group.PODNET.exists():
            for route in (pair, pair.get("login")):
                if route:
                    group.podnet("stop", route["name"])
        if group.SYSTEMD.is_dir() and (Path("/etc/systemd/system") / group.UNIT).is_file():
            # The installed door can predate this client. Use the existing cleanup API
            # while the service still parents its logins (its unit uses KillMode=process).
            def sessions():
                pid = group.running()
                return group.door.descendants([pid]) - {pid} if pid else set()

            _, left = group.door.end(sessions)
            if left:
                raise RuntimeError("Group sessions are still open. Check the remaining processes and retry.")
            subprocess.run(
                ["sudo", "-n", "systemctl", "disable", "--now", group.UNIT], check=True, capture_output=True, timeout=90
            )
        group.shut()
        _, left = group.door.end(lambda: group.door.descendants(group.dials()))
        if left or group.running() or any(group.dials()):
            raise RuntimeError("Group access is still open.")
        group.door.clear(group.TOP / "pair")
        group.ssh_config(None)


if __name__ == "__main__":
    folder = Path.home() / ".local/state/dot-bridge-group"
    if folder.is_dir():
        sys.path.insert(0, str(folder))
        import group_door

        park(group_door)
    print("withdrawn")
