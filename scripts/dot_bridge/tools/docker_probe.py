# SPDX-License-Identifier: 0BSD
"""Run with python3 in the container. Null means a check could not run."""

import json
import os
import shutil
import subprocess
from pathlib import Path


def probe(*args, values=None, unknown=None):
    try:
        p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if values is not None:
        if p.returncode or not (answer := p.stdout.strip()):
            return None
        return answer if answer in values else unknown
    return p.returncode == 0


def device(path):
    try:
        os.close(os.open(path, os.O_RDWR))
        return True
    except OSError:
        return False


facts = {name: bool(shutil.which(name)) for name in ("docker", "dockerd-rootless.sh", "newuidmap", "newgidmap")}
runtime = os.getenv("XDG_RUNTIME_DIR")
facts["runtime_directory"] = bool(runtime and os.path.isdir(runtime))
facts.update(fuse=device("/dev/fuse"), tun=device("/dev/net/tun"))
facts.update(subuid_file=Path("/etc/subuid").is_file(), subgid_file=Path("/etc/subgid").is_file())
facts["single_id_namespace"] = probe("unshare", "--user", "--map-root-user", "true")
facts["subordinate_namespace"] = probe("unshare", "--user", "--map-auto", "true")
cgroup = Path("/sys/fs/cgroup")
facts["cgroup2_root_writable"] = (cgroup / "cgroup.controllers").exists() and os.access(cgroup, os.W_OK)
facts["seccomp"] = probe("awk", "/^Seccomp:/{print $2}", "/proc/self/status", values={"0", "1", "2"})
facts["default_driver"] = probe(
    "docker",
    "-H",
    "unix:///var/run/docker.sock",
    "info",
    "-f",
    "{{.Driver}}",
    values={
        "aufs",
        "btrfs",
        "devicemapper",
        "fuse-overlayfs",
        "overlay",
        "overlay2",
        "overlayfs",
        "vfs",
        "windowsfilter",
        "zfs",
    },
    unknown="other",
)
print(json.dumps(facts, sort_keys=True))
