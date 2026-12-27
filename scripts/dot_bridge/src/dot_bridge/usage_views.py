# SPDX-License-Identifier: 0BSD
"""Width-aware terminal views over the public usage JSON measures."""

from __future__ import annotations

import datetime as dt
import textwrap
import unicodedata

from .registry import process
from .usage_table import Column, Style, format_usd, humanize_count, render_table

UNKNOWN = "?"
BLOCKS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"


def _text(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def _width(value):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in value)


def _fit(value, width):
    if _width(value) <= width:
        return value
    end = 0
    used = 0
    while end < len(value) and used + _width(value[end]) < width:
        used += _width(value[end])
        end += 1
    return value[:end] + "~"


def _number(value, partial=False):
    return humanize_count(value) + ("+" if partial else "") if value is not None else UNKNOWN


def _count(value, partial=False):
    return (f"{value:,}" + ("+" if partial else "")) if value is not None else UNKNOWN


def _percent(value):
    return f"{100 * value:.1f}%" if value is not None else UNKNOWN


def _cost(row):
    if row["tokens"] is None:
        return UNKNOWN
    cost = row["cost_usd"]
    if cost is None:
        return "Unpriced" if row["tokens"] else UNKNOWN
    return format_usd(cost) + ("+" if row["partial_cost"] else "")


def _tokens(row):
    return ("~" if row["estimated_tokens"] else "") + _number(row["tokens"], row["partial_tokens"])


def _latency(ms):
    if ms is None:
        return UNKNOWN
    return f"{ms}ms" if ms < 1000 else f"{ms / 1000:.2f}s"


class Display:
    def __init__(self, stream, no_color):
        self.style = Style.for_stream(stream, no_color=no_color or "NO_COLOR" in process)
        self.width = self.style.width or 100
        self.blocks = False
        if self.style.width:
            try:
                (BLOCKS + "\u2591\u2592\u2593\u258f\u258e\u258d\u258c\u258b\u258a\u2589").encode(
                    getattr(stream, "encoding", None) or "ascii"
                )
                self.blocks = True
            except (UnicodeError, LookupError):
                pass
        self.lines = []

    def line(self, value="", tone=None):
        text = _text(value)
        if not self.blocks:
            text = text.encode("ascii", "replace").decode()
        self.lines.append(self.style.paint(_fit(text.rstrip(), self.width), tone))

    def paragraph(self, value, tone=None):
        for line in textwrap.wrap(_text(value), self.width):
            self.line(line, tone)

    def table(self, headers, rows, *, optional=(), label_min=12, highlight=False, sections=False, keep_unknown=False):
        """Budget for complete numeric fields. Only the leading label can shrink."""
        rows = [headers, *rows]
        widths = [max(_width(_text(s)) for s in column) for column in zip(*rows, strict=True)]
        keep = [0] + [i for i in range(1, len(headers)) if keep_unknown or any(r[i] != UNKNOWN for r in rows[1:])]
        if "Write" in headers:
            index = headers.index("Write")
            if index in keep and all(r[index] in (UNKNOWN, "0") for r in rows[1:]):
                keep.remove(index)
        label_min = max(label_min, min(widths[0], 25))
        gap = 3 if self.width >= 95 and len(headers) <= 7 and headers[0] != "Credit pool" else 2

        def available():
            return self.width - sum(widths[i] + gap for i in keep[1:])

        if available() < label_min or (headers[0] == "Credit pool" and self.width < 95):
            gap = 1
        for i in optional:
            if available() >= label_min:
                break
            if i in keep:
                keep.remove(i)
        widths[0] = max(1, min(available(), max(label_min, widths[0])))
        for j, row in enumerate(rows):
            label = _fit(_text(row[0]), widths[0])
            cells = [label + " " * (widths[0] - _width(label))]
            cells.extend(row[i].rjust(widths[i]) for i in keep[1:])
            tone = "bold" if not j or (highlight and j == len(rows) - 1) or (sections and not row[2]) else None
            self.line((" " * gap).join(cells).rstrip(), tone)

    def spark(self, values):
        chars = BLOCKS if self.blocks else ".:-=+*%#"
        peak = max((n or 0 for n in values), default=0)
        return "".join(
            " " if n is None else "_" if not n else chars[round((len(chars) - 1) * n / peak)] for n in values
        )

    def chart(self, a):
        days = a["token_days"]
        peak = a["token_peak"]
        title = "Tokens per day"
        if peak is None:
            self.line(title + "    No measured tokens in these 14 days.", "dim")
            return
        peak_date = dt.date.fromisoformat(peak["date"])
        maximum = peak["tokens"]
        title += f"    Peak {_number(maximum, peak['partial'])} on {peak_date:%a %b %d}"
        pools = [p for p in ("Dot", "Codex", "Unknown") if any(d["pools"].get(p) for d in days)]
        glyphs = dict(zip(("Dot", "Codex", "Unknown"), "\u2588\u2592\u2591" if self.blocks else "#=.", strict=True))
        tones = {"Dot": "bar", "Codex": "good", "Unknown": "warn"}
        legend = "  ".join(glyphs[p] + " " + ("unassigned" if p == "Unknown" else p) for p in pools)
        self.line(title + "    " + legend, "bold")
        height = 6
        pitch = min(6, (self.width - 10) // 14)
        cell_width = pitch - 1
        for level in range(height, 0, -1):
            label = _number(maximum * level / height) if level in (height, height // 2) else ""
            parts = [f"{label:>7} | "]
            for d in days:
                # Sample a stack at each row's midpoint. Preserve thin tops in eighths.
                value = d["tokens"] or 0
                n = round(8 * (height * value / (maximum or 1) - level + 1))
                if n <= 0:
                    parts.append(" " * pitch)
                    continue
                center = min(value, maximum * (level - 0.5) / height)
                for pool in pools:
                    center -= d["pools"].get(pool, 0)
                    if center <= 0:
                        break
                char = glyphs[pool]
                if n < 8:
                    char = BLOCKS[n - 1] if self.blocks else ("_" if n < 4 else ":")
                # Keep the glyph identical when colour is disabled.
                parts.append(self.style.paint(char * cell_width, tones[pool]) + " ")
            self.lines.append("".join(parts).rstrip())
        outside = sum(not d["in_window"] for d in days) * pitch
        axis = "-" * (pitch * 14 - 1)
        if outside >= 17:
            axis = " outside window ".center(outside, "-") + axis[outside:]
        self.line("      0 |-" + axis)
        dates = []
        for d in days:
            day = dt.date.fromisoformat(d["date"])
            mark = "+" if d["partial"] else ""
            if not d["in_window"]:
                mark = "-" if outside < 17 else ""
            elif d["tokens"] is None:
                mark = "?"
            dates.append((f"{day.day:02}" + mark).center(cell_width))
        self.line(" " * 10 + " ".join(dates))

    def share_bar(self, share, size):
        if share is None:
            return UNKNOWN.center(size)
        if _percent(share) == "0.0%":
            return " " * size
        units = max(1, round(share * size * 8))
        if self.blocks:
            full, remainder = divmod(units, 8)
            return ("\u2588" * full + " \u258f\u258e\u258d\u258c\u258b\u258a\u2589"[remainder].strip()).ljust(size)
        return ("#" * round(units / 8) or ".").ljust(size)

    def overview(self, data):
        s = data["summary"]
        cost = s["cost_usd"]
        price = _cost(s)
        if cost is not None:
            price = ("<$1" if 0 < cost < 1 else f"${cost:,.0f}") + ("+" if s["partial_cost"] else "")
        success = _percent(s["success_rate"])
        if s["partial_outcomes"] and s["known_outcomes"]:
            success += f" of {s['known_outcomes']:,}"
        fields = [
            ("API value", price),
            ("Tokens", _tokens(s)),
            ("Turns", _count(s["turns"], s["partial_turns"])),
            ("Sessions", _count(s["sessions"], s["partial_sessions"])),
            ("Active days", _number(s["active_days"])),
            ("Cache/input*", _percent(s["cache_hit"])),
            ("Succeeded", success),
        ]
        widths = [max(map(len, pair)) for pair in fields]
        space = " " * max(1, min(5, (self.width - sum(widths)) // 6))
        for i in (1, 0):
            self.line(
                space.join(pair[i].ljust(width) for pair, width in zip(fields, widths, strict=True)),
                "bold" if i else "dim",
            )
        if not data["models"]:
            self.line("No usage recorded in this window.")
            return
        self.chart(data["activity"])
        self.line()
        size = 20 if self.width >= 98 else 10
        top = data["models"][:3]
        rows = []
        for r in top:
            rows.append(
                [
                    r["label"],
                    self.share_bar(r["token_share"], size),
                    _tokens(r),
                    _cost(r),
                    _count(r["turns"], r["partial_turns"]),
                    _number(r["input"]),
                    _number(r["cache_read"]),
                    _number(r["cache_write"]),
                    _number(r["output"]),
                ]
            )
        self.table(
            [
                "Breakdown by Model",
                "Token share" if size >= 11 else "Share",
                "Tokens",
                "Cost",
                "Turns",
                "Input",
                "Cached",
                "Write",
                "Output",
            ],
            rows,
            optional=(7, 5, 8, 6, 4),
            label_min=18,
        )
        more = data["model_count"] - len(top)
        if more:
            self.line(f"{more} more model{'s' if more != 1 else ''}   --by model", "dim")
        self.line()
        pools = []
        for r in data["pools"]:
            label = r["label"]
            if label == "Unknown":
                label = "Not recorded"
            pools.append(
                [
                    label,
                    self.share_bar(r["token_share"], size),
                    _tokens(r),
                    _cost(r),
                    _count(r["turns"], r["partial_turns"]),
                    _percent(r["token_share"]),
                ]
            )
        self.table(["Credit pool", "", "Tokens", "Cost", "Turns", "Share"], pools, label_min=18)
        if data["gateway_tokens"]:
            self.gateway(data)
        unknown = next((r for r in data["pools"] if r["label"] == "Unknown"), None)
        if unknown:
            if unknown["tokens"] is None:
                self.paragraph(f"No token counts for unassigned records ({unknown['records']:,}).", "dim")
            elif not data["gateway_tokens"]:
                self.line("Older or incomplete rows lack a verified billing route.", "dim")

    def token_table(self, title, rows):
        headers = [title, "Input", "Cached", "Write", "Output", "Reasoning", "Calls", "Tokens", "USD"]
        cells = []
        for row in rows:
            calls = ("~" if row["estimated_calls"] else "") + _count(row["calls"])
            cost = (
                format_usd(row["cost_usd"]) + ("+" if row["partial_cost"] else "")
                if row["cost_usd"] is not None
                else "Unpriced"
            )
            cells.append(
                [
                    row["label"],
                    _number(row["input"]),
                    _number(row["cached_input"]),
                    _number(row["cache_write"]),
                    _number(row["output"]),
                    _number(row["reasoning"]),
                    calls,
                    ("~" if row["estimated_tokens"] else "") + _number(row["total"]),
                    cost,
                ]
            )
        if not cells:
            return
        widths = [max(_width(value) for value in column) for column in zip(headers, *cells, strict=True)]
        if sum(widths) + len(headers) - 1 <= self.width:
            self.table(headers, cells, label_min=widths[0], keep_unknown=True)
        else:
            for label, *values in cells:
                self.line(label, "bold")
                self.paragraph("  ".join(f"{k} {v}" for k, v in zip(headers[1:], values, strict=True)))

    def window_detail(self, data):
        rows = data["usage_rows"]
        if not rows:
            self.line("No usage recorded in this window.")
            return
        title = "/".join(level.title() for level in data["levels"] if level != "window") or "Usage"
        previous = None
        batch = []
        for row in rows:
            window = row.get("window")
            if window != previous:
                self.token_table(title, batch)
                batch = []
                self.paragraph(f"UTC {window['start']} to {window['end']}  [{window['alignment']}]", "bold")
                self.paragraph(f"Local {window['start_local']} to {window['end_local']}")
                previous = window
            batch.append(row)
        self.token_table(title, batch)
        self.token_table("Overall", [data["usage_total"]])
        self.paragraph(
            "Input excludes cache. Output includes reasoning. ~ estimated calls or tokens. USD at list prices."
        )

    def detail(self, data, by, limit, *, plain=False):
        if "usage_rows" in data:
            self.window_detail(data)
            return
        items = data["details"]
        shown = items[:limit] if limit else items
        if not items:
            self.line("No usage recorded in this window.")
            return
        rows = []
        show_base = any(r["partial_outcomes"] and r["known_outcomes"] for r in [*shown, data["summary"]])
        for r in [*shown, data["summary"]]:
            label = r["label"]
            if label == "unknown" and by in ("client", "account", "effort", "status", "surface"):
                label = "Not recorded"
            if label == "unknown" and not r["tokens"] and not r["turns"]:
                label = f"No {by} ({r['records']:,})"
            if by == "pool" and label.startswith("Unknown"):
                label = label.replace("Unknown", "Not recorded", 1)
            if plain:
                rows.append(
                    [
                        _text(label),
                        _count(r["turns"], r["partial_turns"]),
                        _count(r["http_exchanges"]),
                        _count(r["model_calls"], r["partial_model_calls"]),
                        _count(r["completed"]),
                        _count(r["failures"]),
                        _count(r["refused"]),
                        _tokens(r),
                        _percent(r["cache_hit"]),
                        _count(r["estimated_turns"]),
                    ]
                )
                continue
            rows.append(
                [
                    label,
                    _tokens(r),
                    _percent(r["token_share"]),
                    _cost(r),
                    _count(r["turns"], r["partial_turns"]),
                    (
                        f"{r['failures']}/{r['known_outcomes']}"
                        if show_base and r["known_outcomes"]
                        else _count(r["failures"])
                    ),
                    _percent(r["failure_rate"]),
                    _number(r["tokens_per_turn"], r["partial_average"]),
                    _percent(r["cache_hit"]),
                    _latency(r["first_p50_ms"]),
                    _latency(r["first_p95_ms"]),
                    _number(r["input"]),
                    _number(r["cache_read"]),
                    _number(r["cache_write"]),
                    _number(r["output"]),
                    _count(r["records"]) if by == "status" else UNKNOWN,
                    _count(r["refused"]) if by in ("route", "status") or data["summary"]["refused"] else UNKNOWN,
                ]
            )
        if plain:
            headers = [
                "Turns",
                "HTTP exchanges",
                "Model calls",
                "Completed",
                "Failed",
                "Refused",
                "Tokens",
                "Cache/input*",
                "Usage estimates",
            ]
            columns = [Column(by.title(), shrinkable=True), *(Column(h, "right") for h in headers)]
            self.lines.append(render_table(columns, rows[:-1], total=rows[-1], style=self.style))
        else:
            self.table(
                [
                    by.title(),
                    "Tokens",
                    "Share",
                    "Cost",
                    "Turns",
                    "Fail/known" if show_base else "Fail",
                    "Fail %",
                    "Tok/turn",
                    "Cache/input*",
                    "p50",
                    "p95",
                    "Input",
                    "Read",
                    "Write",
                    "Output",
                    "Rows",
                    "Refused",
                ],
                rows,
                optional=(13, 14, 12, 11, 9, 2, 8, 10, 7, 3),
                label_min=18 if by in ("hour", "session", "model", "pool") else 12,
                highlight=True,
            )
        if by in ("route", "pool") and data["gateway_tokens"]:
            self.gateway(data)
        if by == "day":
            self.line("Daily models by tokens (top three)", "bold")
            for row in shown:
                parts = [f"{m['model']} {_number(m['total'], row['partial_tokens'])}" for m in row["models"][:3]]
                if parts:
                    self.paragraph(row["label"] + "   " + "   ".join(parts))
        if len(shown) < len(items):
            self.line(f"{len(items) - len(shown)} more sessions. Increase --limit to see them.")

    def activity(self, a):
        peak = a["peak_day"]
        if not peak:
            self.line("No dated activity recorded in this window.")
            return
        hour = a["busiest_hour"]
        self.paragraph(
            f"Peak day {peak[5:]} ({a['days'][peak]:,})   Longest streak {a['longest_streak']} "
            f"{'day' if a['longest_streak'] == 1 else 'days'}   Busiest hour {hour:02}:00 ({a['hours'][hour]:,})",
            "bold",
        )
        start, end = map(dt.date.fromisoformat, (a["start"], a["end"]))
        first = start - dt.timedelta(days=start.weekday())
        weeks = (end - first).days // 7 + 1
        shown = min(weeks, (self.width - 6) // 2)
        first += dt.timedelta(weeks=weeks - shown)
        levels = "\u2591\u2592\u2593\u2588" if self.blocks else "oO%#"
        self.line()
        missing = "?" if a.get("incomplete") else "."
        legend = "? unknown" if a.get("incomplete") else ". none"
        self.line(f"Events by week   {max(start, first)} to {end}   {legend}   {' '.join(levels)} low to high")
        labels = ""
        for w in range(shown):
            day = first + dt.timedelta(weeks=w)
            if w == 0 or (day.day <= 7 and 2 * w >= len(labels) + 1):
                labels = labels.ljust(2 * w) + day.strftime("%b")
        self.line("     " + labels, "dim")
        for d, name in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            cells = []
            for w in range(shown):
                day = first + dt.timedelta(weeks=w, days=d)
                n = a["days"].get(day.isoformat(), 0)
                cells.append(
                    " " if not start <= day <= end else missing if not n else levels[round(3 * n / a["days"][peak])]
                )
            self.line(name + "  " + " ".join(cells), "bar")
        self.line()
        self.line("Local hour   /   Events", "bold")
        for h in range(12):
            fields = []
            for i in (h, h + 12):
                n = a["hours"][i]
                bar = ("\u2588" if self.blocks else "#") * max(
                    int(n > 0), round((self.width // 2 - 17) * n / a["hours"][hour])
                )
                fields.append(f"{i:02}:00 {n:>7,}  {bar}")
            self.line(fields[0].ljust(self.width // 2) + fields[1])

    def health(self, h):
        self.paragraph("Health includes recorded refusals. They do not count as completed or failed turns.")
        if not h["ledger_attempts"]:
            self.paragraph(
                "No bridge attempts in this window. Run dot_bridge usage --source bridge --view health --since 90d."
            )
            return
        counts = []
        for label, key in (
            ("Throttled", "throttled"),
            ("Refused", "refused"),
            ("Failovers", "failovers"),
            ("Hedges", "hedges"),
            ("Losing attempts", "losers"),
        ):
            counts.append(f"{label} {_count(h[key], h['partial'][key])}")
        self.paragraph("   ".join(counts), "bold")
        self.line()
        if h["errors"]:
            rows = []
            for category, n in h["groups"].items():
                rows.append([category, str(n), "", "", ""])
                for r in h["errors"]:
                    if r["category"] == category:
                        rows.append(
                            [
                                "  " + r["code"],
                                str(r["count"]),
                                _percent(r["share"]),
                                self.spark(r["recent"]),
                                r["last_seen"][:16].replace("T", " ") if r["last_seen"] else UNKNOWN,
                            ]
                        )
            self.table(["Error code", "Count", "Share", "14 days", "Last seen (local)"], rows, sections=True)
            for error in h["errors"]:
                if error["suggested_action"]:
                    self.paragraph(f"{error['code']}   {error['suggested_action']}")
        else:
            self.line(
                "No errors in the available records."
                if h.get("incomplete")
                else "No errors recorded on selected attempts."
            )
        self.line()
        self.line("Slowest models by p95 first output", "bold")
        if h["slowest"]:
            self.table(
                ["Model", "Samples", "p50", "p95"],
                [
                    [r["label"], str(r["first_samples"]), _latency(r["first_p50_ms"]), _latency(r["first_p95_ms"])]
                    for r in h["slowest"]
                ],
            )
        else:
            self.line("First output unknown. No timing samples.")

    def gateway(self, data):
        for reason, tokens in data["gateway_reasons"].items():
            self.paragraph(f"Gateway   {_number(tokens)} tokens unassigned ({reason}).")

    def bridge(self, data):
        if data.get("member_totals"):
            self.line("Member totals", "bold")
            self.token_table(
                "Member", [dict(row, label=f"{row['account']} / {row['label']}") for row in data["member_totals"]]
            )
        if data["cross_home_tokens"]:
            self.paragraph(f"Matched {_number(data['cross_home_tokens'])} gateway tokens using other profile ledgers.")
        ledger = data["ledger"]
        if not ledger:
            return
        calls = (
            _count(ledger["model_calls"], bool(ledger["unknown_model_call_rows"]))
            if ledger["model_calls"] is not None
            else "unknown"
        )
        unit = "call" if calls == "1" else "calls"
        self.paragraph(
            f"Bridge   {ledger['http_exchanges']:,} recorded HTTP exchanges   {calls} model {unit}   "
            f"{ledger['refused']:,} refused   {ledger['estimated_turns']:,} usage estimates"
        )
        for scope in data["coverage"]:
            if scope["first"]:
                self.paragraph(f"{scope['home']} ledger   {scope['first']} to {scope['last']}")
            if scope.get("read_error"):
                self.paragraph("Could not read every ledger file. Retry the report.")
            if scope["malformed"] or scope.get("invalid_dates"):
                self.paragraph(
                    f"Ledger gaps   {scope['malformed']} malformed, {scope['invalid_dates']} undated. Check --notes."
                )
        if data["overlap"]:
            self.paragraph(
                f"Possible overlap   {data['overlap']:,} unmatched legacy rows or ambiguous keys. "
                "Totals may include duplicate work."
            )
        if data["inferred_tokens"]:
            self.paragraph(
                f"Inferred {_number(data['inferred_tokens'])} gateway tokens "
                "from unique model, counter and time matches."
            )
        for report in data["dot_limits"]:
            items = []
            for plane, value in report["planes"].items():
                state = {"refused": "limited", "served": "served", "unknown": "unknown"}.get(
                    value["state"], value["state"]
                )
                item = f"{plane} {state}"
                if state == "limited" and value["first_hit_at"]:
                    item += f" since {value['first_hit_at']}"
                unit = "refusal" if value["refusals"] == 1 else "refusals"
                item += f" ({value['refusals']:,} limit {unit})"
                if value["count"]:
                    item += f"   {value['count']:,} consecutive"
                if value["reset_at"]:
                    item += f" reset {value['reset_at']}"
                    item += f" ({value['reset_source'] or 'source unknown'}, "
                    item += f"{value['reset_precision'] or 'precision unknown'})"
                    if value["reset_basis"]:
                        item += " " + value["reset_basis"]
                elif value["estimated_reset_at"]:
                    item += f" estimated reset {value['estimated_reset_at']} (recovery history, low confidence)"
                elif state == "limited":
                    item += " reset unknown"
                items.append(item)
            self.paragraph(f"Dot {report['account']}   " + "   /   ".join(items), "bold")

    def footer(self, data, notes):
        # Inspect the displayed cells. A positive UTC offset isn't a coverage mark.
        visible = "\n".join(self.lines[1:])
        marks = []
        gaps = data["missing_usage_rows"] if "Tokens" in visible else 0
        if "+" in visible:
            marks.append(f"+ partial ({gaps:,} usage gaps)" if gaps else "+ partial")
        if "~" in visible and data["summary"]["estimated_tokens"]:
            marks.append("~ estimate")
        if "?" in visible:
            marks.append("? unknown")
        suffix = f"{data['note_count']} data notes " + ("below" if notes else "(--notes)")
        bits = [*marks, suffix]
        if len("  ".join(bits)) > min(self.width, 99) and marks and marks[0].startswith("+"):
            bits[0] = "+ partial"
        if len("  ".join(bits)) > min(self.width, 99):
            bits[-1] = f"{data['note_count']} notes " + ("below" if notes else "(--notes)")
        self.line("  ".join(bits), "dim")

    def render(self, data, title, by, view, limit, notes):
        if view == "overview":
            caption = "Dot and Codex together, at API list prices"
            if len(title) + len(caption) + 2 > self.width:
                caption = "Dot and Codex at API list prices"
            title += " " * max(2, min(12, self.width - len(title) - len(caption))) + caption
        if data.get("status") == "partial":
            gaps = ", ".join(data["source_gaps"])
            scope = data["scope"]
            label = f"Partial {scope} report"
            if gaps:
                label += f"  /  Missing or incomplete {gaps}"
            self.paragraph(label, "warn")
        self.line(title, "bold")
        if view != "overview":
            summary = data["summary"]
            self.paragraph(
                f"Tokens {_tokens(summary)}   Turns {_count(summary['turns'], summary['partial_turns'])}"
                f"   Refused {summary['refused']:,}   API value {_cost(summary)}"
            )
        if by:
            self.detail(data, by, limit)
        elif view == "activity":
            self.activity(data["activity"])
        elif view == "health":
            self.health(data["health"])
        else:
            self.overview(data)
            for line in data["context"]:
                self.line(line, "dim")
            self.line("More   --view activity   --view health   --by day   --by session   --by client", "bar")
        self.bridge(data)
        if any("Cache/input*" in line for line in self.lines):
            self.line("* Cache share uses measured input only.")
        self.footer(data, notes)
        if notes:
            self.line()
            for note in [*data["qualifiers"], *data["notes"]]:
                for part in note.splitlines():
                    self.paragraph(part)
        return "\n".join(self.lines)
