# SPDX-License-Identifier: 0BSD
"""Advisory, per-profile Dot evidence. No WHAM fields or natural language gates."""

import json
import re
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

from .errors import redact_text
from .fileio import atomic_write_text

DAILY = "orbit_daily_limit"
WORKER = "dot_worker_limit"


def retry_hint(structured, text):
    if structured not in ("USAGE_LIMIT_EXCEEDED", "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"):
        return None
    match = re.search(r"\bTry again at \d{1,2}:\d{2} [AP]M\b", text)
    return match[0] if match else None


def remember(home, code, text, *, structured=None):
    """Only explicitly typed system notices and narrow clock hints may leave memory."""
    if not isinstance(home, Path) or not isinstance(text, str):
        return
    if code == WORKER:
        value = retry_hint(structured, text)
        if not value:
            return
    elif code == DAILY:
        value = redact_text(text)[:1024]
    else:
        return
    try:
        atomic_write_text(home / ".dot_bridge" / f"{code}.json", json.dumps([time.time(), value]), private=True)
    except OSError:
        pass


def _stamp(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts else None


def _plane(home, rows, plane, code, now):
    first = last = success = 0
    recoveries = []
    for at, row in rows:
        if row.get("error_code") == code or row.get("server_notice") == code:
            if last <= success:
                first = at
            last = at
        elif (
            row.get("status") == "completed"
            and not row.get("server_notice")
            and not row.get("error_code")
            and (
                row.get("plane") in (("dot_worker", "dot_worker_shared", "worker") if plane == "worker" else ("room",))
            )
        ):
            if last > success and at > last:
                recoveries.append((last, at))
            success = at
    hint = None
    try:
        at, value = json.loads((home / ".dot_bridge" / f"{code}.json").read_text(encoding="utf8"))
        if first and first - 120 <= at <= last + 120 and isinstance(value, str):
            hint = value
    except (ValueError, TypeError, OSError):
        pass
    observed = max(success, last)
    state = "unknown" if not observed or now - observed > 86400 else "refused" if last > success else "served"
    # Only consider tightly bracketed recoveries on separate days. Never parse notice text.
    mids = [(a + b) / 2 for a, b in recoveries if b - a <= 900]
    intervals = [b - a for a, b in zip(mids, mids[1:], strict=False) if abs(b - a - 86400) < 1800]
    estimate = None
    if state == "refused" and len(intervals) >= 2:
        target = mids[-1] + statistics.median(intervals)
        if now < target <= now + 86400:
            estimate = _stamp(target)
    return dict(
        state=state,
        limit_type=code if last else None,
        first_hit_at=_stamp(first),
        last_refusal_at=_stamp(last),
        last_success_at=_stamp(success),
        observed_at=_stamp(observed),
        source="server_notice" if plane == "room" else "worker",
        retry_hint=hint if plane == "worker" else None,
        notice=hint if plane == "room" else None,
        estimated_reset_at=estimate,
        last_recovery_bounds=[_stamp(t) for t in recoveries[-1]] if recoveries else None,
        confidence="low" if estimate else "unknown",
        allowance=None,
        remaining=None,
        reset_at=None,
    )


def snapshot(home, *, now=None, records=None):
    from .analytics import AnalyticsLedger

    now = time.time() if now is None else now
    scope = {}
    if records is None:
        records = AnalyticsLedger(home).read_records(since="7d", scope=scope)
    rows = []
    for row in records:
        if row.get("probe"):
            continue
        try:
            at = datetime.fromisoformat(row["ts"]).timestamp()
            if at <= now:
                rows.append((at, row))
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            continue
    rows.sort(key=lambda pair: pair[0])
    planes = {p: _plane(home, rows, p, c, now) for p, c in (("worker", WORKER), ("room", DAILY))}
    refused = [p for p in planes.values() if p["state"] == "refused"]
    states = {p["state"] for p in planes.values()}
    active = None
    try:
        root = home / ".dot_bridge" / "workers" / "registry.json"
        data = json.loads(root.read_text(encoding="utf8")) if root.exists() else {"workers": {}}
        active = sum(r.get("status") == "active" and r.get("origin") == "fork" for r in data["workers"].values())
    except (KeyError, ValueError, AttributeError, TypeError, OSError):
        pass
    activity = _activity(rows, now)
    return dict(
        provider="Dot",
        activity=activity,
        state="refused" if refused else "served" if "served" in states else "unknown",
        limit_type=refused[-1]["limit_type"] if refused else None,
        first_hit_at=min((p["first_hit_at"] for p in refused), default=None),
        last_refusal_at=max((p["last_refusal_at"] for p in refused), default=None),
        planes=planes,
        local_active_workers=active,
        worker_limit=None,
        verified_block=False,
        allowance=None,
        remaining=None,
        reset_at=None,
        coverage="Bridge activity, estimated coverage",
        partial=bool(
            scope.get("truncated_bytes")
            or scope.get("truncated_rows")
            or scope.get("read_error")
            or scope.get("malformed")
            or activity["unmeasured"]
        ),
    )


def _activity(rows, now):
    """read_records has already deduplicated terminal events by exchange and attempt."""
    totals = dict(
        worker_completions=0,
        room_completions=0,
        tool_pauses=0,
        cached_input=0,
        uncached_input=0,
        output=0,
        unmeasured=0,
        window="24h",
    )
    for at, row in rows:
        status = row.get("status")
        plane = row.get("plane")
        if at < now - 86400 or plane not in ("worker", "dot_worker", "dot_worker_shared", "room"):
            continue
        if status == "completed":
            totals["room_completions" if plane == "room" else "worker_completions"] += 1
        elif status != "tool_pause":
            continue
        if not row.get("response_digest") or row.get("estimated_tokens") or not row.get("usage_known"):
            totals["unmeasured"] += 1
            continue
        values = [row.get(k) for k in ("cached_input_tokens", "input_tokens", "output_tokens")]
        if any(type(v) is not int or v < 0 for v in values):
            totals["unmeasured"] += 1
            continue
        cached, inp, out = values
        if status == "tool_pause" and inp + out:
            totals["tool_pauses"] += 1
        totals["cached_input"] += min(cached, inp)
        totals["uncached_input"] += max(inp - cached, 0)
        totals["output"] += out
    return totals
