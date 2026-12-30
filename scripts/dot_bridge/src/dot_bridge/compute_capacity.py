# SPDX-License-Identifier: 0BSD
"""Local capacity evidence for a start that did not obtain its requested configuration."""

from types import SimpleNamespace

from .auth import AuthManager
from .container_lock import compute_root
from .env_access import Environments
from .errors import BridgeError


def explain(manager, report, *, profiles=None):
    from .mcp_profile_leases import capacity
    from .slot_holders import _profiles

    discovered = _profiles() if profiles is None else profiles
    partial = discovered is None
    homes = dict(discovered or {})
    homes.setdefault(manager.home, "current")
    profile = homes[manager.home] or "current"
    try:
        account = compute_root(manager.home, manager.asb).name
    except (BridgeError, OSError, ValueError, TypeError, AttributeError):
        report["capacity"] = {"profile": profile, "partial": True}
        report["detail"] = " ".join(
            filter(None, (report.get("detail"), "The selected account could not be verified on this PC."))
        )
        return
    leases, available = set(), {}
    for home, label in homes.items():
        try:
            errors = {}
            source = (
                manager if home == manager.home else Environments(home, None, SimpleNamespace(auth=AuthManager(home)))
            )
            for handle, row in source.records(errors=errors).items():
                if row.get("reservation_released"):
                    continue
                if not row.get("account"):
                    partial = True
                elif row["account"] == account:
                    leases.add(row.get("environment_id") or handle)
            partial |= bool(errors)
            if (
                not errors
                and label
                and home != manager.home
                and (room := capacity(home, "compute_up", {}, manager=source))
            ):
                available[label] = room
        except (OSError, TypeError, AttributeError, ValueError, BridgeError):
            partial = True
    count = len(leases)
    number = f"{'at least ' if partial else ''}{count} recorded lease{'s' if count != 1 else ''}"
    detail = f"The checked profile records show {number} for the account selected by profile {profile}."
    if available:
        detail += (
            " Locally available configurations by profile are "
            + ", ".join(f"{name} ({free})" for name, free in sorted(available.items()))
            + "."
        )
    elif profiles is None or len(homes) > 1:
        detail += " No other checked profile has confirmed room."
    report["detail"] = " ".join(filter(None, (report.get("detail"), detail)))
    report["capacity"] = {"profile": profile, "recorded_leases": count, "available_profiles": available}
    if partial:
        report["capacity"]["partial"] = True
