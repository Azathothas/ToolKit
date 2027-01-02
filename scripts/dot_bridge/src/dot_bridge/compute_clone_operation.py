# SPDX-License-Identifier: 0BSD
"""Drive a named clone with the durable candidate receipts used by replace."""

from . import compute_replace as replace
from . import compute_replace_candidates as candidates
from .errors import BridgeError


def require_spares(item):
    winner = item.get("winner")
    slots = item["candidates"]
    for name, slot in slots.items():
        if name != winner and slot.get("handle") and not slot.get("ended"):
            raise BridgeError(
                "A spare release is unconfirmed. Inspect compute list before resuming.", code="cleanup_pending"
            )
    if winner and (
        len(set(item["names"])) != 4
        or winner not in item["names"]
        or set(slots) != set(item["names"])
        or len({s.get("handle") for s in slots.values()}) != 4
        or any(not s.get("ready") or s.get("handle") == item.get("handle") for s in slots.values())
        or any(
            not slots.get(name, {}).get("handle") or not slots[name].get("ready" if name == winner else "ended")
            for name in item["names"]
        )
    ):
        raise BridgeError(
            "A candidate release is unconfirmed. Inspect the candidates with compute list.", code="cleanup_pending"
        )


def reserve_batch(manager, item, save, say):
    while item["stage"] in ("reserve", "admit", "measure", "spares"):
        stage = item["stage"]
        if stage == "reserve":
            from . import compute_clone
            from .compute_clone_proof import scoped_blockers

            if reference := item.get("compare_to"):
                seen = compute_clone.compare_machines(manager, item["handle"], reference, item["with_secrets"])
            else:
                seen = compute_clone.inspect(manager, item["handle"], item["with_secrets"])
            if blockers := scoped_blockers(seen, privileged=seen.get("privileged", False)):
                item["unverified_observations"] = blockers
                save()
                raise BridgeError(
                    "The source inventory is incomplete. No candidates were bought. Inspect the listed observations.",
                    code="clone_inventory_failed",
                )
            replace.reserve(manager, item)
            following = "complete" if item.get("outcome") else "admit"
        elif stage == "admit":
            candidates.admit(manager, item, save, say)
            following = "spares" if item.get("outcome") else "measure"
        elif stage == "measure":
            candidates.measure(manager, item)
            following = "spares"
        else:
            for slot in item["candidates"].values():
                if slot.get("unconfirmed") and not manager.record(slot["handle"]):
                    candidates.mark_gone(manager, item, slot)
                    if slot.get("ended"):
                        slot.pop("unconfirmed", None)
            candidates.spares(manager, item, save)
            require_spares(item)
            following = "complete" if item.get("outcome") else "copy"
        if following == "complete":
            replace.release_source_claim(manager, item)
        item["stage"] = following
        save()


def committed(manager, item):
    from .compute_replace_work import candidate

    if not item.get("winner"):
        return False
    return ((manager.record(candidate(item)) or {}).get("compute") or {}).get("replacement_receipt") == item["id"]


def publish(manager, item, save):
    from . import compute_draft, compute_fleet_look, compute_replace_end as end, compute_replace_tailnet as tailnet
    from .compute_session import write_ssh_names

    if item["stage"] == "handover":
        if not committed(manager, item):
            raise BridgeError("The clone has no matching name transfer receipt. Repeat the clone.", code="conflict")
        item["stage"] = "publish"
        save()
    while (stage := item["stage"]) in ("publish", "park", "claim", "doors", "withdraw", "retain"):
        if stage == "publish":
            write_ssh_names(manager.home, manager.records)
            following = "retain" if item.get("destination") else "park"
        elif stage == "park":
            tailnet.move(manager, item, park=True)
            following = "claim"
        elif stage == "claim":
            tailnet.move(manager, item, park=False)
            tailnet.verify(manager, item)
            following = "doors"
        elif stage == "doors":
            end.confirm_group(manager, item, publish=True)
            following = "withdraw"
        elif stage == "withdraw":
            if item.get("group"):
                from pathlib import Path
                from . import compute_clone_group, compute_group

                row = replace.work.recorded_disk(manager, item, item["handle"])[0]
                if row["compute"].get("replacement_retire") != item["id"] or row["compute"].get("group"):
                    raise BridgeError("The source group changed. Inspect compute list.", code="conflict")
                if row["compute"].get("replacement_door"):
                    end.confirm_group(manager, item)
                    program = Path(compute_clone_group.__file__).read_text(encoding="utf-8")
                    result = compute_group.on_machine(manager, row, ["python3", "-IB", "-c", program], timeout=120)
                    if result.strip() != "withdrawn":
                        raise BridgeError(
                            "The source group did not confirm withdrawal. Repeat the clone.",
                            code="replacement_group_pending",
                        )

            following = "retain"
        else:
            end.release_target(manager, item)
            if not item.get("destination"):

                def finish(source):
                    if source.get("clone_source_receipt") != item["id"] or source.get("replacement_retire") not in (
                        None,
                        item["id"],
                    ):
                        raise BridgeError("The source handover changed. Inspect compute list.", code="conflict")
                    for key in ("replacement_retire", "replacement_access", "replacement_door"):
                        source.pop(key, None)
                    source["schema"] = compute_draft.SCHEMA

                compute_fleet_look.change(manager, item["handle"], finish)
            following = "complete"
        item["stage"] = following
        save()


def discard(manager, item, name, handle):
    from . import compute_draft, compute_job, compute_lifecycle
    from .compute_session import alias_of

    with compute_draft.state(manager, handle):
        row = manager.record(handle)
        if not row:
            return
        member = row["compute"]
        disk = item["candidates"][name].get("disk")
        if (
            handle == item["handle"]
            or member.get("generation") != handle
            or alias_of(member) != name
            or member.get("replacement_id") != item["id"]
            or member.get("fleet") != item["id"]
            or disk
            and compute_job.disk_mark(member)[1] != disk
        ):
            raise BridgeError("The candidate changed ownership or disk. Inspect compute list.", code="conflict")
        if row.get("state") == "running":
            compute_draft.local(manager, handle, row)
            member["fleet_ending"] = True
            manager._store(handle, row)
    _, code = compute_lifecycle.down(manager, handle, lambda _: None, skip_copy=True)
    if code:
        raise BridgeError("The candidate end is pending. Repeat the cancellation.", code="cleanup_pending")


def restore_names(rows, item):
    from . import compute_draft, compute_replace_end as end, compute_session

    new = replace.work.candidate(item)
    source = end.identity(rows[item["handle"]], item["handle"], item["disk"])
    dest = end.identity(rows[new], new, item["candidates"][item["winner"]]["disk"], source=False)
    if (
        dest.get("replacement_receipt") != item["id"]
        or dest.get("replacement_id") != item["id"]
        or compute_session.alias_of(dest) != (item.get("destination") or item["alias"] or item["winner"])
        or not item.get("destination")
        and item["id"] not in (source.get("replacement_retire"), source.get("clone_source_receipt"))
    ):
        raise BridgeError("The published leases changed. Inspect their names before cancelling.", code="conflict")
    if not item.get("destination"):
        if item.get("alias"):
            source["alias"] = item["alias"]
        else:
            source.pop("alias", None)
        for field in ("replacement_retire", "replacement_access", "replacement_door", "replacement_ssh_name"):
            source.pop(field, None)
        if item.get("source_ssh_name"):
            source["replacement_ssh_name"] = item["source_ssh_name"]
        if dest.get("assigned_to"):
            source["assigned_to"] = dest.pop("assigned_to")
        if item.get("group"):
            source["group"] = dict(item["group"])
        source["schema"] = compute_draft.SCHEMA
    if source.get("clone_source_receipt") == item["id"]:
        if source.get("keep") == item["keep_source"]:
            if item["previous_keep"] is None:
                source.pop("keep")
            else:
                source["keep"] = item["previous_keep"]
        if item.get("previous_clone"):
            source["clone_source_receipt"] = item["previous_clone"]
        else:
            source.pop("clone_source_receipt")
    source["replacement_source_claim"] = item["id"]
    for field in ("replacement_ssh_name", "replacement_receipt", "clone_receipt", "group", "keep"):
        dest.pop(field, None)
    dest.update(alias=item["winner"], fleet=item["id"], schema=compute_draft.SCHEMA)
    return True


def cancel(manager, item, save, cancel_handle=None):
    from . import compute_replace_end as end, compute_replace_tailnet as tailnet, compute_session

    published = committed(manager, item)
    if published:
        winner = replace.work.candidate(item)
        if cancel_handle != winner:
            raise BridgeError(
                f"The published clone {winner} may contain new work. To discard it, repeat --cancel with --cancel-handle {winner}.",
                code="conflict",
            )
    item["cancelling"] = True
    save()
    # A registry commit and its acknowledgement can be separated by a crash.
    if published:
        with end.exclusion(manager, item):
            if item.get("tailnet") and not item.get("destination"):
                tailnet.undo_clone(manager, item, source=False)
                tailnet.undo_clone(manager, item, source=True)
            item["restore_access"] = True
            save()
            end.handover(manager, item, change=restore_names)
    if item.get("restore_access"):
        compute_session.write_ssh_names(manager.home, manager.records)
        if item.get("group") and not item.get("destination"):
            original = item.get("alias") or item["handle"]
            reverse = dict(
                item,
                handle=replace.work.candidate(item),
                winner=original,
                candidates={original: {"handle": item["handle"]}},
            )
            end.confirm_group(manager, reverse, publish=True)
        item.pop("restore_access")
        save()
    for name in sorted(item["names"], key=lambda n: n == item.get("winner")):
        slot = item["candidates"].setdefault(name, {})
        if slot.get("ended"):
            continue
        found = candidates.owned(manager.records(), name, item["id"])
        handle = slot.get("handle") or found
        if not handle:
            continue
        if handle == item["handle"] or found and found != handle:
            raise BridgeError("Candidate identity conflicts with the receipt. Inspect compute list.", code="conflict")
        slot["handle"] = handle
        save()
        if manager.record(handle) is not None:
            if (
                name == item.get("winner")
                and item["stage"] not in ("reserve", "admit", "measure", "spares")
                and replace.work.source_lost(manager, item)
            ):
                raise BridgeError(
                    "The original disk is gone. The candidate may hold the last copy. Inspect it with compute status.",
                    code="source_gone",
                )
            if name == item.get("winner") and item.get("copy_attempted"):
                from .compute_clone_transport import confirmed_source

                with confirmed_source(manager, item):
                    discard(manager, item, name, handle)
            else:
                discard(manager, item, name, handle)
        candidates.mark_gone(manager, item, slot)
        if not slot.get("ended"):
            raise BridgeError(
                "A candidate has no confirmed end. Inspect compute list before repeating cancellation.",
                code="cleanup_pending",
            )
        save()
    if item.get("copy_attempted") and not replace.work.source_lost(manager, item):
        from .compute_clone_transport import clean_source

        clean_source(manager, item)
    replace.release_source_claim(manager, item)
    item.update(stage="complete", outcome="cancelled")
    save()


def journal(directory, target, name):
    import hashlib
    from .compute_replace_plan import Plan

    key = hashlib.sha256((target + "\0" + (name or "")).encode()).hexdigest()
    return Plan(directory, f"compute-clone-{key}.json")


def replay(manager, item, target):
    from .compute_session import resolve_handle

    if item.get("outcome") == "no_better_machine" and item.get("source_probe_at") is not None:
        source = (manager.record(item["handle"]) or {}).get("compute", {})
        return (source.get("speed") or {}).get("at") == item["source_probe_at"]
    if item.get("outcome") or not committed(manager, item):
        return False
    if target == item["handle"]:
        return True
    try:
        handle = resolve_handle(manager, target)
    except BridgeError as exc:
        from .compute_errors import NO_ACTIVE_RECORD

        if exc.code == NO_ACTIVE_RECORD and target == item["target"] and not manager.record(item["handle"]):
            return True
        raise
    return handle in (item["handle"], replace.work.candidate(item))


def preview_cost(manager, target, destination, scope):
    """A preview reads the local receipt without claiming or buying a candidate."""
    path = getattr(manager, "path", None)
    if path is None:
        return 4
    try:
        data = journal(path.parent, target.removesuffix(".dbr"), destination).read()
    except FileNotFoundError:
        return 4
    except (OSError, ValueError, KeyError) as exc:
        raise BridgeError("The clone receipt cannot be read. Inspect compute list.", code="invalid_registry") from exc
    if scope is not None and data.get("scope") != scope:
        raise BridgeError("The clone receipt belongs to another session. Check compute list.", code="unknown_id")
    (item,) = data["sources"]
    if data.get("finished"):
        return 0 if replay(manager, item, target.removesuffix(".dbr")) else 4
    return (
        sum(not item["candidates"].get(n, {}).get("handle") for n in item["names"])
        if item["stage"] in ("reserve", "admit") and not item.get("cancelling") and not item.get("outcome")
        else 0
    )


def execute(manager, old, *, name, with_secrets, compare_to, via, cancelling, scope, visible, say, cancel_handle=None):
    from contextlib import ExitStack
    import time
    from filelock import Timeout
    from . import (
        compute_clone,
        compute_clone_services,
        compute_clone_transport,
        compute_replace_end as end,
        compute_session,
    )

    compute_clone.require_offered()
    target = old.removesuffix(".dbr")
    if not target or target.startswith("-"):
        raise BridgeError("Choose one named source lease.", code="invalid_input")
    options = dict(destination=name, via=via, with_secrets=with_secrets, compare_to=compare_to)
    plan = journal(manager.path.parent, target, name)

    def select():
        if cancelling:
            raise BridgeError("There is no open clone for this name. Inspect compute list.", code="no_active_record")
        if name and (name in manager.records() or name in compute_session.guest_aliases(manager.records())):
            raise BridgeError("The requested clone name is already in use. Choose an unused name.", code="conflict")
        (source,) = replace.snapshot(manager, target, visible)
        handle = source["handle"]
        return [
            dict(
                source,
                **options,
                target=target,
                operation="clone",
                end_old=False,
                source_ssh_name=manager.record(handle)["compute"].get("replacement_ssh_name"),
            )
        ]

    try:
        with plan.lock:
            if cancelling and not plan.path.exists():
                raise BridgeError(
                    "There is no open clone with these names. Inspect compute list.", code="no_active_record"
                )

            def completed(prior):
                return cancelling or replay(manager, prior["sources"][0], target)

            data = plan.open(target, select, scope=scope, completed=completed)
            (item,) = data["sources"]
            if visible is not None and item["handle"] not in visible:
                raise BridgeError("Unknown compute lease in this session.", code="unknown_id")
            if item.get("operation") != "clone" or not cancelling and any(item.get(k) != v for k, v in options.items()):
                raise BridgeError("The saved options differ. Resume with the original clone command.", code="conflict")

            def save():
                data["finished"] = item["stage"] == "complete"
                plan.save(data)

            error = None
            code = 0
            diagnosis = None
            try:
                if cancelling and item["stage"] == "complete" and item.get("outcome") != "cancelled":
                    raise BridgeError(
                        "The clone is already closed. Inspect the leases with compute list.", code="clone_closed"
                    )
                if item["stage"] != "complete":
                    if cancelling or item.get("cancelling"):
                        cancel(manager, item, save, cancel_handle)
                    else:
                        reserve_batch(manager, item, save, say)
                        if item["stage"] in ("copy", "handover") and not committed(manager, item):
                            item.update(stage="copy", copy_attempted=True)
                            save()
                            with ExitStack() as held:
                                began = time.monotonic()

                                check_pause = None

                                def final():
                                    nonlocal check_pause
                                    seconds = max(1, round(time.monotonic() - began))
                                    held.enter_context(end.exclusion(manager, item, clone_seconds=seconds))
                                    row = manager.record(item["handle"])
                                    if row["compute"].get("job_generation", 0) != item.get("job_generation", 0):
                                        end.holdings(manager, row, None)
                                    item["writers"], check_pause = held.enter_context(
                                        compute_clone_transport.pause_writers(manager, item)
                                    )
                                    save()
                                    say(f"Clone in its last pass, about {seconds} s.")

                                report = compute_clone_transport.stage(manager, item, final)
                                item["copy"] = report
                                save()
                                item["activation"] = compute_clone_services.prove(manager, item, report)
                                from .compute_lifecycle import keep_request

                                replace.tailnet.prepare(manager, item)
                                replace.compute_replace_old.refresh_grant(manager, item)
                                original = replace.work.recorded_disk(manager, item, item["handle"])[0]["compute"]
                                item.update(
                                    previous_keep=original.get("keep"),
                                    previous_clone=original.get("clone_source_receipt"),
                                    keep_source=keep_request(),
                                )
                                item["stage"] = "handover"
                                save()
                                if check_pause:
                                    check_pause()
                                end.handover(manager, item)
                        publish(manager, item, save)
                if item.get("outcome") and item["outcome"] != "cancelled":
                    error, code = item["outcome"], 1
                    if error == "no_better_machine":
                        diagnosis = "No suitable candidate passed the measurements. The source kept its name. Measure the source before requesting a fresh batch."
            except KeyboardInterrupt:
                error, code = "interrupted", 130
            except (BridgeError, OSError, ValueError) as exc:
                if isinstance(exc, BridgeError):
                    diagnosis = replace.scrub(str(exc))
                error, code = getattr(exc, "code", "clone_response_unconfirmed"), 1
            slots = [
                dict(name=k, **{key: v[key] for key in ("handle", "ready", "ended", "kept", "unconfirmed") if key in v})
                for k, v in item["candidates"].items()
            ]
            success = item["stage"] == "complete" and not item.get("outcome") and code == 0
            gone = item.get("outcome") == "cancelled"
            state = (
                "cloned" if success else "cancelled" if gone else "pending" if item["stage"] != "complete" else "kept"
            )
            detail = (
                "The clone passed verification."
                if success
                else "Cancellation confirmed. The source keeps its name."
                if gone
                else diagnosis
                or replace.OUTCOMES.get(error)
                or f"Clone stopped at {item['stage']} ({error}). Check compute list before resuming."
            )
            report = dict(
                schema="compute-clone/1",
                source=item["handle"],
                destination=name,
                candidates=slots,
                purchases=sum(bool(s.get("ready") or s.get("ended")) for s in slots),
                unconfirmed_starts=sum(bool(s.get("handle") and not (s.get("ready") or s.get("ended"))) for s in slots),
                state=state,
                stage=item["stage"],
                detail=detail,
                exit_code=code,
            )
            for field in ("writers", "copy", "activation", "winner", "unverified_observations"):
                if field in item:
                    report[field] = item[field]
            if item.get("winner"):
                report["new_handle"] = replace.work.candidate(item)
                row = manager.record(report["new_handle"])
                report["destination_state"] = (row or {}).get("state", "unrecorded")
                if row:
                    report["destination_name"] = compute_session.alias_of(row["compute"]) or report["new_handle"]
            row = manager.record(item["handle"])
            report["source_state"] = (row or {}).get("state", "unrecorded")
            if row:
                report["source_name"] = compute_session.alias_of(row.get("compute")) or item["handle"]
            if success:
                report["detail"] += (
                    f" Recorded states are {report['source_state']} for the source and {report['destination_state']} for the clone."
                )
            if error:
                report.update(reason=error, code=error, error=detail)
                if item["stage"] != "complete":
                    from .compute_replace_plan import clone_argv

                    report["next_argv"] = clone_argv(item, target)

            return report, code
    except Timeout as exc:
        raise BridgeError(
            "Another clone operation holds this receipt. Repeat the command after it finishes.", code="replacement_busy"
        ) from exc
