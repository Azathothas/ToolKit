"""Human text or one JSON object: stdout carries the answer, stderr the chatter.

A handler hands its answer to `Output.result()` and `cli.main` emits it once
the handler returns. The answer's `ok` and the process exit code come from the
same place (`error` / `remote_exit_code`), so no command can print `"ok": true`
and exit non-zero, or `"ok": false` without an `error.reason`.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable

from .errors import EXIT_FAILED

# Keys the envelope owns; a handler's data never sets them.
_ENVELOPE = ("ok", "exitCode", "error", "redacted")


# What a launcher's failed `uv sync` leaves for gc_profile (GC_PROFILE_ENV_SYNC_FAILED=1, see cli.main): its
# own warning already went to stderr; a --json answer carries it in `warnings` as well.
ENV_SYNC_FAILED = ("env_sync_failed: could not install the packages uv.lock asks for (files in use?); running the "
                   "installed ones")


class Output:
    def __init__(self, *, json_mode: bool = False, quiet: bool = False, notices: list[str] | None = None):
        self.json = json_mode
        self.quiet = quiet
        self.color = (not json_mode and sys.stderr.isatty() and "NO_COLOR" not in os.environ)
        self.pending: tuple | None = None
        # Warnings about this run itself, not the command (ENV_SYNC_FAILED): first in a JSON answer's `warnings`.
        self.notices = list(notices or [])

    def _with_notices(self, data: dict) -> dict:
        if not self.notices:
            return data
        return {**data, "warnings": [*self.notices, *(data.get("warnings") or [])]}

    def info(self, message: str) -> None:
        """Progress for humans; never on stdout, never in JSON."""
        if not self.quiet:
            print(message, file=sys.stderr, flush=True)

    def event(self, event_name: str, **fields) -> None:
        """One JSON line on stderr in JSON mode (an agent relays it while the command waits); nothing otherwise."""
        if self.json:
            import json

            from .errors import redact

            print(json.dumps(redact({"event": event_name, **fields})), file=sys.stderr, flush=True)

    def warn(self, message: str) -> None:
        prefix = "\x1b[33mwarn\x1b[0m" if self.color else "warn"
        print(f"{prefix}: {message}", file=sys.stderr, flush=True)

    def result(self, data: dict, human: Callable[[dict], None] | None = None, *, error: dict | None = None,
               exit_code: int = EXIT_FAILED, remote_exit_code: int | None = None) -> None:
        """The command's answer, emitted by `finish()`.

        `error` (a GcError.as_dict()-shaped dict) makes it `"ok": false` with
        `exit_code`; the data still goes out, so a partial answer is never
        lost. `remote_exit_code` is for exec/sh only: `"ok": true` (the code
        reached the runtime) and the process exits with the remote code.
        """
        if self.pending is not None:
            raise RuntimeError("Output.result() called twice")
        clash = [key for key in _ENVELOPE if key in data]
        if clash:
            raise ValueError(f"result data may not set {clash}")
        if error is not None:
            code = exit_code
        else:
            code = remote_exit_code or 0
        self.pending = (data, human, error, code)

    def finish(self) -> int:
        """Emit the pending answer; return the process exit code."""
        from .errors import redact

        data, human, error, code = self.pending
        self.pending = None
        # The whole answer, not only its error: a row's details, a guest's output tail, a URL. Whatever it
        # changed is said in JSON ("redacted": true): exec/sh stdout is then not byte for byte the command's.
        scrubbed = redact(data)
        changed = scrubbed != data
        data = scrubbed
        if error is not None:
            scrubbed = redact(error)
            changed = changed or scrubbed != error
            error = scrubbed
        if self.json:
            # ASCII (\uXXXX escapes): survives any console code page, and PowerShell decoding with one.
            envelope: dict[str, Any] = {"ok": error is None}
            if error is not None:
                envelope.update(exitCode=code, error=error)
            if changed:
                envelope["redacted"] = True
            sys.stdout.write(json.dumps({**envelope, **self._with_notices(data)}, indent=2, ensure_ascii=True,
                                        default=str) + "\n")
            sys.stdout.flush()
            return code
        if human is not None:
            human(data)
        sys.stdout.flush()
        if error is not None:
            self._print_error(error)
        return code

    def discard(self) -> None:
        """Drop a pending answer: the command failed after all and reports that instead."""
        self.pending = None

    def error(self, error: dict, exit_code: int) -> None:
        from .errors import redact

        error = redact(error)
        if self.json:
            sys.stdout.write(json.dumps(self._with_notices({"ok": False, "exitCode": exit_code, "error": error}),
                                        indent=2, ensure_ascii=True, default=str) + "\n")
            sys.stdout.flush()
            return
        self._print_error(error)

    def _print_error(self, error: dict) -> None:
        label = "\x1b[31mgc_profile\x1b[0m" if self.color else "gc_profile"
        print(f"{label}: {error['message']}", file=sys.stderr)
        if error.get("hint"):
            print(f"  hint: {error['hint']}", file=sys.stderr)
        details = error.get("details") or {}
        if details.get("body"):
            print(f"  server said: {details['body']}", file=sys.stderr)


def rows_error(failed: list[dict], *, total: int, what: str) -> dict | None:
    """The top-level error of a command over several items (profiles, runtimes, runs).

    None when nothing failed; the item's own error when it was the only item;
    otherwise `partial_failure`, naming how many failed. Each failed item
    carries its own `error`.
    """
    if not failed:
        return None
    if total == 1 and failed[0].get("error"):
        return failed[0]["error"]
    return {"reason": "partial_failure",
            "message": f"{len(failed)} of {total} {what} failed; see each item's error.",
            "details": {"failed": len(failed), "total": total}}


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
