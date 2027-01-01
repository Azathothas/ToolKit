# SPDX-License-Identifier: 0BSD
"""The local receipt for one explicit replacement, including a batch selected by --unfit."""

import hashlib
import json
import re
from contextlib import nullcontext
import secrets

from .profile_locks import FileLock
from .fileio import read_shared

from . import compute_replace_gate
from .errors import BridgeError
from .sessions import _atomic_write_json


STAGES = (
    "reserve",
    "admit",
    "measure",
    "spares",
    "setup",
    "copy",
    "trial",
    "inspect",
    "handover",
    "publish",
    "park",
    "claim",
    "doors",
    "withdraw",
    "retain",
    "retire",
    "complete",
)


def canonical_target(target):
    # A positional spelling must never turn into the batch selector.
    return target.removesuffix(".dbr") if not target.startswith("-") else target


def unknown_receipt(name):
    return (
        f"This PC cannot verify the replacement receipt for {name}. Running leases still cost. "
        "Check dot_bridge compute list on the PC that started the replacement."
    )


def clone_argv(item, target):
    words = ["dot_bridge", "compute", "clone", target]
    for flag, key in (("--name", "destination"), ("--via", "via"), ("--compare-to", "compare_to")):
        if item.get(key):
            words.extend([flag, item[key]])
    if item.get("with_secrets"):
        words.append("--with-secrets")
    return [*words, "--cancel" if item.get("cancelling") else "--yes"]


def open_words(data):
    """Explain how to resume the replacement owning a selected lease."""
    target = data["target"]
    item = next((s for s in data["sources"] if s["stage"] != "complete"), data["sources"][0] if data["sources"] else {})
    if item.get("operation") == "clone":
        from .compute_copy import command_text

        return "The clone is still open. Resume with " + command_text(clone_argv(item, target))
    text = f"The replacement of {target} is still open. To go on with it: dot_bridge compute replace {target} --yes"
    slots = item.get("candidates") or {}
    alive = [
        name for name, slot in slots.items() if slot.get("handle") and not slot.get("ended") and not slot.get("kept")
    ]
    early = item.get("stage") in STAGES[: STAGES.index("handover")]
    if early and (name := item.get("winner") or next(iter(alive), None)):
        text += (
            f". To give it up: dot_bridge compute down {name} --yes. That ends its new machines, and "
            f"{item.get('alias') or item['handle']} stays as it is."
        )
    return text


class Plan:
    def __init__(self, directory, filename="compute-replace.json"):
        self.path = directory / filename
        self.lock = FileLock(str(self.path) + ".lock", timeout=0, mode=0o600)

    @classmethod
    def journals(cls, directory):
        legacy = cls(directory)
        if legacy.path.exists():
            yield legacy
        for path in sorted(
            p for p in directory.glob("compute-*.json") if p.name.startswith(("compute-replace-", "compute-clone-"))
        ):
            yield cls(directory, path.name)

    @classmethod
    def for_target(cls, directory, target):
        legacy = cls(directory)
        target = canonical_target(target)
        key = hashlib.sha256(target.encode()).hexdigest()
        plan = cls(directory, "compute-replace-batch.json" if target == "--unfit" else f"compute-replace-{key}.json")
        if legacy.path.exists():
            try:
                data = legacy.read()
                if not data.get("finished") or data["target"] == target and not plan.path.exists():
                    return legacy
            except (OSError, ValueError, KeyError, TypeError):
                return legacy  # The normal reader reports the invalid receipt.
        return plan

    def read(self):
        data = json.loads(read_shared(self.path))
        if not isinstance(data, dict):
            raise ValueError("Invalid replacement receipt.")
        if isinstance(data.get("target"), str):
            data["target"] = canonical_target(data["target"])
        if "members" in data:
            if self.path.name != "compute-replace-batch.json":
                raise ValueError("Unexpected batch receipt.")
            sources = []
            for ident in data["members"]:
                if not isinstance(ident, str) or not re.fullmatch("[0-9a-f]{24}", ident):
                    raise ValueError("Invalid batch member.")
                try:
                    item = json.loads(read_shared(self.path.parent / "compute-replace-members" / (ident + ".json")))
                except FileNotFoundError as exc:
                    raise ValueError("Missing batch member.") from exc
                if item["id"] != ident:
                    raise ValueError("Unexpected batch member.")
                sources.append(item)
            data["sources"] = sources
        sources = data.get("sources")
        if not isinstance(sources, list) or not all(isinstance(s, dict) for s in sources):
            raise ValueError("Invalid replacement sources.")
        finished = data.get("finished", False)
        if type(finished) is not bool or finished and any(s.get("stage") != "complete" for s in sources):
            raise ValueError("Invalid replacement completion receipt.")
        return data

    @classmethod
    def by_id(cls, directory, ident):
        for plan in cls.journals(directory):
            data = plan.read()
            for item in data["sources"]:
                if item.get("id") == ident:
                    return data, item
        return None

    def open(self, target, select, *, scope=None, completed=None, read_only=False):
        # Serialize only the initial claim across names and --unfit. Transfers hold their own journal lock.
        guard = FileLock(str(self.path.parent / "compute-replace-claims.lock"), timeout=5, mode=0o600)
        with nullcontext() if read_only else guard:
            return self._open(canonical_target(target), select, scope, completed, read_only)

    def _open(self, target, select, scope, completed, read_only):
        try:
            current = self.read()
            if (
                not isinstance(current, dict)
                or current.get("schema") != "compute-replace/1"
                or not isinstance(current.get("target"), str)
                or not isinstance(current.get("sources"), list)
                or not all(
                    isinstance(s, dict)
                    and type(s.get("end_old", False)) is bool
                    and s.get("stage") in STAGES
                    and s.get("handle")
                    and s.get("id")
                    and isinstance(s.get("candidates"), dict)
                    and len(s.get("names", ())) == (1 if "released_machine" in s else 4)
                    for s in current["sources"]
                )
            ):
                raise ValueError("invalid replacement receipt")
        except FileNotFoundError:
            current = None
        except (ValueError, TypeError, RecursionError) as exc:
            raise BridgeError(
                "The replacement receipt cannot be read. Preserve it and inspect the existing leases with dot_bridge compute list.",
                code="invalid_registry",
            ) from exc
        if current and not current.get("finished"):
            if scope is not None and current.get("scope") != scope:
                raise BridgeError(
                    "Another replacement owns the profile journal. Retry after it completes.", code="replacement_busy"
                )
            if target != current["target"]:
                raise BridgeError(open_words(current), code="replacement_pending")
            if any(item.get("away") or item.get("set_aside") for item in current["sources"]):
                raise BridgeError(
                    "An older replacement kept files outside the workspace. Preserve its disks and inspect its journal.",
                    code="replacement_pending",
                )
            return current
        if (
            current
            and completed
            and target == current["target"]
            and (scope is None or scope == current.get("scope"))
            and completed(current)
        ):
            return current
        if read_only:
            return {"sources": select()}
        sources = []
        selected = select()
        handles = {s["handle"] for s in selected}
        for other in self.journals(self.path.parent):
            if other.path == self.path:
                continue
            try:
                data = other.read()
                if not data.get("finished") and any(s["handle"] in handles for s in data["sources"]):
                    raise BridgeError(open_words(data), code="replacement_pending")
            except (ValueError, KeyError, OSError, TypeError) as exc:
                raise BridgeError(
                    "A replacement receipt cannot be read. Inspect the recorded leases before retrying.",
                    code="invalid_registry",
                ) from exc
        for source in selected:
            if source.get("stage") == "complete":
                sources.append(source)
                continue
            ident = secrets.token_hex(12)
            names = [f"swap-{ident[:12]}-{number}" for number in range(1, 5)]
            if "released_machine" in source:
                names = [source.get("alias") or names[0]]
            sources.append(
                dict(
                    source,
                    id=ident,
                    names=names,
                    stage=STAGES[0],
                    candidates={},
                    trial_id=secrets.token_hex(16),
                    renew_until_verified=True,
                )
            )
        data = dict(schema="compute-replace/1", target=target, scope=scope, sources=sources)
        self.save(data)
        return data

    def advance(self, data, item):
        if item["stage"] == "withdraw" and item.get("end_old"):
            item["stage"] = "retire"
        elif item["stage"] == "retain":
            item["stage"] = "complete"
        else:
            item["stage"] = STAGES[STAGES.index(item["stage"]) + 1]
        self.save(data)

    def save(self, data):
        if self.path.name == "compute-replace-batch.json":
            members = []
            for item in data["sources"]:
                ident = item["id"]
                path = self.path.parent / "compute-replace-members" / (ident + ".json")
                _atomic_write_json(path, item)
                members.append(ident)
            data = {key: value for key, value in data.items() if key != "sources"}
            data["members"] = members
        _atomic_write_json(self.path, data)


def notice(name, fault):
    from .compute_fitness import description

    if not compute_replace_gate.OFFERED:
        return (
            f"{description(fault)}. To move by hand, use dot_bridge compute up NEW, then dot_bridge compute copy, then "
            f"dot_bridge compute down {name}. The guide has every command under Move your work to another machine."
        )
    return f"{description(fault)}. To try a replacement, run dot_bridge compute replace {name}."


def pending_clone_notice(directory, ident):
    try:
        found = Plan.by_id(directory, ident)
        if found and found[1].get("operation") == "clone" and not found[0].get("finished"):
            return open_words(found[0])
    except (OSError, ValueError, KeyError, TypeError):
        return "Cannot read the candidate receipt. Check the initiating profile."


def clone_notice(directory, member, lookup=None):
    from .compute_draft import DESTINATION_SCHEMAS

    ident = member.get("replacement_source_claim")
    if not ident and (member.get("fleet") or member.get("schema") in DESTINATION_SCHEMAS):
        ident = member.get("replacement_id")
    if not ident and member.get("clone_source_receipt"):
        ident = member.get("replacement_retire")
    if ident and (message := (lookup or pending_clone_notice)(directory, ident)):
        return message
    if member.get("clone_source_receipt"):
        return "Clone source retained. This lease still costs until you end it."
