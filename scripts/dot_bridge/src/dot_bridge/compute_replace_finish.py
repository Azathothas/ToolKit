# SPDX-License-Identifier: 0BSD
"""The end of the machine that a finished replacement kept: `compute replace NAME --end-old` afterwards, and the words
before `compute down NAME-old`. Nothing here leases a machine."""

import json

from . import compute_replace_left as left, compute_session
from .compute_errors import printable
from .errors import BridgeError
from .fileio import read_shared

QUICK_S = 15


def last_look(manager, worker, *, limit=60):
    """What only this previous machine has: (lines for people, whether there is anything, unchanged workspace names)."""
    from . import compute_replace as replace, compute_replace_work as work

    member = manager.record(worker)["compute"]
    note = member["replacement_old"]
    new = note.get("new")
    seen = left.look(manager, worker, new if new and manager.record(new) else None, limit=limit)
    files = work.inventory(manager, note, worker)
    changed = sorted(name for name, digest in files.items() if note["files"].get(name) != digest)
    found = dict(
        paths=left.short(seen),
        count=len(seen["paths"]) + seen["more"],
        stopped=len(seen.get("stopped", [])),
        complete=seen["complete"],
    )
    name = compute_session.alias_of(member) or worker
    lines = replace.left_text(dict(left_behind=found, source_name=name, end_old=True))
    if changed:
        names = ", ".join(map(printable, changed[:8])) + (f" and {len(changed) - 8} more" if len(changed) > 8 else "")
        lines.append(f"Changed in /workspace since the replacement, and in this state only on {name}: {names}")
    only = bool(found["count"] or found["stopped"] or changed or not found["complete"])
    return lines, only, [n for n in files if n not in changed], found


def before_end(manager, lease, say, *, quick=False):
    """For each way that ends a lease. None unless it is a previous machine that answers, else last_look()."""
    try:
        worker = compute_session.resolve_handle(manager, lease)
        row = manager.record(worker) or {}
        if row.get("state") != "running" or not (row.get("compute") or {}).get("replacement_old"):
            return None
    except (BridgeError, AttributeError):
        return None  # The end itself says what is wrong with the lease.
    try:
        seen = last_look(manager, worker, limit=QUICK_S if quick else 60)
    except Exception:  # noqa: BLE001 - the words must never stop an end that the person confirmed
        say(f"What exists only on {lease} could not be read.")
        return None
    for text in seen[0]:
        say(text)
    return seen


def previous(manager, target, visible=None):
    """(the machine now, the kept previous one or None) if NAME is a machine that a replacement made, else None."""
    rows = manager.records()
    if visible is not None:
        rows = {handle: row for handle, row in rows.items() if handle in visible}
    name = target.removesuffix(compute_session.SUFFIX)
    named = {compute_session.alias_of(row.get("compute")): handle for handle, row in rows.items()}
    try:
        worker = name if name in rows else named.get(name) or compute_session.guest_aliases(rows).get(name)
    except BridgeError:
        return None  # The replacement itself names a record that cannot be read.
    member = (rows.get(worker) or {}).get("compute") or {}
    if member.get("replacement_old"):
        return member["replacement_old"].get("new"), worker
    kept = [h for h, r in rows.items() if ((r.get("compute") or {}).get("replacement_old") or {}).get("new") == worker]
    if worker and (kept or member.get("replacement_receipt")):
        return worker, next(iter(kept), None)
    return None


def ended_there(plan, target, new):
    """The journal of a replacement of this name that ended the source itself. Its last answer can have got lost."""
    try:
        data = json.loads(read_shared(plan.path))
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
        data = json.loads(read_shared(plan.path))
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
    machine = dict(candidates=[], source_retained=False, end_old=True, **fields)
    return {"schema": "compute-replace/1", "machines": [dict(machine, state=state)]}


def command(manager, plan, target, *, visible, preview_only, dry_run, say):
    """None if --end-old asks for a replacement. Else end the machine that the last one kept, and buy nothing."""
    from . import (
        compute_lifecycle,
        compute_replace as replace,
        compute_replace_end as end,
        compute_replace_work as work,
    )
    from . import compute_writers
    from .compute_admission import prefix

    if (found := previous(manager, target, visible)) is None:
        return None
    new, old = found
    if unfinished(plan, target, {new, old} - {None}):
        return None
    row = manager.record(new) if new else None
    name = compute_session.alias_of((row or {}).get("compute")) or new or target
    if old is None:
        text = (
            f"This buys 0 machines. No previous machine of {name} is left, so there is nothing to end. For another "
            f"replacement run dot_bridge compute measure {name}, then dot_bridge compute replace {name} without --end-old."
        )
        if item := ended_there(plan, target, new):
            again = dict(replace.machine(item, manager.records()), state="replaced", reason=None, detail=text)
            return {"schema": "compute-replace/1", "machines": [again]}, 0
        return report(
            "complete", name=name, source=new, source_name=name, stage="complete", detail=text, reason=None
        ), 0
    member = manager.record(old)["compute"]
    kept = compute_session.alias_of(member) or old
    fields = dict(name=name, source=old, source_name=kept, replacement=new)
    begun = manager.record(old).get("state") != "running"  # An earlier end was interrupted. Only its rest is due.
    if not begun and not replace.answers(manager, manager.record(old)):
        raise BridgeError(replace.silent(kept, member), code="replacement_unverified")
    buys = f"This buys 0 machines. It ends {kept}, the machine before the last replacement of {name}, and deletes its disk."
    if preview_only:
        lines, _, _, seen = last_look(manager, old) if not begun else ([], False, [], None)
        text = " ".join([buys, *lines, *([] if dry_run else [f"To end it, repeat with --yes. {name} stays."])])
        reason = None if dry_run else "confirmation_required"
        extra = {"left_behind": seen} if seen else {}
        return report("preview", **fields, **extra, stage="preview", detail=text, reason=reason), int(not dry_run)
    say(buys)
    note = member["replacement_old"]
    extra = {}
    if begun:
        done, code = compute_lifecycle.down(manager, old, say)
    else:
        with compute_writers.activity(manager, old, "inspection", exclusive=True):
            end.holdings(manager, manager.record(old), note["files"], kept=True)
            work.workspace_idle(manager, note, sessions=True)
            lines, _, _, seen = last_look(manager, old)
            for text in lines:
                say(text)
            if not seen["complete"]:
                raise BridgeError(
                    f"The last look at {kept} was not complete, so it was not ended. Try again, or end it all the same "
                    f"with dot_bridge compute down {kept} --yes.",
                    code="unsaved_unknown",
                )
            extra = {"left_behind": seen}
            done, code = compute_lifecycle.down(manager, old, say)
    if code:
        again = [*prefix(manager), "replace", target, "--end-old"]
        text = done.get("detail") or f"The end of {kept} is not confirmed yet. Repeat the command."
        return report(
            "pending", **fields, **extra, stage="retire", detail=text, reason=done["reason"], next_argv=again
        ), 1
    text = f"{kept} ended. {name} stays, and nothing was bought."
    return report("replaced", **fields, **extra, stage="complete", detail=text, reason=None), 0
