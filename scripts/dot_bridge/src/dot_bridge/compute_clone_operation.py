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
