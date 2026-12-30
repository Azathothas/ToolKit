# SPDX-License-Identifier: 0BSD
"""Local capacity evidence for a start that did not obtain its requested configuration."""

from .container_lock import compute_root
from .env_access import Environments
from .errors import BridgeError


def explain(manager, report, *, profiles=None):
    from .mcp_profile_leases import capacity
    from .slot_holders import _profiles

    homes = dict((_profiles() or {}) if profiles is None else profiles)
    homes.setdefault(manager.home, "current")
    profile = homes[manager.home] or "current"
    try:
        account = compute_root(manager.home, manager.asb).name
    except (BridgeError, OSError, ValueError, TypeError, AttributeError):
        return
    leases, available = set(), {}
    partial = False
    for home, label in homes.items():
        try:
            errors = {}
            source = manager if home == manager.home else Environments(home, None, None)
            for handle, row in source.records(errors=errors).items():
                if row.get("account") == account and not row.get("reservation_released"):
                    leases.add(row.get("environment_id") or handle)
            partial |= bool(errors)
            if label and home != manager.home and (room := capacity(home, "compute_up", {})):
                available[label] = room
        except (OSError, TypeError, AttributeError, ValueError, BridgeError):
            partial = True
    count = len(leases)
    number = f"{'at least ' if partial else ''}{count} recorded lease{'s' if count != 1 else ''}"
    detail = f"The account selected by profile {profile} has {number} on this PC."
    if available:
        detail += (
            " Locally available configurations by profile are "
            + ", ".join(f"{name} ({free})" for name, free in sorted(available.items()))
            + "."
        )
    elif profiles is None or len(homes) > 1:
        detail += " No other profile has confirmed room."
    report["detail"] = " ".join(filter(None, (report.get("detail"), detail)))
    report["capacity"] = {"profile": profile, "recorded_leases": count, "available_profiles": available}
    if partial:
        report["capacity"]["partial"] = True
