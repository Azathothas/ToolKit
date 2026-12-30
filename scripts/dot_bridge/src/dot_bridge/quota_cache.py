# SPDX-License-Identifier: 0BSD
"""Last Codex quota preflight per CODEX_HOME, so `doctor` can advise without a live call.

File: `$CODEX_HOME/.dot_bridge/quota-preflight.json`, version 1. It keeps only the
admission fields (no headers, no account data).
"""

from __future__ import annotations

import datetime as dt
import math
import json
from pathlib import Path
from typing import Any

from .fileio import atomic_write_text as _atomic_write_text
from .fileio import read_shared

CACHE_VERSION = 1
_KEYS = (
    "source",
    "asb_nulls",
    "diagnostic_windows",
    "allowed",
    "limit_reached",
    "primary_used_percent",
    "secondary_used_percent",
    "five_hour_window",
    "weekly_window",
    "rate_limit_reached_type",
    "workspace_credits",
)


def cache_path(codex_home: Path) -> Path:
    return codex_home / ".dot_bridge" / "quota-preflight.json"


def store_preflight(codex_home: Path, snapshot: dict[str, Any], *, now: dt.datetime | None = None) -> None:
    from .analytics import _ensure_private_dir

    stamp = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "version": CACHE_VERSION,
        "fetched_at": stamp,
        "preflight": {k: snapshot.get(k) for k in _KEYS},
    }
    _ensure_private_dir(cache_path(codex_home).parent)
    _atomic_write_text(cache_path(codex_home), json.dumps(payload, indent=2) + "\n")


def load_preflight(codex_home: Path) -> dict[str, Any] | None:
    """Return {"fetched_at", "preflight"} or None. An unreadable or foreign file reads as absent."""
    try:
        payload = json.loads(read_shared(cache_path(codex_home)))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("version") != CACHE_VERSION
        or not isinstance(payload.get("fetched_at"), str)
        or not isinstance(payload.get("preflight"), dict)
    ):
        return None
    return {"fetched_at": payload["fetched_at"], "preflight": payload["preflight"]}


def reset_due(snapshot, fetched_at, now):
    """Invalidate a refusal once per reset crossed since observation."""
    if snapshot.get("allowed") is not False and not snapshot.get("limit_reached"):
        return False
    for name in ("five_hour_window", "weekly_window"):
        window = snapshot.get(name)
        stamp = window.get("reset_at") if isinstance(window, dict) else None
        if (
            isinstance(stamp, str)
            and reset_passed(stamp, now=now)
            and (fetched_at is None or not reset_passed(stamp, now=fetched_at))
        ):
            return True
    return False


def reset_passed(reset_at: str | None, *, now: dt.datetime | None = None) -> bool:
    if not reset_at:
        return False
    try:
        when = dt.datetime.fromisoformat(reset_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.UTC)
    return when <= (now or dt.datetime.now(dt.UTC))


_WINDOW_NAMES = {"five_hour": "5-hour", "weekly": "weekly"}


def full_windows(snapshot, *, now=None):
    """What a reading shows of the Codex windows, and the names of the full ones that have not reset."""
    from .analytics import codex_summary

    if not isinstance(snapshot, dict):
        return {}, []
    summary = codex_summary(snapshot)
    windows, full = {}, []
    for name, key in (("five_hour", "window_5h"), ("weekly", "window_week")):
        used, reset = summary[key]["used_percent"], summary[key]["resets_at"]
        if used is None:
            continue
        windows[name] = dict(used_percent=used, reset_at=reset)
        if used >= 100 and not reset_passed(reset, now=now):
            full.append(name)
    return windows, full


def codex_limit(snapshot, code, *, retry_after=None, now=None, pool=False):
    """One form for each Codex limit: the public code, the message and the fields.

    The service can name the workspace credits although only a window is full. The windows decide.
    Without a reading of the windows nothing is guessed, and the code of the service stays."""
    from .machine_rules import duration, limit_times

    now = now or dt.datetime.now(dt.UTC)
    windows, full = full_windows(snapshot, now=now)
    used = ", ".join(f"{_WINDOW_NAMES[name]} {window['used_percent']:g}%" for name, window in windows.items())
    # Every full window must reset before the service takes a turn again.
    resets = [windows[name]["reset_at"] for name in full]
    reset = max((dt.datetime.fromisoformat(stamp).astimezone(dt.UTC) for stamp in resets if stamp), default=None)
    reset = reset.replace(microsecond=0) if reset and all(resets) else None
    if full:
        names = " and ".join(_WINDOW_NAMES[name] for name in full)
        facts = f"Full: {names} window (used: {used}). "
        if reset:
            remaining = duration(math.ceil((reset - now).total_seconds()))
            facts += f"It resets at {reset:%Y-%m-%d %H:%M} UTC ({remaining} remaining)."
        else:
            facts += "The service gave no reset time."
    elif windows:
        facts = f"No window that could be read is full (used: {used}). "
        facts += (
            "The service reports that the workspace is out of credits. Its members share them."
            if code == "out_of_workspace_credits"
            else "The service gave no reason and no reset time."
        )
    else:
        facts = "The usage windows could not be read, so the full window and its reset are unknown."
    due = reset
    if due is None and isinstance(retry_after, (int, float)) and retry_after > 0:
        due = now + dt.timedelta(seconds=retry_after)
    step = f" Retry after {due.isoformat(timespec='seconds')}." if due else " Check the windows with dot_bridge quota."
    if pool or reset:
        step = ""
    elif due:
        remaining = duration(math.ceil((due - now).total_seconds()))
        step = f" Retry after {due.isoformat(timespec='seconds')} ({remaining} remaining)."
    fields = dict(
        service_code=code,
        full_windows=full,
        windows=windows or None,
        reset_at=reset.isoformat() if reset else None,
        retry_after=due.isoformat(timespec="seconds") if due else None,
        retryable=False,
    )
    fields.update(limit_times(fields, now.timestamp()))
    return "usage_limit_exceeded" if full else code, f"Codex limit reached. {facts}{step}", fields
