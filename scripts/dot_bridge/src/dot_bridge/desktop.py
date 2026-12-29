# SPDX-License-Identifier: 0BSD
"""What the ChatGPT Desktop sees in a profile, and the one-command backend switch (`dot_bridge use`).

Measured against the app's bundled codex 0.177.4 (app 26.1209.5187):

- With the bridge as a custom provider, only a top-level `model_catalog_json` populates `model/list`;
  `model_catalog_url` alone leaves the Desktop picker empty ("Custom", "Unknown model ... fallback
  model metadata"). The bridge owns `.dot_bridge/catalog.json` (catalog.py) for this.
- Signed-in mode (`requires_openai_auth = true`) makes the app read the account's Codex usage from
  chatgpt.com unless cg_profile points the Desktop API at the signed-in Dot gateway.
- Own-token mode (`requires_openai_auth = false` plus a provider auth command) is signed-out scope: codex reads usage
  from the provider's `usage_url`, which the gateway serves from Dot quota (`/v1/codex/usage`), so
  `ordinaryUsageAllowed` is null (not false) and Send stays enabled.

Backends: `dots` (the bridge is the default provider, Dot credits) and `codex` (the built-in openai
provider, Codex credits; the provider table is kept so switching back is one command).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .fileio import read_shared
from .catalog import (
    LOCAL_CATALOG_STALE_S,
    ModelCatalog,
    base_rows,
    cached_models,
    catalog_url_exposes_hidden,
    is_managed_catalog,
    local_catalog_path,
    read_local_catalog,
    supported_efforts,
)
from .errors import BridgeError, ValidationError
from .install_mcp import (
    DEFAULT_MODEL_PROVIDER_ENV_KEY,
    DEFAULT_MODEL_PROVIDER_ID,
    DEFAULT_MODEL_PROVIDER_NAME,
    catalog_rows_for_home,
    config_lock,
    public_url,
    switch_default_provider,
    update_codex_provider_config,
)

BACKENDS = ("dots", "codex")
DEFAULT_PORT = 18426


def read_config_strict(home: Path) -> dict[str, Any]:
    import tomllib

    path = Path(home) / "config.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(read_shared(path, encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValidationError(f"Could not parse {path}: {exc}") from exc


def _provider_entry(config: dict[str, Any], pid: str = DEFAULT_MODEL_PROVIDER_ID) -> dict[str, Any]:
    providers = config.get("model_providers")
    entry = providers.get(pid) if isinstance(providers, dict) else None
    return entry if isinstance(entry, dict) else {}


def backend_state(home: Path, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """The profile's backend as config.toml states it. No secret is read or returned."""
    cfg = read_config_strict(home) if config is None else config
    provider = cfg.get("model_provider") or "openai"
    entry = _provider_entry(cfg)
    if provider == DEFAULT_MODEL_PROVIDER_ID:
        backend = "dots"
    elif provider == "openai":
        backend = "codex"
    else:
        backend = "other"
    auth_mode = None
    if backend == "dots":
        auth_mode = "signed_in" if entry.get("requires_openai_auth") else "own_token"
    configured = cfg.get("model_catalog_json")
    catalog = "none" if not configured else ("managed" if is_managed_catalog(home, configured) else "user")
    return {
        "backend": backend,
        "model_provider": provider,
        "auth_mode": auth_mode,
        "provider_configured": bool(entry),
        "usage_url": bool(entry.get("usage_url")),
        "own_token": bool(entry.get("auth") or entry.get("env_key") or entry.get("experimental_bearer_token")),
        "base_url": public_url(entry.get("base_url")),
        "explicit_openai": cfg.get("model_provider") == "openai",
        "local_catalog": catalog,
        "model": cfg.get("model") if isinstance(cfg.get("model"), str) else None,
        "effort": cfg.get("model_reasoning_effort") if isinstance(cfg.get("model_reasoning_effort"), str) else None,
    }


def describe(state: dict[str, Any]) -> str:
    """One line: `dots (own token, usage_url, local catalog)`, `codex`."""
    if state["backend"] != "dots":
        return state["backend"] if state["backend"] == "codex" else f"other ({state['model_provider']})"
    parts = ["own token" if state["auth_mode"] == "own_token" else "signed in"]
    if state["usage_url"]:
        parts.append("usage_url")
    parts.append(
        {"managed": "local catalog", "user": "user catalog", "none": "NO local catalog"}[state["local_catalog"]]
    )
    return f"dots ({', '.join(parts)})"


def _profile_arg(profile: str | None) -> str:
    return f" --profile {profile}" if profile and profile != "explicit-home" else ""


def _cold_catalog_repair(home, state):
    import re

    from .remote_mcp import _quote

    base = re.fullmatch(r"http://127\.0\.0\.1:(\d{1,5})/v1/?", state.get("base_url") or "")
    if not base:
        return "Restore this provider's model list and set model_catalog_json to its file."
    command = f"dot_bridge --codex-home {_quote(str(home))}"
    return f"Run {command} gateway start --port {base[1]}, then {command} use dots."


def catalog_report(
    home: Path, config: dict[str, Any], state: dict[str, Any], *, profile: str | None = None, now: float | None = None
) -> tuple[dict[str, Any], list[str], list[str]]:
    """The Desktop picker's view: is there a catalog file, is it fresh, does it hold the configured model."""
    issues: list[str] = []
    advisories: list[str] = []
    fix = f"dot_bridge use dots{_profile_arg(profile)}"
    configured = config.get("model_catalog_json")
    out: dict[str, Any] = {
        "configured": state["local_catalog"],
        "path": configured if isinstance(configured, str) else None,
    }
    if state["backend"] != "dots":
        if state["local_catalog"] == "managed":
            advisories.append(f"The bridge's model_catalog_json is still set while the backend is {state['backend']}.")
        return out, issues, advisories
    rows = read_local_catalog(Path(configured)) if configured else []
    if not rows and state["local_catalog"] == "user":
        fix = "Restore the catalog at the configured path or select a readable model_catalog_json file."
    elif not rows and not cached_models(home) and not read_local_catalog(local_catalog_path(home)):
        fix = _cold_catalog_repair(home, state)
    if not configured:
        issues.append(
            "The bridge is the default provider but model_catalog_json is not set: the Desktop model picker is empty "
            f'("Custom", no models). Fix: {fix}'
        )
        return out, issues, advisories
    if not rows:
        issues.append(
            f"The catalog file {configured} is missing, unreadable or empty: the Desktop picker is wrong. Fix: {fix}"
        )
        out["models"] = 0
        return out, issues, advisories
    slugs = [str(r["slug"]) for r in rows]
    out["models"] = len(slugs)
    try:
        age = (time.time() if now is None else now) - Path(configured).stat().st_mtime
        out["age_seconds"] = int(age)
    except OSError:
        age = None
    if state["local_catalog"] == "managed":
        if age is not None and age > LOCAL_CATALOG_STALE_S:
            advisories.append(
                f"The local catalog is {int(age // 3600)} h old; the gateway rewrites it while it runs. Start the "
                f"gateway, or run {fix}."
            )
        served = {str(r.get("slug")) for r in base_rows(cached_models(home))}
        missing = sorted(s for s in served - set(slugs) if s)
        if missing:
            out["missing_models"] = missing
            advisories.append(
                f"The local catalog lacks {len(missing)} model(s) Codex last fetched "
                f"({', '.join(missing[:4])}). Run {fix}."
            )
    model = state.get("model")
    if model:
        row = next((r for r in rows if r.get("slug") == model), None)
        out["model_present"] = row is not None
        if row is None:
            issues.append(
                f"The configured model {model!r} is not in the catalog file: the Desktop logs 'Unknown model' and "
                f"uses fallback metadata (wrong context window). Pick a listed model, or run {fix}."
            )
        else:
            out["context_window"] = row.get("context_window")
            efforts = supported_efforts(row)
            out["efforts"] = efforts
            effort = state.get("effort")
            if effort and efforts and effort not in efforts:
                advisories.append(f"model_reasoning_effort {effort!r} is not offered by {model}: {', '.join(efforts)}.")
    return out, issues, advisories


def _exhausted(quota: dict[str, Any] | None) -> tuple[bool, str | None]:
    if not isinstance(quota, dict):
        return False, None
    blocked = quota.get("allowed") is False or quota.get("limit_reached") is True
    reset = None
    for key in ("weekly_window", "five_hour_window"):
        win = quota.get(key)
        if isinstance(win, dict) and win.get("reset_at") and (win.get("used_percent") or 0) >= 100:
            reset = str(win["reset_at"])
    return blocked, reset


def passthrough_status(home: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Check only the gateway recorded for this signed-in Dot home. Never send credentials."""
    from .gateway import _read_record, passthrough_health

    off = {"configured": False, "healthy": False}
    if state.get("auth_mode") != "signed_in":
        return off
    try:
        record = _read_record(home / ".dot_bridge" / "managed.json")
    except BridgeError:
        return off
    if record["settings"].get("usage_passthrough") is not True:
        return off
    port = record["port"]
    root = f"http://127.0.0.1:{port}"
    if state.get("base_url") != root + "/v1":
        return {"configured": True, "healthy": False}
    return {"configured": True, "base": root + "/backend-api", **passthrough_health(port, record["instance"])}


def send_report(
    state: dict[str, Any],
    quota: dict[str, Any] | None,
    *,
    profile: str | None = None,
    passthrough: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Predict Send using the usage source selected at launch."""
    issues: list[str] = []
    advisories: list[str] = []
    blocked, reset = _exhausted(quota)
    until = f" until {reset}" if reset else ""
    fix = f"dot_bridge use dots{_profile_arg(profile)}"
    out: dict[str, Any] = {"codex_account_exhausted": blocked if quota else None}
    if state["backend"] == "dots" and state["auth_mode"] == "signed_in":
        out["send_follows"] = "codex_account"
        if passthrough and passthrough["healthy"]:
            out.update(send_follows="usage_passthrough", send_enabled=not passthrough.get("dot_limited"))
            if not out["send_enabled"]:
                issues.append("The gateway reports a recent Dot quota refusal. Send follows Dot usage.")
            advisories.append(
                "Signed-in Dot usage passthrough is healthy. Launch with cg_profile so Send follows Dot quota."
            )
        elif blocked:
            out["send_enabled"] = False
            issues.append(
                f"Signed-in mode with an exhausted Codex account{until}: the Desktop greys out Send although every "
                f"turn goes to the bridge on Dot credits. Run {fix} for own-token mode and restart the app."
            )
    elif state["backend"] == "dots":
        out["send_follows"] = "usage_url" if state["usage_url"] else "nothing"
        out["send_enabled"] = True
        if not state["usage_url"]:
            advisories.append(f"Own-token mode without usage_url: the Desktop cannot read any usage. Run {fix}.")
    elif state["backend"] == "codex":
        out["send_follows"] = "codex_account"
        if blocked:
            out["send_enabled"] = False
            advisories.append(
                f"The backend is Codex and the Codex account is exhausted{until}: the Desktop greys out Send. "
                f"Switch to Dot credits with {fix} (or cg_profile backend PROFILE dots)."
            )
    return out, issues, advisories


def gateway_policies(home):
    from . import gateway

    root = home / ".dot_bridge"
    result = {}
    for source in ("saved", "active"):
        try:
            if source == "active":
                if not gateway._active(root):
                    result[source] = "inactive"
                    continue
                record = gateway._read_record(root / "managed.json")
                settings = record["settings"]
                mode = record["mode"]
            else:
                settings = gateway._saved_settings(home)
                mode = settings.get("mode", gateway.DEFAULT_MODE)
            if mode == "subagent" or settings.get("allow_codex_credits") is True:
                result[source] = "codex_enabled"
            else:
                gateway.require_dot_settings(settings)
                result[source] = "dot_only"
        except (OSError, BridgeError):
            result[source] = "unknown"
    return result


def doctor_section(
    home: Path, quota: dict[str, Any] | None, *, profile: str | None = None
) -> tuple[dict[str, Any], list[str], list[str]]:
    """`doctor`'s desktop section: backend, catalog file and Send state, with issues and advisories."""
    try:
        config = read_config_strict(home)
    except ValidationError as exc:
        return {"error": str(exc)}, [], []
    state = backend_state(home, config)
    catalog, issues, advisories = catalog_report(home, config, state, profile=profile)
    from .gateway import provider_listener

    listener = provider_listener(home, state.get("base_url"))
    if listener:
        issues.append(listener["error"])
    passthrough = passthrough_status(home, state)
    send, send_issues, send_advice = send_report(state, quota, profile=profile, passthrough=passthrough)
    return (
        {
            **listener,
            "backend": state,
            "summary": describe(state),
            "catalog": catalog,
            "send": send,
            "usage_passthrough": passthrough,
        },
        issues + send_issues,
        advisories + send_advice,
    )


def _gateway_catalog(home: Path, base_url: str, all_models: bool) -> list[dict[str, Any]] | None:
    """The running managed gateway's catalog route, exactly as served; None when it does not answer."""
    import httpx

    from .errors import BridgeError
    from .gateway import managed_request

    try:
        res = managed_request(home, base_url, "/codex/models" + ("/all" if all_models else ""), timeout=30)
        if res.status_code != 200:
            return None
        rows = res.json().get("models")
    except (BridgeError, httpx.HTTPError, OSError, ValueError, AttributeError):
        return None
    return [r for r in rows if isinstance(r, dict) and r.get("slug")] if isinstance(rows, list) else None


def use_backend(
    home: Path,
    target: str,
    *,
    signed_in: bool = False,
    max_models: bool | None = None,
    port: int | None = None,
    dry_run: bool = False,
    profile: str | None = None,
    gateway_fetch: Any = _gateway_catalog,
) -> dict[str, Any]:
    """Switch a profile's backend. Idempotent; every config write is preceded by a timestamped backup.

    dots: the bridge becomes the default provider, the managed catalog file is written (from the running
    gateway's catalog route, else `models_cache.json` advertised the same way) and, unless `signed_in`,
    own-token mode with `usage_url`. codex: the built-in openai provider (Codex credits), the provider
    table kept and the managed catalog setting dropped. A running app applies either only after a restart.
    """
    home = Path(home).expanduser().resolve()
    if target not in (*BACKENDS, "status"):
        raise ValidationError("Expected dots, codex or status.")
    if target == "status":
        config = read_config_strict(home)
        before = backend_state(home, config)
        catalog, issues, advisories = catalog_report(home, config, before, profile=profile)
        from .gateway import provider_listener

        listener = provider_listener(home, before.get("base_url"))
        policies = gateway_policies(home)
        if "unknown" in policies.values():
            issues.append("Unknown gateway credit policy. Run dot_bridge gateway status.")
        elif before["backend"] == "dots" and "codex_enabled" in policies.values():
            issues.append("The gateway allows Codex credits. Check dot_bridge gateway status before using Dot clients.")
        if listener:
            issues.append(listener["error"])
        return {
            **listener,
            "codex_home": str(home),
            "backend": before,
            "gateway_credit_policy": policies,
            **({"status": "partial"} if issues else {}),
            "summary": describe(before),
            "usage_passthrough": passthrough_status(home, before),
            "catalog": catalog,
            "issues": issues,
            "advisories": advisories,
        }
    from contextlib import nullcontext

    with nullcontext() if dry_run else config_lock(home):
        from .gateway import _active, _read_record, _saved_settings, provider_port

        managed_port = port
        if target == "dots" and port is None:
            from urllib.parse import urlsplit

            entry = _provider_entry(read_config_strict(home))
            if base := entry.get("base_url"):
                endpoint = urlsplit(base)
                if endpoint.hostname == "127.0.0.1" and endpoint.scheme == "http" and endpoint.path == "/v1":
                    managed_port = endpoint.port
            else:
                managed_port = port = _saved_settings(home).get("port", DEFAULT_PORT)

        move = (
            provider_port(home, managed_port, dry_run=dry_run, max_models=max_models)
            if target == "dots" and managed_port is not None
            else nullcontext(False)
        )
        with move as moved:
            result = _switch_backend(home, target, signed_in, max_models, port, dry_run, gateway_fetch)
            result["gateway_settings_changed"] = moved
            result["changed"] |= moved
            result["restart_required"] |= moved and not dry_run
            if target == "dots" and managed_port is not None and max_models is not None and not dry_run:
                root = home / ".dot_bridge"
                if _active(root) and _read_record(root / "managed.json")["settings"]["expose_max_models"] != max_models:
                    result["gateway_restart_required"] = result["restart_required"] = True
            return result


def _switch_backend(
    home: Path,
    target: str,
    signed_in: bool,
    max_models: bool | None,
    port: int | None,
    dry_run: bool,
    gateway_fetch: Any,
) -> dict[str, Any]:
    config = read_config_strict(home)
    before = backend_state(home, config)
    planned = {}
    if target == "codex":
        res = switch_default_provider(home, "openai", drop_managed_catalog=True, dry_run=dry_run, _plan=planned)
        changes = [res]
    else:
        entry = _provider_entry(config)
        if port is not None:
            base_url = f"http://127.0.0.1:{int(port)}/v1"
        else:
            base_url = str(entry.get("base_url") or f"http://127.0.0.1:{DEFAULT_PORT}/v1")
        all_models = catalog_url_exposes_hidden(entry)
        catalog_url = entry.get("model_catalog_url") if port is None else None
        from .gateway import _saved_settings, advertise_options, require_dot_settings

        require_dot_settings(_saved_settings(home))
        models = gateway_fetch(home, base_url, all_models) if gateway_fetch and not dry_run else None
        source = "gateway" if models else "models_cache"
        if not models and not cached_models(home):
            models = read_local_catalog(local_catalog_path(home))
            source = "local_catalog"
        if models:
            options = advertise_options(home)
            if max_models is not None:
                options["max_aliases"] = max_models
            models = ModelCatalog.advertise(models, expose_hidden=all_models, home=home, **options)
        else:
            models = catalog_rows_for_home(home, all_models, max_models=max_models)
            if not models:
                source = "none"
        bearer = (
            entry.get("experimental_bearer_token") if isinstance(entry.get("experimental_bearer_token"), str) else None
        )
        res = update_codex_provider_config(
            home,
            name=str(
                entry.get("name") if entry.get("name") not in (None, "", "Dot Bridge") else DEFAULT_MODEL_PROVIDER_NAME
            ),
            base_url=base_url,
            model_catalog_url=(catalog_url.removesuffix("/all") if all_models and catalog_url else catalog_url),
            env_key=None if bearer else str(entry.get("env_key") or DEFAULT_MODEL_PROVIDER_ENV_KEY),
            bearer_token=bearer,
            requires_openai_auth=signed_in,
            supports_websockets=bool(entry.get("supports_websockets")),
            expose_hidden_models=all_models,
            catalog_models=models or None,
            _plan=planned,
            set_default=True,
            dry_run=dry_run,
        )
        res["local_catalog"]["source"] = source
        # setup-profile schedules its own background work after the local pass.
        if gateway_fetch and not dry_run and source == "none" and before["local_catalog"] != "user":
            from urllib.parse import urlsplit

            from .install_mcp import _account_setup

            endpoint = urlsplit(base_url)
            if endpoint.hostname == "127.0.0.1" and endpoint.port:
                res["local_catalog"]["note"] = _account_setup(
                    home, endpoint.port, advertise_options(home)["max_aliases"], background=False, catalog_pending=True
                )
            res.update(
                status="partial",
                warning="The model catalog is still unavailable. " + _cold_catalog_repair(home, backend_state(home)),
            )
        changes = [res]
    after = backend_state(home, planned) if dry_run else backend_state(home)
    changed = any(c.get("changed") for c in changes)
    out: dict[str, Any] = {
        "codex_home": str(home),
        "target": target,
        "changed": changed,
        "dry_run": dry_run,
        "before": describe(before),
        "after": describe(after),
        "backend": after,
        "changes": changes,
        "restart_required": changed and not dry_run,
    }
    for change in changes:
        if change.get("status") == "partial":
            out.update(status="partial", warning=change["warning"])
    if target == "dots" and signed_in:
        out["advisory"] = "Send follows Codex usage. Desktop API passthrough is experimental and disabled by default."
    return out


def gateway_backend(home: Path) -> str | None:
    """`dots`, `codex` or `other` for gateway status; None when config.toml cannot be read."""
    try:
        return backend_state(home)["backend"]
    except (BridgeError, OSError):
        return None
