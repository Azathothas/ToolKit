# SPDX-License-Identifier: 0BSD
"""Durable Fork dispatch windows and receipts.

A matching source and clock window can rule a fork out, but never prove ownership.
Only the caller with the creation receipt can archive a thread. Reconciliation
can establish absence or flag uncertainty without changing other threads.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


from .profile_locks import FileLock
from .fileio import read_shared
from .sessions import _atomic_write_json

LEDGER_FILE = "fork-ledger.json"
# A journaled fork id only has to outlive the gap between its Fork reply and its registry row.
MADE_RETENTION_S = 6 * 3600.0
SETTLED_RETENTION_S = 7 * 86400.0
MAX_OPEN = 200
CLEANUP_TRIES = 4
CLEANUP_TTL_S = 3600
# No later listing names the owner of a fork whose reply was lost. Stop asking after a day.
RECHECK_TTL_S = 86400.0
FINAL_STATES = ("confirmed", "not_needed", "ambiguous", "unknown")


def epoch_of(value: Any) -> float | None:
    try:
        stamp = _epoch(value)
        if stamp is not None and math.isfinite(stamp):
            dt.datetime.fromtimestamp(stamp, dt.UTC)
            return stamp
    except (ValueError, OSError, OverflowError):
        pass
    return None


def _epoch(value: Any) -> float | None:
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


def _valid(data):
    def stamp(n):
        return type(n) in (int, float) and epoch_of(n) is not None

    def identity(t):
        return isinstance(t, str) and t.strip() and t.strip() == t

    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        return False
    made, attempts = data.get("made"), data.get("uncertain")
    if not isinstance(made, dict) or not isinstance(attempts, dict):
        return False
    for ref, item in attempts.items():
        if not identity(ref) or not isinstance(item, dict) or not identity(item.get("source")):
            return False
        if not stamp(item.get("began")) or not stamp(item.get("ended")) or item["ended"] < item["began"]:
            return False
        state = item.get("state")
        if state != "open" and (state not in FINAL_STATES or not stamp(item.get("settled_at"))):
            return False
        if not isinstance(item.get("archived"), list) or not all(map(identity, item["archived"])):
            return False
        if not stamp(item.get("checked_at", 0)) or type(item.get("checks", 0)) is not int:
            return False
        if "cleanup" in item:
            job = item["cleanup"]
            if not isinstance(job, dict) or not all(identity(job.get(k)) for k in ("owner", "name", "generation_id")):
                return False
            if type(job.get("attempts")) is not int or not all(stamp(job.get(k)) for k in ("next", "expires")):
                return False
            if "receipt" in job and (not identity(job["receipt"]) or job["receipt"] == item["source"]):
                return False
        if "reservation" in item:
            claim = item["reservation"]
            if not isinstance(claim, dict) or not all(
                identity(claim.get(k)) for k in ("worker", "compute_owner", "compute_account")
            ):
                return False
    return all(identity(k) and stamp(v) for k, v in made.items())


class ForkLedger:
    """`fork-ledger.json` in the worker state directory, shared by every process of the profile."""

    def __init__(self, root: Path, clock: Callable[[], float], *, lock_budget=None) -> None:
        self.lock_budget = lock_budget
        self.path = root / LEDGER_FILE
        self.lock = FileLock(str(root / (LEDGER_FILE + ".lock")), timeout=0.25)
        self.clock = clock

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(read_shared(self.path))
        except FileNotFoundError:
            return {"made": {}, "uncertain": {}}
        except (ValueError, RecursionError) as exc:
            raise OSError("Unreadable fork journal. Restore the journal before retrying.") from exc
        if not _valid(data):
            raise OSError("Invalid fork journal. Restore the journal before retrying.")
        return data

    @contextmanager
    def _edit(self) -> Iterator[dict[str, Any]]:
        timeout = self.lock_budget() if self.lock_budget else self.lock.timeout
        with self.lock.acquire(timeout=timeout, poll_interval=0.01):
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
            data["schema_version"] = 1
            if not _valid(data):
                raise OSError("Invalid fork record. Check the fork journal before retrying.")
            _atomic_write_json(self.path, data)

    def record_reconciliation(self, ref, *, state, age_s, checks):
        """Keep local release evidence separate from remote Fork attempts and their lookup queue."""
        with self._edit() as data:
            events = data.setdefault("reconciliations", {})
            if not isinstance(events, dict):
                raise OSError("The fork journal contains invalid release evidence. Check dot_bridge doctor.")
            events[ref] = {"state": state, "at": self.clock(), "age_s": age_s, "checks": checks}

    def note_made(self, thread_id: str) -> None:
        with self._edit() as data:
            data["made"][thread_id] = self.clock()

    def made(self) -> set[str]:
        return set(self._load()["made"])

    def open(self, source: str, began: float, ended: float, *, ref: str | None = None, reservation=None) -> str:
        """Record an attempt whose outcome is unknown. Opening an existing `ref` again keeps it as it is."""
        ref = ref or "fork-" + secrets.token_hex(8)
        with self._edit() as data:
            if ref not in data["uncertain"]:
                if sum(v.get("state") == "open" for v in data["uncertain"].values()) >= MAX_OPEN:
                    raise OSError("Too many unsettled fork attempts. Run worker_close before retrying.")
                data["uncertain"][ref] = {
                    **({"reservation": reservation} if reservation else {}),
                    "source": source,
                    "began": float(began),
                    "ended": float(ended),
                    "state": "open",
                    "archived": [],
                }
        return ref

    def finish_dispatch(self, ref, *, uncertain=False, made=None):
        """Replace a successful dispatch intent with the receipt in one write."""
        with self._edit() as data:
            item = data["uncertain"].get(ref)
            if item and "cleanup" in item and made:
                # Only the creation receipt for this dispatch can authorize archival.
                item["cleanup"]["receipt"] = made
                return
            if not item or item["state"] != "open":
                return
            if uncertain:
                item["ended"] = max(item["began"], self.clock())
            else:
                del data["uncertain"][ref]
                if made:
                    data["made"][made] = self.clock()

    def defer(self, refs, owner, name, generation_id):
        """Move closed direct attempts outside the admission journal's open budget."""
        pending = False
        with self._edit() as data:
            now = self.clock()
            for ref in refs:
                item = data["uncertain"].get(ref)
                if not item or item.get("reservation") or item["state"] not in ("open", "ambiguous"):
                    continue
                item.update(state="ambiguous", settled_at=now)
                item.setdefault(
                    "cleanup",
                    dict(
                        owner=owner,
                        name=name,
                        generation_id=generation_id,
                        attempts=0,
                        next=now + 30,
                        expires=now + CLEANUP_TTL_S,
                    ),
                )
                pending = True
        return pending

    def cleanup_view(self, owner, name=None, generation=None):
        now = self.clock()
        return [
            dict(
                name=j["name"],
                generation_id=j["generation_id"],
                age_s=max(0, math.ceil(now - item["began"])),
                attempts=j["attempts"],
                retry_after_s=max(0, math.ceil(j["next"] - now)),
                expires_in_s=math.ceil(j["expires"] - now),
            )
            for item in self._load()["uncertain"].values()
            if (j := item.get("cleanup"))
            and j["owner"] == owner
            and now < j["expires"]
            and (not name or j["name"] == name)
            and (not generation or j["generation_id"] == generation)
        ]

    def clear_cleanup(self, owner, name, generation):
        count = 0
        with self._edit() as data:
            for item in data["uncertain"].values():
                if (j := item.get("cleanup")) and (j["owner"], j["name"], j["generation_id"]) == (
                    owner,
                    name,
                    generation,
                ):
                    del item["cleanup"]
                    item["reason"] = "lookup_cleared"
                    count += 1
        return count

    def due(self, now):
        return [
            ref
            for ref, item in self._load()["uncertain"].items()
            if (job := item.get("cleanup")) and now >= job["next"]
        ]

    def entry(self, ref: str) -> dict[str, Any] | None:
        # Atomic replacement gives readers a complete snapshot without waiting for writers.
        value = self._load()["uncertain"].get(ref)
        return dict(value) if value else None

    def unsettled(self) -> list[str]:
        entries = self._load()["uncertain"]
        return sorted(
            (k for k, v in entries.items() if v["state"] == "open"),
            key=lambda k: (entries[k].get("checked_at", 0), entries[k].get("checks", 0)),
        )

    def gc_attempts(self, now, *, manual=False, recheck_interval=600):
        """Return eligible attempts oldest-check first, using one consistent journal snapshot."""
        attempts = self._load()["uncertain"]
        due = {}
        for ref, entry in sorted(attempts.items(), key=lambda pair: pair[1].get("checked_at", 0)):
            if job := entry.get("cleanup"):
                eligible = now >= job["next"]
            elif not manual and entry.get("reason") in ("lookup_cleared", "lookup_expired", "lookup_exhausted"):
                eligible = False
            else:
                eligible = entry["state"] == "open" or (
                    entry["state"] == "ambiguous"
                    and (
                        manual
                        or (
                            now - entry["ended"] < RECHECK_TTL_S
                            and now - entry.get("checked_at", 0) >= recheck_interval
                        )
                    )
                )
            if eligible:
                due[ref] = entry["state"]
        return due

    def archived(self) -> set[str]:
        """Every fork id a settled lookup archived: never a live worker of anyone's."""
        entries = self._load()["uncertain"].values()
        return {tid for v in entries for tid in v["archived"]}

    def record(
        self,
        ref: str,
        archived: list[str],
        *,
        state: str | None = None,
        reason: str | None = None,
        recheck: bool = False,
    ) -> None:
        with self._edit() as data:
            value = data["uncertain"].get(ref)
            if value is None:
                return
            if job := value.get("cleanup"):
                job["attempts"] += 1
                if (
                    state in ("confirmed", "not_needed")
                    or job["attempts"] >= CLEANUP_TRIES
                    or self.clock() >= job["expires"]
                ):
                    del value["cleanup"]
                    if state not in ("confirmed", "not_needed"):
                        state = "ambiguous"
                        if reason != "lookup_expired":
                            reason = "lookup_exhausted"
                else:
                    job["next"] = self.clock() + 60 * job["attempts"]
            elif value["state"] in FINAL_STATES and not (recheck and value["state"] == "ambiguous"):
                return
            elif not state and value["state"] == "open" and self.clock() - value["ended"] >= RECHECK_TTL_S:
                state, reason = "ambiguous", "lookup_expired"
            value["archived"] = sorted({*value.get("archived", []), *archived})
            value["checked_at"] = self.clock()
            value["checks"] = value.get("checks", 0) + 1
            if state:
                # A recheck with the same verdict must not renew the retention of the entry.
                if state != value["state"]:
                    value["settled_at"] = self.clock()
                value["state"] = state
                if state != "ambiguous":
                    value.pop("reason", None)
            if reason:
                value["reason"] = reason


def peek_made(root: Path) -> set[str] | None:
    """The fork ids another profile's ledger journals, read without its lock (writes are atomic). Empty when
    it has no ledger; None when one exists but cannot be read."""
    try:
        return set(ForkLedger(root, lambda: 0)._load()["made"])
    except OSError:
        return None


def combine(states: list[str]) -> str | None:
    """One remote_archive value for several settled attempts: failed, then pending or unknown, then confirmed."""
    for state in ("failed", "pending", "unknown", "ambiguous", "confirmed", "not_needed"):
        if state in states:
            return state
    return None
