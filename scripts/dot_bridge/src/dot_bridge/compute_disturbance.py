# SPDX-License-Identifier: 0BSD
"""Recent failures of the same kind on different leases. Advisory only."""

import time
from collections import defaultdict
from contextlib import suppress

from .compute_errors import Outcome, classify_failure
from .compute_draft import service_time

WINDOW = 180
NETWORK = {
    "TimeoutError",
    "ConnectionError",
    "ConnectionResetError",
    "Unreachable",
    "ConnectionRefusedError",
    "ReadError",
    "WriteError",
    "ConnectError",
    "ReadTimeout",
    "ConnectTimeout",
    "upstream_unavailable",
    "service_unreachable",
    "timeout_error",
}


RPC = {"4": "DEADLINE_EXCEEDED", "13": "INTERNAL", "14": "UNAVAILABLE"}
HTTP = {500, 502, 503, 504}
LEGACY = NETWORK | {"asb_rpc_error"}
KINDS = LEGACY | {"rpc_" + v for v in RPC.values()} | {f"http_{s}" for s in HTTP}


def kind(exc):
    """Only a transient service or transport error. In particular never a refusal or a local lock."""
    if classify_failure(exc) != Outcome.TRANSIENT or getattr(exc, "local_deadline", False):
        return None
    rpc = str(getattr(exc, "rpc_code", "") or "").upper()
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if rpc:
        rpc = RPC.get(rpc, rpc)
        return "rpc_" + rpc if rpc in RPC.values() else None
    if status:
        return f"http_{status}" if status in HTTP else None
    code = getattr(exc, "code", type(exc).__name__)
    return code if code in NETWORK else None


def last_good(member):
    return max((member.get("proof") or {}).get("wall", 0), (member.get("machine") or {}).get("at", 0))


def recent(records, current, now):
    """Current observations supersede old evidence, including when a lease answered or refused."""
    groups = defaultdict(dict)
    for worker, row in records.items():
        if not isinstance(row, dict) or not isinstance(row.get("compute"), dict):
            continue
        m = row.get("compute") or {}
        if (
            row.get("state") != "running"
            or m.get("replaced")
            or m.get("guest_stopped")
            or (m.get("grant") or 0) <= service_time(now)
        ):
            continue
        good = last_good(m)
        failed = (m.get("timer") or {}).get("failed") or {}
        code = failed.get("service_kind")
        if not code and failed.get("contact_lost") and failed.get("reason") in LEGACY:
            code = failed["reason"]
        at = failed.get("at", 0)
        saved = m.get("service_failure") or {}
        if saved.get("at", 0) > at:
            at, code = saved["at"], saved["kind"]
        if worker in current:
            if current[worker] != code or good > at or now - at > WINDOW:
                at = now
            code = current[worker]
        if code in KINDS and 0 <= now - at <= WINDOW and good <= at:
            since = saved.get("since", at) if saved.get("at") == at and saved.get("kind") == code else at
            groups[code][worker] = (since if 0 < since <= at and good <= since else at, good)
    return groups


def detect(records, current, *, offline=False):
    from .compute_lifecycle import utc

    now = time.time()
    try:
        groups = recent(records, current, now)
    except (TypeError, KeyError, AttributeError, ValueError):
        return {}, set()  # An unreadable old observation is never grounds to change advice.
    matches = [
        (code, group) for code, group in groups.items() if len(group) > 1 and (offline or group.keys() & current.keys())
    ]
    if not matches:
        return {}, set()
    code, group = max(matches, key=lambda pair: len(pair[1]))
    start = min(at for at, _ in group.values())
    last = max(good for _, good in group.values())
    since, good, retry = utc(start), utc(last) if last else "unknown", utc(now + 60)
    if code in LEGACY:
        cause = "Several leases lost contact. The cause could be this PC's network or the service."
    else:
        cause = "The service has a disturbance."
    message = f"{cause} Failures since {since}, last good contact {good}. Current machine state is unknown. Please try again at {retry}."
    return {"disturbance": dict(kind=code, since=since, last_good=good, retry_at=retry, detail=message)}, set(group)


def login(manager, worker, exc):
    from .compute_draft import state

    if not (code := kind(exc)):
        return None
    # Diagnostics must never change a login failure or wait for a busy lease.
    with suppress(Exception):
        records = manager.records()
        report, _ = detect(records, {worker: code})
        with suppress(Exception), state(manager, worker, wait=0):
            row = manager.record(worker)
            if row and row["state"] == "running" and row["compute"]["generation"] == worker:
                member = row["compute"]
                previous = member.get("service_failure") or {}
                now = time.time()
                stamp = dict(at=now, kind=code)
                if (
                    previous.get("kind") == code
                    and 0 <= now - previous["at"] <= WINDOW
                    and last_good(member) <= previous["at"]
                ):
                    stamp["since"] = previous.get("since", previous["at"])
                member["service_failure"] = stamp
                manager._store(worker, row)
        return report.get("disturbance")


def contract_detail(change):
    action = "Inspect the configured proxy." if change["kind"] == "proxy_tls" else "Run dot_bridge contract."
    return f"Renewal contract ({change['kind']}): expected {change['old']}, observed {change['seen']}. {action}"


def contract_findings(records):
    """One cached read per distinct lease account. Never open a sign-in for an inventory."""
    import json
    import re
    from pathlib import Path
    from .fileio import read_shared

    findings = {}
    for account in {
        row["account"] for row in records.values() if isinstance(row.get("account"), str) and row.get("compute")
    }:
        if not re.fullmatch("[0-9a-f]{64}", account):
            continue
        path = Path.home() / ".dot_bridge" / "compute" / account / "service-contract.json"
        with suppress(OSError, ValueError, TypeError, KeyError, AttributeError):
            change = json.loads(read_shared(path, deadline=time.monotonic())).get("active")
            if change and all(isinstance(change[k], str) and change[k].isprintable() for k in ("kind", "old", "seen")):
                fields = {k: change[k] for k in ("kind", "old", "seen")}
                findings[account] = dict(**fields, detail=contract_detail(fields))
    return findings


def contract_summary(rows):
    changes = {r["service_drift"]["detail"]: r["service_drift"] for r in rows if r.get("service_drift")}
    return {"service_drift": list(changes.values())} if changes else {}
