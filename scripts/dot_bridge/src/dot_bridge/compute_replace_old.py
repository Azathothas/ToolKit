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
