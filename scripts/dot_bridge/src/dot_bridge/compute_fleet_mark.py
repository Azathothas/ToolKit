# SPDX-License-Identifier: 0BSD
"""The mark of a machine that `compute up --count` made and did not give out: `fleet` in the record of its lease.

Such a machine ends as soon as enough others are good. So nothing that chooses a machine by itself takes one, and list
and top say what it is. Whoever names it on purpose, to log in, start a job or copy a file, takes the mark away: then
it is an ordinary lease, and `--count` leaves it alone."""

from .errors import BridgeError

STATE = "spare, will be ended"
USED = "used by name"


def spare(member):
    """The list that a machine still belongs to, or None."""
    return (member or {}).get("fleet") if isinstance(member, dict) else None


def shown(member, condition):
    """The word for its state in a table. What is wrong with a machine is more important."""
    return STATE if spare(member) and condition == "running" else condition


def unmark(member, why):
    """Within one write of the record. The list still finds the machine and can say why it is not in it any more."""
    member["fleet_was"] = {"list": member.pop("fleet"), "why": why}
    member.pop("fleet_ending", None)


def claim(member, why, name):
    if member.get("fleet_ending"):
        raise BridgeError(
            f"{name} is a spare machine of compute up --count, and it ends now. Choose another one.", code="conflict"
        )
    unmark(member, why)


def open_replacement(manager, member):
    """The name whose open replacement needs this machine, or None. Its journal decides, so nothing stays shut for ever."""
    from .compute_replace_plan import Plan, unknown_receipt

    ident = member.get("replacement_id")
    if not ident or member.get("fleet") != ident:
        return None
    try:
        found = Plan.by_id(manager.path.parent, ident)
        if found is None:
            raise BridgeError(
                unknown_receipt(member.get("alias") or member.get("generation") or "this lease"), code="conflict"
            )
        data, item = found
        if data.get("finished") or item is None or item.get("stage") == "complete":
            return None
        from .compute_replace_work import source_lost

        if source_lost(manager, item):
            return None  # Nothing can go on with it, and what was copied can be the only copy.
        if item.get("operation") == "clone":
            from .compute_replace_plan import open_words

            raise BridgeError(open_words(data), code="replacement_pending")
        return item.get("alias") or item["handle"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BridgeError(
            unknown_receipt(member.get("alias") or member.get("generation") or "this lease"), code="conflict"
        ) from exc


def refuse_open_replacement(manager, member, name):
    """What is paid for a replacement must bear a person who looks at it by its name."""
    if source := open_replacement(manager, member):
        raise BridgeError(
            f"{name} belongs to the open replacement of {source}, so nobody else can use it yet. What there is to look at "
            f"or to correct is on {source}. dot_bridge compute replace {source} --yes goes on with it. "
            f"dot_bridge compute down {name} ends it.",
            code="conflict",
        )


def take(manager, leases, say=lambda text: None):
    """Somebody names these leases to use them. Refuses one whose end has begun."""
    from .compute_fleet_look import change
    from .compute_session import alias_of, resolve_handle

    for lease in leases:
        try:
            worker = resolve_handle(manager, lease)
            row = manager.record(worker)
        except BridgeError:
            continue  # The command itself says what is wrong with the name.
        if not row or not spare(row.get("compute")) or row.get("state") != "running":
            continue
        name = alias_of(row["compute"]) or worker

        def edit(member, name=name):
            if not spare(member):
                return  # Given out, or taken by somebody else, in this moment.
            refuse_open_replacement(manager, member, name)
            claim(member, USED, name)

        change(manager, worker, edit)
        say(f"{name} was a spare machine of compute up --count. You use it, so it is kept as an ordinary lease.")
