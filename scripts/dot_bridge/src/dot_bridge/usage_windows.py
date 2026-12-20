# SPDX-License-Identifier: 0BSD
"""Per-member time grids for usage reports. All arithmetic uses UTC."""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field

from .analytics import _parse_window_entry
from .errors import ValidationError
from .quota_cache import load_preflight


def duration(raw):
    match = re.fullmatch(r"([0-9]+)([smhd])", raw.lower())
    if match:
        try:
            seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
            if seconds:
                return dt.timedelta(seconds=seconds)
        except (OverflowError, ValueError):
            pass
    raise ValidationError("Use a positive --window duration such as 30m, 5h, 12h or 24h.")


def instant(value):
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value)
            return parsed.astimezone(dt.UTC) if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)
        except (ValueError, OverflowError):
            pass
    return None


def utc(value):
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def member(rec):
    return getattr(rec, "serving_profile", "") or rec.profile


def codex_anchor(raw, home):
    """Use the short WHAM meter only. A weekly reset or a retry timer is not interchangeable."""
    limits = raw.get("rate_limit") if isinstance(raw, dict) else None
    if isinstance(limits, dict):
        for position in ("primary", "secondary"):
            win = limits.get(position + "_window")
            if not isinstance(win, dict) or not win.get("reset_at"):
                continue
            try:
                parsed = _parse_window_entry(win, position=position)
            except OverflowError:
                continue
            if (
                parsed
                and parsed[0] == "five_hour"
                and parsed[1]["window_seconds"] in (None, 18000)
                and (reset := instant(parsed[1]["reset_at"]))
            ):
                return reset, "wham"
    cached = (load_preflight(home) or {}).get("preflight", {})
    window = cached.get("five_hour_window")
    if (
        cached.get("source") == "wham_usage"
        and isinstance(window, dict)
        and window.get("window_seconds") in (None, 18000)
        and (reset := instant(window.get("reset_at")))
    ):
        return reset, "wham-cache"
    return None


def dot_anchor(worker):
    bounds = worker.get("last_recovery_bounds")
    if isinstance(bounds, list) and len(bounds) == 2:
        left, right = map(instant, bounds)
        if left and right and left < right:
            return left + (right - left) / 2, "dot-recovery"
    return None


@dataclass
class Grouping:
    levels: list[str]
    size: dt.timedelta
    quota: bool
    end: dt.datetime
    tz: dt.tzinfo | None
    anchors: dict = field(default_factory=dict)
    profile_labels: dict = field(default_factory=dict)
    fields: dict = field(default_factory=dict)
    member_labels: dict = field(default_factory=dict)
    intervals: dict = field(default_factory=dict)

    @classmethod
    def options(cls, args, by, end, tz):
        levels = [by, *(getattr(args, "then_by", None) or [])]
        window = getattr(args, "window", None)
        align = getattr(args, "align", None)
        if "window" not in levels and (window is not None or align):
            raise ValidationError("Use --window or --align with --by window or --then-by window.")
        if len(levels) != len(set(levels)):
            raise ValidationError("Choose distinct grouping levels.")
        if len(levels) > 1 and by not in ("window", "payer", "profile", "account", "model"):
            raise ValidationError("Choose a --by value from the choices listed for --then-by.")
        if align == "quota":
            if "payer" not in levels:
                levels.append("payer")
            if not {"account", "profile"}.intersection(levels):
                levels.append("profile")
        return cls(levels, duration("12h" if window is None else window), align == "quota", end.astimezone(dt.UTC), tz)

    def set_member_labels(self, members, records):
        """Distinguish recorded identities when a profile has changed login."""
        observed = {name: set() for name in members}
        for rec in records:
            values = observed.setdefault(member(rec), set())
            if recorded_id := getattr(rec, "account", None):
                values.add(recorded_id)
        for i, (name, values) in enumerate(observed.items(), 1):
            self.profile_labels[name] = f"Account {i}"
            if len(values) > 1:
                for j, recorded_id in enumerate(sorted(values), 1):
                    self.member_labels[name, recorded_id] = f"Account {i}.{j}"

    def interval(self, rec):
        size = self.size
        anchor, alignment = self.end, "fixed"
        if self.quota:
            if rec.payer == "codex":
                size = dt.timedelta(hours=5)
            anchor, alignment = self.anchors.get((member(rec), rec.payer)) or (self.end, "fixed-fallback")
        stamp = instant(rec.ts)
        try:
            start = anchor + ((stamp - anchor) // size) * size
            stop = start + size
        except OverflowError as exc:
            raise ValidationError("Choose a shorter --window within the calendar range.") from exc
        key = start, size, anchor, alignment
        if key in self.intervals:
            return self.intervals[key]
        self.intervals[key] = dict(
            start=utc(start),
            end=utc(stop),
            start_local=start.astimezone(self.tz).isoformat(),
            end_local=stop.astimezone(self.tz).isoformat(),
            alignment=alignment,
            anchor=utc(anchor),
            seconds=int(size.total_seconds()),
        )
        return self.intervals[key]

    def key(self, rec):
        fields = {}
        for level in self.levels:
            if level == "window":
                fields[level] = self.interval(rec)
            elif level == "account":
                name = member(rec)
                fields[level] = self.member_labels.get((name, getattr(rec, "account", None)), self.profile_labels[name])
            elif level == "profile":
                fields[level] = member(rec)
            else:
                fields[level] = getattr(rec, level)
        values = [v["start"] if k == "window" else v for k, v in fields.items()]
        key = values[0] if len(values) == 1 else json.dumps(values, separators=(",", ":"))
        self.fields[key] = fields
        label = " / ".join(v.title() if k == "payer" else v for k, v in fields.items() if k != "window")
        return key, label or "All"
