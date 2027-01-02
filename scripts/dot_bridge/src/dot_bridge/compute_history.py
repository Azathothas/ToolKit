# SPDX-License-Identifier: 0BSD
"""Local lease history. Writers serialize with the lease map; its lifecycle never depends on history."""

import json
import re
import stat
import time
from pathlib import Path

from .compute_session import alias_of
from .errors import BridgeError, ValidationError, redact_text
from .fileio import _ensure_private_dir, atomic_write_bytes, read_shared_bytes

LIMIT = 5000
FIELDS = ("purpose", "rules", "guide")
SIZES = ("cpus", "memory_bytes", "disk_bytes", "disk_free_bytes")


def folder(home):
    return home / ".dot_bridge/env/history"


def linked_directory(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def selected(row):
    member = row.get("compute") if isinstance(row, dict) else None
    return isinstance(member, dict) and member.get("class") == "dot_draft"


def snapshot(row, *, stable=False):
    member = row["compute"]
    facts = member.get("machine") or {}
    options = member.get("guest_options") or {}
    size = options.get("size")
    if all(isinstance(facts.get(k), (float, int)) for k in SIZES[:3]):
        size = f"{facts['cpus']}v{round(facts['memory_bytes'] / 2**30)}g{round(facts['disk_bytes'] / 1e9)}d"
    return dict(
        kind="guest" if "guest_options" in member else "container",
        size=size,
        processor=facts.get("cpu_model"),
        started=row.get("create_at") or row.get("created"),
        assigned_to=member.get("assigned_to"),
        **{k: facts.get(k) for k in SIZES if not stable or k != "disk_free_bytes"},
        **{k: (member.get("notes") or {}).get(k) for k in FIELDS},
    )


def end_reason(row, rows):
    from .compute_draft import service_time
    from .compute_lifecycle import is_kept
    from .compute_maintenance import last_visit
    from .compute_machine import STALE_S

    member = row["compute"]
    successor = (member.get("replacement_old") or {}).get("new")
    receipt = member.get("replacement_retire")
    if receipt and not successor:
        successor = next(
            (k for k, v in rows.items() if (v.get("compute") or {}).get("replacement_receipt") == receipt), None
        )
    if successor:
        name = alias_of((rows.get(successor) or {}).get("compute"))
        return "replaced by " + (name or "another lease")
    if member.get("closing"):
        return "down requested"
    if row.get("state") == "starting" or (member.get("admission") == "incomplete" and not member.get("admitted_at")):
        return "never became ready"
    if member.get("service_ended"):
        grant = member.get("grant")
        last = last_visit(row)
        if grant and grant <= service_time() and (not last or service_time(last) + STALE_S < grant):
            if last and is_kept(row, grant):
                return "not renewed; no recorded timer visit before expiry"
            return "unknown"
        return "service ended the lease"
    if (member.get("event_state") or {}).get("lost"):
        return "lost"
    return "unknown"


def ledger_row(home, worker, row, prior, *, before=None, ended=False, rows=None, profile=None):
    from .slot_holders import profile_name

    names = dict.fromkeys(prior.get("names", ()))
    previous = (before or {}).get("compute") or {}
    for name in (alias_of(previous), alias_of(row["compute"])):
        if name:
            names.pop(name, None)
            names[name] = None
    record = dict(
        snapshot(row),
        profile=profile or prior.get("profile") or profile_name(home),
        handle=worker,
        names=list(names),
        ended=prior.get("ended") or time.time() if ended else None,
        reason=end_reason(row, rows or {}) if ended else None,
    )
    for k in (*SIZES, "processor", "size"):
        if record[k] is None:
            record[k] = prior.get(k)
    users = list(prior.get("users", []))
    for user in (previous.get("assigned_to"), record["assigned_to"]):
        if user and user not in users:
            users.append(user)
    record["users"] = users
    return record


def read_archive(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("not a regular file")
    return json.loads(read_shared_bytes(path))


def capture(home, worker, row, *, ended=False, rows=None, profile=None, before=None):
    """Called under the lease lock. A failed optional write cannot prevent release."""
    from .managed_usage import digest

    try:
        if not selected(row):
            return
        if (
            before
            and selected(before)
            and not ended
            and alias_of(before["compute"]) == alias_of(row["compute"])
            and snapshot(before, stable=True) == snapshot(row, stable=True)
        ):
            return
        directory = folder(home)
        if linked_directory(directory):
            return
        path = directory / (digest(worker) + ".json")
        try:
            prior = read_archive(path)
            if not isinstance(prior, dict) or prior.get("handle") != worker:
                return
        except FileNotFoundError:
            prior = {}
        record = ledger_row(home, worker, row, prior, before=before, ended=ended, rows=rows, profile=profile)
        record = public(record, home, ids=True)
        if record != prior:
            _ensure_private_dir(directory)
            atomic_write_bytes(path, json.dumps(record).encode(), private=True, require_private=True)
            if not prior:
                paths = [p for p in directory.glob("*.json") if re.fullmatch(r"[0-9a-f]{32}", p.stem)]
                if len(paths) > LIMIT:
                    for old in sorted(paths, key=lambda p: p.lstat().st_mtime_ns)[: len(paths) - LIMIT]:
                        try:
                            archived = read_archive(old)
                            if digest(archived["handle"]) != old.stem:
                                continue
                        except (OSError, ValueError, TypeError, KeyError, AttributeError):
                            continue
                        if old != path:
                            old.unlink()

    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, BridgeError):
        return


def seed_existing(manager, rows, stamp):
    """Fill missing archives after renewal dispatch. Recheck the snapshot across concurrent lease changes."""
    import os
    from .managed_usage import digest

    directory = folder(manager.home)
    try:
        for worker, original in rows.items():
            path = directory / (digest(worker) + ".json")
            if not selected(original) or path.exists():
                continue
            with manager.lock:
                current = manager.path.stat()
                if not os.path.samestat(current, stamp) or current.st_mtime_ns != stamp.st_mtime_ns:
                    rows = manager._read_lease_map()
                    stamp = current
                if not path.exists():
                    capture(manager.home, worker, rows.get(worker))
    except (OSError, BridgeError):
        return


def note(home, args):
    from . import machines
    from .compute_draft import state, other_build
    from .compute_session import resolve_handle
    from .env_access import Environments

    fields = {k: getattr(args, k) for k in FIELDS if getattr(args, k) is not None}
    if args.text is not None:
        if "purpose" in fields:
            raise ValidationError("Give the purpose once, as text or with --purpose.")
        fields["purpose"] = args.text
    if args.machine:

        def registered(rows):
            row = rows.get(args.name)
            if row is None or row.get("lease"):
                raise ValidationError("Choose a registered, non-leased machine from machine list.")
            return row

        if fields:

            def update(rows, _):
                row = registered(machines.ours(rows, home))
                saved = row.setdefault("notes", {})
                saved.update(fields)
                return saved

            saved = machines._change(home, update)
        else:
            saved = registered(machines.load(home)).get("notes", {})
    else:
        manager = Environments(home, None, None)
        worker = resolve_handle(manager, args.name)
        with state(manager, worker), manager.lock:
            row = manager.record(worker)
            if not selected(row) or other_build(row):
                raise ValidationError("Choose a compute lease managed by this profile.")
            resolve_handle(manager, args.name, records={worker: row})
            saved = row["compute"].setdefault("notes", {})
            if fields:
                saved.update(fields)
                manager._store(worker, row)
    return public(dict(name=args.name, **saved), home, False)


def clean(value, home, ids):
    from .compute_errors import _IPV4, _IPV6, printable

    value = redact_text(value)
    for path in (str(home.resolve()), str(Path.home())):
        value = value.replace(path, "[private]")
    value = re.sub(r"(?i)(?:/(?:home|Users)/|[A-Z]:[\\/]Users[\\/]|~/)\S+", "[private]", value)
    value = re.sub(r"(?:https?|ssh)://\S+|ssh-(?:rsa|ed25519)\s+\S+", "[private]", value)
    value = _IPV4.sub("[private]", _IPV6.sub("[private]", value))
    if not ids:
        value = re.sub(r"\benv[-_][\w-]+", "[lease]", value)
    return printable(value)


def public(row, home, ids):
    return {
        k: clean(v, home, ids) if isinstance(v, str) else [clean(t, home, ids) for t in v] if isinstance(v, list) else v
        for k, v in row.items()
        if k != "handle" or ids
    }


def history_rows(place, profile, current):
    import sys
    from .compute_lifecycle import timestamp, utc

    archived = {}
    directory = folder(place)
    entries = () if linked_directory(directory) else directory.glob("*.json")
    for path in entries:
        try:
            record = read_archive(path)
            if not isinstance(record, dict) or not isinstance(record.get("handle"), str):
                raise ValueError("invalid handle")
            for key in ("names", "users"):
                values = record.get(key, [] if key == "users" else None)
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    raise ValueError("invalid names")
            ended = record["ended"]
            if ended is not None:
                utc(ended)
            started = record["started"]
            if started is not None:
                if isinstance(started, str):
                    timestamp(started)
                else:
                    utc(started)
            archived[record["handle"]] = dict(record, active=False)
            if not record["ended"]:
                archived[record["handle"]]["reason"] = "unknown"
        except FileNotFoundError:
            continue
        except (BridgeError, KeyError, OSError, ValueError, OverflowError, TypeError) as exc:
            print(f"Skipped history file {path.name} ({type(exc).__name__}).", file=sys.stderr)
    for handle, live in current.items():
        if selected(live):
            row = ledger_row(place, handle, live, archived.get(handle, {}), profile=profile)
            archived[handle] = dict(row, active=True)
    return list(archived.values())


def inspect(home, args):
    from . import machines
    from .analytics import _parse_since_ts
    from .compute_lifecycle import timestamp, utc
    from .compute_top import homes
    from .env_access import Environments

    find = args.compute_action == "find"
    since = _parse_since_ts(getattr(args, "since", None))
    result = []
    for place, profile in homes(home).items():
        manager = Environments(place, None, None)
        rows = []
        if manager.path.exists() or folder(place).exists():
            with manager.lock:
                current = manager.records()
            rows = history_rows(place, profile, current)
        if find:
            for name, host in machines.load(place).items():
                if not host.get("lease"):
                    rows.append(
                        dict(
                            names=[name],
                            kind="machine",
                            active=True,
                            profile=profile,
                            ended=None,
                            processor=host.get("cpu_model"),
                            size=host.get("size"),
                            **{k: (host.get("notes") or {}).get(k) for k in FIELDS},
                        )
                    )
        for row in rows:
            if not find and args.name and args.name not in [*row["names"], row.get("handle")]:
                continue
            if since and row.get("ended") and row["ended"] < since.timestamp():
                continue
            shown = public(dict(row, profile=profile), place, args.show_ids)
            if find:
                body = " ".join(
                    str(shown.get(k) or "")
                    for k in ("names", "handle", *FIELDS, "profile", "processor", "size", "kind")
                ).casefold()
                if not all(w.casefold() in body for w in args.words):
                    continue
            for key in ("started", "ended"):
                if isinstance(row.get(key), (float, int)):
                    shown[key] = utc(row[key])
            result.append(shown)

    def order(row):
        at = row.get("ended") or row.get("started")
        return not row["active"], -timestamp(at) if at else 0

    result.sort(key=order)
    if args.as_json:
        print(json.dumps({"machines": result}, ensure_ascii=False))
    else:
        if getattr(args, "markdown", False):
            print("| Profile | Names | Started | Ended | Reason | Purpose |\n|---|---|---|---|---|---|")
        for r in result:
            cells = [
                r["profile"],
                " → ".join(r["names"]) or r.get("handle"),
                r.get("started"),
                r["ended"] or ("active" if r["active"] else "end time unknown"),
                r.get("reason"),
                r.get("purpose"),
            ]
            if getattr(args, "markdown", False):
                print("| " + " | ".join(str(c or "-").replace("|", "\\|") for c in cells) + " |")
            else:
                print("  ".join(str(c) for c in cells if c))
    return int(find and not result)
