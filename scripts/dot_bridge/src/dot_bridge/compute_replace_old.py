# SPDX-License-Identifier: 0BSD
"""The previous disk remains an ordinary addressable lease with a bounded recovery window."""

import time

from . import compute_session, compute_draft
from .errors import BridgeError


def old_name(rows, item):
    base = item.get("alias") or "lease-" + item["handle"].removeprefix("env-")
    used = {compute_session.alias_of(row.get("compute")) for row in rows.values()}
    for n in range(1, len(rows) + 2):
        suffix = "-old" if n == 1 else f"-old-{n}"
        name = base[: 63 - len(suffix)].rstrip("-") + suffix
        if name not in used and compute_session.valid_alias(name):
            return name
    raise BridgeError("No valid source alias is available. Inspect compute list.", code="conflict")


def refresh_grant(manager, item):
    """The stored end may be older than a long copy or a service-side change."""
    from .compute_admission import AdmissionEvidence, authority_check
    from .compute_lifecycle import grant_deadline

    worker = item["handle"]
    row = manager.record(worker)
    if not row or row.get("state") != "running":
        raise BridgeError("The source is no longer running. Inspect compute list.", code="lease_closing")
    member = compute_draft.local(manager, worker, row)
    with authority_check(manager, worker, row):
        grant = grant_deadline(manager, row)
    observed = AdmissionEvidence.partial(member, grant).apply(manager, worker, row, renew_grant=True)
    if observed <= compute_draft.service_time():
        raise BridgeError(
            "The source grant is no longer current. Check compute status before resuming.", code="lease_expired"
        )


def retain(rows, item, source):
    """Commit the manifest and stop normal renewal in the same write as both aliases."""
    source["alias"] = old_name(rows, item)
    source["replacement_old"] = dict(
        id=item["id"],
        handle=item["handle"],
        disk=item["disk"],
        files=item.get("files", {}),
        trial_additions=item.get("trial_additions", []),
        renew_until_verified=item.get("renew_until_verified") is True,
        new=(item.get("candidates", {}).get(item.get("winner")) or {}).get("handle"),
        handover_manifest=item.get("handover_manifest"),
        received_outside=item.get("received_outside", []),
        path_baseline=item.get("path_baseline") is True,
        notice_digest=item.get("notice_digest"),
        new_disk=(item.get("candidates", {}).get(item.get("winner")) or {}).get("disk"),
        grant=source.get("grant"),
    )
    grant = source.get("grant")
    if grant is not None and grant - compute_draft.service_time() < 5400:
        source["replacement_old"].update(pending="grace", from_grant=grant)
    # The winner inherited the user's keep. Only the inspection policy applies here.
    source.pop("keep", None)
    source.pop("quiet_until", None)
    source.pop("replacement_lifetime", None)
    source["ttl_seconds"] = 1
    source["schema"] = compute_draft.SCHEMA


def publish_notice(manager, item):
    from . import compute_replace_work as work
    from .compute_fleet_look import change

    worker = item["handle"]
    note = ((manager.record(worker) or {}).get("compute") or {}).get("replacement_old") or {}
    if not note.get("renew_until_verified") or note.get("notice_digest"):
        return
    if note["id"] != item["id"]:
        raise BridgeError("The previous lease changed. Inspect compute list.", code="conflict")
    digest = work.remote(manager, note, worker, "notice", note["new"])

    def record(member):
        current = member.get("replacement_old") or {}
        if current.get("id") != note["id"] or current.get("new") != note["new"]:
            raise BridgeError("The handover record changed. Inspect compute list.", code="conflict")
        current["notice_digest"] = digest

    change(manager, worker, record)


def finish(manager, item):
    from .compute_fleet_look import change
    from .compute_replace_end import release_target, finish_target

    if manager.record(item["handle"]) is None:
        return finish_target(manager, item)

    def release(member):
        if (member.get("replacement_old") or {}).get("id") != item["id"]:
            raise BridgeError(
                "The original lease has no matching handover record. See both handles in dot_bridge compute list.",
                code="conflict",
            )
        member.pop("replacement_access", None)
        member.pop("replacement_retire", None)
        member.pop("replacement_door", None)

    change(manager, item["handle"], release)
    release_target(manager, item)


def due(row, now):
    from . import compute_lifecycle as life

    member = row["compute"]
    note = member.get("replacement_old")
    if not note or life.another_machine(member):
        return False
    if note.get("pending") or note.get("guard") and not note.get("announced"):
        return True
    return inspection_due(row, now)


def inspection_due(row, now):
    from . import compute_lifecycle as life

    member = row["compute"]
    note, grant = member["replacement_old"], member.get("grant")
    remaining = grant - life.service_time(now) if grant else 0
    final = note.get("renew_until_verified") is True and remaining <= 900
    return bool(
        grant
        and (not note.get("guard") or note.get("renew_until_verified") is True)
        and note.get("final_clean" if final else "clean") != grant
        and not life.is_kept(row, life.service_time(now))
        and 0 < remaining <= life.LAST_COPY_S
    )


def changed_finding(manager, note, worker, changed):
    from . import compute_replace_work as work

    text = "workspace changed: " + work.named_entries(changed)
    if not note.get("path_baseline"):
        return text
    try:
        details = work.remote(manager, note, worker, "changes", note.get("notice_digest") or "")
        paths, total = details["paths"], details["total"]
        if not isinstance(paths, list) or not 0 < len(paths) <= 5 or not all(isinstance(p, str) for p in paths):
            return text
        if type(total) is not int or total < len(paths):
            return text
    except (BridgeError, OSError, ValueError, KeyError, TypeError):
        return text
    text = "workspace changed: " + work.named_entries(paths)
    if total > len(paths):
        text += f" (all {total} paths in ~/.cache/dot-bridge/replace-{note['id']}/changed-paths.json)"
    return text


def other_finding(manager, worker, row, note):
    from . import compute_replace_left as left, compute_unsaved

    verified = left.has_copy(manager, note, through=row["compute"]["grant"])
    if note["files"] and not verified:
        return "no verified replacement disk with a grant beyond this one"
    outside = left.look(
        manager, worker, note.get("new") if verified else None, received=note.get("received_outside", ())
    )
    if outside["paths"] or outside["more"] or outside.get("stopped"):
        return "files that exist only there: " + left.named(outside)
    if not outside["complete"]:
        return "incomplete inspection"
    found = compute_unsaved.look(manager, row, list(note["files"]))
    if not found["complete"]:
        return "incomplete inspection"
    # Home content was compared above. A tracked deletion still counts as work.
    data = [d for d in found["data"] if not str(d.get("path")).startswith(outside["home"] + "/")]
    if found["repositories"] or data or found.get("unfinished_jobs"):
        return "additional work"
    return None


def check(manager, worker, row, note):
    from . import compute_replace_end as end, compute_replace_work as work, compute_writers
    from .compute_replace_finish import workspace_changes
    from .compute_record import quiet_deadline

    if quiet_deadline(row["compute"]) > compute_draft.service_time():
        return "visits paused"
    try:
        with compute_writers.activity(manager, worker, "inspection", exclusive=True):
            end.holdings(manager, row, note["files"], kept=True)
            finding = other_finding(manager, worker, row, note)
            if note.get("handover_manifest"):
                # Compare the source to its own receipt, as the end does: a refreshed Git index is no work there.
                # other_finding checked the surviving disk separately.
                changed, _, _ = workspace_changes(manager, note, worker, verified=True, after_handover=True)
                if changed:
                    names = "workspace changed: " + work.named_entries(changed)
                    return ". ".join(filter(None, (names, finding)))
            else:
                current = work.inventory(manager, note, worker)
                if current != note["files"]:
                    changed = sorted(
                        n for n in current.keys() | note["files"].keys() if current.get(n) != note["files"].get(n)
                    )
                    names = changed_finding(manager, note, worker, changed)
                    return ". ".join(filter(None, (names, finding)))
            if finding:
                return finding
            work.workspace_idle(manager, note, sessions=True)
    except BridgeError as exc:
        details = getattr(exc, "details", {})
        if exc.code == "replacement_unverified" and details.get("unencodable_paths"):
            return f"workspace names outside UTF-8 on {details['handle']}: {details['unencodable_paths']}"
        return {
            "job_runs": "running jobs",
            "lease_writer_active": "writers or sessions",
            "ssh_command_active": "writers or sessions",
            "unsaved_work": "additional work",
        }.get(exc.code, "incomplete inspection")
    except Exception:  # An unanswered inspection must preserve the disk.
        return "incomplete inspection"
    return None


def inspect_before_expiry(manager, worker, row, note, now):
    from .upstream import own_deadline, extend_deadline

    grant = row["compute"]["grant"]
    # A killed scan is itself an inconclusive scan. Persist the conservative
    # decision before contacting the guest, then retract it only on success.
    note.update(pending="guard", from_grant=grant, finding="interrupted inspection")
    manager._store(worker, row)
    left = grant - compute_draft.service_time(now)
    finding = "too little time to inspect"
    if left > 120:
        start = time.monotonic()
        try:
            with own_deadline(start + min(450, left - 120)):
                finding = check(manager, worker, row, note)
        finally:
            extend_deadline(time.monotonic() - start)
    if finding:
        note["finding"] = finding
    else:
        note["clean"] = grant
        if left <= 900:
            note["final_clean"] = grant
        for key in ("pending", "from_grant", "finding", "guard"):
            note.pop(key, None)
    manager._store(worker, row)


def timer(manager, worker, now):
    from . import events
    from .compute_fleet_look import change

    renewed = protect(manager, worker, now)
    member = (manager.record(worker) or {}).get("compute", {})
    note = member.get("replacement_old") or {}
    if note.get("guard") and not note.get("announced"):
        # Outside the lease locks. A crash after appending but before marking
        # delivery is recovered by the event journal's existing once key.
        if events._append(manager.home, "machine.replaced_has_changes", member["alias"], once=note["id"]):

            def delivered(current):
                if (current.get("replacement_old") or {}).get("id") == note["id"]:
                    current["replacement_old"]["announced"] = True

            change(manager, worker, delivered)
    return renewed


def protect(manager, worker, now):
    """The foreground command and an independent timer recover the same grant request."""
    from . import compute_lifecycle as life

    with compute_draft.side_lock(manager, worker, "replacement-grant"):
        row = manager.record(worker)
        if not row or row.get("state") != "running" or not due(row, now):
            return False
        member = compute_draft.local(manager, worker, row)
        note = member["replacement_old"]
        if note["handle"] != worker or life.another_machine(member) or manager._stop_request(worker).exists():
            raise BridgeError(
                "The previous lease changed. See both handles in dot_bridge compute list.", code="conflict"
            )
        if not note.get("pending"):
            if not inspection_due(row, now):
                return False
            inspect_before_expiry(manager, worker, row, note, now)
            if not note.get("pending"):
                return False
        reason = note["pending"]
        before = note["from_grant"]
        # Never repeat a successful dispatch just because the reply was lost.
        observed = life.grant_deadline(manager, row)
        if observed <= before:
            if observed <= life.service_time(now):
                raise BridgeError("The previous grant expired. Check compute list.", code="lease_expired")
            observed = life.resume_grant(manager, worker, row, observed, now)
        if observed <= before:
            raise BridgeError(
                "The service did not extend the previous lease. Inspect compute list.", code="short_grant"
            )
        compute_draft.local(manager, worker, row)
        member["grant"] = observed
        note[reason] = observed
        note["renewals"] = note.get("renewals", 0) + 1
        note["paid_seconds"] = note.get("paid_seconds", 0) + observed - before
        note.pop("pending")
        note.pop("from_grant")
        manager._store(worker, row)
        return True


def status(member):
    """Public fields only. The stored file manifest never appears in a listing."""
    from . import compute_lifecycle as life

    note = member.get("replacement_old")
    if not note:
        return {}
    name = compute_session.alias_of(member) or note["handle"]
    deadline = life.utc(member["grant"]) if member.get("grant") else None
    message = f"The machine before the replacement, ends at {deadline or 'an unconfirmed time'}, not renewed."
    kept = life.is_kept({"compute": member}, life.service_time())
    if note.get("renew_until_verified") is True:
        message = f"The previous machine {name} costs until its grant ends at {deadline or 'an unconfirmed time'}. An active timer renews it while work or its copy remains unverified."
    if kept:
        message = f"The machine before the replacement is kept. The current grant ends at {deadline}."
    elif note.get("pending"):
        message = f"The machine before the replacement, ends at {deadline}. One renewal is pending."
    elif note.get("guard") and note.get("renew_until_verified") is True:
        message = f"{name} still costs because of {note['finding']}. Its grant ends at {deadline}. An active timer checks again before each expiry."
    elif note.get("guard"):
        message += f" It was renewed once because of {note['finding']}."
    elif note.get("grace"):
        message += " It was renewed once for recovery time."
    renewals = note.get("renewals", 0)
    seconds = note.get("paid_seconds", 0)
    if note.get("grant") and member.get("grant"):
        extended = member["grant"] - note["grant"]
        if extended > seconds + 0.001:
            seconds, renewals = extended, None
    if seconds:
        count = "unknown" if renewals is None else str(renewals)
        message += f" Renewal count: {count}, adding {seconds / 3600:g} paid lease hours. Monetary price unavailable."
    if not kept:
        message += f" compute keep {name} keeps it,"
    message += f" compute down {name} ends it now."
    if note.get("new"):
        message = f"Work moved to dot_bridge compute ssh {note['new']}. " + message
    if note.get("finding") and note["finding"] not in message:
        message += " Last inspection: " + note["finding"] + "."
    return dict(
        old_expires_at=deadline,
        old_notice=message,
        old_finding=note.get("finding"),
        old_renewals=renewals,
        old_paid_seconds=seconds,
    )


def forecast(item, member, rows):
    from .compute_lifecycle import utc

    if member.get("replacement_old"):
        return status(member)["old_notice"]
    name = old_name(rows, item)
    deadline = utc(member["grant"]) if member.get("grant") else "the current grant expires"
    policy = (
        "With 30 minutes left, an active timer renews the previous lease at each expiry while work or its copy cannot be verified. It still costs."
        if item.get("renew_until_verified", "stage" not in item)
        else "With 30 minutes left, changes or an incomplete check trigger one extra renewal."
    )
    return (
        f"After handover two leases remain. The previous machine will hold its place as {name} until {deadline}. "
        f"Under 90 minutes remaining at handover gets one extension. {policy} An older timer may keep renewing until upgraded."
    )
