# SPDX-License-Identifier: 0BSD
"""Start a fresh lease from a confirmed deletion receipt without reading the old disk."""

from . import compute_fleet_look, compute_fleet_mark, compute_replace_candidates as candidates, compute_session
from .errors import BridgeError


LOSS = "The old disk was deleted. Files that were never copied, pushed or saved are lost."


def template(manager, handle):
    receipt = manager.released_status(handle) or {}
    if receipt.get("worker") == handle and receipt.get("status") == "released" and receipt.get("phase") == "deleted":
        return receipt.get("replacement_template")


def advance(manager, item, save, say):
    if item["stage"] == "complete":
        if item.get("winner") and not item.get("outcome"):
            handle = item["candidates"][item["winner"]]["handle"]
            current = (manager.record(handle) or {}).get("compute", {})
            if current.get("replacement_receipt") != item["id"]:
                raise BridgeError(
                    "The fresh replacement is no longer available. Inspect compute list.", code="no_active_record"
                )
        return
    source = item["released_machine"]
    if manager.record(item["handle"]) or template(manager, item["handle"]) != source:
        raise BridgeError("The source deletion receipt changed. Inspect compute list.", code="conflict")
    (name,) = item["names"]
    if item["stage"] != "publish":
        item["stage"] = "admit"
        save()
        candidates.admit(manager, item, save, say, source=source)
        if item.get("outcome"):
            item["stage"] = "complete"
            save()
            return
        item.update(stage="publish", winner=name)
        save()
    slot = item["candidates"][name]
    new = slot["handle"]

    def release(member):
        from .compute_job import disk_mark

        if (
            member.get("generation") != new
            or not slot.get("ready")
            or disk_mark(member)[1] != slot["disk"]
            or member.get("replacement_id") != item["id"]
            or compute_session.alias_of(member) != name
        ):
            raise BridgeError("The reserved replacement changed. Inspect compute list.", code="conflict")
        if member.get("replacement_receipt") == item["id"]:
            return
        if member.get("fleet") != item["id"]:
            raise BridgeError("The candidate reservation changed. Inspect compute list.", code="conflict")
        compute_fleet_mark.claim(member, "replacement of a deleted disk", name)
        member["replacement_receipt"] = item["id"]

    compute_fleet_look.change(manager, new, release)
    compute_session.write_ssh_names(manager.home, manager.records)
    item.update(stage="complete", detail=f"{LOSS} The fresh machine is {name}. Restore your saved work there.")
    save()
