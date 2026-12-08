"""Append-only records: every runtime, tunnel and measurement leaves a line.

`ledger.jsonl` answers "what did gc_profile create, and was it released?" so
anything left behind (a runtime, a tailnet node) can be found and cleaned up.
`usage.jsonl` is the compute-unit meter history, one sample per reading.
"""

from __future__ import annotations

import getpass
import os
import socket
from typing import Any

from . import __version__
from .config import ledger_path, usage_path
from .fsutil import append_jsonl, iso, read_jsonl

# Every event the code may write. `ledger --open` pairs the openers with
# their closers to list what is still out there.
EVENTS = {
    "runtime.create": "a runtime was assigned",
    "runtime.create_failed": "an assignment attempt failed",
    "runtime.release": "a runtime was unassigned by gc_profile",
    "runtime.gone": "a runtime disappeared without gc_profile releasing it",
    "keepalive.start": "a keep-alive supervisor started",
    "keepalive.stop": "a keep-alive supervisor stopped",
    "keepalive.degraded": "a keep-alive fell back to kernel activity only",
    "tailscale.join": "a runtime joined a tailnet",
    "tailscale.leave": "a runtime left a tailnet",
    "measure.start": "a measurement run started",
    "measure.finish": "a measurement run finished",
    "auth.login": "a profile signed in",
    "auth.logout": "a profile signed out",
    "profile.change": "the profiles file changed",
}
OPENERS = {"runtime.create": "runtime", "keepalive.start": "keepalive",
           "tailscale.join": "tailscale", "measure.start": "measure"}
CLOSERS = {"runtime.release": "runtime", "runtime.gone": "runtime", "keepalive.stop": "keepalive",
           "tailscale.leave": "tailscale", "measure.finish": "measure"}


def record(event: str, **fields: Any) -> dict:
    if event not in EVENTS:
        raise ValueError(f"unknown ledger event {event!r}")
    entry = {"event": event, "at": iso(), **{k: v for k, v in fields.items() if v is not None}}
    entry.setdefault("host", socket.gethostname())
    entry.setdefault("pid", os.getpid())
    entry.setdefault("tool", f"gc_profile/{__version__}")
    append_jsonl(ledger_path(), entry)
    return entry


def entries() -> list[dict]:
    return read_jsonl(ledger_path())


def open_items(records: list[dict] | None = None) -> list[dict]:
    """Openers with no later closer for the same (kind, key)."""
    records = entries() if records is None else records
    live: dict[tuple, dict] = {}
    for item in records:
        event = item.get("event")
        key = item.get("key") or item.get("endpoint") or item.get("run")
        if event in OPENERS:
            live[(OPENERS[event], key)] = item
        elif event in CLOSERS:
            live.pop((CLOSERS[event], key), None)
    return list(live.values())


def usage_sample(profile: str, info: dict, *, source: str) -> dict:
    entry = {
        "at": iso(),
        "profile": profile,
        "balance": info.get("currentBalance"),
        "ratePerHour": info.get("consumptionRateHourly"),
        "assignments": info.get("assignmentsCount"),
        "source": source,
        "raw": info,
        "user": getpass.getuser(),
    }
    append_jsonl(usage_path(), entry)
    return entry


def usage_history(profile: str | None = None) -> list[dict]:
    rows = read_jsonl(usage_path())
    return [r for r in rows if profile is None or r.get("profile") == profile]
