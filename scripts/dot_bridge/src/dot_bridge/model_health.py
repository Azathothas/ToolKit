# SPDX-License-Identifier: 0BSD
"""Recent Dot worker outcomes scoped to the submitting account and model."""

from __future__ import annotations

import hashlib
import re
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import dot_limits
from .errors import BridgeError, ModelUnavailableError

STORE = "worker-model-health"
TTL_S = 3600
# After this interval the next omitted-model submission tries the configured model again.
DEFAULT_REPROBE_S = 6 * TTL_S


def valid_model(model):
    return isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", model)


def _recent(row, now, ttl=TTL_S):
    models = row.get("models") if isinstance(row, dict) else None
    if not isinstance(models, dict):
        return {}
    return {
        name: value
        for name, value in models.items()
        if valid_model(name)
        and isinstance(value, dict)
        and type(at := value.get("at")) in (int, float)
        and now - ttl < at <= now
        and type(since := value.get("since", at)) in (int, float)
        and 0 <= since <= at
    }


def observe(home, key, model, *, accepted):
    if not key or not valid_model(model):
        return
    now = time.time()

    def change(row):
        # Writers can obtain the file lock in the reverse of observation order.
        models = _recent(row, max(now, time.time()), DEFAULT_REPROBE_S)
        prior = models.get(model, {})
        if prior.get("at", 0) > now:
            return row
        if accepted:
            models[model] = {"at": now}
        else:
            models[model] = {"at": now, "since": prior.get("since", now)}
        return dict(row if isinstance(row, dict) else {}, models=models)

    dot_limits._update(home, STORE, key, change)


def observe_refusal(home, key, model, cause):
    """Store a refusal only for the model that the service refused."""
    cause.asked = model
    if not cause.foreign and (cause.proven or cause.named == model):
        observe(home, key, model, accepted=False)


def remember_catalog(home, key, names):
    if key:
        catalog = list(dict.fromkeys(m for m in names if valid_model(m)))
        dot_limits._update(
            home,
            STORE,
            key,
            lambda row: dict(row if isinstance(row, dict) else {}, catalog=catalog, catalog_at=time.time()),
        )


def _row(home, key):
    row = dot_limits._read(dot_limits._path(home, STORE)).get(key) if key else None
    return row if isinstance(row, dict) else {}


def _recent_catalog(row, now):
    names = row.get("catalog")
    at = row.get("catalog_at")
    if isinstance(names, list) and type(at) in (int, float) and 0 <= now - at < TTL_S:
        return [name for name in names if valid_model(name)]
    return []


class RecordedModelRefusal(BridgeError):
    code = "model_unavailable"

    def __init__(self, model, observed_at):
        super().__init__(f"{model}: previously refused by the account.")
        self.observed_at = observed_at


@contextmanager
def dispatch_guard(home, model, catalog):
    """Order a durable dispatch marker against all writers of account model health."""
    path = dot_limits._path(home, STORE)
    with dot_limits._store_lock(path):
        key = dot_limits.scope(home)
        try:
            account = dot_limits._read(path, strict=True).get(key, {})
        except ValueError as exc:
            raise BridgeError("Unreadable model health at admission.", code="invalid_registry") from exc
        health = _default_health(account, time.time(), model, catalog, key)
        if health["model_status"] == "refused" or health["effective_reason"] == "model_unavailable":
            raise RecordedModelRefusal(model, health["selection_observed_at"])
        yield


def rejection_reason(refusal):
    if isinstance(refusal, RecordedModelRefusal):
        return "previously refused by the account."
    codes = [refusal.code]
    for label, field in (("RPC", "rpc_code"), ("HTTP", "status_code"), ("service", "codex_error_info")):
        value = getattr(refusal, field, None)
        if value is not None and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", str(value)):
            codes.append(f"{label} {value}")
    return f"rejected at admission ({', '.join(codes)})."


def model_class(model):
    """The words of a model name without its vendor prefix and version, for example "astra"."""
    return re.sub(r"[^a-z]+", " ", model.lower().removeprefix("gpt-")).strip()


def alternatives(health, rejected, model):
    """Stay in the class of `model` first. There, prefer the last accepted one, then visible catalog order."""
    reasons = dict.fromkeys(health["refused_alternatives"], "previously refused by the account.")
    reasons.update(rejected)
    # The first rejection starts fallback. Later rejections advance in catalog
    # order even if another catalog entry also has an old successful observation.
    preferred = health.get("accepted_alternative") if len(rejected) <= 1 else None
    order = [m for m in dict.fromkeys([preferred, *health["catalog_alternatives"]]) if m and m not in reasons]
    return sorted(order, key=lambda m: model_class(m) != model_class(model)), reasons


def refused_empty_turn(client, session, handle):
    """Only a terminal model refusal with no model items may be submitted again."""
    from .asb import scoped_items

    if (
        getattr(handle, "status", None) != "failed"
        or not isinstance(getattr(handle, "upstream_error", None), ModelUnavailableError)
        or handle.upstream_error.foreign
        or not handle.upstream_error.proven
        or not getattr(handle, "turn_id", None)
        or getattr(handle, "first_output_ms", -1) is not None
        or getattr(handle, "partial_text", None) != ""
    ):
        return False
    try:
        history = scoped_items(client, session.thread_id, handle.turn_id)
    except (BridgeError, OSError, ValueError):
        return False
    for entry in history:
        item = entry.get("item", entry)
        if not isinstance(item.get("userMessage"), dict) or item.keys() - {"userMessage", "id", "turnId", "threadId"}:
            return False
    return True


def selected_default(home, preferred):
    from .catalog import cached_models

    health = default_health(home, preferred, cached_models(home))
    if health["model_status"] == "refused":
        candidates, _ = alternatives(health, {preferred: "refused"}, preferred)
        if candidates:
            return candidates[0]
    return health["effective_model"]


def default_health(home, model, rows, *, on_refusal=False):
    key = dot_limits.scope(home)
    return _default_health(_row(home, key), time.time(), model, rows, key, on_refusal)


def _default_health(row, now, model, rows, key, on_refusal=False):
    from .asb import model_hidden
    from .catalog import base_rows

    recent = _recent(row, now)
    observation = recent.get(model, {})
    catalog = [r["slug"] for r in base_rows(rows) if not model_hidden(r)] if rows else _recent_catalog(row, now)
    visible = set(catalog)
    history = _recent(row, now, DEFAULT_REPROBE_S)
    last = history.get(model, {})
    accepted = [m for m in history if m in visible and m != model and "since" not in history[m]]
    result = {
        "model_status": "refused" if "since" in observation else "verified" if observation else "unverified",
        "model_observed_at": datetime.fromtimestamp(observation["at"], UTC).isoformat() if observation else None,
    }
    if on_refusal or "since" in observation:
        result["refused_alternatives"] = [m for m in catalog if m != model and "since" in history.get(m, {})]
        result["catalog_alternatives"] = [m for m in catalog if m != model and "since" not in history.get(m, {})]
    effective = model
    if accepted:
        same = [m for m in catalog if m != model and model_class(m) == model_class(model)]
        alt = max(accepted, key=lambda m: (m in same, history[m]["at"]))
        result["accepted_alternative"] = alt
        if "since" in last:
            # The order of alternatives(): an untried model of the class precedes an accepted one of another class.
            untried = [m for m in same if m not in history]
            effective = untried[0] if untried and alt not in same else alt
            result["clear_ref"] = _clear_ref(key, model, last["at"])
    result.update(
        effective_model=effective,
        effective_reason="model_unavailable" if effective != model else "configured_default",
        selection_observed_at=datetime.fromtimestamp(last["at"], UTC).isoformat() if last else None,
        reprobe_after_s=max(0, int(min(last["at"], history.get(effective, last)["at"]) + DEFAULT_REPROBE_S - now))
        if effective != model
        else 0,
    )
    return result


def _clear_ref(key, model, at):
    return "model-" + hashlib.sha256(f"{key}/{model}/{at}".encode()).hexdigest()[:32]


def clear_refusal(home, ref):
    key = dot_limits.scope(home)
    cleared = None

    def clear(row):
        nonlocal cleared
        for name, obs in _recent(row, time.time(), DEFAULT_REPROBE_S).items():
            if "since" in obs and _clear_ref(key, name, obs["at"]) == ref:
                cleared = name
                return dict(row, models={m: v for m, v in row["models"].items() if m != name})
        return row

    saved = dot_limits._update(home, STORE, key, clear) if key else {}
    return {"ref": ref, "status": "cleared" if cleared and cleared not in saved.get("models", {}) else "stale"}


def refused_models(home):
    key = dot_limits.scope(home)
    row = _row(home, key)
    now = time.time()
    return {
        name: {
            "refused_since": datetime.fromtimestamp(v["since"], UTC).isoformat(),
            "clear_ref": _clear_ref(key, name, v["at"]),
            "age_s": max(0, int(now - v["since"])),
        }
        for name, v in _recent(row, now, DEFAULT_REPROBE_S).items()
        if "since" in v
    }


def refusal(home, key, model, cause):
    """Record the refusal of a turn and return it with the names of models to use."""
    from .asb import model_hidden
    from .catalog import base_rows, cached_models

    observe_refusal(home, key, model, cause)
    if cause.foreign:
        return _refusal(
            cause,
            f"Dot ended the turn for {cause.named}, but it asked for {model}. "
            f"This tells nothing about {model}. Send the work again.",
        )
    row = _row(home, key)
    now = time.time()
    names = _recent_catalog(row, now)
    if not names and isinstance(home, Path):
        names = [r["slug"] for r in base_rows(cached_models(home)) if not model_hidden(r)]
    recent = _recent(row, now, DEFAULT_REPROBE_S)
    alternatives = [
        name
        for name in dict.fromkeys(name for name in names if valid_model(name))
        if name != model and "since" not in recent.get(name, {})
    ]
    accepted = [name for name in alternatives if name in recent]
    label = model if valid_model(model) else "the requested model"
    message = f"Dot refused {label} for this account. Choose a different model."
    if accepted:
        message += " Models accepted recently: " + ", ".join(accepted) + "."
    elif alternatives:
        message += " Catalog alternatives (not yet observed): " + ", ".join(alternatives) + "."
    else:
        message += " Refresh agent_capabilities to check the catalog."
    return _refusal(cause, message)


def _refusal(cause, message):
    result = ModelUnavailableError(
        message,
        method=cause.method,
        rpc_code=cause.rpc_code,
        status_code=cause.status_code,
        codex_error_info=cause.codex_error_info,
    )
    result.asked, result.named, result.proven = cause.asked, cause.named, cause.proven
    return result


def explicit_refusals(home, models, catalog):
    """Snapshot fresh account evidence before a named model can start or clear the observation."""
    key = dot_limits.scope(home)
    row = _row(home, key)
    now = time.time()
    fresh = _recent(row, now)
    refusals = []
    for model in dict.fromkeys(models):
        if "since" in fresh.get(model, {}):
            health = _default_health(row, now, model, catalog, key)
            refusals.append(
                dict(
                    model=model,
                    status="refused",
                    observed_at=health["model_observed_at"],
                    age_s=int(now - fresh[model]["at"]),
                    accepted_alternative=health.get("accepted_alternative"),
                )
            )
    return refusals


def model_observation(home, model):
    now = time.time()
    obs = _recent(_row(home, dot_limits.scope(home)), now, float("inf")).get(model)
    if not obs:
        return dict(status="unverified", age_s=None)
    age = int(now - obs["at"])
    status = "refused" if "since" in obs else "accepted"
    result = dict(status=status, age_s=age, observed_at=datetime.fromtimestamp(obs["at"], UTC).isoformat())
    if age >= TTL_S:
        result.update(status="unverified", last_status=status)
    return result


def worker_catalog(home, rows, *, default=None):
    """The worker policy and account observations behind model discovery."""
    from . import agent_spec as spec_mod
    from .asb import model_hidden
    from .catalog import base_rows, supported_efforts
    from .dots_workers import dot_window, worker_default, worker_efforts
    from .model_aliases import project_aliases

    health = default_health(home, default or spec_mod.DEFAULT_MODEL, rows)
    if default:
        # The operator named this model, so a refusal never selects another one.
        health.update(effective_model=default, effective_reason="configured_default", reprobe_after_s=0)
    refused = refused_models(home)
    rows = base_rows(rows)
    rows, patterns = project_aliases(home, [r for r in rows if not model_hidden(r)])
    models = [
        {
            "model": r["slug"],
            **refused.get(r.get("alias_of") or r["slug"], {}),
            **({"alias_of": r["alias_of"]} if r.get("alias_of") else {}),
            "efforts": worker_efforts(e.lower() for e in supported_efforts(r)),
            "catalog_effort_hint": worker_default(r),
            "max_context_window": (limit := dot_window(r.get("alias_of") or r["slug"], r)),
            **({"context_window": min(r["context_window"], limit)} if type(r.get("context_window")) is int else {}),
            "dots_default_context_window": limit,
            "estimated_effective_at_max": limit * 95 // 100,
        }
        for r in rows
        if isinstance(r, dict) and r.get("slug")
    ]
    return models, patterns, health, refused


def observations(home):
    now = time.time()
    key = dot_limits.scope(home)
    models = _recent(_row(home, key), now, DEFAULT_REPROBE_S)
    result = {}
    for name, value in models.items():
        age = int(now - value["at"])
        status = "refused" if "since" in value else "accepted"
        if age >= TTL_S and status == "accepted":
            continue
        result[name] = dict(
            status=status if age < TTL_S else "unverified",
            observed_at=datetime.fromtimestamp(value["at"], UTC).isoformat(),
            age_s=age,
            expires_in_s=max(0, TTL_S - age),
        )
        if age >= TTL_S:
            result[name].update(last_status=status, clear_ref=_clear_ref(key, name, value["at"]))
    return result
