# SPDX-License-Identifier: 0BSD
"""The router observed on a lease and its effect on TLS."""

import time

from .compute_errors import printable, redact_addresses
from .errors import redact_text


def wish(member):
    cfg = member.get("guest_options", {})
    return "passt" if cfg.get("net") == "passt" else cfg.get("via", "out")


def way_in_use(data):
    """Interpret only the route and startup reports. No certificate-based routing decisions."""
    network = data.get("network")
    if network == "passt":
        return "passt"
    status = data.get("route_status") or {}
    route = status.get("via") or data.get("route") or {"warp": "warp", "podnet": "out"}.get(network)
    fallback = status.get("fallback_in_use", data.get("fallback_in_use"))
    if fallback in ("out", "passt"):
        return fallback
    if route == "warp" and fallback is True:
        return "out"
    if route in ("warp", "out"):
        return route
    skipped = [item.get("route") for item in data.get("fallback", []) if isinstance(item, dict)]
    if skipped:
        return "passt" if "out" in skipped else "out" if "warp" in skipped else None


def record(member, way, failures=()):
    previous = member.get("guest_route", {})
    if previous.get("way") == way:
        return
    cause = next(
        (item.get("detail") for item in failures if isinstance(item, dict) and item.get("route") == wish(member)), None
    )
    route = {"way": way, "since": time.time()}
    if isinstance(cause, str):
        route["cause"] = redact_addresses(redact_text(printable(cause)))[:180]
    member["guest_route"] = route
    member.pop("tls", None)


def warning(member, name):
    from .compute_lifecycle import utc

    route = member.get("guest_route", {})
    way = route.get("way")
    if not way or way == wish(member):
        return None
    if way == "offline":
        return f"The guest has no network. Fallback is disabled. Run dot_bridge compute guest restart {name}."
    why = route.get("cause") or "the router did not report a cause"
    since = utc(route["since"])
    if wish(member) == "warp":
        return f"The TLS of this machine is readable by the platform's proxy again since {since}. WARP failed: {why}."
    return f"The guest has used {way} since {since}. The requested route {wish(member)} failed: {why}."
