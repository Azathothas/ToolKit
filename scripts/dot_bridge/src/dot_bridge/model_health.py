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
from .agent_spec import DEFAULT_MODEL
from .errors import BridgeError, ModelUnavailableError, PolicyRefusal

STORE = "worker-model-health"
TTL_S = 3600
# After this interval the next omitted-model submission tries the configured model again.
DEFAULT_REPROBE_S = 6 * TTL_S
# Any other refused model stays refused until a check or a named call succeeds. Without a newer
# observation the record ends after this time.
KEEP_S = 30 * 86400
# How long the reports name a model that the service takes again.
NOTICE_S = 7 * 86400
# Hours since the first refusal, and the hours to wait before the next check from then on.
CHECK_PAUSES_H = ((10, 12), (4, 6), (1, 3), (0, 1))
CHECK_LIMIT_S = 120
# A model that works is noted once in this time, not with a disk write for each answer.
SAME_S = 60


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


def _kept(row, now):
    """The records that a write keeps: recent observations, refusals and returns."""
    return {
        name: value
        for name, value in _recent(row, now, KEEP_S).items()
        if now - value["at"] < DEFAULT_REPROBE_S
        or "since" in value
        or now - (_seconds(value, "returned") or 0) < NOTICE_S
    }


def _refusals(row, now):
    """Refused models. The next omitted spawn retries the built-in default itself, so its refusal ends."""
    return {
        name: value
        for name, value in _recent(row, now, KEEP_S).items()
        if "since" in value and (name != DEFAULT_MODEL or now - value["at"] < DEFAULT_REPROBE_S)
    }


def _seconds(value, field):
    found = value.get(field)
    return found if type(found) in (int, float) else None


def _last_check(value, now):
    """(time, outcome) of the last check after the refusal on record, or (0, None)."""
    check = value.get("check")
    at = _seconds(check, "at") if isinstance(check, dict) else None
    if at is None or not value["at"] <= at <= now:
        return 0, None
    outcome = check.get("outcome")
    return at, "unknown" if outcome == "running" and now - at > CHECK_LIMIT_S else outcome


def _next_check(value, now):
    last = max(value["at"], _last_check(value, now)[0])
    age = (last - value["since"]) / 3600
    return last + 3600 * next(pause for start, pause in CHECK_PAUSES_H if age >= start)


def _due(row, names, now):
    """The refused model that has waited longest for its check. A model outside the catalog has none."""
    due = {
        name: _next_check(value, now)
        for name, value in _refusals(row, now).items()
        if name != DEFAULT_MODEL and (not names or name in names)
    }
    due = {name: at for name, at in due.items() if at <= now}
    return min(due, key=due.get, default=None)


def due_check(home):
    now = time.time()
    row = _row(home, dot_limits.scope(home))
    return _due(row, _names(home, row, now), now)


def claim_check(home):
    """Reserve the due check for this process, or None. The pause also counts from a check that proved nothing."""
    key = dot_limits.scope(home)
    if not key:
        return None
    now = time.time()
    claimed = None

    def claim(row):
        nonlocal claimed
        claimed = _due(row, _names(home, row, now), now)
        if claimed is None:
            return row
        value = dict(row["models"][claimed], check={"at": now, "outcome": "running"})
        return dict(row, models={**row["models"], claimed: value})

    saved = dot_limits._update(home, STORE, key, claim).get("models", {}).get(claimed, {})
    return claimed if saved.get("check", {}).get("at") == now else None


def note_check(home, model, outcome):
    """Keep the outcome of a check that neither proved a refusal nor a return. None: it never started."""

    def note(row):
        value = (row.get("models") or {}).get(model)
        if not isinstance(value, dict) or not isinstance(value.get("check"), dict):
            return row
        value = dict(value, check=dict(value["check"], outcome=outcome)) if outcome else dict(value)
        if not outcome:
            del value["check"]
        return dict(row, models={**row["models"], model: value})

    if key := dot_limits.scope(home):
        dot_limits._update(home, STORE, key, note)


def observe(home, key, model, *, accepted):
    if not key or not valid_model(model):
        return
    now = time.time()

    def change(row):
        # Writers can obtain the file lock in the reverse of observation order.
        models = _kept(row, max(now, time.time()))
        prior = models.get(model, {})
        if prior.get("at", 0) > now:
            return row
        if accepted and now - prior.get("at", 0) < SAME_S and not {"since", "check"} & prior.keys():
            return row
        if accepted:
            returned = now if "since" in prior else prior.get("returned")
            models[model] = {"at": now, **({"returned": returned} if returned else {})}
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


def _names(home, row, now):
    """Visible catalog models: the last live catalog of the account, else the cache of the profile."""
    from .asb import model_hidden
    from .catalog import base_rows, cached_models

    names = _recent_catalog(row, now)
    if not names and isinstance(home, Path):
        names = [r["slug"] for r in base_rows(cached_models(home)) if not model_hidden(r)]
    return names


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
        now = time.time()
        if model in (refused := _refusals(account, now)):
            raise RecordedModelRefusal(model, _iso(refused[model]["at"]))
        health = _default_health(account, now, model, catalog, key)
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
    except PolicyRefusal:
        raise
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
    refused = _refusals(row, now)
    if on_refusal or "since" in observation:
        others = [m for m in catalog if m != model]
        blocked = [m for m in others if m in refused]
        if len(blocked) == len(others):
            # The service refused each of them at some time. Then an old refusal must not block for good.
            blocked = [m for m in others if "since" in history.get(m, {})]
        result["refused_alternatives"] = blocked
        result["catalog_alternatives"] = [m for m in others if m not in blocked]
    effective = model
    if accepted:
        same = [m for m in catalog if m != model and model_class(m) == model_class(model)]
        alt = max(accepted, key=lambda m: (m in same, history[m]["at"]))
        result["accepted_alternative"] = alt
        if "since" in last:
            # The order of alternatives(): an untried model of the class precedes an accepted one of another class.
            untried = [m for m in same if m not in history and m not in refused]
            effective = untried[0] if untried and alt not in same else alt
            result["clear_ref"] = _clear_ref(key, model, last["at"])
    if effective == model and "since" in observation:
        # No alternative has run yet. Name the one that a spawn tries first.
        effective = next(iter(alternatives(result, {}, model)[0]), model)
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
        for name, obs in _recent(row, time.time(), KEEP_S).items():
            if "since" in obs and _clear_ref(key, name, obs["at"]) == ref:
                cleared = name
                return dict(row, models={m: v for m, v in row["models"].items() if m != name})
        return row

    saved = dot_limits._update(home, STORE, key, clear) if key else {}
    return {"ref": ref, "status": "cleared" if cleared and cleared not in saved.get("models", {}) else "stale"}


def refused_models(home):
    key = dot_limits.scope(home)
    now = time.time()
    refused = {}
    for name, value in _refusals(_row(home, key), now).items():
        refused[name] = {
            "refused_since": _iso(value["since"]),
            "clear_ref": _clear_ref(key, name, value["at"]),
            "age_s": max(0, int(now - value["since"])),
            "last_refused_at": _iso(value["at"]),
        }
        if name != DEFAULT_MODEL:
            refused[name]["next_check_at"] = _iso(_next_check(value, now))
            if outcome := _last_check(value, now)[1]:
                refused[name]["last_check"] = outcome
    return refused


def refused_last(home, rows, name=lambda row: row):
    """The same rows, with the models at the end that the service refuses for Dot workers now."""
    refused = refused_models(home)
    return sorted(rows, key=lambda row: name(row) in refused)


def returned_models(home):
    """Models that the service takes again after a refusal, with the time of the first success."""
    now = time.time()
    rows = _recent(_row(home, dot_limits.scope(home)), now, KEEP_S)
    return {
        name: _iso(at)
        for name, value in rows.items()
        if name != DEFAULT_MODEL and "since" not in value and (at := _seconds(value, "returned"))
        if 0 <= now - at < NOTICE_S
    }


def _iso(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


def overview(home):
    """The records about models for Dot workers. Reads local files only."""
    return {"default": DEFAULT_MODEL, "refused": refused_models(home), "returned": returned_models(home)}


def notices(view):
    """`overview` as sentences for the operator."""
    lines = []
    for name, at in view["returned"].items():
        lines.append(
            f"The service takes {name} for Dot workers again since {at[:16]}Z. The default stays {view['default']}. "
            f"Name the model, or use mcp --default-model {name}."
        )
    for name, row in view["refused"].items():
        line = f"The service refuses {name} for Dot workers of this account since {row['refused_since'][:16]}Z."
        if at := row.get("next_check_at"):
            line += (
                f" From {at[:16]}Z on, bridge_capabilities(refresh=true) or doctor --live checks it once. "
                f"To check now, run dot_bridge dot-worker probe --model {name}."
            )
        lines.append(line)
    return lines


def refusal(home, key, model, cause):
    """Record the refusal of a turn and return it with the names of models to use."""
    observe_refusal(home, key, model, cause)
    if cause.foreign:
        return _refusal(
            cause,
            f"Dot ended the turn for {cause.named}, but it asked for {model}. "
            f"This tells nothing about {model}. Send the work again.",
        )
    row = _row(home, key)
    now = time.time()
    recent = _recent(row, now, DEFAULT_REPROBE_S)
    refused = _refusals(row, now)
    alternatives = [
        name
        for name in dict.fromkeys(name for name in _names(home, row, now) if valid_model(name))
        if name != model and name not in refused
    ]
    accepted = [name for name in alternatives if name in recent]
    label = model if valid_model(model) else "the requested model"
    use = working_model(row, now, model, key)
    message = (
        f"Dot refused {label} for this account. The catalog can list a model that the service does not take for "
        "Dot workers. " + (f"Use {use}." if use else "Choose a different model.")
    )
    if accepted:
        message += " Models accepted recently: " + ", ".join(accepted) + "."
    elif alternatives:
        message += " Catalog alternatives (not yet observed): " + ", ".join(alternatives) + "."
    else:
        message += " Refresh bridge_capabilities to check the catalog."
    return _refusal(cause, message)


def working_model(row, now, model, key):
    """The model that a spawn without a model takes, unless that is `model` itself."""
    use = _default_health(row, now, DEFAULT_MODEL, [], key)["effective_model"]
    return use if use != model and use not in _refusals(row, now) else None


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
    """Snapshot the account evidence before a named model can start or clear the observation."""
    key = dot_limits.scope(home)
    row = _row(home, key)
    now = time.time()
    refused = _refusals(row, now)
    refusals = []
    for model in dict.fromkeys(models):
        if model in refused:
            health = _default_health(row, now, model, catalog, key)
            refusals.append(
                dict(
                    model=model,
                    status="refused",
                    observed_at=_iso(refused[model]["at"]),
                    age_s=int(now - refused[model]["at"]),
                    accepted_alternative=health.get("accepted_alternative"),
                    use=working_model(row, now, model, key),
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
    from .asb import model_hidden
    from .catalog import base_rows, supported_efforts
    from .dots_workers import dot_window, worker_default, worker_efforts
    from .model_aliases import project_aliases

    health = default_health(home, default or DEFAULT_MODEL, rows)
    if default:
        # The operator named this model, so a refusal never selects another one.
        health.update(effective_model=default, effective_reason="configured_default", reprobe_after_s=0)
    refused = refused_models(home)
    recent = _recent(_row(home, dot_limits.scope(home)), time.time(), DEFAULT_REPROBE_S)
    taken = {m for m, v in recent.items() if "since" not in v} | set(returned_models(home))
    rows = base_rows(rows)
    rows = [r for r in rows if not model_hidden(r)]
    rows, patterns = project_aliases(home, rows, builtin_rows=rows, default=default)
    models = [
        {
            "model": r["slug"],
            # The catalog lists a model. That alone does not say that the service takes it for Dot workers.
            "worker_status": "refused" if source in refused else "taken" if source in taken else "untested",
            **refused.get(source, {}),
            **({"alias_of": r["alias_of"]} if r.get("alias_of") else {}),
            "efforts": worker_efforts(e.lower() for e in supported_efforts(r)),
            "catalog_effort_hint": worker_default(r),
            "max_context_window": (limit := dot_window(r.get("alias_of") or r["slug"], r)),
            **({"context_window": min(r["context_window"], limit)} if type(r.get("context_window")) is int else {}),
            "dots_default_context_window": limit,
            "estimated_effective_at_max": limit * 95 // 100,
        }
        for r in rows
        if isinstance(r, dict) and r.get("slug") and (source := r.get("alias_of") or r["slug"])
    ]
    models.sort(key=lambda row: row["worker_status"] == "refused")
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
