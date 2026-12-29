# SPDX-License-Identifier: 0BSD
"""The local receipt for one explicit replacement, including a batch selected by --unfit."""

import json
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


def open_words(data):
    """One profile has one open replacement. Both ways on, word for word."""
    target = data["target"]
    item = next((s for s in data["sources"] if s["stage"] != "complete"), data["sources"][0] if data["sources"] else {})
    text = f"The replacement of {target} is still open, and only one can be. To go on with it: dot_bridge compute replace {target} --yes"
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
    def __init__(self, directory):
        self.path = directory / "compute-replace.json"
        self.lock = FileLock(str(self.path) + ".lock", timeout=0, mode=0o600)

    def open(self, target, select, *, scope=None, completed=None, read_only=False):
        try:
            current = json.loads(read_shared(self.path))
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
                    and len(s.get("names", ())) == 4
                    for s in current["sources"]
                )
                or current.get("finished")
                and any(s["stage"] != "complete" for s in current["sources"])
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
        for source in select():
            if source.get("stage") == "complete":
                sources.append(source)
                continue
            ident = secrets.token_hex(12)
            names = [f"swap-{ident[:12]}-{number}" for number in range(1, 5)]
            sources.append(
                dict(source, id=ident, names=names, stage=STAGES[0], candidates={}, trial_id=secrets.token_hex(16))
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
        _atomic_write_json(self.path, data)


def notice(name, fault):
    from .compute_fitness import description

    if not compute_replace_gate.OFFERED:
        return (
            f"{description(fault)}. To move by hand, use dot_bridge compute up NEW, then dot_bridge compute copy, then "
            f"dot_bridge compute down {name}. The guide has every command under Move your work to another machine."
        )
    return f"{description(fault)}. To try a replacement, run dot_bridge compute replace {name}."
