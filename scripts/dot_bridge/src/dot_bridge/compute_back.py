# SPDX-License-Identifier: 0BSD
"""Observe the gap without admitting, repairing or renewing a lease."""

from contextlib import suppress
import json
import re

from . import compute_away, compute_draft, compute_lifecycle as life, compute_revive
from .compute_unsaved import JOB_INVENTORY
from .fileio import read_shared


def last_look(home):
    try:
        mark = json.loads(read_shared(home / ".dot_bridge/env/last-look.json"))
        before = mark.get("before", mark)
        for key in ("local", "at"):
            life.utc(before[key])
        for handle, entry in before["machines"].items():
            if not re.fullmatch(r"env-[0-9a-f]{32}", handle) or not isinstance(entry.get("name"), str):
                return {}
            if entry.get("grant") is not None:
                life.utc(entry["grant"])
        return before
    except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError, RecursionError):
        return {}


# The normal job list creates its directory and a lock. Only read the end receipts here.
RECEIPTS = (
    "import json,os,time\n"
    + JOB_INVENTORY
    + """
finished=[]
_,misses=job_inventory(os.path.expanduser("~"),time.monotonic()+2,finished)
from pathlib import Path
boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip()
print(json.dumps(dict(jobs=finished,misses=misses,boot=boot)))
"""
)


def jobs(manager, row, entry, since):
    from .compute_guest import direct

    member = row["compute"]
    argv = ["/usr/bin/python3", "-IB", "-c", RECEIPTS]
    if "guest_options" in member:
        reply = direct(manager, row, argv, timeout_ms=3000, rpc_timeout=3)
    else:
        reply = manager.service.execute(row["environment_id"], argv, cwd="/tmp", timeout_ms=3000, rpc_timeout=3)
    if reply["exit_code"]:
        raise ValueError
    result = json.loads(reply["stdout"])
    boot = (member.get("ssh") or {}).get("boot_id")
    if boot and result.get("boot") and boot != result["boot"]:
        entry["restarted"] = True
    entry["jobs"] = []
    for name, ended, code in result["jobs"]:
        if type(code) is not int or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
            raise ValueError
        if ended >= since:
            entry["jobs"].append(dict(name=name, ended_at=life.utc(ended), exit_code=code))
    if result["misses"]:
        entry["jobs_unknown"] = True


def observe(manager, handle, row, before):
    member = row["compute"]
    life.local(manager, handle, row, retiring=True)
    _, env = compute_draft.identities(row)
    compute_draft.require(env == row["environment_id"], "Lease changed.")
    status = compute_draft.environment_status(manager, row, env, running=False)
    phase = status.get("phase")
    old = before.get("machines", {}).get(handle, {})
    known = old.get("grant") or member.get("grant")
    compute_draft.require(compute_draft.identity(phase), "Missing machine phase.")
    entry = dict(exit_code=0, phase=phase, last_grant=life.utc(known) if known else None)
    if phase == "deleted":
        return dict(entry, state="lost", confirmed_at=life.utc(life.renewal_clock(manager, row, answered=True)))
    grant = life.grant_deadline(manager, row)
    entry["service_expires_at"] = life.utc(grant)
    if compute_draft.confirmed_expiry(row, grant):
        return dict(entry, state="lost", ended_at=life.utc(grant))
    renewal = member.get("renewal") or {}
    if known and grant > known:
        if renewal.get("dispatched") and "verified_grant" not in renewal:
            entry["renewal_unattributed"] = True
        elif grant != renewal.get("verified_grant"):
            entry["renewed_elsewhere"] = True
    restart = member.get("restart") or member.get("restarted") or {}
    if restart.get("at", 0) > before.get("local", 0):
        entry["restarted"] = True
    if phase != "running" or status.get("status") != "connected" or status.get("failure"):
        return dict(
            entry,
            state="starting" if phase in ("starting", "creating", "restarting") else "unavailable",
            jobs_unknown=True,
        )
    entry["state"] = "live"
    if life.quiet_notice(row) or member.get("guest_stopped") or life.another_machine(member):
        entry["jobs_unknown"] = True
    else:
        try:
            jobs(manager, row, entry, before.get("at", 0))
        except Exception:
            entry["jobs_unknown"] = True
    return entry


def within(home, mark):
    """The time of the mark is exact to so many seconds: the timer may have run so much longer."""
    from .compute_maintenance import MARK_S, PASS_S

    seconds = mark.get("within", 0)
    try:
        whole = json.loads(read_shared(home / ".dot_bridge/env/last-look.json"))
        if "before" not in whole and whole.get("local") == mark.get("local"):
            seconds = MARK_S + PASS_S  # The mark of the running timer itself, written once a minute.
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    return seconds if type(seconds) in (int, float) else None


def archived(home, handle):
    """How the history says that this lease ended."""
    from .compute_history import folder, read_archive
    from .managed_usage import digest

    record = read_archive(folder(home) / (digest(handle) + ".json"))
    return record if isinstance(record, dict) and record.get("handle") == handle else {}


def back(context, args, *, manager=None, visible=None, marks=None):
    homes = compute_away.profiles(context) if manager is None else {manager.home: context.name}
    if marks is None:
        marks = {home: last_look(home) for home in homes}

    def visit(m, handle, row):
        return observe(m, handle, row, marks[m.home])

    rows = compute_away.fleet(context, args, visit, manager=manager, visible=visible)
    since, exact = {}, {}
    for home, profile in homes.items():
        mark = marks[home]
        since[profile] = life.utc(mark["at"]) if mark else None
        exact[profile] = within(home, mark) if mark else None
        for handle, old in mark.get("machines", {}).items():
            if visible is not None and handle not in visible:
                continue
            name = old["name"]
            if len(homes) > 1:
                name = f"{profile}/{name}"
            if any(
                r.get("handle") == handle and (len(homes) == 1 or r["name"].startswith(profile + "/")) for r in rows
            ):
                continue
            entry = dict(name=name, handle=handle, state="unknown", exit_code=1)
            with suppress(OSError, ValueError, OverflowError, RecursionError):
                released = compute_revive.receipt(home, handle).get("released_at")
                if type(released) in (int, float) and released > 0:
                    entry.update(state="lost", released_at=life.utc(released), exit_code=0)
            with suppress(OSError, ValueError, OverflowError, RecursionError):
                record = archived(home, handle)
                if type(record.get("ended")) in (int, float):
                    entry.setdefault("released_at", life.utc(record["ended"]))
                    entry.update(state="lost", exit_code=0)
                    if record.get("reason") not in (None, "unknown"):
                        entry["end_reason"] = record["reason"]
            if old.get("grant"):
                entry["last_grant"] = life.utc(old["grant"])
            rows.append(entry)
    for row in rows:
        if row["exit_code"]:
            row.update(state="unknown", next_step="Run dot_bridge compute list to check the lease.")
    return dict(
        since=since, since_within_seconds=exact, machines=rows, exit_code=int(any(r["exit_code"] for r in rows))
    )


def back_text(report):
    exact = report["since_within_seconds"]
    lines = [
        "Since "
        + ", ".join(
            f"{profile} {at} (up to {exact[profile]} s later)"
            if at and exact[profile]
            else f"{profile} {at or 'unknown (no timer mark)'}"
            for profile, at in report["since"].items()
        )
    ]
    groups = {}
    for row in report["machines"]:
        parts = [row["name"]]
        for key in ("ended_at", "released_at", "confirmed_at", "service_expires_at"):
            if row.get(key):
                parts.append(
                    {
                        "released_at": "released",
                        "confirmed_at": "confirmed lost",
                        "service_expires_at": "until",
                        "ended_at": "ended",
                    }[key]
                    + " "
                    + row[key]
                )
                break
        if row.get("end_reason"):
            parts.append(f"({row['end_reason']})")
        if row.get("renewed_elsewhere"):
            parts.append("renewed elsewhere")
        if row.get("renewal_unattributed"):
            parts.append("renewal source unknown")
        if row.get("restarted"):
            parts.append("restarted")
        if row.get("jobs_unknown"):
            parts.append("jobs unknown")
        parts.extend(f"{job['name']} exit {job['exit_code']}" for job in row.get("jobs", []))
        if row.get("next_step"):
            parts.extend([row.get("reason", ""), row["next_step"]])
        groups.setdefault(row["state"], []).append(" ".join(parts))
    for state, items in groups.items():
        lines.append(state.capitalize() + ": " + ", ".join(items))
    return "\n".join(lines if groups else [*lines, "No machines."])
