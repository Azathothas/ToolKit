"""Append-only records: every runtime, tunnel and measurement leaves a line.

`ledger.jsonl` answers "what did gc_profile create, and was it released?" so
anything left behind (a runtime, a tailnet node) can be found and cleaned up.
`usage.jsonl` is the compute-unit meter history, one sample per reading.

Both files are per host (they live under ~/.gc_profiles.d): another machine's
runtimes look foreign here. Past COMPACT_BYTES the ledger moves closed items
older than KEEP_RECENT to `ledger.archive.jsonl` (also append-only, and never
twice: a compaction cut short is completed, not repeated), and
usage.jsonl rolls over to `usage-<stamp>.jsonl`, so neither grows without
bound while every open item stays in the live file.
"""

from __future__ import annotations

import getpass
import os
import socket
from collections import Counter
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
    "runtime.rate": "what a GPU/TPU runtime costs (CU/h), measured on the account meter at its assign",
    "runtime.stop_requested": "the official CLI's stop unassigned a runtime Colab still listed (its end is a release)",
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
# Closed items stay in the live file at least this long: longer than any budget window (throttle.py), and
# how long released_endpoints() remembers a runtime gc_profile let go.
KEEP_RECENT = timedelta(days=7)

# Fields kept when null, where null says something: a runtime.create's `assignedAt: null` is "assigned at an
# unknown time" (a `reconciled` record), not "assigned when this line was written".
NULLABLE = ("assignedAt",)

_cache: dict = {}


def record(event: str, **fields: Any) -> dict:
    if event not in EVENTS:
        raise ValueError(f"unknown ledger event {event!r}")
    # Redacted: an error or a guest's output recorded here must never carry a token or a key.
    entry = redact({"event": event, "at": iso(), **{k: v for k, v in fields.items() if v is not None or k in NULLABLE}})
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


def ended(records: list[dict] | None = None) -> dict:
    """endpoint -> the latest runtime.release or runtime.gone for it, unless a later runtime.create names it
    again (an adopt of a runtime seen gone by mistake, or one a pass-through recorded since): the ledger is the
    authority for "gc_profile released it" (Colab's proxy can answer for a minute or more after an unassign)."""
    records = entries() if records is None else records
    found: dict = {}
    for item in records:
        endpoint = item.get("endpoint")
        if not endpoint:
            continue
        if item.get("event") in ("runtime.release", "runtime.gone"):
            found[endpoint] = item
        elif item.get("event") == "runtime.create":
            found.pop(endpoint, None)
    return found


def stop_requested(endpoint: str, records: list[dict] | None = None) -> bool:
    """A `colab stop` unassigned ENDPOINT (runtime.stop_requested) since its latest runtime.create: its end, when
    a later check confirms it, is a release, not a reclaim."""
    records = entries() if records is None else records
    for item in reversed(records):
        if item.get("endpoint") == endpoint and item.get("event") in ("runtime.create", "runtime.stop_requested"):
            return item["event"] == "runtime.stop_requested"
    return False


def released_endpoints(records: list[dict] | None = None) -> set:
    """Endpoints gc_profile released or saw gone (runtime.release, runtime.gone) with no later runtime.create
    (ended), within KEEP_RECENT at least: the official CLI's sessions file never brings one of them back
    (sessionstore.absorb), and ps --repair restores no session for one."""
    return set(ended(records))


def parse_at(value) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _maybe_compact() -> None:
    """Move closed, old items to the archive once the live file is large.

    Idempotent, so a failure at any step never archives a line twice: the lines to move are first written
    whole to `ledger.archive.pending.jsonl`, then the live file is replaced without them, then the pending
    lines are appended to the archive (unless the archive already ends with them) and the pending file is
    removed. A pending file whose lines are all still in the live file is from a compaction whose replace
    failed (it is merged into this one, not archived twice); one whose lines are gone from it only still
    needs its append, which comes first.
    """
    path = ledger_path()
    try:
        if path.stat().st_size < COMPACT_BYTES:
            return
    except FileNotFoundError:
        return
    with locked(path.with_name(path.name + ".lock")):
        pending = path.with_name("ledger.archive.pending.jsonl")
        archive_path = path.with_name("ledger.archive.jsonl")
        rows = read_jsonl(path)
        lines = [_jsonl([item]) for item in rows]
        # As parsed objects, in this version's spelling: an older version wrote its pending lines with
        # ensure_ascii=False, which never match the live file's lines as text.
        moving = Counter(_jsonl([item]) for item in read_jsonl(pending))
        if moving and not moving.keys() & set(lines):
            _commit_archive(pending, archive_path)  # its live replace went through; only the append was left
            moving = Counter()
        keep_ids = {id(item) for item in open_items(rows)}
        cutoff = datetime.now(timezone.utc) - KEEP_RECENT
        keep, archive = [], []
        for item, line in zip(rows, lines):
            if moving[line] > 0:
                moving[line] -= 1  # already in the pending file: archived once, never again
                continue
            at = parse_at(item.get("at"))
            (keep if id(item) in keep_ids or at is None or at >= cutoff else archive).append(item)
        held = pending.read_bytes() if pending.exists() else b""
        if not archive and not held:
            return
        atomic_write(pending, held + _jsonl(archive).encode("utf-8"))
        atomic_write(path, _jsonl(keep).encode("utf-8"))
        _commit_archive(pending, archive_path)


def _commit_archive(pending, archive_path) -> None:
    """Append the pending lines to the archive, then remove the pending file.

    An earlier commit may have stopped part way: after its whole append (the archive already ends with
    the pending lines: nothing is appended), or inside it. A torn append leaves a fragment without its
    newline, which is cut back to the last whole line first (a line appended after it would join it), and
    the pending lines the archive already ends with are not appended again.
    """
    data = pending.read_bytes()
    if data and not data.endswith(b"\n"):
        data += b"\n"
    lines = data.splitlines(keepends=True)
    archive_path.touch(exist_ok=True)
    with open(archive_path, "r+b") as stream:
        size = stream.seek(0, os.SEEK_END)
        if size:
            stream.seek(size - 1)
            if stream.read(1) != b"\n":
                size = _last_newline_end(stream, size)
                stream.truncate(size)  # the torn fragment of an append cut short
        # The longest run of pending lines (from the first) the archive already ends with: it can only
        # end where the archive's last line is one of the pending lines.
        have = 0
        last = _last_line(stream, size)
        for count in range(len(lines), 0, -1):
            if lines[count - 1] != last:
                continue
            head = b"".join(lines[:count])
            if size >= len(head):
                stream.seek(size - len(head))
                if stream.read(len(head)) == head:
                    have = count
                    break
        stream.seek(size)
        stream.write(b"".join(lines[have:]))
        stream.flush()
        os.fsync(stream.fileno())
    pending.unlink()


def _last_newline_end(stream, size: int) -> int:
    """The offset just after the last newline before `size` (0 when there is none)."""
    end = size
    while end > 0:
        step = min(65536, end)
        stream.seek(end - step)
        found = stream.read(step).rfind(b"\n")
        if found >= 0:
            return end - step + found + 1
        end -= step
    return 0


def _last_line(stream, size: int) -> bytes:
    """The archive's last whole line (with its newline), b"" when it is empty."""
    if not size:
        return b""
    start = _last_newline_end(stream, size - 1)
    stream.seek(start)
    return stream.read(size - start)


def _jsonl(items: list[dict]) -> str:
    import json

    return "".join(json.dumps(item, ensure_ascii=True, separators=(",", ":")) + "\n" for item in items)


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
