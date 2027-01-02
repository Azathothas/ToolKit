# SPDX-License-Identifier: 0BSD
"""`compute top`: every leased machine of every profile on this PC, with the reasons to act before one fails.

It reads what the lease timers stored (compute_machine). It asks no machine and no service, and needs no sign-in, so
it costs the same for one machine and for thirty. Each value is as old as the last look at its machine, and the
answer says how old that is."""

import json
import stat
import sys
import time

from . import compute_download, compute_fitness, compute_machine, compute_tls
from .compute_draft import other_build
from .compute_errors import with_codes
from .compute_fleet_mark import claim, refuse_open_replacement, shown, spare
from .compute_lifecycle import damaged_keep, expiry_warning, projection, utc
from .compute_machine import STALE_S, amount, span
from .compute_session import NewDisk

SCHEMA = "compute-top/1"
COLUMNS = (
    *("NAME", "STATE", "PROCESSOR", "SPEED", "WORK", "CPU", "LOAD", "MEMORY", "DISK", "PROCS", "NET IN/OUT"),
    *("SEEN", "ENDS", "PROFILE", "UNFIT", "DOWNLOAD", "TLS"),
)
GONE = ("expired", "replaced", "ending", "closing")  # Nobody can act on the disk of a machine that ended.


def homes(home, *, known=None):
    """{folder: name} of every profile on this PC, with this one first."""
    from .slot_holders import _profiles

    if known is None:
        known = _profiles() or {}
    return {home: known.get(home) or "current", **{k: name or k.parent.name for k, name in known.items() if k != home}}


def assign(home, lease, who):
    from .compute_draft import state
    from .compute_session import resolve_handle
    from .env_access import Environments
    from .errors import ValidationError

    if who is not None and not (who.isprintable() and who.strip() and len(who) <= 80):
        raise ValidationError("Use 1 to 80 printable characters for the assignment.")
    manager = Environments(home, None, None)
    worker = resolve_handle(manager, lease)
    with state(manager, worker):
        row = manager.record(worker)
        if not row or (row.get("compute") or {}).get("class") != "dot_draft" or other_build(row):
            raise ValidationError("Choose a compute lease managed by this build.")
        context = row["compute"].get("context")
        if context is not None and (not isinstance(context, dict) or context.get("profile") != str(home.resolve())):
            raise ValidationError(
                "This lease was created in another profile or its profile receipt is invalid. Run compute assign in the profile that created it."
            )
        if who is None:
            row["compute"].pop("assigned_to", None)
        else:
            row["compute"]["assigned_to"] = who.strip()
            if spare(row["compute"]):
                refuse_open_replacement(manager, row["compute"], lease)
                claim(row["compute"], "assigned", lease)
        manager._store(worker, row)
        return {"handle": worker, "assigned_to": row["compute"].get("assigned_to")}


def timer_findings(lease):
    """The lease timer renews the lease and looks at its machine. What keeps it from that is the first thing to know."""
    from .compute_maintenance import problem_text

    found = []
    if text := compute_machine.silent_timer(lease):
        found.append({"reason": "timer_silent", "text": text})
    elif problem := problem_text(lease.get("timer")):
        found.append({"reason": "timer_hindered", "text": f"The last visit of the lease timer was {problem}."})
    return found


def workers_on(home):
    """{lease: number of its workers that run now} from the records of this PC, or None if they cannot be read."""
    from . import machines
    from .compute_session import SUFFIX
    from .machine_workers import running_on

    try:
        counts = {}
        for name, one in machines.load(home).items():
            if one.get("lease"):
                handle = one["host"].removesuffix(SUFFIX)
                counts[handle] = counts.get(handle, 0) + len(running_on(home, name))
        return counts
    except Exception:  # noqa: BLE001 - the machines are shown without them
        return None


def machine(home, profile, handle, row, now, workers=None, **shared):
    """One machine for the answer. Every key is always there, and null is a value that nobody knows.

    `shared`: what `projection` takes, read once for all machines of the profile."""
    kernel_old, kernel_started_old = compute_machine.old_kernel(row)
    router_old = compute_machine.old_router(row)
    lease = projection(home, handle, row, **shared)
    seen = lease["machine"] or {}
    name = lease["name"] or handle
    age = seen.get("observed_seconds_ago")
    found = timer_findings(lease)
    if lease.get("old_notice"):
        found.append({"reason": "replacement_old", "text": lease["old_notice"]})
    if fault := lease.get("unfit"):
        from .compute_replace_plan import notice

        found.append({"reason": "lease_unfit", "text": notice(name, fault)})
    if lease["condition"] == "new disk":
        found.insert(0, {"reason": "new_disk", "text": str(NewDisk.of(row["compute"]))})
    elif lease["condition"] not in GONE:
        found += compute_machine.findings(seen, name)

        found += compute_tls.findings(row["compute"], name)
        if text := damaged_keep(row, name):
            found.append({"reason": "keep_damaged", "text": text})
    if other_build(row):
        text = "Another build of dot_bridge looks after this lease. Its values are in the reports of that build."
        found = [{"reason": "other_build", "text": text}]
    grant = row["compute"].get("grant")
    if isinstance(grant, (int, float)) and (text := expiry_warning(row, grant, now, handle)):
        found.insert(0, {"reason": "ends_soon", "text": text})
    load = seen.get("load") or (None, None)
    return {
        "profile": profile,
        "name": lease["name"],
        "handle": handle,
        "state": lease["condition"],
        "size": seen.get("size"),
        "observed_at": seen.get("observed_at"),
        "observed_seconds_ago": age,
        "old": age is None or age > STALE_S,
        "cpus": seen.get("cpus"),
        "cpu_model": seen.get("cpu_model"),
        "cpu_type": seen.get("cpu_type"),
        "speed_seconds": seen.get("speed_seconds"),
        "unfit": lease.get("unfit"),
        "download": lease.get("download"),
        "jobs_running": seen.get("jobs_running"),
        "workers_running": workers,
        "cpu_percent": seen.get("cpu_percent"),
        "load_1m": load[0],
        "load_5m": load[1],
        "memory_bytes": seen.get("memory_bytes"),
        "memory_used_percent": seen.get("memory_used_percent"),
        "disk_bytes": seen.get("disk_bytes"),
        "disk_free_bytes": seen.get("disk_free_bytes"),
        "disk_used_percent": seen.get("disk_used_percent"),
        "disk_full_in_seconds": seen.get("disk_full_in_seconds"),
        "disk_can_grow_to_bytes": seen.get("disk_can_grow_to_bytes"),
        "processes": seen.get("processes"),
        "process_limit": seen.get("process_limit"),
        "process_percent": seen.get("process_percent"),
        "net_in_bytes_per_second": seen.get("net_in_bytes_per_second"),
        "net_out_bytes_per_second": seen.get("net_out_bytes_per_second"),
        "answer_seconds": seen.get("answer_seconds"),
        "age_seconds": lease["age_seconds"],
        "platform_up_seconds": lease["platform_up_seconds"],
        "expires_at": lease["expires_at"],
        "remaining_seconds": lease["remaining_seconds"],
        "kept_until": lease["kept_until"],
        **{k: lease[k] for k in ("ends_if_pc_off_at", "least_left_seconds", "least_left_reason") if k in lease},
        "assigned_to": row["compute"].get("assigned_to"),
        "given_out": not row["compute"].get("fleet"),
        "shares": lease["shares"] or [],
        "group": lease["group"],
        "kernel_old": kernel_old,
        "kernel_started_old": kernel_started_old,
        "router_old": router_old,
        "tls": lease.get("tls") or compute_tls.report({}),
        "warnings": found,
    }


def profile_machines(place, profile, now, warnings=None):
    from .env_access import Environments

    machines = []
    path = place / ".dot_bridge" / "env" / "leases.json"
    unread = {}
    try:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            pass  # The registry reader checks for a writer between renames.
        else:
            if not stat.S_ISREG(mode):
                return [], {f"{profile}: leases": "invalid_registry"}
        rows = Environments(place, None, None).records(errors=unread)
    except Exception as exc:  # noqa: BLE001
        rows, unread = {}, {"leases": getattr(exc, "code", type(exc).__name__)}
    workers = workers_on(place) if rows else {}
    setting, once = None, {}
    if rows:
        from functools import cache
        from .compute_autostart import state
        from .compute_lifecycle import profile_lead
        from .compute_maintenance import living, waiting_launcher
        from .compute_record import env_names
        from .compute_switch import is_off
        from .install_mcp import launcher_command

        setting = profile_lead(place)  # Once for all its leases, as all of these.
        once = dict(
            launcher=launcher_command(),
            timer_state=cache(state),
            holder_profile=profile,
            living=living(place),
            setting=setting,
            names=env_names(place),
            waiting=cache(waiting_launcher),
            folder=str(place.resolve()),
            off=is_off(place),
        )
    if warnings is not None and setting and setting[1]:
        warnings.append(f"{profile}: {setting[1]}")
    from .compute_disturbance import contract_findings

    findings = contract_findings(rows)
    for handle, row in rows.items():
        if not isinstance(row.get("compute"), dict) or row["compute"].get("class") != "dot_draft":
            continue
        try:
            count = None if workers is None else workers.get(handle, 0)
            one = machine(place, profile, handle, row, now, count, **once)
            table({"machines": [one], "errors": {}})  # A damaged value shows here and costs only this lease.
            if finding := findings.get(row.get("account")):
                one["service_drift"] = finding
            machines.append(one)
        except Exception as exc:  # noqa: BLE001
            unread["lease " + handle] = getattr(exc, "code", type(exc).__name__)
    return machines, {f"{profile}: {what}": code for what, code in unread.items()}


def look(home, *, only=False):
    """The answer of `compute top`: all machines, and the profiles whose records could not be read."""
    from .compute_lifecycle import pause_summary

    now, machines, errors, warnings = time.time(), [], {}, []
    for place, profile in homes(home).items():
        if only and place != home:
            continue
        rows, unread = profile_machines(place, profile, now, warnings)
        machines.extend(rows)
        errors.update(unread)
    machines.sort(key=lambda m: (m["profile"], m["name"] or "~", m["handle"]))
    out = {"schema": SCHEMA, "at": utc(now), "machines": machines, "errors": errors, **pause_summary(machines)}
    from .compute_disturbance import contract_summary

    out.update(contract_summary(machines))
    return {**out, "setting_warnings": warnings} if warnings else out


def work_text(row):
    """`2 jobs, 1 worker`, as short as a column needs it: `2j 1w`. `-` is none, and `?` is what nobody knows."""
    counts = [(row["jobs_running"], "j"), (row["workers_running"], "w")]
    if all(count is None for count, _ in counts):
        return "?"
    return " ".join(f"{'?' if count is None else count}{letter}" for count, letter in counts if count != 0) or "-"


def cells(row):
    dash, mark = "-", "?" if row["old"] and row["observed_at"] else ""

    def share(key, whole=None, unit=10**9):
        if row[key] is None:
            return dash
        return f"{row[key]}%{mark}" + (f" of {round(row[whole] / unit)}G" if whole and row[whole] else "")

    net = [row["net_in_bytes_per_second"], row["net_out_bytes_per_second"]]
    ends = dash if row["remaining_seconds"] is None else "in " + span(row["remaining_seconds"])
    if row["kept_until"]:
        ends = "kept until " + row["kept_until"].removeprefix("until ")
    if row["state"] == "expired":
        ends = f"ended {row['expires_at']}"
    return (
        row["name"] or row["handle"],
        row["state"] if row["given_out"] else shown({"fleet": True}, row["state"]),
        row["cpu_type"] or dash,
        compute_machine.speed_text(row["speed_seconds"]),
        work_text(row),
        share("cpu_percent"),
        dash if row["load_1m"] is None else f"{row['load_1m']:.1f}/{row['cpus']}{mark}",
        share("memory_used_percent", "memory_bytes", 2**30),  # As in the size of a machine: 4v24g53d.
        share("disk_used_percent", "disk_bytes"),
        dash if row["processes"] is None else f"{row['processes']}{mark}",
        dash if None in net else " / ".join(amount(count).replace(" ", "") for count in net),
        dash if row["observed_seconds_ago"] is None else span(row["observed_seconds_ago"]) + " ago",
        ends,
        row["profile"],
        compute_fitness.label(row),
        compute_download.text(row.get("download")),
        {"readable": "READABLE", "whole": "whole"}.get(row.get("tls", {}).get("state"), "?"),
    )


def table(answer):
    """The machines with a finding first, then one line for each finding."""
    machines = sorted(answer["machines"], key=lambda m: not m["warnings"])
    if machines:
        rows = [COLUMNS, *map(cells, machines)]
        widths = [max(len(row[i]) for row in rows) for i in range(len(COLUMNS))]
        lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]
        if any(m["old"] and m["observed_at"] for m in machines):
            lines.append(f"? is a value of more than {span(STALE_S)} ago.")
    else:
        lines = ["No compute lease on this PC. dot_bridge compute up NAME starts one."]
    for row in machines:
        told = [found["text"] for found in row["warnings"]] + compute_machine.shared(row)
        if isinstance(who := row.get("assigned_to"), str) and who.isprintable() and len(who) <= 80:
            told.append(f"Assigned to {who}.")
        lines += [f"{row['name'] or row['handle']}: {text}" for text in told]
    lines += compute_machine.old_kernel_lines(
        (m["name"] or m["handle"], (m.get("kernel_old", False), m.get("kernel_started_old")), m.get("router_old"))
        for m in machines
    )
    if pause := answer.get("before_pause"):
        lines.append(pause)
    lines += [item["detail"] for item in answer.get("service_drift", [])]
    lines += answer.get("setting_warnings", [])
    return "\n".join([*lines, *(f"Could not read {what}: {code}" for what, code in answer["errors"].items())])


def show(home, *, only=False, as_json=False, every=None, out=None):
    """Print the answer once, or again and again until Ctrl-C. With --json each answer of a watch is one line."""
    out = out or sys.stdout
    terminal = out.isatty()
    try:
        while True:
            answer = look(home, only=only)
            with_codes(answer, bool(answer["errors"]), "top")
            if as_json:
                text = json.dumps(answer, ensure_ascii=False, indent=None if every else 2)
            else:
                text = table(answer)
                if every:
                    text = f"{answer['at']}, again every {every:g} s. Ctrl-C ends it.\n{text}"
            # In a terminal a new table takes the place of the last one.
            out.write(("\x1b[H\x1b[2J" if every and terminal and not as_json else "") + text + "\n")
            out.flush()
            if not every:
                return int(bool(answer["errors"]))
            time.sleep(every)
    except KeyboardInterrupt:
        return 0
