"""Per-account assign budget and cooldown, so gc_profile never feeds Colab's throttle.

Observed live: after a burst of 6-10 assigns in about 20 minutes, Colab
answers POST assign with 503 for 10-30 minutes, per account. Every further
attempt during that window may extend it. So:

* budget   - assigns (made or failed) per profile in a rolling window are
             counted from the ledger; at the limit, gc_profile refuses
             locally with `assign_budget_exhausted` and `retryAfterSeconds`.
* cooldown - a throttled assign writes <profile>/cooldown.json; every
             process honours it until it expires (15 min, doubling to 60).

`GC_PROFILE_ASSIGN_BUDGET` (default 8) and `GC_PROFILE_ASSIGN_WINDOW_MIN`
(default 20) tune the budget; `--force` (where offered) skips both checks.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from .config import Profile, profile_dir
from .errors import GcError
from .fsutil import iso, read_json, write_json

COOLDOWN_FIRST = timedelta(minutes=15)
COOLDOWN_MAX = timedelta(minutes=60)


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        return default
    return min(max(value, low), high)


def budget() -> tuple[int, timedelta]:
    return (_int_env("GC_PROFILE_ASSIGN_BUDGET", 8, 1, 100),
            timedelta(minutes=_int_env("GC_PROFILE_ASSIGN_WINDOW_MIN", 20, 1, 240)))


def _path(profile: Profile):
    return profile_dir(profile.name) / "cooldown.json"


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if value else None
    except ValueError:
        return None


def state(profile: Profile, *, now: datetime | None = None) -> dict:
    """{"cooldownUntil", "recentAssigns", "budget", "window", "retryAfterSeconds"} for a profile."""
    from . import ledger

    now = now or datetime.now(timezone.utc)
    limit, window = budget()
    since = now - window
    recent = []
    for item in ledger.entries():
        if item.get("profile") != profile.name or item.get("event") not in ("runtime.create", "runtime.create_failed"):
            continue
        at = _parse(item.get("at"))
        if at and at >= since:
            recent.append(at)
    cooldown = read_json(_path(profile), default={}) or {}
    until = _parse(cooldown.get("until"))
    retry_after = 0
    if until and until > now:
        retry_after = int((until - now).total_seconds())
    elif len(recent) >= limit:
        retry_after = int((min(recent) + window - now).total_seconds()) + 1
    return {"cooldownUntil": cooldown.get("until") if until and until > now else None,
            "recentAssigns": len(recent), "budget": limit, "windowMinutes": int(window.total_seconds() // 60),
            "retryAfterSeconds": max(0, retry_after)}


def check(profile: Profile) -> None:
    """Refuse locally, before calling Google, when the account is cooling down or over budget."""
    current = state(profile)
    if current["cooldownUntil"]:
        raise GcError("throttled", f"Profile '{profile.name}' is cooling down after Colab throttled it "
                      f"(until {current['cooldownUntil']}).",
                      hint="Use another profile (gc_profile up --profiles a,b) or wait; --force ignores this.",
                      details={"retryAfterSeconds": current["retryAfterSeconds"], "perAccount": True})
    if current["recentAssigns"] >= current["budget"]:
        raise GcError("assign_budget_exhausted",
                      f"Profile '{profile.name}' made {current['recentAssigns']} assigns in "
                      f"{current['windowMinutes']} min; more would likely get it throttled.",
                      hint="Use another profile, wait, or raise GC_PROFILE_ASSIGN_BUDGET; --force ignores this.",
                      details={"retryAfterSeconds": current["retryAfterSeconds"], "perAccount": True})


def note_throttled(profile: Profile) -> dict:
    previous = read_json(_path(profile), default={}) or {}
    last = timedelta(seconds=int(previous.get("seconds", 0)))
    span = min(COOLDOWN_MAX, last * 2) if last else COOLDOWN_FIRST
    until = datetime.now(timezone.utc) + span
    record = {"until": iso(until), "seconds": int(span.total_seconds()), "since": iso()}
    write_json(_path(profile), record)
    return record


def note_success(profile: Profile) -> None:
    try:
        _path(profile).unlink()
    except FileNotFoundError:
        pass
