# SPDX-License-Identifier: 0BSD
"""Recent Dot worker outcomes scoped to the submitting account and model."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from pathlib import Path

from . import dot_limits
from .errors import ModelUnavailableError

STORE = "worker-model-health"
TTL_S = 3600


def valid_model(model):
    return isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", model)


def _recent(row, now):
    models = row.get("models") if isinstance(row, dict) else None
    if not isinstance(models, dict):
        return {}
    return {
        name: value
        for name, value in models.items()
        if valid_model(name)
        and isinstance(value, dict)
        and type(at := value.get("at")) in (int, float)
        and now - TTL_S < at <= now
        and type(since := value.get("since", at)) in (int, float)
        and 0 <= since <= at
    }


def observe(home, key, model, *, accepted):
    if not key or not valid_model(model):
        return
    now = time.time()

    def change(row):
        # Writers can obtain the file lock in the reverse of observation order.
        models = _recent(row, max(now, time.time()))
        prior = models.get(model, {})
        if prior.get("at", 0) > now:
            return row
        if accepted:
            models[model] = {"at": now}
        else:
            models[model] = {"at": now, "since": prior.get("since", now)}
        return dict(row if isinstance(row, dict) else {}, models=models)

    dot_limits._update(home, STORE, key, change)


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


def refused_models(home):
    row = _row(home, dot_limits.scope(home))
    now = time.time()
    return {
        name: {
            "refused_since": datetime.fromtimestamp(v["since"], UTC).isoformat(),
            "age_s": max(0, int(now - v["since"])),
        }
        for name, v in _recent(row, now).items()
        if "since" in v
    }


def refusal(home, key, model, cause):
    from .asb import model_hidden
    from .catalog import base_rows, cached_models

    row = _row(home, key)
    now = time.time()
    names = row.get("catalog")
    at = row.get("catalog_at")
    if not isinstance(names, list) or type(at) not in (int, float) or not 0 <= now - at < TTL_S:
        names = []
    if not names and isinstance(home, Path):
        names = [r["slug"] for r in base_rows(cached_models(home)) if not model_hidden(r)]
    recent = _recent(row, now)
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
    return ModelUnavailableError(
        message,
        method=cause.method,
        rpc_code=cause.rpc_code,
        status_code=cause.status_code,
        codex_error_info=cause.codex_error_info,
    )
