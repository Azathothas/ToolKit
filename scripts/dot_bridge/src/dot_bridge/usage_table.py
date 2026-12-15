# SPDX-License-Identifier: 0BSD
"""One terminal table renderer for every human-readable report in dot_bridge.

ASCII borders and bars, right-aligned
numbers, multi-line cells, terminal-width shrinking and optional ANSI styling. Widths are
always computed on plain text; styling is applied after padding so colour never skews them.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, TextIO

from .registry import process as bridge_env

_ANSI = {"bold": "1", "dim": "2", "bar": "36", "warn": "33", "bad": "31", "good": "32"}
MIN_SHRINK_WIDTH = 8


def wants_color(stream: TextIO | None, *, no_color: bool = False) -> bool:
    if no_color or bridge_env.get("NO_COLOR"):
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())


def terminal_width(stream: TextIO | None) -> int | None:
    """Width to fit, or None (unbounded) when the stream is not a terminal."""
    isatty = getattr(stream, "isatty", None)
    if not (callable(isatty) and isatty()):
        return None
    return max(40, shutil.get_terminal_size((120, 40)).columns)


@dataclass(frozen=True)
class Style:
    """Rendering options shared by every table in one report."""

    color: bool = False
    width: int | None = None

    @classmethod
    def for_stream(cls, stream: TextIO | None, *, no_color: bool = False) -> Style:
        return cls(
            color=wants_color(stream, no_color=no_color),
            width=terminal_width(stream),
        )

    def paint(self, text: str, style: str | None) -> str:
        if not self.color or not style or not text.strip():
            return text
        codes = ";".join(_ANSI[s] for s in style.split("+") if s in _ANSI)
        return f"\x1b[{codes}m{text}\x1b[0m" if codes else text


@dataclass
class Column:
    header: str
    align: str = "left"  # "left" | "right"
    shrinkable: bool = False


@dataclass
class Cell:
    """One cell: one or more lines, each optionally styled."""

    lines: list[str] = field(default_factory=list)
    styles: list[str | None] = field(default_factory=list)

    @classmethod
    def of(cls, value: Any, style: str | None = None) -> Cell:
        if isinstance(value, Cell):
            return value
        if isinstance(value, (list, tuple)):
            lines = [str(v) for v in value] or [""]
        else:
            lines = str("" if value is None else value).split("\n")
        return cls(lines=lines, styles=[style] * len(lines))

    def with_line(self, text: str, style: str | None = None) -> Cell:
        return Cell(lines=[*self.lines, text], styles=[*self.styles, style])


def bar(fraction: float, width: int) -> str:
    """Show a positive share with at least one filled column."""
    if width <= 0:
        return ""
    frac = 0.0 if fraction != fraction else max(0.0, min(1.0, float(fraction)))
    full = max(1, round(frac * width)) if frac else 0
    return "#" * full + "." * (width - full)


def _truncate(text: str, width: int) -> str:
    if len(text) <= width or width <= 1:
        return text[:width]
    return text[: width - 1] + "~"


def render_table(
    columns: Sequence[Column],
    rows: Sequence[Sequence[Any]],
    *,
    total: Sequence[Any] | None = None,
    style: Style | None = None,
    separate_rows: bool | None = None,
) -> str:
    """Render rows (and an optional emphasised Total row) as one box-drawn table."""
    st = style or Style()
    ncol = len(columns)
    body = [[Cell.of(c) for c in r] for r in rows]
    for r in body:
        if len(r) != ncol:
            raise ValueError(f"row has {len(r)} cells, table has {ncol} columns")
    tot = [Cell.of(c, "bold") for c in total] if total is not None else None
    if tot is not None and len(tot) != ncol:
        raise ValueError(f"total row has {len(tot)} cells, table has {ncol} columns")
    if separate_rows is None:
        separate_rows = any(len(c.lines) > 1 for r in body for c in r)

    every = [*body, *([tot] if tot else [])]
    widths = [len(col.header) for col in columns]
    for r in every:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], *(len(line) for line in c.lines))

    if st.width is not None:
        overflow = sum(widths) + 3 * ncol + 1 - st.width
        while overflow > 0:
            candidates = [
                i
                for i, col in enumerate(columns)
                if col.shrinkable and widths[i] > max(MIN_SHRINK_WIDTH, len(col.header))
            ]
            if not candidates:
                break
            widest = max(candidates, key=lambda i: widths[i])
            floor = max(MIN_SHRINK_WIDTH, len(columns[widest].header))
            step = min(overflow, widths[widest] - floor)
            widths[widest] -= step
            overflow -= step

    rule = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def emit_row(cells: list[Cell], *, header: bool = False) -> list[str]:
        height = max(len(c.lines) for c in cells)
        out: list[str] = []
        for li in range(height):
            parts: list[str] = []
            for i, c in enumerate(cells):
                text = c.lines[li] if li < len(c.lines) else ""
                cstyle = c.styles[li] if li < len(c.styles) else None
                text = _truncate(text, widths[i])
                padded = text.rjust(widths[i]) if columns[i].align == "right" else text.ljust(widths[i])
                parts.append(" " + st.paint(padded, "bold" if header else cstyle) + " ")
            out.append("|" + "|".join(parts) + "|")
        return out

    lines = [rule]
    lines += emit_row([Cell.of(col.header) for col in columns], header=True)
    lines.append(rule)
    for idx, r in enumerate(body):
        if idx and separate_rows:
            lines.append(rule)
        lines += emit_row(r)
    if tot is not None:
        lines.append(rule)
        lines += emit_row(tot)
    lines.append(rule)
    return "\n".join(lines)


def humanize_count(value: int | float | None) -> str:
    """Compact token count: 94.7K, 85.2M, 69.2B; plain digits under 1,000."""
    if value is None:
        return "-"
    n = float(value)
    sign = "-" if n < 0 else ""
    n = abs(n)
    if n < 1000:
        return f"{sign}{int(round(n))}"
    units = ("K", "M", "B", "T")
    idx = 0
    n /= 1000.0
    while True:
        if round(n, 1) < 1000 or idx == len(units) - 1:
            return f"{sign}{n:.1f}{units[idx]}"
        n /= 1000.0
        idx += 1


def format_int(value: int | None) -> str:
    return "-" if value is None else f"{int(value):,}"


def format_usd(value: float | None) -> str:
    """`$22,942.86`; sub-cent positive costs show as `<$0.01`; None means unpriced."""
    if value is None:
        return "Unpriced"
    if 0 < value < 0.005:
        return "<$0.01"
    return f"${value:,.2f}"


def format_pct(value: float | None, digits: int = 1) -> str:
    return "-" if value is None else f"{value:.{digits}f}%"
