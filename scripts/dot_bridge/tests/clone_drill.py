# SPDX-License-Identifier: 0BSD
"""Shared entry point for operator-run clone drills against disposable leases."""

from contextlib import redirect_stdout
import io
import json
import re
import sys


def compute(*words):
    from dot_bridge import cli

    output = io.StringIO()
    with redirect_stdout(output):
        code = cli.main(["compute", *words, "--json"])
    return json.loads(output.getvalue()), code


def clone(source, *options):
    return compute("clone", source, *options)


def run(drill):
    try:
        args = sys.argv[1:]
        if (
            len(args) not in (2, 3)
            or args[0] != "--buy-four"
            or not all(re.fullmatch(r"[a-z][a-z0-9-]{0,62}", word) for word in args[1:])
        ):
            print("No machines bought. Supply --buy-four SOURCE [NEW] to run this paid drill.", file=sys.stderr)
            print("FAIL")
            return 1
        from dot_bridge import compute_clone

        if not compute_clone.OFFERED:
            raise ValueError("Clone is unavailable.")
        drill(args[1], args[2] if len(args) == 3 else None)
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        print(f"Drill stopped ({type(exc).__name__}). Inspect compute list.", file=sys.stderr)
        print("FAIL")
        return 1
    print("PASS")
    return 0
