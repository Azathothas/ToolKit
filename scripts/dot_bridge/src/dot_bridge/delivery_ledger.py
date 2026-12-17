# SPDX-License-Identifier: 0BSD
"""Per-member receipts in the generation's atomic worker record, protected by team.lock."""

from typing import NamedTuple

from .sessions import _utc_now_iso


def validate(row):
    for key, entry in row.get("deliveries", {}).items():
        generation, number, member = key.split(":")
        if (
            generation != row["id"]
            or int(number) < 1
            or str(int(number)) != number
            or member not in row["helpers"]
            or not isinstance(entry, dict)
        ):
            raise ValueError
        if not isinstance(entry["first_delivered_by"], str) or not (
            isinstance(entry["first_delivered_at"], str)
            or (entry["first_delivered_at"] is None and entry["first_delivered_by"] == "unknown")
        ):
            raise ValueError
        if ("claimed_by" in entry or "claimed_at" in entry) and (
            not isinstance(entry["claimed_by"], str) or not isinstance(entry["claimed_at"], str)
        ):
            raise ValueError
        if any(type(entry.get(k, False)) is not bool for k in ("pending", "interrupted")):
            raise ValueError
    for members in row.get("owner_delivered", {}).values():
        if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
            raise ValueError


def _key(row, number, member):
    return f"{row['id']}:{number}:{member}"


def _receipt(row, number, member):
    entry = row.get("deliveries", {}).get(_key(row, number, member))
    if entry is None and member in row.get("owner_delivered", {}).get(str(number), ()):
        # 0.1.4 saved no timestamp, and adoption may have replaced the original owner.
        return {"first_delivered_at": None, "first_delivered_by": "unknown"}
    return entry


class Cursor(NamedTuple):
    generation: str
    number: int
    member: str
    interrupted: bool


def cursor(row, turn, member):
    """An interruption and its recovered answer share a claim but need separate confirmations."""
    info = ((turn.get("settings") or {}).get("confirmed") or {}).get(member) or {}
    interrupted = info.get("status", turn["status"]) == "interrupted"
    return Cursor(row["id"], turn["turn"], member, interrupted)


def _needs_confirmation(entry, position):
    return entry is None or entry.get("pending") or (entry.get("interrupted") and not position.interrupted)


def confirmed(row, turn, member):
    return not _needs_confirmation(_receipt(row, turn["turn"], member), cursor(row, turn, member))


def summarize(page, states, fresh="first"):
    """A peer delivery takes precedence over a local reread in a mixed batch."""
    if "redelivered" in states:
        page["delivery"] = "redelivered"
    elif "reread" in states:
        page.update(delivery="reread", legacy_delivery="redelivered")
    else:
        page["delivery"] = fresh


def describe(row, number, targets, page, label, first=()):
    """An aggregate warns on any repeat. Its assignments carry the individual receipts."""
    entries = {m: e for m in targets if (e := _receipt(row, number, m))}
    if not entries:
        return
    for part in page.get("assignments", ()):
        member = part["name"]
        if member in entries:
            _annotate(part, entries[member], [] if member in first else [entries[member]], label)
    prior = [e for m, e in entries.items() if m not in first]
    earliest = min(prior or entries.values(), key=lambda e: e["first_delivered_at"] or "")
    _annotate(page, earliest, prior, label)
    if claims := [e for e in entries.values() if "claimed_by" in e]:
        claim = min(claims, key=lambda e: e["claimed_at"])
        page.update(claimed_by=claim["claimed_by"], claimed_at=claim["claimed_at"])


def _reread(entry, label):
    # A pending transport flush or a newly recovered answer still needs confirmation.
    return entry["first_delivered_by"] == label and not entry.get("pending") and not entry.get("interrupted")


def _annotate(page, entry, prior, label):
    summarize(page, ["reread" if _reread(e, label) else "redelivered" for e in prior])
    page.update(
        first_delivered_at=entry["first_delivered_at"],
        first_delivered_by=entry["first_delivered_by"],
    )
    if any(e.get("pending") for e in prior):
        page["delivery_pending"] = True
    if "claimed_by" in entry:
        page.update(claimed_by=entry["claimed_by"], claimed_at=entry["claimed_at"])


def blockers(pages):
    return [
        dict(name=member, claimed_by=entry["claimed_by"])
        for row, turn, targets, _ in pages
        for member in targets
        if (entry := _receipt(row, turn["turn"], member)) and "claimed_by" in entry
    ]


def reserve(row, positions, page, label, *, claim):
    """Publish before sending so two simultaneous readers cannot both advertise first.

    A pinned ack commits the entire claim before the reply. Losing that reply must never
    allow a second winner. Ordinary delivery stays pending until the transport flushes.
    """
    number = positions[0].number
    entries = {p.member: _receipt(row, number, p.member) for p in positions}
    if claim:
        claimed = sum(e is not None and "claimed_by" in e for e in entries.values())
        page["claimed"] = claimed == 0
        # A retry can confirm a lost reply without winning again. A mixed batch
        # must leave its unclaimed members available for individual collection.
        if 0 < claimed < len(entries):
            describe(row, number, entries, page, label)
            return None
    now = _utc_now_iso()
    ledger = row.setdefault("deliveries", {})
    pending = {}
    first = set()
    for position in positions:
        member = position.member
        entry = entries[member]
        key = _key(row, number, member)
        if entry is None:
            first.add(member)
            entry = {"first_delivered_at": now, "first_delivered_by": label, "pending": True}
            if position.interrupted:
                entry["interrupted"] = True
            ledger[key] = entry
        if page.get("claimed"):
            entry.update(claimed_by=label, claimed_at=now)
            ledger[key] = entry
        if _needs_confirmation(entry, position):
            pending[position] = (entry, member in first)
    describe(row, number, entries, page, label, first)
    return pending


def settle(row, pending, success):
    """Never undo a competing flush or a durable claim when rolling back a failed send."""
    changed = False
    ledger = row.setdefault("deliveries", {})
    for position, (snapshot, created) in pending.items():
        key = _key(row, position.number, position.member)
        entry = ledger.get(key)
        if success and _needs_confirmation(entry, position):
            receipt = ledger.setdefault(key, snapshot.copy())
            if position.interrupted and not receipt.get("interrupted"):
                continue
            receipt.pop("pending", None)
            if not position.interrupted:
                receipt.pop("interrupted", None)
            changed = True
        elif not success and created and entry == snapshot and "claimed_by" not in entry:
            del ledger[key]
            changed = True
    return changed
