# SPDX-License-Identifier: 0BSD
"""Recoverable fitness transitions for a JSON lease registry and a separate event journal."""

import json
from uuid import uuid4

from filelock import FileLock, Timeout

from . import events
from .fileio import atomic_replace, read_shared
from .sessions import _atomic_write_json


def directory(home):
    return events.journal(home, fitness=True).parent / "fitness-outbox"


def prepare(home, worker, member, change, at):
    """Under the lease-map lock, write the intent before publishing its ID in the lease state."""
    kind, subject, value = change
    ident = uuid4().hex
    item = dict(
        id=ident, handle=worker, kind=kind, subject=events._label(subject), at=at, value=events._fitness_fields(value)
    )
    _atomic_write_json(directory(home) / "prepare.json", item)
    member.setdefault("event_state", {})["fitness_commit"] = ident


def seal(home, rows):
    """Under the same map lock, publish committed intents and discard uncommitted preparations."""
    folder = directory(home)
    prepared = folder / "prepare.json"
    try:
        item = json.loads(read_shared(prepared))
    except FileNotFoundError:
        return False
    state = (rows.get(item["handle"], {}).get("compute") or {}).get("event_state") or {}
    if state.get("fitness_commit") != item["id"]:
        prepared.unlink()
        return False
    # Producers are serialized by the map lock. The sender only removes the oldest ready item.
    newest = max((p.name for p in folder.glob("*.ready")), default="")
    number = int(newest.split("-", 1)[0]) + 1 if newest else 1
    atomic_replace(prepared, folder / f"{number:020d}-{item['id']}.ready")
    return True


def recover(manager):
    """A routine visit also handles a process that exited before scheduling the writer."""
    folder = directory(manager.home)
    if not folder.exists():
        return
    if (folder / "prepare.json").exists():
        try:
            with manager.lock.acquire(timeout=0):
                seal(manager.home, manager._read_lease_map())
        except Timeout:
            return
    if next(folder.glob("*.ready"), None):
        notify(manager.home)


def notify(home):
    events._enqueue(deliver, (home,), {})


def deliver(home):
    folder = directory(home)
    try:
        with FileLock(str(folder / "sender.lock"), timeout=0):
            for path in sorted(folder.glob("*.ready")):
                item = json.loads(read_shared(path))
                # Finish the oldest receipt before appending anything else. A kill after append
                # therefore leaves either its stamp or the same once ID in the current journal.
                done = events._append(
                    home, item["kind"], item["subject"], item["value"], at=item["at"], once=item["id"]
                )
                if not done:
                    return
                path.unlink()
    except Timeout:
        pass  # Another process is draining this profile. The next visit checks for remaining work.
