# SPDX-License-Identifier: 0BSD
"""Drive a named clone with the durable candidate receipts used by replace."""

from . import compute_replace as replace
from . import compute_replace_candidates as candidates
from .errors import BridgeError


def require_spares(item):
    winner = item.get("winner")
    slots = item["candidates"]
    if winner and (
        len(item["names"]) != 4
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
            replace.reserve(manager, item)
            following = "complete" if item.get("outcome") else "admit"
        elif stage == "admit":
            candidates.admit(manager, item, save, say)
            following = "spares" if item.get("outcome") else "measure"
        elif stage == "measure":
            candidates.measure(manager, item)
            following = "spares"
        else:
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
        with end.exclusion(manager, item):
            if not committed(manager, item):
                tailnet.prepare(manager, item)
                save()
                end.handover(manager, item)
        item["stage"] = "publish"
        save()
    if item["stage"] == "publish":
        write_ssh_names(manager.home, manager.records)
        if not item.get("destination"):
            tailnet.move(manager, item, park=True)
            tailnet.move(manager, item, park=False)
            tailnet.verify(manager, item)
            end.confirm_group(manager, item, publish=True)
            if item.get("group"):
                end.withdraw(manager, item)
            end.release_target(manager, item)

            def finish(source):
                if source.get("replacement_retire") not in (None, item["id"]):
                    raise BridgeError("The source handover changed. Inspect compute list.", code="conflict")
                for key in ("replacement_retire", "replacement_access", "replacement_door"):
                    source.pop(key, None)
                source["schema"] = compute_draft.SCHEMA

            compute_fleet_look.change(manager, item["handle"], finish)
        item["stage"] = "complete"
        save()
