"""Whose container is it, that a configuration shows after a start whose reply was lost?

The request for a container carries no identity, and another PC of the same account can use the same configuration in
the same minutes. The time alone therefore proves nothing. One command looks into the container before anything ends it:

- A lease folder that this container got since its start names the lease that owns it.
- A program or a new file that the platform did not bring means that somebody uses it.
- Every start marks its container within a few minutes. A container without a mark is judged only after that time.
- A restart by the platform ends all programs and makes every file look old. A container that did not start at the
  time of the request, or that has an older lease folder, is therefore never called unused.

Only a container that nobody has marked or used, and that was made at the time of the request, is ended. If the look is
not possible, the container is left alone. It ends with its own grant."""

import json
import re
import time

from .compute_record import clock_text
from .errors import BridgeError

LOOK_S = 20
MARKED_S = 600  # Longer than a start waits for its container before it sets up the lease in it.
FRESH_S = 60  # A look this old decides nothing any more.
OURS, OTHER, UNUSED = "ours", "other_lease", "unused"
IN_USE, YOUNG, SILENT, UNPROVEN = "in_use", "too_young", "no_answer", "not_from_this_start"
LEASES = ".local/state/dot-bridge-cloud-worker/leases"
MARK = f'umask 077; exec mkdir -p "$HOME/{LEASES}/$1"'
# Arguments: seconds to look, the lease folder below the home. What the platform brings is there within seconds after
# the start of its exec server, from which this program descends. A server that started again only finds more in use.
LOOK = r"""
import json,os,sys,time
from pathlib import Path
until=time.monotonic()+float(sys.argv[1])
home,work=Path.home(),Path(sys.argv[3] if len(sys.argv)>3 else "/workspace")
def stat(pid):
    tail=Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(")",1)[1].split()
    return int(tail[1]),int(tail[19])/os.sysconf("SC_CLK_TCK")
first=stat(1)[1]
age=float(Path("/proc/uptime").read_text().split()[0])-first
began=time.time()-age
mine,pid=[],os.getpid()
while pid>1: mine.append(pid); pid=stat(pid)[0]
ready=min(stat(mine[-1])[1]-first+10,120)
late=0
for name in os.listdir("/proc"):
    if name.isdigit() and int(name) not in mine:
        try: late+=stat(name)[1]-first>ready
        except OSError: pass
def new(path): info=os.lstat(path); return max(info.st_mtime,info.st_ctime)>began+ready
marks,older=[],0
if (home/sys.argv[2]).is_dir():
    for entry in os.scandir(home/sys.argv[2]):
        if entry.stat(follow_symlinks=False).st_mtime>began-5: marks.append(entry.name)
        else: older+=1
used=[home/".ssh",home/".bash_history"]
if (home/".local/state").is_dir(): used+=(home/".local/state").iterdir()
changed=sum(new(path) for path in used if os.path.lexists(path) and path.name!="dot-bridge-cloud-worker")
stack=[work,*(p for p in home.iterdir() if p.name[0]!=".")]
while stack and not changed:
    if time.monotonic()>until: raise SystemExit(3)
    path=stack.pop()
    try:
        changed+=new(path)
        if path.is_dir() and not path.is_symlink(): stack.extend(path.iterdir())
    except FileNotFoundError: pass
print(json.dumps(dict(marks=marks,older=older,late=late,changed=changed,age=age)))
"""


def mark(service, env, worker):
    """The start of an ordinary draft names its lease in the container, as the setup of a compute lease does. A
    failure costs nothing now: without a mark another PC still sees programs and files."""
    from .compute_admission import FAILURES

    try:
        service.execute(env, ["/bin/sh", "-c", MARK, "sh", worker], cwd="/tmp", timeout_ms=15_000)
    except FAILURES:
        pass


def look(service, env, worker):
    """(verdict, age in seconds or None). Whatever does not answer clearly is SILENT."""
    from .compute_admission import FAILURES

    argv = ["/usr/bin/python3", "-IB", "-c", LOOK, str(LOOK_S), LEASES]
    try:
        reply = service.execute(env, argv, cwd="/tmp", timeout_ms=(LOOK_S + 10) * 1000)
        seen = json.loads(reply["stdout"]) if reply.get("exit_code") == 0 else None
        marks, age = [str(name) for name in seen["marks"]], float(seen["age"])
        busy = int(seen["older"]) + int(seen["late"]) + int(seen["changed"])
    except (*FAILURES, ValueError, KeyError, TypeError, AttributeError):
        return SILENT, None
    if worker in marks:
        return OURS, age
    if any(re.fullmatch("env-[a-f0-9]{32}", name) for name in marks):
        return OTHER, age
    if marks or busy:
        return IN_USE, age
    return (UNUSED if age >= MARKED_S else YOUNG), age


def examine(manager, worker, row, env):
    """Look into the container now and keep the verdict in the record."""
    verdict, age = look(manager.service, env, worker)
    now = time.time()
    # Both are durations, so no clock has to be right. A container of this request started soon after it.
    before = now - row.get("create_at", row.get("created", 0)) - age if verdict == UNUSED else 0
    if not -FRESH_S <= before <= MARKED_S:
        verdict = UNPROVEN
    row["create_look"] = {"at": now, "found": verdict}
    if verdict == YOUNG:
        row["create_look"]["due"] = now + MARKED_S - age
    manager._store(worker, row)
    return verdict


def confirm(manager, worker, row):
    """Right before the discard of a container that was found by its time. A retry can come hours after the look, and
    somebody can have taken the container since then: then this start gives it up."""
    if not row.get("observed_draft") or not row.get("environment_id"):
        return
    last = row.get("create_look") or {}
    if last.get("found") in (OURS, UNUSED) and 0 <= time.time() - last["at"] < FRESH_S:
        return
    if examine(manager, worker, row, row["environment_id"]) in (OURS, UNUSED):
        return
    for key in ("observed_draft", "draft_id", "environment_id", "discard_revision"):
        row.pop(key, None)
    if "compute" in row:
        row["compute"].pop("response", None)
    manager._store(worker, row)
    raise BridgeError(text(row), code="cleanup_pending", details={"reason": "create_unconfirmed"})


def text(row):
    """What the look found, for people, or None. Never a handle: it can belong to another session."""
    last = row.get("create_look") or {}
    found = last.get("found")
    if found == OTHER:
        return (
            "The configuration holds the lease of another computer, which is left alone. This start has no container. "
            "End that lease where it was started, or name another configuration."
        )
    if found == IN_USE:
        return (
            "The configuration has a container that somebody uses, so it is left alone. When it ends, the name and the "
            "configuration are free again. End it where it was started, or start with another name and configuration."
        )
    if found == YOUNG:
        return (
            "The configuration has a container that this start or another computer made. From "
            f"{clock_text(last['due'])} on, the bridge can tell which, and looks again."
        )
    if found == SILENT:
        return (
            "The configuration has a container that could not be looked into, so it is left alone. The bridge looks "
            "again. When it ends, the name and the configuration are free again."
        )
    if found == UNPROVEN:
        return (
            "The configuration has a container that is not proven to be from this start, so it is left alone. When it "
            "ends, the name and the configuration are free again."
        )
    return None
