# SPDX-License-Identifier: 0BSD
"""`compute grow LEASE SIZE`: a larger disk for a guest while it runs.

The disk of a guest is one file with holes in its container. The bridge makes that file longer, and the guest lets its
file system take the new room. Nothing here can make a disk smaller or write into it: the file is only ever extended,
under a lock, after its size was read again. Repeating the command with the same size is safe and finishes a growth
that was interrupted."""

import json
import re
import sys

from . import compute_machine
from .compute_draft import check_row, local, proof, require, state
from .compute_errors import NO_ACTIVE_RECORD, ConfirmedRefusal, stderr_detail
from .compute_lifecycle import _refused, projection, result
from .compute_machine import HOST_ROOM_BYTES, amount, number
from .errors import BridgeError

GB = 10**9
TAKE_S = 120  # The guest looks at its disk every 10 seconds by itself. This is the wait for a slow one.
# In the guest, before anything is changed. An image without the program, or an older kernel, cannot take a longer disk
# while it runs.
CHECK = """
disk=$(basename "$(findmnt -nro SOURCE /)") || exit 23
[ -x /usr/lib/podos/vm-seed ] || exit 21
[ -e "/sys/class/block/$disk/rescan" ] || exit 22
stat -f -c '%b %S' /
"""
OLD_IMAGE, OLD_KERNEL = 21, 22
# In the container. SIZE and the room that stays free, in bytes. A difference below 16 MiB is no difference.
EXTEND = """
import fcntl,json,os,stat,sys
from pathlib import Path
root=Path("/workspace")/sys.argv[1]
want,spare=int(sys.argv[2]),int(sys.argv[3])
flags=os.O_NOFOLLOW|os.O_CLOEXEC
with os.fdopen(os.open(root/"disk.lock",os.O_RDWR|os.O_CREAT|flags,0o600),"r+") as lock:
    fcntl.flock(lock,fcntl.LOCK_EX)
    disk=os.open(root/"vm/root.ext4",os.O_RDWR|flags)
    before=os.fstat(disk)
    if not stat.S_ISREG(before.st_mode) or before.st_uid!=os.getuid(): raise ValueError("unexpected guest disk")
    room=os.fstatvfs(disk)
    most=max(before.st_size,before.st_blocks*512+room.f_bavail*room.f_frsize-spare)
    more=want-before.st_size
    answer="smaller" if more<=-2**24 else "same" if more<2**24 else "no_room" if want>most else "longer"
    if answer=="longer":
        os.ftruncate(disk,want)
        os.fsync(disk)
    print(json.dumps(dict(answer=answer,before=before.st_size,bytes=os.fstat(disk).st_size,most=most)))
"""
# In the guest, afterwards. With the right to do it the file system takes the room at once. Without it the image does
# that by itself. ENOUGH is the size of the file system that shows it. The last line is that size.
TAKE = """
size() { set -- $(stat -f -c '%b %S' /); echo $(($1 * $2)); }
sudo -n /usr/lib/podos/vm-seed grow >/dev/null 2>&1
seconds=0
while [ "$(size)" -lt "$1" ] && [ $seconds -lt "$2" ]; do sleep 1; seconds=$((seconds + 1)); done
size
"""


def wanted(size):
    """The new size in bytes: 80, 80g or 80GB, in GB of 10^9 bytes as in 4v24g80d."""
    match = re.fullmatch(r"([1-9][0-9]{0,4})(?:g|gb|d)?", str(size).strip().lower())
    if not match:
        raise BridgeError(
            "Give the new size of the whole disk in GB, for example 80. A disk cannot get smaller.",
            code="invalid_input",
        )
    return int(match[1]) * GB


def refusal(code, text):
    return ConfirmedRefusal(text, code=code)


def new_machine(seen, gigabytes):
    """The size of a new machine that has the disk that this one cannot get."""
    cpus, memory = seen.get("cpus") or 4, round((seen.get("memory_bytes") or 24 * 2**30) / 2**30)
    return f"{cpus}v{memory}g{gigabytes}d"


def ask_guest(manager, row, script, *argv, timeout=60):
    from .compute_guest import direct

    return direct(manager, row, ["sh", "-c", script, "_", *argv], timeout_ms=timeout * 1000)


def can_take(manager, row, name, size, at_restart):
    """The size of the guest's file system, or a refusal with the way out. None: the guest takes the room later."""
    reply = ask_guest(manager, row, CHECK)
    code = reply.get("exit_code")
    way_out = (
        f"The way out is a second machine: dot_bridge compute up NEW --size {size}, copy your files to it, then "
        f"dot_bridge compute down {name}."
    )
    if code == OLD_IMAGE:
        raise refusal(
            "lease_disk_fixed",
            "This guest was made from an older image, which keeps the size of its disk. Nothing was changed. "
            + way_out,
        )
    if code == OLD_KERNEL and at_restart:
        return None
    if code == OLD_KERNEL:
        kernel = row["compute"].get("guest_engine") or "older"
        raise refusal(
            "lease_disk_fixed",
            f"This guest runs on the kernel {kernel}, which sees a longer disk only when it starts. Nothing was "
            "changed. With --at-restart the disk gets longer now, and the guest takes it at its next start. That "
            f"start ends its programs and keeps its files. {way_out}",
        )
    require(code == 0, "The guest did not tell the size of its disk. " + stderr_detail(reply.get("stderr"), child=True))
    blocks, unit = reply["stdout"].split()
    return number(int(blocks) * int(unit))


def extend(manager, row, worker, want):
    from .compute_guest import execute

    argv = ["python3", "-IB", "-c", EXTEND, worker, str(want), str(HOST_ROOM_BYTES)]
    return json.loads(execute(manager, row, argv, 60))


def look_again(manager, worker):
    """So that ls, status and top show the new size at once, and not after the next look of the timer."""
    row = manager.record(worker)
    if not row or (facts := compute_machine.answer(manager, row)) is None:
        return
    facts.pop("portal")
    with state(manager, worker):
        row = manager.record(worker)
        local(manager, worker, row)
        compute_machine.compare(facts, row["compute"].get("machine") or {})
        row["compute"]["machine"] = facts
        manager._store(worker, row)


def grow(manager, lease, size, *, at_restart=False, say=lambda text: None):
    """Return the compute/1 report with `disk`, and the exit code. 0 only when the guest has the room."""
    from .compute_admission import authority_check, prefix
    from .compute_guest import seen as guest_seen
    from .compute_session import resolve_handle

    out = result(manager.home)
    pre = prefix(manager)
    try:
        want = wanted(size)
        worker = resolve_handle(manager, lease)
        out["handle"] = worker
        row = manager.record(worker)
        if row is None:
            raise BridgeError("No active compute lease.", code=NO_ACTIVE_RECORD)
        check_row(manager, worker, row)
        require(row.get("state") == "running", "Compute lease is unavailable.")
        out = projection(manager.home, worker, row)
        member, name = row["compute"], out["name"] or worker
        larger = new_machine(out["machine"] or {}, want // GB)
        if "guest_options" not in member:
            raise refusal(
                "lease_disk_fixed",
                "This lease has no guest. Its disk is that of the container, and the platform sets its size. Delete "
                f"files, or start one with a guest: dot_bridge compute up NEW --size {larger}.",
            )
        require(member.get("uml_identity"), "The guest was never started. Run compute up --resume first.")
        # The owner of the container and the identity of the guest, but no admission: a full disk can be what keeps
        # the guest from it.
        say("checking the lease and its guest")
        with authority_check(manager, worker, row, locked=False):
            proof(manager, worker, row, running=True)
            guest_seen(manager, worker, row)
        had = can_take(manager, row, name, larger, at_restart)
        say("making the disk of the guest longer")
        disk = extend(manager, row, worker, want)
        out["disk"] = {"before_bytes": disk["before"], "bytes": disk["bytes"], "most_bytes": disk["most"]}
        most = disk["most"] // GB
        if disk["answer"] == "smaller":
            raise refusal(
                "lease_disk_smaller",
                f"The disk has {amount(disk['before'])} already, and a disk cannot get smaller. Nothing was changed.",
            )
        if disk["answer"] == "no_room":
            if most * GB >= disk["before"] + 5 * GB:
                out["next_argv"] = [*pre, "grow", worker, str(most)]
            raise refusal(
                "lease_disk_no_room",
                f"The container has room for a disk of at most {most} GB, with {amount(HOST_ROOM_BYTES)} to spare for "
                "itself, and the platform sets the size of a container. Nothing was changed. Delete files in the "
                "guest, or save them elsewhere.",
            )
        if at_restart:
            from .msys_paths import bridge_command

            restart = [*pre, "guest", "restart", worker]
            out.update(
                state="pending",
                reason="lease_disk_at_restart",
                detail=f"The disk is {amount(disk['bytes'])} long now. The guest takes it at its next start, which "
                f"ends its programs and keeps its files. Run {bridge_command(restart)}. Login waits for admission.",
                next_argv=restart,
            )
            return out, 0
        say("waiting until the guest has the room")
        # ext4 keeps a part of the new room for itself.
        enough = max(had + (disk["bytes"] - disk["before"]) * 4 // 5, disk["bytes"] * 4 // 5)
        reply = ask_guest(manager, row, TAKE, str(enough), str(TAKE_S), timeout=TAKE_S + 480)
        now = number(reply["stdout"].split()[-1]) if reply.get("exit_code") == 0 else had
        look_again(manager, worker)
        out = {**projection(manager.home, worker, manager.record(worker)), "disk": out["disk"]}
        out["disk"].update(file_system_before_bytes=had, file_system_bytes=now)
        if now < enough:
            out.update(
                state="pending",
                reason="lease_disk_not_taken",
                detail=f"The disk is {amount(disk['bytes'])} long now, but the file system of the guest still has "
                f"{amount(now)}. Nothing is lost. The same command tries it again.",
                error_class="transient",
                next_argv=[*pre, "grow", worker, str(want // GB)],
            )
            return out, 1
        grown = disk["answer"] == "longer" or now > had
        out.update(
            reason="lease_disk_grown" if grown else "lease_disk_unchanged",
            detail=f"The file system of the guest has {amount(now)} now, before {amount(had)}. Nothing was restarted."
            if grown
            else f"The disk has {amount(disk['bytes'])} already.",
        )
        return out, 0
    except Exception as exc:
        following = out["next_argv"]
        out = {**_refused(out, exc), "next_argv": following}
        return out, 1


def tell(text):
    print(f"dot_bridge compute grow: {text}", file=sys.stderr, flush=True)
