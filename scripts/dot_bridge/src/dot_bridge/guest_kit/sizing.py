"""Calculate the guest's fixed allocation before the first boot. Linux cgroup v2."""

import argparse
import json
import os
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

MIB = 2**20
GB = 10**9


def envelope(affinity, mem_bytes, free_bytes, cgroups):
    cpus = len(affinity)
    for group in cgroups:
        cpu = group / "cpu.max"
        if cpu.is_file():
            quota, period = cpu.read_text().split()
            if quota != "max":
                if int(quota) <= 0 or int(period) <= 0:
                    raise ValueError("invalid CPU quota")
                cpus = min(cpus, max(1, int(quota) // int(period)))
        for field in ("memory.max", "memory.high"):
            path = group / field
            if path.is_file():
                value = path.read_text().strip()
                if value != "max":
                    mem_bytes = min(mem_bytes, int(value))
    return cpus, mem_bytes, free_bytes


def groups(root, membership):
    # A cgroup namespace may expose the process's own group as the mount root.
    leaf = root / membership.lstrip("/")
    if ".." in leaf.parts or not leaf.is_dir():
        if not (root / "cgroup.procs").is_file() or str(os.getpid()) not in (root / "cgroup.procs").read_text().split():
            raise ValueError("cannot locate process cgroup")
        leaf = root
    while leaf != root:
        yield leaf
        leaf = leaf.parent
    yield root


def plan(available, affinity, *, ram_percent=80, size=None, kind="draft", now=None, occupied=()):
    if kind not in {"draft", "fork", "codex-cloud-task", "local-wsl"}:
        raise ValueError("Choose --kind draft, fork, codex-cloud-task or local-wsl.")
    if ram_percent not in (80, 90):
        raise ValueError("Choose --ram-percent 80 or 90.")
    max_cpu, max_mem, free = available
    max_cpu = min(max_cpu, len(affinity))
    default_mem = max_mem * ram_percent // (100 * MIB)
    default_disk = free * 90 // (100 * GB)
    cpus, mem_mib, disk_gb = max_cpu, default_mem, default_disk
    if size is not None:
        match = re.fullmatch(r"([1-9][0-9]*)v([1-9][0-9]*)g([1-9][0-9]*)d", size)
        if not match:
            raise ValueError("Use a size such as 4v24g53d, or omit --size for automatic sizing.")
        cpus, gib, disk_gb = map(int, match.groups())
        mem_mib = gib * 1024
    if not (1 <= cpus <= max_cpu and 1 <= mem_mib <= max_mem // MIB and 1 <= disk_gb <= free // GB):
        if min(max_cpu, default_mem, default_disk) < 1:
            raise ValueError(
                "Guest capacity rounds down to zero. Provide a CPU, memory and workspace free space for the guest disk."
            )
        raise ValueError(
            f"Guest size exceeds capacity ({max_cpu} CPUs, {max_mem // 2**30} GiB, "
            f"{free // GB} GB disk). For automatic sizing, omit --size."
        )
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    while True:
        name = f"{cpus}v{mem_mib // 1024}g{disk_gb}d-{kind}-{stamp:%Y%m%d%H%M%S}{stamp.microsecond // 1000:03d}"
        if len(name) > 63:
            raise ValueError("guest name exceeds 63 characters")
        if name not in occupied:
            break
        stamp += timedelta(milliseconds=1)
    return dict(name=name, cpus=cpus, cpu_list=sorted(affinity)[:cpus], mem_mib=mem_mib, disk_bytes=disk_gb * GB)


def measure(workspace):
    affinity = os.sched_getaffinity(0)
    total = re.search(r"^MemTotal:\s+([0-9]+) kB$", Path("/proc/meminfo").read_text(), re.M)
    membership = re.search(r"^0::(/.*)$", Path("/proc/self/cgroup").read_text(), re.M)
    if total is None or membership is None:
        raise ValueError("cannot read MemTotal or unified cgroup membership")
    limits = envelope(
        affinity,
        int(total[1]) * 1024,
        shutil.disk_usage(workspace).free,
        groups(Path("/sys/fs/cgroup"), membership[1]),
    )
    return limits, affinity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ram-percent", type=int, choices=(80, 90), default=80)
    parser.add_argument("--size", metavar="CPUSvGiBgGBd")
    parser.add_argument("--kind", choices=("draft", "fork", "codex-cloud-task", "local-wsl"), default="draft")
    args = parser.parse_args()
    limits, affinity = measure("/workspace")
    print(json.dumps(plan(limits, affinity, **vars(args))))


if __name__ == "__main__":
    main()
