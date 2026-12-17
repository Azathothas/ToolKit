# SPDX-License-Identifier: 0BSD
"""Model discovery and the evidence available before submitting a Dot turn."""

import os
import shlex
from datetime import UTC, datetime

from . import agent_spec, model_health
from .analytics import AnalyticsLedger
from .desktop import backend_state


def cost_evidence(home, *, estimate=None, balance=None):
    sample = agent_spec.fork_observations(AnalyticsLedger(home))
    return {
        "balance": {
            "unit": "Dot credits",
            "remaining": balance,
            "status": "authoritative" if balance is not None else "unverified",
            "source": "Dot quota" if balance is not None else "No Dot balance in this observation.",
        },
        "historical_estimate": {
            "cost_usd": estimate,
            "basis": "Usage price tables and past token counts",
            "status": "estimated" if estimate is not None else "unavailable",
        },
        "quote": {
            "status": "unpriced",
            "unit": "Dot credits",
            "amount": None,
            "reason": "No authoritative Dot rate in this observation.",
        },
        "first_turn_input_tokens": sample
        or dict(
            min=15555,
            max=15556,
            samples=3,
            scope="MEASURED 2026-12-17 with agent_spawn and agent_result. Three direct first turns including prompts.",
        ),
    }


def worker_view(home, discovery, worker_rows):
    catalog = {row["id"]: row for row in discovery["models"]}
    wham_ok = discovery["sources"]["wham"]["ok"]
    if wham_ok:
        workers, _, health, _ = model_health.worker_catalog(home, worker_rows)
    else:
        workers = []
        observed = model_health.default_health(home, agent_spec.DEFAULT_MODEL, [])
        health = {k: observed[k] for k in ("model_status", "model_observed_at")}
    observations = model_health.observations(home)
    models = []
    for worker in workers:
        source = worker.get("alias_of", worker["model"])
        if source not in catalog:
            continue
        models.append(
            dict(
                catalog[source],
                id=worker["model"],
                worker=worker,
                observation=observations.get(source, {"status": "unverified"}),
            )
        )
    present = {r["id"] for r in models}
    catalog_only = [
        dict(
            r,
            worker=None,
            worker_status=("hidden" if r.get("hidden") else "catalog_only") if wham_ok else "unknown",
            observation=observations.get(r["id"], {"status": "unverified"}),
        )
        for r in catalog.values()
        if r["id"] not in present
    ]
    state = backend_state(home)
    return dict(
        discovery,
        models=models + catalog_only,
        count=len(models) + len(catalog_only),
        worker_catalog_source="wham" if wham_ok else "unavailable",
        observed_at=datetime.now(UTC).isoformat(),
        observation_ttl_s=model_health.TTL_S,
        defaults=dict(model=agent_spec.DEFAULT_MODEL, **health),
        profile_defaults=dict(model=state["model"], effort=state["effort"]),
        cost=cost_evidence(home),
    )


def login_command(home):
    path = str(home)
    if os.name == "nt":
        quoted = "'" + path.replace("'", "''") + "'"
        return f"$env:CODEX_HOME = {quoted}; codex login"
    return f"CODEX_HOME={shlex.quote(path)} codex login"


def render_models(view):
    lines = []
    if view.get("warnings"):
        msg = ", ".join(view["warnings"])
        if cmd := view.get("next_command"):
            msg += f". Run {cmd} for this profile."
        lines.append(msg)
    if "defaults" not in view:
        import json

        return "\n".join([*lines, json.dumps(view, indent=2, ensure_ascii=False)])
    defaults = view["defaults"]
    alternative = defaults.get("accepted_alternative") or (
        "unknown (worker catalog unavailable)" if view["worker_catalog_source"] == "unavailable" else "none observed"
    )
    profile = view["profile_defaults"]
    lines.append(f"Profile model {profile['model'] or 'unset'}, effort {profile['effort'] or 'unset'}.")
    lines.append(
        f"Worker default {defaults['model']} ({defaults['model_status']}). Accepted alternative {alternative}."
    )
    lines.append(
        f"Catalog checked {view['observed_at']}. Account observations expire after {view['observation_ttl_s']} seconds."
    )
    lines.append("Model | Catalog standard/max and efforts | Worker standard/max and efforts | Account observation")
    for row in view["models"]:
        worker = row["worker"] or {}
        obs = row["observation"]
        evidence = obs["status"]
        if "age_s" in obs:
            evidence += f" {obs['age_s']}s ago"
        if ref := worker.get("clear_ref"):
            evidence += f" (dot_bridge recovery reconcile {ref})"
        catalog_window = f"{row['context_window'] or '?'}/{row['max_context_window'] or '?'}"
        worker_window = f"{worker.get('context_window', '?')}/{worker.get('max_context_window', '?')}"
        if not worker:
            worker_window = row["worker_status"]
        lines.append(
            " | ".join(
                (
                    row["id"],
                    catalog_window + " " + ", ".join(row["supported_efforts"]),
                    worker_window + " " + ", ".join(worker.get("efforts", [])),
                    evidence,
                )
            )
        )
    cost = view["cost"]
    sample = cost["first_turn_input_tokens"]
    lines.append(
        f"Dot balance {cost['balance']['status']}. Quote unpriced. "
        "See dot_bridge usage --credits for historical estimates."
    )
    lines.append(f"Observed direct first-turn input was {sample['min']}-{sample['max']} tokens. {sample['scope']}")
    return "\n".join(lines)
