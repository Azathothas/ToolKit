# SPDX-License-Identifier: 0BSD
"""Buy four candidates, interrupt after admission, resume and check actual logins and file bytes."""

import hashlib
import re
import time
import secrets
import subprocess
import sys
from unittest.mock import patch

from clone_drill import clone, run


def ssh(lease, *words):
    return subprocess.check_output(
        [sys.executable, "-m", "dot_bridge", "compute", "ssh", lease, "--", *words], timeout=180
    )


def drill(source, name):
    from dot_bridge import compute_clone_transport

    options = ["--name", name] if name else []
    path = "/workspace/clone-check-" + secrets.token_hex(12)
    unit = path.rsplit("/", 1)[1] + ".service"
    unit_path = "/etc/systemd/system/" + unit
    available = ssh(source, "apt-mark", "showauto").decode().splitlines()
    package = next((p for p in available if re.fullmatch("[a-z0-9][a-z0-9+.-]*", p)), None)
    if not package:
        raise ValueError("The disposable guest needs an installed automatic package.")
    version = ssh(source, "dpkg-query", "-W", "-f=${Version}", package)
    ssh(source, "sudo", "-n", "apt-mark", "manual", package)
    contents = "[Unit]\nDescription=Clone verification\n[Service]\nType=oneshot\nExecStart=/bin/true\n[Install]\nWantedBy=multi-user.target\n"
    ssh(source, "sudo", "-n", "sh", "-ec", 'set -C; printf %s "$1" > "$2"', "_", contents, unit_path)
    ssh(source, "sudo", "-n", "systemctl", "enable", "--", unit)
    payload = secrets.token_hex(256)
    ssh(source, "sh", "-ec", 'set -C; printf %s "$1" > "$2"', "_", payload, path)
    before = ssh(source, "hostname").strip()
    preview, status = clone(source, *options, "--dry-run")
    if status or preview["purchases"] or preview["planned_purchases"] != 4:
        raise ValueError("Invalid price preview.")
    with patch.object(compute_clone_transport, "stage", side_effect=KeyboardInterrupt):
        stopped, code = clone(source, *options, "--yes")
    if code != 130 or stopped["stage"] != "copy":
        raise ValueError("Did not stop after reservation.")
    began = time.monotonic()
    report, code = clone(source, *options, "--yes")
    if code or stopped["new_handle"] != report["new_handle"] or report["state"] != "cloned":
        raise ValueError("Clone did not resume on the reserved disk.")
    if sum(c.get("ended", False) for c in report["candidates"]) != 3:
        raise ValueError("Missing release receipt.")
    old, new = report["source"], report["new_handle"]
    after = ssh(new, "hostname").strip()
    if before == after or ssh(old, "hostname").strip() != before or ssh(name or source, "hostname").strip() != after:
        raise ValueError("Fresh login did not reach the expected host.")
    if ssh(old, "cat", "/etc/machine-id") == ssh(new, "cat", "/etc/machine-id"):
        raise ValueError("The live disks have the same machine identity.")
    for lease in (old, new):
        if ssh(lease, "systemctl", "is-enabled", "--", unit).strip() != b"enabled":
            raise ValueError("The source unit was not enabled on the live disk.")
        manual = ssh(lease, "apt-mark", "showmanual").decode().splitlines()
        if package not in manual or ssh(lease, "dpkg-query", "-W", "-f=${Version}", package) != version:
            raise ValueError("The manual package differs on the live disk.")
        if hashlib.sha256(ssh(lease, "cat", path)).digest() != hashlib.sha256(payload.encode()).digest():
            raise ValueError("Live contents differ.")
    repeat, code = clone(source, *options, "--yes")
    if code or repeat["new_handle"] != new:
        raise ValueError("Lost completion reply would start another batch.")
    for lease in (old, new):
        ssh(lease, "sudo", "-n", "systemctl", "disable", "--", unit)
        ssh(lease, "sudo", "-n", "rm", "--", unit_path)
        ssh(lease, "sudo", "-n", "systemctl", "daemon-reload")
        ssh(lease, "sudo", "-n", "apt-mark", "auto", package)
        ssh(lease, "rm", "--", path)
    print(f"Resume, verification and cleanup took {time.monotonic() - began:.1f} seconds.")


if __name__ == "__main__":
    sys.exit(run(drill))
