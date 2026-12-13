"""`python -m dot_bridge` entry point.

SPDX-License-Identifier: 0BSD
"""

import os
import sys
from datetime import UTC


def _ensure_streams() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                # Some redirected or non-text streams refuse reconfigure.
                pass


_ensure_streams()
try:
    from .cli import main
except Exception:
    import traceback
    from datetime import datetime

    sys.stderr.write(
        f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} dot_bridge could not start "
        f"(run `uv sync --frozen` in scripts/dot_bridge, or use a launcher):\n{traceback.format_exc()}"
    )
    sys.stderr.flush()
    raise SystemExit(2) from None

raise SystemExit(main())
