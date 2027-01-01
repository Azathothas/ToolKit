# SPDX-License-Identifier: 0BSD
"""Credit policy. Operator ruling 2026-12-14: "dots means always use dots credits, never codex/main credit".

Dot credits pay for the worker plane (forked Dot worker threads, including managed cloud containers on
them) and the room plane (the Dot itself). These are the defaults and the only automatic choice.

Codex credits pay for the subagent plane: fresh ASB Prewarm threads (`origin="prewarm"`), `delegate --mode
subagent`, project sessions with `plane=subagent`, MCP `worker_spawn backend=codex` and the gateway plane
`subagent`. They are never a default and never a fallback. They run only when the operator starts the
process with the explicit opt-in `--allow-codex-credits` (gateway key `allowCodexCredits: true`).

A pool needs two more steps: `serve --codex-model MODEL` names the models that may spend them, and `gateway share set
--codex --max N` the number of conversations. One exception to "never a fallback" exists, and only by name:
`--codex-fallback-model` lets new pool requests go on when no member has Dot credits. Otherwise only a request for such a model uses them, and the operator can assign a member Dot credits for the same model with --dot-model-member.
"""

from __future__ import annotations

import re

from .errors import CodexCreditsDisabledError, ValidationError, WorkspaceCreditsExhaustedError

OPT_IN_FLAG = "--allow-codex-credits"
GATEWAY_OPT_IN_KEY = "allowCodexCredits"
RULING = "Dot credits are the default and the only automatic choice; Codex credits are never a default or a fallback."
# Planes, routes and backends whose turns spend Codex credits. Everything else spends Dot credits.
CODEX_CREDIT_NAMES = frozenset({"subagent", "codex", "codex_prewarm", "prewarm"})
DOT_FALLBACKS = ("none", "room")


def workspace_exhausted(value, depth=0):
    """Only explicit workspace refusals count. Ignore balances and individual window usage."""
    if depth > 5:
        return False
    if isinstance(value, Exception):
        return (
            isinstance(value, WorkspaceCreditsExhaustedError)
            or workspace_exhausted(getattr(value, "code", None))
            or workspace_exhausted(str(value))
        )
    if isinstance(value, dict):
        return any(
            workspace_exhausted(value.get(key), depth + 1)
            for key in (
                "code",
                "type",
                "message",
                "detail",
                "error",
                "workspace_credits",
                "rate_limit_reached_type",
                "rateLimitReachedType",
                "rateLimits",
                "rate_limit",
            )
        )
    if not isinstance(value, str):
        return False
    text = " ".join(value.lower().split())
    refusal = re.match(
        r"^(?:your |the )?workspace is out of credits(?:$|[.!](?: |$)| \(codex credits shared by members\)\.?$)", text
    )
    return bool(refusal) or text in {
        WorkspaceCreditsExhaustedError.code,
        "workspace_out_of_credits",
        "workspace_credits_exhausted",
    }


def workspace_credits(*sources):
    exhausted = any(workspace_exhausted(source) for source in sources)
    return dict(
        scope="workspace",
        shared_by_members=True,
        state="exhausted" if exhausted else "unknown",
        code=WorkspaceCreditsExhaustedError.code if exhausted else None,
    )


def workspace_text(summary):
    if workspace_exhausted(summary):
        return WorkspaceCreditsExhaustedError.message
    text = "Workspace balance unknown (Codex credits shared by members)."
    if previous := (summary.get("workspace_credits") or {}).get("last_refusal"):
        text += f" Last workspace credit refusal at {previous['observed_at']}."
    return text


def billing_of(plane_or_route: str | None) -> str:
    """`codex` for a Codex-credit plane, route or backend name; `dot` for everything else."""
    return "codex" if (plane_or_route or "") in CODEX_CREDIT_NAMES else "dot"


def require_codex_credits(allowed: bool, what: str, *, opt_in: str = OPT_IN_FLAG) -> None:
    """Refuse a Codex-credit route unless the process was started with the explicit opt-in."""
    if allowed:
        return
    action = f"opt in explicitly with {opt_in}" if not opt_in.startswith("start ") else opt_in
    raise CodexCreditsDisabledError(
        f"{what} spends Codex credits, which are disabled. {RULING} To use Codex credits, {action}.",
        details={"opt_in": opt_in, "billing": "codex"},
    )


def refuse_codex_fallback(fallback: str | None, setting: str) -> None:
    """A fallback runs without being asked for, so it never spends Codex credits, opt-in or not."""
    if fallback in CODEX_CREDIT_NAMES:
        raise ValidationError(
            f"{setting} {fallback!r} is refused: a fallback never spends Codex credits. {RULING} "
            f"Use one of {', '.join(DOT_FALLBACKS)} (Dot credits)."
        )


def describe(allowed: bool, where: str) -> str:
    """The doctor and status form: `disabled` or `enabled(<where>)`."""
    return f"enabled({where})" if allowed else "disabled"
