# SPDX-License-Identifier: 0BSD
"""Recover the original setup, copy verified workspace entries, and recover a trial by its job request."""

import hashlib
import json
import re
import secrets
import shlex
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from . import compute_calls, compute_copy, compute_fleet_look, compute_job, replace_files, replace_repos
from .compute_admission import prefix
from .errors import BridgeError


def candidate(item):
    return item["candidates"][item["winner"]]["handle"]


def recorded_disk(manager, item, handle):
    row = manager.record(handle) or {}
    member = row.get("compute") or {}
    kind, mark = compute_job.disk_mark(member)
    old = handle == item["handle"]
    retained = not old and handle == item.get("new")
    if old:
        expected = item["disk"]
    elif retained:
        expected = item.get("new_disk")
    else:
        expected = item["candidates"][item["winner"]]["disk"]
    retirement = (member.get("saved_source") or {}).get("replacement") or {}
    closing_source = (
        old
        and row.get("state") == "cleanup_pending"
        and (
            member.get("replacement_retire") == item["id"]
            or retirement.get("retained") is True
            and retirement.get("id") == item["id"]
        )
    )
    if (
        member.get("generation") != handle
        or not expected
        or mark != expected
        or member.get("replaced")
        or row.get("state") != "running"
        and not closing_source
    ):
        raise BridgeError(
            "The recorded disk changed. See both leases in dot_bridge compute list.",
            code="replacement_disk_changed",
        )
    if retained and member.get("replacement_receipt") != item["id"]:
        raise BridgeError("The replacement receipt changed. Check compute list.", code="replacement_disk_changed")
    if (
        not old
        and not retained
        and (
            member.get("replacement_id") != item["id"]
            or item["id"] not in (member.get("fleet"), member.get("replacement_receipt"))
        )
    ):
        raise BridgeError(
            "The candidate is no longer reserved for this replacement. Inspect it with dot_bridge compute list.",
            code="conflict",
            details={"taken": bool(member.get("fleet_was"))},
        )
    return row, {kind: expected}


def source_lost(manager, item):
    """The machine to replace ended or lost its disk. What was copied can be the only copy then, so it goes to its user."""
    row = manager.record(item["handle"]) or {}
    member = row.get("compute") or {}
    return bool(
        row.get("state") != "running"
        or member.get("replaced")
        or item.get("disk")
        and compute_job.disk_mark(member)[1] != item["disk"]
    )


def source_name(item):
    return item.get("alias") or item["handle"]


def on_source(item, *names):
    """Where a person looks and corrects: always the source. The new machine belongs to the replacement."""
    from .compute_errors import printable

    name = source_name(item)
    places = " ".join(printable(shlex.quote("/workspace/" + n)) for n in names[:5]) or "/workspace"
    return f"Look on {name}: dot_bridge compute ssh {name} -- ls -la {places}"


def named_entries(names):
    paths = ["/workspace/" + name for name in names[:5]]
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join(path if path.isprintable() and "\\" not in path else json.dumps(path) for path in paths) + more


def go_on(item):
    if not item.get("winner"):
        return "Then repeat."
    new = item["winner"]
    return f"Then repeat: the new machine {new} is paid and waits. To give up: dot_bridge compute down {new} --yes"


def remote(manager, item, handle, verb, *args):
    from .compute_errors import printable

    row, expected = recorded_disk(manager, item, handle)
    if verb == "install" and len(args) == 3:
        from .compute_exchange import require_recovery

        require_recovery(manager, row)
    ((kind, mark),) = expected.items()
    script = Path(replace_files.__file__).read_text(encoding="utf-8")
    if verb in ("survey", "pack"):
        from . import copy_policy

        script = Path(copy_policy.__file__).read_text(encoding="utf-8") + "\n" + script
    if verb == "pack":
        from . import compute_clone_sparse

        script = Path(compute_clone_sparse.__file__).read_text(encoding="utf-8") + "\n" + script
    if verb == "repos":
        script = Path(replace_repos.__file__).read_text(encoding="utf-8") + "\n" + script
    argv = ["python3", "-IB", "-c", script, verb, item["id"], kind, mark, *args]
    if (
        isinstance(row, dict)
        and "guest_options" in row.get("compute", {})
        and verb
        in (
            "survey",
            "inventory",
            "recovered",
            "repos",
            "expect",
            "pack",
            "install",
            "release",
            "baseline",
            "changes",
            "retirement",
            "notice",
        )
    ):
        # Probe the actual guest. Without sudo, the ordinary survey names entries it cannot carry.
        argv = ["sh", "-c", 'if sudo -n -- true 2>/dev/null; then exec sudo -n -- "$@"; fi; exec "$@"', "sh", *argv]
    reply = compute_fleet_look.on_machine(manager, row, argv, 300)
    if reply.get("exit_code") == replace_files.NESTED_MOUNT:
        raise BridgeError(
            f"A mount or a redirect below /workspace can hide files, so nothing was moved. {on_source(item)}. "
            f"Take the mount away there. {go_on(item)}",
            code="replacement_unverified",
        )
    if reply.get("exit_code") == replace_files.CANNOT_MOVE:
        found = json.loads(reply["stdout"])
        raise BridgeError(
            f"{printable(found['path'])} on {source_name(item)} {printable(found['why'])}, which a copy cannot carry over. "
            f"Move it out of /workspace there or remove it. {go_on(item)}",
            code="replacement_unverified",
        )
    if reply.get("exit_code") == replace_files.DISPLACED_CHANGED:
        path = printable(json.loads(reply["stdout"]))
        raise BridgeError(
            f"The entry on {handle} changed during publication. Its displaced contents remain at {path}. "
            f"Keep {handle} to recover this entry.",
            code="replacement_unverified",
            details={"displaced_path": path},
        )
    if reply.get("exit_code") == replace_files.PUBLISH_REFUSED:
        reason = json.loads(reply["stdout"])
        why = {
            "EXDEV": "the entries are on different mounts",
            "ENOSPC": "the filesystem is full",
            "EDQUOT": "the disk quota is exhausted",
            "ENOSYS": "atomic rename is unavailable",
            "EOPNOTSUPP": "the filesystem does not support atomic rename",
            "ENOTSUP": "the filesystem does not support atomic rename",
            "EINVAL": "the filesystem refused the atomic rename flags",
        }.get(reason, "the filesystem refused atomic rename")
        raise BridgeError(
            f"The new machine {handle} could not publish /workspace/{printable(args[0])}: {why}. "
            f"The source remains on {item['handle']}. Inspect {handle} with dot_bridge compute status {handle}.",
            code="replacement_unverified",
        )
    if reply.get("exit_code") == replace_files.CHANGED:
        raise BridgeError(
            f"Files in /workspace of {source_name(item)} changed while they were read. {on_source(item, *args[:1])}. {go_on(item)}",
            code="saved_source_changed",
            details={"copy_again": True},
        )
    if verb == "notice" and reply.get("exit_code") != 0:
        raise BridgeError(
            f"The source notice for destination {args[0]} could not be confirmed. "
            f"Inspect /workspace/{replace_files.MOVE_NOTICE} on {handle}.",
            code="replacement_unverified",
        )
    if reply.get("exit_code") != 0:
        raise BridgeError(
            (
                f"/workspace of {source_name(item)} could not be read completely ({verb}). "
                if handle == item["handle"]
                else f"The new machine could not take over /workspace/{printable(args[0]) if args else ''} ({verb}). "
            )
            + f"The source is unchanged. {on_source(item, *args[:1] if verb in ('pack', 'install') else ())}. {go_on(item)}",
            code="replacement_unverified",
        )
    return json.loads(reply["stdout"])


def requested_setup(manager, item, data, timeout):
    target = candidate(item)
    _, expected = recorded_disk(manager, item, target)
    retry = {"retry_failed": True} if item.pop("setup_failed", False) else {}
    try:
        result = compute_job.setup(
            manager, target, item["requested_setup"]["name"], data, once_on=expected, timeout=timeout, **retry
        )
    except BridgeError as exc:
        raise BridgeError(
            f"Replacement setup stopped. The source keeps its name. {exc}", code=exc.code, details=exc.details
        ) from exc
    if result.get("exit_code") != 0:
        item["setup_failed"] = result.get("exit_code") is not None
        raise BridgeError(
            f"Replacement setup did not succeed ({result.get('exit_code', 'unconfirmed')}). The source keeps its name. Inspect the setup job and resume the replacement.",
            code="setup_failed",
        )


def setup(manager, item):
    digest = item.get("setup")
    if not digest:
        return
    target = candidate(item)
    prior = (manager.record(target) or {}).get("compute", {}).get("setup_requests", {}).get(digest, {})
    if prior.get("failed"):
        raise BridgeError(
            f"The original setup failed on this disk. Inspect it with dot_bridge compute job log {target} setup.",
            code="setup_failed",
            details={"next_argv": [*prefix(manager), "job", "log", target, "setup"]},
        )
    _, expected = recorded_disk(manager, item, target)
    original = remote(manager, item, item["handle"], "setup", digest)
    name = original.rpartition("/")[2]
    if not name or original != f"/workspace/.dot-bridge-setup/{digest}/{name}" or name in (".", ".."):
        raise BridgeError(
            "The original setup could not be identified. Inspect the source lease.", code="replacement_unverified"
        )
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "setup"
        _, code = compute_calls.pull(manager, item["handle"], original, str(path))
        if code:
            raise BridgeError("The original setup could not be read. Resume the replacement.", code="setup_unverified")
        data = compute_job.setup_script(path)
    if hashlib.sha256(data).hexdigest() != digest:
        raise BridgeError(
            "The original setup contents changed. Restore the original script before resuming.", code="setup_unverified"
        )
    before = inventory(manager, item, target) if not prior else None
    done = compute_job.setup(manager, target, name, data, once_on=expected)
    if done.get("reason") == "setup_superseded":
        raise BridgeError(done["detail"], code=done["reason"], details={"next_argv": done["next_argv"]})
    if done.get("exit_code") != 0:
        raise BridgeError(
            f"Setup has no successful exit. Inspect it with dot_bridge compute job log {target} setup.",
            code="setup_unverified",
            details={"next_argv": [*prefix(manager), "job", "log", target, "setup"]},
        )

    if before is not None:
        after = inventory(manager, item, target)
        item["setup_outputs"] = {name: value for name, value in after.items() if name not in before}


ADVICE = {
    "hard_link": "Group every hard link to {paths} under one workspace entry before retrying.",
    "machine_state": "Move {paths} outside the workspace before retrying.",
    "special": "Stop the program that made {paths} and remove it.",
    "bits": "Take the bits away: chmod a-s,-t {paths}",
    "lists": "Take the lists away: setfacl -b {paths}. For other attributes use setfattr -x.",
    "unreadable": "Make it readable: chmod u+rX {paths}",
    "fixed": "Make it writable: chmod u+w {paths}",
}


GB = 10**9
SYSTEM = 5 * GB  # What a new machine has on its disk before the copy: 3 GB on a guest, less on a plain one (measured).


def room(found):
    """None, or why the copy cannot fit. The new machine has a disk of the same size. An entry lies there as an archive and
    unpacked, and once more if it changes on the source meanwhile. On the source only the archive is added."""
    if "disk" not in found:
        return None
    (name, largest), (total, free) = found["largest"], found["disk"]
    free = found.get("archive_free", free)
    need = found["size"] + 2 * largest + SYSTEM
    if need <= total and largest <= free:
        return None
    where = f"needs {need / GB:g} GB, and the new machine has {total / GB:g} GB" if need > total else ""
    where = where or f"needs {largest / GB:g} GB for an archive on this machine, and {free / GB:g} GB are free"
    return (
        f"/workspace is too large for this replacement. It has {found['size'] / GB:g} GB, and {name} in it has "
        f"{largest / GB:g} GB. The copy {where}. Move large files out of it or divide that folder. Nothing was leased."
    )


def movable(manager, item):
    """None, or what in the workspace a copy cannot bring over: {"count", "first", "lines"}, in words for everybody."""
    from .compute_errors import printable

    worker = item["handle"]
    found = remote(manager, item, worker, "survey")
    if not item.get("winner") and (text := room(found)):  # Later the disks themselves decide.
        raise BridgeError(
            text, code="replacement_unverified", details={"unmovable": dict(count=0, first=text, lines=[])}
        )
    if not item.get("end_old") and found.get("writable_root") is False:
        path = "/workspace/" + replace_files.MOVE_NOTICE
        return dict(
            count=1, first=f"The source cannot create {path}", lines=["Make /workspace writable before retrying."]
        )
    if found.get("external_links"):
        item["external_links"] = found["external_links"]
    else:
        item.pop("external_links", None)
    if not found["count"]:
        return None
    entries, owner = found["entries"], found["owner"]
    lines = [f"{printable(e['path'])} {printable(e['why'])}" for e in entries[:8]]
    if (more := found["listed"] - len(lines)) > 0:
        lines.append(f"and {more} more")

    def paths(names):
        return " ".join(printable(shlex.quote(name)) for name in names[:5]) + (" ..." if len(names) > 5 else "")

    foreign = [e["path"] for e in entries if "owner" in e["kinds"]]
    service = found["services"]
    if foreign or service:
        lines.append(f"The new machine makes every file for {owner}. It cannot give one to somebody else.")
    if service:
        lines.append(
            f"A program in a container needs {paths(service)} as it is, for example a database. With another owner it "
            "would not start any more. Save the data with its own tool, such as pg_dump, or keep it in a volume of the "
            "container. Then stop the container and move the folder out of /workspace."
        )
    if foreign:
        if "guest_options" in (manager.record(worker) or {}).get("compute", {}):  # Only a guest has sudo.
            few = found["listed"] <= len(entries) and len(foreign) <= 5 or not found["tops"]
            # -R goes on into every folder, so none with the data of a service below it is named here.
            whole = not found["services_left"]
            safe = [
                name
                for name in (foreign if few or service else found["tops"])
                if whole and not any(place.startswith(name + "/") for place in service)
            ]
            if safe:  # -h: a link itself changes, never the file that it points to.
                lines.append(f"If no container needs that owner: sudo chown -hR {owner} {paths(safe)}")
        else:
            lines.append(
                "This machine has no sudo. Copy the folder under another name, then let the container that made it remove it."
            )
    for kind, text in ADVICE.items():
        if names := [e["path"] for e in entries if kind in e["kinds"]]:
            lines.append(text.format(paths=paths(names)))
    return dict(count=found["count"], first=lines[0], lines=lines)


def require_movable(manager, item):
    if not (found := movable(manager, item)):
        return
    many = "1 entry" if found["count"] == 1 else f"{found['count']} entries"
    text = f"{many} in /workspace cannot be moved as they are. {found['first'][:200]}. "
    if item.get("winner"):
        name = item["winner"]
        text += (
            f"Nothing on the source was changed. The new machine {name} waits for the same command and costs until then. "
            f"dot_bridge compute down {name} --yes ends it and gives up."
        )
    else:
        text += "Nothing was leased."
    raise BridgeError(text, code="replacement_unverified", details={"unmovable": found})


def inventory(manager, item, worker, names=()):
    if worker != item["handle"] and item.get("trial_additions"):
        found = remote(manager, item, worker, "recovered", *item["trial_additions"])
    elif (
        worker == item["handle"]
        and item.get("stage") == "handover"
        and not item.get("end_old")
        and item.get("renew_until_verified")
        and not names
    ):
        baseline = remote(manager, item, worker, "baseline", item.get("notice_digest") or "", "receipt")
        found = baseline["files"]
        item["handover_manifest"] = baseline["manifest"]
        item["path_baseline"] = True
    else:
        found = remote(manager, item, worker, "inventory", *names)
    return checked_inventory(item, worker, found, names)


def require_encodable_names(names, worker, *, accessible):
    if invalid := [name for name in names if re.search(r"[\ud800-\udfff]", name)]:
        paths = named_entries(sorted(invalid))
        next_step = (
            f"Inspect them with dot_bridge compute ssh {worker} -- ls -lab /workspace."
            if accessible
            else f"Inspect the reserved candidate with dot_bridge compute status {worker}."
        )
        raise BridgeError(
            f"These names on {worker} are not valid UTF-8: {paths}. {next_step}",
            code="replacement_unverified",
            details={"unencodable_paths": paths, "handle": worker},
        )


def checked_inventory(item, worker, found, names=()):
    if not isinstance(found, dict) or not all(
        isinstance(name, str)
        and name not in ("", ".", "..")
        and "/" not in name
        and "\0" not in name
        and isinstance(value, str)
        and re.fullmatch("[a-f0-9]{64}", value)
        for name, value in found.items()
    ):
        raise BridgeError(
            f"The inventory of /workspace could not be read. {on_source(item)}. {go_on(item)}",
            code="replacement_unverified",
        )
    require_encodable_names(found, worker, accessible=worker == item["handle"] or item.get("new") == worker)
    marker = replace_files.MOVE_NOTICE
    if worker == item["handle"] and marker in found:
        if found[marker] == item.get("notice_digest"):
            del found[marker]
        elif item.get("stage") in ("reserve", "handover") and not item.get("end_old"):
            raise BridgeError(
                f"The source already contains /workspace/{marker}. Move that entry to another name before retrying.",
                code="conflict",
            )
    return {n: d for n, d in found.items() if not names or n in names}


def copy(manager, item, save, *, remaining=False):
    old, new = item["handle"], candidate(item)
    require_movable(manager, item)  # Once more: a container can have made a file since the first look.
    first = set(item.get("inputs") or [])
    if first:
        first.add(item["trial"].split("/")[0])
    selected = sorted(first) if not remaining and not item.get("requested_setup") else []
    current = inventory(manager, item, old, selected)
    dest = inventory(manager, item, new, selected)
    if first - current.keys():
        raise BridgeError(
            "A trial input is missing on the source. Restore it before resuming.", code="trial_unverified"
        )
    if "outputs" in current and "outputs" in dest and dest["outputs"] != current["outputs"]:
        if remote(manager, item, new, "empty_outputs") is True:
            del dest["outputs"]
    # The source can change between the trial and the remaining copy. Re-run the trial on its revised inputs.
    tested = item.get("trial_inputs", {})
    if item.get("trial") and not first and item.get("trial_receipt"):
        tested = item.get("files", {})
    if tested and (
        any(current.get(n) != d for n, d in tested.items()) or not first and tested.keys() != current.keys()
    ):
        if remaining:
            raise BridgeError(
                "Trial inputs changed. Repeat the copy.", code="saved_source_changed", details={"copy_again": True}
            )
        item["trial_id"] = secrets.token_hex(16)
        for key in ("trial_inputs", "trial_receipt", "trial_outputs"):
            item.pop(key, None)
        save()
    came = {**item.get("files", {}), **item.get("copied", {})}
    differs = [name for name, value in current.items() if name in dest and dest[name] != value]
    gone = [name for name in dest if name in came and name not in current]
    if (
        gone and not current.keys() & came.keys()
    ):  # The source answers and has lost its files: this can be the only copy.
        raise BridgeError(
            f"/workspace of {source_name(item)} has nothing any more of what was copied, so nothing was taken away on the new "
            f"machine, which can have the only copy now. {on_source(item)}. If that is what you want, put one of the old entries "
            f"back. {item['winner']} keeps its copy until dot_bridge compute down {item['winner']} --yes.",
            code="saved_source_changed",
        )
    exchange = {}
    if differs:
        from .compute_fleet_end import holdings

        seen, why = holdings(manager, manager.record(new))
        if seen and not why and not seen["containers"] and not seen["missed"]:
            exchange = {
                name: dest[name]
                for name in differs
                if dest[name] in (came.get(name), item.get("files", {}).get(name))
                or name not in came
                and not item.get("trial_receipt")
                and dest[name] == item.get("setup_outputs", {}).get(name)
            }
    other = [name for name in current if name in dest and dest[name] != current[name] and name not in exchange]
    if other:
        raise BridgeError(
            f"Workspace conflict: the new machine already has {named_entries(other)} with other content, from its setup or "
            f"from an earlier copy. Nothing was overwritten. {on_source(item, *other)}. Rename it there. {go_on(item)}",
            code="replacement_conflict",
        )
    receipt = "trial_inputs" if selected else "files"
    known = item.get(receipt, current)
    begun = item.get("transferring")
    if begun in known and known[begun] != current.get(begun):
        for worker in (old, new):
            try:
                remote(manager, item, worker, "release", begun, known[begun])
            except BridgeError as exc:
                if exc.details.get("displaced_path"):
                    raise
                # An unverified archive stays on disk. A later copy uses a different digest.
        item.pop("transferring")
    item[receipt] = current
    if first and item.get("requested_setup"):
        item["trial_inputs"] = {name: current[name] for name in first}
    save()
    started = time.monotonic()
    # Complete the recorded publication before another entry can take its receipt.
    order = current
    if (pending := item.get("transferring")) in current:
        order = [pending, *(name for name in current if name != pending)]
    for name in order:
        value = current[name]
        if name not in dest or name in exchange:
            item["transferring"] = name
            save()
            left = remote(manager, item, old, "pack", name, value)
            right = remote(manager, item, new, "stage", name, value)
            suffix = f"/.cache/dot-bridge/replace-{item['id']}/{value}.tar"
            if not all(
                isinstance(p, str) and p.startswith("/") and p.endswith(suffix) and ".." not in p.split("/")
                for p in (left, right)
            ):
                raise BridgeError(
                    "The place of the archive on a machine was not valid. Nothing was moved. Repeat the command.",
                    code="replacement_unverified",
                )
            _, code = compute_copy.command(
                manager,
                SimpleNamespace(
                    source=f"{old}.dbr:{left}",
                    destination=f"{new}.dbr:{right}",
                    streams=None,
                    via=None,
                    as_json=True,
                    replacement_copy=(new, item["id"]),
                ),
            )
            if code == 130:
                raise KeyboardInterrupt
            if code:
                raise BridgeError(
                    "The transfer did not finish. Resume the replacement to continue the copy.",
                    code="replacement_copy_incomplete",
                )
            remote(manager, item, new, "install", name, value, *([exchange[name]] if name in exchange else []))
        if item.get("transferring") == name:
            for worker in (old, new):
                remote(manager, item, worker, "release", name, value)
            item.pop("transferring")
        item.setdefault("copied", {})[name] = value
        save()
    item["copy_seconds"] = round(item.get("copy_seconds", 0) + time.monotonic() - started, 2)


def workspace_idle(manager, item, *, sessions=True):
    from . import replace_writers

    worker = item["handle"]
    row, _ = recorded_disk(manager, item, worker)
    script = Path(replace_writers.__file__).read_text(encoding="utf8")
    argv = ["/usr/bin/python3", "-IB", "-c", script]
    first = [*argv, "sessions"] if sessions else argv
    # Only a guest has sudo. Without it the service answers with an error of its own that explains nothing.
    again = [["sudo", "-n", "--", *argv]] if "guest_options" in row["compute"] else []
    for command in (first, *again):
        reply = compute_fleet_look.on_machine(manager, row, command, 25)
        if reply.get("exit_code") != 0:
            break
        found = json.loads(reply["stdout"])
        if sessions and command is first and found.get("sessions") is not False:
            raise BridgeError(
                "Terminal work may still be running. Save and close active terminal programs before retrying.",
                code="lease_writer_active",
            )
        pids = found.get("pids")
        if not isinstance(pids, list) or not all(type(pid) is int and 0 < pid < 2**31 for pid in pids):
            break
        if pids:
            names = ",".join(map(str, pids))
            raise BridgeError(
                f"Workspace writes may still be pending in process {names}. The source stays open.",
                code="lease_writer_active",
                details={"next_argv": [*prefix(manager), "ssh", worker, "--", "ps", "-p", names, "-o", "pid,comm"]},
            )
        if found.get("complete") is True:
            return
        if found.get("complete") is not False:
            break
    raise BridgeError("Open workspace writers could not be inspected. The source stays open.", code="unsaved_unknown")


def verify(manager, item):
    old, new = item["handle"], candidate(item)
    before = item["files"]
    other = inventory(manager, item, new)
    if differs := [n for n, d in before.items() if other.get(n) != d]:
        raise BridgeError(
            f"{named_entries(differs)} on the new machine differs from what was copied. The source is unchanged. {go_on(item)}",
            code="saved_source_changed",
        )
    repos = remote(manager, item, old, "repos")
    recovered = remote(manager, item, new, "repos")
    if (
        not isinstance(repos, dict)
        or not isinstance(recovered, dict)
        or any(
            not isinstance(d, str) or not re.fullmatch("[a-f0-9]{64}", d) or recovered.get(n) != d
            for n, d in repos.items()
        )
    ):
        raise BridgeError(
            f"The Git repositories could not be verified. Run git fsck in them on {source_name(item)}. {go_on(item)}",
            code="replacement_unverified",
        )
    for path, expected in item.get("trial_outputs", {}).items():
        if remote(manager, item, new, "expect", path) != expected:
            raise BridgeError(
                "A required trial output changed after verification. Inspect the candidate.", code="trial_unverified"
            )
    if (now := inventory(manager, item, old)) != before:
        late = sorted(n for n in now.keys() | before.keys() if now.get(n) != before.get(n))
        raise BridgeError(
            f"{named_entries(late)} on {source_name(item)} changed after the copy, so nothing was handed over. "
            f"The same command copies that again and goes on. Stop what writes there before. {on_source(item, *late)}. "
            f"To give up instead: dot_bridge compute down {item['winner']} --yes",
            code="saved_source_changed",
            details={"copy_again": True},
        )

    from . import compute_lifecycle

    winner = manager.record(new)
    if not winner or winner.get("state") != "running":
        raise BridgeError(
            "The selected machine is no longer running. Check compute list.", code="replacement_disk_changed"
        )
    if compute_lifecycle.grant_deadline(manager, winner) <= compute_lifecycle.service_time():
        raise BridgeError(
            "The selected machine's grant expired. The source was kept. Check compute list.", code="lease_expired"
        )


def trial(manager, item):
    target = candidate(item)
    _, expected = recorded_disk(manager, item, target)
    program = item.get("trial")
    if program:
        request = item["trial_id"]
        jobs, code = compute_job.ask(manager, target, "list")
        if code:
            raise BridgeError("Trial receipts could not be read. Resume the replacement.", code="trial_unverified")
        job = next((j for j in jobs["jobs"] if j.get("request_id") == request), None)
        if job is None:
            name = "trial-" + request[:12]
            job, code = compute_job.ask(
                manager,
                target,
                "start",
                name=name,
                argv=["/workspace/" + program],
                request_id=request,
                expected_disk=expected,
                require_disk=True,
            )
            if code or job.get("request_id") != request:
                raise BridgeError(
                    f"Trial start is unconfirmed. Inspect it with dot_bridge compute job list {target}.",
                    code="trial_unverified",
                    details={"next_argv": [*prefix(manager), "job", "list", target]},
                )
        done, code = compute_job.follow(manager, target, job["name"], job_id=job["id"])
        if code or not done or compute_job.code_of(done):
            raise BridgeError(
                f"The trial has no successful exit. Inspect it with dot_bridge compute job log {target} {job['name']}.",
                code="trial_failed",
                details={"next_argv": [*prefix(manager), "job", "log", target, job["name"]]},
            )
        item["trial_receipt"] = {"id": job["id"], "exit_code": 0}
    elif not compute_fleet_look.check(manager, target, [])["ok"]:
        raise BridgeError(
            f"The candidate failed its login and tools check. Inspect it with dot_bridge compute check {target}.",
            code="trial_failed",
        )
    for path in item.get("expect", []):
        required = remote(manager, item, target, "expect", path)
        if not isinstance(required, str) or not re.fullmatch("[a-f0-9]{64}", required):
            raise BridgeError("The expected trial output could not be verified.", code="trial_unverified")
        item.setdefault("trial_outputs", {})[path] = required
        if "/" in path:
            missing = remote(manager, item, item["handle"], "missing", path)
            if missing is not None:
                if (
                    not isinstance(missing, str)
                    or not missing
                    or not (path == missing or path.startswith(missing + "/"))
                ):
                    raise BridgeError("Invalid source evidence for a trial output.", code="trial_unverified")
                additions = item.setdefault("trial_additions", [])
                if missing not in additions:
                    additions.append(missing)
