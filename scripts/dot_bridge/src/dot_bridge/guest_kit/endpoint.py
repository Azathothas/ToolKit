"""Independently bind all listening sockets on the guest SSH port to its leased router."""

import hashlib
import os
from pathlib import Path


def listeners(net):
    found = set()
    for table, loopback in (("tcp", "0100007F"), ("tcp6", "00000000000000000000000001000000")):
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


def router(root, pins):
    proc = Path("/proc")
    sockets = listeners(proc / "net")
    # The read-only compared files belong to this lease and the exec identity is checked by digest.
    candidates = [(root / "in/podnet", pins["PIN_PODNET"]), (root / "vm/bin/passt", pins["PIN_PASST"])]
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        try:
            if pid.stat().st_uid != os.getuid() or not (pid / "root/workspace/lease").samefile(root):
                continue
            exe = pid / "exe"
            for path, digest in candidates:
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
                    if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                        raise ValueError("guest router executable changed")
                birth = (pid / "stat").read_text().rsplit(")", 1)[1].split()[19]
                return dict(pid=int(pid.name), birth=birth, port=2022)
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    raise ValueError("guest router does not own the loopback listener")
