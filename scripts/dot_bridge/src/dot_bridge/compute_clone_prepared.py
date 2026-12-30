# SPDX-License-Identifier: 0BSD
"""Copy to private staging on an already reserved destination. The caller owns both disk fences."""

import json
import os
from pathlib import Path
import re
import tempfile

from . import compute_clone_files as files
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


def stage(root, scratch, inspect, send, remote):
    """Called on the source. send transfers an archive to the fenced destination.
    inspect surveys this login. remote invokes destination on the same reserved disk.
    """
    previous = remote("previous", {})
    passes = []
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
        for number in (1, 2):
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
    return dict(state="staged", name_moved=False, passes=passes, proof=checked)
