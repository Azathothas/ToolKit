"""Append-only records: every runtime, tunnel and measurement leaves a line.

`ledger.jsonl` answers "what did gc_profile create, and was it released?" so
anything left behind (a runtime, a tailnet node) can be found and cleaned up.
`usage.jsonl` is the compute-unit meter history, one sample per reading.

Both files are per host (they live under ~/.gc_profiles.d): another machine's
runtimes look foreign here. Past COMPACT_BYTES the ledger moves closed items
older than KEEP_RECENT to `ledger.archive.jsonl` (also append-only), and
usage.jsonl rolls over to `usage-<stamp>.jsonl`, so neither grows without
bound while every open item stays in the live file.
"""

from __future__ import annotations

import getpass
import os
import socket
from datetime import datetime, timedelta, timezone
from typing import Any

from . import __version__
from .config import ledger_path, usage_path
from .errors import GcError, redact
from .fsutil import append_jsonl, atomic_write, iso, locked, read_jsonl, stamp

# Every event the code may write. `ledger --open` pairs the openers with
# their closers to list what is still out there.
EVENTS = {
    "runtime.assigning": "an assignment is about to be requested (closed by create or create_failed)",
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
# event -> the kind it opens; event -> the kinds it closes. runtime.create
# both closes an assign intent (by nbh) and opens a runtime (by endpoint).
OPENERS = {"runtime.assigning": "assign", "runtime.create": "runtime", "keepalive.start": "keepalive",
           "tailscale.join": "tailscale", "measure.start": "measure"}
CLOSERS = {"runtime.create": ("assign",), "runtime.create_failed": ("assign",),
           "runtime.release": ("runtime",), "runtime.gone": ("runtime",), "keepalive.stop": ("keepalive",),
           "tailscale.leave": ("tailscale",), "measure.finish": ("measure",)}
COMPACT_BYTES = 4 << 20
KEEP_RECENT = timedelta(days=2)  # longer than any budget window (throttle.py)

_cache: dict = {}


def record(event: str, **fields: Any) -> dict:
    if event not in EVENTS:
        raise ValueError(f"unknown ledger event {event!r}")
    # Redacted: an error or a guest's output recorded here must never carry a token or a key.
    entry = redact({"event": event, "at": iso(), **{k: v for k, v in fields.items() if v is not None}})
    entry.setdefault("host", socket.gethostname())
    if "pid" not in entry:
        # With its start time, so a later reader can tell this process from one that reused its pid.
        entry.update(pid=os.getpid(), pidStarted=_own_start())
    entry.setdefault("tool", f"gc_profile/{__version__}")
    append_jsonl(ledger_path(), entry)
    try:
        _maybe_compact()
    except (OSError, GcError):
        # Best effort: the line is written, which is what the caller needs. A replace refused on
        # Windows (a reader holds the file) or a busy lock leaves the file large; the next record retries.
        pass
    return entry


def _own_start() -> str | None:
    if _cache.get("pid") != os.getpid():
        from .keepalive import process_started

        _cache.update(pid=os.getpid(), started=process_started(os.getpid()))
    return _cache["started"]


def entries() -> list[dict]:
    """Every line of the live ledger; parsed once per change of the file, not per call."""
    path = ledger_path()
    try:
        info = path.stat()
        mark = (str(path), info.st_mtime_ns, info.st_size)
    except FileNotFoundError:
        return []
    if _cache.get("mark") != mark:
        _cache.update(mark=mark, rows=read_jsonl(path))
    return list(_cache["rows"])


def _key(kind: str, item: dict):
    if kind == "assign":
        return item.get("nbh")
    return item.get("key") or item.get("endpoint") or item.get("run")


def open_items(records: list[dict] | None = None) -> list[dict]:
    """Openers with no later closer for the same (kind, key)."""
    records = entries() if records is None else records
    live: dict[tuple, dict] = {}
    for item in records:
        event = item.get("event")
        for kind in CLOSERS.get(event, ()):
            live.pop((kind, _key(kind, item)), None)
        if event in OPENERS:
            kind = OPENERS[event]
            live[(kind, _key(kind, item))] = item
    return list(live.values())


def parse_at(value) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _maybe_compact() -> None:
    """Move closed, old items to the archive once the live file is large."""
    path = ledger_path()
    try:
        if path.stat().st_size < COMPACT_BYTES:
            return
    except FileNotFoundError:
        return
    with locked(path.with_name(path.name + ".lock")):
        rows = read_jsonl(path)
        keep_ids = {id(item) for item in open_items(rows)}
        cutoff = datetime.now(timezone.utc) - KEEP_RECENT
        keep, archive = [], []
        for item in rows:
            at = parse_at(item.get("at"))
            (keep if id(item) in keep_ids or at is None or at >= cutoff else archive).append(item)
        if not archive:
            return
        with open(path.with_name("ledger.archive.jsonl"), "a", encoding="utf-8", newline="\n") as stream:
            stream.write(_jsonl(archive))
            stream.flush()
            os.fsync(stream.fileno())
        atomic_write(path, _jsonl(keep).encode("utf-8"))


def _jsonl(items: list[dict]) -> str:
    import json

    return "".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n" for item in items)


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
    path = usage_path()
    if path.exists() and path.stat().st_size >= COMPACT_BYTES:
        with locked(path.with_name(path.name + ".lock")):
            # Re-check under the lock: another process may have rolled it over already.
            if path.exists() and path.stat().st_size >= COMPACT_BYTES:
                os.replace(path, path.with_name(f"usage-{stamp()}.jsonl"))
    append_jsonl(path, entry)
    return entry


def usage_history(profile: str | None = None) -> list[dict]:
    """Every meter sample, oldest first: the rolled-over files (their stamps sort by time), then the live one."""
    live = usage_path()
    rows: list[dict] = []
    for path in [*sorted(live.parent.glob("usage-*.jsonl")), live]:
        rows += read_jsonl(path)
    return [r for r in rows if profile is None or r.get("profile") == profile]
