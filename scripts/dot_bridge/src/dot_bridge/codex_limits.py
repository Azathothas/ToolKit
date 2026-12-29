# SPDX-License-Identifier: 0BSD
"""What a pool knows about the Codex windows of its accounts. The counterpart of dot_limits for its second router.

Only a refusal of the service is recorded, with the reset time that the windows then showed. Nothing here asks an account,
and there is no test turn: after the time is over, the next real request tries it.
"""

import json
import time
from datetime import UTC, datetime
from pathlib import Path

from filelock import Timeout

from .profile_locks import FileLock
from .dot_limits import _ensure_store, scope
from .errors import BridgeError
from .fileio import atomic_write_text, read_shared

WORKER = "usage_limit_exceeded"
LEAST_S = 60  # So long an account rests in any case.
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


def remember(home, reset_at=None):
    """The service refused this account. `reset_at`: ISO time at which its full windows open again."""
    if not (key := scope(home)):
        return
    now = time.time()
    until = datetime.fromisoformat(reset_at).timestamp() if reset_at else now + UNKNOWN_S
    path = _path()
    try:
        _ensure_store(path.parent)
        with FileLock(str(path) + ".lock", timeout=3):
            rows = {name: row for name, row in _read(strict=True).items() if row.get("until", 0) > now}
            rows[key] = dict(at=now, until=max(until, now + LEAST_S), named=bool(reset_at))
            atomic_write_text(path, json.dumps(rows), private=True)
    except (OSError, Timeout, ValueError):
        pass  # The account refuses the next request again, without any cost.


def member_evidence(home):
    """Empty without a verified login, like dot_limits.member_evidence."""
    if not (key := scope(home)):
        return {}
    row = _read().get(key, {})
    if row.get("until", 0) <= time.time():
        return dict(member=key[:16], state="unknown", count=0)
    until = _stamp(row["until"])
    return dict(
        member=key[:16],
        state="refused",
        count=1,
        observed_at=_stamp(row["at"]),
        retry_after=until,
        reset_at=until if row.get("named") else None,
    )


health = member_evidence


def blocked(evidence):
    return evidence.get("state") == "refused"


class RecordedLimit(BridgeError):
    """The pool deferred a turn using a previously recorded service refusal."""

    code = WORKER
    before_dispatch = True


def refusal(evidence):
    until = evidence["retry_after"]
    error = RecordedLimit(f"The pool is waiting after a recorded Codex usage limit. Retry at {until}.")
    error.retry_at = until
    error.retry_after = max(1, datetime.fromisoformat(until).timestamp() - time.time())
    return error
