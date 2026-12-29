# SPDX-License-Identifier: 0BSD
"""`dot_bridge usage` and the human view of `dot_bridge analytics`.

Collects normalized records from the sources in usage_sources, prices them with pricing,
groups them, and renders either tables (usage_table) or a stable JSON document. Server data
from /wham is always redacted: no email, user, account, workspace, thread or room identifier is
ever printed, in any output mode, and a final guard refuses output that still carries one.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import chain
from operator import attrgetter
from typing import Any, TextIO

from . import dot_limits, network
from .agent_spec import ERROR_CODES
from .analytics import (
    ATTEMPT_GROUPS,
    AnalyticsLedger,
    _aggregate_bucket,
    _digest,
    _parse_since_ts,
    _parse_window_entry,
    _percentile,
    add_workspace_history,
    client_scope,
    failure_summary,
    quota_fields,
    refusal_count,
)
from .credits import workspace_credits, workspace_exhausted, workspace_text
from .errors import BridgeError, SignInMissing, ValidationError, redact_mapping, require_sign_in
from .pricing import PriceBook, load_pricebook
from .profiles import ProfileContext, discover_profiles
from .usage_sources import (
    CLAUDE_INDEX_FILENAME,
    CLAUDE_PARSER_VERSION,
    CODEX_INDEX_FILENAME,
    CODEX_PARSER_VERSION,
    CONVERSATION,
    UNKNOWN_MODEL,
    CodexHome,
    ScanStats,
    UsageIndex,
    UsageRecord,
    _int,
    conversation_key,
    credit_pool,
    discover_claude_dirs,
    gateway_token_counts,
    hash_id,
    ledger_credit,
    read_bridge,
    read_claude,
    read_codex,
    state_dir,
)
from .usage_table import (
    Cell,
    Column,
    Style,
    bar,
    format_int,
    format_pct,
    format_usd,
    humanize_count,
    render_table,
)
from .usage_views import Display
from .usage_windows import Grouping, codex_anchor, dot_anchor, member

USAGE_SCHEMA_VERSION = 1
GROUP_BY_CHOICES = (
    "model",
    "day",
    "hour",
    "month",
    "session",
    "effort",
    "status",
    "source",
    "route",
    "payer",
    "window",
    "profile",
    *ATTEMPT_GROUPS,
)
SOURCE_CHOICES = ("codex", "bridge", "claude", "all")
DEFAULT_WINDOW = "30d"
DEFAULT_SESSION_LIMIT = 25
BAR_WIDTH = 24
QUOTA_BAR_WIDTH = 20

CONVENTIONS = {
    "input": "uncached input tokens (OpenAI input_tokens minus cached and cache-write tokens)",
    "cache_read": "Measured cache reads only. Null when unknown. Unclassified input stays in input.",
    "estimated_tokens": "Room and unmetered worker tool-pause estimates divide input and output characters by four and round each count up.",
    "requests": "Usage records for selected attempts. Losing attempts add cost and tokens only. Probes are separate.",
    "cache_create": "cache-write tokens (Anthropic cache_creation_input_tokens, OpenAI cache_write_input_tokens)",
    "output": "output tokens, including reasoning",
    "total": "input + output + cache_create + cache_read",
    "cost": "API-equivalent USD at list prices; null when the model is unpriced",
}

USAGE_EPILOG = """\
Token columns: Input = uncached input (OpenAI-style input_tokens INCLUDE cached tokens, so
Input = input_tokens - cached - cache-write); Cache Read = cached input; Cache Create =
cache writes; Output includes reasoning; Total = Input + Output + Cache Create + Cache Read.
Cost is the API-equivalent at list prices (LiteLLM price list, pricing.json overrides);
models without a price show `Unpriced`, never $0. Days and months are local time.
Group usage by member and model (add --json for the same rows):
  usage --all-profiles --by window --align quota --payer dot --window 12h --then-by model
  usage --all-profiles --by window --align quota --payer codex --window 5h --then-by model
Omit --payer and --window for both. Quota uses 5h Codex credit resets and Dot recovery
midpoints where available. Otherwise windows end at --until or now.
"""

# ---------------------------------------------------------------------------- redaction

_ID_KEY_RE = re.compile(
    r"(^|_)(e?mail|emails|user_?id|account_?id|workspace_?id|org(anization)?_?id|thread_?id|room_?id|"
    r"session_?id|conversation_?id|chatgpt_\w+_id|creator_\w+|id|user|users|account|attribution|"
    r"name_?email|phone)$",
    re.IGNORECASE,
)
# Keys whose values are account identifiers; their values are collected for the final output guard.
_ACCOUNT_KEY_RE = re.compile(
    r"(^|_)(e?mail|user_?id|account_?id|workspace_?id|org(anization)?_?id|creator_user_id|creator_account_id)$",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_PREFIXED_ID_RE = re.compile(r"\b(?:user|account|acct|org|ws|thread|room|conv)[-_][A-Za-z0-9]{6,}\b")


def redact_server_payload(data: Any) -> Any:
    """Recursively strip identifiers from a /wham payload; tokens are scrubbed by redact_mapping."""
    if isinstance(data, dict):
        return {k: ("<redacted>" if _ID_KEY_RE.search(str(k)) else redact_server_payload(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [redact_server_payload(v) for v in data]
    if isinstance(data, str):
        text = _EMAIL_RE.sub("<redacted-email>", data)
        text = _UUID_RE.sub("<redacted-id>", text)
        return _PREFIXED_ID_RE.sub("<redacted-id>", text)
    return data


def _collect_identifiers(data: Any, out: set[str]) -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            if _ACCOUNT_KEY_RE.search(str(k)) and isinstance(v, (str, int)) and len(str(v)) >= 6:
                out.add(str(v))
            _collect_identifiers(v, out)
    elif isinstance(data, list):
        for v in data:
            _collect_identifiers(v, out)


def assert_no_identifiers(text: str, forbidden: set[str]) -> None:
    """Final guard: refuse to print output that still carries a known identifier."""
    for ident in forbidden:
        if ident and ident in text:
            raise BridgeError("Refusing to print usage output: an account identifier survived redaction.")
    if _EMAIL_RE.search(text):
        raise BridgeError("Refusing to print usage output: an email address survived redaction.")


# ---------------------------------------------------------------------------- time window


def _local_tz() -> dt.tzinfo:
    tz = dt.datetime.now().astimezone().tzinfo
    return tz if tz is not None else dt.UTC


def parse_bound(
    raw: str | None, *, tz: dt.tzinfo | None, end: bool, now: dt.datetime | None = None
) -> dt.datetime | None:
    """`24h`/`7d`/`30m` relative to now, a `YYYY-MM-DD` local day, or an ISO-8601 instant."""
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        day = dt.date.fromisoformat(text)
        start = dt.datetime.combine(day, dt.time.min, tzinfo=tz)
        return (start + dt.timedelta(days=1) if end else start).astimezone(dt.UTC)
    if re.fullmatch(r"\d+[mhd]", text.lower()) and now is not None:
        amount, unit = int(text[:-1]), text[-1].lower()
        delta = {"m": dt.timedelta(minutes=amount), "h": dt.timedelta(hours=amount), "d": dt.timedelta(days=amount)}
        return now - delta[unit]
    parsed = _parse_since_ts(text)
    return parsed


def _parse_ts(ts: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


# ---------------------------------------------------------------------------- aggregation


@dataclass
class Group:
    key: str
    label: str
    input: int = 0
    cached_input: int = 0
    measured_input: int = 0
    cache_write: int = 0
    output: int = 0
    reasoning: int | None = 0
    total: int = 0
    requests: int = 0
    calls: int = 0
    estimated_calls: bool = False
    cost: float = 0.0
    priced_tokens: int = 0
    unpriced_tokens: int = 0
    estimated_tokens: int = 0
    first_ts: str | None = None
    last_ts: str | None = None
    models: dict[str, list[float]] = field(default_factory=dict)  # model -> [tokens, cost, priced(0/1)]

    @property
    def cost_or_none(self) -> float | None:
        return round(self.cost, 6) if self.priced_tokens > 0 else None

    @property
    def partial(self) -> bool:
        return self.priced_tokens > 0 and self.unpriced_tokens > 0

    def add(self, rec: UsageRecord, cost: float | None, *, breakdown: bool = True) -> None:
        self.input += rec.input
        if rec.cache_known and not rec.estimated:
            self.measured_input += (
                rec.measured_input if rec.measured_input is not None else rec.input + rec.cached_input + rec.cache_write
            )
            self.cached_input += rec.cached_input
        self.cache_write += rec.cache_write
        self.output += rec.output
        if self.reasoning is None or rec.reasoning is None:
            self.reasoning = None
        else:
            self.reasoning += rec.reasoning
        self.total += rec.total
        self.requests += rec.requests
        calls = getattr(rec, "event", {}).get("model_calls")
        if type(calls) is int and calls >= 0:
            self.calls += calls
        else:
            self.calls += rec.requests
            self.estimated_calls = True
        if cost is None:
            self.unpriced_tokens += rec.total
        else:
            self.cost += cost
            self.priced_tokens += rec.total
        if rec.estimated:
            self.estimated_tokens += rec.total
        if not breakdown:
            return
        if instant := _parse_ts(rec.ts):
            if self.first_ts is None or instant < _parse_ts(self.first_ts):
                self.first_ts = rec.ts
            if self.last_ts is None or instant > _parse_ts(self.last_ts):
                self.last_ts = rec.ts
        m = self.models.setdefault(rec.model, [0, 0.0, 0])
        m[0] += rec.total
        if cost is not None:
            m[1] += cost
            m[2] = 1

    def to_dict(self, *, include_calls=False) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "input": self.input,
            "cached_input": self.cached_input if self.measured_input else None,
            "cache_write": self.cache_write,
            "output": self.output,
            "reasoning": self.reasoning,
            "total": self.total,
            "requests": self.requests,
            **({"calls": self.calls, "estimated_calls": self.estimated_calls} if include_calls else {}),
            "cost_usd": self.cost_or_none,
            "partial_cost": self.partial,
            "unpriced_tokens": self.unpriced_tokens,
            "estimated_tokens": self.estimated_tokens,
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "models": [
                {"model": name, "total": int(v[0]), "cost_usd": round(v[1], 6) if v[2] else None}
                for name, v in sorted(self.models.items(), key=lambda kv: -kv[1][0])
            ],
        }


@dataclass(slots=True)
class _AttemptUsage(UsageRecord):
    account: str = ""
    pool: str = ""
    surface: str = ""
    client: str = ""
    event: dict[str, Any] = field(default_factory=dict, repr=False)
    serving_profile: str = ""

    def to_dict(self):
        return {key: getattr(self, key) for key in (*UsageRecord.__slots__, *ATTEMPT_GROUPS, "payer")}


def _attempt_usage(records: list[UsageRecord], rows: list[dict[str, Any]], profile: str):
    # read_bridge emits a normalized record in ledger order for each row
    # with counters. Keep its pricing and cache rules, including for losers.
    all_metered = len(records) == len(rows)
    counters = iter(records)
    values = attrgetter(*UsageRecord.__slots__)
    for row in rows:
        metered = all_metered or bool(
            _int(row.get("input_tokens")) or _int(row.get("output_tokens")) or row.get("total_tokens")
        )
        rec = next(counters) if metered else None
        if row.get("probe"):
            continue
        if rec is None:
            # A timeout without counters still contributes to activity and health.
            rec = UsageRecord(
                str(row.get("ts") or ""),
                "bridge",
                row.get("profile") or profile,
                row.get("model") or UNKNOWN_MODEL,
                row.get("effort"),
                row.get("plane") or "unknown",
                0,
                0,
                0,
                0,
                None,
                0,
                conversation_key(row) or hash_id(row.get("thread_id")),
                "",
                requests=0,
                ledger_payer=ledger_credit(row.get("plane"), row),
                response_key=row.get("response_digest") or "",
                cache_known=False,
            )
        attempt = _AttemptUsage(
            *values(rec),
            row.get("account") or "",
            row.get("pool") or "",
            row.get("surface") or "",
            row.get("client") or "",
            row,
            profile,
        )
        if row.get("winner") is False:
            attempt.requests, attempt.response_key = 0, ""
        yield attempt, row, metered
    if next(counters, None) is not None:
        raise ValueError("The ledger counters do not match the normalized records.")


def group_key(rec: UsageRecord, by: str, tz: dt.tzinfo) -> tuple[str, str]:
    if by == "payer":
        return rec.payer, rec.payer.title()
    if by in ("host", "project"):
        value = getattr(rec, "event", {}).get("project_id" if by == "project" else by) or "unknown"
        return value, value
    if by in ATTEMPT_GROUPS:
        value = getattr(rec, by, "") or "unknown"
        return value, value
    if by in ("status", "effort"):
        value = rec.effort if by == "effort" else getattr(rec, "event", {}).get("status")
        return value or "unknown", value or "unknown"
    if by in ("day", "month", "hour"):
        parsed = _parse_ts(rec.ts)
        local = parsed.astimezone(tz) if parsed else None
        if local is None:
            return "unknown", "unknown"
        key = local.strftime({"day": "%Y-%m-%d", "hour": "%Y-%m-%d %H:00", "month": "%Y-%m"}[by])
        return key, key
    if by == "model":
        return rec.model, rec.model
    if by == "source":
        return rec.source, rec.source
    if by == "route":
        return rec.route or "-", rec.route or "-"
    if by == "profile":
        k = f"{rec.profile} ({rec.source})"
        return k, k
    if by == "session":
        k = f"{rec.source}:{rec.session_key or '-'}"
        return k, k
    raise ValidationError(f"Unsupported --by {by!r}; expected one of {list(GROUP_BY_CHOICES)}.")


def aggregate(
    records: list[UsageRecord], by: str, book: PriceBook, *, tz: dt.tzinfo, views: _Views | None = None
) -> tuple[list[Group], Group, list[str]]:
    """Groups (sorted for display), the grand total, and the unpriced model names."""
    groups: dict[str, Group] = {}
    total = Group(key="total", label="Total")
    unpriced: set[str] = set()
    for rec in records:
        cost = rec.cost(book)
        if cost is None:
            unpriced.add(rec.model)
        key, label = views.key(rec) if views else group_key(rec, by, tz)
        g = groups.get(key)
        if g is None:
            g = groups[key] = Group(key=key, label=label)
        g.add(rec, cost, breakdown=views is None or views.breakdown or by == "session")
        total.add(rec, cost, breakdown=views is None or views.breakdown)
        if views is not None:
            views.observe(rec, g, cost)
    if by in ("day", "month", "hour") or (views and views.grouping):
        ordered = sorted(groups.values(), key=lambda g: g.key)
    else:
        ordered = sorted(groups.values(), key=lambda g: (g.priced_tokens == 0, -g.cost, -g.total, g.key))
    if by == "session":
        for g in ordered:
            top = max(g.models.items(), key=lambda kv: kv[1][0])[0] if g.models else "-"
            started = (g.first_ts or "")[:10]
            g.label = f"{g.key.split(':', 1)[1][:12]} {started} {top}"
    return ordered, total, sorted(unpriced)


def share_of(g: Group, total: Group) -> tuple[float | None, str]:
    """Share of total cost for a priced group; share of tokens when unpriced (or nothing is priced)."""
    if total.priced_tokens > 0 and g.priced_tokens > 0 and total.cost > 0:
        return g.cost / total.cost, "cost"
    if total.total > 0:
        return g.total / total.total, "tokens"
    return None, "tokens"


# Reporting views keep attribution after the rollout/transcript joins. Never expose
# the raw ledger event in JSON, even for attempts with no counters.
_TERMINAL = {
    "completed",
    "cancelled",
    "interrupted",
    "failed",
    "partial_failure",
    "timeout",
    "error",
    "incomplete",
    "expired",
}
_FAILURE = {"failed", "partial_failure", "timeout", "error"}


_HEDGE_DIGEST = _digest("attempt", "hedge")
_PRIMARY_DIGEST = _digest("attempt", "primary")
_ERROR_GROUPS = ("Limits", "Refused input", "Upstream faults", "Cancelled")
_BAD_INPUT = {
    "validation_error",
    "invalid_input",
    "invalid_request",
    "invalid_request_error",
    "bad_request",
    "invalid_media",
    "unsupported_effort",
    "input_file_refused",
    "result_file_refused",
    "unknown_id",
    "request_key_conflict",
    "context_window_too_small",
    "closed_generation",
    "name_in_use",
    "generation_mismatch",
    "thread_not_found",
}
_CANCELLED = {"cancelled", "canceled", "interrupted", "client_disconnected", "client_cancelled"}


def _error_group(code, status):
    if code in _CANCELLED:
        return "Cancelled"
    if code in _BAD_INPUT or code.endswith("_refused"):
        return "Refused input"
    if (
        code in {"busy", "cloud_env_busy", "throttled", "rate_limited", "quota_exceeded", "too_many_requests"}
        or code == "out_of_workspace_credits"
        or "limit" in code
    ):
        return "Limits"
    return "Refused input" if status == "refused" and code == "unknown" else "Upstream faults"


def _ratio(a, b):
    return round(a / b, 8) if b else None


@dataclass(slots=True)
class _Metrics:
    rows: int = 0
    turns: int = 0
    completed: int = 0
    failed: int = 0
    unknown_outcomes: int = 0
    unknown_usage: int = 0
    refused: int = 0
    http: int = 0
    calls: int | None = None
    missing_calls: int = 0
    estimates: int = 0
    known: int = 0
    paired_turns: int = 0
    paired_tokens: int = 0
    first: list[int] = field(default_factory=list)
    rollout_turns: set = field(default_factory=set)
    matched: set = field(default_factory=set)

    def add(self, status, sample, partial, known, turn, tokens, event):
        if event is not None:
            if status != "loser":
                self.http += bool(event.get("response_digest"))
                self.estimates += bool(event.get("estimated_tokens")) and status != "refused"
            if status != "refused" or known:
                calls = event.get("model_calls")
                if type(calls) is int:
                    self.calls = (self.calls or 0) + calls
                else:
                    self.missing_calls += 1
        self.rows += 1
        self.refused += refusal_count(event or {}) if status == "refused" else 0
        self.known += known
        self.unknown_usage += partial
        if status in _TERMINAL:
            self.turns += 1
            self.completed += status == "completed"
            self.failed += status in _FAILURE
            if turn:
                self.matched.add(turn)
            if known:
                self.paired_turns += 1
                self.paired_tokens += tokens
        elif turn and status in (None, "tool_pause"):
            self.rollout_turns.add(turn)
            self.paired_tokens += tokens
        elif status not in ("loser", "refused", "rejected", "tool_pause"):
            self.unknown_outcomes += 1
        if sample is not None:
            self.first.append(sample)

    def report(self, g, total):
        known = bool(self.known)
        extra = len(self.rollout_turns - self.matched)
        turns = self.turns + extra
        outcomes = turns or (not self.unknown_outcomes and self.rows)
        mix = known and g.input + g.cached_input + g.cache_write + g.output == g.total
        return dict(
            label=g.label,
            records=self.rows,
            refused=self.refused,
            http_exchanges=self.http,
            model_calls=self.calls,
            partial_model_calls=bool(self.missing_calls),
            estimated_turns=self.estimates,
            completed=self.completed,
            tokens=g.total if known else None,
            partial_tokens=bool(self.unknown_usage),
            estimated_tokens=g.estimated_tokens,
            input=g.input if mix else None,
            cache_read=g.cached_input if g.measured_input else None,
            cache_write=g.cache_write if mix else None,
            output=g.output if mix else None,
            cost_usd=g.cost if g.priced_tokens else None,
            partial_cost=bool(g.partial or self.unknown_usage),
            token_share=_ratio(g.total, total.total) if known else None,
            cache_hit=_ratio(g.cached_input, g.measured_input),
            turns=turns if outcomes else None,
            partial_turns=bool(self.unknown_outcomes),
            partial_outcomes=bool(self.unknown_outcomes or extra),
            rollout_turns=extra,
            known_outcomes=self.turns,
            success_rate=_ratio(self.completed, self.turns),
            failure_rate=_ratio(self.failed, self.turns),
            failures=self.failed if self.turns or (outcomes and not extra) else None,
            tokens_per_turn=_ratio(self.paired_tokens, self.paired_turns + extra),
            partial_average=bool(self.unknown_outcomes or self.unknown_usage or self.paired_turns < self.turns),
            first_samples=len(self.first),
            first_p50_ms=_percentile(self.first, 50),
            first_p95_ms=_percentile(self.first, 95),
        )


class _Views:
    def __init__(self, by, tz, since, until, now, *, breakdown=True, grouping=None, members=()):
        self.grouping = grouping
        self.members = {name: Group(name, name) for name in members}
        self.show_members = bool(members)
        self.breakdown = breakdown
        self.by, self.tz = by, tz
        self.end = ((until - dt.timedelta(microseconds=1)) if until else now).astimezone(tz).date()
        self.start = since.astimezone(tz).date() if since else None
        self.days = Counter()
        self.daily_tokens = {}
        self.gaps = Counter()
        self.hours = [0] * 24
        self.sessions = set()
        self.missing_session = False
        self.metrics = _Metrics()
        self.details = {}
        self.models = {}
        self.pools = {}
        self.errors = {}
        self.health = Counter()
        self.ledger = 0
        self.legacy = 0
        self.unknown_codes = 0
        self.coverage = Counter()
        self.gateway_tokens = 0
        self.rollout_payers = Counter()
        self.invalid_dates = 0
        self.contradictions = 0

    def key(self, rec):
        return self.grouping.key(rec) if self.grouping else group_key(rec, self.by, self.tz)

    def observe(self, rec, g, cost, *, metered=True):
        if self.show_members and metered:
            name = member(rec)
            if name not in self.members:
                self.members[name] = Group(name, name)
            self.members[name].add(rec, cost, breakdown=False)
        event = rec.event if isinstance(rec, _AttemptUsage) else None
        loser = not rec.requests and metered
        status = None
        sample = None
        known = metered
        partial = False
        code = category = None
        if event is not None:
            self.ledger += 1
            self.legacy += "usage_known" not in event
            loser = event.get("winner") is False
            status = "loser" if loser else event.get("status")
            known = metered or event.get("usage_known") is True
            contradictory = metered and event.get("usage_known") is False
            self.contradictions += contradictory
            partial = bool(event.get("usage_partial") or contradictory or (not known and status != "refused"))
            reason = event.get("reason")
            attempt = event.get("attempt_digest")
            # A different attempt can also be a retry. Only the named hedge
            # branch or its exact digest proves that a hedge ran.
            hedge = reason == "hedge" or attempt == _HEDGE_DIGEST
            if reason in ("primary", "retry", "failover") or hedge or attempt == _PRIMARY_DIGEST:
                self.coverage["hedges"] += 1
                self.health["hedges"] += hedge
            if isinstance(event.get("winner"), bool):
                self.coverage["losers"] += 1
                self.health["losers"] += loser
                if not loser or known:
                    self.coverage["loser_tokens"] += 1
                    self.health["loser_tokens"] += rec.total if loser else 0
            if not loser:
                ms = event.get("first_output_ms")
                if type(ms) is int and ms >= 0:
                    sample = ms
                if isinstance(event.get("is_throttled"), bool):
                    self.coverage["throttled"] += 1
                    self.health["throttled"] += event["is_throttled"]
                if "failover_from" in event or reason in ("primary", "retry", "hedge", "failover"):
                    self.coverage["failovers"] += 1
                    self.health["failovers"] += bool(event.get("failover_from") or reason == "failover")
                if event.get("error_code") or status in _FAILURE or status in _CANCELLED or status == "refused":
                    code = str(event.get("error_code") or (status if status in _CANCELLED else "unknown"))
                    code = code.lower().removeprefix("codex_error_info_string_")
                    category = _error_group(code, status)
                    if category == "Refused input" and status != "refused":
                        # Exclude historical validation failures from turn outcomes without
                        # inflating the count of explicit status=refused ledger entries.
                        status = "rejected"
                if status:
                    self.coverage["refused"] += 1
                    self.health["refused"] += refusal_count(event) if status == "refused" else 0
        turn = (rec.profile, rec.session_key, rec.turn_key) if rec.source == "codex" and rec.turn_key else None
        self.metrics.add(status, sample, partial, known, turn, rec.total, event)
        credit = credit_pool(rec)
        if provider := rec.rollout_provider:
            payer, basis = rec.attribution
            self.rollout_payers[provider, payer, basis] += rec.total
        if credit == "Unknown" and rec.route == "gateway":
            self.gateway_tokens += rec.total
            if rec.source == "codex":
                credit = "Gateway unassigned"
        # The configured pool digest (legacy JSON key) is independent of billing.
        # One digest, especially the absent one, can span both credit systems.
        if self.by == "pool":
            key = (g.key, credit)
            if key not in self.details:
                self.details[key] = Group(g.key, g.label), _Metrics()
            bucket, metrics = self.details[key]
            bucket.add(rec, cost)
        else:
            if g.key not in self.details:
                self.details[g.key] = g, _Metrics()
            metrics = self.details[g.key][1]
        metrics.add(status, sample, partial, known, turn, rec.total, event)
        if self.by == "model" and not self.grouping:
            self.models[rec.model] = g, metrics
        else:
            if rec.model not in self.models:
                self.models[rec.model] = Group(rec.model, rec.model), _Metrics()
            model, mm = self.models[rec.model]
            model.add(rec, cost)
            mm.add(status, sample, partial, known, turn, rec.total, event)
        if credit not in self.pools:
            self.pools[credit] = Group(credit, credit), _Metrics()
        pool, pm = self.pools[credit]
        pool.add(rec, cost, breakdown=False)
        pm.add(status, sample, partial, known, turn, rec.total, event)
        ts = _parse_ts(rec.ts)
        local = ts.astimezone(self.tz) if ts else None
        if local:
            day = local.date()
            if known:
                if day not in self.daily_tokens:
                    self.daily_tokens[day] = Counter()
                # The daily chart combines both kinds of unassigned usage.
                self.daily_tokens[day]["Unknown" if credit == "Gateway unassigned" else credit] += rec.total
            if partial:
                self.gaps[day] += 1
        if loser:
            return
        if rec.session_key:
            self.sessions.add((rec.source, rec.profile, rec.session_key))
        else:
            self.missing_session = True
        if local:
            count = rec.requests or 1
            self.days[local.date()] += count
            self.hours[local.hour] += count
        else:
            self.invalid_dates += 1
        if code:
            if code == "unknown":
                self.unknown_codes += 1
            item = self.errors.setdefault((category, code), [0, Counter(), None])
            item[0] += 1
            if local:
                item[1][local.date()] += 1
                if item[2] is None or local > item[2]:
                    item[2] = local

    def finish(self, groups, total, extras):
        ordered = [g.key for g in groups]
        for rec in extras:
            key, label = self.key(rec)
            if self.by == "pool":
                self.observe(rec, Group(key, label), None, metered=False)
                continue
            if key not in self.details:
                ordered.append(key)
                self.details[key] = Group(key, label), _Metrics()
            self.observe(rec, self.details[key][0], None, metered=False)
        if self.by in ("day", "month", "hour"):
            ordered.sort()
        if self.by == "pool":
            ordered = sorted(self.details, key=lambda pair: (pair[1], pair[0]))
        details = [self.details[k][1].report(self.details[k][0], total) for k in ordered]
        if self.by == "day":
            for key, item in zip(ordered, details, strict=True):
                item["models"] = self.details[key][0].to_dict()["models"]
        if self.by == "session":
            number = 0
            for key, row in zip(ordered, details, strict=True):
                if key.endswith(":-"):
                    row["label"] = f"No session ({key.split(':', 1)[0]})"
                    continue
                if key.startswith("bridge:" + CONVERSATION):
                    row["label"] = "Conversation " + key.rpartition(":")[2]
                    continue
                number += 1
                started = _parse_ts(self.details[key][0].first_ts or "")
                date = started.astimezone(self.tz).strftime("%b %d") if started else ""
                row["label"] = f"Session {number} {date}".rstrip()
        if self.by in ("account", "pool") and not self.grouping:
            keys = [k[0] if self.by == "pool" else k for k in ordered]
            aliases = {key: f"{self.by.title()} {i}" for i, key in enumerate(sorted(set(keys) - {"unknown"}), 1)}
            for key, item, row in zip(keys, ordered, details, strict=True):
                label = aliases.get(key, "unknown")
                if self.by == "pool":
                    label = item[1] if key == "unknown" else f"{item[1]} {label}"
                row["label"] = label
        start = self.start or min(self.days, default=self.end)
        recent = [self.end - dt.timedelta(days=i) for i in reversed(range(14))]
        streak = longest = 0
        last = None
        for day in sorted(self.days):
            streak = streak + 1 if last and (day - last).days == 1 else 1
            longest = max(longest, streak)
            last = day
        peak = max(sorted(self.days), key=self.days.get, default=None)
        token_days = []
        for day in recent:
            pools = self.daily_tokens.get(day, {})
            measured = day >= start and (pools or not self.gaps[day])
            token_days.append(
                dict(
                    date=day.isoformat(),
                    in_window=day >= start,
                    pools=dict(pools),
                    tokens=sum(pools.values()) if measured else None,
                    partial=bool(self.gaps[day]),
                )
            )
        activity = dict(
            refused=self.metrics.refused,
            token_days=token_days,
            token_peak=max((d for d in token_days if d["tokens"]), key=lambda d: d["tokens"], default=None),
            start=start.isoformat(),
            end=self.end.isoformat(),
            days={day.isoformat(): n for day, n in sorted(self.days.items())},
            hours=self.hours,
            recent=[self.days[d] if d >= start else None for d in recent],
            peak_day=peak.isoformat() if peak else None,
            busiest_hour=self.hours.index(max(self.hours)) if peak else None,
            longest_streak=longest if peak else None,
        )
        models = [m.report(g, total) for g, m in self.models.values()]
        models.sort(key=lambda r: -(r["tokens"] or 0))
        errors = []
        count = sum(row[0] for row in self.errors.values())
        for (category, code), (n, days, seen) in sorted(self.errors.items(), key=lambda kv: -kv[1][0]):
            errors.append(
                dict(
                    code=code,
                    suggested_action=ERROR_CODES.get(code),
                    category=category,
                    count=n,
                    share=_ratio(n, count),
                    recent=[days[d] if d >= start else None for d in recent],
                    last_seen=seen.isoformat() if seen else None,
                )
            )
        health = dict(
            errors=errors,
            groups={c: sum(e["count"] for e in errors if e["category"] == c) for c in _ERROR_GROUPS},
            partial={},
            coverage=dict(self.coverage),
            ledger_attempts=self.ledger,
            slowest=sorted([r for r in models if r["first_samples"]], key=lambda r: -r["first_p95_ms"])[:5],
        )
        for key in ("hedges", "losers", "loser_tokens", "failovers", "throttled", "refused"):
            eligible = (
                self.ledger if key in ("hedges", "losers", "loser_tokens") else self.ledger - self.health["losers"]
            )
            health[key] = self.health[key] if self.coverage[key] else None
            health["partial"][key] = self.coverage[key] < eligible
        return dict(
            missing_usage_rows=self.metrics.unknown_usage,
            model_count=len(models),
            gateway_tokens=self.gateway_tokens,
            rollout_payers=[
                dict(provider=provider, payer=payer, basis=basis, tokens=tokens)
                for (provider, payer, basis), tokens in sorted(self.rollout_payers.items())
            ],
            summary=dict(
                self.metrics.report(total, total),
                sessions=len(self.sessions) or None,
                partial_sessions=self.missing_session,
                active_days=len(self.days) or None,
            ),
            models=models[:5],
            pools=[
                self.pools[k][1].report(self.pools[k][0], total)
                for k in ("Dot", "Codex", "Gateway unassigned", "Unknown")
                if k in self.pools
            ],
            details=details,
            activity=activity,
            health=health,
        )


# ---------------------------------------------------------------------------- quota panel


def summarize_quota(raw: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """Allowlisted, identifier-free view of /wham/usage."""
    out: dict[str, Any] = {
        "workspace_credits": workspace_credits(raw),
        "plan_type": quota_fields(raw.get("plan_type"), "plan_type"),
        "allowed": None,
        "limit_reached": None,
        "rate_limit_reached_type": None,
        "windows": [],
        "credits": None,
        "reset_credits_available": None,
        "unavailable_models": [],
    }

    def windows_of(rl: Any, prefix: str) -> None:
        if not isinstance(rl, dict):
            return
        if not prefix:
            if isinstance(rl.get("allowed"), bool):
                out["allowed"] = bool(rl["allowed"])
            if isinstance(rl.get("limit_reached"), bool):
                out["limit_reached"] = bool(rl["limit_reached"])
        for position in ("primary", "secondary"):
            win = rl.get(f"{position}_window")
            parsed = _parse_window_entry(win, position=None if prefix else position, now=now)
            if parsed is None:
                continue
            slot, info = parsed
            if prefix:
                # Additional meters need not follow the standard Codex schedule.
                seconds = info["window_seconds"]
                name = position.title()
                if seconds is not None:
                    for unit, suffix in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
                        if seconds % unit == 0:
                            name = f"{seconds // unit}{suffix}"
                            break
            else:
                name = "5-hour" if slot == "five_hour" else "Weekly"
            out["windows"].append({"name": f"{prefix}{name}", "source": "wham_usage", **info})

    windows_of(raw.get("rate_limit"), "")
    windows_of(raw.get("code_review_rate_limit"), "Code review ")
    extra = raw.get("additional_rate_limits")
    if isinstance(extra, list):
        for item in extra:
            if not isinstance(item, dict):
                continue
            label = item.get("limit_name") or item.get("metered_feature") or "Additional"
            if isinstance(label, str) and not _EMAIL_RE.search(label):
                windows_of(item.get("rate_limit"), f"{label[:24]} ")
    rlt = raw.get("rate_limit_reached_type")
    if isinstance(rlt, dict):
        rlt = rlt.get("type")
    out["rate_limit_reached_type"] = quota_fields(rlt, "type")
    credits = raw.get("credits")
    if isinstance(credits, dict):
        out["credits"] = {
            k: credits[k]
            for k in ("has_credits", "unlimited", "overage_limit_reached", "balance")
            if k in credits and (credits[k] is None or isinstance(credits[k], (bool, int, float)))
        }
    rrc = raw.get("rate_limit_reset_credits")
    if isinstance(rrc, dict) and isinstance(rrc.get("available_count"), int):
        out["reset_credits_available"] = rrc["available_count"]
    mu = raw.get("model_usage")
    if isinstance(mu, dict):
        for model, info in sorted(mu.items()):
            if isinstance(info, dict) and info.get("available") is False:
                at = info.get("available_at")
                out["unavailable_models"].append(
                    {"model": str(model), "available_at": at if isinstance(at, str) else None}
                )
    return out


def _relative(delta: dt.timedelta) -> str:
    secs = int(delta.total_seconds())
    if secs <= 0:
        return "now"
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"in {days}d {hours}h"
    if hours:
        return f"in {hours}h {mins}m"
    return f"in {max(1, mins)}m"


def render_quota(q: dict[str, Any], style: Style, *, tz: dt.tzinfo, now: dt.datetime) -> str:
    head = f"Codex quota - plan: {q.get('plan_type') or 'unknown'}"
    if q.get("limit_reached"):
        head += " - LIMIT REACHED"
        if q.get("rate_limit_reached_type"):
            head += f" ({q['rate_limit_reached_type']})"
    if q.get("cached_at"):
        head += f" (cached {q['cached_at']})"
    lines = [style.paint(head, "bold+bad" if q.get("limit_reached") else "bold"), workspace_text(q)]
    rows = []
    for w in q.get("windows") or []:
        pct = w.get("used_percent")
        frac = (pct or 0.0) / 100.0
        tone = "bad" if (pct or 0) >= 90 else "warn" if (pct or 0) >= 70 else "good"
        reset = _parse_ts(w["reset_at"]) if isinstance(w.get("reset_at"), str) else None
        reset_txt = reset.astimezone(tz).strftime("%a %d %b %H:%M") if reset else "-"
        rows.append(
            [
                w["name"],
                format_pct(pct, 0) if pct is not None else "-",
                Cell.of(bar(frac, QUOTA_BAR_WIDTH), tone),
                reset_txt,
                _relative(reset - now) if reset else "-",
            ]
        )
    if rows:
        cols = [Column("Window"), Column("Used", "right"), Column("", "left"), Column("Resets (local)"), Column("In")]
        lines.append(render_table(cols, rows, style=style))
    bits = []
    cr = q.get("credits") or {}
    if cr:
        bits.append(f"credits: {'yes' if cr.get('has_credits') else 'no'}")
        if cr.get("unlimited"):
            bits.append("unlimited")
        if cr.get("overage_limit_reached"):
            bits.append("overage limit reached")
        if isinstance(cr.get("balance"), (int, float, str)) and cr.get("balance") not in ("", None):
            bits.append(f"balance {cr['balance']}")
    if q.get("reset_credits_available") is not None:
        bits.append(f"reset credits: {q['reset_credits_available']}")
    for m in q.get("unavailable_models") or []:
        at = _parse_ts(m["available_at"]) if m.get("available_at") else None
        bits.append(f"{m['model']} unavailable" + (f" until {at.astimezone(tz).strftime('%a %H:%M')}" if at else ""))
    if bits:
        lines.append(" - ".join(bits))
    return "\n".join(lines)


# ---------------------------------------------------------------------------- tables


def render_breakdown(groups: list[Group], total: Group, by: str, style: Style, *, limit: int | None = None) -> str:
    label_header = {"model": "Model", "session": "Session", "source": "Source", "route": "Route", "profile": "Profile"}
    cols = [
        Column("#", "right"),
        Column(label_header.get(by, by.title()), shrinkable=True),
        Column("Cost", "right"),
        Column("Share", "right"),
        Column("Tokens", "right"),
    ]
    shown = groups[:limit] if limit else groups
    rows = []
    for i, g in enumerate(shown, 1):
        frac, basis = share_of(g, total)
        mark = ("~" if g.estimated_tokens else "") + ("+" if g.partial else "")
        label = g.label + (f" {mark}" if mark else "")
        cell = Cell.of(label).with_line(bar(frac or 0.0, BAR_WIDTH), "bar")
        cost_txt = format_usd(g.cost_or_none)
        share_txt = format_pct(frac * 100.0 if frac is not None else None)
        if basis == "tokens" and total.priced_tokens > 0:
            share_txt += " tok"
        rows.append(
            [
                str(i),
                cell,
                Cell.of(cost_txt, "dim" if g.cost_or_none is None else None),
                share_txt,
                humanize_count(g.total),
            ]
        )
    tot_cost = format_usd(total.cost_or_none) + ("+" if total.partial else "")
    totrow = ["", "Total", tot_cost, "100.0%" if groups else "-", humanize_count(total.total)]
    return render_table(cols, rows, total=totrow, style=style, separate_rows=False)


def render_period(groups: list[Group], total: Group, by: str, style: Style) -> str:
    def build(fmt: Callable[[int], str]) -> str:
        cols = [
            Column("Month" if by == "month" else "Day"),
            Column("Models", shrinkable=True),
            Column("Input", "right"),
            Column("Output", "right"),
            Column("Cache Create", "right"),
            Column("Cache Read", "right"),
            Column("Total Tokens", "right"),
            Column("Cost (USD)", "right"),
        ]
        rows = []
        for g in groups:
            models = [f"- {m}" for m, _ in sorted(g.models.items(), key=lambda kv: -kv[1][0])] or ["-"]
            cost = format_usd(g.cost_or_none) + ("+" if g.partial else "") + ("~" if g.estimated_tokens else "")
            rows.append(
                [
                    g.label,
                    models,
                    fmt(g.input),
                    fmt(g.output),
                    fmt(g.cache_write),
                    fmt(g.cached_input) if g.measured_input else "-",
                    fmt(g.total),
                    cost,
                ]
            )
        tcost = format_usd(total.cost_or_none) + ("+" if total.partial else "")
        totrow = [
            "Total",
            "",
            fmt(total.input),
            fmt(total.output),
            fmt(total.cache_write),
            fmt(total.cached_input) if total.measured_input else "-",
            fmt(total.total),
            tcost,
        ]
        return render_table(cols, rows, total=totrow, style=style, separate_rows=True)

    text = build(format_int)
    if style.width is not None and max(len(line) for line in text.splitlines()) > style.width:
        text = build(humanize_count)
    return text


def render_server_daily(raw: dict[str, Any], style: Style) -> str:
    rows = []
    for day in raw.get("data") or []:
        if not isinstance(day, dict):
            continue
        models = [
            m
            for m in (day.get("models") or [])
            if isinstance(m, dict) and isinstance(m.get("credits"), (int, float)) and m["credits"] > 0
        ]
        if not models:
            continue
        models.sort(key=lambda m: -float(m["credits"]))
        names = [f"{m.get('model')} ({m.get('speed')})" for m in models]
        vals = [f"{float(m['credits']):.2f}" for m in models]
        rows.append([str(day.get("date") or "-"), names, vals, f"{sum(float(m['credits']) for m in models):.2f}"])
    units = str(raw.get("units") or "units")
    cols = [
        Column("Day"),
        Column("Model (speed)", shrinkable=True),
        Column(units.title(), "right"),
        Column("Day total", "right"),
    ]
    title = style.paint(f"Server daily usage from /wham (in {units} of the plan limit)", "bold")
    if not rows:
        return title + "\n(no usage reported)"
    return title + "\n" + render_table(cols, rows, style=style, separate_rows=True)


# ---------------------------------------------------------------------------- collection


@dataclass
class Collected:
    records: list[UsageRecord]
    sources: dict[str, dict[str, Any]]
    warnings: list[str]
    unmetered: list[_AttemptUsage] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    ledger_rows: list[dict] = field(default_factory=list)
    dot: dict = field(default_factory=dict)
    homes: list[CodexHome] = field(default_factory=list)


def _stats_dict(stats: ScanStats, **extra: Any) -> dict[str, Any]:
    return {
        "files": stats.files_total,
        "parsed": stats.files_parsed,
        "cached": stats.files_cached,
        "undecodable": stats.files_undecodable,
        "bad_lines": stats.bad_lines,
        "duplicates_dropped": stats.duplicates_dropped,
        **extra,
    }


_usage_mix = attrgetter("model", "input", "cached_input", "cache_write", "output", "reasoning", "total")


def _legacy_matches(records, attempts, rollouts, claims, origins, profile_counts):
    """Infer only mutually unique legacy pairs. A timing match alone is never sufficient."""

    def fingerprint(rec):
        return rec.profile, _usage_mix(rec)

    candidates = {}
    for key, indexes in rollouts.items():
        if key in claims or len(indexes) != 1:
            continue
        rec = records[indexes[0]]
        if rec.route != "gateway" or not rec.cache_known or rec.requests != 1:
            continue
        at = _parse_ts(rec.ts)
        if at:
            candidates.setdefault(fingerprint(rec), []).append((at, key))
    matches = {}
    for index, (home, rec, key) in enumerate(attempts):
        if not (
            rec.legacy
            and not rec.surface
            and rec.profile == home.profile
            and profile_counts[rec.profile] == 1
            and key
            and key[0] == origins[rec.profile]
            and rec.event.get("winner") is not False
            and rec.event.get("status") in ("completed", "tool_pause")
            and not rec.estimated
            and rec.model != UNKNOWN_MODEL
            and rec.cache_known
            and rec.input + rec.cached_input
            and rec.output
            and credit_pool(rec) != "Unknown"
        ):
            continue
        at = _parse_ts(rec.ts)
        if not at:
            continue
        possible = [k for ts, k in candidates.get(fingerprint(rec), ()) if abs((ts - at).total_seconds()) <= 2]
        claims.update(possible)
        if len(possible) == 1:
            matches[index] = possible[0]
        elif possible:
            # The attempt could match multiple rollouts, so none can be used.
            claims.update(possible)
    return matches


def _other_ledgers(pctx, warnings):
    """Read only configured ledgers. Never scan another profile's sessions or limit state."""
    if pctx.locked_codex_home and not pctx.allow_cross_profile:
        return
    seen = {client_scope(pctx.codex_home)}
    for home in pctx.discovered:
        scope = client_scope(home.codex_home)
        if scope in seen:
            continue
        seen.add(scope)
        recs, stats = read_bridge(home.codex_home, home.name)
        if stats.scope.get("read_error") or stats.scope.get("malformed"):
            warnings.append("Incomplete gateway evidence in another profile ledger.")
        for rec, _, metered in _attempt_usage(recs, stats.ledger_rows, home.name):
            if metered and rec.response_key:
                yield None, home.name, scope, rec


def _cross_home_matches(records, rollouts, claims, candidates, *, since=None, until=None):
    """A gateway may record its own home as client_scope. Require independent corroboration."""
    counts = Counter(digest for _, digest in rollouts)
    pending = {}
    for key, indexes in rollouts.items():
        if key in claims or len(indexes) != 1 or counts[key[1]] != 1:
            continue
        rec = records[indexes[0]]
        if rec.route == "gateway" and rec.cache_known and rec.requests == 1 and _in_window(rec.ts, since, until):
            pending[key[1]] = key
    if not pending:
        return {}

    pairs = {}
    for index, profile, scope, rec in candidates:
        key = pending.get(rec.response_key)
        if not key or key[0] == scope or rec.profile != profile:
            continue
        event = rec.event
        if event.get("client_scope") and event["client_scope"] not in (scope, key[0]):
            continue
        # Older digest-bearing rows predate surface and winner fields.
        selected = rec.surface == "responses" and event.get("winner") is True
        historical = not rec.surface and "winner" not in event
        original = records[rollouts[key][0]]
        if not (
            (selected or historical)
            and event.get("status") in ("completed", "tool_pause")
            and not rec.estimated
            and rec.cache_known
            and rec.model != UNKNOWN_MODEL
            and rec.input + rec.cached_input
            and rec.output
            and _usage_mix(rec) == _usage_mix(original)
        ):
            continue
        at, logged = _parse_ts(original.ts), _parse_ts(rec.ts)
        if not at or not logged or abs((at - logged).total_seconds()) > 5:
            continue
        claims[key] += 1
        if rec.ledger_payer == "Unknown":
            original.ledger_payer = "Unknown"
        else:
            pairs[key] = index, rec.route, rec.ledger_payer
    return {key: pair for key, pair in pairs.items() if claims[key] == 1}


def _limit_report(snapshot, rows, number):
    # Account identifiers and free-text notices must never enter the report.
    planes = {}
    for plane, code in (("worker", dot_limits.WORKER), ("room", dot_limits.DAILY)):
        value = snapshot["planes"][plane]
        fields = (
            "state",
            "first_hit_at",
            "last_refusal_at",
            "last_success_at",
            "last_recovery_bounds",
            "observed_at",
            "reset_at",
            "reset_source",
            "reset_precision",
            "reset_basis",
            "estimated_reset_at",
            "confidence",
            "count",
            "retry_after",
            "retry_after_source",
        )
        planes[plane] = {key: value.get(key) for key in fields}
        if "last_recovery_first_hit_at" in value:
            planes[plane]["last_recovery_first_hit_at"] = value["last_recovery_first_hit_at"]
        planes[plane]["refusals"] = sum(
            not row.get("probe")
            and row.get("winner") is not False
            and (row.get("error_code") == code or row.get("server_notice") == code)
            for row in rows
        )
    return {"account": f"Account {number}", "planes": planes}


def collect(
    pctx: ProfileContext,
    *,
    sources: set[str],
    all_profiles: bool,
    claude_dirs: list[str] | None,
    config_path: str | None = None,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    wire: str | None = None,
    session_join: bool = False,
    with_activity: bool = True,
    now: dt.datetime | None = None,
    project: str | None = None,
    client: str | None = None,
    payer: str | None = None,
    include_recovery: bool = False,
) -> Collected:
    sdir = state_dir(pctx.codex_home)
    warnings: list[str] = []
    out_sources: dict[str, dict[str, Any]] = {}
    records: list[UsageRecord] = []
    unmetered = []
    gaps = []

    homes = [CodexHome(pctx.name, pctx.codex_home)]
    if all_profiles:
        seen = {str(pctx.codex_home).casefold()}
        for prof in discover_profiles(config_path):
            key = str(prof.codex_home).casefold()
            if not prof.codex_home.is_dir():
                gaps.append("profiles")
                warnings.append("Missing profile directory. Check the profiles selected by --all-profiles.")
                continue
            if key in seen:
                continue
            seen.add(key)
            homes.append(CodexHome(prof.name, prof.codex_home))

    rollouts: dict[tuple[str, str], list[int]] = {}
    # An explicit home can inherit an email address as its profile name.
    homes = [
        replace(h, profile=f"profile-{client_scope(h.codex_home)[:10]}") if _EMAIL_RE.search(h.profile) else h
        for h in homes
    ]
    origins = {home.profile: client_scope(home.codex_home) for home in homes}
    profile_counts = Counter(home.profile for home in homes)
    rollout_profiles = set()
    if "codex" in sources:
        index = UsageIndex(
            sdir / CODEX_INDEX_FILENAME, kind="dot_bridge.usage-index.codex", parser_version=CODEX_PARSER_VERSION
        )
        scan = read_codex(homes, index)
        index.save()
        if scan.stats.warnings:
            gaps.append("codex")
        warnings += scan.stats.warnings
        out_sources["codex"] = _stats_dict(scan.stats, profiles=[h.profile for h in homes])
        refusals = [
            dict(workspace_credits("out_of_workspace_credits"), member=member_label, observed_at=stamp)
            for member_label, stamp in scan.workspace_refusals
            if _in_window(stamp, since, until)
        ]
        if refusals:
            out_sources["codex"]["workspace_refusals"] = refusals
        if scan.stats.bad_lines:
            warnings.append(f"Skipped {scan.stats.bad_lines} malformed or unmeasurable rollout events.")
        records.extend(scan.records)
        for index_in_report, record in enumerate(records):
            if _in_window(record.ts, since, until):
                rollout_profiles.add(record.profile)
            if record.response_key and profile_counts[record.profile] == 1:
                rollouts.setdefault((origins[record.profile], record.response_key), []).append(index_in_report)

    has_rollouts = bool(records)
    messages = {}
    limits = []
    primary_dot = {}
    ledger_rows = []
    if "bridge" in sources:
        dropped = ambiguous = estimated = rows = 0
        scopes = []
        attempts = []
        claims = Counter()
        for number, home in enumerate(homes, 1):
            recs, bstats = read_bridge(home.codex_home, home.profile)
            invalid = sum(
                _parse_ts(row.get("ts")) is None for row in bstats.ledger_rows if not wire or row.get("surface") == wire
            )
            if invalid:
                warnings.append(f"Cannot date {invalid} ledger rows. Check ledger timestamps.")
            scopes.append({"home": f"Home {number}", **bstats.scope, "invalid_dates": invalid})

            def selected(row):
                return (
                    (not wire or row.get("surface") == wire)
                    and (not project or row.get("project_id") == project)
                    and (not client or row.get("client") == client)
                )

            window_rows = [
                row for row in bstats.ledger_rows if selected(row) and _in_window(row.get("ts"), since, until)
            ]
            dates = [t for row in window_rows if (t := _parse_ts(row.get("ts")))]
            scopes[-1].update(
                window_first=min(dates).isoformat() if dates else None,
                window_last=max(dates).isoformat() if dates else None,
            )
            ledger_rows.extend(window_rows)
            if now is not None:
                snap = dot_limits.snapshot(
                    home.codex_home, now=now.timestamp(), records=bstats.ledger_rows, redact_members=True
                )
                limits.append(_limit_report(snap, window_rows, number))
                if number == 1:
                    primary_dot = {
                        **snap,
                        "planes": {
                            plane: {
                                k: ("<redacted>" if k in ("member", "notice", "retry_hint") and v else v)
                                for k, v in value.items()
                            }
                            for plane, value in snap["planes"].items()
                        },
                    }
            for rec, row, metered in _attempt_usage(recs, bstats.ledger_rows, home.profile):
                if not selected(row):
                    continue
                if (session_join or "claude" in sources) and rec.surface == "messages":
                    # The gateway's worker thread is not the Claude Code session.
                    rec.session_key = ""
                if not metered and not (
                    rec.response_key
                    and rec.surface == "responses"
                    and rollouts
                    and row.get("winner") is True
                    and row.get("status") in ("completed", "tool_pause")
                ):
                    if _in_window(rec.ts, since, until):
                        unmetered.append(rec)
                    continue
                if rec.surface == "messages" and rec.response_key:
                    # A transcript has no trusted account name. Require a unique
                    # winner with a client home in the selected reporting scope.
                    verified = (
                        row.get("winner") is True
                        and row.get("client_scope") in origins.values()
                        and rec.profile == home.profile
                        and profile_counts[home.profile] == 1
                    )
                    messages.setdefault(rec.response_key, []).append(rec if verified else None)
                # A digest alone can only join within its recorded or implicit scope.
                scope = row.get("client_scope") or origins[home.profile]
                key = (scope, rec.response_key)
                if rec.profile != home.profile or (scope != origins[home.profile] and row.get("winner") is not True):
                    key = None
                if rec.surface == "messages":
                    key = None
                if key in rollouts:
                    claims[key] += 1
                attempts.append((home, rec, key))

        # A second home can also claim a winner. Resolve after seeing all claims.
        inferred = _legacy_matches(records, attempts, rollouts, claims, origins, profile_counts) if rollouts else {}
        cross = {}
        cross_count = cross_tokens = 0
        if rollouts and not (wire or project or client):
            if all_profiles:
                # The serving ledger timestamp determines the window after a merge.
                candidates = ((i, h.profile, origins[h.profile], r) for i, (h, r, _) in enumerate(attempts))
                matches = _cross_home_matches(records, rollouts, claims, candidates)
            else:
                matches = _cross_home_matches(
                    records, rollouts, claims, _other_ledgers(pctx, warnings), since=since, until=until
                )
            for key, (index, route, pool) in matches.items():
                match = rollouts[key][0]
                if index is None:
                    # Evidence only. Keep the client's profile, time, counters and turn.
                    rec = records[match] = replace(records[match], route=route, ledger_payer=pool)
                else:
                    # With --all-profiles the attempt itself is in the report. Merge it once.
                    cross[index] = key
                    rec = attempts[index][1]
                if _in_window(rec.ts, since, until):
                    cross_count += 1
                    cross_tokens += rec.total
        inferred_count = inferred_tokens = 0
        joined = set()
        conflicts = {key for key, n in claims.items() if n != 1 or len(rollouts[key]) != 1}
        for key in conflicts:
            for match in rollouts[key]:
                records[match].ledger_payer = "Unknown"
        for index, (home, rec, key) in enumerate(attempts):
            key = cross.get(index, inferred.get(index, key))
            if key in rollouts and key not in conflicts:
                match = rollouts[key][0]
                if _in_window(rec.ts, since, until):
                    joined.add(rec.event.get("conv"))
                # Price the ledger counters as a unit, retaining rollout attribution.
                original = records[match]
                if index in inferred and _in_window(rec.ts, since, until):
                    inferred_count += 1
                    inferred_tokens += rec.total
                if not rec.total:
                    # A selected exchange can establish the route even if only the rollout has counters.
                    rec = replace(
                        rec,
                        **{
                            name: getattr(original, name)
                            for name in (
                                "input",
                                "cached_input",
                                "cache_write",
                                "output",
                                "total",
                                "reasoning",
                                "cache_known",
                                "requests",
                            )
                        },
                    )
                records[match] = replace(
                    rec,
                    profile=original.profile,
                    source=original.source,
                    rollout_provider=original.rollout_provider,
                    session_key=original.session_key,
                    turn_key=original.turn_key,
                    model=original.model if rec.model == UNKNOWN_MODEL else rec.model,
                    effort=rec.effort or original.effort,
                    ctx_tier=original.ctx_tier if rec.ctx_tier is None else rec.ctx_tier,
                )
                dropped += int(_in_window(rec.ts, since, until))
                continue
            if not _in_window(rec.ts, since, until):
                continue
            if not rec.total:
                unmetered.append(rec)
                continue
            if rec.legacy and home.profile in rollout_profiles:
                ambiguous += 1
            records.append(rec)
            rows += 1
            estimated += int(rec.estimated)
        for rec in chain(records, unmetered):
            # The local session already stands for this conversation. Never list it a second time.
            if rec.source == "bridge" and rec.session_key.startswith(CONVERSATION) and rec.event["conv"] in joined:
                rec.session_key = ""
        if conflicts:
            warnings.append(f"Kept {len(conflicts)} ambiguous rollout matches separate.")
        terminal_conflicts = sum(scope["conflicting_terminals"] for scope in scopes)
        if terminal_conflicts:
            warnings.append(
                f"Ledger conflicts: kept first terminal per identity, ignored {terminal_conflicts} conflicting rows."
            )
        winners = sum(scope.get("conflicting_winners", 0) for scope in scopes)
        if winners:
            warnings.append(f"Counted {winners} extra winner claims as usage only.")
        if ambiguous:
            warnings.append(f"Possible legacy overlap: kept {ambiguous} ledger rows without response digests.")
        out_sources["bridge"] = {
            "rows": rows,
            "duplicates_dropped": dropped,
            "ambiguous_overlap": ambiguous + len(conflicts),
            "inferred_matches": inferred_count,
            "inferred_tokens": inferred_tokens,
            "cross_home_matches": cross_count,
            "cross_home_tokens": cross_tokens,
            "dot_limits": limits,
            "estimated_rows": estimated,
            "scope": scopes,
        }
    if "codex" in sources:
        out_sources["codex"]["homes"] = [f"Home {i}" for i in range(1, len(homes) + 1)]

    if "claude" in sources or session_join:
        prior = len(warnings)
        dirs = discover_claude_dirs(claude_dirs, warnings=warnings)
        cindex = UsageIndex(
            sdir / CLAUDE_INDEX_FILENAME, kind="dot_bridge.usage-index.claude", parser_version=CLAUDE_PARSER_VERSION
        )
        crecs, cstats = read_claude(dirs, cindex)
        cindex.save()
        counts = Counter(rec.response_key for rec in crecs if rec.response_key)
        matched = 0
        uncertain = cstats.unkeyed if "bridge" in sources and not wire else 0
        for rec in crecs:
            candidates = messages.get(rec.response_key, [])
            if (
                len(candidates) == 1
                and candidates[0] is not None
                and counts[rec.response_key] == 1
                and rec.requests == 1
            ):
                winner = candidates[0]
                winner.session_key = rec.session_key
                if rec.session_key:
                    matched += int(_in_window(winner.ts, since, until))
                else:
                    uncertain += 1
                continue
            if rec.response_key and "bridge" in sources and _in_window(rec.ts, since, until):
                uncertain += 1
            if "claude" in sources and not wire:
                records.append(rec)
        warnings += cstats.warnings
        out_sources["claude"] = _stats_dict(
            cstats, profiles=[d.profile for d in dirs], matched_messages=matched, unverified_messages=uncertain
        )
        if uncertain:
            warnings.append(
                f"Cannot verify {uncertain} Claude message matches. Check the bridge home and transcript directories."
            )
        if session_join and any(
            getattr(r, "surface", None) == "messages" and r.requests and not r.session_key for r in records
        ):
            warnings.append("Some Messages rows lack session evidence. Supply the matching --claude-dir.")
        if cstats.bad_lines or cstats.files_total != cstats.files_parsed + cstats.files_cached:
            warnings.append("Some Claude transcripts could not be read. Check the files under --claude-dir.")
        if not dirs:
            warnings.append("No Claude Code transcripts found. Supply --claude-dir with a Claude config directory.")
        if len(warnings) != prior:
            gaps.append("claude")
    # Unmatched bridge rows already passed the window filter. Only joined
    # rollouts and transcripts can still fall outside the requested window.
    if has_rollouts or "claude" in sources:
        records = filter_window(records, since, until)
    if payer:
        # Join before filtering. A serving attempt can override the client provider.
        records = [rec for rec in records if rec.payer == payer]
        unmetered = [rec for rec in unmetered if rec.payer == payer]
        selected_events = {id(r.event) for r in chain(records, unmetered) if isinstance(r, _AttemptUsage)}
        ledger_rows = [row for row in ledger_rows if id(row) in selected_events]
    if with_activity and "bridge" in sources:
        out_sources["bridge"].update(
            activity={k: v for k, v in _aggregate_bucket(ledger_rows).items() if k != "server_notices"},
            probe_tokens=sum(_int(r.get("total_tokens")) for r in ledger_rows if r.get("probe")),
        )
    if "codex" in sources:
        reasons = Counter()
        for rec in records:
            if rec.route != "gateway" or rec.source != "codex":
                continue
            key = (origins[rec.profile], rec.response_key)
            if rec.ledger_payer not in (None, "Unknown"):
                continue
            if isinstance(rec, _AttemptUsage):
                reason = "matched record lacks a clear billing route"
            elif "bridge" not in sources:
                reason = "bridge excluded"
            elif not rec.response_key:
                reason = "no response key"
            elif key in conflicts:
                reason = "ambiguous matches"
            elif rec.ledger_payer == "Unknown":
                reason = "matched record lacks a clear billing route"
            else:
                reason = "no matching bridge record"
            reasons[reason] += rec.total
        out_sources["codex"]["unmatched_gateway_tokens"] = dict(reasons)
    return Collected(records, out_sources, warnings, unmetered, gaps, ledger_rows, primary_dot, homes)


def _in_window(raw, since, until):
    if since is None and until is None:
        return True
    ts = _parse_ts(raw) if isinstance(raw, str) else None
    return ts is not None and (since is None or since <= ts) and (until is None or ts < until)


def filter_window(
    records: list[UsageRecord], since: dt.datetime | None, until: dt.datetime | None
) -> list[UsageRecord]:
    return [r for r in records if _in_window(r.ts, since, until)]


# ---------------------------------------------------------------------------- command


@dataclass
class ServerData:
    next_command: str | None = None
    quota_raw: dict[str, Any] | None = None
    network_failure: dict = field(default_factory=dict)
    workspace_refused: bool = False
    attachments: dict[str, Any] = field(default_factory=dict)
    daily: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def _default_backend_factory(pctx: ProfileContext, args: argparse.Namespace) -> Any:
    from .auth import AuthManager
    from .backend import DotsBackendClient

    auth = AuthManager(pctx.codex_home, allow_direct_refresh=bool(getattr(args, "allow_direct_refresh", False)))
    return DotsBackendClient(auth, base_url=getattr(args, "base_url", None))


def _fetch_server(backend: Any, args: argparse.Namespace) -> ServerData:
    sd = ServerData()
    try:
        require_sign_in(backend, getattr(getattr(backend, "auth", None), "codex_home", None))
    except SignInMissing as exc:
        sd.next_command = exc.next_command
        sd.errors.append("Nobody is signed in to this profile.")
        return sd

    def call(label: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - network faults degrade the panel, never the local report
            sd.network_failure.update(network.failure(exc))
            sd.workspace_refused |= workspace_exhausted(exc)
            revoked = getattr(exc, "code", None) == "reauth_required"
            text = str(exc) if revoked else f"{label} unavailable: {type(exc).__name__}"
            if text not in sd.errors:
                sd.errors.append(text)
        return None

    sd.quota_raw = call("/wham/usage", backend.get_usage)
    if args.history:
        sd.attachments["plan_limit_history"] = call("plan_limit_history", backend.get_plan_limit_history)
    if args.breakdown:
        sd.attachments["daily_token_breakdown"] = call(
            "daily token breakdown", backend.get_daily_workspace_user_token_usage_breakdown
        )
    if args.credits:
        sd.attachments["reset_credits"] = call("reset credits", backend.get_rate_limit_reset_credits)
    if args.server:
        sd.daily = call("daily usage breakdown", backend.get_daily_token_usage_breakdown)

    def measured(row):
        return isinstance(row, dict) and any(
            type(row.get(key)) is int and row[key] >= 0
            for key in ("tokens", "total_tokens", "input_tokens", "output_tokens")
        )

    def valid(label, payload):
        if not isinstance(payload, dict):
            return False
        if label == "quota":
            limit = payload.get("rate_limit")
            return (
                isinstance(limit, dict)
                and isinstance(limit.get("allowed"), bool)
                and isinstance(limit.get("limit_reached"), bool)
            )
        if label == "reset_credits":
            return any(
                type(payload.get(k)) is int and payload[k] >= 0 for k in ("available_count", "credits_remaining")
            )
        if label == "plan_limit_history":
            return any(
                isinstance(payload.get(k), list)
                and all(isinstance(row, dict) and quota_fields(row) for row in payload[k])
                for k in ("events", "history", "data")
            )
        days = payload.get("data")
        if not isinstance(days, list):
            return False
        for day in days:
            if not isinstance(day, dict) or _parse_ts(day.get("date")) is None:
                return False
            if label == "server_daily":
                models = day.get("models")
                if not isinstance(models, list) or any(
                    not isinstance(m, dict) or type(m.get("credits")) not in (int, float) for m in models
                ):
                    return False
            elif not measured(day):
                groups = [day[k] for k in ("users", "models") if k in day]
                if not groups or not all(isinstance(g, list) and all(map(measured, g)) for g in groups):
                    return False
        return True

    requested = {"quota": sd.quota_raw, **sd.attachments}
    if args.server:
        requested["server_daily"] = sd.daily
    for label, payload in requested.items():
        if not valid(label, payload):
            sd.missing.append(label)
            sd.errors.append(f"Missing or invalid {label} data. Retry dot_bridge usage when the server is available.")
            if label == "server_daily":
                sd.daily = None
            elif label == "quota":
                if not isinstance(payload, dict):
                    sd.quota_raw = None
            else:
                sd.attachments[label] = None
    if not args.raw:
        sd.daily = quota_fields(sd.daily)
        for key, payload in sd.attachments.items():
            sd.attachments[key] = quota_fields(payload)
    return sd


def _data_notes(collected, total, unpriced, warnings, book, views, data, quota, now, server_errors):
    bridge = collected.sources.get("bridge", {})
    notes = []
    flags = []
    context = []
    gaps = list(collected.gaps)
    for name, info in collected.sources.items():
        if name == "bridge":
            if info["cross_home_matches"]:
                notes.append(
                    f"{info['cross_home_matches']:,} cross-home gateway matches required a unique response digest, "
                    "matching model and token mix, and timestamps within five seconds."
                )
            if info["inferred_matches"]:
                notes.append(
                    f"{info['inferred_matches']:,} inferred legacy matches required the same home, "
                    "model and token mix within two seconds. Ambiguous pairs stay separate."
                )
            notes.append(
                f"Bridge ledger: {info['rows']} metered rows and {info['duplicates_dropped']} matched rollouts."
            )
            for scope in info["scope"]:
                notes.append(_scope_header(scope["home"], scope))
                if scope.get("missing"):
                    notes.append("No ledger in this home. Check the selected profile.")
                if any(
                    scope.get(k)
                    for k in (
                        "missing",
                        "read_error",
                        "truncated_bytes",
                        "truncated_rows",
                        "malformed",
                        "invalid_dates",
                    )
                ):
                    gaps.append("bridge")
        else:
            notes.append(f"{name}: {info['files']} files. Profiles: {', '.join(info['profiles']) or 'none'}.")
            if info["bad_lines"] or info["undecodable"] or info["files"] != info["parsed"] + info["cached"]:
                gaps.append(name)
    incomplete = bool(gaps)
    if incomplete:
        flags.append("Source gaps")
        data["activity"]["incomplete"] = True
        data["health"]["incomplete"] = True
        for day in data["activity"]["token_days"]:
            if day["in_window"]:
                day["partial"] = True
                if not day["pools"]:
                    day["tokens"] = None
        for key in data["health"]["partial"]:
            data["health"]["partial"][key] = True
    data["source_gaps"] = list(dict.fromkeys(gaps))
    for name in data["source_gaps"]:
        if name in collected.sources:
            collected.sources[name]["status"] = "partial"
    if bridge.get("ambiguous_overlap") or collected.sources.get("claude", {}).get("unverified_messages"):
        flags.append("Possible overlap")
    if any(s.get("conflicting_terminals") or s.get("conflicting_winners") for s in bridge.get("scope", [])):
        flags.append("Ledger conflicts")
    if views.legacy:
        flags.append("Legacy rows")
        notes.append(f"Legacy rows {views.legacy:,}. Older gateways omit some counters.")
    if views.metrics.unknown_usage or incomplete:
        flags.append("+ incomplete usage")
        if views.metrics.unknown_usage:
            notes.append(f"Unknown or partial usage on {views.metrics.unknown_usage} attempts.")
        if incomplete:
            for row in [data["summary"], *data["details"], *data["models"], *data["pools"]]:
                row.update(
                    partial_tokens=True,
                    partial_cost=True,
                    partial_outcomes=True,
                    partial_turns=True,
                    partial_sessions=True,
                    partial_average=True,
                )
    if book.warnings:
        flags.append("Check prices")
    if unpriced:
        if total.priced_tokens:
            flags.append("+ priced only")
        notes.append("Unpriced models or incomplete token mix: " + ", ".join(unpriced) + ".")
    if total.estimated_tokens:
        flags.append("~ estimates")
        notes.append(f"Estimates cover {total.estimated_tokens:,} tokens. We estimate four characters per token.")
    if total.measured_input < total.input + total.cached_input + total.cache_write:
        flags.append("Cache measured only")
        notes.append("We price unclassified input as uncached. Cache percentages cover only measured input.")
    if views.metrics.unknown_outcomes:
        flags.append("Known turns only")
        notes.append("Some events lack a turn boundary. Turn totals count only observed turns.")
    if views.missing_session and views.sessions:
        flags.append("+ known sessions")
        notes.append("Some events lack a session. Session totals count distinct recorded sessions.")
    notes.extend(
        [
            "Turns include ledger terminals and distinct Codex turn boundaries.",
            "Events count selected exchanges and transcript requests.",
            "Success and failure rates use known terminal outcomes. They exclude refusals for bad caller input.",
            "Average tokens use only turns with counters. A plus marks incomplete coverage.",
            "A plus on cost includes only known prices. When sources overlap, totals can include duplicate work.",
            "Fail/known shows failures divided by recorded outcomes. Latencies show the first output.",
            "Only explicit hedge branches count. Retries and other attempts alone cannot prove a hedge.",
            "Throttled counts explicit throttle flags. Limits include quota errors even when no throttle flag appears.",
            "Unassigned rows lack billing evidence. Older rows and gateway rollouts can omit the credit pool.",
            "Failures count errors, timeouts and failed turns. First output uses nearest ranks on selected attempts.",
            "Share uses known tokens. Losing attempts contribute tokens and cost only. Probes do not count.",
            "Credit pools follow recorded billing evidence. Configured pools and accounts use anonymous labels.",
            "Input excludes measured reads and writes. Output includes reasoning. API costs use list prices.",
        ]
    )
    if collected.sources.get("claude"):
        notes.append("Claude shows list prices. Bridge estimates use the served model.")
    pricing = [d["detail"] + (" " + d["as_of"] if d["as_of"] else "") for d in book.describe() if d["models"]]
    if pricing:
        notes.append("Pricing: " + ". ".join(pricing))
        if quota:
            context.append("Pricing: " + pricing[0])
    if quota:
        context.append(render_quota(quota, Style(), tz=views.tz, now=now).splitlines()[0])
        windows = []
        for w in quota["windows"][:2]:
            reset = _parse_ts(w["reset_at"]) if w.get("reset_at") else None
            pct = format_pct(w["used_percent"], 0) if w["used_percent"] is not None else "?"
            windows.append(f"{w['name']} {pct} used" + (" resets " + _relative(reset - now) if reset else ""))
        if windows:
            context.append("   ".join(windows))
    context.extend(f"warning: {w}" for w in server_errors[:1])
    notes.extend(f"warning: {w}" for w in warnings)
    if bridge:
        notes.append(_activity(bridge["activity"]) if "activity" in bridge else "Ledger activity")
    data.update(
        qualifiers=["   /   ".join(flags)] if flags else [], context=context, notes=notes, note_count=len(notes)
    )
    return bool(
        incomplete
        or warnings
        or views.metrics.unknown_usage
        or views.metrics.unknown_outcomes
        or data["summary"]["rollout_turns"]
        or any(data["health"]["partial"].values())
        or views.unknown_codes
        or views.invalid_dates
        or "Unknown" in views.pools
        or "Gateway unassigned" in views.pools
        or views.legacy
        or not data["details"]
        or unpriced
        or total.estimated_tokens
        or views.missing_session
        or total.measured_input < total.input + total.cached_input + total.cache_write
    )


def _anchors(grouping, collected, pctx, primary, factory, args, now):
    needed = {(member(r), r.payer) for r in chain(collected.records, collected.unmetered)}
    limits = collected.sources.get("bridge", {}).get("dot_limits", [])
    for i, home in enumerate(collected.homes):
        name = home.profile
        if (name, "dot") in needed:
            # Even --source codex can contain Dot gateway rollouts.
            snapshot = limits[i] if limits else dot_limits.snapshot(home.codex_home, now=now.timestamp())
            grouping.anchors[name, "dot"] = dot_anchor(snapshot["planes"]["worker"])
        if (name, "codex") not in needed:
            continue
        raw = primary if i == 0 else None
        if i and factory:
            ctx = replace(pctx, name=name, codex_home=home.codex_home, email=None)
            try:
                quota_client = factory(ctx, args)
                try:
                    raw = quota_client.get_usage()
                finally:
                    if close := getattr(quota_client, "close", None):
                        close()
            except Exception:
                collected.warnings.append(f"Quota lookup failed for Account {i + 1}. Using local evidence.")
        grouping.anchors[name, "codex"] = codex_anchor(raw, home.codex_home)


def gateway_client_hours(homes, since, until=None, *, client=None):
    """Count named, authenticated requests in the retained access logs by UTC hour."""
    from .fileio import access_lines
    from .gateway_share import valid_name

    groups = {}
    for home in homes:
        try:
            for line in access_lines(home / ".dot_bridge" / "gateway-access.jsonl"):
                try:
                    row = json.loads(line)
                except (UnicodeError, ValueError):
                    continue
                if not isinstance(row, dict) or row.get("event") or type(row.get("status")) is not int:
                    continue
                name = row.get("client")
                if not valid_name(name) or (client is not None and name != client):
                    continue
                stamp = _parse_ts(row.get("ts"))
                if stamp is None or (since and stamp < since) or (until and stamp >= until):
                    continue
                hour = stamp.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:00:00Z")
                key = (hour, name)
                if key not in groups:
                    groups[key] = dict(
                        hour=hour,
                        client=name,
                        requests=0,
                        refused=0,
                        measured_requests=0,
                        input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                    )
                group = groups[key]
                group["requests"] += 1
                group["refused"] += 400 <= row["status"] < 500 and row["status"] != 499
                counts = gateway_token_counts(row)
                group["measured_requests"] += bool(counts)
                for counter, value in counts.items():
                    group[counter] += value
        except FileNotFoundError:
            continue
    return [groups[key] for key in sorted(groups)]


def reported_gateway_client_hours(home, since, *, http):
    """A local operator sees all clients. An HTTP caller sees only its authenticated name."""
    from .gateway_share import request_client

    client = request_client.get() if http else None
    if http and not client:
        return []
    return gateway_client_hours(
        [home], parse_bound(since or DEFAULT_WINDOW, tz=None, end=False, now=dt.datetime.now(dt.UTC)), client=client
    )


def run_usage(
    args: argparse.Namespace,
    pctx: ProfileContext,
    *,
    out: TextIO | None = None,
    backend_factory: Callable[[ProfileContext, argparse.Namespace], Any] | None = None,
    now: dt.datetime | None = None,
    tz: dt.tzinfo | None = None,
    http_get: Callable[[str], bytes] | None = None,
    legacy_server: dict | None = None,
) -> int:
    stream = out or sys.stdout
    # astimezone(None) uses the historical system offset for each boundary.
    window_tz = tz
    tz = tz or _local_tz()
    now = now or dt.datetime.now(dt.UTC)
    analytics = getattr(args, "command", None) in ("stats", "analytics")
    group = getattr(args, "group_by", None)
    if group and args.by:
        raise ValidationError("Choose either --by or --group-by.")
    selected_by = args.by or ("route" if group == "plane" else group)
    plain = getattr(args, "table", False)
    if plain:
        if getattr(args, "view", None) or args.raw:
            raise ValidationError("Use --table with --by or omit --table to select a view.")
        selected_by = selected_by or "route"
    by = selected_by or "model"
    payer = getattr(args, "payer", None)
    until = parse_bound(args.until, tz=tz, end=True, now=now)
    grouping = Grouping.options(args, by, until or now, window_tz)
    if len(grouping.levels) > 1 and not args.by:
        raise ValidationError("Choose --by before adding --then-by.")
    windowed = "window" in grouping.levels
    if windowed:
        until = grouping.end
    detailed = windowed or by == "payer" or len(grouping.levels) > 1
    # Keep legacy JSON scripts local unless they explicitly request a server component.
    online = not args.offline and not (
        (plain or (analytics and args.as_json))
        and not (args.server or args.raw or args.credits or args.refresh_pricing or grouping.quota)
    )
    wire = getattr(args, "wire", None) or getattr(args, "surface", None)
    project, client = getattr(args, "project", None), getattr(args, "client", None)
    ledger_only = bool(wire or project or client or group)
    if ledger_only and (args.source not in (None, "bridge") or args.include_claude):
        raise ValidationError("Ledger filters require --source bridge.")
    if wire and (args.raw or args.source not in (None, "default", "bridge")):
        raise ValidationError("Wire filtering needs the ledger. Run dot_bridge usage --source bridge --wire messages.")
    if args.raw and not online:
        raise ValidationError("--raw shows server data; it cannot be combined with --offline.")

    forbidden: set[str] = {pctx.email} if pctx.email else set()
    server = ServerData()
    if not online and legacy_server is None:
        for option in ("server", "history", "breakdown", "credits"):
            if getattr(args, option):
                server.missing.append(option)
                server.errors.append(f"Skipped --{option} offline. Retry dot_bridge usage without --offline.")
    if online:
        backend = (backend_factory or _default_backend_factory)(pctx, args)
        try:
            server = _fetch_server(backend, args)
        finally:
            close = getattr(backend, "close", None)
            if callable(close):
                close()
        for payload in (server.quota_raw, server.daily, *server.attachments.values()):
            _collect_identifiers(payload, forbidden)

    next_command = server.next_command
    if next_command:
        profile = pctx.name
        try:
            assert_no_identifiers(f"{profile} {next_command}", forbidden)
        except BridgeError:
            # Usage reports must also be shareable when a home path includes an email.
            profile, next_command = "this profile", "dot_bridge doctor"

    if args.raw:
        body: dict[str, Any] = redact_mapping(redact_server_payload(server.quota_raw or {}))
        if server.attachments:
            body = {
                "usage": body,
                **{k: redact_mapping(redact_server_payload(v)) for k, v in server.attachments.items()},
            }
        if args.server:
            body["server_daily"] = redact_mapping(redact_server_payload(server.daily))
        if args.credits:
            from .model_cli import cost_evidence

            body["cost"] = cost_evidence(pctx.codex_home)
        if server.errors:
            body.update(server.network_failure)
            if server.workspace_refused:
                body["workspace_credits"] = workspace_credits("out_of_workspace_credits")
            body["errors"] = server.errors
            body["status"] = "partial"
        if next_command:
            body["next_command"] = next_command
        text = json.dumps(body, ensure_ascii=False, indent=2)
        assert_no_identifiers(text, forbidden)
        stream.write(text + "\n")
        return int(bool(server.errors))

    src_arg = "bridge" if ledger_only else args.source or "default"
    if src_arg == "all":
        sources = {"codex", "bridge", "claude"}
    elif src_arg == "default":
        sources = {"codex", "bridge"} | ({"claude"} if args.include_claude else set())
    else:
        sources = {src_arg} | ({"claude"} if args.include_claude else set())

    since_raw = args.since if args.since is not None else (None if by == "month" else DEFAULT_WINDOW)
    since = parse_bound(since_raw, tz=tz, end=False, now=grouping.end if windowed else now)
    if since and until and since >= until:
        raise ValidationError("--since must be earlier than --until.")

    book = load_pricebook(
        state_dir(pctx.codex_home), offline=not online, refresh=args.refresh_pricing, now=now, http_get=http_get
    )
    show_notes = getattr(args, "notes", False)
    collected = collect(
        pctx,
        with_activity=True,
        payer=payer,
        include_recovery=detailed,
        now=now,
        project=project,
        client=client,
        sources=sources,
        all_profiles=args.all_profiles,
        claude_dirs=args.claude_dir,
        config_path=getattr(args, "cg_config", None),
        wire=wire,
        session_join=bool(wire and by == "session"),
        since=since,
        until=until,
    )
    # The ledger groups client applications. Gateway client names come from authenticated token files.
    client_hours = None
    if args.by == "client" and "bridge" in sources and not (wire or project or payer):
        client_hours = gateway_client_hours((h.codex_home for h in collected.homes), since, until, client=client)
    records = collected.records
    members = [home.profile for home in collected.homes]
    if grouping.quota:
        factory = (backend_factory or _default_backend_factory) if online else None
        _anchors(grouping, collected, pctx, server.quota_raw, factory, args, now)
    if detailed and "account" in grouping.levels:
        grouping.set_member_labels(members, chain(records, collected.unmetered))
    views = _Views(
        by,
        tz,
        since,
        until,
        now,
        breakdown=args.as_json or by == "day",
        grouping=grouping if detailed else None,
        members=members if args.all_profiles and detailed else (),
    )
    groups, total, unpriced = aggregate(records, by, book, tz=tz, views=views)
    data = views.finish(groups, total, collected.unmetered)
    if detailed and not args.as_json:
        data["levels"] = grouping.levels
        data["usage_rows"] = [g.to_dict(include_calls=True) | grouping.fields[g.key] for g in groups]
        data["usage_total"] = total.to_dict(include_calls=True)
    if args.all_profiles and detailed:
        data["member_totals"] = [
            g.to_dict(include_calls=True) | {"account": grouping.profile_labels.get(g.key, f"Account {i}")}
            for i, g in enumerate(views.members.values(), 1)
        ]
    bridge = collected.sources.get("bridge", {})
    data["dot_limits"] = bridge.get("dot_limits", [])
    data["ledger"] = bridge.get("activity")
    data["overlap"] = bridge.get("ambiguous_overlap", 0)
    data["coverage"] = bridge.get("scope", [])
    data["inferred_tokens"] = bridge.get("inferred_tokens", 0)
    data["cross_home_tokens"] = bridge.get("cross_home_tokens", 0)
    data["gateway_reasons"] = collected.sources.get("codex", {}).get("unmatched_gateway_tokens", {})
    warnings = [*collected.warnings, *book.warnings, *server.errors]
    if views.contradictions:
        warnings.append(
            f"{views.contradictions} ledger rows mark their counters unknown. Check the ledger before using totals."
        )
    quota = None
    if isinstance(server.quota_raw, dict):
        quota = summarize_quota(server.quota_raw, now=now.timestamp())
    else:
        from .analytics import codex_summary
        from .quota_cache import load_preflight

        if cached := load_preflight(pctx.codex_home):
            summary = codex_summary(cached["preflight"])
            quota = summarize_quota(summary)
            quota.update(cached_at=cached["fetched_at"], limit_reached=summary["limit_reached"])
            for slot, name in (("window_5h", "5-hour"), ("window_week", "Weekly")):
                window = summary[slot]
                quota["windows"].append(
                    dict(
                        name=name,
                        used_percent=window["used_percent"],
                        reset_at=window["resets_at"],
                        source=window["source"],
                    )
                )
    if server.workspace_refused:
        quota = quota or summarize_quota({})
        quota["workspace_credits"] = workspace_credits("out_of_workspace_credits")
    if quota and "bridge" in sources:
        add_workspace_history(quota, pctx.codex_home)
    offset = now.astimezone(tz).strftime("%z")
    tz_label = f"UTC{offset[:3]}:{offset[3:]}" if offset else "UTC"

    stats = collected.sources.get("claude", {})
    if (stats or wire) and any(s.get("missing") for s in collected.sources.get("bridge", {}).get("scope", [])):
        warnings.append("A bridge ledger is missing. Check the selected profile before comparing usage.")
    partial = _data_notes(collected, total, unpriced, warnings, book, views, data, quota, now, server.errors)
    if bridge.get("activity", {}).get("unknown_model_call_rows") or (
        legacy_server and legacy_server.get("partial_reasons")
    ):
        partial = True
    data["status"] = "partial" if partial else "complete"
    data["scope"] = ", ".join(collected.sources)
    if server.errors:
        data["source_gaps"].extend(server.missing)
    if args.credits:
        from .model_cli import cost_evidence

        cost = cost_evidence(pctx.codex_home, estimate=total.cost_or_none)
    if args.as_json:
        doc: dict[str, Any] = {
            **({"cost": cost} if args.credits else {}),
            "schema_version": USAGE_SCHEMA_VERSION,
            "kind": "dot_bridge.usage",
            "status": "partial" if partial else "complete",
            "views": data,
            "generated_at": now.astimezone(dt.UTC).isoformat().replace("+00:00", "Z"),
            "group_by": by,
            "window": {
                "since": since.isoformat().replace("+00:00", "Z") if since else None,
                "until": until.isoformat().replace("+00:00", "Z") if until else None,
                "timezone": tz_label,
            },
            "sources": collected.sources,
            "conventions": dict(CONVENTIONS),
            "rows": [],
            "totals": {k: v for k, v in total.to_dict(include_calls=detailed).items() if k not in ("key", "label")},
            "pricing": {"tables": book.describe(), "unpriced_models": unpriced},
            "quota": quota if server.quota_raw is not None or server.workspace_refused else None,
            **({"cached_quota": quota} if quota and "cached_at" in quota else {}),
            **server.network_failure,
            "warnings": warnings,
        }
        if client_hours is not None:
            doc["gateway_client_hours"] = client_hours
        if detailed:
            doc["group_levels"] = grouping.levels
            doc["conventions"]["calls"] = "Recorded model calls, using requests where missing (estimated_calls)."
        if payer:
            doc["payer"] = payer
        if args.all_profiles and detailed:
            doc["member_totals"] = data.pop("member_totals")
        doc["totals"].update(
            partial_model_calls=bool(bridge.get("activity", {}).get("unknown_model_call_rows")),
            partial_cost=data["summary"]["partial_cost"],
            partial_tokens=data["summary"]["partial_tokens"],
            turns=data["summary"]["turns"],
            partial_turns=data["summary"]["partial_turns"],
            refused=data["summary"]["refused"],
        )
        if analytics:
            scopes = bridge.get("scope", [])
            scope = dict(scopes[0]) if scopes else {}
            scope["since"] = since_raw
            if "window_first" in scope:
                scope.update(first=scope["window_first"], last=scope["window_last"])
            legacy = AnalyticsLedger(pctx.codex_home).summarize_records(
                collected.ledger_rows, scope, since_raw, project, group, client, wire
            )
            # Retain the original ledger-only counters separately when rollouts contribute.
            doc["ledger_totals"] = legacy["totals"]
            doc["totals"] = {
                **legacy.pop("totals"),
                **doc["totals"],
                "total_tokens": total.total,
                "input_tokens": total.input + total.cached_input + total.cache_write,
                "measured_input_tokens": total.measured_input,
                "cached_input_tokens": doc["totals"]["cached_input"],
                "cache_write_tokens": total.cache_write,
                "output_tokens": total.output,
                "reasoning_tokens": total.reasoning,
                "cache_hit_rate_pct": round(100 * total.cached_input / total.measured_input, 2)
                if total.measured_input
                else None,
            }
            legacy.pop("status")
            doc.update(legacy)
            doc["dot"] = collected.dot
            if legacy_server is not None:
                reasons = [*doc.get("partial_reasons", []), *legacy_server.get("partial_reasons", [])]
                doc.update(legacy_server)
                if reasons:
                    doc["partial_reasons"] = reasons
        if stats or wire:
            doc["claude_pricing"] = (
                "Claude shows list prices. Bridge estimates use the served model, excluding Dot balances."
            )
        for g in groups:
            row = g.to_dict(include_calls=detailed)
            if detailed:
                row.update(grouping.fields[g.key])
            frac, basis = share_of(g, total)
            row["share"] = round(frac, 6) if frac is not None else None
            row["share_basis"] = basis
            doc["rows"].append(row)
        if server.attachments:
            doc["server"] = {k: redact_mapping(redact_server_payload(v)) for k, v in server.attachments.items()}
        if args.server:
            doc["server_daily"] = redact_mapping(redact_server_payload(server.daily)) if server.daily else None
        if next_command:
            doc["next_command"] = next_command
        text = json.dumps(doc, ensure_ascii=False, indent=2)
        assert_no_identifiers(text, forbidden)
        stream.write(text + "\n")
        return 0

    display = Display(stream, args.no_color or plain)
    style = display.style
    view = getattr(args, "view", None) or "overview"
    name = f"By {by}" if selected_by else ("Usage" if view == "overview" else view.title())
    dates = data["activity"]
    start = dt.date.fromisoformat(dates["start"])
    end = dt.date.fromisoformat(dates["end"])
    period = f"{start:%b %d} to {end:%b %d}" if start.year == end.year else f"{start} to {end}"
    title = f"{name}   {period} ({tz_label})"
    if plain:
        display.line(title)
        if data["status"] == "partial":
            display.paragraph("Partial " + data["scope"] + " report")
        if by == "route":
            display.line("Bridge turns by route and rollout usage")
        display.detail(data, by, args.limit if by == "session" else None, plain=True)
        display.bridge(data)
        display.line("* Cache share uses measured input only.")
        display.footer(data, show_notes)
        if show_notes:
            for note in data["notes"]:
                display.paragraph(note)
        parts = ["\n".join(display.lines), render_analytics(collected.ledger_rows, group, style)]
    else:
        parts = [display.render(data, title, selected_by, view, args.limit if by == "session" else None, show_notes)]
    if client_hours:
        columns = ("UTC hour", "Client", "Requests", "Refused", "Metered", "Input tokens", "Output tokens", "Tokens")
        fields = (
            "hour",
            "client",
            "requests",
            "refused",
            "measured_requests",
            "input_tokens",
            "output_tokens",
            "total_tokens",
        )
        parts.append(
            "Gateway requests\n"
            + render_table(
                [Column(c) for c in columns], [[row[k] for k in fields] for row in client_hours], style=style
            )
        )
    if data["rollout_payers"]:
        parts.append(
            "\n".join(
                f"Rollout payer {row['payer']} via {row['provider']} ({row['basis']})  {row['tokens']:,} tokens"
                for row in data["rollout_payers"]
            )
        )
    if quota and (show_notes or workspace_exhausted(quota) or quota["workspace_credits"].get("last_refusal")):
        parts.append(render_quota(quota, style, tz=tz, now=now))
    if refusals := collected.sources.get("codex", {}).get("workspace_refusals"):
        parts.append(f"Recorded {len(refusals)} Codex workspace credit refusals (shared by members).")
    if args.credits:
        parts.append("Dot balance unverified. Dot quote unpriced. Historical estimates use usage price tables.")
    if args.server:
        if server.daily:
            parts.append(render_server_daily(redact_server_payload(server.daily), style))
        else:
            parts.append("Server daily usage unavailable.")
    for name, payload in server.attachments.items():
        if payload is not None:
            parts.append(style.paint(f"Server: {name} (redacted)", "bold"))
            parts.append(json.dumps(redact_mapping(redact_server_payload(payload)), ensure_ascii=False, indent=2))

    text = "\n\n".join(parts)
    assert_no_identifiers(text, forbidden)
    if next_command:
        print(f"Partial result: no sign-in for {profile}\nRun `{next_command}`.", file=sys.stderr)
    stream.write(text + "\n")
    return 0


# ---------------------------------------------------------------------------- analytics table


def _ms(val: int | None) -> str:
    if val is None:
        return "-"
    return f"{val / 1000:.1f}s" if val >= 1000 else f"{val}ms"


def _scope_header(home, scope):
    first, last = scope["first"], scope["last"]
    dates = f"{first} to {last}" if first else "no rows"
    limits = f"{scope['max_bytes'] / 1048576:g} MiB / {scope['max_records']:,} rows"
    clipped = [k for k in ("bytes", "rows") if scope["truncated_" + k]]
    state = "truncated by " + " and ".join(clipped) if clipped else "within limits"
    if scope.get("read_error"):
        state = "read failed"
    if scope.get("missing"):
        state = "missing"
    scan = f"tail {limits}" if scope["max_bytes"] or scope["max_records"] else f"{scope.get('segments', 1)} files"
    header = f"Ledger {home} | {scan} ({state}) | {dates} | malformed {scope['malformed']}"
    if scope["duplicate_terminals"] or scope["conflicting_terminals"]:
        header += (
            f" | duplicate terminals {scope['duplicate_terminals']}"
            f" | conflicts {scope['conflicting_terminals']} (first terminal retained)"
        )
    if scope.get("conflicting_winners"):
        header += f" | extra winner claims {scope['conflicting_winners']} (usage only)"
    return header


def _activity(totals):
    calls = totals["model_calls"]
    if calls is not None and totals["unknown_model_call_rows"]:
        calls = f"{calls}+"
    parts = [
        f"Ledger activity  {totals['turns']} turns, {totals['http_exchanges']} HTTP exchanges, "
        f"{calls if calls is not None else 'unknown'} model calls, {totals['completed']} completions"
    ]
    statuses = totals["statuses"]
    if totals.get("attempts"):
        parts.append(f"Physical attempts {totals['attempts']}, including {totals['loser_tokens']:,} tokens on losers.")
    parts.append("Statuses  " + (", ".join(f"{k} {v}" for k, v in sorted(statuses.items())) or "none"))
    parts.append(
        "Latency p50 / p95  "
        + " | ".join(
            f"{unit} {_ms(sample['p50_ms'])} / {_ms(sample['p95_ms'])} (n={sample['samples']})"
            for unit, sample in totals["latency"].items()
        )
    )
    parts.append(
        f"Unknown usage rows {totals['unknown_usage_rows']}. Unknown model-call rows "
        f"{totals['unknown_model_call_rows']}. Partial usage rows {totals['partial_usage_rows']}. "
        f"HTTP counts instrumented exchanges only. Legacy rows {totals['legacy_rows']}."
    )
    if totals["estimated_turns"]:
        parts.append(f"Estimated tokens {totals['estimated_tokens']:,} (four characters per token).")
    return "\n".join(parts)


def render_analytics(records: list[dict[str, Any]], group_by: str | None, style: Style) -> str:
    """Supplement the plain table with bridge-only diagnostics for pipes."""
    failures = failure_summary(records)
    totals = _aggregate_bucket(records)
    records = [r for r in records if not r.get("probe")]
    parts = []
    if group_by in ("surface", "client", "plane"):
        counts = Counter(str(r.get(group_by) or "unknown") for r in records)
        parts.append("Ledger attempts by " + group_by + "  " + ", ".join(f"{k} {n}" for k, n in counts.items()))
    parts.append(_activity(totals))
    codes: dict[str, int] = {}
    for rec in records:
        if rec.get("winner") is not False and rec.get("status") in (
            "failed",
            "error",
            "timeout",
            "cancelled",
            "refused",
            "partial_failure",
        ):
            code = str(rec.get("error_code") or rec.get("status") or "unknown")
            codes[code] = codes.get(code, 0) + 1
    if codes:
        parts.append(style.paint("Failures by code", "bold"))
        parts.append(
            render_table(
                [Column("Code", shrinkable=True), Column("Count", "right")],
                [[k, str(v)] for k, v in sorted(codes.items(), key=lambda kv: (-kv[1], kv[0]))],
                style=style,
            )
        )
    if failures["top_causes"]:
        parts.append(style.paint("Failures by stage and cause", "bold"))
        parts.append(
            "\n".join(
                f"{f['count']} x {f['stage']} / {f['error_code']} ({f['upstream']}) "
                f"{f['cause']}. {f['suggested_action'] or ''}"
                for f in failures["top_causes"]
            )
        )
    return "\n\n".join(parts)
