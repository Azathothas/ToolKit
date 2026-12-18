# SPDX-License-Identifier: 0BSD
"""Account-scoped Dot evidence and worker admission. No WHAM fields or natural language gates."""

import hashlib
import json
import os
import re
import secrets
import statistics
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path

from filelock import FileLock, Timeout

from .agent_spec import ERROR_CODES
from .errors import redact_text
from .fileio import atomic_write_text

DAILY = "orbit_daily_limit"
DAILY_MESSAGE = ERROR_CODES[DAILY]
WORKER = "dot_worker_limit"
_CLOCK = re.compile(
    r"\bTry again at (?:(?:0?[1-9]|1[0-2]):[0-5][0-9] [AP]M|(?:[01][0-9]|2[0-3]):[0-5][0-9])(?=[.!]?(?:\s*$))"
)


def daily_notice(*envelopes):
    for item in envelopes:
        metadata = item.get("message_metadata")
        if item.get("server_notice") == DAILY or isinstance(metadata, dict) and metadata.get("server_notice") == DAILY:
            return True
    return False


def retry_hint(structured, text):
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
    return match[0] if match else None


def _retry_at(hint, observed):
    # Resolve the date once against the UTC observation, never against the reader's local clock.
    clock, _, period = hint.removeprefix("Try again at ").partition(" ")
    hour, minute = map(int, clock.split(":"))
    if period:
        hour = hour % 12 + (12 if period == "PM" else 0)
    seen = datetime.fromtimestamp(observed, UTC)
    target = seen.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return (target if target > seen else target + timedelta(days=1)).timestamp()


def attach_retry(error, structured, message, *, source="ListTurns"):
    error.limit_source = source
    error.retry_observed = time.time()
    hint = retry_hint(structured, message)
    if hint:
        error.retry_hint = hint
        error.retry_after = _retry_at(hint, error.retry_observed) - error.retry_observed


def _retry_fields(hint, observed, now, source="ListTurns"):
    target = _retry_at(hint, observed)
    if target <= now:
        return {}
    return dict(
        retry_after=_stamp(target),
        retry_after_source=source,
        reset_at=_stamp(target),
        reset_source=source,
        reset_precision="minute",
        reset_basis="service clock without zone, read as UTC",
        retry_hint=hint,
        observed_at=_stamp(observed),
        age_s=max(0, int(now - observed)),
    )


def retry_fields(exc):
    """Follow typed worker wrappers without ever inspecting exception text."""
    for _ in range(8):
        if exc is None:
            break
        if fields := getattr(exc, "limit_fields", None):
            return dict(fields)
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
        data["age_s"] = max(0, int(now - datetime.fromisoformat(data["observed_at"]).timestamp()))
        data["retry_after_ms"] = max(0, int((datetime.fromisoformat(data["retry_after"]).timestamp() - now) * 1000))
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
    if reset := data.get("reset_at"):
        message += f"Resets at {reset[11:16]} UTC (service clock without zone, read as UTC). "
    else:
        message += "The service gave no reset time. "
    if routed:
        if not data.get("reset_at") and data.get("retry_after"):
            message += f"Bridge will try the next request after {data['retry_after']}. "
        return message + f"Routed to pool member {routed}."
    if pooled:
        message += "No other eligible pool member is available for this request. "
    elif option.startswith("x-dot"):
        message += "Configure .dot_bridge/dot-pools.json and run dot_bridge serve --dot-pool <pool-id>. "
    if retry := data.get("retry_after"):
        message += (
            ("Retry after " if data.get("reset_at") else "Bridge will try the next request after ") + retry + ". "
        )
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
        data = json.loads(path.read_text(encoding="utf8"))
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
    return home / ".dot_bridge" / f"{code}.json"


def _store_lock(path):
    from .analytics import _ensure_private_dir

    _ensure_private_dir(path.parent)
    return FileLock(str(path) + ".lock", timeout=3)


def _update(home, code, key, change):
    path = _path(home, code)
    try:
        with _store_lock(path):
            accounts = _read(path)
            old = accounts.get(key, {})
            new = change(old)
            if new != old:
                accounts[key] = new
                atomic_write_text(path, json.dumps(dict(version=1, accounts=accounts)), private=True)
            return new
    except (OSError, Timeout):
        return _read(path).get(key, {})


def _record(home, code, key, at, *, success=False, source=None, hint=None, turn=None):
    digest = hashlib.sha256(turn.encode()).hexdigest() if turn else None

    def change(old):
        seen = old.get("seen", [])
        if digest and digest in seen:
            if digest == old.get("turn") and hint and not old.get("hint"):
                return dict(old, hint=hint, source=source)
            return old
        if digest:
            seen = (seen + [digest])[-256:]
        if at < old.get("at", 0):
            # Concurrent writers can take the lock in reverse observation order.
            # Count distinct turns without replacing newer evidence or undoing a success.
            if digest and not success and old.get("count") and at > (old.get("success") or 0):
                return dict(old, first=min(at, old["first"]), count=old["count"] + 1, seen=seen)
            return old
        if success:
            return dict(at=at, success=at, count=0, seen=seen)
        count = old.get("count", 0) + 1
        return dict(
            at=at,
            first=old.get("first", at),
            success=old.get("success"),
            count=count,
            source=source,
            hint=hint,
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
    if until and (until <= now or (now >= until - PROBE_SECONDS + PROBE_GRACE_SECONDS and _probe_dead(row))):
        return {k: v for k, v in row.items() if k not in ("probe", "probe_pid", "probe_until")}
    return row


def _state(home, key, code, now):
    row = _read(_path(home, code)).get(key, {})
    if not row:
        return {}
    at = row["at"]
    count = row["count"]
    state = "unknown" if not 0 <= now - at <= 86400 else "refused" if count else "served"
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
    if state != "refused" or code != WORKER:
        return result
    result.update(service_code=SERVICE_CODE, daily=_state(home, key, DAILY, now).get("state") == "refused")
    if hint := retry_hint(WORKER, row.get("hint")):
        retry = _retry_fields(hint, at, now, row["source"])
        if not retry:
            result["state"] = "unknown"
        result.update(retry)
    else:
        if row.get("probe_until", 0) > now:
            result.update(
                probe_owner="recorded" if row.get("probe_pid") else "legacy", probe_until=_stamp(row["probe_until"])
            )
        deadline = max(at + min(3600, 600 * 2 ** min(3, count - 1)), _retire_probe(row, now).get("probe_until", 0))
        result.update(retry_after=_stamp(deadline), retry_after_source="bridge backoff", probe_due=deadline <= now)
    return result


def health(home):
    key = scope(home)
    return _state(home, key, WORKER, time.time()) if key else {}


def fleet_force(home, token=None):
    """A fleet CLI invocation can emit many HTTP requests. Bind its pass to this refusal only."""
    key = scope(home)
    now = time.time()
    observed = _read(_path(home, WORKER)).get(key, {}) if key else {}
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
    return data.get("state") == "refused" and not data.get("probe_due") and not forced()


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


def admit(home, *, claim=False):
    """Only a due, clockless refusal needs a single-flight reservation."""
    key = scope(home)
    if not key or forced():
        return
    now = time.time()
    observed = _read(_path(home, WORKER)).get(key, {})
    data = _state(home, key, WORKER, now)
    if data.get("state") != "refused":
        return
    if data.get("reset_at"):
        raise refusal(data)
    token = (_REQUEST.get() or (False, None))[1]

    def reserve(row):
        if row != observed:
            return row
        row = _retire_probe(row, now)
        if (
            data.get("probe_due")
            and claim
            and row.get("probe_until", 0) <= now
            and _stamp(row.get("at")) == data["observed_at"]
        ):
            return dict(row, probe=token, probe_pid=os.getpid(), probe_until=now + PROBE_SECONDS)
        return row

    row = _update(home, WORKER, key, reserve) if claim else _read(_path(home, WORKER)).get(key, {})
    if token and row.get("probe") == token and now < row.get("probe_until", 0):
        return
    if blocked(data) or claim:
        current = _state(home, key, WORKER, now)
        if current.get("state") == "refused":
            raise refusal(current)


def remember_worker(home, error, *, turn=None, key=None):
    if not isinstance(home, Path) or error is None or getattr(error, "unconfirmed_limit", False):
        return
    hint = getattr(error, "retry_hint", None)
    at = getattr(error, "retry_observed", None) or time.time()
    key = key or scope(home)
    if key:
        reason = str(getattr(error, "codex_error_info", None) or getattr(error, "rpc_code", None) or "").upper()
        if reason not in (SERVICE_CODE, "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED", "DOT_WORKER_LIMIT"):
            return
        from .asb import RPC_METHODS

        source = getattr(error, "limit_source", None) or str(getattr(error, "method", "")).rsplit("/", 1)[-1]
        if source not in {m.rsplit("/", 1)[-1] for m in RPC_METHODS.values()}:
            source = "worker"
        _record(home, WORKER, key, at, turn=turn, source=source, hint=hint)
        error.limit_fields = _state(home, key, WORKER, time.time())
        if retry := error.limit_fields.get("retry_after"):
            error.retry_after = max(1, datetime.fromisoformat(retry).timestamp() - time.time())
        return
    remember(home, WORKER, hint or "", structured=WORKER, observed=at, source=getattr(error, "limit_source", None))


def remember(home, code, text, *, structured=None, observed=None, source=None):
    """Only explicitly typed system notices and narrow clock hints may leave memory."""
    if not isinstance(home, Path) or not isinstance(text, str):
        return
    if code == WORKER:
        hint = retry_hint(structured, text)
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
    if _read(_path(home, code)):
        return
    try:
        atomic_write_text(
            home / ".dot_bridge" / f"{code}.json", json.dumps([observed or time.time(), value]), private=True
        )
    except OSError:
        pass


def _stamp(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts else None


def _plane(home, rows, plane, code, now):
    key = scope(home)
    if key:
        # Unscoped analytics can describe activity but cannot establish this login's health.
        rows = []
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
    retry = {}
    try:
        at, value = json.loads((home / ".dot_bridge" / f"{code}.json").read_text(encoding="utf8"))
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
    return result | retry | (_state(home, key, code, now) if key else {})


def quota(home):
    """Expose account health without private notice text."""
    now = time.time()
    result = {"dot": "unknown", "reason": "Dot publishes no balance"}
    planes, _ = _planes(home, now, since=_stamp(now - 86400))
    for name, plane in planes.items():
        if plane["state"] != "refused" and not plane.get("member"):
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
                "last_success_at",
                "reset_at",
                "reset_source",
                "reset_basis",
                "reset_precision",
                "daily",
                "service_code",
                "probe_due",
            )
            if key in plane
        }
        if item.get("member"):
            result["reason"] = "Based on observed Dot turns."
        item["age_s"] = int(now - datetime.fromisoformat(item["observed_at"]).timestamp())
        result.setdefault("limits", {})[name] = item
    return result


def _planes(home, now, *, since, scope=None, records=None):
    from .analytics import AnalyticsLedger

    if records is None:
        records = AnalyticsLedger(home).read_records(since=since, scope=scope)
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
    return planes, rows


def snapshot(home, *, now=None, records=None):
    now = time.time() if now is None else now
    scope = {}
    planes, rows = _planes(home, now, since="7d", scope=scope, records=records)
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
