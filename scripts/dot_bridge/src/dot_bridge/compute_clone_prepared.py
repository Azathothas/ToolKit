# SPDX-License-Identifier: 0BSD
"""Copy to private staging on an already reserved destination. The caller owns both disk fences."""

import json
import os
from pathlib import Path
import re
import tempfile

from . import compute_clone_files as files
from .compute_clone_activate import digest
from . import compute_clone_proof as proof


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(json.dumps(data).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def prepare_source(folder, disk_hash, *, cancel=False):
    """Under the source lock, clear only this operation's interrupted pack files."""
    from .compute_clone_routes import valid_place

    receipt = folder / "source.receipt"
    if receipt.is_symlink():
        raise files.Conflict("The source receipt was redirected.")
    abandoned = [p for p in folder.iterdir() if re.fullmatch(r"pass-[a-z0-9_]{8}", p.name)]
    try:
        saved = json.loads(receipt.read_bytes())
    except FileNotFoundError:
        if abandoned or (folder / "stage.receipt").exists():
            raise files.Conflict("The transfer scratch has no matching source receipt.")
        saved = dict(disk_hash=disk_hash)
        save(receipt, saved)
    if saved["disk_hash"] != disk_hash or saved.get("cancelled") and not cancel:
        raise files.Conflict("The source reservation changed or was cancelled.")
    for work in abandoned:
        valid_place(work)
        if work.is_mount():
            raise files.Conflict("A mount occupies the transfer scratch.")
        for entry in work.iterdir():
            if entry.name in ("1.tar", "2.tar") and entry.is_file() and not entry.is_symlink():
                entry.unlink()
            elif re.fullmatch(r"tmp[a-z0-9_]{8}", entry.name):
                valid_place(entry)
                if entry.is_mount() or any(
                    f.name != "payload.tar" or f.is_symlink() or not f.is_file() for f in entry.iterdir()
                ):
                    raise files.Conflict("The private archive directory changed.")
                (entry / "payload.tar").unlink(missing_ok=True)
                entry.rmdir()
            else:
                raise files.Conflict("An unexpected file occupies the private archive directory.")
        work.rmdir()
    if cancel and not saved.get("cancelled"):
        save(receipt, dict(saved, cancelled=True))


def destination(verb, body, stage, received, inspect):
    """Called on the destination, inside a private operation directory.
    A lost publication reply is settled against the actual staging tree.
    """
    receipt = stage.with_suffix(".receipt")
    with files.stage_lock(receipt):
        try:
            state = json.loads(receipt.read_bytes())
        except FileNotFoundError:
            state = {"previous": None}
        previous = state["previous"]
        if "pending" in state and files.matches(stage, state["pending"]):
            previous = state["pending"]
            save(receipt, dict(previous=previous))
        elif previous is None and os.path.lexists(stage) or previous is not None and not files.matches(stage, previous):
            raise files.Conflict("The staged files disagree with the receipt. Inspect the destination staging folder.")
        if verb == "previous":
            return previous
        if verb == "apply":
            plan = body["plan"]
            if not re.fullmatch("[a-f0-9]{64}", plan["sha256"]):
                raise files.Conflict("Invalid archive receipt.")
            if previous != body["previous"]:
                if previous == plan["current"]:
                    return
                raise files.Conflict("The destination advanced. Repeat the clone from its source.")
            save(receipt, dict(previous=previous, pending=plan["current"]))
            files.apply(stage, received / plan["sha256"] / "archive", plan, previous=previous)
            save(receipt, dict(previous=plan["current"]))
            return
        if verb == "inspect" and previous is not None:
            # matches() just checked every path and digest under this lock,
            # including recovery of a pending publication.
            return dict(manifest=previous, inventory=inspect())
        raise ValueError("Invalid staging operation.")


def settings_digest(inventory):
    # Account databases and container stores are independently surveyed, outside the file manifest.
    stores = {
        engine: {key: sorted(value) if isinstance(value, list) else value for key, value in store.items()}
        for engine, store in inventory["containers"].items()
    }
    return digest(dict(users=inventory["users"], groups=inventory["groups"], containers=stores))


def stage(root, scratch, inspect, send, remote, *, assess=None, final=None):
    """Called on the source. send transfers an archive to the fenced destination.
    inspect surveys this login. remote invokes destination on the same reserved disk.
    """
    previous = remote("previous", {})
    passes = []
    with tempfile.TemporaryDirectory(prefix="pass-", dir=scratch) as folder:
        for number in (1, 2):
            if number == 2 and final:
                final()
            archive = Path(folder) / f"{number}.tar"
            # Only the live first pass may race writers. Reapply the full
            # identity and credential policy before retrying an unsent archive.
            for attempt in range(3):
                try:
                    current = files.snapshot(root, inspect())
                    if current != previous:
                        plan = files.pack(root, archive, current, previous=previous)
                    break
                except files.Changed:
                    if number != 1 or attempt == 2:
                        raise
            if current == previous:
                # Keep the final independent inspection of both disks, even when
                # there is no delta to pack, measure or publish.
                passes.append(dict(pass_number=number, changed=0, removed=0, bytes=0, decisions=[], measurements=[]))
                continue
            transport = send(archive)
            if transport.get("sha256") != plan["sha256"]:
                raise files.Conflict("The destination returned another archive checksum. Repeat the transfer.")
            remote("apply", dict(plan=plan, previous=previous))
            passes.append(
                dict(
                    pass_number=number,
                    changed=len(plan["changed"]),
                    removed=len(plan["removed"]),
                    bytes=transport["bytes"],
                    decisions=transport["decisions"],
                    measurements=transport["measurements"],
                )
            )
            archive.unlink()
            previous = current
    source = inspect()
    fresh = files.snapshot(root, source)
    other = remote("inspect", {})
    checked = proof.compare(source, previous, fresh, other["manifest"], other["inventory"])
    return dict(
        **(
            {
                "blockers": sorted(set(assess(source) + assess(other["inventory"]))),
                "package_paths_missing": proof.package_paths_missing(source["files"], other["inventory"]["files"]),
            }
            if assess
            else {}
        ),
        **({"enabled_units": source["enabled_units"]} if "enabled_units" in source else {}),
        state="staged",
        name_moved=False,
        passes=passes,
        root_sizes=source.get("root_sizes", {}),
        external_links=source.get("root_sizes", {}).get("/workspace", {}).get("external_links", 0),
        proof=checked,
        digest=digest(fresh),
        source_settings=settings_digest(source),
    )
