# SPDX-License-Identifier: 0BSD
"""Account-scoped Dot evidence and worker admission. No WHAM fields or natural language gates."""

import hashlib
import heapq
import json
import logging
import math
import os
import re
import secrets
import statistics
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path

from filelock import Timeout

from .machine_rules import duration, limit_times
from .profile_locks import FileLock
from .agent_spec import ERROR_CODES
from .errors import redact_text
from .fileio import atomic_write_text, read_shared

log = logging.getLogger(__name__)

DAILY = "orbit_daily_limit"
DAILY_MESSAGE = ERROR_CODES[DAILY]
WORKER = "dot_worker_limit"
# "3:36 AM", "03:36", or a date before it: "Dec 26th, 2026 3:36 AM".
_CLOCK = re.compile(
    r"\bTry again at (?:([A-Z][a-z]{2,8})\.? ([0-3]?[0-9])(?:st|nd|rd|th)?,? (20[0-9]{2}),? (?:at )?)?"
    r"((?:0?[1-9]|1[0-2]):[0-5][0-9] [AP]M|(?:[01][0-9]|2[0-3]):[0-5][0-9])(?=[.!]?(?:\s*$))"
)
_MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


def daily_notice(*envelopes):
    for item in envelopes:
        metadata = item.get("message_metadata")
        if item.get("server_notice") == DAILY or isinstance(metadata, dict) and metadata.get("server_notice") == DAILY:
            return True
    return False


def _date(match):
    """The day that the service named, None without one. ValueError for a day that does not exist."""
    name, day, year, _ = match.groups()
    if not name:
        return None
    month = [n for n in _MONTHS if name in (n, n[:3], n[:4])]
    if len(month) != 1:
        raise ValueError(name)
    return datetime(int(year), _MONTHS.index(month[0]) + 1, int(day), tzinfo=UTC)


def retry_hint(structured, text, observed=None):
    """The time that the service named. A date that was over before `observed` tells nothing about the end."""
    if structured not in (
        WORKER,
        "DOT_WORKER_LIMIT",
        "USAGE_LIMIT_EXCEEDED",
        "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED",
    ):
        return None
    if not isinstance(text, str) or text.count("Try again at ") != 1:
        return None
    match = _CLOCK.search(text)
    try:
        if not match:
            return None
        if (
            _date(match)
            and observed is not None
            and _minutes_back(_retry_at(match[0], observed), observed) > NOW_MINUTES
        ):
            return None
    except ValueError:
        return None
    return match[0]


# A zone-less service clock is never trusted to block for longer than this without a real re-probe.
MAX_LOCAL_BLOCK_SECONDS = 3600
# A clock without seconds names a minute that has already begun, and the clock of this PC can be some minutes
# wrong. A clock of the present minute, or of these minutes before it, means now and not tomorrow.
NOW_MINUTES = 5
NOW_RETRY_SECONDS = 45


def _minutes_back(target, observed):
    return int(observed // 60 - target // 60)


def _retry_at(hint, observed):
    # Resolve a missing date against the original observation, including on replay.
    match = _CLOCK.search(hint)
    clock, _, period = match[4].partition(" ")
    hour, minute = map(int, clock.split(":"))
    if period:
        hour = hour % 12 + (12 if period == "PM" else 0)
    if day := _date(match):
        return day.replace(hour=hour, minute=minute).timestamp()
    seen = datetime.fromtimestamp(observed, UTC)
    target = seen.replace(hour=hour, minute=minute, second=0, microsecond=0)
    back = _minutes_back(target.timestamp(), observed)
    if back > NOW_MINUTES:
        target += timedelta(days=1)
    elif back <= NOW_MINUTES - 1440:  # Shortly after midnight, 11:58 PM belongs to the day before.
        target -= timedelta(days=1)
    return target.timestamp()


def _recheck_at(target, observed, since=None):
    """Block locally until the service clock or one hour after the start of the wait, whichever is earlier.

    A clock that is over at the refusal asks for a short pause."""
    if target <= observed:
        return observed + NOW_RETRY_SECONDS
    return min(target, (observed if since is None else since) + MAX_LOCAL_BLOCK_SECONDS)


def attach_retry(error, structured, message, *, source="ListTurns"):
    error.limit_source = source
    error.retry_observed = time.time()
    hint = retry_hint(structured, message, error.retry_observed)
    if hint:
        error.retry_hint = hint
        if error.retry_after is not None:
            return
        target = _retry_at(hint, error.retry_observed)
        error.retry_after = _recheck_at(target, error.retry_observed) - error.retry_observed


def _retry_fields(hint, observed, now, source="ListTurns", *, since=None):
    target = _retry_at(hint, observed)
    recheck = _recheck_at(target, observed, since)
    return dict(
        retry_after=_stamp(recheck),
        retry_in_s=max(0, math.ceil(recheck - now)),
        reset_in_s=max(0, math.ceil(target - now)),
        retry_after_source=source if recheck == target else "bridge recheck",
        reset_at=_stamp(target),
        reset_source=source,
        reset_precision="minute",
        reset_basis="worker clock without zone, read in UTC",
        reset_hint=hint,
        retry_hint=f"Retry at {_stamp(recheck)}",
        observed_at=_stamp(observed),
        age_s=max(0, int(now - observed)),
        probe_due=recheck <= now,
        **({"availability": "probably open again"} if now >= target else {}),
    )


def retry_fields(exc):
    """Follow typed worker wrappers without ever inspecting exception text."""
    for _ in range(8):
        if exc is None:
            break
        if fields := getattr(exc, "limit_fields", None):
            return {**fields, **limit_times(fields, time.time())}
        if getattr(exc, "retry_hint", None) and hasattr(exc, "retry_observed"):
            return _retry_fields(
                exc.retry_hint, exc.retry_observed, time.time(), getattr(exc, "limit_source", "ListTurns")
            )
        exc = getattr(exc, "__cause__", None)
    return {}


def refresh_age(data):
    """Recompute freshness when a client reads a saved refusal."""
    if data.get("retry_after") and data.get("observed_at"):
        now = time.time()
        observed = datetime.fromisoformat(data["observed_at"]).timestamp()
        deadline = datetime.fromisoformat(data["retry_after"]).timestamp()
        if data.get("reset_at") and data.get("retry_after_source") != "probe reservation":
            deadline = _recheck_at(deadline, observed)
            data["retry_after"] = _stamp(deadline)
        data["age_s"] = max(0, int(now - observed))
        data["retry_after_ms"] = max(0, math.ceil((deadline - now) * 1000))
        data.update(limit_times(dict(data, retry_at=data["retry_after"]), now))
        if hint := data.get("retry_hint"):
            if hint.startswith("Try again at "):
                data.setdefault("reset_hint", hint)
            data["retry_hint"] = "Retry at " + data["retry_after"]
    return data


SERVICE_CODE = "USAGE_LIMIT_EXCEEDED"
_REQUEST = ContextVar("dot_request", default=None)


@contextmanager
def request(*, force=False, token=None):
    mark = _REQUEST.set((force, token or secrets.token_hex(16)))
    try:
        yield
    finally:
        _REQUEST.reset(mark)


def forced():
    return bool(_REQUEST.get() and _REQUEST.get()[0])


def refusal_text(data, *, option="force=true", pooled=False, routed=None):
    since = data.get("first_hit_at") or data.get("observed_at")
    facts = ["worker turns refused since " + since[11:16] + " UTC"] if since else []
    if data.get("service_code"):
        facts.append("service code " + data["service_code"])
    if data.get("daily"):
        facts.append("daily Dot limit per the Dot app's notice")
    message = "Dot usage limit reached for this account"
    if facts:
        message += " (" + "; ".join(facts) + ")"
    message += ". "
    times = limit_times(data, time.time())
    if reset := times.get("reset_at"):
        clock = (data.get("reset_hint") or data.get("retry_hint") or "").removeprefix("Try again at ") or reset[11:16]
        # A time that names its day is shown with the day.
        read = reset[:16].replace("T", " ") if clock[:1].isalpha() else reset[11:16]
        remaining = duration(times["reset_in_s"])
        message += f"The service's reset time {clock} is read as {read} UTC ({remaining} remaining). "
        if data.get("retry_after") and data["retry_after"] < reset:
            message += "The bridge rechecks within an hour of the refusal instead of waiting for that time. "
    else:
        message += "The service gave no reset time. "
    retry = times.get("retry_at")
    if retry:
        retry = f"{retry} ({duration(times['retry_in_s'])} remaining)"
    if routed:
        if not reset and retry:
            message += f"Bridge will try the next request after {retry}. "
        return message + f"Routed to pool member {routed}."
    if workspace := data.get("workspace"):
        message += workspace["message"] + " "
    elif pooled:
        message += "No other eligible pool member is available for this request. "
    elif option.startswith("x-dot"):
        message += "Configure .dot_bridge/dot-pools.json and run dot_bridge serve --dot-pool <pool-id>. "
    if retry:
        message += ("Retry after " if reset else "Bridge will try the next request after ") + retry + ". "
    if forced() or data.get("forced"):
        return message.rstrip()
    return message + f"Force one try with {option}."


def identity(creds):
    if not isinstance(getattr(creds, "account_id", None), str) or not getattr(creds, "claims", None):
        return None
    account = creds.account_id.strip().casefold()
    claim = getattr(creds.claims, "chatgpt_account_id", None)
    user = getattr(creds.claims, "chatgpt_user_id", None)
    if (
        account
        and isinstance(claim, str)
        and claim.strip().casefold() == account
        and isinstance(user, str)
        and user.strip()
    ):
        return json.dumps(["dot-user-v1", account, user.strip().casefold()])
    return None


def scope(home):
    from .auth import load_auth_file
    from .errors import AuthError

    try:
        pair = identity(load_auth_file(home))
        return hashlib.sha256(pair.encode()).hexdigest() if pair else None
    except (AuthError, OSError, ValueError):
        return None


def _read(path, *, strict=False):
    try:
        data = json.loads(read_shared(path))
        if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("accounts"), dict):
            return data["accounts"]
        if strict:
            raise ValueError("Invalid account store.")
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        if strict:
            raise
    return {}


def _path(home, code):
    if code == WORKER:
        return Path.home() / ".dot_bridge" / "accounts" / f"{code}.json"
    return home / ".dot_bridge" / f"{code}.json"


def _merge_legacy(home, code, key, shared):
    if code != WORKER:
        return shared
    from .errors import ValidationError
    from .profiles import discover_profiles
    from .worker_plane import _known_registries, _registry_directory

    homes = {home}
    try:
        homes.update(profile.codex_home for profile in discover_profiles())
    except (ValidationError, OSError):
        pass
    homes.update(root.parent.parent for root in _known_registries(_registry_directory()))
    newest = shared
    now = time.time()
    reservation = shared if shared.get("probe_until", 0) > now else None
    for candidate in sorted(homes):
        legacy = _read(candidate / ".dot_bridge" / f"{code}.json").get(key, {})
        if legacy and (not newest or legacy["at"] > newest["at"]):
            newest = legacy
        until = legacy.get("probe_until", 0)
        if (
            reservation is not shared
            and until > now
            and until > (reservation or {}).get("probe_until", 0)
            and not (shared.get("probe_finished") and shared.get("probe") == legacy.get("probe"))
        ):
            reservation = legacy
    if not newest.get("count") or not reservation or reservation is newest:
        return newest
    # A legacy reservation can be newer than the refusal that made its probe due.
    # A later observed event settles that legacy probe. Keep a current shared dispatch
    # until its callback, even when a newly discovered home supplies newer evidence.
    if reservation is not shared and reservation["probe_until"] - PROBE_SECONDS < newest["at"]:
        return newest
    merged = {k: v for k, v in newest.items() if k != "probe_finished"}
    for field in ("probe", "probe_until", "probe_pid", "probe_dispatch"):
        merged[field] = reservation.get(field)
    return merged


def _account(home, code, key):
    row = _read(_path(home, code)).get(key, {})
    if _merge_legacy(home, code, key, row) is row:
        return row
    return _update(home, code, key, lambda existing: existing)


def _ensure_store(folder):
    from .analytics import _ensure_private_dir

    _ensure_private_dir(folder)


def _store_lock(path):
    _ensure_store(path.parent)
    return FileLock(str(path) + ".lock", timeout=3)


def _update(home, code, key, change):
    path = _path(home, code)
    try:
        with _store_lock(path):
            try:
                accounts = _read(path, strict=True)
            except ValueError:
                # A store from another version may have a format we cannot update.
                return _merge_legacy(home, code, key, {})
            shared = accounts.get(key, {})
            new = change(_merge_legacy(home, code, key, shared))
            if new != shared:
                accounts[key] = new
                atomic_write_text(path, json.dumps(dict(version=1, accounts=accounts)), private=True)
            return new
    except (OSError, Timeout):
        return _merge_legacy(home, code, key, _read(path).get(key, {}))


def _wait(row):
    """The start, step and end of the current wait. A refusal within the wait does not move it."""
    since, step = row.get("wait_since", row["at"]), row.get("wait_step", row["count"])
    if hint := retry_hint(WORKER, row.get("hint")):
        return since, step, _recheck_at(_retry_at(hint, row["at"]), row["at"], since)
    return since, step, since + min(MAX_LOCAL_BLOCK_SECONDS, 600 * 2 ** min(3, step - 1))


def _record(home, code, key, at, *, success=False, source=None, hint=None, turn=None):
    digest = hashlib.sha256(turn.encode()).hexdigest() if turn else None

    def change(old):
        seen = old.get("seen", [])
        if digest and digest in seen:
            if (
                digest == old.get("turn")
                and hint
                and hint != old.get("hint")
                and (at > old["at"] or (at == old["at"] and not old.get("hint")))
            ):
                return dict(old, at=at, hint=hint, source=source)
            return old
        if digest:
            seen = (seen + [digest])[-256:]
        if at < old.get("at", 0):
            # Concurrent writers can take the lock in reverse observation order.
            # Count distinct turns without replacing newer evidence or undoing a success.
            if digest and not success and old.get("count") and at > (old.get("success") or 0):
                return dict(old, first=min(at, old["first"]), count=old["count"] + 1, seen=seen)
            # Success closes the episode. With no lower bound for the preceding
            # episode, a delayed refusal cannot safely be assigned to this recovery.
            return old
        # Retain the latest refusal / first success pair across subsequent
        # observations. A later success alone is not a recovery anchor.
        recovery = old.get("recovery")
        recovery_first = old.get("recovery_first")
        reset = old.get("recovered_reset")
        if success:
            if old.get("count") and at > old["at"]:
                recovery = [old["at"], at]
                recovery_first = old.get("first")
                hint_before = retry_hint(WORKER, old.get("hint"))
                named = _retry_at(hint_before, old["at"]) if hint_before else None
                reset = named if named and named <= at else None
            return dict(
                at=at,
                success=at,
                count=0,
                seen=seen,
                recovery=recovery,
                recovery_first=recovery_first,
                recovered_reset=reset,
            )
        count = old.get("count", 0) + 1
        since, step, end = _wait(old) if old.get("count") else (at, 0, at)
        within = at < end
        known = retry_hint(WORKER, old.get("hint")) if old.get("count") else None
        # A refusal without a clock does not withdraw the reset time that the service named before.
        kept = within or bool(known and _retry_at(known, old["at"]) > at)
        return dict(
            wait_since=since if within else at,
            wait_step=step if within else step + 1,
            at=at,
            first=old.get("first", at),
            success=old.get("success"),
            recovery=recovery,
            recovery_first=recovery_first,
            recovered_reset=reset,
            count=count,
            source=old.get("source") if kept and not hint else source,
            hint=hint or (old.get("hint") if kept else None),
            turn=digest,
            seen=seen,
        )

    return _update(home, code, key, change)


def room_success(home):
    if isinstance(home, Path):
        remember_success(home, scope(home), code=DAILY)


def remember_success(home, key, *, code=WORKER, observed=None, turn=None):
    if key:
        _record(home, code, key, observed or time.time(), success=True, turn=turn)


PROBE_SECONDS = 600
PROBE_GRACE_SECONDS = 60
PASS_SECONDS = 300


def _probe_dead(row):
    """A denied process query or reused PID is not death evidence."""
    pid = row.get("probe_pid")
    if type(pid) is not int or not 0 < pid < 2**31 or pid == os.getpid():
        return False
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 87
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def _retire_probe(row, now):
    until = row.get("probe_until", 0)
    expired = until <= now
    if until and (expired or (now >= until - PROBE_SECONDS + PROBE_GRACE_SECONDS and _probe_dead(row))):
        cleared = {k: v for k, v in row.items() if k not in ("probe", "probe_pid", "probe_until", "probe_dispatch")}
        if expired and row.get("probe_dispatch"):
            cleared["probe_finished"] = True
        return cleared
    return row


def _recovery_fields(row, now):
    result = {}
    bounds = row.get("recovery")
    if isinstance(bounds, list) and len(bounds) == 2 and all(type(t) in (int, float) and 0 < t <= now for t in bounds):
        result["last_recovery_bounds"] = [_stamp(t) for t in bounds]
        reset = row.get("recovered_reset")
        if type(reset) in (int, float) and bounds[0] <= reset <= bounds[1]:
            result["last_named_reset_at"] = _stamp(reset)
        first = row.get("recovery_first")
        if type(first) in (int, float) and 0 < first <= bounds[0]:
            result["last_recovery_first_hit_at"] = _stamp(first)
    return result


def worker_recovery(home):
    """Read only the current login's recovery evidence for the worker listing."""
    if not (key := scope(home)):
        return {}
    try:
        shared = _read(_path(home, WORKER), strict=True).get(key, {})
        row = _merge_legacy(home, WORKER, key, shared)
        if not row:
            return {}
        if type(row["at"]) not in (int, float) or type(row["count"]) is not int or row["count"] < 0:
            raise ValueError
        fields = _recovery_fields(row, time.time())
        if row.get("recovery") is not None and "last_recovery_bounds" not in fields:
            raise ValueError
        if row.get("recovery_first") is not None and "last_recovery_first_hit_at" not in fields:
            fields["recovery_error"] = "Invalid first refusal in worker recovery evidence."
        return fields
    except (AttributeError, KeyError, OSError, TypeError, ValueError, OverflowError):
        return {"recovery_error": "Could not read worker recovery evidence for this account."}


def _state(home, key, code, now, *, row=None):
    if row is None:
        row = _account(home, code, key)
    if not row:
        return {}
    at = row["at"]
    count = row["count"]
    state = "unknown" if not 0 <= now - at <= 86400 else "refused" if count else "served"
    if code == WORKER and count and now >= at + MAX_LOCAL_BLOCK_SECONDS:
        state = "unknown"
    result = dict(
        state=state,
        member=key[:16],
        count=count,
        observed_at=_stamp(at),
        first_hit_at=_stamp(row.get("first")),
        last_refusal_at=_stamp(at) if count else None,
        last_success_at=_stamp(row.get("success")),
        source=row.get("source"),
        limit_type=code if count else None,
        reset_at=None,
    )
    result.update(_recovery_fields(row, now))
    if not count or code != WORKER or now < at:
        return result
    if row.get("probe_finished") or (row.get("probe_dispatch") and row.get("probe_until", 0) <= now):
        result.update(state="unknown", probe_due=False)
        return result
    result.update(service_code=SERVICE_CODE, daily=_state(home, key, DAILY, now).get("state") == "refused")
    since, _, deadline = _wait(row)
    if hint := retry_hint(WORKER, row.get("hint")):
        result.update(_retry_fields(hint, at, now, row["source"], since=since))
    else:
        result.update(retry_after=_stamp(deadline), retry_after_source="bridge backoff", probe_due=deadline <= now)
    if until := _retire_probe(row, now).get("probe_until"):
        result.update(
            probe_owner="recorded" if row.get("probe_pid") else "legacy",
            probe_until=_stamp(until),
            probe_due=False,
            retry_after=_stamp(max(until, now + 1)),
            retry_after_source="probe reservation",
        )
        if result.get("retry_hint"):
            result["retry_hint"] = "Retry at " + result["retry_after"]
    return result


def _workspace(home, data, now, *, redact_members=False):
    """Report only confirmed peers of this login. Never use the summary for admission."""
    if data.get("state") != "refused" or not data.get("member"):
        return {}
    from .auth import load_auth_file
    from .errors import AuthError, ValidationError
    from .profiles import discover_profiles

    try:
        current = load_auth_file(home)
        profiles = discover_profiles()
    except (AuthError, ValidationError, ValueError, OSError):
        return {}
    current_pair = identity(current)
    if not current_pair or hashlib.sha256(current_pair.encode()).hexdigest()[:16] != data["member"]:
        return {}
    workspace_id = current.account_id.strip().casefold()
    members = {data["member"]: data}
    for candidate in {profile.codex_home for profile in profiles} - {home}:
        try:
            creds = load_auth_file(candidate)
        except (AuthError, ValueError, OSError):
            continue
        pair = identity(creds)
        if not pair or creds.account_id.strip().casefold() != workspace_id:
            continue
        key = hashlib.sha256(pair.encode()).hexdigest()
        if key[:16] in members:
            continue
        state = _state(candidate, key, WORKER, now)
        if state.get("state") != "refused":
            return {}
        members[key[:16]] = state
    if len(members) < 2:
        return {}
    rows = [
        dict(
            member=f"Member {index}" if redact_members else member,
            next_check=_stamp(now) if row["probe_due"] else row["retry_after"],
            reset_at=row.get("reset_at"),
        )
        for index, (member, row) in enumerate(sorted(members.items()), 1)
    ]
    # Keep the historical hint on the member, even after the recheck comes due.
    earliest = min(max(row["reset_at"] or row["next_check"], row["next_check"]) for row in rows)
    estimate = "probe due now" if earliest == _stamp(now) else earliest
    checks = ", ".join(f"{row['member']} next check {row['next_check']}" for row in rows)
    message = (
        f"All known workspace members are refused. {checks}. "
        f"Earliest likely recovery {estimate} (estimate using reset hints or local checks)."
    )
    return {"workspace": dict(all_refused=True, members=rows, earliest_recovery=earliest, message=message)}


def health(home):
    key = scope(home)
    now = time.time()
    data = _state(home, key, WORKER, now) if key else {}
    return data | _workspace(home, data, now)


def fleet_force(home, token=None):
    """A fleet CLI invocation can emit many HTTP requests. Bind its pass to this refusal only."""
    key = scope(home)
    now = time.time()
    observed = _account(home, WORKER, key) if key else {}
    if not key or not blocked(_state(home, key, WORKER, now)):
        return None
    issued = token is None
    value = token or secrets.token_hex(16)

    def update(row):
        if not row.get("count") or any(row.get(k) != observed.get(k) for k in ("turn", "at", "count", "hint")):
            return row
        times = row.get("pass_times", {})
        pending = [p for p in row.get("passes", []) if p in times and 0 <= now - times[p] < PASS_SECONDS]
        if issued:
            pending = (pending + [value])[-32:]
            times = {**times, value: now}
        elif value in pending:
            pending.remove(value)
            row = dict(row, consumed=receipt)
        return dict(row, passes=pending, pass_times={p: times[p] for p in pending})

    receipt = secrets.token_hex(16)
    result = _update(home, WORKER, key, update)
    if issued:
        return value if value in result.get("passes", []) else None
    return result.get("consumed") == receipt


def blocked(data):
    return (
        bool(data.get("probe_owner") or (data.get("state") == "refused" and not data.get("probe_due"))) and not forced()
    )


def refusal(data):
    from .worker_plane import DotWorkerLimitError

    delay = max(1, datetime.fromisoformat(data["retry_after"]).timestamp() - time.time())
    exc = DotWorkerLimitError(
        refusal_text(data, option="--force"),
        retry_after=delay,
        method=data.get("source"),
        codex_error_info=SERVICE_CODE,
    )
    exc.limit_fields = data
    exc.before_dispatch = True
    return exc


def member_evidence(home):
    """The evidence of this login alone, without its workspace peers. Empty without a verified login."""
    key = scope(home)
    return _state(home, key, WORKER, time.time()) | {"member": key[:16]} if key else {}


def admit(home, *, claim=False, dispatch=False, test_due=None):
    """Reserve a due probe on acquisition and consume it once at turn dispatch."""
    key = scope(home)
    if not key or forced():
        return
    now = time.time()
    observed = _account(home, WORKER, key)
    data = _state(home, key, WORKER, now, row=observed)
    if not blocked(data) and not data.get("probe_due"):
        return
    if test_due and (data.get("probe_due") or data.get("probe_owner")):
        test_due()
        return admit(home)
    token = (_REQUEST.get() or (False, None))[1]
    dispatch_id = secrets.token_hex(16) if dispatch else None
    if dispatch and not token:
        token = dispatch_id

    def reserve(row):
        state = _state(home, key, WORKER, now, row=row)
        if not blocked(state) and not state.get("probe_due"):
            return row
        row = _retire_probe(row, now)
        if row.get("probe_until"):
            if dispatch and token == row.get("probe") and not row.get("probe_dispatch"):
                return dict(row, probe_dispatch=dispatch_id)
        elif state.get("probe_due"):
            return dict(
                row, probe=token, probe_pid=os.getpid(), probe_until=now + PROBE_SECONDS, probe_dispatch=dispatch_id
            )
        return row

    if token and (claim or dispatch):
        row = _update(home, WORKER, key, reserve)
        if dispatch:
            if row.get("probe_dispatch") == dispatch_id:
                return dispatch_id
        elif row.get("probe") == token and not row.get("probe_dispatch"):
            return
    elif data.get("probe_due") or (token and token == observed.get("probe") and not observed.get("probe_dispatch")):
        return
    current = _state(home, key, WORKER, now)
    if blocked(current) or current.get("probe_due"):
        raise refusal(current | _workspace(home, current, now))


def finish_probe(home, key, dispatch_id):
    if key and dispatch_id:

        def finish(row):
            if row.get("probe_dispatch") != dispatch_id:
                return row
            return {**row, "probe_finished": True, "probe_until": 0}

        _update(home, WORKER, key, finish)


def remember_daily_worker(home):
    """A typed daily refusal ended a worker turn. Test this member before returning to it."""
    if key := scope(home):
        _record(home, WORKER, key, time.time(), source="server_notice")


def remember_worker(home, error, *, turn=None, key=None):
    if not isinstance(home, Path) or error is None or getattr(error, "unconfirmed_limit", False):
        return
    hint = getattr(error, "retry_hint", None)
    at = getattr(error, "retry_observed", None) or time.time()
    key = key or scope(home)
    reason = str(getattr(error, "codex_error_info", None) or getattr(error, "rpc_code", None) or "").upper()
    if reason not in (SERVICE_CODE, "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED", "DOT_WORKER_LIMIT"):
        return
    if getattr(error, "before_dispatch", False):
        return
    if key:
        from .asb import RPC_METHODS

        source = getattr(error, "limit_source", None) or str(getattr(error, "method", "")).rsplit("/", 1)[-1]
        if source not in {m.rsplit("/", 1)[-1] for m in RPC_METHODS.values()}:
            source = "worker"
        _record(home, WORKER, key, at, turn=turn, source=source, hint=hint)
        now = time.time()
        data = _state(home, key, WORKER, now)
        error.limit_fields = data | _workspace(home, data, now)
        if forced():
            error.limit_fields["forced"] = True
        if not getattr(error, "retry_after_from_header", False) and (retry := error.limit_fields.get("retry_after")):
            error.retry_after = max(1, datetime.fromisoformat(retry).timestamp() - time.time())
        return
    remember(home, WORKER, hint or "", structured=WORKER, observed=at, source=getattr(error, "limit_source", None))


def remember(home, code, text, *, structured=None, observed=None, source=None):
    """Only explicitly typed system notices and narrow clock hints may leave memory."""
    if not isinstance(home, Path) or not isinstance(text, str):
        return
    if code == WORKER:
        hint = retry_hint(structured, text, observed or time.time())
        if not hint and structured != WORKER:
            return
        # Legacy strings could have come from Attach. Only tagged clocks establish provenance.
        value = {"source": source or ("ListTurns" if hint else "worker"), "hint": hint}
    elif code == DAILY:
        if key := scope(home):
            _record(home, code, key, observed or time.time(), source="server_notice")
            return
        value = redact_text(text)[:1024]
    else:
        return
    # An unreadable login cannot replace verified evidence from any login.
    if _read(home / ".dot_bridge" / f"{code}.json"):
        return
    try:
        atomic_write_text(
            home / ".dot_bridge" / f"{code}.json", json.dumps([observed or time.time(), value]), private=True
        )
    except OSError:
        pass


def _stamp(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts else None


def _plane(home, rows, plane, code, now, *, verify_login=True):
    key = scope(home) if verify_login else None
    if key:
        # Unscoped analytics can describe activity but cannot establish this login's health.
        rows = []
    first = last = success = 0
    recoveries = []
    for at, row in rows:
        if row.get("probe"):
            continue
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
    retry = {}
    try:
        at, value = json.loads(read_shared(home / ".dot_bridge" / f"{code}.json"))
        if not key and type(at) in (int, float) and now - 86400 <= at <= now and at > success:
            tagged = (
                code == WORKER and isinstance(value, dict) and value.get("source") in ("ListTurns", "Attach", "worker")
            )
            if tagged or (code == DAILY and isinstance(value, str)):
                if at > last:
                    if last <= success:
                        first = at
                    last = at
                if code == DAILY:
                    hint = value
                elif value["source"] in ("ListTurns", "Attach") and last - at <= 120:
                    hint = retry_hint(WORKER, value.get("hint"))
                    if hint:
                        retry = _retry_fields(hint, at, now, value["source"])
            elif first and first - 120 <= at <= last + 120 and isinstance(value, str):
                hint = value
    except (ValueError, TypeError, OSError):
        pass
    observed = max(success, last)
    state = "unknown" if not observed or now - observed > 86400 else "refused" if last > success else "served"
    if code == WORKER and state == "refused" and now - last >= MAX_LOCAL_BLOCK_SECONDS:
        state = "unknown"
    # Only consider tightly bracketed recoveries on separate days. Never parse notice text.
    mids = [(a + b) / 2 for a, b in recoveries if b - a <= 900]
    intervals = [b - a for a, b in zip(mids, mids[1:], strict=False) if abs(b - a - 86400) < 1800]
    estimate = None
    if state == "refused" and len(intervals) >= 2:
        target = mids[-1] + statistics.median(intervals)
        if now < target <= now + 86400:
            estimate = _stamp(target)
    result = dict(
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
    result.update(retry)
    if key:
        result.update(_state(home, key, code, now))
    elif code == WORKER and last > success and MAX_LOCAL_BLOCK_SECONDS <= now - last <= 86400:
        result["probe_due"] = True
    if result.get("probe_owner") and result["state"] == "unknown":
        result["state"] = "probing"
    if result.get("probe_due"):
        result["probe_command"] = "dot_bridge dot-worker probe"
        if result["state"] == "unknown":
            result["state"] = "probe_due"
    return result


def quota(home):
    """Expose account health without private notice text."""
    from .slot_holders import local_holders

    now = time.time()

    result = {"dot": "unknown", "reason": "Dot publishes no balance"}
    if holders := local_holders(home):
        result["holders"] = holders
    planes, _ = _planes(home, now, since=_stamp(now - 86400))
    result.update(_workspace(home, planes["worker"], now))
    for name, plane in planes.items():
        if plane["state"] not in ("refused", "probe_due") and not plane.get("member"):
            continue
        item = {
            key: plane[key]
            for key in (
                "state",
                "limit_type",
                "source",
                "observed_at",
                "retry_after",
                "retry_after_source",
                "count",
                "member",
                "first_hit_at",
                "last_refusal_at",
                "last_recovery_bounds",
                "last_recovery_first_hit_at",
                "last_success_at",
                "reset_at",
                "reset_source",
                "reset_basis",
                "reset_precision",
                "availability",
                "daily",
                "service_code",
                "probe_due",
                "probe_command",
            )
            if key in plane
        }
        if item.get("probe_due"):
            item.pop("retry_after", None)
            item.pop("retry_after_source", None)
        if item.get("member"):
            result["reason"] = "Based on observed Dot turns."
        item["age_s"] = int(now - datetime.fromisoformat(item["observed_at"]).timestamp())
        result.setdefault("limits", {})[name] = item
    from .managed_usage import last_refusal

    if refusal := last_refusal(home):
        result.setdefault("limits", {})["managed_compute"] = {
            "last_refusal": refusal,
            "limit_s": None,
            "reset_at": None,
        }
    return result


def _planes(home, now, *, since, scope=None, records=None):
    from .analytics import AnalyticsLedger

    if records is None:
        records = AnalyticsLedger(home).read_records(since=since, scope=scope, with_turn_starts=True)
    rows = _timed_rows(records, now)
    ordinary = [(at, r) for at, r in rows if not r.get("probe") and at >= now - 7 * 86400]
    planes = {p: _plane(home, ordinary, p, c, now) for p, c in (("worker", WORKER), ("room", DAILY))}
    return planes, rows


def _timed_rows(records, now):
    rows = []
    for row in records:
        try:
            instant = datetime.fromisoformat(row["ts"])
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=UTC)
            at = instant.timestamp()
            if at <= now:
                rows.append((at, row))
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            continue
    rows.sort(key=lambda pair: pair[0])
    return rows


def snapshot(home, *, now=None, records=None, scope=None, redact_members=False):
    from .slot_holders import local_holders

    now = time.time() if now is None else now
    scope = {} if scope is None else scope
    planes, rows = _planes(home, now, since=None, scope=scope, records=records)
    refused = [p for p in planes.values() if p["state"] == "refused"]
    states = {p["state"] for p in planes.values()}
    overall = next((s for s in ("refused", "probing", "probe_due", "served") if s in states), "unknown")
    active = None
    try:
        root = home / ".dot_bridge" / "workers" / "registry.json"
        data = json.loads(read_shared(root)) if root.exists() else {"workers": {}}
        active = sum(r.get("status") == "active" and r.get("origin") == "fork" for r in data["workers"].values())
    except (KeyError, ValueError, AttributeError, TypeError, OSError):
        pass
    activity = _activity(rows, now)
    return dict(
        provider="Dot",
        **_workspace(home, planes["worker"], now, redact_members=redact_members),
        activity=activity,
        policy_refusals=_policy_refusals(rows, now),
        worker_usage=_worker_usage(rows, planes["worker"], now),
        state=overall,
        limit_type=refused[-1]["limit_type"] if refused else None,
        first_hit_at=min((p["first_hit_at"] for p in refused), default=None),
        last_refusal_at=max((p["last_refusal_at"] for p in refused), default=None),
        planes=planes,
        local_active_workers=active,
        **({"holders": holders} if (holders := local_holders(home)) else {}),
        worker_limit=None,
        verified_block=False,
        allowance=None,
        remaining=None,
        reset_at=planes["worker"].get("reset_at"),
        coverage="Bridge activity, estimated coverage",
        partial=bool(
            scope.get("truncated_bytes")
            or scope.get("truncated_rows")
            or scope.get("read_error")
            or scope.get("malformed")
            or activity["unmeasured"]
        ),
    )


WORKER_PLANES = ("worker", "dot_worker", "dot_worker_shared")
WINDOW_SECONDS = 86400
FALLBACK_TOKENS = 500_000_000
FALLBACK_BASIS = "500M fallback"
# The smallest window that the service ever served was 65 times as large. Less before a refusal was none.
FEW_TOKENS = FALLBACK_TOKENS // 100
# What an estimate and the pairing of its rows look at. Whole rows take about four times the memory of the file.
ESTIMATE_FIELDS = (
    "ts",
    "turn_started_at",
    "plane",
    "status",
    "error_code",
    "server_notice",
    "probe",
    "winner",
    "usage_known",
    "estimated_tokens",
    "total_tokens",
    "profile",
    "account",
    "pool",
    "client_scope",
    "logical_request_digest",
    "attempt_digest",
    "response_digest",
    "submission_digest",
)
# And what the whole report of `quota` looks at, with its cost estimate.
QUOTA_FIELDS = (
    *ESTIMATE_FIELDS,
    "input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "peak_input_tokens",
    "tier_tokens",
    "context",
    "model",
    "model_calls",
    "turn_id",
    "server_duration_ms",
    "usage_partial",
    "member_usage",
    "reason",
    "is_throttled",
)


def _policy_refusals(rows, now):
    count = 0
    last_at = None
    for at, row in rows:
        # The MCP call receipt describes delivery of an error already owned by its worker.
        if row.get("plane") == "agent" or at < now - 7 * 86400:
            continue
        # The logical terminal already includes a policy decision from either physical hedge branch.
        if row.get("winner") is False and row.get("reason") in ("primary", "hedge"):
            continue
        members = sum(
            member.get("error_code") == "cyber_policy"
            for member in (row.get("member_usage") or [])
            if isinstance(member, dict)
        )
        refused = members or int(row.get("error_code") == "cyber_policy")
        if refused:
            count += refused
            last_at = _stamp(at)
    return dict(count=count, last_at=last_at, window="7d")


def _worker_turns(rows, now):
    for at, row in rows:
        if row.get("plane") not in WORKER_PLANES or at > now:
            continue
        opened = at
        if row.get("turn_started_at") and row.get("error_code") != WORKER:
            try:
                instant = datetime.fromisoformat(row["turn_started_at"])
                opened = min(at, (instant if instant.tzinfo else instant.replace(tzinfo=UTC)).timestamp())
            except (TypeError, ValueError, OSError, OverflowError):
                pass
        yield opened, row, at


def _worker_usage(rows, worker, now, *, ordered_turns=None, counter=None):
    """Replay first observed turns. A named reset or observed recovery can cut a window short."""
    hits = {worker.get("last_recovery_first_hit_at"), worker.get("first_hit_at")}
    resets = {worker.get("last_named_reset_at"), worker.get("reset_at")}
    turns = []
    for hit in filter(None, hits):
        at = datetime.fromisoformat(hit).timestamp()
        turns.append((at, {"error_code": WORKER}, at))
    for reset in filter(None, resets):
        at = datetime.fromisoformat(reset).timestamp()
        turns.append((at, None, at))
    if ordered_turns is None:
        turns.extend(_worker_turns(rows, now))
        ordered = sorted(turns, key=lambda turn: turn[0])
    else:
        ordered = heapq.merge(sorted(turns, key=lambda turn: turn[0]), ordered_turns, key=lambda turn: turn[0])
    counter = counter if counter is not None else WorkerUsage()
    for at, row, finished in ordered:
        if at > now:
            counter.next_marker = min(at, counter.next_marker)
            break
        counter.add(at, row, finished, now)
    return counter.summary(now)


class WorkerUsage:
    """Fold worker turns and reset markers in opening order, including late completions."""

    def __init__(self):
        self.samples = []
        self.through = -math.inf
        self.next_marker = math.inf
        self.reset()

    def reset(self):
        self.start = None
        self.tokens = self.estimated = self.requests = self.unmeasured = self.recent = 0
        self.refused = False

    def add(self, at, row, finished, now):
        # A plain start carries no charge. The next charge (or summary) applies
        # the same expiry, and a later terminal may still refer to this start.
        if row and row.get("status") == "started" and not row.get("total_tokens") and not row.get("error_code"):
            return
        self.through = at
        if row is None or (self.start is not None and at >= self.start + WINDOW_SECONDS):
            self.reset()
        if row is None:
            return
        count = row.get("total_tokens")
        known = row.get("usage_known") and not row.get("estimated_tokens") and type(count) is int and count >= 0
        hit = row.get("error_code") == WORKER
        served = row.get("status") in ("completed", "tool_pause")
        if served or known and count:
            if self.refused and served:
                self.reset()
            if self.start is None:
                self.start = at
            self.requests += 1
            pause_estimate = (
                served
                and row.get("status") == "tool_pause"
                and row.get("estimated_tokens")
                and type(count) is int
                and count > 0
            )
            if known or pause_estimate:
                if pause_estimate:
                    self.estimated += count
                    self.unmeasured += 1
                self.tokens += count
                if finished > now - 3600:
                    self.recent += count
            else:
                self.unmeasured += 1
        if hit:
            if not self.refused and self.tokens:
                self.samples.append(self.tokens)
            self.refused = True

    def summary(self, now):
        if self.start is not None and now >= self.start + WINDOW_SECONDS:
            self.through = max(self.through, self.start + WINDOW_SECONDS)
            self.reset()
        # The service names no size. It refused two accounts between 437 and 585 million tokens, and each of them once
        # after many more. So the usual full window counts. A few tokens before a refusal were no window.
        full = [n for n in self.samples if n >= max(FEW_TOKENS, max(self.samples) / 4)]
        level = round(statistics.median(full)) if full else FALLBACK_TOKENS
        beyond = self.start is not None and self.tokens >= level and not self.refused
        percent = None
        if self.start is not None:
            percent = 100.0 if self.refused else min(100.0, 100 * self.tokens / level)
        end = self.start + WINDOW_SECONDS if self.start is not None else None
        empty = None
        if self.refused or beyond:
            pass  # It is full, or already larger than usual. Then no pace tells its end.
        elif self.recent:
            eta = now + (level - self.tokens) * 3600 / self.recent
            if eta <= end:
                empty = eta
        threshold = next((n for n in (95, 80) if percent is not None and percent >= n), None)
        return dict(
            tokens=self.tokens,
            **({"estimated_tokens": self.estimated} if self.estimated else {}),
            requests=self.requests,
            unmeasured=self.unmeasured,
            since=_stamp(self.start),
            basis="first observed turn",
            estimated_at=_stamp(now),
            tokens_at_refusals=self.samples,
            estimated_limit_tokens=level,
            limit_basis="median of full windows" if full else FALLBACK_BASIS,
            estimated_end_at=_stamp(end),
            estimated_empty_at=_stamp(empty),
            limit_met=self.refused,
            beyond_usual_window=beyond,
            last_hour_tokens=self.recent,
            estimated_percent=round(percent, 1) if percent is not None else None,
            warning=threshold is not None,
            warning_threshold=threshold,
            coverage="retained local worker traffic",
        )


def clock_text(at):
    """A moment in UTC, and beside it the time on the clock of this computer if that is another one."""
    when = datetime.fromtimestamp(at, UTC)
    here = when.astimezone()
    text = f"{when:%H:%M} UTC on {when:%Y-%m-%d}"
    if here.utcoffset():
        text += f" ({here:%H:%M} here{f' on {here:%Y-%m-%d}' if here.date() != when.date() else ''})"
    return text


def pace_text(usage):
    """When this window is full at the present pace, in words that nobody takes for a promise."""
    if usage["limit_met"]:
        return "The service refused, so this window is full."
    if usage["beyond_usual_window"]:
        return "No estimate: this window is already larger than usual and can be full at any time."
    if at := usage["estimated_empty_at"]:
        at = datetime.fromisoformat(at).timestamp()
        return f"Estimate: at the pace of the last hour full at {clock_text(at)}."
    if usage["last_hour_tokens"]:
        return "Estimate: at the pace of the last hour this window ends before it is full."
    return "No estimate: no measured use in the last hour."


def pool_full_at(homes):
    """When the last of these accounts is full at its present pace. None if one of them has no such time."""
    times = []
    for home in homes:
        if blocked(health(home)):
            times.append(time.time())
            continue
        at = repeated_estimate(home)["estimated_empty_at"]
        if not at:
            return None
        times.append(datetime.fromisoformat(at).timestamp())
    return max(times, default=None)


def new_warnings(home, usage, surface):
    threshold = usage["warning_threshold"]
    if threshold is None:
        return []
    path = home / ".dot_bridge" / f"quota-{surface}.json"
    try:
        with _store_lock(path):
            try:
                sent = json.loads(read_shared(path))
            except (OSError, ValueError):
                sent = {}
            if not isinstance(sent, dict):
                sent = {}
            # A late terminal may reveal an earlier first turn. Every alert already
            # issued inside this window still counts, including after a restart.
            levels = [n for n in (80, 95) if n <= threshold and str(sent.get(str(n), "")) < usage["since"]]
            if levels:
                sent.update({str(n): usage["estimated_at"] for n in levels})
                atomic_write_text(path, json.dumps(sent), private=True)
            return levels
    except (OSError, Timeout):
        usage["warning_delivery"] = "could not save threshold notification"
        return []


def worker_window(home, *, verify_login=True, timed_rows=None, ordered_turns=None, counter=None):
    """Local worker evidence. A cold routing candidate uses only its retained observations."""
    from .analytics import AnalyticsLedger

    now = time.time()
    rows = (
        timed_rows
        if timed_rows is not None
        else _timed_rows(AnalyticsLedger(home).read_records(with_turn_starts=True, fields=ESTIMATE_FIELDS), now)
    )
    worker = _plane(
        home,
        ((at, r) for at, r in rows if not r.get("probe") and at >= now - 7 * 86400),
        "worker",
        WORKER,
        now,
        verify_login=verify_login,
    )
    return worker, _worker_usage(rows, worker, now, ordered_turns=ordered_turns, counter=counter)


def worker_estimate(home, *, timed_rows=None, ordered_turns=None, counter=None):
    return worker_window(home, timed_rows=timed_rows, ordered_turns=ordered_turns, counter=counter)[1]


def _indexed_usage(home, read, *, wait):
    import sqlite3

    with _turnstiles_lock:
        gate = _turnstiles.setdefault(home, _Turnstile())
    # A completed turn must not wait behind an estimate just to measure unread bytes.
    if not gate.index_lock.acquire(blocking=wait):
        return None
    try:
        if time.monotonic() >= gate.index_retry_at:
            try:
                return read(home)
            except (OSError, sqlite3.Error):
                gate.index_retry_at = time.monotonic() + 60
        return None
    finally:
        gate.index_lock.release()


def repeated_estimate(home):
    """Prefer the gateway index and keep counting from the ledger if it is unavailable."""
    from .placement import worker_usage

    usage = _indexed_usage(home, worker_usage, wait=True)
    return worker_estimate(home) if usage is None else usage


# About 0.1 s of reading. No answer waits for more than that.
BACKGROUND_BYTES = 2 * 2**20


def _much_unread(home):
    from .placement import unread_usage

    size = _indexed_usage(home, unread_usage, wait=False)
    return size is None or size > BACKGROUND_BYTES


class _Turnstile:
    """One estimate at a time for each home, and one that waits."""

    def __init__(self):
        self.lock = threading.Lock()
        self.index_lock = threading.Lock()
        self.index_retry_at = -math.inf
        self.waiting = False
        self.slow = False  # A thread makes the index, which takes long after its reading is done, too.


_turnstiles = {}
_turnstiles_lock = threading.Lock()


def _after_fork():
    global _turnstiles, _turnstiles_lock
    _turnstiles, _turnstiles_lock = {}, threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def warn_after_turn(home, entry, quota_log=None):
    """Warn at the levels that the estimate passes now, or soon after if the ledger has to be read first.

    A process can end before it warned. The levels already given are on disk, so the next turn gives the others.
    """
    if entry["plane"] not in WORKER_PLANES or not entry["total_tokens"]:
        return
    with _turnstiles_lock:
        # Only a gateway gives a log, and it has many turns to come. Another process may end after this one.
        repeated = quota_log is not None or home in _turnstiles
        turnstile = _turnstiles.setdefault(home, _Turnstile())
        if turnstile.waiting:
            return  # The estimate that waits has not read yet: it counts this turn too.
        turnstile.waiting = True
    if repeated and (turnstile.slow or _much_unread(home)):
        turnstile.slow = True
        try:
            threading.Thread(
                target=_warn_quietly, args=(home, turnstile, quota_log), name="quota-estimate", daemon=True
            ).start()
            return
        except RuntimeError:
            turnstile.slow = False  # No thread is left, or the process ends.
    _warn(home, turnstile, repeated, quota_log)


def _warn_quietly(home, turnstile, quota_log):
    try:
        _warn(home, turnstile, True, quota_log)
    except Exception:
        log.debug("Could not update Dot quota warnings", exc_info=True)
    finally:
        turnstile.slow = False


def _warn(home, turnstile, repeated, quota_log):
    from .events import publish

    with turnstile.lock:
        turnstile.waiting = False
        usage = repeated_estimate(home) if repeated else worker_estimate(home)
        for level in (80, 95):
            if (usage["warning_threshold"] or 0) >= level:
                publish(home, f"quota.estimate{level}", "Dot worker", since=usage["since"])
        if quota_log:
            for level in new_warnings(home, usage, "gateway"):
                quota_log(
                    dict(event="dot_quota_estimate", estimated_threshold=level, estimated_window_start=usage["since"])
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
        if row.get("probe") or at < now - 86400 or plane not in ("worker", "dot_worker", "dot_worker_shared", "room"):
            continue
        if status == "completed":
            totals["room_completions" if plane == "room" else "worker_completions"] += 1
        elif status != "tool_pause":
            continue
        # Both exchange IDs support replay deduplication. Legacy unkeyed room estimates do not.
        keyed = row.get("response_digest") or row.get("submission_digest")
        if not keyed or row.get("estimated_tokens") or not row.get("usage_known"):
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
