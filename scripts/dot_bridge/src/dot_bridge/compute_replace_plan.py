# SPDX-License-Identifier: 0BSD
"""The local receipt for one explicit replacement, including a batch selected by --unfit."""

import json
import secrets

from filelock import FileLock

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
    "retire",
    "complete",
)


class Plan:
    def __init__(self, directory):
        self.path = directory / "compute-replace.json"
        self.lock = FileLock(str(self.path) + ".lock", timeout=0, mode=0o600)

    def open(self, target, select, *, scope=None):
        try:
            current = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            current = None
        if current and not current.get("finished"):
            if scope is not None and current.get("scope") != scope:
                raise BridgeError(
                    "Another replacement owns the profile journal. Retry after it completes.", code="replacement_busy"
                )
            if target != current["target"]:
                raise BridgeError(
                    f"Replacement is already in progress. Resume with dot_bridge compute replace {current['target']}.",
                    code="replacement_pending",
                )
            return current
        sources = []
        for source in select():
            ident = secrets.token_hex(12)
            names = [f"swap-{ident[:12]}-{number}" for number in range(1, 5)]
            sources.append(
                dict(source, id=ident, names=names, stage=STAGES[0], candidates={}, trial_id=secrets.token_hex(16))
            )
        data = dict(schema="compute-replace/1", target=target, scope=scope, sources=sources)
        self.save(data)
        return data

    def advance(self, data, item):
        item["stage"] = STAGES[STAGES.index(item["stage"]) + 1]
        self.save(data)

    def save(self, data):
        _atomic_write_json(self.path, data)


def notice(name, fault):
    from .compute_fitness import description

    return f"{description(fault)}. To try a replacement, run dot_bridge compute replace {name}."
