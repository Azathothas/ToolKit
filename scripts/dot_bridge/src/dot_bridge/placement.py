# SPDX-License-Identifier: 0BSD
"""Local estimates for a new conversation released from an all-account wait."""

import json
import math
import statistics
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from . import analytics, dot_limits, quota_cache

# Idle conversations eventually stop competing with new ones.
ACTIVE_SECONDS = 900


@dataclass(frozen=True)
class Window:
    end: float
    used: float  # Fraction of this window already charged.
    capacity: float | None  # Estimated token equivalent of a full window.


def _timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def input_tokens(req):
    return analytics.estimate_tokens(json.dumps([req.instructions, req.tools, req.items], ensure_ascii=False))


class Observations:
    """Read only local evidence. Keep a calibration only within the same capped window."""

    def __init__(self):
        self.readings = {}
        self.lock = threading.Lock()

    def read(self, member, limits, model, client_home):
        home = member.profile.codex_home
        ledger = analytics.AnalyticsLedger(home)
        rows = ledger.read_records(since="1h", max_bytes=256 * 1024)
        planes = dot_limits.WORKER_PLANES if limits is dot_limits else ("subagent", "codex_subagent")
        turns = [
            row
            for row in rows
            if row.get("plane") in planes
            and row.get("usage_known")
            and not row.get("estimated_tokens")
            and type(row.get("total_tokens")) is int
            and row["total_tokens"] > 0
            and not row.get("probe")
        ]
        scope = analytics.client_scope(client_home) if client_home else None
        work = [
            row["total_tokens"]
            for row in turns
            if row.get("model") == model
            and row.get("status") == "completed"
            and row.get("client") == analytics.current_client()
            and (scope is None or row.get("client_scope") == scope)
        ]
        if limits is dot_limits:
            usage = dot_limits.worker_estimate(home)
            capacity = usage["estimated_limit_tokens"]
            windows = [Window(_timestamp(usage["estimated_end_at"]) or math.inf, usage["tokens"] / capacity, capacity)]
        else:
            cached = quota_cache.load_preflight(home)
            with self.lock:
                windows = self._capped(home, cached, turns)
        return windows, work[-8:]

    def _capped(self, home, cached, turns):
        now = time.time()
        if not cached or not 0 <= now - (at := _timestamp(cached["fetched_at"])) < ACTIVE_SECONDS:
            return []
        readings, _ = quota_cache.full_windows(cached["preflight"])
        windows = []
        for slot, reading in readings.items():
            end = _timestamp(reading["reset_at"])
            if end <= now:
                continue
            used = reading["used_percent"] / 100
            key = home, slot
            prior, last_end, last_used, capacity = self.readings.get(key, (0, 0, 0, None))
            if at < prior:
                continue
            if end != last_end or at - prior >= ACTIVE_SECONDS or used < last_used:
                capacity = None
            elif at > prior and used > last_used:
                tokens = sum(r["total_tokens"] for r in turns if prior < _timestamp(r["ts"]) <= at)
                capacity = tokens / (used - last_used) if tokens else None
            self.readings[key] = at, end, used, capacity
            windows.append(Window(end, used, capacity))
        return windows


class Placement:
    def __init__(self, conv, readings, replay):
        self.conv = conv
        self.windows = {account: windows for account, (windows, _) in readings.items()}
        samples = [n for _, work in readings.values() for n in work]
        self.work = max(replay, statistics.median(samples) if samples else 0)
        self.accepted = False
        self.reason = ""

    def reserve(self, available, fallback):
        now = time.time()
        with self.conv.store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS placement(
                scope TEXT, conversation TEXT, account TEXT, work REAL, expires REAL,
                PRIMARY KEY(scope,conversation))""")
            db.execute("DELETE FROM placement WHERE expires<=?", (now,))
            active = dict(db.execute("SELECT account,SUM(work) FROM placement GROUP BY account"))

            def score(member):
                account = member.account
                reserved = active.get(account, 0) + self.work
                windows = self.windows[account]
                projected = max((w.used + (reserved / w.capacity if w.capacity else 0) for w in windows), default=0)
                end = min((w.end for w in windows), default=math.inf)
                return (projected > 1, end, projected, reserved)

            def rank(m):
                preference, *load = fallback(m)
                return (preference, *score(m), *load)

            member, *others = sorted(available, key=rank)
            self.reason = "only eligible account"
            if others:
                reasons = (
                    "model preference",
                    "expected turn fits the window",
                    "earlier window end",
                    "lower projected use",
                    "less reserved work",
                )
                self.reason = next(
                    (why for why, a, b in zip(reasons, rank(member), rank(others[0])) if a != b), "pool load tie-break"
                )
            db.execute(
                "INSERT OR REPLACE INTO placement VALUES (?,?,?,?,?)",
                (self.conv.scope, self.conv.key, member.account, self.work, now + ACTIVE_SECONDS),
            )
        return member

    def release(self):
        if not self.accepted:
            with self.conv.store.transaction() as db:
                db.execute("DELETE FROM placement WHERE scope=? AND conversation=?", (self.conv.scope, self.conv.key))
