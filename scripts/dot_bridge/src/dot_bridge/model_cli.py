# SPDX-License-Identifier: 0BSD
"""Model discovery and the evidence available before submitting a Dot turn."""

import os
import shlex
import shutil
from datetime import UTC, datetime

from . import agent_spec, model_health
from .analytics import AnalyticsLedger
from .desktop import backend_state
from .registry import process as bridge_env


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
            scope="MEASURED 2026-12-17 with worker_spawn and worker_result. Three direct first turns including "
            "prompts.",
        ),
    }


def token_observations(home):
    """Range of measured per-turn usage, grouped by model, route and environment."""
    groups = {}
    for row in AnalyticsLedger(home).read_records():
        if row.get("estimated_tokens") or row.get("probe"):
            continue
        members = row.get("member_usage") or ([] if row.get("helper_diagnostics") else [row])
        if not isinstance(members, list):
            continue
        for sample in members:
            if not isinstance(sample, dict):
                continue
            if (
                sample.get("status") != "completed"
                or not sample.get("usage_known")
                or sample.get("usage_partial")
                or sample.get("output_tokens_known") is False
                or sample.get("model_source") == "requested"
            ):
                continue
            model = sample.get("model")
            route = sample.get("route") or row.get("route") or row.get("plane")
            inp, out = sample.get("input_tokens"), sample.get("output_tokens")
            if (
                not isinstance(model, str)
                or not isinstance(route, str)
                or type(inp) is not int
                or type(out) is not int
                or min(inp, out) < 0
            ):
                continue
            if sample is row and out == 0 and not sample.get("output_tokens_known"):
                continue
            environment = row.get("environment")
            if not isinstance(environment, str):
                environment = "unspecified"
            group = groups.setdefault(model, {}).setdefault(
                (route, environment),
                dict(
                    route=route, environment=environment, samples=0, input_tokens=[inp, inp], output_tokens=[out, out]
                ),
            )
            group["samples"] += 1
            for field, count in (("input_tokens", inp), ("output_tokens", out)):
                low, high = group[field]
                group[field] = [min(low, count), max(high, count)]
    return {model: [groups[model][key] for key in sorted(groups[model])] for model in groups}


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
                worker_status=worker["worker_status"],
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
    samples = token_observations(home)
    for row in models + catalog_only:
        source = (row["worker"] or {}).get("alias_of", row["id"])
        row["token_observations"] = samples.get(source, [])
    state = backend_state(home)
    return dict(
        discovery,
        models=models + catalog_only,
        count=len(models) + len(catalog_only),
        worker_catalog_source="wham" if wham_ok else "unavailable",
        observed_at=datetime.now(UTC).isoformat(),
        observation_ttl_s=model_health.TTL_S,
        defaults=dict(model=agent_spec.DEFAULT_MODEL, **health),
        worker_models=model_health.overview(home),
        profile_defaults=dict(model=state["model"], effort=state["effort"]),
        cost=dict(
            cost_evidence(home),
            debit={
                "unit": "Dot credits",
                "amount": None,
                "status": "unverified",
                "basis": "Token observations do not establish a per-turn charge.",
            },
        ),
    )


def default_model_evidence(home, model, discover):
    from .asb import model_hidden
    from .catalog import ModelCatalog, cached_models, resolve_alias
    from .errors import ValidationError
    from .gateway import advertise_options
    from .model_aliases import project_aliases

    patterns = {}
    hidden = set()

    def offered(rows):
        visible = {}
        for r in ModelCatalog.advertise(rows, home=home, alias_patterns=patterns, **advertise_options(home)):
            slug = r.get("alias_of") or (
                resolve_alias(r["slug"], None, rows)[0] if r.get("dot_bridge_alias") else r["slug"]
            )
            if model_hidden(r):
                # A hidden catalogued model is still a valid choice (the gateway accepts it).
                hidden.add(r["slug"])
            else:
                visible[r["slug"]] = slug
        return visible

    slugs = offered(cached_models(home))

    def target():
        if model in slugs:
            return slugs[model]
        if model in hidden:
            return model
        match = max((p for p in patterns if model.startswith(p[:-1])), key=len, default=None)
        return patterns[match]["model"] if match else None

    source = "profile_cache"
    canonical = target()
    if canonical is None and discover is not None:
        discovery, worker_rows = discover()
        if discovery.get("error_code") == "auth_error":
            from .post_install import sign_in_step

            raise ValidationError(f"No sign-in for this profile. Run `{sign_in_step(home).command}`.")
        live_rows, live_patterns = project_aliases(home, discovery["models"], key="id")
        patterns.update(live_patterns)
        slugs.update({r["id"]: r.get("alias_of") or r["id"] for r in live_rows})
        slugs.update(offered(worker_rows))
        canonical = target()
        source = "discovery"
    if not slugs and not hidden:
        raise ValidationError("Could not verify the profile model catalog. Run dot_bridge models and retry.")
    if canonical is None:
        raise ValidationError(
            f"Unknown model {model!r}. Available models: {', '.join(sorted(slugs))}.",
            details={"available_models": sorted(slugs)},
        )
    observation = model_health.model_observation(home, canonical)
    result = {
        "status": "verified" if observation["status"] == "accepted" else "warning",
        "catalog": dict(
            status="hidden" if model in hidden and model not in slugs else "verified",
            source=source,
            model=model,
            resolved_model=canonical,
        ),
        "observation": dict(model=canonical, **observation),
    }
    if result["catalog"]["status"] == "hidden":
        result["status"] = "warning"
        result.setdefault("warnings", []).append(
            f"{model} is hidden in the catalog: it is accepted, but not listed by default."
        )
    if observation["status"] == "refused":
        result.setdefault("warnings", []).append(f"This account refused {model} {observation['age_s']} seconds ago.")
    elif observation["status"] == "unverified":
        age = observation["age_s"]
        detail = "Observation age is unknown." if age is None else f"The last observation was {age} seconds ago."
        result.setdefault("warnings", []).append(f"{canonical} has no fresh account observation. {detail}")
    return result


def _windows_profile(home):
    """The name under which cg_profile signs this home in, or None for a home that it does not manage."""
    from .profiles import cg_profiles_config_path
    from .slot_holders import profile_name

    if os.name != "nt" or not cg_profiles_config_path().is_file():
        return None
    name = profile_name(home.resolve())
    # Another profiles file manages the default home only if it names it. cg_profile knows, this function does not.
    return None if name == "current" or (name == "default" and bridge_env.get("CG_PROFILES_CONFIG")) else name


def _own_codex():
    """The private copy that post-install made, if a shell does not find `codex` itself."""
    from .runtime_env import private_codex

    path = private_codex()
    return str(path) if shutil.which("codex") is None and path.is_file() else None


def _login_sh(home):
    return f"CODEX_HOME={shlex.quote(str(home))} {shlex.quote(_own_codex() or 'codex')} login"


def login_command(home):
    if name := _windows_profile(home):
        return f"cg_profile login {name}"
    if os.name != "nt":
        return _login_sh(home)

    from .post_install import windows_login

    return windows_login(home, _own_codex() or "codex")


def login_hints(home):
    return (
        dict(next_command_shell="powershell", next_command_sh=_login_sh(home))
        if os.name == "nt"
        else dict(next_command_shell="sh")
    )


def render_models(view, *, guidance=None):
    lines = []
    if view.get("warnings"):
        msg = ", ".join(view["warnings"])
        if view.get("error_code") == "auth_error":
            msg = "No sign-in available for this profile"
        if cmd := view.get("next_command"):
            msg += f". Run in {view.get('next_command_shell', 'sh')}: {cmd}"
            if cmd_sh := view.get("next_command_sh"):
                msg += f" | Git Bash: {cmd_sh}"
        if guidance is not None and view.get("next_command"):
            print(msg, file=guidance)
        else:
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
    if defaults.get("effective_reason") == "model_unavailable":
        lines.append(
            f"Using {defaults['effective_model']} after refusal. Recheck in {defaults['reprobe_after_s']} seconds."
        )
    lines.append(
        f"Catalog checked {view['observed_at']}. Fresh observations last {view['observation_ttl_s']} seconds. "
        f"Default selection can retain a refusal for {model_health.DEFAULT_REPROBE_S} seconds."
    )
    lines.extend(model_health.notices(view["worker_models"]) if "worker_models" in view else ())
    lines.append(
        "Model | Taken for Dot workers | Catalog standard/max and efforts | Worker standard/max and efforts | "
        "Estimated effective (omitted / explicit default) | Account observation"
    )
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
            worker_window = "none"
        standard = worker.get("context_window")
        estimated_standard = standard * 95 // 100 if standard else "?"
        lines.append(
            " | ".join(
                (
                    row["id"],
                    row["worker_status"],
                    catalog_window + " " + ", ".join(row["supported_efforts"]),
                    worker_window + " " + ", ".join(worker.get("efforts", [])),
                    f"{worker.get('estimated_effective_at_max', '?')}/{estimated_standard}",
                    evidence,
                )
            )
        )
        if not row.get("token_observations"):
            lines[-1] += " | 0 measured token samples"
        for sample in row.get("token_observations", ()):
            inp, out = sample["input_tokens"], sample["output_tokens"]
            lines.append(
                f"  Observed on {sample['route']} ({sample['environment']}), {sample['samples']} samples: "
                f"input {inp[0]}-{inp[1]}, output {out[0]}-{out[1]} tokens."
            )
    for name, rule in view.get("alias_patterns", {}).items():
        lines.append(
            f"{name} -> {rule['model']} ({rule.get('source', 'configured')}, effort {rule['effort'] or 'from request'})"
        )
    cost = view["cost"]
    sample = cost["first_turn_input_tokens"]
    lines.append(
        f"Dot balance {cost['balance']['status']}. Per-turn debit unverified. Quote unpriced. "
        "See dot_bridge usage --credits for historical USD estimates."
    )
    lines.append(f"Observed direct first-turn input was {sample['min']}-{sample['max']} tokens. {sample['scope']}")
    return "\n".join(lines)
