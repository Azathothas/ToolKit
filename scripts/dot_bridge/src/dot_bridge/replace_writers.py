# SPDX-License-Identifier: 0BSD
"""Read-only Linux lease check for writers outside the local bridge process locks."""

import errno
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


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
    """Admission starts one detached main shell. Any other terminal activity matters."""
    idle = None
    if shutil.which("tmux"):
        panes = subprocess.run(
            [
                "tmux",
                "list-panes",
                "-a",
                "-F",
                "#{session_name} #{session_attached} #{pane_pid} #{pane_current_command}",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if panes.returncode == 0:
            fields = panes.stdout.split()
            if (
                len(fields) != 4
                or fields[:2] != ["main", "0"]
                or fields[3] not in ("sh", "bash", "dash", "zsh", "fish")
            ):
                return True
            idle = fields[2]
    terminals = subprocess.check_output(["ps", "-e", "-o", "pid=,tty="], text=True, timeout=3)
    return any(tty.startswith("pts/") and pid != idle for pid, tty in (line.split() for line in terminals.splitlines()))


if __name__ == "__main__":
    result = inspect(Path("/workspace"), (int(p) for p in os.listdir("/proc") if p.isdigit()))
    if sys.argv[1:] == ["sessions"]:
        result["sessions"] = session_work()
    print(json.dumps(result))
