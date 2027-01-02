# SPDX-License-Identifier: 0BSD
"""One program adds machines while others read leases.json and names.conf. No reader may see less than the truth.

One exception is measured here and not hidden: while Windows replaces a file, it refuses a new reader for a part of a
millisecond, with every kind of rename. The readers of the bridge try again. OpenSSH does not, so a login in just that
moment fails. This writer changes the file without a pause, far more often than any user does.

DOT_BRIDGE_STRESS_SECONDS sets the length, 3 seconds without it.
"""

import json
import os
import shutil
import subprocess
import sys


SECONDS = float(os.environ.get("DOT_BRIDGE_STRESS_SECONDS", "3"))
MACHINES = 50

COMMON = """
import collections, json, subprocess, sys, time
from pathlib import Path
from dot_bridge import compute_session, fileio
from dot_bridge.env_access import Environments
kind, home, seconds = sys.argv[1], Path(sys.argv[2]), float(sys.argv[3])
manager = Environments(home, None, None)
names = compute_session.names_file(home)
def lease(number):
    return "env-" + format(number, "032x"), dict(
        mode="draft", state="running", compute={"guest_options": {"alias": f"m{number}"}, "session_bound": False}
    )
"""
WRITER = (
    COMMON
    + """
manager._store(*lease(1))
compute_session.write_ssh_names(home, manager.records)
print("ready", flush=True)
end, number, writes, longest = time.monotonic() + seconds, 1, 0, 0
while time.monotonic() < end:
    number = number % int(sys.argv[4]) + 1
    if number > 1:
        began = time.monotonic()
        manager._store(lease(number)[0], None if lease(number)[0] in manager.records() else lease(number)[1])
        compute_session.write_ssh_names(home, manager.records)
        writes, longest = writes + 1, max(longest, time.monotonic() - began)
print(json.dumps(dict(writes=writes, longest=round(longest, 2))))
"""
)
READER = (
    COMMON
    + """
first = lease(1)[0]
def leases():
    return first in manager.records()
def shared():
    return first in fileio.read_shared(names)
def ssh():
    done = subprocess.run([sys.argv[4], "-G", "-F", sys.argv[5], "m1.dbr"], capture_output=True, text=True)
    return done.returncode == 0 and first in done.stdout or done.stderr.strip()[-600:] or "identity missing"
seen, longest, end = collections.Counter(), 0, time.monotonic() + seconds
while time.monotonic() < end:
    began = time.monotonic()
    try:
        result = {"leases": leases, "names": shared, "ssh": ssh}[kind]()
    except Exception as exc:
        result = f"{type(exc).__name__}: {str(exc)[:80]}"
    longest = max(longest, time.monotonic() - began)
    seen["ok" if result is True else str(result)] += 1
print(json.dumps(dict(seen=seen, longest=round(longest, 2))))
"""
)


def test_readers_while_machines_are_added(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    names = home / ".dot_bridge" / "compute-ssh" / "names.conf"
    config = tmp_path / "ssh_config"
    from dot_bridge.compute_session import include_line

    config.write_text(include_line(names.resolve()) + "\n", encoding="utf-8")

    def start(code, *args):
        argv = [sys.executable, "-c", code, *map(str, args)]
        return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    client = shutil.which("ssh")
    kinds = ["leases"] * 3 + ["names"] * 3 + ["ssh" if client else "names"] * 2
    running = [start(WRITER, "writer", home, SECONDS + 1, MACHINES)]
    try:
        assert running[0].stdout.readline().strip() == "ready", running[0].communicate()
        running += [start(READER, kind, home, SECONDS, client, config) for kind in kinds]
        answers = []
        for proc in running:
            out, err = proc.communicate(timeout=SECONDS + 180)  # Nine programs start and work at once.
            assert proc.returncode == 0, err
            answers.append(json.loads(out))
    finally:
        for proc in running:
            proc.kill()
            proc.wait()
    print(json.dumps(dict(writer=answers[0], readers=list(zip(kinds, answers[1:], strict=True))), indent=1))
    assert answers[0]["writes"] > 3
    # Readers may not starve the writer. One write waits for a lock and for two exchanges.
    assert answers[0]["longest"] < 30, answers[0]
    for kind, answer in zip(kinds, answers[1:], strict=True):
        if kind == "ssh" and os.name == "nt":
            # This ssh opens a file without delete sharing and can meet the moment of a replacement. How often depends
            # on the speed of the computer: on a slow one 3 of 4 reads were good. It must be refused then, and never read
            # half a file. Our own readers, below, read again and may not fail once.
            assert answer["seen"]["ok"] >= 0.5 * sum(answer["seen"].values()), (kind, answer)
            assert all(said == "ok" or "ssion denied" in said for said in answer["seen"]), (kind, answer)
        else:
            assert set(answer["seen"]) == {"ok"}, (kind, answer)
