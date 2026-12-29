# SPDX-License-Identifier: 0BSD
"""Locally observed standalone managed leases, measured in wall-clock seconds."""

import datetime as dt
import hashlib
import json
import mmap
import os
import re
from collections import defaultdict
from time import time as clock

from filelock import Timeout

from .errors import BridgeError, ValidationError
from .fileio import read_shared
from .sessions import _atomic_write_json
from .usage_windows import utc


def digest(worker):
    return hashlib.sha256(worker.encode()).hexdigest()[:32]


def interval(row):
    if "compute" in row or row.get("mode") not in ("draft", "fork"):
        return None
    start = row.get("managed_started_at")
    if start is None and row.get("state") == "running":
        start = row.get("created")
    if start is None:
        return None
    return dict(
        mode=row["mode"],
        started_at=start,
        ended_at=row.get("managed_ended_at"),
        start_source=row.get("managed_start_source", "creation_estimate"),
        size=None,
    )


def save_interval(directory, worker, old, new):
    """Called under the lease-map lock. Archive before removing the sole active copy."""
    if old is None or not (item := interval(old)):
        return
    if new is None:
        path = directory / "managed-usage" / (digest(worker) + ".json")
        if not path.exists():
            if item["ended_at"] is None:
                item["ended_at"] = clock()
            _atomic_write_json(path, item)
    else:
        new["managed_started_at"] = item["started_at"]
        new["managed_start_source"] = item["start_source"]
        if item["ended_at"] is not None or new.get("release_pending") or new.get("reservation_released"):
            new["managed_ended_at"] = item["ended_at"] if item["ended_at"] is not None else clock()


def read_intervals(home):
    from .env_access import Environments

    manager = Environments(home, None, None)
    items = {digest(worker): item for worker, row in manager.records().items() if (item := interval(row))}
    # Reading completed receipts second also handles retirement during this read.
    directory = manager.path.parent / "managed-usage"
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return items
    for path in paths:
        if re.fullmatch(r"[0-9a-f]{32}\.json", path.name):
            items[path.stem] = json.loads(read_shared(path))
    return items


def report(home, *, since=None, until=None, now=None):
    from .usage_report import parse_bound

    now = now or dt.datetime.now(dt.UTC)
    try:
        begin = parse_bound(since, tz=None, end=False, now=now)
        end = parse_bound(until, tz=None, end=True, now=now) or now
    except (OverflowError, ValueError):
        raise ValidationError("Invalid usage period. Use ISO dates or a duration such as 7d.") from None
    end = min(end, now)
    if begin and begin >= end:
        raise ValidationError("Choose --since earlier than both --until and the current time.")
    days = defaultdict(dt.timedelta)
    leases = []
    try:
        for key, item in sorted(read_intervals(home).items()):
            start = dt.datetime.fromtimestamp(item["started_at"], dt.UTC)
            stop = dt.datetime.fromtimestamp(item["ended_at"], dt.UTC) if item["ended_at"] is not None else None
            if (stop or now) < start:
                raise BridgeError(
                    "The lease end precedes its start, so the duration is unknown. Check the profile clock and lease records.",
                    code="invalid_registry",
                )
            cursor = max(start, begin) if begin else start
            right = min(stop or now, end)
            if cursor >= right:
                continue
            duration = dt.timedelta()
            while cursor < right:
                midnight = dt.datetime.combine(cursor.date() + dt.timedelta(days=1), dt.time.min, dt.UTC)
                boundary = min(right, midnight)
                elapsed = boundary - cursor
                days[cursor.date().isoformat()] += elapsed
                duration += elapsed
                cursor = boundary
            leases.append(
                dict(
                    lease_digest=key,
                    mode=item["mode"],
                    start_source=item["start_source"],
                    size=item["size"],
                    started_at=utc(start),
                    ended_at=utc(stop) if stop else None,
                    duration_s=duration.total_seconds(),
                )
            )
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        raise BridgeError(
            "Could not read managed lease times. Check the profile's lease records.", code="invalid_registry"
        ) from None
    return dict(
        scope="standalone managed leases recorded in this profile",
        since=utc(begin) if begin else None,
        until=utc(end),
        total_s=sum(days.values(), dt.timedelta()).total_seconds(),
        days_utc={k: v.total_seconds() for k, v in sorted(days.items())},
        leases=leases,
        limit_s=None,
        remaining_s=None,
        reset_at=None,
        last_refusal=last_refusal(home),
    )


def quota(home):
    try:
        data = report(home)
    except BridgeError as exc:
        return dict(error_code=exc.code, next_command="dot_bridge usage --managed")
    return {key: data[key] for key in ("scope", "total_s", "limit_s", "remaining_s", "reset_at", "last_refusal")}


def record_capacity(home, mode, slot, exc):
    """Keep the existing slot backoff and preserve the typed evidence at the time of refusal."""
    from .env_access import AuditLog

    delay = slot.note_refused(exc.retry_after)
    try:
        AuditLog(home).record(
            dict(
                verb="managed_start_refused",
                ok=False,
                mode=mode,
                error_code=exc.code,
                http_status=exc.status_code,
                retry_after_s=delay,
                source="start_capacity_refusal",
            )
        )
    except (Timeout, OSError):
        # A reporting failure must not turn a confirmed service refusal into an unknown start.
        pass
    return delay


def last_refusal(home):
    from .env_access import AUDIT_SCHEMA_VERSION, AuditLog

    # Search the append-only log backwards without loading or decoding unrelated events.
    needle = b'"managed_start_refused"'
    try:
        with AuditLog(home).path.open("rb") as stream:
            if not os.fstat(stream.fileno()).st_size:
                return None
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                end = len(data)
                while (hit := data.rfind(needle, 0, end)) >= 0:
                    start = data.rfind(b"\n", 0, hit) + 1
                    stop = data.find(b"\n", hit, end)
                    end = start
                    if stop < 0:
                        continue
                    try:
                        item = json.loads(data[start:stop])
                    except (UnicodeError, ValueError):
                        continue
                    if (
                        isinstance(item, dict)
                        and item.get("v") == AUDIT_SCHEMA_VERSION
                        and item.get("verb") == "managed_start_refused"
                        and item.get("error_code") == "cloud_env_busy"
                    ):
                        return {
                            key: item.get(key)
                            for key in ("ts", "mode", "error_code", "source", "http_status", "retry_after_s")
                        }
    except OSError:
        pass
    return None


def render(data):
    lines = [
        f"{data['total_s'] / 3600:.3f} lease hours from {data['scope']}.",
        "Service allowance, remaining hours and reset are unknown.",
    ]
    for day, seconds in data["days_utc"].items():
        lines.append(f"{day} UTC  {seconds / 3600:.3f} h")
    for lease in data["leases"]:
        estimate = " (creation estimate)" if lease["start_source"] == "creation_estimate" else ""
        end = lease["ended_at"] or "release unobserved"
        lines.append(
            f"{lease['lease_digest']}  {lease['mode']}  {lease['started_at']}{estimate} to {end}  {lease['duration_s'] / 3600:.3f} h"
        )
    if refusal := data["last_refusal"]:
        lines.append(
            f"Last observed capacity refusal at {refusal['ts']} ({refusal['error_code']}). The retry delay then was {refusal['retry_after_s']} s."
        )
    return "\n".join(lines)
