# SPDX-License-Identifier: 0BSD
"""Uncertain Fork RPCs and how the bridge settles them.

A Fork whose reply is lost (HTTP 5xx, a reset connection) may or may not have made a thread. Each such
attempt is kept here with its source thread and its wall-clock window until a ListThreads lookup settles
it. A fork is archived only when the evidence makes it ours: it is the ONLY unregistered fork of that exact
source made inside the attempt's own window, no dot_bridge profile on this machine journals or registers
it, and it is old enough that a peer's in-flight Fork reply would have been journaled. Forks this profile
made are journaled the moment their reply arrives (still under the source's Fork gate). Two profiles can
share one account, so a peer's live worker is never taken for the lost one: any doubt archives nothing.
The triggers are ids, timestamps and RPC outcomes only.

States: `open` (not settled yet), `confirmed` (the one fork was found and archived), `not_needed` (a
complete lookup made after the settle delay found none), `ambiguous` (two or more candidates, or the
evidence was incomplete: nothing archived, final) and `unknown` (an older attempt without a recorded
source or window: nothing archived, final).
"""

from __future__ import annotations

import datetime as dt
import json
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from filelock import FileLock

from .sessions import _atomic_write_json

LEDGER_FILE = "fork-ledger.json"
# A journaled fork id only has to outlive the gap between its Fork reply and its registry row.
MADE_RETENTION_S = 6 * 3600.0
SETTLED_RETENTION_S = 7 * 86400.0
MAX_OPEN = 200
FINAL_STATES = ("confirmed", "not_needed", "ambiguous", "unknown")


def epoch_of(value: Any) -> float | None:
    """Seconds since the epoch of a thread timestamp: integer seconds (also as a string), or ISO 8601."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000.0 if value > 1e11 else 1.0)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        return epoch_of(int(text))
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.timestamp()


class ForkLedger:
    """`fork-ledger.json` in the worker state directory, shared by every process of the profile."""

    def __init__(self, root: Path, clock: Callable[[], float]) -> None:
        self.path = root / LEDGER_FILE
        self.lock = FileLock(str(root / (LEDGER_FILE + ".lock")))
        self.clock = clock

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        made = data.get("made") if isinstance(data.get("made"), dict) else {}
        attempts = data.get("uncertain") if isinstance(data.get("uncertain"), dict) else {}
        return {"made": made, "uncertain": {k: v for k, v in attempts.items() if isinstance(v, dict)}}

    @contextmanager
    def _edit(self) -> Iterator[dict[str, Any]]:
        with self.lock:
            data = self._load()
            yield data
            now = self.clock()
            data["made"] = {
                k: at for k, at in data["made"].items() if isinstance(at, (int, float)) and now - at < MADE_RETENTION_S
            }
            data["uncertain"] = {
                k: v
                for k, v in data["uncertain"].items()
                if v.get("state") not in FINAL_STATES or now - float(v.get("settled_at") or 0) < SETTLED_RETENTION_S
            }
            _atomic_write_json(self.path, {"schema_version": 1, **data})

    def note_made(self, thread_id: str) -> None:
        with self._edit() as data:
            data["made"][thread_id] = self.clock()

    def made(self) -> set[str]:
        with self.lock:
            return set(self._load()["made"])

    def open(self, source: str, began: float, ended: float, *, ref: str | None = None) -> str:
        """Record an attempt whose outcome is unknown. Opening an existing `ref` again keeps it as it is."""
        ref = ref or "fork-" + secrets.token_hex(8)
        with self._edit() as data:
            if ref not in data["uncertain"]:
                if sum(v.get("state") == "open" for v in data["uncertain"].values()) >= MAX_OPEN:
                    raise OSError("Too many unsettled fork attempts.")
                data["uncertain"][ref] = {
                    "source": source,
                    "began": float(began),
                    "ended": float(ended),
                    "state": "open",
                    "archived": [],
                }
        return ref

    def entry(self, ref: str) -> dict[str, Any] | None:
        with self.lock:
            value = self._load()["uncertain"].get(ref)
        return dict(value) if value else None

    def unsettled(self) -> list[str]:
        with self.lock:
            return [k for k, v in self._load()["uncertain"].items() if v.get("state") == "open"]

    def archived(self) -> set[str]:
        """Every fork id a settled lookup archived: never a live worker of anyone's."""
        with self.lock:
            entries = self._load()["uncertain"].values()
            return {tid for v in entries for tid in v.get("archived", ()) if isinstance(tid, str)}

    def record(self, ref: str, archived: list[str], *, state: str | None = None, reason: str | None = None) -> None:
        with self._edit() as data:
            value = data["uncertain"].get(ref)
            if value is None:
                return
            value["archived"] = sorted({*value.get("archived", []), *archived})
            value["checked_at"] = self.clock()
            if state:
                value.update(state=state, settled_at=self.clock())
            if reason:
                value["reason"] = reason


def peek_made(root: Path) -> set[str] | None:
    """The fork ids another profile's ledger journals, read without its lock (writes are atomic). Empty when
    it has no ledger; None when one exists but cannot be read."""
    path = root / LEDGER_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    made = data.get("made") if isinstance(data, dict) else None
    return {k for k in made if isinstance(k, str)} if isinstance(made, dict) else set()


def combine(states: list[str]) -> str | None:
    """One remote_archive value for several settled attempts: failed, then unknown or pending, then confirmed."""
    for state in ("failed", "unknown", "pending", "ambiguous", "confirmed", "not_needed"):
        if state in states:
            return state
    return None
