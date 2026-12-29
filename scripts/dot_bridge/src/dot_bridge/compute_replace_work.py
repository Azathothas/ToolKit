# SPDX-License-Identifier: 0BSD
"""Recover the original setup, copy verified workspace entries, and recover a trial by its job request."""

import hashlib
import json
import re
import shlex
import tempfile
import time
from contextlib import suppress
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from . import compute_calls, compute_copy, compute_fleet_look, compute_job, replace_files
from .compute_admission import prefix
from .errors import BridgeError


def candidate(item):
    return item["candidates"][item["winner"]]["handle"]


def recorded_disk(manager, item, handle):
    row = manager.record(handle) or {}
    member = row.get("compute") or {}
    kind, mark = compute_job.disk_mark(member)
    old = handle == item["handle"]
    expected = item["disk"] if old else item["candidates"][item["winner"]]["disk"]
    if (
        member.get("generation") != handle
        or not expected
        or mark != expected
        or member.get("replaced")
        or row.get("state") != "running"
        and not (old and member.get("replacement_retire") == item["id"])
    ):
        raise BridgeError(
            "The recorded disk changed. See both leases in dot_bridge compute list.",
            code="replacement_disk_changed",
        )
    if not old and (
        member.get("replacement_id") != item["id"]
        or item["id"] not in (member.get("fleet"), member.get("replacement_receipt"))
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
    from .compute_errors import printable

    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join("/workspace/" + printable(n) for n in names[:5]) + more


def go_on(item):
    if not item.get("winner"):
        return "Then repeat."
    new = item["winner"]
    return f"Then repeat: the new machine {new} is paid and waits. To give up: dot_bridge compute down {new} --yes"


def remote(manager, item, handle, verb, *args):
    from .compute_errors import printable

    row, expected = recorded_disk(manager, item, handle)
    ((kind, mark),) = expected.items()
    script = Path(replace_files.__file__).read_text(encoding="utf-8")
    argv = ["python3", "-IB", "-c", script, verb, item["id"], kind, mark, *args]
    if verb in ("aside", "forget", "back") and "guest_options" in row["compute"]:
        argv = ["sudo", "-n", "--", *argv]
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
    if reply.get("exit_code") == replace_files.CHANGED:
        raise BridgeError(
            f"Files in /workspace of {source_name(item)} changed while they were read. {on_source(item, *args[:1])}. {go_on(item)}",
            code="saved_source_changed",
            details={"copy_again": True},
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
    done = compute_job.setup(manager, target, name, data, once_on=expected)
    if done.get("exit_code") != 0:
        raise BridgeError(
            f"Setup has no successful exit. Inspect it with dot_bridge compute job log {target} setup.",
            code="setup_unverified",
            details={"next_argv": [*prefix(manager), "job", "log", target, "setup"]},
        )


ADVICE = {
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
    need = found["size"] + 2 * largest + SYSTEM
    if need <= total and largest <= free:
        return None
    where = f"needs {need / GB:.0f} GB, and the new machine has {total / GB:.0f} GB" if need > total else ""
    where = where or f"needs {largest / GB:.0f} GB more on this machine for an archive, and {free / GB:.0f} GB are free"
    return (
        f"/workspace is too large for this replacement. It has {found['size'] / GB:.0f} GB, and {name} in it has "
        f"{largest / GB:.0f} GB. The copy {where}. Move large files out of it or divide that folder. Nothing was leased."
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
    else:
        found = remote(manager, item, worker, "inventory", *names)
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
    if any(re.search(r"[\ud800-\udfff]", name) for name in found):
        raise BridgeError(
            f"A name directly in /workspace is not valid UTF-8. {on_source(item)}. Rename it there. {go_on(item)}",
            code="replacement_unverified",
        )
    return {n: d for n, d in found.items() if not names or n in names}


def set_aside(manager, item, names, *, own=False, delete=False):
    """The names among these whose entry the setup or the image of the new machine made, moved out of the way there.

    Nobody can log in to that machine while the replacement is open, so no user made them. The source ran the same setup
    and brings the entry with the work in it. What a program uses is never moved. `own`: the names are earlier copies of
    this replacement, compared and unchanged since. `delete`: the source was just seen with something newer, and the
    entry goes when that has arrived. Everything else is only moved to the private folder of the replacement there."""
    from .compute_fleet_end import holdings

    new = candidate(item)
    if not names or not own and item.get("trial_receipt"):
        return []
    seen, why = holdings(manager, manager.record(new))
    if why or not seen or seen["containers"] or seen["missed"]:
        return []  # A container could use the folder and go on with the one that was moved.
    remote(manager, item, new, "stage", names[0], "0" * 64)  # Makes the private folder.
    done = []
    for name in names:
        with suppress(BridgeError):  # Some file systems refuse the rename. Then it is the conflict that it was.
            if remote(manager, item, new, "aside", name, *(["own"] if delete else [])) is True:
                done.append(name)
    if own:
        item["away"] = sorted({*item.get("away", ()), *done})
    else:
        item.setdefault("set_aside", []).extend(done)
    return done


def forget_older(manager, item, names):
    """The newer entries have arrived and were compared, so the earlier copies of them are not needed any more."""
    for name in names:
        with suppress(BridgeError):  # It takes only room.
            remote(manager, item, candidate(item), "forget", name)
        item["away"].remove(name)


def put_back(manager, item):
    """The source is lost and the new machine goes to its user: what waited there lies in /workspace again."""
    for name in list(item.get("away", ())):
        with suppress(BridgeError, OSError, ValueError):  # Else it stays where also_there() says.
            if isinstance(remote(manager, item, candidate(item), "back", name), str):
                item["away"].remove(name)


def also_there(item):
    if not item.get("away"):
        return ""
    return f" Entries that were taken out of its /workspace lie there in ~/.cache/dot-bridge/replace-{item['id']}."


def copy(manager, item, save, *, remaining=False):
    old, new = item["handle"], candidate(item)
    require_movable(manager, item)  # Once more: a container can have made a file since the first look.
    first = set(item.get("inputs") or [])
    if first:
        first.add(item["trial"].split("/")[0])
    selected = sorted(first) if not remaining else []
    current = inventory(manager, item, old, selected)
    if item.get("setup") and not remaining:
        # A folder that the setup made as root can be closed for the login user, who then cannot even list it.
        made = {PurePosixPath(e["path"]).parts[2:3] for e in remote(manager, item, new, "survey")["entries"]}
        set_aside(manager, item, sorted(name for name in current if (name,) in made))
    dest = inventory(manager, item, new, selected)
    if first - current.keys():
        raise BridgeError(
            "A trial input is missing on the source. Restore it before resuming.", code="trial_unverified"
        )
    if "outputs" in current and "outputs" in dest and dest["outputs"] != current["outputs"]:
        if remote(manager, item, new, "empty_outputs") is True:
            del dest["outputs"]
    # A user goes on working on the source until the handover. Nothing of a user is on the new machine, so what differs
    # there from the source gives way and comes anew, and what is gone on the source goes there too. The comparison of
    # every file before the handover proves the result. The inputs of a trial stay: it proved this machine with those.
    fixed = item.get("trial_inputs", {})
    came = {**item.get("files", {}), **item.get("copied", {})}
    differs = [name for name, value in current.items() if name in dest and dest[name] != value and name not in fixed]
    gone = [name for name in dest if name in came and name not in current and name not in fixed]
    if (
        gone and not current.keys() & came.keys()
    ):  # The source answers and has lost its files: this can be the only copy.
        raise BridgeError(
            f"/workspace of {source_name(item)} has nothing any more of what was copied, so nothing was taken away on the new "
            f"machine, which can have the only copy now. {on_source(item)}. If that is what you want, put one of the old entries "
            f"back. {item['winner']} keeps its copy until dot_bridge compute down {item['winner']} --yes.",
            code="saved_source_changed",
        )
    ours = [name for name in differs if dest[name] in (came.get(name), item.get("files", {}).get(name))]
    others = [name for name in differs if name not in ours]
    # The list of the source was read a moment ago from its own disk. What is gone there is moved here, never deleted.
    for own, delete, names in ((True, True, ours), (True, False, gone), (False, False, others)):
        for name in set_aside(manager, item, names, own=own, delete=delete):
            del dest[name]
            item.get("copied", {}).pop(name, None)
            save()
    other = [name for name, value in current.items() if name in dest and dest[name] != value]
    if other:
        raise BridgeError(
            f"Workspace conflict: the new machine already has {named_entries(other)} with other content, from its setup or "
            f"from an earlier copy. Nothing was overwritten. {on_source(item, *other)}. Rename it there. {go_on(item)}",
            code="replacement_conflict",
        )
    receipt = "trial_inputs" if selected else "files"
    known = item.get(receipt, current)
    # Nothing that has arrived differs, that was settled above, and what has not arrived counts as it is now. A removed
    # entry that could not be taken away there must not come back.
    if (known.keys() - current.keys()) & dest.keys() or any(
        current.get(n) != d for n, d in item.get("trial_inputs", {}).items()
    ):
        raise BridgeError(
            f"Files on {source_name(item)} that had arrived were removed or changed during the replacement. "
            f"{on_source(item)}. Put them back. {go_on(item)}",
            code="saved_source_changed",
        )
    begun = item.get("transferring")
    if begun in known and known[begun] != current.get(begun):
        for worker in (old, new):
            with suppress(BridgeError):  # An archive of the first try takes only room.
                remote(manager, item, worker, "release", begun, known[begun])
        item.pop("transferring")
    item[receipt] = current
    save()
    started = time.monotonic()
    for name, value in current.items():
        if name not in dest:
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
            remote(manager, item, new, "install", name, value)
        if item.get("transferring") == name:
            for worker in (old, new):
                remote(manager, item, worker, "release", name, value)
            item.pop("transferring")
        item.setdefault("copied", {})[name] = value
        save()
        forget_older(manager, item, [n for n in item.get("away", ()) if n == name])
    forget_older(manager, item, [n for n in item.get("away", ()) if n in current])  # Of a try that broke off.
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
                f"Workspace files are open for writing by process {names}. The source stays open.",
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
