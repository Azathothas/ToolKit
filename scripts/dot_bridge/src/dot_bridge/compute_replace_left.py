# SPDX-License-Identifier: 0BSD
"""What stays only on the previous machine: files outside /workspace that changed since its lease began.

The other machine is asked for the same paths. Equal content is no loss, so what the setup made on both sides does not
count. A setup file with other content, for example a time in it, cannot be told from the user's own: it is named."""

import hashlib
import json
from pathlib import Path, PurePosixPath

from . import compute_fleet_look, compute_keys, replace_left
from .compute_errors import printable
from .errors import BridgeError
from .guest_kit.save_rules import OWN_HOME

CHUNK = 90_000  # Bytes of names in one command. Linux takes 128 KiB for one argument.
SHOWN = 12


def ask(manager, handle, verb, *args, limit=60):
    row = manager.record(handle)
    if not row:
        raise BridgeError("The other machine is gone.", code="replacement_unverified")
    script = Path(replace_left.__file__).read_text(encoding="utf-8")
    argv = ["/usr/bin/python3", "-IB", "-c", script, verb, *args]
    if "guest_options" in row["compute"]:  # A plain lease has no sudo.
        argv = ["sudo", "-n", "--", *argv]
    reply = compute_fleet_look.on_machine(manager, row, argv, limit)
    if reply.get("exit_code") != 0:
        raise BridgeError("The files outside /workspace could not be read.", code="replacement_unverified")
    return json.loads(reply["stdout"])


def chunks(names):
    part, size = [], 0
    for name in names:
        size += len(json.dumps(name)) + 2
        if part and size > CHUNK:
            yield part
            part, size = [], len(json.dumps(name)) + 2
        part.append(name)
    if part:
        yield part


def has_copy(manager, note, *, limit=60, through=None):
    """Whether the new machine still has the disk that took the copy of /workspace. It can end, or come back empty."""
    from . import compute_lifecycle
    from .compute_job import disk_mark

    row = manager.record(note["new"]) if note.get("new") else None
    member = (row or {}).get("compute") or {}
    kind, mark = disk_mark(member)
    if (
        not mark
        or mark != (note.get("new_disk") or mark)
        or row.get("state") != "running"
        or member.get("replaced")
        or member.get("replacement_receipt") != note["id"]
    ):
        return False
    # A service-side change can shorten or extend a grant without updating the local record.
    deadline = compute_lifecycle.service_time() if through is None else through
    if compute_lifecycle.grant_deadline(manager, row) <= deadline:
        return False
    # The record can be older than the last restart. Only the disk itself tells.
    path = "/etc/machine-id" if kind == "machine_id" else "/workspace/.dot-bridge-lease"
    reply = compute_fleet_look.on_machine(manager, row, ["cat", path], limit)
    return reply.get("exit_code") == 0 and reply["stdout"].strip() == mark


def own_keys(manager, *handles):
    """SHA-256 of the login keys that this PC made for these leases, as the machines have them. The start of a guest
    writes such a line without a comment, so only the PC can tell it from a key of the user."""
    made = [handle for handle in handles if handle and compute_keys.made(manager.home, handle)]
    return [hashlib.sha256(compute_keys.identity(manager.home, handle).encode()).hexdigest() for handle in made]


def look(manager, old, new=None, *, limit=60, received=()):
    """{"paths", "more", "complete", "home"}. Without `new` nothing is compared: every changed file is named."""
    options = {} if limit == 60 else {"limit": limit}
    # Both keys for both machines: a user can add the lines of one file to the other.
    own = json.dumps(own_keys(manager, old, new))
    seen = ask(manager, old, "list", old, json.dumps(OWN_HOME), own, **options)
    files = seen["files"]
    fingerprints = {
        name: hashlib.sha256(json.dumps([name, value]).encode()).hexdigest() for name, value in files.items()
    }
    received = set(received) if new else set()
    pending = [name for name in files if fingerprints[name] not in received]
    other = {}
    if new:
        for part in chunks(pending):
            other.update(ask(manager, new, "digests", json.dumps(part), own, **options))
    paths = [
        name
        for name in pending
        if not (value := files[name])
        or value in ("unreadable", "special")
        or value.startswith("size:")
        or other.get(name) != value
    ]
    unseen = set(paths)
    return dict(
        received=[fp for name, fp in fingerprints.items() if name not in unseen],
        # Keep paths and their contents out of the retirement record.
        fingerprints=[fingerprints[name] for name in paths],
        paths=paths,
        more=seen["more"],
        complete=seen["complete"],
        home=seen["home"],
        stopped=seen.get("stopped", []),
    )


def missing(manager, note, names):
    """Return source entries whose verified tree is no longer present on the retained winner."""
    from . import compute_replace_work as work

    if not names:
        return []
    found = work.inventory(manager, note, note["new"])
    return sorted(name for name in names if found.get(name) != note["files"][name])


def pack(manager, item, found):
    """One archive on the previous machine, for transfer with one copy command."""
    path = None
    for n, part in enumerate(chunks(found["paths"])):
        path = ask(manager, item["handle"], "archive", item["id"], json.dumps(part), "first" if n == 0 else "more")
        if path is None:
            return None
    return path


def short(found, limit=SHOWN):
    """Lines for people. A folder with many files is one line."""
    home, groups = found["home"], {}
    for name in found["paths"]:
        path = PurePosixPath(name)
        depth = len(PurePosixPath(home).parts) + 1 if path.is_relative_to(home) else 3
        groups.setdefault("/".join(path.parts[:depth]).replace("//", "/"), []).append(name)
    entries = [
        (f"stopped container {printable(name)}, with what was written in it", 1) for name in found.get("stopped", [])
    ]
    rest = found["more"]
    if limit < SHOWN:  # The retirement budget counts workspace and outside paths together.
        rest += max(0, len(entries) - 3)
        entries = entries[:3]
        limit += len(entries)
    for top, names in groups.items():
        if len(names) <= 3:
            entries.extend((name, 1) for name in names)
        else:
            entries.append((f"{top}/ ({len(names)} files)", len(names)))
    lines = ["~" + line[len(home) :] if line.startswith(home + "/") else line for line, _ in entries[:limit]]
    rest += sum(count for _, count in entries[limit:])
    return [printable(line) for line in lines] + ([f"and {rest} more"] if rest else [])


def named(found):
    lines = short(found)
    return ", ".join(lines[:4]) + (f" and {len(lines) - 4} more" if len(lines) > 4 else "")


def command(manager, old, new, path, home):
    from .compute_admission import prefix
    from .compute_copy import command_text

    if path is None:
        return command_text([*prefix(manager), "save", old])
    return command_text([*prefix(manager), "copy", f"{old}.dbr:{path}", f"{new}.dbr:{home}/left-on-{old}.tar"])
