# SPDX-License-Identifier: 0BSD
"""What a pool knows about the Codex windows of its accounts. The counterpart of dot_limits for its second router.

Record service refusals with the reset time the windows showed then.
Fresh usage reads can reopen an account early without a test turn.
"""

import hashlib
import json
import secrets
import re
import sys
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

from filelock import Timeout

from .desktop_usage import blocked as usage_blocked
from .profile_locks import FileLock
from .dot_limits import _ensure_store, forced, scope
from .errors import BridgeError
from .fileio import atomic_write_text, read_shared

WORKER = "usage_limit_exceeded"
LEAST_S = 60  # Minimum scheduled delay without new evidence.
UNKNOWN_S = 900  # So long an account rests if nobody knows when its window opens.


def _path():
    return Path.home() / ".dot_bridge" / "accounts" / "codex_limit.json"


def _valid_row(row):
    if not isinstance(row, dict):
        return False
    for field in ("at", "until"):
        value = row.get(field)
        if type(value) not in (int, float):
            return False
        try:
            datetime.fromtimestamp(value, UTC)
        except (OSError, OverflowError, ValueError):
            return False
    return True


def _read(*, strict=False):
    try:
        rows = json.loads(read_shared(_path()))
        if not isinstance(rows, dict):
            raise ValueError("Invalid account store.")
        return {key: row for key, row in rows.items() if _valid_row(row)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def _stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


def remember(home, reset_at=None, *, retry_at=None):
    """The service refused this account. `reset_at`: ISO time at which its full windows open again."""
    if not (key := scope(home)):
        return
    now = time.time()
    due = reset_at or retry_at
    until = datetime.fromisoformat(due).timestamp() if due else now + UNKNOWN_S
    path = _path()
    recorded = None
    try:
        _ensure_store(path.parent)
        with _checks(recording=True) as (rows, data):
            accounts = data.setdefault("accounts", {})
            for name, row in list(rows.items()):
                if _deadline(row, accounts.get(name, {})) <= now:
                    del rows[name]
            # A clear followed by a new refusal can reproduce both timestamps.
            rows[key] = dict(
                at=now, until=max(until, now + LEAST_S), named=bool(reset_at), generation=secrets.token_hex(16)
            )
            if reset_at:
                rows[key]["reset"] = until
            atomic_write_text(path, json.dumps(rows), private=True)
            recorded = _stamp(rows[key]["until"])
            accounts[key] = dict(row=rows[key], start=time.monotonic(), boot=_boot())
    except (OSError, Timeout, ValueError):
        pass
    # The primary refusal may have committed before its optional check schedule failed.
    return recorded


CHECK_S = 300
CONFIRM_S = 5
_STORE_ERRORS = (OSError, Timeout, ValueError, TypeError, AttributeError)


def _schedule(*, strict=False):
    try:
        data = json.loads(read_shared(_path().with_name("codex_checks.json")))
        if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
            return data
        raise ValueError("Invalid usage check schedule.")
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        if strict:
            raise
    return {"accounts": {}}


def _boot():
    if sys.platform == "darwin":
        from .posix_install import boot_id

        return boot_id()
    from .replay import _boot_id

    return _boot_id()


def _deadline(row, check):
    # Older writers have no matching monotonic anchor. Retain their UTC deadline.
    if (
        isinstance(check, dict)
        and check.get("row") == row
        and type(start := check.get("start")) in (int, float)
        and check.get("boot") == _boot()
    ):
        elapsed = time.monotonic() - start
        if elapsed >= 0:
            drift = time.time() - row["at"] - elapsed
            if abs(drift) > 2:
                return row["until"] + drift
    return row["until"]


@contextmanager
def _checks(*, recording=False, timeout=3):
    """Keep scheduling data beside the old store, under the same lock."""
    path = _path()
    checks = path.with_name("codex_checks.json")
    with FileLock(str(path) + ".lock", timeout=timeout):
        rows = _read(strict=True)
        try:
            data = _schedule(strict=True)
        except (OSError, ValueError):
            if not recording:
                raise
            # A missing schedule must never prevent a 429 or erase a probe reservation.
            yield rows, {}
            return
        before = json.dumps(data)
        yield rows, data
        if json.dumps(data) != before:
            data["accounts"] = {k: v for k, v in data.get("accounts", {}).items() if k in rows}
            atomic_write_text(checks, json.dumps(data), private=True)


def reserve(homes):
    """One background lookup per user. Prefer the least recently read refusal."""
    with suppress(*_STORE_ERRORS):
        if not _read() or 0 <= time.monotonic() - _schedule(strict=True).get("probe", -CHECK_S) < CHECK_S:
            return
        keys = {key: home for home in homes if (key := scope(home))}
        with _checks(timeout=0) as (rows, data):
            now = time.monotonic()
            if 0 <= now - data.get("probe", -CHECK_S) < CHECK_S:
                return
            accounts = data.setdefault("accounts", {})
            due = {}
            for key in keys:
                if key not in rows or _deadline(rows[key], accounts.get(key)) <= time.time():
                    continue
                last = accounts.get(key, {}).get("read", -CHECK_S)
                if last > now or now - last >= CHECK_S:
                    due[key] = last if last <= now else -CHECK_S
            if due:
                key = min(due, key=due.get)
                data["probe"] = now
                accounts.setdefault(key, {})["read"] = now
                return keys[key]


def _open(raw):
    if not isinstance(raw, dict) or raw.get("error") or usage_blocked(raw):
        return False
    rate = raw.get("rate_limit")
    if not isinstance(rate, dict) or rate.get("allowed") is not True or rate.get("limit_reached", False) is not False:
        return False
    for name in ("primary_window", "secondary_window"):
        window = rate.get(name)
        used = window.get("used_percent") if isinstance(window, dict) else None
        if type(used) not in (int, float) or not 0 <= used < 100:
            return False
    return True


def ticket(home, *, strict=False):
    if isinstance(home, Path) and (rows := _read(strict=strict)) and (key := scope(home)) and key in rows:
        return key, rows[key]


def _ready(row, check):
    return isinstance(check, dict) and check.get("row") == row and check.get("ready") is True


def admit(home):
    """Consume one early retry under the shared lock, after pool selection."""
    try:
        before = ticket(home, strict=not forced())
    except (OSError, ValueError) as exc:
        error = BridgeError(
            "The pool could not read recorded Codex limits. No turn was sent. Run dot_bridge recovery status.",
            code="server_busy",
        )
        error.before_dispatch = True
        raise error from exc
    if not before or forced():
        return before
    key, row = before
    try:
        with _checks() as (rows, data):
            if key not in rows:
                return None
            # Selection may have raced another gateway taking the retry or recording a 429.
            current = rows[key]
            check = data["accounts"].get(key, {})
            if _ready(current, check):
                del check["ready"]
                check.pop("first", None)
                check["trial"] = time.monotonic()
            elif (until := _deadline(current, check)) > time.time():
                raise refusal(dict(retry_after=_stamp(until)))
            return key, current
    except _STORE_ERRORS as exc:
        # A damaged schedule cannot extend a refusal beyond its fallback deadline.
        if row["until"] <= time.time() and not blocked(health(home)):
            return None
        raise refusal(dict(retry_after=_stamp(row["until"]))) from exc


def served(before):
    """A completed turn supersedes the refusal seen before dispatch."""
    if before:
        key, row = before
        with suppress(*_STORE_ERRORS), FileLock(str(_path()) + ".lock", timeout=3):
            rows = _read(strict=True)
            if rows.get(key) == row:
                del rows[key]
                atomic_write_text(_path(), json.dumps(rows), private=True)


def observe(before, raw, *, started=None):
    if not before:
        return
    key, row = before
    with suppress(*_STORE_ERRORS), _checks() as (rows, data):
        if rows.get(key) != row:
            return
        check = data.setdefault("accounts", {}).setdefault(key, {})
        now = check["read"] = time.monotonic()
        first = check.get("first")
        if not _open(raw):
            check.pop("first", None)
            check.pop("ready", None)
        elif check.get("row") != row:
            data["accounts"][key] = dict(row=row, first=now, read=now)
        elif 0 <= now - check.get("trial", -CHECK_S) < CHECK_S:
            return
        elif first is None or now < first:
            check["first"] = now
        elif (now if started is None else started) - first >= CONFIRM_S:
            # Keep the old row visible to gateways that do not know about early retries.
            check["ready"] = True


def member_evidence(home):
    """Empty without a verified login, like dot_limits.member_evidence."""
    if not (key := scope(home)):
        return {}
    row = _read().get(key, {})
    check = _schedule()["accounts"].get(key) if row else None
    if _ready(row, check):
        return dict(member=key[:16], state="unknown", count=0, early_retry=True)
    if not row or (deadline := _deadline(row, check)) <= time.time():
        return dict(member=key[:16], state="unknown", count=0)
    reset = None
    if row.get("named"):
        # A 0.2.2 record retained only the scheduled deadline.
        try:
            reset = _stamp(row.get("reset", row["until"]))
        except (ValueError, TypeError, OverflowError, OSError):
            reset = None
    return dict(
        member=key[:16],
        state="refused",
        count=1,
        observed_at=_stamp(row["at"]),
        retry_after=_stamp(deadline),
        reset_at=reset,
    )


def pool_retry(states, fallback):
    """Absolute next retry, or None when a signed-in member may already serve."""
    deadlines = []
    for state in states:
        if state:
            if not blocked(state):
                return None
            deadlines.append(state["retry_after"])
    return min(deadlines, key=lambda stamp: datetime.fromisoformat(stamp), default=fallback)


health = member_evidence


def blocked(evidence):
    return evidence.get("state") == "refused" and not forced()


class RecordedLimit(BridgeError):
    """The pool deferred a turn using a previously recorded service refusal."""

    code = WORKER
    before_dispatch = True


def refusal(evidence):
    until = evidence["retry_after"]
    error = RecordedLimit(
        f"The pool is waiting after a recorded Codex usage limit. Retry at {until}. Force one try with x-dot-bridge-force: 1."
    )
    error.retry_at = until
    error.retry_after = max(1, datetime.fromisoformat(until).timestamp() - time.time())
    return error


def _public(key, row, *, accounts=None):
    check = (_schedule()["accounts"] if accounts is None else accounts).get(key)
    deadline = _deadline(row, check)
    if deadline <= time.time():
        return None
    ref = "codex-" + hashlib.sha256(json.dumps([key, row], sort_keys=True).encode()).hexdigest()[:32]
    return dict(
        account=key[:16],
        since=_stamp(row["at"]),
        until=_stamp(deadline),
        why="Recorded Codex usage limit" if row.get("named") else "Recorded Codex usage limit without a reset time",
        ref=ref,
        command=f"dot_bridge recovery clear {ref}",
        **({"early_retry": True} if _ready(row, check) else {}),
    )


def refusals(*, problems=None):
    rows = _read(strict=True)
    if not rows:
        return []
    try:
        accounts = _schedule(strict=True)["accounts"]
    except (OSError, ValueError):
        # The primary store still proves these refusals and supplies their UTC deadlines.
        accounts = {}
        if problems is not None:
            problems.append("Recorded refusals are available. Usage checks could not be read. Check codex_checks.json.")
    return [
        item
        for key, row in rows.items()
        if re.fullmatch("[a-f0-9]{64}", key) and (item := _public(key, row, accounts=accounts))
    ]


def clear(ref, apply):
    path = _path()
    stale = dict(status="stale", next_command="dot_bridge recovery status")
    try:
        try:
            path.stat()  # Avoid creating a store just to preview an absent refusal.
        except FileNotFoundError:
            return stale
        with FileLock(str(path) + ".lock", timeout=3):
            rows = _read(strict=True)
            accounts = _schedule()["accounts"] if rows else {}
            for key, row in rows.items():
                item = _public(key, row, accounts=accounts)
                if not item or item["ref"] != ref or not re.fullmatch("[a-f0-9]{64}", key):
                    continue
                if not apply:
                    return dict(item, status="preview", next_command=item["command"] + " --apply")
                del rows[key]
                atomic_write_text(path, json.dumps(rows), private=True)
                return dict(item, status="cleared")
    except _STORE_ERRORS:
        return dict(
            status="blocked",
            message="The pool could not clear the recorded limit. Check the current refusal.",
            next_command="dot_bridge recovery status",
        )
    return stale
