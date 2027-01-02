# SPDX-License-Identifier: 0BSD
"""Explicit, journalled replacement of a named lease or a snapshot of the unfit leases."""

import hashlib
import time
from contextlib import nullcontext

from filelock import Timeout

from . import compute_configurations, compute_fitness, compute_job, compute_replace_candidates as candidates
from . import compute_replace_end as end, compute_replace_work as work, compute_session
from . import compute_replace_lost
from .compute_admission import prefix, was_admitted
from .compute_calls import scrub
from .compute_draft import DESTINATION_SCHEMAS, local, other_build
from .compute_lifecycle import renewal_target
from . import compute_replace_gate, compute_replace_tailnet as tailnet, compute_replace_old
from .compute_replace_plan import Plan, canonical_target, unknown_receipt
from .errors import BridgeError, ValidationError
from .result_files import check_relative


OUTCOMES = {
    "no_longer_unfit": "The latest measurements no longer show an unfit source. The source stays in place.",
    "no_free_configuration": "Fewer than four configurations are free. The source stays in place.",
    "candidate_unconfirmed": "A candidate start or release could not be confirmed. The source kept its name. Inspect the reported leases with dot_bridge compute list.",
    "source_gone": "The recorded source lease is gone. Inspect the current leases with dot_bridge compute list.",
    "no_capacity": "The service has no capacity for the batch. The source stays in place.",
    "replacement_access_in_use": "Existing access needs attention before replacement. The source kept its names and no candidate was leased.",
    "no_better_machine": "No clean candidate measured clearly better. The source stays in place. Measure it again before requesting a fresh batch.",
}


def unfinished_winner(member, worker):
    if member.get("schema") in DESTINATION_SCHEMAS:
        return (
            f"The name moved to {worker}, but its handover is unfinished. "
            "Resume the replacement on the PC that started it."
        )
    return None


def snapshot(manager, target, visible=None):
    rows = manager.records()
    if visible is not None:
        rows = {h: r for h, r in rows.items() if h in visible}
    named = None
    if target != "--unfit":
        if visible is None:
            named = compute_session.resolve_handle(manager, target, records=rows)
        else:
            name = target.removesuffix(compute_session.SUFFIX)
            named = (
                name
                if name in rows or name in visible and name.startswith("env-")
                else compute_session.guest_aliases(rows).get(name)
            )
            if not named:
                raise BridgeError("Unknown compute lease in this session.", code="unknown_id")
    if (
        named
        and named == target
        and named not in rows
        and (visible is None or named in visible)
        and (source := compute_replace_lost.template(manager, named)) is not None
    ):
        return [dict(handle=named, alias=source.get("alias"), released_machine=source, deadline=time.time() + 7200)]
    sources = []
    for handle, row in rows.items():
        if named and handle != named:
            continue
        member = row.get("compute") or {}
        if row.get("state") != "running" or not member or other_build(row) or member.get("fleet"):
            continue
        if detail := unfinished_winner(member, handle):
            if named:
                raise BridgeError(detail, code="replacement_pending")
            continue
        if (
            named
            and target != handle
            and (receipt := member.get("replacement_receipt"))
            and receipt != member.get("clone_receipt")
        ):
            if Plan.by_id(manager.path.parent, receipt) is None:
                raise BridgeError(
                    f"{handle} already received this name in a replacement. This PC lacks its receipt. "
                    f"Use dot_bridge compute replace {handle} only to request a fresh batch.",
                    code="replacement_pending",
                )
        if member.get("replacement_old") or member.get("replacement_retire"):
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
                since=(fault or {}).get("since"),
                deadline=renewal_target(row),
            )
        )
    if named and not sources:
        raise BridgeError(
            "This lease is not a running compute lease available for replacement. Inspect it with dot_bridge compute list.",
            code="no_active_record",
        )
    return sources


def silent(name, member, *, pending=False):
    """A machine that does not answer. It can come back by itself, so nothing here calls it lost or ends it."""
    utc = end.compute_lifecycle.utc
    until = f" until its lease ends at {utc(member['grant'])}" if member.get("grant") else " until its lease ends"
    copied = (member.get("checkpoint") or {}).get("verified_at")
    last = f"The last copy of its outputs is from {utc(copied)}." if copied else "Its outputs were never copied."
    if pending:
        return (
            f"{name} does not answer. Its files stay on it{until}. {last} "
            "Recorded candidates may still be billing. Check dot_bridge compute list before resuming."
        )
    # A report cuts a message after 500 characters.
    return (
        f"{name} does not answer, so nothing can be moved. Nothing was leased and nothing was ended. Its files stay on "
        f"it{until}. It can come back by itself, after 18 to 72 minutes in the cases seen: try again later. If it does "
        f"not, work that was neither pushed nor saved is lost. {last} dot_bridge compute up starts another one."
    )


def answers(manager, row):
    from .compute_admission import FAILURES, unavailable

    try:
        work.compute_fleet_look.on_machine(manager, row, ["true"], 20)
    except FAILURES as exc:
        return not unavailable(exc)
    return True


def reserve(manager, item):
    row = manager.record(item["handle"])
    if row is None:
        item["outcome"] = "source_gone"
        return
    local(manager, item["handle"], row)
    member = end.identity(row, item["generation"], item["disk"])
    if compute_session.alias_of(member) != item.get("alias"):
        raise BridgeError(
            "The source name changed after selection. See both names in dot_bridge compute list.", code="conflict"
        )
    if not was_admitted(row) or member.get("fleet"):
        raise BridgeError(
            "The source was not admitted or belongs to an unfinished fleet. Inspect it with dot_bridge compute status.",
            code="conflict",
        )
    clone = item.get("operation") == "clone"
    with end.compute_writers.activity(
        manager, item["handle"], "clone preview" if clone else "inspection", exclusive=not clone
    ):
        if not answers(manager, row):
            raise BridgeError(silent(item.get("alias") or item["handle"], member), code="replacement_unverified")
        if clone:
            item["job_generation"] = member.get("job_generation", 0)
        end.holdings(manager, row, None)
        if item.get("end_old"):
            end.check_stopped(manager, item["handle"])
        # What would stop the copy or the handover is told before anything is paid.
        if not clone:
            work.workspace_idle(manager, item)
            work.require_movable(manager, item)
            work.inventory(manager, item, item["handle"])
        item["setup"] = end.setup_digest(member)
        item["group"] = end.group_intent(member.get("group"))
    if (room := compute_configurations.places(manager)) is not None and room["free"] < 4:
        item["outcome"] = "no_free_configuration"
    elif member.get("guest_node"):
        item["tailnet"] = tailnet.preflight(manager, member, item["id"])

    if not item.get("outcome"):

        def claim(current):
            if detail := unfinished_winner(current, item["handle"]):
                raise BridgeError(detail, code="replacement_pending")
            if (
                current.get("generation") != item["handle"]
                or compute_job.disk_mark(current)[1] != item["disk"]
                or compute_session.alias_of(current) != item.get("alias")
                or current.get("replacement_retire")
                or current.get("replacement_old")
            ):
                raise BridgeError("The source disk changed. Inspect compute list.", code="replacement_disk_changed")
            if current.get("replacement_source_claim") not in (None, item["id"]):
                raise BridgeError(unknown_receipt(item["handle"]), code="replacement_pending")
            current["replacement_source_claim"] = item["id"]

        work.compute_fleet_look.change(manager, item["handle"], claim)
        item["source_claimed"] = True


def release_source_claim(manager, item):
    def release(member):
        if member.get("replacement_source_claim") == item["id"]:
            member.pop("replacement_source_claim")

    row = manager.record(item["handle"])
    if row and row.get("state") == "running" and row["compute"].get("replacement_source_claim") == item["id"]:
        work.compute_fleet_look.change(manager, item["handle"], release)


STEPS = {
    "reserve": "looking at its jobs, open files and what cannot be copied",
    "admit": "starting four candidates side by side, paid from now on. This usually takes 5 to 12 minutes",
    "measure": "measuring it and the candidates at the same time",
    "spares": "ending the candidates that are not used",
    "setup": "running its setup script on the replacement",
    "copy": "copying /workspace",
    "trial": "trying the replacement",
    "inspect": "finishing the copy and preparing the name",
    "handover": "comparing every file before moving the name",
    "park": "moving the tailnet name",
    "doors": "telling the group the new address",
    "retire": "ending the previous machine",
}


def has_files(manager, item):
    """Check that the source still has both the recorded copy and all work now present on the winner."""
    from .compute_admission import FAILURES

    try:
        row = manager.record(item["handle"])
        if not answers(manager, row):
            return False
        expected = {**item.get("trial_inputs", {}), **item.get("files", {}), **item.get("copied", {})}
        source = work.inventory(manager, item, item["handle"])
        if not all(source.get(name) == value for name, value in expected.items()):
            return False
        # A trial can create files on the winner alone. Count those too before discarding its disk.
        winner = work.inventory(manager, dict(item, trial_additions=[]), work.candidate(item))
        return all(source.get(name) == value for name, value in winner.items())
    except (*FAILURES, ValueError, KeyError, TypeError):
        return False


def only_copy(manager, worker):
    """Words against the end of a new machine that can have the only copy of a workspace, or None."""
    try:
        worker = compute_session.resolve_handle(manager, worker)
        member = manager.record(worker)["compute"]
    except (BridgeError, KeyError, TypeError, AttributeError):
        return None
    try:
        from .compute_replace_plan import open_words

        if detail := unfinished_winner(member, worker):
            return detail
        if claim := member.get("replacement_source_claim"):
            found = Plan.by_id(manager.path.parent, claim)
            if not found or found[1].get("handle") != worker:
                return unknown_receipt(worker)
            if found[1].get("operation") == "clone" and not found[0].get("finished"):
                return open_words(found[0])
        if not member.get("replacement_id") or member.get("fleet") != member["replacement_id"]:
            for plan in Plan.journals(manager.path.parent):
                data = plan.read()
                for item in data["sources"]:
                    if worker == item["handle"] and item["stage"] != "complete" and not stage_after_handover(item):
                        name = item.get("alias") or worker
                        return f"{name} still holds the source workspace. Its replacement is open and running leases still cost. Resume with dot_bridge compute replace {name} --yes."
            return None
        found = Plan.by_id(manager.path.parent, member["replacement_id"])
        if not found:
            return unknown_receipt(worker)
        data, item = found
        if item.get("operation") == "clone" and not data.get("finished"):
            return open_words(data)
        won = item["candidates"].get(item.get("winner")) or {}
        if data.get("finished") or won.get("handle") != worker:
            return None
        if not any(
            item.get(k) for k in ("copied", "files", "trial_inputs", "transferring", "trial_outputs", "trial_receipt")
        ):
            # Even before the first copy receipt, the candidate can hold independent work.
            if not work.inventory(manager, dict(item, trial_additions=[]), worker):
                return None
        lost = work.source_lost(manager, item)
        if not lost and has_files(manager, item):
            return None
    except (BridgeError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return unknown_receipt(worker)
    name, new = item.get("alias") or item["handle"], item["winner"]
    if not lost:
        return (
            f"Nothing was ended. The workspace on {name} could not be verified against {new}, which may hold the only copy. "
            f"Both leases still cost. Resume with dot_bridge compute replace {name} --yes. "
            f"To discard the files on {new} explicitly: dot_bridge compute down {new} --yes --skip-copy"
        )
    return (
        f"Nothing was ended. {name} is gone, and {new} can have the only copy of its workspace. Look at it first: "
        f"dot_bridge compute ssh {new}. That makes it an ordinary lease, and then dot_bridge compute "
        f"down {new} ends it."
    )


def give_up(manager, plan, *, beside=None):
    """Close what cannot go on because its new machine has ended. Its other machines end, and the source stays as it is.

    Under the lock of the journal, so no replacement runs. After the handover of the name nothing is given up. `beside`:
    a command for this name asks. Its own journal is left to it: it tells first and buys no other batch unasked."""
    try:
        data = plan.read()
        open_items = (
            []
            if data.get("finished")
            or any("released_machine" in s for s in data["sources"])
            or data["target"] == beside
            or any(s.get("operation") == "clone" for s in data["sources"])
            else [s for s in data["sources"] if s["stage"] != "complete"]
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []  # Plan.open tells about an unreadable journal.
    given = []
    for item in open_items:
        source = manager.record(item["handle"]) or {}
        slots = item["candidates"]
        if stage_after_handover(item) or source.get("compute", {}).get("replacement_retire") == item["id"]:
            continue
        winner = slots.get(item.get("winner")) or {}
        if winner.get("handle") and manager.record(winner["handle"]) and work.source_lost(manager, item):
            leave_the_new_one(manager, item)  # The paid machine goes to its user, with what was copied.
            plan.save(data)
            given.append(item.get("alias") or item["handle"])
            continue
        needed = [slots[item["winner"]]] if item.get("winner") in slots else list(slots.values())
        gone = [s for s in needed if s.get("handle") and not s.get("ended") and manager.record(s["handle"]) is None]
        unspent = item["stage"] == "reserve" and not any(s.get("handle") for s in slots.values())  # It was killed then.
        if not gone and not unspent:
            continue
        for slot in gone:
            candidates.mark_gone(manager, item, slot)
        item.pop("winner", None)  # Now every machine that is left is a spare one.
        name = item.get("alias") or item["handle"]
        item.update(
            outcome="candidate_unconfirmed", detail=f"The replacement of {name} was given up. {name} stays as it is."
        )
        item["stage"] = "spares"
        plan.save(data)  # A repeat ends the others if this breaks off.
        candidates.spares(manager, item, lambda: plan.save(data))
        release_source_claim(manager, item)
        item["stage"] = "complete"
        given.append(name)
    if given:
        data["finished"] = all(s["stage"] == "complete" for s in data["sources"])
        plan.save(data)
    return given


def after_end(manager, handle, say):
    """`compute down` of the new machine gives its replacement up. Never fails the end of that machine."""
    try:
        for plan in Plan.journals(manager.path.parent):
            try:
                with plan.lock:
                    data = plan.read()
                    if not any(
                        handle in (s["handle"], *(slot.get("handle") for slot in s["candidates"].values()))
                        for s in data["sources"]
                    ):
                        continue
                    for name in give_up(manager, plan):
                        say(
                            f"The replacement of {name} was given up, and its other machines ended. {name} stays as it is."
                        )
            except Timeout:
                continue
    except (BridgeError, OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        say(
            f"The replacement that {handle} belonged to is not closed yet: {scrub(str(exc))} Repeat it or end its other machines."
        )


AGAIN = 2  # How often one command begins the copy anew by itself.


def proceed(manager, plan, data, item, say=lambda text: None):
    """Until the handover the user goes on working on the source. A change begins the copy anew, on the same machine."""
    if item.get("displaced_path") and item["stage"] != "complete":
        leave_the_new_one(manager, item)
        plan.save(data)
        return
    for again in range(AGAIN + 1):
        try:
            return advance(manager, plan, data, item, say)
        except BridgeError as exc:
            before = item["stage"] in ("copy", "inspect", "handover")
            if before and (path := (getattr(exc, "details", None) or {}).get("displaced_path")):
                item["displaced_path"] = path
                plan.save(data)
                leave_the_new_one(manager, item)
                plan.save(data)
                return
            if (
                not before
                or exc.code != "saved_source_changed"
                or (getattr(exc, "details", None) or {}).get("copy_again") is not True
            ):
                raise
            item["stage"] = "copy"
            plan.save(data)
            if again == AGAIN:
                raise BridgeError(
                    f"Files keep changing, so nothing was handed over. Stop what writes there. {exc}", code=exc.code
                ) from exc
            say(f"{item.get('alias') or item['handle']}: files changed on it, so the copy begins anew")


def advance(manager, plan, data, item, say):
    def save():
        plan.save(data)

    while (stage := item["stage"]) != "complete":
        needed = {
            "setup": "requested_setup" not in item and item.get("setup"),
            "park": item.get("tailnet"),
            "doors": item.get("group"),
        }
        if stage in STEPS and needed.get(stage, True):
            say(f"{item.get('alias') or item['handle']}: {STEPS[stage]}")
        if stage == "reserve":
            try:
                reserve(manager, item)
            except BridgeError as exc:
                if exc.code != "replacement_access_in_use":
                    raise
                item.update(outcome=exc.code, detail=str(exc))
        elif stage == "admit":
            candidates.admit(manager, item, save, say)
        elif stage == "measure":
            candidates.measure(manager, item)
        elif stage == "spares":
            candidates.spares(manager, item, save)
        elif stage == "setup":
            if "requested_setup" not in item:
                work.setup(manager, item)  # Finish an existing plan that included replaying its original setup.
            elif item.get("setup") and not item.get("requested_setup"):
                say(f"The source used setup {item['setup']}. To run it on a replacement, supply --setup FILE.")
        elif stage == "copy":
            # A repeat can come an hour later. A job or an editor that began since then would only be found after it.
            with end.exclusion(manager, item):
                end.holdings(manager, manager.record(item["handle"]), None)
                work.workspace_idle(manager, item)
            work.copy(manager, item, save)
            if item.get("requested_setup"):
                say(f"{item.get('alias') or item['handle']}: {STEPS['setup']}")
                try:
                    work.requested_setup(manager, item, plan.setup_script, item["requested_setup"]["timeout"])
                finally:
                    save()
        elif stage == "trial":
            started = time.monotonic()
            work.trial(manager, item)
            item["trial_seconds"] = round(time.monotonic() - started, 2)
        elif (
            stage == "handover"
            and (manager.record(work.candidate(item)) or {}).get("compute", {}).get("replacement_receipt") == item["id"]
        ):
            # A lost registry acknowledgement must not rehash the now independent disks.
            old = manager.record(item["handle"])
            if not (
                old is None
                and end.released(manager, item)
                or old
                and old.get("compute", {}).get("replacement_retire") == item["id"]
            ):
                raise BridgeError(
                    "The handover records disagree. See both handles in dot_bridge compute list.", code="conflict"
                )
        elif stage in ("inspect", "handover"):
            if stage == "inspect" and item.get("inputs") and not item.get("requested_setup"):
                work.copy(manager, item, save, remaining=True)
            with end.exclusion(manager, item):
                if stage == "inspect":
                    tailnet.prepare(manager, item)
                if stage == "handover":
                    if not item.get("end_old"):
                        compute_replace_old.refresh_grant(manager, item)
                    notice = not item.get("end_old") and item.get("renew_until_verified") is True
                    if notice and item.get("notice_started"):
                        item["notice_digest"] = work.remote(
                            manager, item, item["handle"], "notice", work.candidate(item)
                        )
                    end.inspect(manager, item)
                    if notice and not item.get("notice_started"):
                        # A lost guest reply must be recognizable before the next inventory.
                        item["notice_started"] = True
                        save()
                        item["notice_digest"] = work.remote(
                            manager, item, item["handle"], "notice", work.candidate(item)
                        )
                    # Recovery after the registry commit skips inspection. Persist the last comparison first.
                    save()
                    for text in left_text(dict(item, source_name=item.get("alias") or item["handle"])):
                        say(text)
                    end.handover(manager, item)
        elif stage == "publish":
            compute_session.write_ssh_names(manager.home, manager.records)
            if not item.get("end_old") and manager.record(item["handle"]) is not None:
                compute_replace_old.protect(manager, item["handle"], time.time())
                compute_replace_old.publish_notice(manager, item)
        elif stage in ("park", "claim"):
            if stage == "park" and item.get("tailnet") and "park_started_at" not in item:
                item["park_started_at"] = time.time()
                save()
            tailnet.move(manager, item, park=stage == "park")
            if stage == "claim" and item.get("park_started_at"):
                item["tailnet_handover_seconds"] = round(max(0, time.time() - item["park_started_at"]), 2)
        elif stage == "doors":
            end.confirm_group(manager, item, publish=True)
        elif stage == "withdraw":
            if item.get("group"):
                end.withdraw(manager, item)
        elif stage == "retain":
            from .compute_replace_old import finish

            finish(manager, item)
        elif stage == "retire":
            if not item.get("end_old"):
                raise BridgeError(
                    "This older retirement has no --end-old decision. See both handles in dot_bridge compute list.",
                    code="conflict",
                )
            shown = dict(
                left_behind=item.get("left_behind"), source_name=item.get("alias") or item["handle"], end_old=True
            )
            for text in left_text(shown):
                say(text)
            end.retire(manager, item)
        else:
            raise ValidationError("Unrecognized replacement stage. Preserve the replacement receipt.")
        if item.get("outcome") and stage in ("reserve", "spares"):
            if item.get("source_claimed"):
                release_source_claim(manager, item)
            item["stage"] = "complete"
            save()
        else:
            if stage in ("retain", "retire"):
                fresh = (manager.record(work.candidate(item)) or {}).get("compute", {}) if item.get("winner") else {}
                item["winner_probe_at"] = (fresh.get("speed") or {}).get("at")
            plan.advance(data, item)


def copy_left(manager, item, source, candidates):
    from . import compute_replace_left as left

    found = item.get("left_behind")
    if not manager or not found or not found["count"] or item.get("end_old") or not source.get("replacement_old"):
        return {}
    old, new = compute_session.alias_of(source), item.get("alias") or work.candidate(item)
    field = "copy_left" if found["archive"] else "save_left"
    return {field: left.command(manager, old, new, found["archive"], found["home"])}


def without_the_new_one(manager, item):
    """The new machine ended before the previous one was let go. That one is an ordinary lease again."""
    from .compute_draft import SCHEMA
    from .compute_fleet_look import change

    names = {compute_session.alias_of(row.get("compute")) for row in manager.records().values()}

    def free(member):
        if item["id"] not in (member.get("replacement_retire"), (member.get("replacement_old") or {}).get("id")):
            raise BridgeError("The source has another handover record. Inspect it with compute list.", code="conflict")
        for key in ("replacement_access", "replacement_retire", "replacement_door", "saved_source"):
            member.pop(key, None)
        member["schema"] = SCHEMA
        if item.get("end_old") and item.get("alias") and item["alias"] not in names:
            member["alias"] = item["alias"]

    name = compute_session.alias_of(change(manager, item["handle"], free)["compute"]) or item["handle"]
    compute_session.write_ssh_names(manager.home, manager.records)
    detail = (
        f"The new machine ended before the handover was complete. The previous one is an ordinary lease again, as {name}, "
        f"with all its files. It is in no group now. dot_bridge compute down {name} ends it."
    )
    item.update(outcome="conflict", detail=detail, stage="complete")


def leave_the_new_one(manager, item):
    """Release a reserved winner for recovery when either disk can hold the only copy."""
    from .compute_fleet_look import change
    from .compute_fleet_mark import claim, spare

    def edit(member):
        if member.get("replacement_id") != item["id"] or spare(member) not in (None, item["id"]):
            raise BridgeError("The candidate reservation changed. Inspect compute list.", code="conflict")
        if spare(member):
            claim(member, "workspace recovery" if item.get("displaced_path") else "its source is gone", item["winner"])

    name = item["winner"]
    change(manager, work.candidate(item), edit)
    release_source_claim(manager, item)
    item["candidates"][name]["kept"] = True
    if path := item.get("displaced_path"):
        worker = work.candidate(item)
        detail = (
            f"The source kept its name. A competing save remains at {path} on {worker}. "
            f"Both leases still cost. Recover your work with dot_bridge compute ssh {worker}."
        )
        item.update(outcome="replacement_unverified", detail=detail, stage="complete")
        return
    text = (
        f"The machine to replace ended or lost its disk before its name moved. {name} is kept as an ordinary lease and "
        f"still costs. It has what was copied until then: dot_bridge compute ssh {name}. End it "
        f"with dot_bridge compute down {name}."
    )
    item.update(outcome="source_gone", detail=text, stage="complete")


def machine(item, rows, manager=None):
    source = rows.get(item["handle"], {}).get("compute", {})
    candidates = []
    claims = {
        compute_session.alias_of(member): handle
        for handle, row in rows.items()
        if (member := row.get("compute") or {}).get("replacement_id") == item["id"]
    }
    for reserved in item["names"]:
        slot = item["candidates"].get(reserved, {})
        handle = slot.get("handle") or claims.get(reserved)
        member = rows.get(handle, {}).get("compute", {})
        record = {"name": compute_session.alias_of(member) or reserved, "reserved_name": reserved}
        if handle:
            record["handle"] = handle
        record.update({k: slot[k] for k in ("ended", "kept", "unconfirmed") if k in slot})
        candidates.append(record)
    return dict(
        name=item["alias"] or item["handle"],
        source=item["handle"],
        source_name=compute_session.alias_of(source) or item["handle"],
        source_retained=bool(source.get("replacement_old")),
        **compute_replace_old.status(source),
        end_old=bool(item.get("end_old")),
        **copy_left(manager, item, source, candidates),
        stage=item["stage"],
        replacement=work.candidate(item) if item.get("winner") else None,
        candidates=candidates,
        **{
            k: item[k]
            for k in (
                "external_links",
                "copy_seconds",
                "trial_seconds",
                "tailnet_handover_seconds",
                "measurements",
                "trial_receipt",
                "left_behind",
            )
            if k in item
        },
    )


def stage_after_handover(item):
    return item["stage"] in ("publish", "park", "claim", "doors", "withdraw", "retain", "retire")


WARNING = (
    "During comparison the source and four paid candidates run together. Copy time and charges have no fixed upper bound. "
    "Interrupted leases can keep billing until released or expired. "
    "Expiry or retirement deletes the old disk with no rollback. Only verified /workspace content and recorded settings move. "
    "Running programs, memory and sessions stay on the original machine. "
    "Back up everything else first, including home files, .config, .ssh, /etc, /opt, /var/lib databases, "
    "cron, systemd units, installed packages, Docker images, containers, volumes and mount settings. "
    "Sockets, devices, special permissions or unreadable files block the copy, by name. Sparse files may expand. "
    "Stop services, scheduled writes and tmux jobs, save editor buffers and prevent new logins through retirement. "
    "Unmanaged work and late writes can be lost. "
    "The new machine has a different SSH host key. Personal known_hosts files stay unchanged. "
    "Clients with saved keys may refuse access. Verify the new key independently before updating them. "
    "After review repeat with --yes (yes=true in the tool) to authorize this purchase and handover."
)


def buys(item, blocked):
    """The first words of each preview."""
    stage, slots = item.get("stage"), item.get("candidates") or {}
    more = 0
    if not blocked and stage in (None, "reserve", "admit") and not item.get("outcome"):
        more = 4 - sum(bool(slot.get("handle")) for slot in slots.values())
    already = " The others of this batch are leased already." if 0 < more < 4 else ""
    return f"This buys {more} machine{'' if more == 1 else 's'}.{already}"


def preview(manager, sources, *, confirmation=False):
    machines = []
    rows = manager.records() if hasattr(manager, "records") else {}
    capacity = compute_configurations.places(manager) if len(sources) > 1 else None
    for item in sources:
        worker = item["handle"]
        name = item["alias"] or worker
        row = manager.record(worker) or {}
        member = row.get("compute", {})
        if "released_machine" in item:
            allocated = any(slot.get("handle") for slot in item.get("candidates", {}).values())
            planned = int(not allocated and item.get("stage") != "complete")
            detail = item.get("detail") or (
                f"{compute_replace_lost.LOSS} This buys {planned} machine{'s' if planned != 1 else ''}. "
                "A fresh lease uses the recorded machine kind and a two-hour lifetime. Restore backups separately."
            )
            machines.append(
                dict(
                    name=name,
                    source=worker,
                    source_name=name,
                    stage=item.get("stage", "preview"),
                    state="preview",
                    reason="confirmation_required" if confirmation else None,
                    candidates=machine(item, rows)["candidates"] if item.get("id") else [],
                    detail=detail,
                )
            )
            continue
        ssh_name = item["alias"] or compute_session.guest_ssh_name(member)
        moves = [
            (
                f"{ssh_name}.dbr and its SSH identity (0 seconds of planned downtime)"
                if ssh_name
                else "a new SSH alias for the replacement (the original handle identifies its original lease)"
            ),
            "verified setup and workspace files",
            "assignment, keep, quiet time and renewal deadline",
        ]
        notices, blocked = [], []
        seconds = {"ssh": 0}
        if node := item.get("tailnet"):
            host = tailnet.public_name(node)
        elif node := member.get("guest_node"):
            host = node.get("hostname") or (member.get("uml_identity") or {}).get("name", "guest name")
            try:
                service = tailnet.guest.workers(manager, member)
                host = tailnet.public_name(tailnet.describe(service, member))
            except (BridgeError, OSError, ValueError):
                blocked.append(
                    "The published tailnet name is unconfirmed. Check the enrollment credential and source device."
                )
        if node:
            moves.append(f"tailnet name {host} and its access tag")
            notices.append("the tailnet receives the old and new device renames")
            seconds["tailnet"] = None
        if group := item.get("group") or member.get("group"):
            notices.append(
                f"members of {group['name']} receive the new SSH keys and relay pair through their profile timers"
            )
            seconds["group"] = None
        stage = item.get("stage")
        if not row and stage not in ("complete", "retire"):
            blocked.append("The selected source has ended.")
        for field in ("shares", "direct_tailnet", "group"):
            if field in member:
                try:
                    end.eligible({field: member[field]})
                except BridgeError as exc:
                    blocked.append(str(exc).replace("share NAME", f"share {name}"))
        replacement = work.candidate(item) if item.get("winner") else None
        if stage == "complete":
            lines = [item.get("detail") or OUTCOMES.get(item.get("outcome"), "This replacement is already complete.")]
        elif stage in ("publish", "park", "claim", "doors", "withdraw", "retain", "retire") or (
            stage == "handover" and member.get("replacement_retire") == item["id"]
        ):
            lines = [f"The alias handover is already committed. Resume at {stage} on the recorded leases."]
            if node:
                lines.append(f"The recorded public tailnet name is {host}.")
        else:
            lines = ["Move " + ", ".join(moves) + "."]
            if stage:
                lines.append(f"The journal resumes at {stage}.")
        if request := item.get("requested_setup"):
            lines.append(f"Run {request['name']} on the copied candidate before moving the name.")
        elif member.get("setup_requests"):
            lines.append("The source was started with setup. Supply --setup FILE to run it on the replacement.")
        if "tailnet" in seconds:
            lines.append(
                "The name is released between renames, so another device could claim it. Avoid using it until ownership is confirmed."
            )
            lines.append(f"Each tailnet rename waits up to {tailnet.NAME_WAIT_S} seconds for propagation checks.")
        if "group" in seconds:
            lines.append(f"Peer confirmation is checked for up to {end.GROUP_WAIT_S} seconds per command.")
        if notices:
            lines += [n.capitalize() + "." for n in notices]
            lines.append(
                "External names can be unavailable for 0 or more seconds. Propagation and interrupted commands have no fixed upper limit."
            )
        if stage != "complete":
            if len(sources) > 1:
                lines.append(
                    "Sources run one at a time. Each needs four free places. Retained machines hold their places until expiry."
                )
                if capacity is not None:
                    lines.append(f"{capacity['free']} free places now. Sources without room stay in place.")
            if not item.get("end_old"):
                lines.append(compute_replace_old.forecast(item, member, rows))
            else:
                lines.append(
                    "--end-old deletes the source after final checks. A file that is saved in the last seconds can be lost."
                )
            lines.append(WARNING)
        lines += blocked
        found = unmovable = None
        if stage != "complete" and not (stage and stage_after_handover(item)) and row.get("state") == "running":
            from . import compute_replace_left as left

            try:
                seen = left.look(manager, worker)
                found = dict(
                    paths=left.short(seen),
                    count=len(seen["paths"]) + seen["more"],
                    stopped=len(seen.get("stopped", [])),
                    complete=seen["complete"],
                )
            except Exception:  # noqa: BLE001 - a preview without an answer says so
                if answers(manager, row):
                    lines.append("What exists only outside /workspace could not be read now.")
                else:
                    blocked.append(silent(name, member, pending=stage not in (None, "reserve")))
                    lines = [lines[0], blocked[-1]]
            try:
                work.require_movable(manager, {**item, "id": item.get("id") or "0" * 24})  # A preview has no operation.
            except BridgeError as exc:
                if unmovable := exc.details.get("unmovable"):
                    blocked.append(str(exc))
                    lines.append(blocked[-1])
                elif not blocked:
                    lines.append("Whether everything in /workspace can be moved could not be checked now.")
            except Exception:  # noqa: BLE001 - a machine without an answer is named above
                if not blocked:
                    lines.append("Whether everything in /workspace can be moved could not be checked now.")
        previous = item.get("alias") and compute_replace_old.old_name(rows, item)
        machines.append(
            dict(
                **({"left_behind": found} if found else {}),
                **({"unmovable": unmovable} if unmovable else {}),
                **({"previous_name": name if item.get("end_old") else previous} if previous else {}),
                source=worker,
                source_name=compute_session.alias_of(member) or name,
                replacement=replacement,
                resume_stage=stage,
                end_old=bool(item.get("end_old")),
                source_grant=end.compute_lifecycle.utc(member["grant"]) if member.get("grant") else None,
                name=name,
                stage="preview",
                state="blocked" if blocked else "preview",
                reason="replacement_unverified"
                if blocked and blocked[-1] in lines
                else "replacement_access_in_use"
                if blocked
                else "confirmation_required"
                if confirmation
                else None,
                candidates=machine(item, rows)["candidates"] if stage else [],
                moves=moves,
                notifications=notices,
                blockers=blocked,
                gap_seconds=seconds,
                detail=" ".join([buys(item, blocked), *lines]),
            )
        )
    return dict(schema="compute-replace/1", machines=machines), int(any(m["reason"] for m in machines))


def batch_recovery_error(manager, sources):
    """Check known guest disks before one source can spend on behalf of a multi-source request."""
    if len(sources) < 2:
        return None
    from .compute_exchange import require_recovery

    pending = [
        item
        for item in sources
        if not item.get("outcome") and item["stage"] not in ("handover", "complete") and not stage_after_handover(item)
    ]
    if len(pending) < 2 or not any(item["stage"] in ("reserve", "admit") for item in pending):
        return None
    rows = manager.records()
    operations = {item["id"] for item in pending}
    handles = {item["handle"] for item in pending}
    for handle, row in rows.items():
        member = row.get("compute") or {}
        if row.get("state") != "running" or "guest_options" not in member:
            continue
        if handle not in handles and not (
            member.get("fleet") in operations
            and member.get("replacement_id") == member["fleet"]
            and candidates.compute_admission.was_admitted(row)
        ):
            continue
        try:
            require_recovery(manager, row)
        except (BridgeError, OSError, ValueError) as exc:
            name = compute_session.alias_of(member) or handle
            return BridgeError(f"{name}: {exc}", code=getattr(exc, "code", "exchange_recovery_unverified"))
    return None


def command(
    manager,
    target,
    *,
    trial=None,
    expect=(),
    inputs=(),
    visible=None,
    scope=None,
    dry_run=False,
    yes=False,
    end_old=False,
    setup_file=None,
    setup_timeout=None,
    say=lambda text: None,
):
    compute_replace_gate.refuse()
    if not target:
        raise ValidationError("Choose a lease name or --unfit.")
    target = canonical_target(target)
    if inputs and (not trial or any("/" in name for name in inputs)):
        raise ValidationError("--input needs --trial and a top-level workspace name.")
    for path in [*([] if trial is None else [trial]), *expect, *inputs]:
        if "/".join(check_relative(path)) != path:
            raise ValidationError("Use a workspace-relative path.")
    preview_only = dry_run or not yes
    plan = Plan.for_target(manager.path.parent, target)
    if setup_timeout is not None:
        if not setup_file:
            raise ValidationError("--setup-timeout needs --setup FILE.")
        compute_job.seconds_of(setup_timeout)
    plan.setup_script = compute_job.setup_script(setup_file) if setup_file else None
    requested = (
        dict(name=setup_file.name, digest=hashlib.sha256(plan.setup_script).hexdigest(), timeout=setup_timeout)
        if setup_file
        else None
    )
    machines = []
    try:
        with nullcontext() if preview_only else plan.lock:
            selection = None

            def select():
                if selection is not None:
                    return selection
                selected = snapshot(manager, target, visible)
                if any("released_machine" in s for s in selected) and (
                    end_old or trial or expect or inputs or requested
                ):
                    raise ValidationError(
                        "The source disk was deleted. Request a fresh replacement without trial or retirement options."
                    )
                return [
                    dict(
                        s,
                        target=target,
                        end_old=end_old,
                        trial=trial,
                        expect=list(expect),
                        inputs=list(inputs),
                        requested_setup=requested,
                    )
                    for s in selected
                ]

            def completed(previous):
                nonlocal selection
                if not previous["sources"]:
                    return False
                earlier = {s["handle"]: s for s in previous["sources"]}
                if (
                    target == "--unfit"
                    or len(earlier) == 1
                    and next(iter(earlier.values())).get("outcome") == "no_better_machine"
                ):
                    current = select()
                    if not current:
                        return target == "--unfit" and all(not s.get("outcome") for s in earlier.values())
                    selection = []
                    for s in current:
                        before = earlier.get(s["handle"], {})
                        observed = (manager.record(s["handle"]) or {}).get("compute", {}).get("speed") or {}
                        if (
                            before.get("outcome") != "no_better_machine"
                            or before.get("source_probe_at") is None
                            or observed.get("at") != before["source_probe_at"]
                            or before.get("disk") != s["disk"]
                            or before.get("since") != s.get("since")
                        ):
                            selection.append(s)
                        else:
                            # Another source can need a fresh batch while this result is still current.
                            selection.append(before)
                    return all(s.get("stage") == "complete" for s in selection)
                if len(earlier) != 1:
                    return False
                item = previous["sources"][0]
                if "released_machine" in item and any(slot.get("handle") for slot in item["candidates"].values()):
                    return (
                        visible is None
                        or item["handle"] in visible
                        or any(slot.get("handle") in visible for slot in item["candidates"].values())
                    )
                if item.get("outcome") or not item.get("winner"):
                    return False
                new = work.candidate(item)
                if visible is not None and new not in visible and item["handle"] not in visible:
                    return False
                row = manager.record(new) or {}
                member = row.get("compute", {})
                # The same answer again after a lost reply. But a later measurement or a fault asks for a new batch.
                if "winner_probe_at" in item and (
                    (member.get("speed") or {}).get("at") != item["winner_probe_at"]
                    or compute_fitness.verdict(member, time.time())
                ):
                    return False
                return row.get("compute", {}).get("replacement_receipt") == item["id"] and (
                    target == item["handle"] or compute_session.resolve_handle(manager, target) == new
                )

            if end_old and target != "--unfit":
                from .compute_replace_finish import command as finish

                options = dict(visible=visible, preview_only=preview_only, dry_run=dry_run, say=say)
                if (ended := finish(manager, plan, target, setup_requested=bool(requested), **options)) is not None:
                    return ended
            if not preview_only:
                give_up(
                    manager, plan, beside=target
                )  # Also after an end by itself, by another program or by the service.
            data = plan.open(target, select, scope=scope, completed=completed, read_only=preview_only)
            if preview_only:
                return preview(manager, data["sources"], confirmation=not dry_run)
            if any(s["stage"] != "complete" and bool(s.get("end_old")) != end_old for s in data["sources"]):
                raise ValidationError("The saved --end-old decision differs. Resume with the original options.")
            resume = ["replace", target, *(["--end-old"] if end_old else [])]
            if setup_file:
                resume.extend(["--setup", str(setup_file.resolve())])
                if setup_timeout:
                    resume.extend(["--setup-timeout", setup_timeout])
            if requested:
                resume.append("--yes")
            recovery_error = batch_recovery_error(manager, data["sources"])
            pause_admission = False
            for index, item in enumerate(data["sources"]):
                if item["stage"] != "complete" and item.get("requested_setup") != requested:
                    if requested and item.get("setup_failed") and item["stage"] == "copy":
                        item["requested_setup"] = requested
                        plan.save(data)
                    else:
                        raise ValidationError("Resume with the original --setup FILE and timeout options.")
                if pause_admission and item["stage"] in ("reserve", "admit"):
                    machines.append(
                        dict(
                            machine(item, manager.records(), manager),
                            state="waiting",
                            reason="replacement_pending",
                            detail="An earlier paid batch is unsettled. Resolve its reported step before more candidates start.",
                        )
                    )
                    continue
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
                    if recovery_error and item["stage"] in ("reserve", "admit"):
                        raise recovery_error
                    if "released_machine" in item:
                        compute_replace_lost.advance(manager, item, lambda: plan.save(data), say)
                    elif (
                        stage_after_handover(item) or item["stage"] in ("setup", "copy", "trial", "inspect", "handover")
                    ) and manager.record(work.candidate(item)) is None:
                        # Spares are settled. The registry may have committed before the journal acknowledged it.
                        source = manager.record(item["handle"])
                        if source and (
                            stage_after_handover(item) or source["compute"].get("replacement_retire") == item["id"]
                        ):
                            without_the_new_one(manager, item)
                        else:
                            candidates.mark_gone(manager, item, item["candidates"][item["winner"]])
                            release_source_claim(manager, item)
                            item.update(outcome="candidate_unconfirmed" if source else "source_gone", stage="complete")
                        plan.save(data)
                    elif (
                        item["stage"] in ("setup", "copy", "trial", "inspect", "handover")
                        and manager.record(work.candidate(item))["compute"].get("replacement_receipt") != item["id"]
                        and work.source_lost(manager, item)
                    ):
                        leave_the_new_one(manager, item)
                        plan.save(data)
                    proceed(manager, plan, data, item, say)
                except KeyboardInterrupt:
                    rows = manager.records()
                    machines.append(
                        dict(
                            machine(item, rows, manager),
                            state="pending",
                            reason="interrupted",
                            detail="Replacement was interrupted. Repeat the command to recover its recorded step.",
                            next_argv=[*prefix(manager), *resume],
                        )
                    )
                    machines.extend(
                        dict(
                            machine(later, rows),
                            state="waiting",
                            reason="interrupted",
                            detail="The command stopped before visiting this source.",
                        )
                        for later in data["sources"][index + 1 :]
                    )
                    return {"schema": "compute-replace/1", "machines": machines}, 130
                except (BridgeError, OSError, ValueError) as exc:
                    if item["stage"] in ("admit", "measure", "spares") and any(
                        slot.get("handle") and not slot.get("ended") and not slot.get("kept")
                        for slot in item["candidates"].values()
                    ):
                        pause_admission = True
                    why = getattr(exc, "code", "replacement_unverified")
                    details = getattr(exc, "details", {})
                    next_argv = details.get("next_argv") or [
                        *prefix(manager),
                        *(details.get("wait") or resume),
                    ]
                    if getattr(exc, "details", {}).get("taken") and not stage_after_handover(item):
                        # A login made the candidate an ordinary lease. It stays with its user, and nothing can resume.
                        item["candidates"][item["winner"]]["kept"] = True
                        name = (compute_session.alias_of(manager.records()[work.candidate(item)]["compute"])) or ""
                        text = f"Somebody logged in to the candidate {name}, so it is kept as an ordinary lease and still costs. "
                        text += f"The source kept its name. End the candidate with dot_bridge compute down {name}, then repeat."
                        release_source_claim(manager, item)
                        item.update(outcome="conflict", detail=text, stage="complete")
                        plan.save(data)
                        machines.append(
                            dict(
                                machine(item, manager.records(), manager), state="kept", reason="conflict", detail=text
                            )
                        )
                        continue
                    unspent = item["stage"] == "reserve" and not item["candidates"]
                    if why == "exchange_recovery_unverified" and item["stage"] == "admit" and not item["candidates"]:
                        # No candidate was bound or dispatched. The owner can now restart the source with a new kit.
                        release_source_claim(manager, item)
                        unspent = True
                    if unspent:  # Nothing to resume. An open receipt would block every other replacement.
                        item.update(outcome=why, detail=scrub(str(exc)), stage="complete")
                        plan.save(data)
                    machines.append(
                        dict(
                            machine(item, manager.records(), manager),
                            **({"unmovable": details["unmovable"]} if details.get("unmovable") else {}),
                            state="kept" if unspent else "pending",
                            reason=why,
                            detail=(
                                f"{item['alias'] or item['winner']}.dbr serves the replacement. The source is kept. "
                                if stage_after_handover(item)
                                else ""
                            )
                            + scrub(str(exc)),
                            next_argv=next_argv,
                        )
                    )
                    continue
                outcome = item.get("outcome")
                result = machine(item, manager.records(), manager)
                success = (
                    f"The replacement holds the name. The source remains as {result['source_name']}. "
                    f"To replace {result['name']} once more, run dot_bridge compute measure {result['name']} first."
                    if result["source_retained"]
                    else "The replacement holds the name and the source lease ended."
                )
                detail = item.get("detail") or OUTCOMES.get(outcome, success)
                if lost := [c["handle"] for c in result["candidates"] if c.get("unconfirmed") and c.get("handle")]:
                    detail += (
                        f" No record confirms the end of {', '.join(lost)}. Look for it in dot_bridge compute list."
                    )
                if not outcome and result.get("replacement"):
                    from .compute_hooks import run

                    if warning := run(manager, "after_replace", result["replacement"], item["handle"], say=say):
                        result["warning"] = warning
                        detail += " " + warning
                machines.append(dict(result, state="kept" if outcome else "replaced", reason=outcome, detail=detail))
            data["finished"] = all(s["stage"] == "complete" for s in data["sources"])
            plan.save(data)
    except Timeout as exc:
        raise BridgeError(
            "A replacement is running. Wait for it to finish and repeat the command.", code="replacement_busy"
        ) from exc
    code = int(any(m["state"] != "replaced" for m in machines))
    return dict(schema="compute-replace/1", machines=machines), code


def left_text(m):
    """What only the previous machine has, when that ends, and the one command that saves it."""
    found = m.get("left_behind")
    if not found or m.get("reason") and m.get("stage") == "complete":
        return []
    old = m.get("previous_name") or m["source_name"]
    scope = (
        "The scan covers selected folders only. Back up skipped files, including caches, files under 20 MB in /tmp "
        "and data in /dev/shm. Installed packages are not compared."
    )
    if not found["count"] and not found.get("stopped") and found["complete"]:
        return ["The scan found no additional files outside /workspace or stopped containers. " + scope]
    until = m.get("old_expires_at") or m.get("source_grant")
    when = "that ends now" if m.get("end_old") else f"that ends at {until}" if until else "that ends with its grant"
    where = "Work on" if found.get("verified_copies") else "Only on"
    lines = [
        f"{where} {old}, {when} ({found['count']} files outside /workspace). Files over 256 MB are listed without comparing contents. {scope}"
    ]
    lines += ["  " + text for text in found["paths"]]
    if found.get("stopped"):
        lines.append(
            "  A container is in no archive. Keep it with docker commit and docker save, or docker cp its files."
        )
    if not found["complete"]:
        lines.append("  and perhaps more, the look was not complete")
    if m.get("save_left"):
        lines.append(f"No archive covers these files. Check them with dot_bridge compute ssh {old} before expiry.")
        lines.append("A local save can omit files and does not transfer them to the replacement.")
        lines.append("  " + m["save_left"])
    if m.get("copy_left"):
        what = f"all but the last {found['more']} of them" if found.get("more") else "them"
        lines.append(
            f"One command brings {what} to the new machine as an archive. It overwrites an existing destination file. Choose an unused path."
        )
        lines.append("  " + m["copy_left"])
    return lines


def display(report):
    if not report["machines"]:
        return "No running lease in this selection is unfit."
    lines = []
    for m in report["machines"]:
        lines.append(f"{m['source_name']} ({m['source']}), {m['stage']}: {m['detail']}")
        if m.get("external_links") and m.get("state") == "replaced":
            lines.append(
                f"  {m['external_links']} files, counted per top-level /workspace entry, had hard links outside that entry. "
                "Those copies now change independently."
            )
        if m.get("old_notice"):
            lines.append("  " + m["old_notice"])
        lines += ["  " + text for text in (m.get("unmovable") or {}).get("lines", [])]
        lines += ["  " + text for text in left_text(m)]
        if "tailnet_handover_seconds" in m:
            lines.append(
                f"  Tailnet handover took {m['tailnet_handover_seconds']} seconds from the first rename to confirmation."
            )
        for c in m["candidates"]:
            lines.append(
                f"  {c['name']}  {c.get('handle', 'not allocated')}"
                + (
                    "  ended"
                    if c.get("ended")
                    else "  kept"
                    if c.get("kept")
                    else "  unconfirmed"
                    if c.get("unconfirmed")
                    else ""
                )
            )
        if m.get("next_argv"):
            from .compute_copy import command_text

            lines.append(command_text(m["next_argv"]))
    return "\n".join(lines)
