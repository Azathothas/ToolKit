# SPDX-License-Identifier: 0BSD
"""Read-only counts from the gateway, Desktop packages and Codex tracing database."""

import datetime as dt
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from .acceptance import _COMPOSER
from .analytics import ACQUISITION_TIMINGS, AnalyticsLedger, _parse_since_ts, _percentile, failure_summary
from .errors import redact_text
from .registry import process as bridge_env


def _category(value: object, *, tracing: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 96 or redact_text(value) != value:
        return "other"
    pattern = r"[A-Za-z][\w-]*(?:::[A-Za-z][\w-]*)*" if tracing else r"[A-Za-z][A-Za-z_-]{0,47}"
    return value if re.fullmatch(pattern, value, re.ASCII) else "other"


def _recent(stamp: object, since: float | None) -> bool:
    if since is None:
        return True
    try:
        return dt.datetime.fromisoformat(str(stamp)).timestamp() >= since
    except (ValueError, OSError, OverflowError):
        return False


def gateway_summary(path: Path, since: float | None) -> dict:
    status, routes, billing, errors = Counter(), Counter(), Counter(), Counter()
    unconfirmed = invalid = undated = 0
    timings = {key: [] for key in (*ACQUISITION_TIMINGS, "first_event_ms", "first_output_ms")}
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    invalid += 1
                    continue
                if not isinstance(entry, dict):
                    invalid += 1
                    continue
                if since is not None and not entry.get("ts"):
                    undated += 1
                if not _recent(entry.get("ts"), since):
                    continue
                if entry.get("event") == "ledger_error" or (
                    "status" not in entry and str(entry.get("error_code")).startswith("ledger_")
                ):
                    errors[_category(entry.get("error_code"))] += 1
                    continue
                code = str(entry.get("status"))
                code = code if re.fullmatch("[1-5][0-9]{2}", code) else "unknown"
                status[code] += 1
                routes[_category(entry.get("route"))] += 1
                billing[_category(entry.get("billing"))] += 1
                if entry.get("error_code"):
                    errors[_category(entry["error_code"])] += 1
                elif code.startswith(("4", "5")) or entry.get("error"):
                    errors[code] += 1
                unconfirmed += entry.get("confirmed_effort") == "unconfirmed"
                for key, samples in timings.items():
                    if type(value := entry.get(key)) is int and value >= 0:
                        samples.append(value)
    except FileNotFoundError:
        return {"unavailable": "missing"}
    except OSError:
        return {"unavailable": "read error"}
    return {
        "requests": status.total(),
        "status": status,
        "route": routes,
        "billing": billing,
        "errors": errors,
        "unconfirmed": unconfirmed,
        "latency": {
            key.removesuffix("_ms"): {
                "samples": len(values),
                "p50_ms": _percentile(values, 50),
                "p95_ms": _percentile(values, 95),
            }
            for key, values in timings.items()
            if values
        },
        "malformed_lines": invalid,
        "undated_excluded": undated,
    }


_LEVEL = re.compile(r"^\[?([0-9T:.+Z-]+)\]?\s+\[?(warning|warn|error)\]?\s+(.*)", re.I)
_WARNING_TYPES = (
    "Workspace routing is unavailable",
    "Sign in to ChatGPT to check remote control authorization",
    "ResizeObserver",
    "mcpServerStatus/list",
    "Failed to sync",
    "Failed to load",
)


def _warning_type(message: str) -> str:
    for tag in _WARNING_TYPES:
        if tag in message:
            return tag
    match = re.match(r"\[([^]]+)\]", message)
    return _category(match[1]) if match else "other"


def desktop_summary(packages: Path, since: float | None) -> dict:
    blocks, warnings, errors = Counter(), Counter(), Counter()
    files = unreadable = 0
    for path in packages.glob("OpenAI.Codex_*/LocalCache/Local/Codex/Logs/????/??/??/*.log"):
        try:
            if since is not None and path.stat().st_mtime < since:
                continue
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                files += 1
                for line in stream:
                    block = _COMPOSER.search(line)
                    level = _LEVEL.match(line)
                    if not (block or level):
                        continue
                    if not _recent(line.split(None, 1)[0].strip("[]"), since):
                        continue
                    if block:
                        reasons = sorted({_category(s) for s in block[1].split(",") if s})
                        blocks[",".join(reasons) or "unspecified"] += 1
                    if level:
                        counts = errors if level[2].lower() == "error" else warnings
                        counts[_warning_type(level[3])] += 1
        except OSError:
            unreadable += 1
    return {"files": files, "unreadable": unreadable, "composer_blocks": blocks, "warnings": warnings, "errors": errors}


def codex_summary(path: Path, since: float | None) -> dict:
    if not path.is_file():
        return {"unavailable": "missing"}
    counts = {"WARN": Counter(), "ERROR": Counter()}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            query = "SELECT level, target, count(*) FROM logs WHERE level IN ('WARN','ERROR')"
            if since is not None:
                query += " AND ts >= ?"
            for level, target, n in db.execute(
                query + " GROUP BY level,target", () if since is None else (int(since),)
            ):
                counts[level][_category(target, tracing=True)] += n
    except sqlite3.Error as exc:
        return {"unavailable": getattr(exc, "sqlite_errorname", "read error")}
    return counts


def review(home: Path, since: str | None) -> dict:
    from .diagnostic_state import reported_log_path
    from .drift import drift_details, read_drift
    from .rpc_log import log_summary

    start = _parse_since_ts(since)
    cutoff = start.timestamp() if start else None
    local = bridge_env.get("LOCALAPPDATA")
    return {
        "since": start.isoformat() if start else None,
        "failures": failure_summary(AnalyticsLedger(home).read_records(since=since)),
        "diagnostic_log": log_summary(reported_log_path(home), cutoff),
        "drift_labels": drift_details(home / ".dot_bridge" / "workers"),
        "drift": read_drift(home / ".dot_bridge" / "workers"),
        "gateway": gateway_summary(home / ".dot_bridge/gateway-access.jsonl", cutoff),
        "desktop": desktop_summary(Path(local) / "Packages", cutoff) if local else {"unavailable": "no LOCALAPPDATA"},
        "codex": codex_summary(home / "logs_2.sqlite", cutoff),
    }
