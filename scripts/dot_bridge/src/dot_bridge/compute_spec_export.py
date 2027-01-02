# SPDX-License-Identifier: 0BSD
"""Export observable machine settings from a running lease."""

import json
from pathlib import Path

import tomli_w

from .compute_spec import PACKAGE, REMOTE, recorded_options, safe
from .errors import ValidationError


def inspect_program():
    source = Path(__file__).parent
    return (
        (source / "errors.py").read_text(encoding="utf8")
        + "\n"
        + (source / "compute_spec_inventory.py").read_text(encoding="utf8")
    )


def render(member, found, comments):
    data = {"version": 1}
    if options := recorded_options(member):
        data["machine"] = options
    if packages := [name for name in found.get("packages", []) if PACKAGE.fullmatch(name)]:
        data["system"] = {"packages": packages}
    if git := found.get("git"):
        try:
            safe(json.dumps(git))
            data["git"] = git
        except ValidationError:
            comments.append("Git identity omitted because it contains credential-like text.")
    for repo in found.get("repo", []):
        if not REMOTE.match(repo["url"]):
            comments.append("Repository with an unsupported origin was omitted.")
            continue
        try:
            safe(json.dumps(repo))
        except ValidationError:
            comments.append("Repository omitted because its settings contain credential-like text.")
        else:
            data.setdefault("repo", []).append(repo)
    text = tomli_w.dumps(data)
    for comment in [*comments, *found.get("comments", [])]:
        text += "\n# " + " ".join(comment.splitlines())
    safe(text)
    return text + "\n"


def export(manager, name):
    from .compute_fleet_look import running, on_machine
    from .compute_lifecycle import allocation_time
    from .compute_unsaved import look, Undecided

    _, row = running(manager, name)
    member = row["compute"]
    comments = []
    paths = []
    try:
        found = look(manager, row, member.get("outputs", []))
        paths = [r["path"] for r in found["repositories"]]
        if not found["complete"]:
            comments.append("Repository search was partial.")
    except Undecided:
        comments.append("Repository locations could not be verified.")
    reply = on_machine(
        manager,
        row,
        ["python3", "-IB", "-c", inspect_program(), json.dumps(paths), str(allocation_time(row) or 0)],
        120,
    )
    try:
        if reply.get("exit_code") != 0:
            raise ValueError
        inventory = json.loads(reply["stdout"])
        if not isinstance(inventory, dict):
            raise ValueError
    except (ValueError, KeyError):
        inventory = {}
        comments.append("Guest inventory unavailable. Check connectivity and repeat compute spec from.")
    return render(member, inventory, comments), 0
