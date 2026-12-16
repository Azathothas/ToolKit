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
from pathlib import Path
from typing import Any, TextIO

from .analytics import (
    ATTEMPT_GROUPS,
    AnalyticsLedger,
    _aggregate_bucket,
    _parse_since_ts,
    _parse_window_entry,
    client_scope,
    failure_summary,
    quota_fields,
)
from .errors import BridgeError, ValidationError, redact_mapping
from .pricing import PriceBook, load_pricebook
from .profiles import ProfileContext, discover_profiles
from .usage_sources import (
    CLAUDE_INDEX_FILENAME,
    CLAUDE_PARSER_VERSION,
    CODEX_INDEX_FILENAME,
    CODEX_PARSER_VERSION,
    UNKNOWN_MODEL,
    CodexHome,
    ScanStats,
    UsageIndex,
    UsageRecord,
    _int,
    discover_claude_dirs,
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

USAGE_SCHEMA_VERSION = 1
GROUP_BY_CHOICES = ("model", "day", "month", "session", "source", "route", "profile", *ATTEMPT_GROUPS)
SOURCE_CHOICES = ("codex", "bridge", "claude", "all")
DEFAULT_WINDOW = "30d"
DEFAULT_SESSION_LIMIT = 25
BAR_WIDTH = 24
QUOTA_BAR_WIDTH = 20

CONVENTIONS = {
    "input": "uncached input tokens (OpenAI input_tokens minus cached and cache-write tokens)",
    "cache_read": "Measured cache reads only. Null when unknown. Unclassified input stays in input.",
    "estimated_tokens": "Room estimates round prompt and reply characters up separately after dividing by four.",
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


def parse_bound(raw: str | None, *, tz: dt.tzinfo, end: bool, now: dt.datetime | None = None) -> dt.datetime | None:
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
    reasoning: int = 0
    total: int = 0
    requests: int = 0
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

    def add(self, rec: UsageRecord, cost: float | None) -> None:
        self.input += rec.input
        if rec.cache_known and not rec.estimated:
            self.measured_input += (
                rec.measured_input if rec.measured_input is not None else rec.input + rec.cached_input + rec.cache_write
            )
            self.cached_input += rec.cached_input
        self.cache_write += rec.cache_write
        self.output += rec.output
        self.reasoning += rec.reasoning
        self.total += rec.total
        self.requests += rec.requests
        if cost is None:
            self.unpriced_tokens += rec.total
        else:
            self.cost += cost
            self.priced_tokens += rec.total
        if rec.estimated:
            self.estimated_tokens += rec.total
        self.first_ts = rec.ts if self.first_ts is None or rec.ts < self.first_ts else self.first_ts
        self.last_ts = rec.ts if self.last_ts is None or rec.ts > self.last_ts else self.last_ts
        m = self.models.setdefault(rec.model, [0, 0.0, 0])
        m[0] += rec.total
        if cost is not None:
            m[1] += cost
            m[2] = 1

    def to_dict(self) -> dict[str, Any]:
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

    def to_dict(self):
        return {key: getattr(self, key) for key in (*UsageRecord.__slots__, *ATTEMPT_GROUPS)}


def _attempt_usage(records: list[UsageRecord], rows: list[dict[str, Any]]):
    # read_bridge emits a normalized record in ledger order for each row
    # with counters. Keep its pricing and cache rules, including for losers.
    metered = (
        row
        for row in rows
        if _int(row.get("input_tokens")) or _int(row.get("output_tokens")) or row.get("total_tokens")
    )
    for rec, row in zip(records, metered, strict=True):
        if row.get("probe"):
            continue
        if row.get("winner") is False:
            rec = replace(rec, requests=0, response_key="")
        yield _AttemptUsage(**rec.to_dict(), **{key: row.get(key) or "" for key in ATTEMPT_GROUPS}), row


def group_key(rec: UsageRecord, by: str, tz: dt.tzinfo) -> tuple[str, str]:
    if by in ATTEMPT_GROUPS:
        value = getattr(rec, by, "") or "unknown"
        return value, value
    if by in ("day", "month"):
        parsed = _parse_ts(rec.ts)
        local = parsed.astimezone(tz) if parsed else None
        if local is None:
            return "unknown", "unknown"
        key = local.strftime("%Y-%m-%d" if by == "day" else "%Y-%m")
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
    records: list[UsageRecord], by: str, book: PriceBook, *, tz: dt.tzinfo
) -> tuple[list[Group], Group, list[str]]:
    """Groups (sorted for display), the grand total, and the unpriced model names."""
    groups: dict[str, Group] = {}
    total = Group(key="total", label="Total")
    unpriced: set[str] = set()
    for rec in records:
        cost = book.cost(
            rec.model,
            input_tokens=rec.input,
            cache_read=rec.cached_input,
            cache_write=rec.cache_write,
            cache_write_1h=rec.cache_write_1h,
            output=rec.output,
            ctx_tier=rec.ctx_tier or 0,
        )
        if cost is None:
            unpriced.add(rec.model)
        key, label = group_key(rec, by, tz)
        g = groups.get(key)
        if g is None:
            g = groups[key] = Group(key=key, label=label)
        g.add(rec, cost)
        total.add(rec, cost)
    if by in ("day", "month"):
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


# ---------------------------------------------------------------------------- quota panel


def summarize_quota(raw: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """Allowlisted, identifier-free view of /wham/usage."""
    out: dict[str, Any] = {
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
            out["windows"].append({"name": f"{prefix}{name}", **info})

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
    lines = [style.paint(head, "bold+bad" if q.get("limit_reached") else "bold")]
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


def collect(
    pctx: ProfileContext,
    *,
    sources: set[str],
    all_profiles: bool,
    claude_dirs: list[str] | None,
    config_path: str | None = None,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
) -> Collected:
    sdir = state_dir(pctx.codex_home)
    warnings: list[str] = []
    out_sources: dict[str, dict[str, Any]] = {}
    records: list[UsageRecord] = []

    homes = [CodexHome(pctx.name, pctx.codex_home)]
    if all_profiles:
        seen = {str(pctx.codex_home).casefold()}
        for prof in discover_profiles(config_path):
            key = str(prof.codex_home).casefold()
            if key in seen or not prof.codex_home.is_dir():
                continue
            seen.add(key)
            homes.append(CodexHome(prof.name, prof.codex_home))

    rollouts: dict[tuple[str, str], list[int]] = {}
    origins = {home.profile: client_scope(home.codex_home) for home in homes}
    profile_counts = Counter(home.profile for home in homes)
    rollout_profiles = set()
    if "codex" in sources:
        index = UsageIndex(
            sdir / CODEX_INDEX_FILENAME, kind="dot_bridge.usage-index.codex", parser_version=CODEX_PARSER_VERSION
        )
        scan = read_codex(homes, index)
        index.save()
        warnings += scan.stats.warnings
        out_sources["codex"] = _stats_dict(scan.stats, profiles=[h.profile for h in homes])
        if scan.stats.bad_lines:
            warnings.append(f"Skipped {scan.stats.bad_lines} malformed or unmeasurable rollout events.")
        records.extend(scan.records)
        for index_in_report, record in enumerate(records):
            if _in_window(record.ts, since, until):
                rollout_profiles.add(record.profile)
            if record.response_key and profile_counts[record.profile] == 1:
                rollouts.setdefault((origins[record.profile], record.response_key), []).append(index_in_report)

    if "bridge" in sources:
        dropped = ambiguous = estimated = rows = 0
        scopes = []
        ledger_rows = []
        attempts = []
        claims = Counter()
        for home in homes:
            recs, bstats = read_bridge(home.codex_home, home.profile)
            scopes.append({"home": str(home.codex_home), **bstats.scope})
            ledger_rows.extend(row for row in bstats.ledger_rows if _in_window(row.get("ts"), since, until))
            for rec, row in _attempt_usage(recs, bstats.ledger_rows):
                # Legacy unscoped rows can only match their own profile. Never
                # infer a cross-home owner from the response id alone.
                scope = row.get("client_scope") or origins[home.profile]
                key = (scope, rec.response_key)
                if rec.profile != home.profile or (scope != origins[home.profile] and row.get("winner") is not True):
                    key = None
                if key in rollouts:
                    claims[key] += 1
                attempts.append((home, rec, key))

        # A second home can also claim a winner. Resolve after seeing all claims.
        conflicts = {key for key, n in claims.items() if n != 1 or len(rollouts[key]) != 1}
        for home, rec, key in attempts:
            if key in rollouts and key not in conflicts:
                match = rollouts[key][0]
                # Price the ledger counters as a unit, retaining rollout attribution.
                original = records[match]
                records[match] = replace(
                    rec,
                    source=original.source,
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
            if rec.legacy and home.profile in rollout_profiles:
                ambiguous += 1
            records.append(rec)
            rows += 1
            estimated += int(rec.estimated)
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
            "estimated_rows": estimated,
            "scope": scopes,
            "activity": {k: v for k, v in _aggregate_bucket(ledger_rows).items() if k != "server_notices"},
            "probe_tokens": sum(_int(r.get("total_tokens")) for r in ledger_rows if r.get("probe")),
        }
    if "codex" in sources:
        out_sources["codex"]["homes"] = [str(h.codex_home) for h in homes]

    if "claude" in sources:
        dirs = discover_claude_dirs(claude_dirs)
        cindex = UsageIndex(
            sdir / CLAUDE_INDEX_FILENAME, kind="dot_bridge.usage-index.claude", parser_version=CLAUDE_PARSER_VERSION
        )
        crecs, cstats = read_claude(dirs, cindex)
        cindex.save()
        records += crecs
        warnings += cstats.warnings
        out_sources["claude"] = _stats_dict(cstats, profiles=[d.profile for d in dirs])
        if not dirs:
            warnings.append("no Claude Code transcript directories found")
    return Collected(filter_window(records, since, until), out_sources, warnings)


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
    quota_raw: dict[str, Any] | None = None
    attachments: dict[str, Any] = field(default_factory=dict)
    daily: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)


def _default_backend_factory(pctx: ProfileContext, args: argparse.Namespace) -> Any:
    from .auth import AuthManager
    from .backend import DotsBackendClient

    auth = AuthManager(pctx.codex_home, allow_direct_refresh=bool(getattr(args, "allow_direct_refresh", False)))
    return DotsBackendClient(auth, base_url=getattr(args, "base_url", None))


def _fetch_server(backend: Any, args: argparse.Namespace) -> ServerData:
    sd = ServerData()

    def call(label: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except BridgeError as exc:
            sd.errors.append(f"{label} unavailable: {type(exc).__name__}")
        except Exception as exc:  # noqa: BLE001 - network faults degrade the panel, never the local report
            sd.errors.append(f"{label} unavailable: {type(exc).__name__}")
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
    if not args.raw:
        sd.daily = quota_fields(sd.daily)
        for key, payload in sd.attachments.items():
            sd.attachments[key] = quota_fields(payload)
    return sd


def run_usage(
    args: argparse.Namespace,
    pctx: ProfileContext,
    *,
    out: TextIO | None = None,
    backend_factory: Callable[[ProfileContext, argparse.Namespace], Any] | None = None,
    now: dt.datetime | None = None,
    tz: dt.tzinfo | None = None,
    http_get: Callable[[str], bytes] | None = None,
) -> int:
    stream = out or sys.stdout
    tz = tz or _local_tz()
    now = now or dt.datetime.now(dt.UTC)
    by = args.by or "model"
    online = not args.offline
    if args.raw and not online:
        raise ValidationError("--raw shows server data; it cannot be combined with --offline.")

    forbidden: set[str] = {pctx.email} if pctx.email else set()
    server = ServerData()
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

    if args.raw:
        body: dict[str, Any] = redact_mapping(redact_server_payload(server.quota_raw or {}))
        if server.attachments:
            body = {
                "usage": body,
                **{k: redact_mapping(redact_server_payload(v)) for k, v in server.attachments.items()},
            }
        if server.errors:
            body["errors"] = server.errors
        text = json.dumps(body, ensure_ascii=False, indent=2)
        assert_no_identifiers(text, forbidden)
        stream.write(text + "\n")
        return 0 if server.quota_raw is not None else 1

    src_arg = args.source or "default"
    if src_arg == "all":
        sources = {"codex", "bridge", "claude"}
    elif src_arg == "default":
        sources = {"codex", "bridge"} | ({"claude"} if args.include_claude else set())
    else:
        sources = {src_arg} | ({"claude"} if args.include_claude else set())

    since_raw = args.since if args.since is not None else (None if by == "month" else DEFAULT_WINDOW)
    since = parse_bound(since_raw, tz=tz, end=False, now=now)
    until = parse_bound(args.until, tz=tz, end=True, now=now)
    if since and until and since >= until:
        raise ValidationError("--since must be earlier than --until.")

    book = load_pricebook(
        state_dir(pctx.codex_home), offline=not online, refresh=args.refresh_pricing, now=now, http_get=http_get
    )
    collected = collect(
        pctx,
        sources=sources,
        all_profiles=args.all_profiles,
        claude_dirs=args.claude_dir,
        config_path=getattr(args, "cg_config", None),
        since=since,
        until=until,
    )
    records = collected.records
    groups, total, unpriced = aggregate(records, by, book, tz=tz)
    warnings = [*collected.warnings, *book.warnings, *server.errors]
    quota = None
    if isinstance(server.quota_raw, dict):
        quota = summarize_quota(server.quota_raw, now=now.timestamp())
    offset = dt.datetime.now(tz).strftime("%z")
    tz_label = f"UTC{offset[:3]}:{offset[3:]}" if offset else "UTC"

    if args.as_json:
        doc: dict[str, Any] = {
            "schema_version": USAGE_SCHEMA_VERSION,
            "kind": "dot_bridge.usage",
            "generated_at": now.astimezone(dt.UTC).isoformat().replace("+00:00", "Z"),
            "group_by": by,
            "window": {
                "since": since.isoformat().replace("+00:00", "Z") if since else None,
                "until": until.isoformat().replace("+00:00", "Z") if until else None,
                "timezone": tz_label,
            },
            "sources": collected.sources,
            "conventions": CONVENTIONS,
            "rows": [],
            "totals": {k: v for k, v in total.to_dict().items() if k not in ("key", "label")},
            "pricing": {"tables": book.describe(), "unpriced_models": unpriced},
            "quota": quota,
            "warnings": warnings,
        }
        for g in groups:
            row = g.to_dict()
            frac, basis = share_of(g, total)
            row["share"] = round(frac, 6) if frac is not None else None
            row["share_basis"] = basis
            doc["rows"].append(row)
        if server.attachments:
            doc["server"] = {k: redact_mapping(redact_server_payload(v)) for k, v in server.attachments.items()}
        if args.server:
            doc["server_daily"] = redact_mapping(redact_server_payload(server.daily)) if server.daily else None
        text = json.dumps(doc, ensure_ascii=False, indent=2)
        assert_no_identifiers(text, forbidden)
        stream.write(text + "\n")
        return 0

    style = Style.for_stream(stream, no_color=args.no_color)
    parts: list[str] = [] if "bridge" in sources else [f"Home {pctx.codex_home}"]
    for scope in collected.sources.get("bridge", {}).get("scope", []):
        parts.append(_scope_header(scope["home"], scope))
    if quota is not None:
        parts.append(render_quota(quota, style, tz=tz, now=now))
    window_txt = (
        f"{since.astimezone(tz).strftime('%Y-%m-%d %H:%M') if since else 'all time'}"
        f" to {until.astimezone(tz).strftime('%Y-%m-%d %H:%M') if until else 'now'}"
    )
    titles = {"model": "Breakdown by Model", "day": "Daily usage", "month": "Monthly usage"}
    title = titles.get(by, f"Breakdown by {by.title()}")
    parts.insert(0, style.paint(f"{title} - {window_txt} ({tz_label})", "bold"))
    if not groups:
        parts.append("No usage recorded in this window.")
    elif by in ("day", "month"):
        parts.append(render_period(groups, total, by, style))
    else:
        limit = args.limit if by == "session" else None
        parts.append(render_breakdown(groups, total, by, style, limit=limit))
        if limit and len(groups) > limit:
            parts.append(f"({len(groups) - limit} more sessions not shown; raise --limit)")
    if "bridge" in collected.sources:
        parts.append(_activity(collected.sources["bridge"]["activity"]))
    if args.server:
        if server.daily:
            parts.append(render_server_daily(redact_server_payload(server.daily), style))
        else:
            parts.append("Server daily usage unavailable.")
    for name, payload in server.attachments.items():
        if payload is not None:
            parts.append(style.paint(f"Server: {name} (redacted)", "bold"))
            parts.append(json.dumps(redact_mapping(redact_server_payload(payload)), ensure_ascii=False, indent=2))

    foot: list[str] = []
    src_bits = []
    for name, info in collected.sources.items():
        if name == "bridge":
            src_bits.append(f"bridge ledger ({info['rows']} rows, {info['duplicates_dropped']} matched rollouts)")
        else:
            src_bits.append(f"{name} ({', '.join(info.get('profiles') or [])}; {info['files']} files)")
    foot.append("Sources: " + "; ".join(src_bits))
    foot.append(
        "Input = uncached input; Total = Input + Output + Cache Create + Cache Read. Cost = API-equivalent list price."
    )
    price_bits = [f"{d['detail']}" + (f" {d['as_of']}" if d["as_of"] else "") for d in book.describe() if d["models"]]
    foot.append("Pricing: " + "; ".join(price_bits) + (f". Unpriced: {', '.join(unpriced)}" if unpriced else ""))
    if any(g.partial for g in [*groups, total]):
        foot.append("+ cost covers priced models only; the row also has unpriced tokens.")
    if total.priced_tokens and total.unpriced_tokens and by not in ("day", "month"):
        foot.append("Share is of total cost; rows marked 'tok' are unpriced and show their share of tokens.")
    if total.estimated_tokens:
        foot.append("~ includes room estimates (characters / 4, rounded up per prompt and reply). Cache unknown.")
    if total.measured_input < total.input + total.cached_input + total.cache_write:
        foot.append("Cache reads cover measured input only. Unclassified input is priced as uncached.")
    for w in warnings:
        foot.append(f"warning: {w}")
    parts.append("\n".join(style.paint(f, "dim") for f in foot))

    text = "\n\n".join(parts)
    assert_no_identifiers(text, forbidden)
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
    header = f"Ledger {home} | {dates} | tail {limits} ({state}) | malformed {scope['malformed']}"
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
        parts.append(f"Room estimates {totals['estimated_tokens']:,} tokens (characters / 4, rounded up per message).")
    return "\n".join(parts)


def render_analytics(records: list[dict[str, Any]], group_by: str | None, style: Style) -> str:
    """Human table over the bridge ledger: per route (plane) by default, or per --group-by key."""
    failures = failure_summary(records)
    totals = _aggregate_bucket(records)
    records = [r for r in records if not r.get("probe") and (r.get("status") != "refused" or r.get("usage_known"))]
    key_name = group_by or "plane"
    buckets: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if key_name == "day":
            k = str(rec.get("ts") or "")[:10] or "unknown"
        elif key_name == "project":
            k = str(rec.get("project_id") or "(unassigned)")
        else:
            k = str(rec.get(key_name) or "unknown")
        buckets.setdefault(k, []).append(rec)

    def stats(recs: list[dict[str, Any]]) -> list[str]:
        bucket = _aggregate_bucket(recs)
        hit = bucket["cache_hit_rate_pct"]
        return [
            str(bucket["turns"]),
            str(bucket["http_exchanges"]),
            str(bucket["model_calls"]) if bucket["model_calls"] is not None else "-",
            str(bucket["completed"]),
            str(bucket["failed"]),
            humanize_count(bucket["total_tokens"]),
            format_pct(hit) if hit is not None else "-",
            str(bucket["estimated_turns"]),
        ]

    cols = [
        Column({"plane": "Route"}.get(key_name, key_name.title()), shrinkable=True),
        *(
            Column(title, "right")
            for title in ("Turns", "HTTP", "Calls", "OK", "Failed", "Tokens", "Cache hit", "Est.")
        ),
    ]
    rows = [[k, *stats(v)] for k, v in sorted(buckets.items(), key=lambda kv: -len(kv[1]))]
    parts = [style.paint(f"Bridge turns by {cols[0].header.lower()}", "bold")]
    if not rows:
        parts.append("No bridge turns recorded in this window.")
    else:
        parts.append(render_table(cols, rows, total=["Total", *stats(records)], style=style))
    if len(buckets) > 1:
        parts.append(
            "\n".join(
                f"{key}  " + ", ".join(f"{k} {v}" for k, v in sorted(_aggregate_bucket(rows)["statuses"].items()))
                for key, rows in sorted(buckets.items())
            )
        )
    parts.append(_activity(totals))
    codes: dict[str, int] = {}
    for rec in records:
        if rec.get("winner") is not False and rec.get("status") in ("failed", "error", "timeout", "cancelled"):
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
                f"{f['cause']}. {f['suggested_action']}"
                for f in failures["top_causes"]
            )
        )
    note = "Cache hit uses measured input only. Est. counts room estimates (characters / 4, rounded up per message)."
    parts.append(style.paint(note, "dim"))
    return "\n\n".join(parts)


def run_analytics_table(args: argparse.Namespace, codex_home: Path, *, out: TextIO | None = None) -> int:
    stream = out or sys.stdout
    ledger = AnalyticsLedger(codex_home)
    scope = {}
    records = ledger.read_records(
        since=args.since,
        project=args.project,
        scope=scope,
        client=getattr(args, "client", None),
        surface=getattr(args, "surface", None),
    )
    stream.write(_scope_header(ledger.codex_home, scope) + f" | since {args.since or 'all time'}\n")
    style = Style.for_stream(stream, no_color=bool(getattr(args, "no_color", False)))
    stream.write(render_analytics(records, args.group_by, style) + "\n")
    return 0
