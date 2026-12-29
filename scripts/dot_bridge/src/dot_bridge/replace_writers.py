# SPDX-License-Identifier: 0BSD
"""Read-only Linux lease check for writers outside the local bridge process locks."""

import errno
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SHELLS = {"bash", "sh", "dash", "zsh", "fish", "ksh"}
IDLE = {"-i", "-l", "--login", "-il", "-li"}


def writing(process, prefix):
    for entry in (process / "fd").iterdir():
        try:
            path = os.readlink(entry)
            if path.startswith(prefix):
                for line in (process / "fdinfo" / entry.name).read_text().splitlines():
                    if line.startswith("flags:") and int(line.split()[1], 8) & os.O_ACCMODE:
                        return True
        except FileNotFoundError:
            continue  # The descriptor closed before its flags were read.
    # A writeable shared mapping can outlive the descriptor that created it.
    with (process / "maps").open(errors="replace") as mappings:
        for line in mappings:
            fields = line.split(maxsplit=5)
            if len(fields) == 6 and fields[1][1:2] == "w" and fields[1].endswith("s") and fields[5].startswith(prefix):
                return True
    return False


def inspect(root, pids):
    prefix = str(root).rstrip("/") + "/"
    found = []
    complete = True
    until = time.monotonic() + 15
    for pid in pids:
        if time.monotonic() > until:
            complete = False
            break
        try:
            if writing(Path("/proc") / str(pid), prefix):
                found.append(pid)
                if len(found) == 20:
                    break
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ESRCH):
                complete = False
    return {"pids": found, "complete": complete}


def session_work():
    """Something other than idle shells in a terminal. An idle login is no work, as for `compute down`."""
    listing = subprocess.check_output(["ps", "-e", "-o", "tty=,stat=,args="], text=True, timeout=3)
    for line in listing.splitlines():
        tty, stat, *words = line.split()
        if not tty.startswith("pts/") or not words:
            continue
        name = words[0].lstrip("-").rsplit("/", 1)[-1]
        idle = name in SHELLS and stat[0] != "R" and all(word in IDLE for word in words[1:])
        if not idle and name != "tmux" and not name.startswith("tmux:"):  # A client only shows a pane listed itself.
            return True
    return False


if __name__ == "__main__":
    result = inspect(Path("/workspace"), (int(p) for p in os.listdir("/proc") if p.isdigit()))
    if sys.argv[1:] == ["sessions"]:
        result["sessions"] = session_work()
    print(json.dumps(result))
