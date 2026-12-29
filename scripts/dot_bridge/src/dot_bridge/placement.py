# SPDX-License-Identifier: 0BSD
"""Local estimates for a new conversation released from an all-account wait."""

import json
import math
import statistics
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

from filelock import Timeout

from . import analytics, dot_limits, quota_cache, replay
from .affinity import digest

# Idle conversations eventually stop competing with new ones.
ACTIVE_SECONDS = 900


@dataclass(frozen=True)
class Window:
    end: float
    used: float  # Fraction of this window already charged.
    capacity: float | None  # Estimated token equivalent of a full window.
    measured: bool = True


def _timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def input_tokens(req):
    return analytics.estimate_tokens(
        json.dumps([req.instructions, req.tool_note, req.tools, req.items], ensure_ascii=False)
    )


class Observations:
    """Read only local evidence. Keep a calibration only within the same capped window."""

    def __init__(self):
        self.readings = {}
        self.lock = threading.Lock()

    def read(self, member, limits, model, client_home):
        home = member.profile.codex_home
        ledger = analytics.AnalyticsLedger(home)
        coverage = {}
        now = time.time()
        if limits is dot_limits:
            # The window estimate needs the retained history. Reuse it for the recent-turn sample.
            timeline = dot_limits._timed_rows(ledger.read_records(with_turn_starts=True, scope=coverage), now)
            usage = dot_limits.worker_estimate(home, timed_rows=timeline)
            rows = [row for at, row in timeline if at >= now - 3600]
        else:
            rows = ledger.read_records(since="1h", max_bytes=256 * 1024, scope=coverage)
            rows = [row for _, row in dot_limits._timed_rows(rows, now)]
        incomplete = coverage.get("read_error") or coverage["malformed"] or coverage["conflicting_terminals"]
        planes = dot_limits.WORKER_PLANES if limits is dot_limits else ("subagent", "codex_subagent")
        relevant = [r for r in rows if r.get("plane") in planes and r.get("status") != "started"]
        turns = [
            row
            for row in relevant
            if row.get("usage_known")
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
            capacity = usage["estimated_limit_tokens"]
            windows = [
                Window(
                    _timestamp(usage["estimated_end_at"]) or math.inf,
                    usage["tokens"] / capacity,
                    capacity,
                    bool(usage.get("tokens_at_refusals")) and not (usage.get("unmeasured") or incomplete),
                )
            ]
        else:
            cached = quota_cache.load_preflight(home)
            with self.lock:
                covered_from = _timestamp(coverage["first"]) if coverage["truncated_bytes"] else 0
                if incomplete:
                    covered_from = math.inf
                windows = self._capped(home, cached, relevant, model, covered_from)
        return windows, work[-8:]

    def _capped(self, home, cached, turns, model, covered_from):
        now = time.time()
        if not cached or not 0 <= now - (at := _timestamp(cached["fetched_at"])) < ACTIVE_SECONDS:
            return []
        try:
            readings, _ = quota_cache.full_windows(cached["preflight"])
        except (AttributeError, TypeError, ValueError, OverflowError):
            return []  # A malformed advisory is not an admission failure.
        windows = []
        for slot, reading in readings.items():
            end = _timestamp(reading["reset_at"])
            if end <= now:
                continue
            used = reading["used_percent"] / 100
            key = home, slot
            prior, last_end, last_used, capacity, calibrated, last_model = self.readings.get(
                key, (0, 0, 0, None, 0, None)
            )
            if at < prior:
                continue
            if end != last_end or at - prior >= ACTIVE_SECONDS or used < last_used or model != last_model:
                capacity = None
            elif at > prior and used > last_used:
                interval = [r for r in turns if prior < _timestamp(r["ts"]) <= at]
                tokens = self._tokens(interval, model) if covered_from <= prior else None
                capacity = tokens / (used - last_used) if tokens else None
                calibrated = at
            if now - calibrated >= ACTIVE_SECONDS:
                capacity = None
            self.readings[key] = at, end, used, capacity, calibrated, model
            since = self._tokens([r for r in turns if _timestamp(r["ts"]) > at], model) if covered_from <= at else None
            if since is None:
                capacity = None
            windows.append(Window(end, used + (since / capacity if capacity else 0), capacity))
        return windows

    @staticmethod
    def _tokens(rows, model):
        if any(
            r.get("model") != model
            or not r.get("usage_known")
            or r.get("estimated_tokens")
            or type(r.get("total_tokens")) is not int
            or r["total_tokens"] < 0
            for r in rows
        ):
            return None
        return sum(r["total_tokens"] for r in rows)


def expire_work(db, now):
    # A deadline more than one lifetime away was written before a wall-clock correction.
    db.execute("DELETE FROM active_work WHERE expires<=? OR expires>?", (now, now + ACTIVE_SECONDS))


def prepare(store):
    with store.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS active_work(
            scope TEXT, conversation TEXT, account TEXT, work REAL, expires REAL, cohort TEXT, replay REAL, tentative INTEGER,
            PRIMARY KEY(scope,conversation))""")


def discard_abandoned(store):
    # A durable intent may already be running. Only reap a reservation before submission,
    # and only while holding the same conversation lock as the dispatch that reserved it.
    before_intent = """tentative=1 AND NOT EXISTS (
        SELECT 1 FROM routes WHERE routes.scope=active_work.scope AND routes.conversation=active_work.conversation
        AND json_extract(routes.data,'$.intent') IS NOT NULL)"""
    with store.transaction() as db:
        pending = db.execute(f"SELECT scope,conversation FROM active_work WHERE {before_intent}").fetchall()
    for scope, key in pending:
        with suppress(Timeout), replay.owned(store.root, digest(scope, key)), store.transaction() as db:
            db.execute(f"DELETE FROM active_work WHERE scope=? AND conversation=? AND {before_intent}", (scope, key))


class Placement:
    def __init__(self, conv, readings, replay, model, *, owner="", verify=None):
        self.conv = conv
        self.key = conv.scope, conv.key
        self.group = digest(conv.scope, model)
        self.owner, self.verify, self.replay = owner, verify, replay
        self.prior = None
        self.windows = {account: windows for account, (windows, _) in readings.items()}
        samples = [n for _, work in readings.values() for n in work]
        self.expected = statistics.median(samples) if samples else 0
        self.work = self.expected if owner else max(replay, self.expected)
        self.accepted = False
        self.reason = ""

    def _worth_moving(self, dest, active):
        if not self.expected or not self.prior or self.prior[0] != self.owner or self.prior[5]:
            return False
        source, target = self.windows[self.owner], self.windows[dest]
        if (
            not source
            or not target
            or any(
                not w.capacity or not w.measured or w.end <= time.time() or not math.isfinite(w.end)
                for w in (*source, *target)
            )
        ):
            return False

        def peak(windows, work):
            return max(w.used + work / w.capacity for w in windows)

        own = (self.work if self.prior[3] == self.group else self.prior[1]) + self.prior[4]
        left = active.get(self.owner, 0) - own
        right = active.get(dest, 0)
        before = peak(source, left + self.work)
        after = max(peak(source, left), peak(target, right + self.work + self.replay))
        cost = max(self.replay / w.capacity for w in target)
        gain = before - after
        return before > 1 and gain > cost and not math.isclose(gain, cost, rel_tol=1e-12)

    def reserve(self, available, fallback):
        with self.conv.store.transaction() as db:
            now = time.time()
            expire_work(db, now)
            # One new sample applies to the other active conversations of that scope and model.
            active = dict(
                db.execute(
                    """SELECT account, SUM(replay + CASE WHEN cohort=? AND ?>0
                                        THEN CASE WHEN tentative THEN MAX(work,?) ELSE ? END ELSE work END)
                                        FROM active_work GROUP BY account""",
                    (self.group, self.expected, self.expected, self.expected),
                )
            )

            self.prior = db.execute(
                "SELECT account,work,expires,cohort,replay,tentative FROM active_work WHERE scope=? AND conversation=?",
                self.key,
            ).fetchone()
            if self.owner:
                gains = [m for m in available if m.account != self.owner and self._worth_moving(m.account, active)]
                available = gains or [m for m in available if m.account == self.owner]
                if not available:
                    return None

            def score(member):
                account = member.account
                reserved = (
                    active.get(account, 0) + self.work + (self.replay if self.owner and account != self.owner else 0)
                )
                windows = self.windows[account]
                projected = max((w.used + (reserved / w.capacity if w.capacity else 0) for w in windows), default=0)
                # An earlier reset breaks ties only among measured fits. A fallback budget
                # still contributes to projected use when none of the fits can be established.
                fit = 0 if windows and all(w.measured and w.capacity for w in windows) else 1
                if projected > 1 or any(w.used >= 1 and not w.capacity for w in windows):
                    fit = 2
                end = min(w.end for w in windows) if fit == 0 else math.inf
                return (fit, end, projected, reserved)

            def rank(m):
                preference, *load = fallback(m)
                return (preference, *score(m), *load)

            member, *others = sorted(available, key=rank)
            self.reason = "only eligible account"
            if others:
                chosen = self.windows[member.account]
                reasons = (
                    "model preference",
                    "expected turn fits the window"
                    if chosen and all(w.capacity for w in chosen)
                    else "alternative is projected over budget",
                    "earlier window end",
                    "lower projected use",
                    "less reserved work",
                )
                self.reason = next(
                    (why for why, a, b in zip(reasons, rank(member), rank(others[0])) if a != b), "pool load tie-break"
                )
            moving = self.owner and member.account != self.owner
            if self.owner:
                self.reason = "peak reduction exceeds full replay cost" if moving else ""
            db.execute(
                "INSERT OR REPLACE INTO active_work VALUES (?,?,?,?,?,?,?,?)",
                (
                    *self.key,
                    member.account,
                    self.work or (self.prior[1] if self.prior else 0),
                    now + ACTIVE_SECONDS,
                    self.group,
                    self.replay if moving else 0,
                    1,
                ),
            )
        return member

    def release(self):
        # An unresolved submission keeps its reservation with its durable intent until recovery or expiry.
        if self.accepted or self.conv.route.intent:
            return
        with self.conv.store.transaction() as db:
            if self.prior:
                db.execute("INSERT OR REPLACE INTO active_work VALUES (?,?,?,?,?,?,?,?)", (*self.key, *self.prior))
            else:
                db.execute("DELETE FROM active_work WHERE scope=? AND conversation=?", self.key)
