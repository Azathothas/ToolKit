# SPDX-License-Identifier: 0BSD
"""Explicit, journalled replacement of a named lease or a snapshot of the unfit leases."""

import time

from filelock import Timeout

from . import compute_configurations, compute_fitness, compute_job, compute_replace_candidates as candidates
from . import compute_replace_end as end, compute_replace_work as work, compute_session
from .compute_admission import was_admitted
from .compute_calls import scrub
from .compute_draft import local, other_build
from .compute_lifecycle import allocation_time
from .compute_replace_plan import Plan
from .errors import BridgeError, ValidationError
from .result_files import check_relative


OUTCOMES = {
    "no_free_configuration": "Fewer than four configurations are free. The source stays in place.",
    "no_capacity": "The service has no capacity for the batch. The source stays in place.",
    "no_better_machine": "No clean candidate measured clearly better. The source stays in place.",
}


def snapshot(manager, target, visible=None):
    rows = manager.records()
    named = compute_session.resolve_handle(manager, target) if target != "--unfit" else None
    if named and visible is not None and named not in visible:
        raise BridgeError("Unknown compute lease in this session.", code="unknown_id")
    sources = []
    for handle, row in rows.items():
        if visible is not None and handle not in visible or named and handle != named:
            continue
        member = row.get("compute") or {}
        if row.get("state") != "running" or not member or other_build(row) or member.get("fleet"):
            continue
        fault = compute_fitness.verdict(member, time.time())
        if not named and not fault:
            continue
        sources.append(
            dict(
                handle=handle,
                alias=compute_session.alias_of(member),
                generation=member.get("generation"),
                disk=compute_job.disk_mark(member)[1],
                causes=list((fault or {}).get("causes", {})),
                deadline=allocation_time(row) + member["ttl_seconds"],
            )
        )
    if named and not sources:
        raise BridgeError(
            "This lease is not a running compute lease available for replacement. Inspect it with dot_bridge compute list.",
            code="no_active_record",
        )
    return sources


def reserve(manager, item):
    row = manager.record(item["handle"])
    local(manager, item["handle"], row)
    member = end.identity(row, item["generation"], item["disk"])
    if not was_admitted(row) or member.get("fleet"):
        raise BridgeError(
            "The source was not admitted or belongs to an unfinished fleet. Inspect it with dot_bridge compute status.",
            code="conflict",
        )
    # Check jobs before setup receipts, so a running setup also gives its wait command.
    jobs, code = compute_job.ask(manager, item["handle"], "list")
    if code:
        raise BridgeError(
            "Could not confirm whether jobs are running. Inspect the source with dot_bridge compute job list.",
            code=jobs.get("reason") or "job_unverified",
        )
    if running := [j["name"] for j in jobs["jobs"] if j["state"] == "running"]:
        wait = ["job", "wait", item["handle"], running[0]]
        raise BridgeError(
            "Jobs still running: " + ", ".join(running) + ". Wait with dot_bridge compute " + " ".join(wait) + ".",
            code="job_runs",
            details={"wait": wait},
        )
    item["setup"] = end.setup_digest(member)
    if (room := compute_configurations.places(manager)) is not None and room["free"] < 4:
        item["outcome"] = "no_free_configuration"


def proceed(manager, plan, data, item):
    def save():
        plan.save(data)

    while (stage := item["stage"]) != "complete":
        if stage == "reserve":
            reserve(manager, item)
        elif stage == "admit":
            candidates.admit(manager, item, save)
        elif stage == "measure":
            candidates.measure(manager, item)
        elif stage == "spares":
            candidates.spares(manager, item, save)
        elif stage == "setup":
            work.setup(manager, item)
        elif stage == "copy":
            work.copy(manager, item, save)
        elif stage == "trial":
            started = time.monotonic()
            work.trial(manager, item)
            item["trial_seconds"] = round(time.monotonic() - started, 2)
        elif stage in ("inspect", "handover"):
            if stage == "inspect" and item.get("inputs"):
                work.copy(manager, item, save, remaining=True)
            with end.exclusion(manager, item):
                end.inspect(manager, item)
                if stage == "handover":
                    end.handover(manager, item)
        elif stage == "publish":
            compute_session.write_ssh_names(manager.home, manager.records)
        elif stage == "retire":
            end.retire(manager, item)
        else:
            raise ValidationError("Unrecognized replacement stage. Preserve the replacement receipt.")
        if item.get("outcome") and stage in ("reserve", "spares"):
            item["stage"] = "complete"
            save()
        else:
            plan.advance(data, item)


def machine(item):
    return dict(
        name=item["alias"] or item["handle"],
        source=item["handle"],
        stage=item["stage"],
        replacement=work.candidate(item) if item.get("winner") else None,
        candidates=[
            dict(name=name, **{k: v for k, v in item["candidates"].get(name, {}).items() if k in ("handle", "ended")})
            for name in item["names"]
        ],
        **{k: item[k] for k in ("copy_seconds", "trial_seconds", "measurements", "trial_receipt") if k in item},
    )


def command(manager, target, *, trial=None, expect=(), inputs=(), visible=None, scope=None):
    if not target:
        raise ValidationError("Choose a lease name or --unfit.")
    if inputs and (not trial or any("/" in name for name in inputs)):
        raise ValidationError("--input needs --trial and a top-level workspace name.")
    for path in [*([] if trial is None else [trial]), *expect, *inputs]:
        if "/".join(check_relative(path)) != path:
            raise ValidationError("Use a workspace-relative path.")
    plan = Plan(manager.path.parent)
    machines = []
    try:
        with plan.lock:

            def select():
                return [
                    dict(s, trial=trial, expect=list(expect), inputs=list(inputs))
                    for s in snapshot(manager, target, visible)
                ]

            def completed(previous):
                if target == "--unfit" or len(previous["sources"]) != 1:
                    return False
                item = previous["sources"][0]
                if item.get("outcome") or not item.get("winner"):
                    return False
                new = work.candidate(item)
                if visible is not None and new not in visible and item["handle"] not in visible:
                    return False
                row = manager.record(new) or {}
                return row.get("compute", {}).get("replacement_receipt") == item["id"] and (
                    target == item["handle"] or compute_session.resolve_handle(manager, target) == new
                )

            data = plan.open(target, select, scope=scope, completed=completed)
            for item in data["sources"]:
                if (
                    trial
                    and trial != item.get("trial")
                    or expect
                    and list(expect) != item.get("expect")
                    or inputs
                    and list(inputs) != item.get("inputs")
                ):
                    raise ValidationError("The saved trial differs. Resume the original replacement.")
                try:
                    proceed(manager, plan, data, item)
                except (BridgeError, OSError, ValueError) as exc:
                    why = getattr(exc, "code", "replacement_unverified")
                    wait = getattr(exc, "details", {}).get("wait")
                    machines.append(
                        dict(
                            machine(item),
                            state="pending",
                            reason=why,
                            detail=scrub(str(exc)),
                            next_argv=["dot_bridge", "compute", *(wait or ["replace", target])],
                        )
                    )
                    continue
                outcome = item.get("outcome")
                machines.append(
                    dict(
                        machine(item),
                        state="kept" if outcome else "replaced",
                        reason=outcome,
                        detail=OUTCOMES.get(outcome, "The replacement holds the name and the source lease ended."),
                    )
                )
            data["finished"] = all(s["stage"] == "complete" for s in data["sources"])
            plan.save(data)
    except Timeout as exc:
        raise BridgeError(
            "A replacement is running. Wait for it to finish and repeat the command.", code="replacement_busy"
        ) from exc
    code = int(any(m["state"] != "replaced" for m in machines))
    return dict(schema="compute-replace/1", machines=machines), code


def display(report):
    if not report["machines"]:
        return "No running lease in this selection is unfit."
    lines = []
    for m in report["machines"]:
        lines.append(f"{m['name']} ({m['source']}), {m['stage']}: {m['detail']}")
        for c in m["candidates"]:
            lines.append(f"  {c['name']}  {c.get('handle', 'not allocated')}" + ("  ended" if c.get("ended") else ""))
        if m.get("next_argv"):
            from .compute_copy import command_text

            lines.append(command_text(m["next_argv"]))
    return "\n".join(lines)
