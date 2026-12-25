# SPDX-License-Identifier: 0BSD
"""What the lease timer last saw of a machine: size, disk, processes and kernel. Status and ls only read it."""

import json
import re
import sys
import time

from .compute_draft import grant_ended, reply_lost
from .compute_host import PROCESS_LIMIT, PROCESS_WARN_PERCENT

OBSERVE_S = 240
RELAY_RETRY_S = 60
STALE_S = 900  # An older observation is told as what it is: the past.
OBSERVE_TIMEOUT_MS = 20_000
DISK_WARN_PERCENT = 90
# One program for a plain machine and for a guest. The process limit of a guest is that of its own kernel. `portal`
# says whether anything accepts connections on the port of the owner portal.
OBSERVE = """
import json,os,re,socket
from pathlib import Path
def words(path):
    try: return Path(path).read_text().split()
    except OSError: return []
cpus=len(os.sched_getaffinity(0))
quota=words("/sys/fs/cgroup/cpu.max")
if len(quota)==2 and quota[0]!="max": cpus=min(cpus,max(1,int(quota[0])//int(quota[1])))
memory=int(re.search(r"^MemTotal:\\s+(\\d+) kB$",Path("/proc/meminfo").read_text(),re.M)[1])*1024
for name in ("memory.max","memory.high"):
    limit=words("/sys/fs/cgroup/"+name)
    if limit and limit[0]!="max": memory=min(memory,int(limit[0]))
disk=os.statvfs("/workspace" if os.path.isdir("/workspace") else "/")
used=(disk.f_blocks-disk.f_bfree)*disk.f_frsize
limits=[int(v[0]) for v in (words("/proc/sys/kernel/pid_max"),words("/proc/sys/kernel/threads-max")) if v]
try:
    socket.create_connection(("127.0.0.1",8080),2).close(); portal=True
except OSError: portal=False
print(json.dumps(dict(cpus=cpus,memory_bytes=memory,disk_bytes=disk.f_blocks*disk.f_frsize,disk_used_bytes=used,
    disk_free_bytes=disk.f_bavail*disk.f_frsize,processes=sum(n.isdigit() for n in os.listdir("/proc")),
    process_limit=min(limits,default=0),kernel=os.uname().release,portal=portal)))
"""
NUMBERS = ("cpus", "memory_bytes", "disk_bytes", "disk_used_bytes", "disk_free_bytes", "processes", "process_limit")


def look(manager, row):
    """One command on the machine, over the channel that every visit of the timer uses. No login."""
    argv = ["/usr/bin/python3", "-IB", "-c", OBSERVE]
    guest = "guest_options" in row["compute"]
    if guest:
        from .compute_guest import direct

        reply = direct(manager, row, argv, timeout_ms=OBSERVE_TIMEOUT_MS)
    else:
        reply = manager.service.execute(row["environment_id"], argv, cwd="/tmp", timeout_ms=OBSERVE_TIMEOUT_MS)
    if reply.get("exit_code") != 0:
        return None
    seen = json.loads(reply["stdout"])
    facts = {name: int(seen[name]) for name in NUMBERS}
    if not guest or facts["process_limit"] <= 0:
        facts["process_limit"] = PROCESS_LIMIT
    return {**facts, "kernel": str(seen["kernel"])[:80], "portal": seen["portal"] is True, "at": time.time()}


def observe(manager, worker, row):
    """Part of a timer visit whose lease was proven. A machine that does not answer this keeps its last observation."""
    from .compute_admission import FAILURES
    from .compute_draft import local
    from .compute_maintenance import time_for_repair

    member = row["compute"]
    last = member.get("machine") or {}
    pause = RELAY_RETRY_S if last.get("relay_failed") else OBSERVE_S
    if member.get("guest_stopped") or 0 <= time.time() - last.get("at", 0) < pause or not time_for_repair():
        return
    try:
        facts = look(manager, row)
    except FAILURES:
        return
    if facts is None:
        return
    if not facts.pop("portal") and "guest_options" not in member and (member.get("ssh") or {}).get("origin"):
        # The relay behind the owner portal ended by itself. A guest has a supervisor for it. A relay that does not
        # start costs the logins, never the copies of the outputs or the renewal: it is noted and tried again.
        from .compute_record import step
        from .compute_repeat import cause_text
        from .compute_session import start_portal

        step("starting the relay of the portal again")
        try:
            start_portal(manager, worker, row)
        except FAILURES as exc:
            facts["relay_failed"] = cause_text(exc)
    local(manager, worker, row)
    member["machine"] = facts
    manager._store(worker, row)


def percent(part, whole, up=0):
    return (100 * part + up * (whole - 1)) // whole if whole > 0 else None


def report(member, now):
    """The stored observation in the form of the compute/1 report, or None before the first one."""
    facts = member.get("machine")
    if not isinstance(facts, dict):
        return None
    from .compute_lifecycle import utc

    taken, free = facts["disk_used_bytes"], facts["disk_free_bytes"]
    return {
        "size": f"{facts['cpus']}v{round(facts['memory_bytes'] / 2**30)}g{round(facts['disk_bytes'] / 10**9)}d",
        "cpus": facts["cpus"],
        "memory_bytes": facts["memory_bytes"],
        "disk_bytes": facts["disk_bytes"],
        "disk_used_percent": percent(taken, taken + free, up=1),  # as df counts it
        "processes": facts["processes"],
        "process_limit": facts["process_limit"],
        "process_percent": percent(facts["processes"], facts["process_limit"]),
        "kernel": facts["kernel"],
        "observed_at": utc(facts["at"]),
        "observed_seconds_ago": max(0, int(now - facts["at"])),
        **({"relay_failed": facts["relay_failed"]} if facts.get("relay_failed") else {}),
    }


PROCESSES_HIGH = re.compile(r"\d+ of about \d+ processes exist\. .*? replace the machine\.")


def warnings(seen):
    """What the user has to act on, from `report`."""
    if not seen:
        return []
    found = []
    old = seen["observed_seconds_ago"] > STALE_S
    if seen.get("relay_failed"):
        found.append(
            f"The relay of the portal does not start, so logins fail: {seen['relay_failed']}. The lease timer tries it "
            "again. compute up --resume checks the lease now."
        )
    if (seen["disk_used_percent"] or 0) > DISK_WARN_PERCENT:
        when = f"was {seen['disk_used_percent']} percent full {span(seen['observed_seconds_ago'])} ago"
        disk = when if old else f"is {seen['disk_used_percent']} percent full"
        found.append(f"The disk {disk}. Delete files or save them elsewhere.")
    if (seen["process_percent"] or 0) >= PROCESS_WARN_PERCENT:
        found.append(
            f"{seen['processes']} of about {seen['process_limit']} processes exist. At the limit the machine starts no "
            "command. End programs, or save the outputs with compute checkpoint and replace the machine."
        )
    return found


def restarts(member):
    """The last restart by the platform for the report, with what it kept and what it ended, or None."""
    from .compute_lifecycle import utc
    from .compute_session import LISTENER_ENDED

    last, pending = member.get("restarted") or {}, member.get("restart") or {}
    at, count = last.get("at"), last.get("count", 0)
    if pending and pending.get("reason") != LISTENER_ENDED:
        at, count = pending["at"], count + 1  # It is not completely admitted again yet.
    if not count:
        return None
    ended = (
        "The guest started again from its disk, so all its sessions and programs ended"
        if "guest_options" in member
        else "Running programs, background jobs and /dev/shm are gone"
    )
    often = f" (restart {count} of this lease)" if count > 1 else ""
    kept = "its files, its SSH key and the lease are unchanged"
    return {
        "at": utc(at),
        "count": count,
        "detail": f"The platform restarted the machine at {utc(at)}{often}. {ended}; {kept}.",
    }


def condition(row):
    """One word for the state of a lease, from the stored record."""
    member = row["compute"]
    if reply_lost(row):
        return "unconfirmed"
    if row.get("state") != "running":
        return "ending" if row.get("state") == "cleanup_pending" else str(row.get("state") or "unverified")
    if member.get("replaced"):
        return "replaced"
    if grant_ended(row, 0):
        return "expired"
    if member.get("stopped_since"):
        return "stopped"
    if member.get("restart") or member.get("guest_repair_pending"):
        return "repairing"
    if member.get("guest_stopped"):
        return "guest stopped"
    return "running" if member.get("admission", "admitted") == "admitted" else member["admission"]


# --- compute ls in a terminal -------------------------------------------------------------------------------

COLUMNS = ("NAME", "STATE", "SIZE", "DISK", "PROCS", "SEEN", "AGE", "ENDS", "KERNEL", "PROFILE")


def span(seconds):
    minutes = max(0, int(seconds)) // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h{minutes % 60:02d}m" if hours < 24 else f"{hours // 24}d{hours % 24}h"


def lease_row(row):
    lease, dash = row.get("compute") or {}, "-"
    seen = lease.get("machine") or {}

    def share(key):
        return dash if seen.get(key) is None else f"{seen[key]}%"

    ends = dash if lease.get("remaining_seconds") is None else "in " + span(lease["remaining_seconds"])
    if lease.get("condition") == "expired":
        ends = "ended " + str(lease.get("service_expires_at"))
    elif lease.get("kept_until"):
        ends = "kept until " + lease["kept_until"].removeprefix("until ")
    return (
        lease.get("name") or row["name"],
        lease.get("condition") or row["state"],
        seen.get("size") or dash,
        share("disk_used_percent"),
        share("process_percent"),
        dash if seen.get("observed_seconds_ago") is None else span(seen["observed_seconds_ago"]) + " ago",
        dash if lease.get("age_seconds") is None else span(lease["age_seconds"]),
        ends,
        seen.get("kernel") or dash,
        row.get("profile") or dash,
    )


def silent_timer(lease):
    """A lease that nobody looks after: its facts are old and nothing renews it."""
    timer = lease.get("timer") or {}
    tick = timer.get("last_tick", 0)
    from .compute_maintenance import problem_text

    if (timer.get("failed") or {}).get("since") and (problem := problem_text(timer)):
        return f"The lease timer is {problem}"
    if lease.get("condition") not in ("running", "expired", "repairing") or time.time() - tick <= STALE_S:
        return None
    since = f"for {span(time.time() - tick)}" if tick else "yet"
    return f"The lease timer has not looked at it {since}. Any compute up, keep or extend command starts the timer."


def table(report):
    """The leases as a table with one line for each thing to know, and how much else the listing has."""
    leases = [r for r in report["resources"] if r["kind"] == "lease" and r.get("compute")]
    lines = []
    if leases:
        rows = [COLUMNS, *map(lease_row, leases)]
        widths = [max(len(row[i]) for row in rows) for i in range(len(COLUMNS))]
        lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]
        for row in leases:
            lease = row["compute"]
            name = lease.get("name") or row["name"]
            restarted = (lease.get("restarted") or {}).get("detail")
            for text in (restarted, lease.get("warning"), silent_timer(lease), row.get("reason")):
                if text:
                    lines.append(f"{name}: {text}")
    else:
        lines = ["No compute lease. dot_bridge compute up NAME starts one."]
    # The command itself says once that the sign-in was revoked, in place of a line for each source.
    codes = {source: code for source, code in report["errors"].items() if code != "reauth_required"}
    lines += [f"Could not read {source}: {code}" for source, code in codes.items()]
    others = len(report["resources"]) - len(leases)
    if others:
        lines.append(f"{others} other entries (environments, slots, configurations, workers): compute ls --json")
    return "\n".join(lines)


def wants_table(args):
    """A person at a terminal reads a table. Programs keep the JSON report, with or without --json."""
    return not args.as_json and sys.stdout.isatty()
