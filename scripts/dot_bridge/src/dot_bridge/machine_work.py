# SPDX-License-Identifier: 0BSD
"""Read work through its owning machine. Selectors in the table also work with wait."""

import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from . import compute_job, machines
from .compute_errors import printable
from .errors import BridgeError, ValidationError
from .machine_workers import cli_command
from .work_placement import manager_for


def table(rows):
    cells = [("WORK", "STATE", "WHY", "LAST LINE")]
    for row in rows:
        selector = "/".join(row[k] for k in ("kind", "machine", "name"))
        cells.append(tuple(map(printable, (selector, row["state"], row["why"], row["last_line"]))))
    widths = [max(len(row[i]) for row in cells) for i in range(3)]
    return "\n".join("  ".join([*(v.ljust(w) for v, w in zip(row, widths)), row[3]]).rstrip() for row in cells)


def read(home, args, group):
    kind, name = group
    if kind == "worker":
        workers = cli_command(home, SimpleNamespace(name=name, machine_action="status"))
        return [
            dict(
                kind=kind,
                machine=name,
                name=w["name"],
                state=w["status"],
                last_line=w.get("last_line") or "",
                why=w.get("error") or ("The turn finished." if w["status"] == "completed" else ""),
            )
            for w in workers
        ]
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
    groups = {}
    for value in selectors:
        parts = value.split("/")
        if len(parts) != 3 or parts[0] not in ("job", "worker") or not all(parts):
            raise ValidationError("Choose work from machine status using worker/MACHINE/NAME or job/LEASE/NAME.")
        groups.setdefault(tuple(parts[:2]), set()).add(parts[2])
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

    if args.machine_action == "wait":
        return wait(args.work, lookup, compute_job.seconds_of(args.timeout) if args.timeout else None)
    errors = {}
    with manager_for(home, args) as manager:
        leases = compute_job.running_leases(manager, errors)
    groups = [("worker", name) for name in machines.load(home)] + [("job", name) for name, _ in leases]
    rows = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = [(group, pool.submit(lookup, group)) for group in groups]
        for group, future in pending:
            try:
                rows.extend(future.result())
            except Exception as exc:
                errors["/".join(group)] = str(exc)
    if args.as_json:
        return {"work": rows, "errors": errors}, int(bool(errors))
    return "\n".join([table(rows), *(printable(f"{key}: {why}") for key, why in errors.items())]), int(bool(errors))
