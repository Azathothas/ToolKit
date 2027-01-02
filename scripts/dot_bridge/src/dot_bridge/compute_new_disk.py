# SPDX-License-Identifier: 0BSD
"""Exit 79: a command named a machine that came back with a new disk, or it is about all machines and one of them did.

The commands themselves say it in their own ways and forget it easily. This looks at the records of the machines that
the command line names, so a new command is right without a line of its own."""

from contextlib import suppress

from .errors import BridgeError

EXIT = 79
# They work with files or programs of the machine, so on a new disk there is nothing for them to do.
REFUSES = {"apply", "copy", "grow", "guest", "measure", "quiet", "repair", "unsaved"}
# Without a name they are about every machine of the profile that has something of this kind.
ALL = {"check": None, "unsaved": None, "job": None, "share": "shares", "group": "group"}
# Their end is the way out of this state, or a client reads their exit code (README, "Connections").
APART = {"down", "reap", "proxy", "known-host", "ssh-config", "autostart", "connections", "assign"}


def named(args):
    """The machines on the command line, as the user wrote them."""
    words = [getattr(args, name, None) for name in ("handle", "lease", "resume")]
    words += [*(getattr(args, "more_handles", None) or ()), *(getattr(args, "leases", None) or ())]
    if args.compute_action == "copy":
        ends = (args.source, args.destination, *(args.copy_to or ()))
        words = [end.partition(":")[0] for end in ends if isinstance(end, str) and ":" in end and "//" not in end]
    return [word for word in words if isinstance(word, str) and word]


def met(manager, args):
    """({name: NewDisk} for the machines of this command with a new disk, whether it has no other machine)."""
    from .compute_session import NewDisk, alias_of, has_new_disk, resolve_handle

    action = args.compute_action
    if action in APART:
        return {}, False
    found, others = {}, False
    with suppress(BridgeError, OSError, ValueError):
        rows = manager.records(errors={})
        names = named(args)
        chosen = {}
        for name in names:
            with suppress(BridgeError):
                chosen[resolve_handle(manager, name)] = name
        if not names and action in ALL:
            chosen = {handle: None for handle, row in rows.items() if row.get("state") == "running"}
        for handle, name in chosen.items():
            member = (rows.get(handle) or {}).get("compute")
            if not isinstance(member, dict) or not names and ALL[action] and not member.get(ALL[action]):
                continue
            if has_new_disk(member):
                found[name or alias_of(member) or handle] = NewDisk.of(member)
            else:
                others = True
    return found, bool(found) and not others


def before(manager, args):
    """What the command meets, for `after`. Raises NewDisk for a command that could only fail or do harm there."""
    found, only = met(manager, args)
    if only and args.compute_action in REFUSES:
        raise next(iter(found.values()))
    return found


def after(found, report, code, say):
    """The exit code, and one line for each machine whose new disk the report does not tell."""
    if not found:
        return code
    text = str(report)
    if "NEW DISK" not in text:
        for name, disk in found.items():
            say(f"{name}: {disk}")
    return EXIT
