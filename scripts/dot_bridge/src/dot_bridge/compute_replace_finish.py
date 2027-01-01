# SPDX-License-Identifier: 0BSD
"""The end of the machine that a finished replacement kept: `compute replace NAME --end-old` afterwards, and the words
before `compute down NAME-old`. Nothing here leases a machine."""

import re

from . import compute_replace_left as left, compute_session
from .compute_errors import printable
from .errors import BridgeError, ValidationError

QUICK_S = 15


def finished_jobs(manager, worker, name):
    """A line about output that only this machine has, or none. Nobody records whether it was read, so it stops nothing."""
    from .compute_fleet_end import holdings

    seen, _ = holdings(manager, manager.record(worker))
    # A replacement runs the setup again on the new machine, with an output of its own.
    jobs = [printable(job) for job, running in (seen or {}).get("jobs", []) if not running and job != "setup"]
    if not jobs:
        return []
    names = ", ".join(jobs[:5]) + (f" and {len(jobs) - 5} more" if len(jobs) > 5 else "")
    return [
        f"{len(jobs)} finished job{'' if len(jobs) == 1 else 's'} ({names}), output only on {name}. Read it with "
        f"dot_bridge compute job log {name} {jobs[0]}"
    ]


def ways(manager, worker, new, seen):
    """The copy commands and the end with everything on it, word for word."""
    from .compute_admission import prefix
    from .compute_copy import command_text

    note = manager.record(worker)["compute"]["replacement_old"]
    kept = compute_session.alias_of(manager.record(worker)["compute"]) or worker
    name = (
        compute_session.alias_of((manager.record(new) or {}).get("compute"))
        if new and seen["raw"].get("verified_winner") == new
        else None
    )
    lines = []
    if name and seen["raw"]["paths"]:
        try:
            path = left.pack(manager, {"id": note["id"], "handle": worker}, seen["raw"])
        except (BridgeError, OSError, ValueError):
            path = None
        lines.append(left.command(manager, kept, name, path, seen["raw"]["home"]))
    for entry in seen["raw"]["sources"] if name else ():
        # Beside the entry of the new machine, which can have changed too.
        ends = f"{kept}.dbr:/workspace/{entry}", f"{name}.dbr:/workspace/{entry}-from-{kept}"
        lines.append(command_text([*prefix(manager), "copy", *ends]))
    return lines, command_text([*prefix(manager), "down", kept, "--yes"])


def checked_changes(delta, worker):
    def path_list(key):
        values = delta.get(key)
        return isinstance(values, list) and all(
            isinstance(path, str) and all(part not in ("", ".", "..") for part in path.split("/")) for path in values
        )

    if not (
        isinstance(delta, dict)
        and delta.keys() == {"changed", "copied", "sources"}
        and all(path_list(key) for key in ("changed", "copied", "sources"))
    ):
        raise BridgeError(
            f"The previous workspace check was incomplete. Inspect it with dot_bridge compute status {worker}.",
            code="replacement_unverified",
        )
    from .compute_replace_work import require_encodable_names

    require_encodable_names(delta["changed"], worker, accessible=True)
    return delta["changed"], delta["copied"], delta["sources"]


def workspace_changes(manager, note, worker, verified, after_handover):
    from . import compute_replace_work as work

    if after_handover and verified and note.get("handover_manifest"):
        delta = work.remote(
            manager, note, worker, "retirement", note["handover_manifest"], note.get("notice_digest") or ""
        )
        if not isinstance(delta, dict) or delta.keys() != {"files"}:
            return checked_changes(delta, worker)
        files = work.checked_inventory(note, worker, delta["files"])
    else:
        files = work.inventory(manager, note, worker)
    changed = {name for name, digest in files.items() if not verified or note["files"].get(name) != digest}
    same = [name for name in files if name not in changed]
    sources = sorted(changed)
    missing = note["files"].keys() - files.keys() if after_handover else set()
    changed = sorted(changed | missing)
    return changed, same, sources


def last_look(manager, worker, *, limit=60, ending=True, locations=False, after_handover=False):
    """What only this previous machine has: (lines for people, whether there is anything, unchanged workspace names)."""
    from .compute_lifecycle import utc
    from . import compute_replace as replace

    member = manager.record(worker)["compute"]
    note = member["replacement_old"]
    new = note.get("new")
    verified = left.has_copy(manager, note, limit=limit)
    received = note.get("received_outside", ()) if after_handover else ()
    seen = left.look(manager, worker, new if verified else None, limit=limit, received=received)
    changed, same, sources = workspace_changes(manager, note, worker, verified, after_handover)
    all_changes = changed
    changed_more = 0
    if after_handover:
        changed = all_changes[:3]
        changed_more = len(all_changes) - len(changed)
    # A plain down still warns when the current winner no longer holds the old version.
    lost = left.missing(manager, note, same) if same and not after_handover else []
    found = dict(
        paths=left.short(seen, 3 - len(changed) if after_handover else left.SHOWN),
        count=len(seen["paths"]) + seen["more"],
        stopped=len(seen.get("stopped", [])),
        complete=seen["complete"],
        changed=[*changed, *lost],
        raw=dict(seen, sources=sources, verified_winner=new if verified else None),
    )
    if after_handover:
        found["changed_paths"] = all_changes
        found["changed_more"] = changed_more
    from . import compute_unsaved

    paths = [*seen["paths"], *("/workspace/" + entry for entry in found["changed"])]
    found.update(compute_unsaved.prior_copies(member, paths, locations=locations))
    name = compute_session.alias_of(member) or worker
    until = utc(member["grant"]) if member.get("grant") else None
    lines = replace.left_text(dict(left_behind=found, source_name=name, end_old=ending, source_grant=until))
    why = "Changed in /workspace since the replacement, and in this state"
    if not verified:
        why = "The new disk or its current grant could not be verified. The confirmed copy is"
    for entries, words in ((changed, why), (lost, "In /workspace, and no longer identical on the new machine,")):
        if entries:
            remaining = max(0, len(entries) - 8) + changed_more
            more = f" and {remaining} more" if remaining else ""
            location = "on" if found.get("verified_copies") else "only on"
            lines.append(f"{words} {location} {name}: {', '.join(map(printable, entries[:8]))}{more}")
    if changed_more:
        tops = sorted({entry.split("/", 1)[0] for entry in all_changes})
        lines.append("Affected entries in /workspace: " + ", ".join(map(printable, tops)))
    changed += lost
    lines += compute_unsaved.copy_history(found)
    lines += finished_jobs(manager, worker, name)
    only = bool(found["count"] or found["stopped"] or changed or not found["complete"])
    return lines, only, [n for n in same if n not in lost], found


def public(seen):
    return {key: value for key, value in seen.items() if key != "raw"}


def anything(seen):
    return any(seen.get(key) for key in ("count", "stopped", "changed"))


def before_end(manager, lease, say, *, quick=False, seen=None):
    """For each way that ends a lease. None unless it is a previous machine that answers, else last_look()."""
    try:
        worker = compute_session.resolve_handle(manager, lease)
        if seen is not None:
            seen["handle"] = worker
        row = manager.record(worker) or {}
        if row.get("state") != "running" or not (row.get("compute") or {}).get("replacement_old"):
            return None
    except (BridgeError, AttributeError):
        return None  # The end itself says what is wrong with the lease.
    try:
        seen = last_look(manager, worker, limit=QUICK_S if quick else 60, ending=quick)
    except Exception:  # noqa: BLE001 - the words must never stop an end that the person confirmed
        text = f"What exists only on {lease} could not be read."
        say(text)
        return [text], True, [], {"complete": False}
    for text in seen[0]:
        say(text)
    return seen


def previous(manager, target, visible=None):
    """(the machine now, the kept previous one or None) if NAME is a machine that a replacement made, else None."""
    rows = manager.records()
    if visible is not None:
        rows = {handle: row for handle, row in rows.items() if handle in visible}
    name = target.removesuffix(compute_session.SUFFIX)
    matches = [h for h, row in rows.items() if name in compute_session.lease_names(row)]
    if len(matches) > 1:
        raise BridgeError(
            "Two leases have this name. Repeat with the env- handle that dot_bridge compute list shows.",
            code="conflict",
        )
    worker = name if name in rows else next(iter(matches), None)
    member = (rows.get(worker) or {}).get("compute") or {}
    if member.get("replacement_old"):
        new = member["replacement_old"].get("new")
        if visible is not None and new not in visible:
            raise BridgeError("Replacement outside this session. Check dot_bridge compute list.", code="unknown_id")
        return new, worker
    kept = [h for h, r in rows.items() if ((r.get("compute") or {}).get("replacement_old") or {}).get("new") == worker]
    if worker and len(kept) > 1:
        raise BridgeError(
            "More than one previous lease belongs to this one. End one with dot_bridge compute down and its env- handle "
            "from dot_bridge compute list.",
            code="conflict",
        )
    receipt = member.get("replacement_receipt")
    if worker and (kept or receipt and receipt != member.get("clone_receipt")):
        return worker, next(iter(kept), None)
    return None


def ended_there(plan, target, new):
    """The journal of a replacement of this name that ended the source itself. Its last answer can have got lost."""
    try:
        data = plan.read()
        item = data["sources"][0]
        won = item["candidates"][item["winner"]]["handle"]
        if data.get("finished") and data["target"] == target and item.get("end_old") and won == new:
            return item
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        pass
    return None


def unfinished(plan, target, handles):
    """If the journal still works on this replacement. Then the ordinary command goes on with it."""
    try:
        data = plan.read()
        if data.get("finished"):
            return False
        used = {s.get("handle") for s in data["sources"]}
        used |= {slot.get("handle") for s in data["sources"] for slot in s["candidates"].values()}
        return data["target"] == target or bool(used & handles)
    except FileNotFoundError:
        return False
    except (ValueError, TypeError, KeyError, AttributeError):
        return True  # Plan.open refuses an unreadable journal with its own words.


def report(state, **fields):
    machine = dict(candidates=[], source_retained=state in ("kept", "preview"), end_old=True, **fields)
    return {"schema": "compute-replace/1", "machines": [dict(machine, state=state)]}


def command(manager, plan, target, *, visible, preview_only, dry_run, say, setup_requested=False):
    """None if --end-old asks for a replacement. Else end the machine that the last one kept, and buy nothing."""
    from . import (
        compute_lifecycle,
        compute_replace as replace,
        compute_replace_end as end,
        compute_replace_work as work,
    )
    from . import compute_writers
    from .compute_admission import prefix
    from .compute_copy import command_text

    if (found := previous(manager, target, visible)) is None:
        return None
    new, old = found
    if unfinished(plan, target, {new, old} - {None}):
        return None
    if old and setup_requested:
        raise ValidationError(
            "--end-old would retire a previously retained machine without running --setup. Nothing was ended. "
            "Review the retained machine with "
            + command_text([*prefix(manager), "replace", target, "--end-old", "--dry-run"])
        )
    row = manager.record(new) if new else None
    name = compute_session.alias_of((row or {}).get("compute")) or new or target
    if old is None:
        # After two swaps the first machine belongs to the second one. That one can have ended before it.
        rows = manager.records() if visible is None else {h: r for h, r in manager.records().items() if h in visible}
        kept = {compute_session.alias_of(r.get("compute")): (r.get("compute") or {}) for r in rows.values()}
        older = [
            command_text([*prefix(manager), "down", alias])
            for alias, member in kept.items()
            if alias and re.fullmatch(re.escape(name) + r"-old(-\d+)?", alias) and member.get("replacement_old")
        ]
        rest = "so there is nothing to end."
        if older:
            rest = f"but one from an earlier replacement still costs. End it with: {'; '.join(older)}."
        text = (
            f"This buys 0 machines. No previous machine of {name} is left, {rest} For another "
            f"replacement run dot_bridge compute measure {name}, then dot_bridge compute replace {name} without --end-old."
        )
        if item := ended_there(plan, target, new):
            again = dict(replace.machine(item, manager.records()), state="replaced", reason=None, detail=text)
            return {"schema": "compute-replace/1", "machines": [again]}, 0
        return report(
            "complete", name=name, source=new, source_name=name, stage="complete", detail=text, reason=None
        ), 0
    original = manager.record(old) or {}
    member = original.get("compute") or {}
    note = member.get("replacement_old") or {}
    dest = (row or {}).get("compute") or {}
    kept = compute_session.alias_of(member) or old
    if (
        not note.get("id")
        or not note.get("new_disk")
        or note.get("handle") != old
        or note.get("new") != new
        or old == new
        or member.get("generation") != old
        or dest.get("generation") != new
        or dest.get("replacement_receipt") != note["id"]
        or row.get("state") != "running"
        or original.get("state") not in ("running", "cleanup_pending")
        or any(m.get("restart") or m.get("replaced") for m in (member, dest))
    ):
        raise BridgeError(
            "The previous disk or its replacement cannot be verified. Nothing was ended. Check both leases with "
            "dot_bridge compute list. This names what only the previous one has, and ends it with --yes: "
            + command_text([*prefix(manager), "down", kept]),
            code="replacement_disk_changed",
        )
    fields = dict(name=name, source=old, source_name=kept, replacement=new)
    begun = original.get("state") != "running"  # An earlier end was interrupted. Only its rest is due.
    proof = dict(
        id=note["id"],
        handle=old,
        disk=note["disk"],
        target=name,
        retained=True,
        winner=new,
        candidates={new: {"handle": new, "disk": note.get("new_disk")}},
    )
    if begun and (member.get("saved_source") or {}).get("replacement") != proof:
        raise BridgeError(
            f"The shutdown already in progress has no matching replacement check. Check dot_bridge compute status {kept}.",
            code="replacement_unverified",
        )
    if not begun and not replace.answers(manager, manager.record(old)):
        raise BridgeError(replace.silent(kept, member), code="replacement_unverified")
    buys = f"This buys 0 machines. It ends {kept}, the machine before the last replacement of {name}, and deletes its disk."
    if preview_only:
        lines, only, _, seen = (
            last_look(manager, old, ending=False, locations=visible is None, after_handover=True)
            if not begun
            else ([], False, [], None)
        )
        after = f"To end it, repeat with --yes. {name} stays."
        if only:
            after = (
                "With --yes it ends nothing, but prints the available copy commands. "
                "A repeat of --end-old after a copy ends nothing either."
            )
        text = " ".join([buys, *lines, *([after] if only or not dry_run else [])])
        reason = None if dry_run else "confirmation_required"
        extra = {"left_behind": public(seen)} if seen else {}
        return report("preview", **fields, **extra, stage="preview", detail=text, reason=reason), int(not dry_run)
    say(buys)
    extra = {}
    if begun:
        done, code = compute_lifecycle.down(manager, old, say)
    else:
        with compute_writers.activity(manager, old, "inspection", exclusive=True):
            end.holdings(manager, manager.record(old), note["files"], kept=True)
            work.workspace_idle(manager, note, sessions=True)
            lines, only, _, seen = last_look(manager, old, ending=False, locations=visible is None, after_handover=True)
            extra = {"left_behind": public(seen)}
            if only:
                copies, down = ways(manager, old, new, seen)
                first = f"This buys 0 machines, and nothing was ended. {kept} has what no other machine has:"
                if seen.get("verified_copies"):
                    first = f"This buys 0 machines, and nothing was ended. Review the work on {kept} and its earlier copies."
                if copies:
                    lines += [f"To bring it to {name} (choose an unused destination):", *copies]
                # The copies lie under other names, so this option would refuse again.
                if not seen["complete"] or seen["raw"]["more"] or (seen["raw"]["sources"] and not copies):
                    down = None
                    lines.append(f"Both machines still cost. Inspect {kept} with dot_bridge compute ssh {kept}.")
                else:
                    lines += [
                        f"{name} and {kept} both live and cost. "
                        f"{'Copy what you need, then end' if copies else 'Save what you need, then end'} {kept} with:",
                        down,
                    ]
                why = "unsaved_unknown" if not seen["complete"] and not anything(seen) else "unsaved_work"
                text = "\n  ".join([first, *lines])
                more = dict(copy_commands=copies, end_command=down)
                return report("kept", **fields, stage="complete", detail=text, reason=why, **extra, **more), 1
            for text in lines:
                say(text)
            # The timer can finish the retirement after this process exits.
            done, code = compute_lifecycle.down(manager, old, say, saved_source={"replacement": proof})
    if code:
        again = [*prefix(manager), "replace", target, "--end-old"]
        text = done.get("detail") or f"The end of {kept} is not confirmed yet. Repeat the command."
        if done["reason"] in ("saved_source_changed", "saved_source_unverified"):
            text += f" Both {kept} and {name} still cost."
            if done.get("changed_paths"):
                extra["changed_paths"] = done["changed_paths"]
            return report(
                "kept", **fields, **extra, stage="complete", detail=text, reason=done["reason"], next_argv=again
            ), 1
        return report(
            "pending", **fields, **extra, stage="retire", detail=text, reason=done["reason"], next_argv=again
        ), 1
    text = f"{kept} ended. {name} stays, and nothing was bought."
    return report("replaced", **fields, **extra, stage="complete", detail=text, reason=None), 0
