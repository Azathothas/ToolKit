"""Independently bind all listening sockets on the guest SSH port to its leased router."""

import hashlib
import json
import os
import stat
from pathlib import Path

# Written by the guest supervisor right after its installer started passt (guest_up.record_router).
SPAWN_RECORD = "vm/run/passt-spawn.json"


def listeners(net):
    found = set()
    for table, loopback in (("tcp", "0100007F"), ("tcp6", "0" * 24 + "01000000")):
        for line in (net / table).read_text().splitlines()[1:]:
            fields = line.split()
            address, port = fields[1].split(":")
            if fields[3] != "0A" or int(port, 16) != 2022:
                continue
            if address != loopback:
                raise ValueError("guest SSH port is reachable outside loopback")
            found.add(f"socket:[{fields[9]}]")
    if not found:
        raise ValueError("no guest SSH listener")
    return found


def birth_of(stat_text):
    """Start time (field 22) of a /proc/PID/stat line, whose comm may hold spaces or parentheses."""
    return stat_text.rsplit(")", 1)[1].split()[19]


def every(pins, key):
    """The current pin, and those before it: a snapshot that was baked earlier, or a guest that runs, still has them."""
    older = ("PIN_" + key + "_PREVIOUS", "PIN_" + key + "_PACKAGED_V")
    return {pins["PIN_" + key], *(value for name, value in pins.items() if name.startswith(older))}


def router_digests(pins):
    return every(pins, "PODNET")


def passt_digests(pins):
    return every(pins, "PASST")


def router(root, pins, proc=Path("/proc")):
    sockets = listeners(proc / "net")
    # The read-only compared files belong to this lease and the exec identity is checked by digest.
    candidates = [
        (root / "in/podnet", router_digests(pins)),
        (root / "vm/bin/passt", passt_digests(pins)),
    ]
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        try:
            if pid.stat().st_uid != os.getuid() or not (pid / "root/workspace/lease").samefile(root):
                continue
            exe = pid / "exe"
            for path, digests in candidates:
                if not path.is_file() or not exe.samefile(path):
                    continue
                held = set()
                for fd in (pid / "fd").iterdir():
                    try:
                        held.add(os.readlink(fd))
                    except FileNotFoundError:
                        continue
                if not sockets.issubset(held):
                    continue
                with exe.open("rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
                    if digest not in digests:
                        raise ValueError("guest router executable changed")
                result = dict(pid=int(pid.name), birth=birth_of((pid / "stat").read_text()), port=2022)
                if path.name == "podnet":
                    result["podnet_sha256"] = digest
                return result
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    spawned = spawned_passt(root, pins, proc, sockets)
    if spawned is not None:
        return spawned
    raise ValueError("guest router does not own the loopback listener")


def _status(path):
    fields = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition(":")
        fields[key] = value.split()
    return fields


def spawned_passt(root, pins, proc, sockets):
    """The passt process that this lease's installer started, proven without its /proc links (PNT-1).

    passt makes itself non-dumpable, so its exe, root and fd links are closed to this user and the scan above can
    never bind its listener. Instead the guest supervisor records the PID that the installer got for it, its start
    time and the listeners on the guest SSH port. passt ends when it cannot bind its port, and nobody else can bind
    that address while passt holds it, so the listener beside a live passt is passt's. Accepted is only a process of
    this user, named passt, with that start time and PID, under a readable parent in this lease's mount and PID
    namespace, with the pinned file on disk and with exactly the recorded listeners."""
    record_path = root / SPAWN_RECORD
    try:
        info = record_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            return None
        record = json.loads(record_path.read_bytes())
        spawned, born, recorded = int(record["pid"]), str(record["birth"]), set(record["listeners"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not recorded or sockets != {f"socket:[{inode}]" for inode in recorded}:
        return None
    binary = root / "vm/bin/passt"
    try:
        with binary.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() not in passt_digests(pins):
                raise ValueError("guest router executable changed")
    except FileNotFoundError:
        return None
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        try:
            text = (pid / "stat").read_text()
            comm = text[text.index("(") + 1 : text.rindex(")")]
            parent = int(text.rsplit(")", 1)[1].split()[1])
            if not comm.startswith("passt") or birth_of(text) != born:
                continue
            status = _status(pid / "status")
            if int(status["Uid"][0]) != os.getuid() or not status.get("NSpid"):
                continue
            depth = status["NSpid"]
            above = proc / str(parent)
            if not (above / "root/workspace/lease").samefile(root) or len(_status(above / "status")["NSpid"]) != len(
                depth
            ):
                continue
            if int(depth[-1]) != spawned:
                continue
            return dict(pid=int(pid.name), birth=born, port=2022)
        except (OSError, ValueError, KeyError, IndexError):
            continue
    return None
