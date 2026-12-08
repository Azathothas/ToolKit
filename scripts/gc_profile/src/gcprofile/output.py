"""Human text or one JSON object: stdout carries the answer, stderr the chatter."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable


class Output:
    def __init__(self, *, json_mode: bool = False, quiet: bool = False):
        self.json = json_mode
        self.quiet = quiet
        self.color = (not json_mode and sys.stderr.isatty() and "NO_COLOR" not in os.environ)

    def info(self, message: str) -> None:
        """Progress for humans; never on stdout, never in JSON."""
        if not self.quiet:
            print(message, file=sys.stderr, flush=True)

    def warn(self, message: str) -> None:
        prefix = "\x1b[33mwarn\x1b[0m" if self.color else "warn"
        print(f"{prefix}: {message}", file=sys.stderr, flush=True)

    def result(self, data: dict, human: Callable[[dict], None] | None = None) -> None:
        if self.json:
            payload = {"ok": True, **data}
            sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n")
            sys.stdout.flush()
        elif human is not None:
            human(data)
        sys.stdout.flush()

    def error(self, error: dict, exit_code: int) -> None:
        from .errors import redact

        error = redact(error)
        if self.json:
            sys.stdout.write(json.dumps({"ok": False, "exitCode": exit_code, "error": error},
                                        indent=2, ensure_ascii=False, default=str) + "\n")
            sys.stdout.flush()
            return
        label = "\x1b[31mgc_profile\x1b[0m" if self.color else "gc_profile"
        print(f"{label}: {error['message']}", file=sys.stderr)
        if error.get("hint"):
            print(f"  hint: {error['hint']}", file=sys.stderr)
        details = error.get("details") or {}
        if details.get("body"):
            print(f"  server said: {details['body']}", file=sys.stderr)


def table(rows: list[list[Any]], headers: list[str]) -> str:
    """Plain fixed-width table; no dependency on terminal width."""
    cells = [[("" if v is None else str(v)) for v in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in cells:
        for i, value in enumerate(row):
            widths[i] = max(widths[i], len(value))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    for row in cells:
        lines.append("  ".join(v.ljust(widths[i]) for i, v in enumerate(row)).rstrip())
    return "\n".join(lines)


def kv(pairs: list[tuple[str, Any]]) -> str:
    width = max((len(k) for k, _ in pairs), default=0)
    return "\n".join(f"{k.ljust(width)} : {'' if v is None else v}" for k, v in pairs)
