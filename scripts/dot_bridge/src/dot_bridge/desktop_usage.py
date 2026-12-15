# SPDX-License-Identifier: 0BSD
"""Desktop usage snapshots for a signed-in Dot provider."""

from __future__ import annotations

from typing import Any

# webview.asar, x7EU.HI and UR81.hg. The credit test is specific to these plans.
CREDIT_PLANS = (
    "self_serve_business_usage_based",
    "enterprise_cbp_usage_based",
    "enterprise_cbp_automation",
)


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def blocked(usage: dict[str, Any]) -> bool:
    limit = _object(usage.get("rate_limit"))
    credits = _object(usage.get("credits"))
    return (
        usage.get("rate_limit_reached_type") is not None
        or limit.get("limit_reached") is True
        or limit.get("allowed") is False
        or _object(usage.get("spend_control")).get("reached") is True
        or (
            usage.get("plan_type") in CREDIT_PLANS
            and credits.get("unlimited") is False
            and credits.get("has_credits") is False
        )
    )


def rpc_blocked(result: dict[str, Any]) -> bool:
    """The app-server exposes a subset of the same data in camel case."""
    limits = _object(result.get("rateLimits"))
    credits = _object(limits.get("credits"))
    return blocked(
        {
            "rate_limit_reached_type": limits.get("rateLimitReachedType"),
            "rate_limit": {"allowed": result.get("ordinaryUsageAllowed"), "limit_reached": limits.get("limitReached")},
            "spend_control": {"reached": limits.get("spendControlReached")},
            "plan_type": limits.get("planType"),
            "credits": {"unlimited": credits.get("unlimited"), "has_credits": credits.get("hasCredits")},
        }
    )


def dot_snapshot(upstream: dict[str, Any], quota: dict[str, Any], now: int) -> dict[str, Any]:
    """Overlay the same UTC month, estimate and refusal signal as /v1/codex/usage.

    There is no published Dot balance. Never subtract the ledger estimate from a Codex allowance.
    """
    period = quota["usage_periods"][0]
    reached = quota["reached"]
    end = period["period_end"]

    def monthly_limit(original: Any) -> dict[str, Any]:
        limit = _object(original)
        window = dict(
            _object(limit.get("primary_window")),
            used_percent=100 if reached else 0,
            limit_window_seconds=end - period["period_start"],
            reset_at=end,
            reset_after_seconds=max(0, end - now),
        )
        return dict(limit, allowed=not reached, limit_reached=reached, primary_window=window, secondary_window=None)

    out = dict(upstream)
    out.setdefault("plan_type", "unknown")
    out.setdefault("rate_limit_name", "codex")
    out["rate_limit"] = monthly_limit(out.get("rate_limit"))
    out["rate_limit_reached_type"] = None
    out["spend_control"] = dict(_object(out.get("spend_control")), reached=reached)
    out["credits"] = dict(
        _object(out.get("credits")),
        unlimited=not reached,
        has_credits=not reached,
        balance=None,
        balance_unit="usd",
        current_month_usage=period["current_usage_amount"]["amount"],
        effective_monthly_limit=None,
    )
    extra = out.get("additional_rate_limits")
    if isinstance(extra, list):
        out["additional_rate_limits"] = [
            dict(row, rate_limit=monthly_limit(row.get("rate_limit")))
            if str(_object(row).get("limit_name")).strip().lower() == "codex"
            else row
            for row in extra
        ]
    return out
