"""Per-account assign budget and cooldown, so gc_profile never feeds Colab's throttle.

Observed live: after a burst of 6-10 assigns in about 20 minutes, Colab
answers POST assign with 503 for 9-27 minutes, per account. Every further
attempt during that window may extend it. So:

* budget   - assigns (made, failed, or of unknown outcome) per profile in a
             rolling window are counted from the ledger, once per `nbh`;
             one that failed before its POST went out is not; at the limit,
             gc_profile refuses locally with `assign_budget_exhausted` and
             `retryAfterSeconds`. The default (5) stays under the observed
             onset (6).
* cooldown - a throttled assign writes <profile>/cooldown.json; every
             process honours it until it expires (30 min, doubling to 60).
* lock     - `assign_lock()` serializes check + POST + record per profile,
             so parallel `up`s cannot all pass the check and burst together.

`GC_PROFILE_ASSIGN_BUDGET` (default 5) and `GC_PROFILE_ASSIGN_WINDOW_MIN`
(default 20) tune the budget; `--force` (where offered) skips the checks.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

from .config import Profile, profile_dir
from .errors import GcError
from .fsutil import iso, locked, read_json, write_json

COOLDOWN_FIRST = timedelta(minutes=30)
COOLDOWN_MAX = timedelta(minutes=60)
DEFAULT_BUDGET = 5
# Long enough for the slowest assign (the public API's operation waits 10 min).
ASSIGN_LOCK_SECONDS = 900


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        return default
    return min(max(value, low), high)


def budget() -> tuple[int, timedelta]:
    return (_int_env("GC_PROFILE_ASSIGN_BUDGET", DEFAULT_BUDGET, 1, 100),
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
    # One attempt per nbh, from its intent on: an assign whose outcome is not
    # known yet (its intent is still open) may well have reached Colab. Not
    # counted: one that failed before its POST (posted: false), adoptions,
    # which assign nothing, and records of a runtime assigned at an unknown
    # earlier time (`reconciled`, `assignedAt: null`): written when found, not
    # when assigned; and a runtime listed again after the ledger recorded its
    # end (`relisted`, `assignedAt: null`: runtimes.reopen_relisted).
    events = ("runtime.assigning", "runtime.create", "runtime.create_failed")
    rows = [item for item in ledger.entries()
            if item.get("profile") == profile.name and item.get("event") in events
            and item.get("purpose") not in ("adopt", "reconciled", "relisted")
            and not ("assignedAt" in item and item["assignedAt"] is None)]
    unposted = {item.get("nbh") for item in rows
                if item.get("event") == "runtime.create_failed" and item.get("posted") is False and item.get("nbh")}
    attempts: dict = {}
    for index, item in enumerate(rows):
        if item.get("nbh") in unposted:
            continue
        at = _parse(item.get("at"))
        if at and at >= since:
            attempts.setdefault(item.get("nbh") or index, at)
    recent = list(attempts.values())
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


def assign_lock(profile: Profile):
    """Held around budget check + assign + ledger record, per profile."""
    return locked(profile_dir(profile.name) / "locks" / "assign.lock", timeout=ASSIGN_LOCK_SECONDS)


def assign_busy(profile: Profile, warn=None) -> bool:
    """Whether another process holds the profile's assign lock right now (an `up`, or a pass-through `colab new`,
    which records the session it creates once it ends). Not waited for: a lock that cannot be had at once.
    A lock that cannot be taken for another reason (an I/O error) is said through `warn` and read as busy:
    what the caller skips is retried by its next run."""
    try:
        with locked(profile_dir(profile.name) / "locks" / "assign.lock", timeout=0):
            return False
    except GcError as error:
        if error.reason == "lock_timeout":
            return True
        problem = error.message
    except OSError as error:
        problem = f"{type(error).__name__}: {error}"
    (warn or (lambda text: print(f"warn: {text}", file=sys.stderr)))(
        f"{profile.name}: cannot check its assign lock ({problem}); treating it as held")
    return True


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
