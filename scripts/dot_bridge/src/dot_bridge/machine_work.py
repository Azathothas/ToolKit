# SPDX-License-Identifier: 0BSD
"""Read work through its owning machine. Selectors in the table also work with wait."""

import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from . import compute_job, machine_rules, machines
from .compute_errors import printable
from .errors import BridgeError, ValidationError
from .machine_workers import cli_command, cli_wait
from .work_placement import manager_for


table = machine_rules.table


def shown(machine, w):
    """One worker as a row of the table."""
    return dict(
        kind="worker",
        machine=machine,
        name=w["name"],
        state=w["status"],
        last_line=w.get("last_line") or "",
        why=" ".join(
            filter(
                None,
                [
                    w.get("error") or ("The turn finished." if w["status"] == "completed" else ""),
                    w.get("warning_not_sent"),
                    w.get("warning_also_ran"),
                ],
            )
        ),
        **{key: w[key] for key in ("reason", "started_by", "request_tokens", "also_ran") if w.get(key)},
    )


def read(home, args, group, errors=None):
    kind, name = group
    if kind == "worker":
        asked = SimpleNamespace(name=name, machine_action="status", away=None)
        workers = cli_command(home, asked)
        if asked.away and errors is not None:
            errors["/".join(group)] = f"Its rows are from the last look. {asked.away}"
        return [shown(name, w) for w in workers]
    with manager_for(home, args) as manager:
        result, code = compute_job.ask(manager, name, "list")
    if code or "jobs" not in result:
        raise BridgeError(result.get("detail") or "Could not read jobs.", code=result.get("reason") or "job_failed")
    return [
        dict(
            kind=kind,
            machine=name,
            name=j["name"],
            state=j["state"],
            last_line=j.get("last_line") or "",
            why="Stopped on request." if j["state"] == "stopped" else compute_job.verdict(j),
        )
        for j in result["jobs"]
    ]


def wait(selectors, read_group, timeout=None):
    try:
        groups = machine_rules.selected(selectors, ("worker", "job"))
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    stop, results = threading.Event(), queue.Queue()

    def monitor(group, names):
        try:
            while not stop.is_set():
                rows = read_group(group)
                for row in rows:
                    if row["name"] in names and row["state"] not in ("queued", "running", "preparing", "sending"):
                        results.put((row, 0))
                        return
                if missing := names - {row["name"] for row in rows}:
                    raise ValidationError("Unknown work: " + ", ".join(sorted(missing)))
                stop.wait(2)
        except Exception as exc:
            results.put((dict(machine=group[1], detail=str(exc)), 1))

    try:
        for group, names in groups.items():
            threading.Thread(target=monitor, args=(group, names), daemon=True).start()
        import time

        deadline = None if timeout is None else time.monotonic() + timeout
        errors = []
        while len(errors) < len(groups):
            result, code = results.get(timeout=None if deadline is None else max(0, deadline - time.monotonic()))
            if not code:
                return result, 0
            errors.append(result)
        return {"errors": errors}, 1
    except queue.Empty:
        return {"reason": "wait_timeout", "errors": errors}, compute_job.STILL_RUNS
    finally:
        stop.set()


def command(home, args):
    def lookup(group):
        return read(home, args, group)

    if args.machine_action == "wait" and not args.work:
        found, working = cli_wait(home, compute_job.seconds_of(args.timeout) if args.timeout else None)
        rows = [shown(view["machine"], view) for view in found]
        detail = None if rows else "Nothing has ended yet." if working else "No worker runs, and each end was told."
        if rows and not args.as_json:
            return table(rows), 0
        return dict(ended=rows, detail=detail), compute_job.STILL_RUNS if working and not rows else 0
    if args.machine_action == "wait":
        return wait(args.work, lookup, compute_job.seconds_of(args.timeout) if args.timeout else None)
    errors = {}
    with manager_for(home, args) as manager:
        leases = compute_job.running_leases(manager, errors)
    groups = [("worker", name) for name in machines.load(home)] + [("job", name) for name, _ in leases]
    rows = []
    with ThreadPoolExecutor(max_workers=16) as pool:
        pending = [(group, pool.submit(read, home, args, group, errors)) for group in groups]
        for group, future in pending:
            try:
                rows.extend(future.result())
            except Exception as exc:
                errors["/".join(group)] = str(exc)
    if args.as_json:
        return {"work": rows, "errors": errors}, int(bool(errors))
    return "\n".join([table(rows), *(printable(f"{key}: {why}") for key, why in errors.items())]), int(bool(errors))
