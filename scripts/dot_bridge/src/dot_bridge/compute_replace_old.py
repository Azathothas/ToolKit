# SPDX-License-Identifier: 0BSD
"""The previous disk remains an ordinary addressable lease with a bounded recovery window."""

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


def retain(rows, item, source):
    """Commit the manifest and stop normal renewal in the same write as both aliases."""
    source["alias"] = old_name(rows, item)
    source["replacement_old"] = dict(
        id=item["id"],
        handle=item["handle"],
        disk=item["disk"],
        files=item.get("files", {}),
        grant=source.get("grant"),
    )
    grant = source.get("grant")
    if grant is not None and grant - compute_draft.service_time() < 5400:
        source["replacement_old"].update(pending="grace", from_grant=grant)
    source.pop("keep", None)
    source.pop("quiet_until", None)
    source.pop("replacement_lifetime", None)
    source["ttl_seconds"] = 1
    source["schema"] = compute_draft.SCHEMA


def finish(manager, item):
    from .compute_fleet_look import change
    from .compute_replace_end import release_target, finish_target

    if manager.record(item["handle"]) is None:
        return finish_target(manager, item)

    def release(member):
        if (member.get("replacement_old") or {}).get("id") != item["id"]:
            raise BridgeError(
                "The original lease has no matching handover record. Inspect both handles with compute list.",
                code="conflict",
            )
        member.pop("replacement_access", None)
        member.pop("replacement_retire", None)
        member.pop("replacement_door", None)

    change(manager, item["handle"], release)
    release_target(manager, item)


def due(member):
    note = member.get("replacement_old")
    return bool(note and note.get("pending"))


def protect(manager, worker, now):
    """The foreground command and an independent timer recover the same grant request."""
    from . import compute_lifecycle as life

    with compute_draft.side_lock(manager, worker, "replacement-grant"):
        row = manager.record(worker)
        if not row or row.get("state") != "running" or not due(row["compute"]):
            return False
        member = compute_draft.local(manager, worker, row)
        note = member["replacement_old"]
        if note["handle"] != worker or life.another_machine(member) or manager._stop_request(worker).exists():
            raise BridgeError("The previous lease changed. Inspect both handles with compute list.", code="conflict")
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
        note.pop("pending")
        note.pop("from_grant")
        manager._store(worker, row)
        return True
