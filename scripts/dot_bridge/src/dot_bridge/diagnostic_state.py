# SPDX-License-Identifier: 0BSD
"""Local diagnostic paths and the bounded network snapshot used by offline status."""

import json
import math
import time
from pathlib import Path

from .registry import process

INTERVAL = 300
REFRESH_REPORT_NAME = "refresh-last.json"
OPEN_RENEWAL_NAME = "refresh-open.json"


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


def auth_stamp(home):
    try:
        st = (home / "auth.json").stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def load_refresh_report(home):
    """The last refresh outcome this home recorded (no secrets), or None."""
    if stored := _stored_without_a_report(home):
        return stored
    try:
        data = json.loads((home / ".dot_bridge" / REFRESH_REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stored_without_a_report(home):
    """A caller can end in the middle of a renewal. The program stores the new key, but nobody writes the report."""
    folder = home / ".dot_bridge"
    try:
        asked = (folder / OPEN_RENEWAL_NAME).stat().st_mtime_ns
        stored = (home / "auth.json").stat().st_mtime_ns
        if stored < asked or "asked_at" not in json.loads((folder / OPEN_RENEWAL_NAME).read_text(encoding="utf-8")):
            return None
        if (folder / REFRESH_REPORT_NAME).exists() and (folder / REFRESH_REPORT_NAME).stat().st_mtime_ns >= asked:
            return None
    except (OSError, ValueError, TypeError):
        return None
    return {
        "status": "ok",
        "strategy": "app_server",
        "binary_source": None,
        "fallback_used": False,
        "attempts": [{"strategy": "app_server", "outcome": "rotated"}],
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stored / 1e9)),
        "caller_ended": True,
    }


def revoked_sign_in(home, *, asking=False):
    """The service's refusal of the sign-in that is on the disk now: code, since, checked_at. Reads files only.

    A new sign-in writes auth.json, and with that the record ends. `asking`: also a refusal that is being checked."""
    mark = (load_refresh_report(home) or {}).get("revoked")
    if not isinstance(mark, dict) or not isinstance(mark.get("code"), str):
        return None
    # The service had time to repeat the refusal. If it did not, the key works again.
    asked = mark.get("asking")
    if asked and not (asking and isinstance(asked, float) and 0 <= time.time() - asked < INTERVAL):
        return None
    stamp = auth_stamp(home)
    return mark if stamp is not None and mark.get("auth_stamp") == list(stamp) else None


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
