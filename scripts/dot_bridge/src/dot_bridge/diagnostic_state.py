# SPDX-License-Identifier: 0BSD
"""Local diagnostic paths and the bounded network snapshot used by offline status."""

import json
import math
import time
from pathlib import Path

from .registry import process

INTERVAL = 300


def log_path(home):
    override = process.get("DOT_BRIDGE_LOG_FILE")
    return Path(override).expanduser() if override else home / ".dot_bridge" / "logs" / "bridge.log"


def reported_log_path(home):
    """Prefer an explicit CLI override, then the configured managed gateway path."""
    if process.get("DOT_BRIDGE_LOG_FILE"):
        return log_path(home)
    return gateway_log_path(home)


def gateway_log_path(home):
    """Read the saved gateway destination independently of the MCP override."""
    try:
        with (home / ".dot_bridge" / "gateway-settings.json").open("rb") as stream:
            settings = json.loads(stream.read(65536))
        override = settings.get("diagnostic_log_file")
        if isinstance(override, str) and override:
            return Path(override).expanduser()
    except (OSError, ValueError, AttributeError):
        pass
    return log_path(home)


def last_sample(home):
    empty = {"upstream_reachable": None, "connect_ms": {}}
    try:
        with (home / ".dot_bridge" / "network-health.json").open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return empty
        data = json.loads(raw)
        age = time.time() - data["sampled_at"]
        if not 0 <= age < 2 * INTERVAL or type(data["upstream_reachable"]) not in (bool, type(None)):
            return empty
        timings = data["connect_ms"]
        if not isinstance(timings, dict) or not all(
            isinstance(row, dict)
            and set(row) <= {"4", "6"}
            and all(
                ms is None or (type(ms) in (float, int) and 0 <= ms <= 1e9 and math.isfinite(ms)) for ms in row.values()
            )
            for row in timings.values()
        ):
            return empty
        return {k: data[k] for k in ("upstream_reachable", "connect_ms", "sampled_at")}
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return empty
