# SPDX-License-Identifier: 0BSD
"""Read work through its owning machine. Selectors in the table also work with wait."""

import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from . import compute_job, machine_rules, machines
from .compute_errors import printable, said
from .errors import BridgeError, ValidationError
from .machine_workers import cli_command, cli_wait
from .work_placement import manager_for


table = machine_rules.table
DAY_S = 86400  # A wait without --timeout ends by itself. Whoever still needs it calls it again.


def shown(machine, w):
    """One worker as a row of the table."""
    return dict(
        kind="worker",
        machine=machine,
        name=w["name"],
        state=w["status"],
        last_line=w.get("last_line") or "",
        ok=w["status"] == "completed",
        why=" ".join(
            filter(
                None,
                [
                    w.get("error") or ("The turn finished." if w["status"] == "completed" else ""),
                    machine_rules.lead_limit(w["lead_deadline"]) if w.get("lead_deadline") else None,
                    w.get("warning_not_sent"),
                    w.get("warning_also_ran"),
                ],
            )
        ),
        **{
            key: w[key]
            for key in (
                "error_code",
                "limit_code",
                "waiting_for_credits",
                "retry_at",
                "retry_in_s",
                "reset_at",
                "reset_in_s",
                "suggested_action",
                "waiting_since",
                "phase",
                "lead_deadline",
            )
            if key in w
        },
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
            ok=j["state"] == "ended" and j.get("exit_code") == 0,
            last_line=j.get("last_line") or "",
            why="Stopped on request."
            if j["state"] == "stopped"
            else compute_job.verdict(j, manager=manager, lease=name),
        )
        for j in result["jobs"]
    ]


class Away:
    """The machines that a wait cannot see now. A line on standard error says when one goes away and comes back."""

    def __init__(self, say=lambda text: print(text, file=sys.stderr, flush=True)):
        self.say, self.begun, self.lock = say, time.time(), threading.Lock()
        self.rows, self.waits = {}, set()

    def expect(self, group):
        with self.lock:
            self.waits.add(group)

    def note(self, group, detail):
        """After each look: `detail` says why the machine did not answer, or it is None."""
        with self.lock:
            self.waits.discard(group)
            old = self.rows.pop(group, None)
            if detail:
                self.rows[group] = (old or (time.time(),))[0], detail
        if detail and not old:
            self.say(printable(machine_rules.away_since(group[1], *self.rows[group])))
        elif old and not detail:
            self.say(f"{group[1]} answers again.")

    def told(self):
        """For the result. A machine that has not answered the first look yet is not known to be well."""
        with self.lock:
            rows = {**{group: (self.begun, "It has not answered yet.") for group in self.waits}, **self.rows}
        return {
            "/".join(group): dict(since=since, detail=machine_rules.away_since(group[1], since, detail))
            for group, (since, detail) in sorted(rows.items())
        }


def wait(selectors, read_group, timeout=None):
    """(result, exit code) at the first end of one of these. Ends by itself after DAY_S without an end."""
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
            results.put((dict(machine=group[1], detail=said(exc)), 1))

    try:
        for group, names in groups.items():
            threading.Thread(target=monitor, args=(group, names), daemon=True).start()
        deadline = time.monotonic() + (DAY_S if timeout is None else timeout)
        errors = []
        while len(errors) < len(groups):
            result, code = results.get(timeout=max(0, deadline - time.monotonic()))
            if not code:
                code = machine_rules.judged([result])
                return dict(result, verdict=machine_rules.VERDICTS[code]), code
            errors.append(result)
        return {"errors": errors}, 1
    except queue.Empty:
        return dict(no_end(timeout), errors=errors), compute_job.STILL_RUNS
    finally:
        stop.set()


def no_end(timeout):
    waited = "24 hours" if timeout is None else f"{timeout:g} seconds"
    detail = f"No end within {waited}. Call the same wait again."
    return dict(verdict=machine_rules.VERDICTS[compute_job.STILL_RUNS], reason="wait_timeout", detail=detail)


def command(home, args):
    away = Away()

    def lookup(group):
        errors = {}
        away.expect(group)
        rows = read(home, args, group, errors)
        away.note(group, errors.get("/".join(group)))
        return rows

    timeout = compute_job.seconds_of(args.timeout) if args.machine_action == "wait" and args.timeout else None
    if args.machine_action == "wait" and args.work:
        result, code = wait(args.work, lookup, timeout)
        return (dict(result, away=missing) if (missing := away.told()) and code else result), code
    if args.machine_action == "wait":
        found, working = cli_wait(home, DAY_S if timeout is None else timeout, away)
        rows, missing = [shown(view["machine"], view) for view in found], away.told()
        if rows:
            code = machine_rules.judged(rows)
            out = dict(ended=rows, verdict=machine_rules.VERDICTS[code])
        elif working:
            out, code = dict(no_end(timeout), ended=[]), compute_job.STILL_RUNS
        else:
            out, code = dict(ended=[], detail="No worker runs, and each end was told."), 0
        if rows and not args.as_json:
            return table(rows), code
        return dict(out, away=missing) if missing else out, code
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
                errors["/".join(group)] = said(exc)
    if args.as_json:
        return {"work": rows, "errors": errors}, int(bool(errors))
    return "\n".join([table(rows), *(printable(f"{key}: {why}") for key, why in errors.items())]), int(bool(errors))
