# SPDX-License-Identifier: 0BSD
"""A profile owns a loopback `dot_bridge serve` via a process-held lease and a stop file.

The managed child is `python -P -m dot_bridge.gateway --codex-home H --instance I -- <serve argv>`.
It holds `.dot_bridge/gateway.owner` for its whole life and runs the ordinary `serve`
command in-process, so every serve flag has one implementation. Settings reach the child
as explicit flags built by `serve_argv`, plus the validated `ENV_OVERRIDES` (versions,
URLs, worker spares and sub-agent policy that `serve` reads from the environment). Every
other inherited DOT_BRIDGE_* variable (an inherited token above all) is scrubbed, and every
override in force is recorded in the settings and reported by status.

On Windows the child leaves the caller's job object (CREATE_BREAKAWAY_FROM_JOB, as
cg_profile launches the app), so closing the IDE terminal that ran `gateway start` does not
end it; a job that forbids breakaway is reported as `job_breakaway: false`.
"""

import argparse
import csv
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .windows_console import BACKGROUND, NO_WINDOW
from .clean_stop import STOP_TIMEOUT_SECONDS, clean_stop  # noqa: F401 - callers use it from here
from .profile_paths import private_opener
from .profile_locks import FileLock
from . import __version__
from .analytics import _ensure_private_dir
from .asb import DEFAULT_TURN_TIMEOUT_S, MIN_MODEL_CONTEXT_WINDOW, known_efforts
from .auth import load_refresh_report
from . import credit_order
from .credits import GATEWAY_OPT_IN_KEY, billing_of, refuse_codex_fallback, require_codex_credits
from .gateway_client import _valid_proof, verified_connection
from .errors import AuthError, BridgeError, ValidationError
from .pool_credits import NO_LIMIT, codex_account, daily_limit
from .fileio import atomic_replace, atomic_write_text, read_shared, read_shared_bytes
from .registry import process as bridge_env
from .runtime_env import locate_refresh_codex, terminate_process_tree, version_advisories, windows_start

GATEWAY_PLANES = ("worker", "room", "subagent")
DEPRECATED_MODES = {"dots-only": "room"}
# Dot credits (credits.py): worker is the default; subagent (Codex credits) needs allow_codex_credits and is
# never a fallback.
DEFAULT_MODE = "worker"
DEFAULT_CONFIRM_WAIT = 8.0
# Without a reset time from the service the bridge checks 10, 30 and 70 minutes after the first refusal.
# The default includes the third check.
DEFAULT_LIMIT_WAIT = 4500.0
MAX_LIMIT_WAIT = 86400.0
WORKER_TIMEOUT_LIMITS_S = (60.0, 7 * 86400.0)
FALLBACK_PLANES = ("none", "room")
DEFAULT_FALLBACK = "none"
DEFAULT_MAX_BODY_MIB = 64
MAX_BODY_MIB_LIMITS = (1, 256)
DEFAULT_RATE_LIMIT_PER_MINUTE = 600
RATE_LIMIT_LIMITS = (1, 6000)
PORT_LIMITS = (1024, 65535)
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_INSTANCE_RE = re.compile(r"^[0-9a-f]{32}$")
RECORD_VERSION = 3
START_TIMEOUT_SECONDS = 20.0
UPDATE_IDLE_SECONDS = 5.0
STARTUP_STOP_GRACE_SECONDS = 3.0
CHILD_LOG_KEEP = 3
# The choices of `serve --worker-strategy` / `--worker-environment`, and worker_plane's limits
# (a test holds them equal to the serve parser and to worker_plane).
WORKER_STRATEGIES = ("prewarm_orbit", "fork", "fork_full", "direct_source", "worker_tool_create")
WORKER_ENVIRONMENTS = ("none", "managed", "pc_readonly")
WORKER_SUBAGENT_POLICIES = ("client", "worker")
WORKER_MAX_LIMITS = (1, 64)
WORKER_SPARES_LIMITS = (0, 4)
_SEMVER_RE = re.compile(r"^\d{1,6}\.\d{1,6}\.\d{1,6}(?:\.\d{1,6})?$")

# Environment variables a managed gateway honours, each translated into one explicit setting.
ENV_TRANSLATIONS = {
    "DOT_BRIDGE_MODEL": "default_model",
    "DOT_BRIDGE_CONTEXT_WINDOW": "default_context_window",
    "DOT_BRIDGE_CODEX_BIN": "codex_bin",
}
# Settings `serve` reads only from its environment: setting name -> the variable the child
# gets. Each is validated, taken from an explicit option first and the caller's environment
# second, recorded in the settings (a change is a settings mismatch) and listed by status.
# Nothing secret is here; DOT_BRIDGE_HTTP_TOKEN and every other DOT_BRIDGE_* stay scrubbed.
ENV_OVERRIDES = {
    "codex_cli_version": "DOT_BRIDGE_CODEX_CLI_VERSION",
    "desktop_version": "DOT_BRIDGE_CODEX_DESKTOP_VERSION",
    "client_version": "DOT_BRIDGE_OAI_CLIENT_VERSION",
    "base_url": "DOT_BRIDGE_BASE_URL",
    "asb_url": "DOT_BRIDGE_ASB_URL",
    "address_family": "DOT_BRIDGE_ADDRESS_FAMILY",
    "log_level": "DOT_BRIDGE_LOG_LEVEL",
    "diagnostic_log_file": "DOT_BRIDGE_LOG_FILE",
    "worker_spares": "DOT_BRIDGE_WORKER_SPARES",
    "worker_subagents": "DOT_BRIDGE_WORKER_SUBAGENTS",
}


@dataclass(frozen=True)
class GatewaySettings:
    """Validated managed-gateway settings. `codex_bin` is launch environment, not a serve flag."""

    mode: str
    port: int
    fallback: str = DEFAULT_FALLBACK
    max_body_mib: int = DEFAULT_MAX_BODY_MIB
    rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE
    default_model: str | None = None
    default_effort: str | None = None
    default_context_window: int | str | None = None
    codex_bin: str | None = None
    worker_strategy: tuple[str, ...] | None = None
    worker_max: int | None = None
    worker_environment: str | None = None
    expose_cloud_models: bool = False
    codex_cli_version: str | None = None
    desktop_version: str | None = None
    client_version: str | None = None
    base_url: str | None = None
    asb_url: str | None = None
    worker_spares: int | None = None
    worker_subagents: str | None = None
    # Operator opt-in for mode subagent (Codex credits); passed to serve as --allow-codex-credits.
    allow_codex_credits: bool = False
    codex_cap: str | None = None
    credits: str | None = None
    credits_for: tuple[str, ...] = ()
    usage_passthrough: bool = False
    expose_max_models: bool = True
    idle_refresh_days: int = 0
    confirm_wait_seconds: float = DEFAULT_CONFIRM_WAIT
    limit_wait_s: float = DEFAULT_LIMIT_WAIT
    worker_turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S
    log_model_names: tuple[str, ...] = ()
    dot_pool: str | None = None
    codex_models: tuple[str, ...] = ()
    codex_fallback_model: str | None = None
    codex_daily_limit: int | None = None  # Only a number that the user sets.
    codex_accounts: tuple[str, ...] = ()  # Digests of the accounts whose Codex credits somebody allowed.
    address_family: str | None = None
    log_level: str | None = None
    diagnostic_log_file: str | None = None

    def serve_settings(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("codex_bin")
        for key in ("address_family", "log_level", "diagnostic_log_file"):
            if out[key] is None:
                out.pop(key)
        if self.codex_cap is None:
            out.pop("codex_cap")
        if self.credits is None:
            out.pop("credits")
        if self.credits_for:
            out["credits_for"] = list(self.credits_for)
        else:
            out.pop("credits_for")
        if not self.codex_fallback_model:
            out.pop("codex_fallback_model")
            out["codex_daily_limit"] = None
        if out["codex_daily_limit"] is None:
            out.pop("codex_daily_limit")
        if self.codex_accounts:
            out["codex_accounts"] = list(self.codex_accounts)
        else:
            out.pop("codex_accounts")
        if self.codex_models:
            out["codex_models"] = list(self.codex_models)
        else:
            out.pop("codex_models")
        if self.dot_pool is None:
            out.pop("dot_pool")
        if self.limit_wait_s == DEFAULT_LIMIT_WAIT:
            out.pop("limit_wait_s")
        if self.log_model_names:
            out["log_model_names"] = list(self.log_model_names)
        else:
            out.pop("log_model_names")
        if out["worker_strategy"] is not None:
            out["worker_strategy"] = list(out["worker_strategy"])
        return out

    def overrides(self) -> dict[str, str]:
        """The child's environment overrides: canonical variable -> value, only those set."""
        return {var: str(getattr(self, name)) for name, var in ENV_OVERRIDES.items() if getattr(self, name) is not None}


_SETTING_DEFAULTS = {
    f.name: f.default
    for f in fields(GatewaySettings)
    if f.name
    not in (
        "mode",
        "port",
        "codex_bin",
        "credits",
        "credits_for",
        "codex_cap",
        "log_model_names",
        "limit_wait_s",
        "dot_pool",
        "codex_models",
        "codex_fallback_model",
        "codex_daily_limit",
        "codex_accounts",
        "address_family",
        "log_level",
        "diagnostic_log_file",
    )
}


def _int_setting(name: str, value: Any, limits: tuple[int, int]) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"Gateway {name} must be an integer from {limits[0]} to {limits[1]}.")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or not limits[0] <= value <= limits[1]:
        raise ValidationError(f"Gateway {name} must be an integer from {limits[0]} to {limits[1]}.")
    return value


def _version_setting(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _SEMVER_RE.match(value.strip()):
        raise ValidationError(f"Gateway {name} must be a dotted version such as 0.177.4.")
    return value.strip()


def _url_setting(name: str, value: Any) -> str:
    """https://host[:port][/path], or http only to a loopback host. No credentials, query or fragment."""
    text = value.strip() if isinstance(value, str) else ""
    parts = urllib.parse.urlsplit(text) if text and len(text) <= 512 else None
    host = (parts.hostname or "") if parts else ""
    loopback = host == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass  # a name, not an address
    if (
        parts is None
        or not host
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or any(c.isspace() for c in text)
        or not (parts.scheme == "https" or (parts.scheme == "http" and loopback))
    ):
        raise ValidationError(
            f"Gateway {name} must be an https URL (http only for a loopback host), without credentials or a query."
        )
    return text.rstrip("/")


def _choice_setting(name: str, value: Any, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ValidationError(f"Gateway {name} must be one of {', '.join(choices)}.")
    return value


def gateway_settings(
    mode: str | None,
    port: Any,
    *,
    fallback: str | None = None,
    max_body_mib: Any = None,
    rate_limit_per_minute: Any = None,
    default_model: str | None = None,
    default_effort: str | None = None,
    default_context_window: Any = None,
    codex_bin: str | None = None,
    worker_strategy: Any = None,
    worker_max: Any = None,
    worker_environment: str | None = None,
    expose_cloud_models: Any = None,
    log_model_names: Any = None,
    dot_pool: str | None = None,
    codex_models=(),
    codex_fallback_model=None,
    codex_daily_limit=None,
    codex_accounts=(),
    usage_passthrough: bool = False,
    expose_max_models: bool = True,
    codex_cli_version: str | None = None,
    desktop_version: str | None = None,
    client_version: str | None = None,
    base_url: str | None = None,
    asb_url: str | None = None,
    address_family: str | None = None,
    log_level: str | None = None,
    diagnostic_log_file: str | None = None,
    worker_spares: Any = None,
    worker_subagents: str | None = None,
    credits: str | None = None,
    credits_for=None,
    codex_cap=None,
    allow_codex_credits: Any = None,
    idle_refresh_days: int | None = None,
    confirm_wait_seconds: float | None = None,
    limit_wait_s: float | None = None,
    worker_turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    environ: Mapping[str, str] | None = None,
) -> tuple[GatewaySettings, list[str]]:
    """Validate settings, filling unset ones from ENV_TRANSLATIONS and ENV_OVERRIDES.

    Returns (settings, deprecations)."""
    notes: list[str] = []
    mode = DEFAULT_MODE if mode is None else mode
    if mode in DEPRECATED_MODES:
        notes.append(f"Gateway mode {mode!r} is deprecated; use {DEPRECATED_MODES[mode]!r}.")
        mode = DEPRECATED_MODES[mode]
    if mode not in GATEWAY_PLANES:
        raise ValidationError(f"Gateway mode must be one of {', '.join(GATEWAY_PLANES)}.")
    if allow_codex_credits is not None and not isinstance(allow_codex_credits, bool):
        raise ValidationError(f"Gateway {GATEWAY_OPT_IN_KEY} must be true or false.")
    credit_order.cap_value(codex_cap)
    orders = credit_order.parse(credits, credits_for, allow_codex_credits)
    if codex_cap is not None and not orders:
        raise ValidationError("Use --codex-cap with --credit-order or --credits-for.")
    if orders and (codex_models or codex_fallback_model):
        raise ValidationError(
            "Choose one way to pay. One gateway cannot use both. Leave out --credit-order and --credits-for, or take the "
            "pool models away with gateway configure --no-codex-models --no-codex-fallback."
        )
    if billing_of(mode) == "codex":
        require_codex_credits(
            bool(allow_codex_credits),
            f"Gateway mode {mode!r}",
            opt_in=f"gateway key {GATEWAY_OPT_IN_KEY}: true or the original gateway command with --allow-codex-credits",
        )
    port = _int_setting("port", port, PORT_LIMITS)
    if idle_refresh_days is not None and (type(idle_refresh_days) is not int or idle_refresh_days < 0):
        raise ValidationError("Gateway idle_refresh_days must be a positive whole number of days or 0 for off.")
    env = bridge_env if environ is None else environ
    explicit = dict(default_model=default_model, default_context_window=default_context_window, codex_bin=codex_bin)
    for var, name in ENV_TRANSLATIONS.items():
        raw = (env.get(var) or "").strip()
        if explicit[name] is None and raw:
            explicit[name] = raw
    fallback = DEFAULT_FALLBACK if fallback is None else fallback
    refuse_codex_fallback(fallback, "Gateway fallback")
    if fallback not in FALLBACK_PLANES:
        raise ValidationError(f"Gateway fallback must be one of {', '.join(FALLBACK_PLANES)}.")
    if fallback == mode:
        raise ValidationError("Gateway fallback must differ from its mode.")
    if not isinstance(codex_models, (list, tuple)) or any(
        not isinstance(m, str) or not _MODEL_RE.fullmatch(m) for m in codex_models
    ):
        raise ValidationError("Use one model slug per --codex-model.")
    if codex_fallback_model is not None and (
        not isinstance(codex_fallback_model, str) or not _MODEL_RE.fullmatch(codex_fallback_model)
    ):
        raise ValidationError("Use one model slug for --codex-fallback-model.")
    if codex_daily_limit is not None and (
        not codex_fallback_model or type(codex_daily_limit) is not int or codex_daily_limit < 0
    ):
        raise ValidationError("Use --codex-daily-limit N (0 or more) with --codex-fallback-model.")
    if (codex_models or codex_fallback_model) and not (dot_pool and allow_codex_credits):
        raise ValidationError("Pool models require --dot-pool and --allow-codex-credits.")
    if dot_pool is not None:
        from .profiles import validate_pool_name

        validate_pool_name(dot_pool)
        if (
            mode != "worker"
            or fallback != "none"
            or usage_passthrough
            or (allow_codex_credits and not (orders or codex_models or codex_fallback_model))
        ):
            raise ValidationError(
                "Dot pools require worker mode, fallback none and no usage passthrough. Codex credits need a credit "
                "order, --codex-model or --codex-fallback-model."
            )
    body = (
        DEFAULT_MAX_BODY_MIB if max_body_mib is None else _int_setting("maxBodyMiB", max_body_mib, MAX_BODY_MIB_LIMITS)
    )
    rate = (
        DEFAULT_RATE_LIMIT_PER_MINUTE
        if rate_limit_per_minute is None
        else _int_setting("rateLimitPerMinute", rate_limit_per_minute, RATE_LIMIT_LIMITS)
    )
    model = explicit["default_model"]
    if model is not None and (not isinstance(model, str) or not _MODEL_RE.match(model)):
        raise ValidationError("Gateway defaultModel must be a model slug (letters, digits, . _ : / -).")
    efforts = known_efforts()
    if default_effort is not None and (not isinstance(default_effort, str) or default_effort not in efforts):
        raise ValidationError(f"Gateway defaultEffort must be one of {', '.join(sorted(efforts))}.")
    window = explicit["default_context_window"]
    if window is not None and window != "default":
        if isinstance(window, str) and window.strip().isdigit():
            window = int(window)
        if type(window) is not int or window < MIN_MODEL_CONTEXT_WINDOW:
            raise ValidationError(
                f"Gateway defaultContextWindow must be default or an integer >= {MIN_MODEL_CONTEXT_WINDOW}."
            )
    binary = explicit["codex_bin"]
    if binary is not None and (not isinstance(binary, str) or not binary.strip()):
        raise ValidationError("Gateway codex binary must be a nonempty path.")
    strategies: tuple[str, ...] | None = None
    if worker_strategy is not None:
        items = [worker_strategy] if isinstance(worker_strategy, str) else worker_strategy
        if not isinstance(items, (list, tuple)) or not items:
            raise ValidationError(f"Gateway workerStrategy must be one or more of {', '.join(WORKER_STRATEGIES)}.")
        strategies = tuple(_choice_setting("workerStrategy", item, WORKER_STRATEGIES) for item in items)
        if len(set(strategies)) != len(strategies):
            raise ValidationError("Gateway workerStrategy names a strategy twice.")
    low, high = WORKER_TIMEOUT_LIMITS_S
    if type(worker_turn_timeout_s) not in (float, int) or not low <= worker_turn_timeout_s <= high:
        raise ValidationError(
            f"Invalid worker turn limit. Set --worker-turn-timeout between {low:g} and {high:g} seconds."
        )
    wmax = None if worker_max is None else _int_setting("workerMax", worker_max, WORKER_MAX_LIMITS)
    if worker_environment == "pc_readonly":
        raise ValidationError(
            "Gateway workerEnvironment must be none or managed. Use serve --worker-environment pc_readonly "
            "--worker-pc-root PATH."
        )
    wenv = (
        None
        if worker_environment is None
        else _choice_setting("workerEnvironment", worker_environment, WORKER_ENVIRONMENTS)
    )
    if log_model_names is not None and (
        not isinstance(log_model_names, (list, tuple))
        or any(
            not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name)
            for name in log_model_names
        )
    ):
        raise ValidationError("Use --log-model-name with one public model label per flag.")
    if expose_cloud_models is not None and not isinstance(expose_cloud_models, bool):
        raise ValidationError("Gateway exposeCloudModels must be true or false.")
    if not isinstance(usage_passthrough, bool) or not isinstance(expose_max_models, bool):
        raise ValidationError("Gateway usagePassthrough and exposeMaxModels must be true or false.")
    given = dict(
        codex_cli_version=codex_cli_version,
        desktop_version=desktop_version,
        client_version=client_version,
        base_url=base_url,
        asb_url=asb_url,
        address_family=address_family,
        log_level=log_level,
        diagnostic_log_file=diagnostic_log_file,
        worker_spares=worker_spares,
        worker_subagents=worker_subagents,
    )
    from .network import setting
    from .rpc_log import LEVELS

    for name, var in ENV_OVERRIDES.items():
        raw = (env.get(var) or "").strip()
        if given[name] is None and raw:
            if name == "address_family":
                raw = setting(var, ("auto", "4", "6", "system"), "auto", raw)
            elif name == "log_level":
                raw = setting(var, LEVELS, "warning", raw)
            given[name] = raw
    for name in ("codex_cli_version", "desktop_version", "client_version"):
        if given[name] is not None:
            given[name] = _version_setting(name, given[name])
    for name in ("base_url", "asb_url"):
        if given[name] is not None:
            given[name] = _url_setting(name, given[name])
    for key, choices in (("address_family", ("auto", "4", "6", "system")), ("log_level", LEVELS)):
        if given[key] is not None:
            given[key] = _choice_setting(key, given[key], choices)
    if given["diagnostic_log_file"] is not None and not isinstance(given["diagnostic_log_file"], str):
        raise ValidationError("Diagnostic log file must be a path.")
    if given["worker_spares"] is not None:
        given["worker_spares"] = _int_setting("workerSpares", given["worker_spares"], WORKER_SPARES_LIMITS)
    if given["worker_subagents"] is not None:
        given["worker_subagents"] = _choice_setting(
            "workerSubagents", given["worker_subagents"], WORKER_SUBAGENT_POLICIES
        )
    settings = GatewaySettings(
        mode,
        port,
        fallback,
        body,
        rate,
        model,
        default_effort,
        window,
        binary,
        worker_strategy=strategies,
        worker_max=wmax,
        worker_turn_timeout_s=float(worker_turn_timeout_s),
        worker_environment=wenv,
        expose_cloud_models=bool(expose_cloud_models),
        log_model_names=tuple(log_model_names or ()),
        dot_pool=dot_pool,
        codex_models=tuple(codex_models),
        codex_fallback_model=codex_fallback_model,
        codex_daily_limit=codex_daily_limit,
        codex_accounts=tuple(codex_accounts) if allow_codex_credits and dot_pool else (),
        usage_passthrough=usage_passthrough and billing_of(mode) == "dot",
        expose_max_models=expose_max_models,
        codex_cap=codex_cap,
        credits=credits,
        credits_for=tuple(credits_for or ()),
        allow_codex_credits=bool(allow_codex_credits),
        idle_refresh_days=idle_refresh_days or 0,
        confirm_wait_seconds=DEFAULT_CONFIRM_WAIT
        if confirm_wait_seconds is None
        else confirm_wait(confirm_wait_seconds),
        limit_wait_s=DEFAULT_LIMIT_WAIT if limit_wait_s is None else limit_wait_seconds(limit_wait_s),
        **given,
    )
    return settings, notes


def serve_argv(settings: GatewaySettings, root: Path) -> list[str]:
    """The exact `dot_bridge serve` arguments for a managed gateway. No secret is in argv."""
    argv = [
        "--host",
        "127.0.0.1",
        "--port",
        str(settings.port),
        "--token-file",
        str(root / "managed-token.txt"),
        "--log-file",
        str(root / "gateway-access.jsonl"),
        "--force-plane",
        settings.mode,
        "--fallback-plane",
        settings.fallback,
        "--max-body-mib",
        str(settings.max_body_mib),
        "--rate-limit-per-minute",
        str(settings.rate_limit_per_minute),
    ]
    if settings.dot_pool is not None:
        argv += ["--dot-pool", settings.dot_pool]
    if settings.codex_fallback_model:
        argv += [
            "--codex-fallback-model",
            settings.codex_fallback_model,
        ]
        if settings.codex_daily_limit is not None:
            argv += ["--codex-daily-limit", str(settings.codex_daily_limit)]
    for model in settings.codex_models:
        argv += ["--codex-model", model]
    if settings.dot_pool and settings.allow_codex_credits:
        argv += ["--codex-accounts", ",".join(settings.codex_accounts) or "none"]
    if settings.worker_turn_timeout_s != DEFAULT_TURN_TIMEOUT_S:
        argv += ["--worker-turn-timeout", str(settings.worker_turn_timeout_s)]
    if settings.confirm_wait_seconds != DEFAULT_CONFIRM_WAIT:
        argv += ["--confirm-wait-seconds", str(settings.confirm_wait_seconds)]
    if settings.limit_wait_s != DEFAULT_LIMIT_WAIT:
        argv += ["--limit-wait", str(settings.limit_wait_s)]
    if settings.default_model is not None:
        argv += ["--default-model", settings.default_model]
    if settings.default_effort is not None:
        argv += ["--default-effort", settings.default_effort]
    if settings.default_context_window is not None:
        argv += ["--default-context-window", str(settings.default_context_window)]
    for strategy in settings.worker_strategy or ():
        argv += ["--worker-strategy", strategy]
    if settings.worker_max is not None:
        argv += ["--worker-max", str(settings.worker_max)]
    if settings.worker_environment is not None:
        argv += ["--worker-environment", settings.worker_environment]
    for label in settings.log_model_names:
        argv.extend(["--log-model-name", label])
    if settings.expose_cloud_models:
        argv.append("--expose-cloud-models")
    if not settings.expose_max_models:
        argv.append("--no-max-models")
    if settings.usage_passthrough:
        argv.append("--usage-passthrough")
    if settings.codex_cap is not None:
        argv.extend(["--codex-cap", settings.codex_cap])
    if settings.credits:
        argv.extend(["--credits", settings.credits])
    for entry in settings.credits_for:
        argv.extend(["--credits-for", entry])
    if settings.allow_codex_credits:
        argv.append("--allow-codex-credits")
    if settings.idle_refresh_days:
        argv += ["--idle-refresh-days", str(settings.idle_refresh_days)]
    return argv


def child_argv(home: Path, instance: str, settings: GatewaySettings) -> list[str]:
    root = home / ".dot_bridge"
    return [
        sys.executable,
        "-P",
        "-m",
        "dot_bridge.gateway",
        "--codex-home",
        str(home),
        "--instance",
        instance,
        "--",
        *serve_argv(settings, root),
    ]


_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")


def _reusable_token(token_path: Path) -> str | None:
    """The existing managed token, if well formed; None means mint a new one."""
    try:
        value = read_shared(token_path).strip()
    except (OSError, UnicodeError):
        return None
    return value if _TOKEN_RE.fullmatch(value) else None


def child_env(
    home: Path,
    refresh_codex: str | None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The caller's environment without any DOT_BRIDGE_*, plus CODEX_HOME, the refresh
    binary and the validated overrides (GatewaySettings.overrides)."""
    env = {
        k: v for k, v in (bridge_env if environ is None else environ).items() if not k.upper().startswith("DOT_BRIDGE_")
    }
    env["CODEX_HOME"] = str(home)
    if refresh_codex:
        env["DOT_BRIDGE_CODEX_BIN"] = refresh_codex
    for var, value in (overrides or {}).items():
        if var not in ENV_OVERRIDES.values():
            raise ValidationError(f"{var} is not a managed gateway override.")
        env[var] = value
    if os.name == "nt":
        # A Windows child cannot start Python (or resolve sockets/crypto DLLs) without these,
        # even when the caller passed a scrubbed or empty environment. Without a profile folder
        # Path.home() fails, and `dot_bridge claude` and `fleet` could not start a stopped gateway.
        keep = ("SystemRoot", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
        keep += ("USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PATH")
    else:
        keep = ("HOME", "PATH")
    for key in keep:
        value = (environ or {}).get(key) or bridge_env.get(key)
        if value and not any(k.upper() == key.upper() for k in env):
            env[key] = value
    return env


def _child(argv: list[str]) -> int:
    """Managed child entry: hold the lease, watch the stop file, run `serve` in-process."""
    if "--" not in argv:
        raise SystemExit("dot_bridge.gateway: expected -- before the serve arguments")
    split = argv.index("--")
    parser = argparse.ArgumentParser(prog="dot_bridge.gateway")
    parser.add_argument("--codex-home", required=True)
    parser.add_argument("--instance", required=True)
    ns = parser.parse_args(argv[:split])
    if not _INSTANCE_RE.match(ns.instance):
        raise SystemExit("dot_bridge.gateway: invalid instance")
    home = Path(ns.codex_home)
    root = home / ".dot_bridge"
    # The parent briefly takes the lease to poll for startup.
    with FileLock(str(root / "gateway.owner"), timeout=1):
        stop = root / f"stop-{ns.instance}"
        # Keep the lease across listener crashes, including the backoff window.
        from .recovery import start_checks

        stopping = threading.Event()
        start_checks(home, stopping, ns.instance)
        try:
            return _supervise(root, ns.instance, argv)
        finally:
            stopping.set()
            stop.unlink(missing_ok=True)


SUPERVISOR_MAX_DELAY = 30.0
STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")


def listener_started(home, port, *, managed):
    from .events import publish

    def mark_listening():
        # The supervisor can now report an abrupt exit of this recorded listener.
        atomic_write_text(home / ".dot_bridge" / "gateway-listening.port", str(port))

    publish(home, "gateway.started", port, on_recorded=mark_listening if managed else None)


def _listener_ended(root):
    from .events import _append

    marker = root / "gateway-listening.port"
    try:
        port = int(read_shared(marker))
        stat = marker.stat()
        # The caller releases the supervisor lease next. Another process must already be able to read the stop.
        if _append(root.parent, "gateway.stopped", port, once=f"{port}-{stat.st_ino}-{stat.st_mtime_ns}"):
            marker.unlink()
    except (BridgeError, OSError, ValueError):
        return


def _supervise(root, instance, argv):
    _listener_ended(root)  # A previous supervisor may itself have been killed.
    crashes = 0
    recent = []
    stop = root / f"stop-{instance}"
    draining = root / f"gateway-update-{instance}.draining"
    while not stop.exists() and not draining.exists():
        cmd = [
            sys.executable,
            "-P",
            "-c",
            "import sys; from dot_bridge.gateway_restart import _listen; sys.exit(_listen(int(sys.argv[1]), sys.argv[2:]))",
            str(crashes),
            *argv,
        ]
        try:
            listener = subprocess.Popen(cmd, stdin=subprocess.PIPE, **BACKGROUND)
        except OSError:
            result = -1
        else:
            with listener as child:
                result = child.wait()
            _listener_ended(root)
        if result == 0 or stop.exists() or draining.exists():
            return result
        now = time.monotonic()
        crashes += 1
        recent = [stamp for stamp in recent if stamp > now - 60] + [now]
        delay = min(SUPERVISOR_MAX_DELAY, 0.2 * 2 ** min(8, len(recent) - 1))
        if len(recent) >= 5:
            # The caller holds gateway.owner. Never revive an unpublished
            # generation, even if the launcher died during startup.
            try:
                if _read_record(root / "managed.json")["instance"] != instance:
                    return result
            except BridgeError:
                return result
        try:
            atomic_write_text(
                root / "gateway-exit.json",
                json.dumps(dict(instance=instance, exit_code=result, crashes=crashes, retry_at=time.time() + delay)),
            )
        except OSError:
            pass
        while delay > 0:
            if stop.exists() or draining.exists():
                return result
            step = min(2.0, delay)
            time.sleep(step)
            delay -= step
    return 0


_crashes = 0


class GatewayActivity:
    """Serialize admission and the final idle check in the serving process."""

    def __init__(self, instance: str, root: Path | None = None) -> None:
        self._pending: Path | None = None
        if root is None:
            self.code_version = _code_version()
        else:
            # Freeze the same source snapshot the launcher took before spawning.
            try:
                record = _read_record(root / "managed.json")
            except BridgeError:
                record = {"instance": instance}  # Its supervisor writes it again. It never stops a gateway.
            if record["instance"] != instance:
                raise BridgeError("Gateway ownership changed during startup.", code="gateway_record_invalid")
            self.code_version = record.get("code_version") or _code_version()
            self._pending = root / f"gateway-update-{instance}"
        from .gateway_restart import previous_generations

        self._previous = previous_generations()
        self._lock = threading.Lock()
        self._in_flight = 0
        self._background = 0
        self._background_since = None
        self._last_finished = time.monotonic()
        self._draining = False
        self.last_placement = ""

    @contextmanager
    def request(self):
        with self._lock:
            admitted = not self._draining
            if admitted:
                self._in_flight += 1
        try:
            yield admitted
        finally:
            if admitted:
                with self._lock:
                    self._in_flight -= 1
                    self._last_finished = time.monotonic()

    def background(self, delta: int) -> None:
        """Transfer admission to a job before its parent request or job exits."""
        with self._lock:
            if delta < 0 and self._background < -delta:
                return
            if delta > 0 and not self._background:
                self._background_since = time.monotonic()
            self._background += delta
            if not self._background:
                self._background_since = None
            self._in_flight += delta
            if delta < 0:
                self._last_finished = time.monotonic()

    def _previous_still_serving(self):
        # Under the activity lock. Start the idle clock when retirement is observed.
        if self._previous:
            self._previous = [proc for proc in self._previous if proc.is_running()]
            if not self._previous:
                self._last_finished = time.monotonic()
        return bool(self._previous)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            retiring = self._previous_still_serving()
            return dict(
                code_version=self.code_version,
                crash_count=_crashes,
                **({"last_placement": self.last_placement} if self.last_placement else {}),
                in_flight=None if retiring else self._in_flight,
                background=self._background,
                background_age_s=0 if self._background_since is None else time.monotonic() - self._background_since,
                idle_seconds=0.0 if retiring or self._in_flight else time.monotonic() - self._last_finished,
            )

    def _idle_stop(self, request: Path) -> bool:
        # Only the accept loop claims requests. A timeout can unlink either stage,
        # and the next caller cannot replace the file being checked.
        checking = request.with_suffix(".checking")
        try:
            request.replace(checking)
            seconds, deadline = read_shared(checking, encoding="ascii").split()
            threshold = int(seconds)
            with self._lock:
                now = time.monotonic()
                if (
                    self._previous_still_serving()
                    or self._in_flight
                    or not 0 <= threshold <= now - self._last_finished
                    or not 0 <= float(deadline) - now <= 2
                ):
                    return False
                checking.replace(request.with_suffix(".draining"))
                self._draining = True
                return True
        except (OSError, ValueError):
            return False

    def begin_drain(self) -> bool:
        pending = self._pending
        if pending is None:
            return False
        request = pending.with_suffix(".idle")
        if request.exists() and self._idle_stop(request):
            return True
        if not pending.exists():
            return False
        with self._lock:
            if (
                self._previous_still_serving()
                or self._in_flight
                or time.monotonic() - self._last_finished < UPDATE_IDLE_SECONDS
            ):
                return False
            # A token caller can withdraw a pending request until this atomic claim.
            try:
                if time.monotonic() < float(read_shared(pending)):
                    return False
                pending.replace(pending.with_suffix(".draining"))
            except (OSError, ValueError):
                return False
            self._draining = True
            return True


def activity_proof(key: bytes, instance: str, nonce: str, stats: dict[str, Any]) -> str:
    payload = json.dumps(stats, sort_keys=True)
    return hmac.digest(key, f"activity:{instance}:{nonce}:{payload}".encode(), "sha256").hex()


def _probe(port: int, token: str | None, instance: str | None = None) -> dict[str, Any] | bool | None:
    """None means the listener was busy. Only a failed proof permits replacement."""
    if not token:
        return False
    refused = 0
    with httpx.Client(trust_env=False, timeout=1) as client:
        for attempt in range(3):
            if attempt:
                time.sleep(0.15 * attempt)
            nonce = secrets.token_hex(32)
            try:
                response = client.get(f"http://127.0.0.1:{port}/healthz", headers={"X-Bridge-Challenge": nonce})
                if response.status_code in (429, 503):
                    continue
                if response.status_code != 200:
                    return False
                health = response.json()
                if not _valid_proof(health, token, instance, nonce):
                    return False
                # Legacy children prove identity but cannot prove idleness.
                stats = health.get("activity")
                signature = health.get("activity_proof")
                if instance and isinstance(stats, dict) and isinstance(signature, str) and signature.isascii():
                    expected = activity_proof(hashlib.sha256(token.encode()).digest(), instance, nonce, stats)
                    if hmac.compare_digest(signature, expected):
                        return stats or True
                return True
            except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError):
                continue
            except httpx.ConnectError:
                refused += 1
            except (httpx.HTTPError, ValueError, TypeError):
                return False
    # Windows refuses a connection when the queue of a living listener is full. Look who holds the port.
    return False if refused == 3 and _listener_pid(port) is None else None


def _pool_credits(settings):
    return (
        settings.get("dot_pool")
        and (settings.get("codex_models") or settings.get("codex_fallback_model"))
        and settings.get("allow_codex_credits") is True
        and settings.get("mode") == "worker"
    )


def _with_consent(settings, pool, *, named, before=None):
    """A consent to spend Codex credits holds for the accounts that were members when it was given."""
    if not (settings.allow_codex_credits and (settings.codex_models or settings.codex_fallback_model)):
        return settings
    accounts = tuple(codex_account(m) for m in pool.members)
    if named:
        return replace(settings, codex_accounts=accounts)
    # A member that joined the same pool later serves Dot only, so other changes of the settings need no new word.
    if settings.dot_pool != before and not set(accounts) <= set(settings.codex_accounts):
        raise ValidationError(
            f"Pool {settings.dot_pool} has accounts for which nobody allowed Codex credits. Repeat the command with "
            "--allow-codex-credits to allow them for all its members, or with --no-codex-fallback and --no-codex-models."
        )
    return settings


def pool_models(home):
    root = home / ".dot_bridge"
    active = _read_record(root / "managed.json")["settings"] if _active(root) else {}
    return {"active": active.get("codex_models", []), "saved": _saved_settings(home).get("codex_models", [])}


def require_dot_settings(settings: dict[str, Any]) -> None:
    """Saved settings describe a route. They cannot authorize a new command."""
    if _pool_credits(settings):
        return  # `gateway configure` took this consent for the named models or the daily messages of a pool.
    if (
        settings.get("mode", DEFAULT_MODE) not in ("worker", "room", "dots-only")
        or settings.get("allow_codex_credits", False) is not False
        or settings.get("fallback") not in (None, "none", "room")
    ):
        raise ValidationError(
            "The gateway may spend Codex credits. Stop any running gateway with dot_bridge gateway stop. "
            "Run dot_bridge gateway configure --mode worker --port PORT using the provider port."
        )


def _managed_record(home: Path, base: str, dot_only: bool) -> dict[str, Any]:
    root = home / ".dot_bridge"
    if not _active(root):
        raise ValidationError("No managed gateway is running. Run dot_bridge gateway start.")
    record = _read_record(root / "managed.json")
    port = record["port"]
    if base != f"http://127.0.0.1:{port}/v1":
        raise ValidationError(f"The endpoint differs from managed port {port}. Check dot_bridge gateway status.")
    if dot_only:
        if record["mode"] not in ("worker", "room"):
            raise ValidationError(
                "The gateway uses a Codex plane. Run dot_bridge gateway stop. "
                f"Then run dot_bridge gateway start --mode worker --port {port}."
            )
        if record["settings"].get("allow_codex_credits") and not _pool_credits(record["settings"]):
            raise ValidationError(
                "The gateway allows Codex credits. Run dot_bridge gateway stop. "
                f"Run dot_bridge gateway start --mode {record['mode']} --port {port} without --allow-codex-credits."
            )
        require_dot_settings(record["settings"])
        if not _wired(home, port):
            raise ValidationError(
                f"The default provider does not match this gateway. Run dot_bridge use dots --port {port}."
            )
    return record


def gateway_refusal(home: Path, base: str, *, dot_only: bool = False) -> str | None:
    """Explain a failed check without returning credentials or trusting the listener's text."""
    try:
        record = _managed_record(home, base, dot_only)
        token = _reusable_token(home / ".dot_bridge" / "managed-token.txt")
        if not token:
            return (
                "The gateway credential is unavailable. Run dot_bridge gateway stop. Then run dot_bridge gateway start."
            )
        proof = _probe(record["port"], token, record["instance"])
        if proof is None:
            return "The gateway is busy. Retry dot_bridge gateway status shortly."
        if not proof:
            return "Gateway identity verification failed. Run dot_bridge gateway status before sending requests."
        return None
    except BridgeError as exc:
        return str(exc)
    except (OSError, ValueError, AttributeError, TypeError):
        return "Cannot read the managed gateway settings. Run dot_bridge gateway status."


def verified_gateway(home: Path, base: str, *, dot_only: bool = False) -> bool:
    return gateway_refusal(home, base, dot_only=dot_only) is None


def managed_request(
    home: Path, base: str, path: str, *, timeout: float, dot_only: bool = False, body: dict[str, Any] | None = None
) -> httpx.Response:
    """Send a managed bearer only on the socket that answered the challenge."""
    record = _managed_record(home, base, dot_only)
    token = _reusable_token(home / ".dot_bridge" / "managed-token.txt")
    if not token:
        raise ValidationError("No managed gateway credential.")
    return _gateway_request(record, token, path, timeout=timeout, body=body)


def _gateway_request(record, token, path, *, timeout, body=None):
    conn = None
    try:
        conn = verified_connection(record, token, timeout)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = json.dumps(body).encode() if body is not None else None
        conn.request("POST" if body is not None else "GET", "/v1" + path, payload, headers)
        result = conn.getresponse()
        return httpx.Response(
            result.status,
            headers=result.getheaders(),
            content=result.read(),
            extensions={"gateway_mode": record["mode"]},
        )
    except (http.client.HTTPException, OSError, ValueError, TypeError) as exc:
        raise ValidationError("Managed gateway request failed.") from exc
    finally:
        if conn is not None:
            conn.close()


def passthrough_health(port: int, instance: str) -> dict[str, bool]:
    """Bind the public health check to the profile's current managed child."""
    try:
        with httpx.Client(trust_env=False, timeout=2) as client:
            response = client.get(f"http://127.0.0.1:{port}/healthz")
            health = response.json()
            healthy = (
                response.status_code == 200
                and isinstance(health, dict)
                and health.get("status") == "ok"
                and health.get("instance") == instance
                and health.get("usage_passthrough") is True
            )
            return {"healthy": healthy, "dot_limited": healthy and health.get("dot_limited") is True}
    except (httpx.HTTPError, ValueError):
        return {"healthy": False}


def _answers_healthz(port: int) -> bool:
    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            return client.get(f"http://127.0.0.1:{port}/healthz").status_code == 200
    except httpx.HTTPError:
        return False


def served_release(port: int) -> dict[str, Any]:
    """What the server on this port says about its release. A gateway up to 0.2.0 says nothing."""
    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            health = client.get(f"http://127.0.0.1:{port}/healthz").json()
    except (httpx.HTTPError, ValueError):
        return {}
    if not isinstance(health, dict):
        return {}
    keys = {"version": r"[0-9][0-9A-Za-z.+-]{0,63}", "started_at": r"[0-9TZ:.+-]{1,40}"}
    result = {
        k: health[k] for k, form in keys.items() if isinstance(health.get(k), str) and re.fullmatch(form, health[k])
    }
    if isinstance(health.get("credit_order"), dict):
        result["credit_order"] = health["credit_order"]
    return result


def _release_number(version: Any) -> tuple[int, ...]:
    match = re.match(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})", version) if isinstance(version, str) else None
    return tuple(map(int, match.groups())) if match else ()


def newer_release(home: Path) -> dict[str, Any] | None:
    """The record of the last gateway on this home, if its release was newer than this one."""
    try:
        row = json.loads(read_shared(home / ".dot_bridge" / "gateway-release.json"))
        return row if _release_number(row["version"]) > _release_number(__version__) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def claim_release(home: Path, *, allow_older: bool = False) -> None:
    """Record the release that serves this home. An older one must not end the rules of a newer one unnoticed."""
    if (row := newer_release(home)) and not allow_older:
        raise BridgeError(
            f"dot_bridge {row['version']} served this home last (started {row.get('started_at', 'at an unknown time')}). "
            f"This is the older {__version__}. It would ignore the settings and limits that only the newer one knows. "
            "Start the newer one. To go back on purpose, add --allow-older-release once.",
            code="older_release",
            details={"home_version": str(row["version"]), "version": __version__},
        )
    row = dict(version=__version__, started_at=STARTED_AT)
    _ensure_private_dir(home / ".dot_bridge")
    atomic_write_text(home / ".dot_bridge" / "gateway-release.json", json.dumps(row), private=True)


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # The gateway binds with this option too. Without it, the closed connections of an instance that
            # just stopped keep the port "in use" for a minute (TIME_WAIT). A listener still refuses the bind.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    # BSD and macOS accept the bind beside a listener on all addresses.
    return sys.platform in ("win32", "linux") or _listener_pid(port) is None


def _listener_pid(port: int, host: str | None = None) -> int | None:
    """Best effort only. Inspect listeners without signalling any process."""
    if host is not None:
        import psutil

        ipv6 = ":" in host
        wildcard = "::" if ipv6 else "0.0.0.0"
        try:
            address = socket.getaddrinfo(
                host or wildcard, port, socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_STREAM
            )[0][4][0]
            owners = {
                conn.pid
                for conn in psutil.net_connections(kind="tcp6" if ipv6 else "tcp4")
                if conn.status == psutil.CONN_LISTEN
                and conn.laddr.port == port
                and (address == wildcard or conn.laddr.ip in (address, wildcard))
            }
            if len(owners) == 1 and (pid := owners.pop()):
                return pid
        except (OSError, psutil.Error):
            pass
        if host not in ("127.0.0.1", "localhost"):
            return None
    windows = os.name == "nt"
    if windows:
        cmd = ["netstat.exe", "-ano", "-p", "tcp"]
    elif sys.platform == "darwin":
        cmd = ["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"]
    else:
        cmd = ["ss", "-H", "-ltnp", f"sport = :{port}"]
    try:
        output = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=2,
            creationflags=NO_WINDOW if windows else 0,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in output.splitlines():
        parts = line.split()
        if windows:
            if (
                len(parts) == 5
                and parts[1] in (f"127.0.0.1:{port}", f"0.0.0.0:{port}", f"[::]:{port}")
                and parts[2].endswith(":0")
                and parts[-1].isdigit()
            ):
                return int(parts[-1])
        elif line.isdigit():
            return int(line)
        elif match := re.search(r"\bpid=(\d+)", line):
            return int(match[1])
    return None


def _process_name(pid: int) -> str | None:
    """Read only the executable name, never the command line."""
    windows = os.name == "nt"
    cmd = (
        ["tasklist.exe", "/FO", "CSV", "/NH", "/FI", f"PID eq {pid}"]
        if windows
        else ["ps", "-p", str(pid), "-o", "comm="]
    )
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=2,
            creationflags=NO_WINDOW if windows else 0,
            check=True,
        )
        name = result.stdout.strip()
        if windows:
            row = next(csv.reader([name]))
            if len(row) < 2 or row[1] != str(pid):
                return None
            name = row[0]
        return re.sub(r"[^\w. +()-]", "_", Path(name).name)[:128] or None
    except (OSError, subprocess.SubprocessError, csv.Error, StopIteration):
        return None


def _serve_record(home: Path, port: int) -> Path:
    return home / ".dot_bridge" / f"serve-{port}.json"


@contextmanager
def serving(home: Path, port: int, *, config=None, token_files=()):
    """Identify this foreground listener. A single-profile worker endpoint can also serve registered machines."""
    path = _serve_record(home, port)
    row = dict(pid=os.getpid(), version=__version__, started_at=STARTED_AT)
    if (
        config
        and config.host in ("127.0.0.1", "localhost")
        and (
            not config.allow_codex_credits
            or getattr(config, "codex_models", ())
            or getattr(config, "credits", None)
            or getattr(config, "credits_for", ())
        )
        and (config.force_plane or config.default_plane) in ("worker", "room")
        and config.fallback_plane in ("none", "room")
        and len(config.principals) == 1
        and not config.principals[0].profile
        and len(token_files) == 1
    ):
        row.update(
            port=port,
            mode=config.force_plane or config.default_plane,
            instance=None,
            token_file=str(Path(token_files[0]).expanduser().resolve()),
            token_sha256=config.principals[0].token_sha256,
            settings=dict(
                worker_max=config.worker_max or 16,
                **({"credits": config.credits} if getattr(config, "credits", None) else {}),
                **({"credits_for": list(config.credits_for)} if getattr(config, "credits_for", ()) else {}),
                codex_models=list(getattr(config, "codex_models", ())),
                **(
                    {"mixed_credit_models": sorted({s.partition("=")[0] for s in config.dot_model_members})}
                    if getattr(config, "dot_model_members", ())
                    else {}
                ),
                **(
                    {"pooled": True}
                    if getattr(config, "dot_pool", None) or getattr(config, "pool_profiles", ())
                    else {}
                ),
            ),
        )
    atomic_write_text(path, json.dumps(row), private=True)
    try:
        yield
    finally:
        with suppress(OSError, ValueError):
            if json.loads(read_shared(path))["pid"] == os.getpid():
                path.unlink(missing_ok=True)


def port_note(home: Path, port: int) -> str | None:
    """What a dry run tells about a port that another server uses now."""
    if _active(home / ".dot_bridge") or _port_free(port):
        return None
    return "The real run needs this port free. " + _occupied(port, home)["message"]


def _own_serve(home: Path | None, port: int, pid: int | None) -> bool:
    """A killed server leaves its record, so the listener itself must be the recorded process."""
    if home is None or not pid:
        return False
    try:
        return json.loads(read_shared(_serve_record(home, port)))["pid"] == pid
    except (OSError, ValueError, KeyError, TypeError):
        return False


def already_serving(home: Path, port: int, refusal: BridgeError) -> BridgeError:
    """A second gateway for a port that this home already serves is no fault to repair. Say who lives there."""
    if refusal.code != "gateway_port_in_use" or not _own_serve(home, port, pid := _listener_pid(port)):
        return refusal
    release = served_release(port)
    state = (
        f"It answers{' as ' + release['version'] if release.get('version') else ''}."
        if release or _answers_healthz(port)
        else "It lives and is busy. Wait and ask it again before you stop it."
    )
    return BridgeError(
        f"This profile's gateway already runs on port {port} (PID {pid}). {state} Nothing was started or changed.",
        code=refusal.code,
        details={"pid": pid, "already_serving": True, **release},
    )


def _occupied(port: int, home: Path | None = None) -> dict[str, Any]:
    pid = _listener_pid(port)
    if _own_serve(home, port, pid):
        release = served_release(port)
        named = f" of {release['version']}" if release.get("version") else ""
        message = (
            f"This profile's own dot_bridge serve{named} runs on port {port} (PID {pid}). The managed gateway does not "
            "run. Stop serve with Ctrl-C in its window. Connect a client to serve with install-provider --env-key NAME."
        )
        return {
            "pid": pid,
            "process": "dot_bridge serve",
            "port": port,
            "message": message,
            "own_serve": True,
            **release,
        }
    name = _process_name(pid) if pid else None
    owner = f"{name or 'unknown process'} (PID {pid})" if pid else "an unidentified listener or port reservation"
    message = (
        f"Port {port} on 127.0.0.1 is in use by {owner}. "
        "Codex may send prompts there even if authentication fails. "
        "Close the client before changing ports. Run dot_bridge use dots --port PORT with a free port."
    )
    return {"pid": pid, "process": name, "port": port, "message": message}


def _port_in_use(port: int, home: Path | None = None) -> BridgeError:
    listener = _occupied(port, home)
    kind = "own_serve" if listener.pop("own_serve", False) else "foreign_listener"
    return BridgeError(listener["message"], code="port_in_use", details={kind: listener})


def provider_listener(home: Path, base: str | None) -> dict[str, Any]:
    """Check the configured loopback provider without starting or stopping a gateway."""
    match = re.fullmatch(r"http://127\.0\.0\.1:(\d{1,5})/v1/?", base or "")
    if base and not match:
        return {}
    root = home / ".dot_bridge"
    try:
        port = int(match[1]) if match else _saved_settings(home).get("port")
        if type(port) is not int or not 0 < port <= 65535 or _port_free(port):
            return {}
        if _active(root):
            record = _read_record(root / "managed.json")
            if record["port"] == port:
                proof = _probe(port, _reusable_token(root / "managed-token.txt"), record["instance"])
                if proof is None:
                    return {"error": "Gateway is busy. Retry dot_bridge gateway status before sending requests."}
                if proof:
                    return {}
    except (OSError, BridgeError):
        return {"error": "Cannot verify the saved gateway. Run dot_bridge gateway status before sending requests."}
    listener = _occupied(port, home)
    if listener.get("own_serve"):
        return {}
    return {"foreign_listener": listener, "error": listener["message"]}


def _warn_occupied(out, port, home):
    if not _port_free(port):
        listener = _occupied(port, home)
        if listener.pop("own_serve", False):
            # "running" is only about the managed gateway. This field says who answers on the port.
            out.update(own_serve=listener, serving="serve")
            if "credit_order" in listener:
                out["credit_order"] = listener.pop("credit_order")
        else:
            out.update(foreign_listener=listener, error=listener["message"], error_code="port_in_use")
        out["advisories"].append(listener["message"])


def _active(root: Path) -> bool:
    from .status import gateway_lease_active

    return gateway_lease_active(root)


def managed_owner(home: Path) -> dict[str, Any]:
    """Check the child lease even with no saved port or a broken health endpoint."""
    root = home / ".dot_bridge"
    if not (root / "managed.json").is_file() or not _active(root):
        return {"running": False}
    record = _read_record(root / "managed.json")
    status = {"running": True, "port": record["port"]}
    if _provider_uses_gateway(home, record["port"]):
        status["in_use"] = True
    return status


def _provider_uses_gateway(home: Path, port: int) -> bool:
    from .desktop import _provider_entry, read_config_strict
    from .install_mcp import DEFAULT_MODEL_PROVIDER_ID

    config = read_config_strict(home)
    provider = config.get("model_provider", "openai")
    # Even a partial or older Dot installation can be serving a running client.
    if provider == DEFAULT_MODEL_PROVIDER_ID:
        return True
    base = _provider_entry(config, provider).get("base_url")
    if not isinstance(base, str):
        return False
    endpoint = urllib.parse.urlsplit(base)
    return endpoint.hostname in ("127.0.0.1", "localhost", "::1") and endpoint.port == port


def _wait_inactive(root: Path, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        try:
            if not _active(root):
                return True
        except PermissionError:
            # Windows can deny opens while FileLock removes the lease on exit.
            # An unreadable lease proves neither ownership nor release.
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
        else:
            if time.monotonic() >= deadline:
                return False
        time.sleep(0.1)


def _read_record(path: Path) -> dict[str, Any]:
    try:
        record = json.loads(read_shared(path))
        instance = record["instance"]
        mode = DEPRECATED_MODES.get(record["mode"], record["mode"])
        if not isinstance(instance, str) or not instance.isalnum() or len(instance) != 32:
            raise ValueError
        if mode not in GATEWAY_PLANES or not isinstance(record["port"], int):
            raise ValueError
        settings = record.get("settings")
        if settings is None:  # version 1: mode and port only
            settings = GatewaySettings(mode, record["port"]).serve_settings()
        if not isinstance(settings, dict):
            raise ValueError
        # A record written before a setting existed ran with that setting's default.
        settings = {**_SETTING_DEFAULTS, **settings}
        return dict(record, mode=mode, settings=settings)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise BridgeError(
            "Gateway record is unreadable while its owner runs. Check .dot_bridge/managed.json.",
            code="gateway_record_invalid",
        ) from exc


def _journal_policy(root):
    path = root / "gateway-settings.good.json"
    if path.is_symlink():
        return None
    try:
        row = json.loads(read_shared(path))
        text = row["policy"]
        if hashlib.sha256(text.encode()).hexdigest() != row["digest"]:
            return None
        saved = json.loads(text)
        if not isinstance(saved, dict):
            return None
        settings, _ = gateway_settings(**saved, environ={})
        if dict(settings.serve_settings(), codex_bin=settings.codex_bin) == saved:
            return saved
    except (BridgeError, TypeError, KeyError, ValueError, OSError, AttributeError):
        pass
    return None


def _saved_settings(home: Path, *, ignored: list[str] | None = None) -> dict[str, Any]:
    root = home / ".dot_bridge"
    try:
        settings = json.loads(read_shared(root / "gateway-settings.json"))
    except FileNotFoundError:
        if not _active(root) and (policy := _journal_policy(root)):
            return policy
        # Upgrade a profile last launched before settings survived an orderly stop.
        try:
            record = json.loads(read_shared(root / "managed.json"))
            if not isinstance(record, dict) or record.get("settings") is None:
                legacy = _read_record(root / "managed.json")
                return {"mode": legacy["mode"], "port": legacy["port"]}
            settings = record["settings"]
            if not isinstance(settings, dict):
                raise ValidationError("Unknown gateway policy. Run dot_bridge gateway configure --port PORT.")
            for key in ("mode", "port"):
                if key in record and settings.setdefault(key, record[key]) != record[key]:
                    raise ValidationError("Gateway settings disagree. Run dot_bridge gateway status --owner-only.")
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise ValidationError("Cannot read the previous gateway settings.") from exc
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and not _active(root) and (policy := _journal_policy(root)):
            return policy
        raise ValidationError("Cannot read gateway-settings.json. Run profile setup again.") from exc
    if not isinstance(settings, dict):
        raise ValidationError("Invalid saved gateway settings. Run profile setup again.")
    known = {f.name for f in fields(GatewaySettings)}
    if ignored is not None:
        ignored.extend(sorted(settings.keys() - known))
    return {key: value for key, value in settings.items() if key in known}


def _save_settings(root: Path, settings: GatewaySettings) -> bool:
    path = root / "gateway-settings.json"
    # Keep the 0.1.6 schema by omitting unset log_model_names and dot_pool.
    saved = dict(settings.serve_settings(), codex_bin=settings.codex_bin)
    text = json.dumps(saved, sort_keys=True)
    journal = root / "gateway-settings.good.json"
    changed = not path.is_file() or read_shared_bytes(path) != text.encode()
    if changed:
        # A failed policy change must never resurrect an older opt-in.
        journal.unlink(missing_ok=True)
        atomic_write_text(path, text)
    if changed or _journal_policy(root) != saved:
        atomic_write_text(
            journal, json.dumps(dict(policy=text, digest=hashlib.sha256(text.encode()).hexdigest())), private=True
        )
    return changed


@contextmanager
def provider_port(
    home: Path,
    port: int,
    *,
    dry_run: bool,
    max_models: bool | None = None,
    check_port: bool = False,
    busy_ok: bool = False,
):
    """Serialize a provider port move with token reads. Caller holds the config lock.

    `busy_ok`: a preview that changes nothing may describe a port that another server uses now."""
    port = _int_setting("port", port, PORT_LIMITS)
    root = home / ".dot_bridge"
    path = root / "gateway-settings.json"
    with FileLock(str(root / "gateway.lock"), timeout=30) if not dry_run else nullcontext():
        saved = _saved_settings(home)
        require_dot_settings(saved)
        moving = bool(saved) and saved.get("port") != port
        if _active(root):
            record = _read_record(root / "managed.json")
            if record["port"] != port:
                raise ValidationError("Stop this home's running gateway before changing its port.")
            require_dot_settings(record)
            require_dot_settings(record["settings"])
            proof = _probe(port, _reusable_token(root / "managed-token.txt"), record["instance"])
            if proof is None:
                raise BridgeError("Gateway is busy. Retry dot_bridge gateway status shortly.", code="gateway_busy")
            if not proof:
                if not _port_free(port):
                    raise _port_in_use(port, home)
                raise BridgeError(
                    "Gateway identity verification failed. Run dot_bridge gateway status.", code="gateway_unhealthy"
                )
        elif not busy_ok and not _port_free(port):
            raise _port_in_use(port, home)
        if (
            not moving
            and (max_models is None or saved.get("expose_max_models", True) == max_models)
            and (saved or not check_port)
        ):
            yield False
            return
        values = {"mode": DEFAULT_MODE, **saved, "port": port}
        if max_models is not None:
            values["expose_max_models"] = max_models
        settings, _ = gateway_settings(**values, environ={})
        if dry_run:
            yield True
            return
        previous = read_shared(path) if path.exists() else None
        _save_settings(root, settings)
        try:
            yield True
        except BaseException:
            (root / "gateway-settings.good.json").unlink(missing_ok=True)
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_text(path, previous)
            raise


def advertise_options(home: Path) -> dict[str, Any]:
    """The catalog-shaping settings of this home's managed gateway (ModelCatalog.advertise keywords).

    Read from the recorded settings without the lease; a home whose gateway never ran gets the
    defaults a managed start would use, so a local catalog snapshot matches the catalog route.
    """
    settings = _saved_settings(home)
    mode = DEPRECATED_MODES.get(settings.get("mode"), settings.get("mode"))
    window = settings.get("default_context_window")
    return {
        "plane": mode if mode in GATEWAY_PLANES else DEFAULT_MODE,
        "default_context_window": window if type(window) is int or window == "default" else None,
        "cloud_aliases": settings.get("expose_cloud_models") is True,
        "max_aliases": settings.get("expose_max_models") is not False,
    }


def lifecycle_marker(path):
    return re.fullmatch(
        r"(?:stop-[0-9a-f]{32}|gateway-update-[0-9a-f]{32}(?:[.](?:draining|idle|checking))?)", path.name
    )


def _clean_stale(root: Path) -> bool:
    """Remove the record and lifecycle signals of a dead owner under gateway.lock."""
    stale = [root / "managed.json", *root.glob("stop-*"), *root.glob("gateway-update-*")]
    removed = False
    for path in stale:
        if path.is_file() and (path.name == "managed.json" or lifecycle_marker(path)):
            path.unlink(missing_ok=True)
            removed = True
    return removed


def _wired(home: Path, port: int) -> bool:
    from .install_mcp import managed_auth, managed_usage_matches

    try:
        config = tomllib.loads(read_shared(home / "config.toml", encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except ValueError as exc:
        raise ValidationError("Invalid provider configuration.") from exc
    entry = config.get("model_providers", {}).get("dot_bridge", {})
    base = f"http://127.0.0.1:{port}/v1"
    return bool(
        config.get("model_provider") == "dot_bridge"
        and entry.get("base_url") == base
        and managed_usage_matches(entry, base)
        and not entry.get("experimental_bearer_token")
        and (
            ("auth" not in entry and entry.get("env_key") == "DOT_BRIDGE_HTTP_TOKEN")
            or (
                entry.get("auth") == managed_auth(home)
                and entry.get("requires_openai_auth") is False
                and "env_key" not in entry
            )
            or (entry.get("requires_openai_auth") is True and "env_key" not in entry and "auth" not in entry)
        )
        and entry.get("model_catalog_url") in (base + "/codex/models", base + "/codex/models/all")
    )


def _rotate_child_log(path: Path, keep: int = CHILD_LOG_KEEP) -> bool:
    """gateway-child.log -> .1 -> ... -> .keep, oldest dropped. False when a file is held open
    (the next start appends instead: crash history is never truncated)."""
    try:
        if not path.exists():
            return True
        oldest = path.with_name(f"{path.name}.{keep}")
        oldest.unlink(missing_ok=True)
        for n in range(keep - 1, 0, -1):
            older = path.with_name(f"{path.name}.{n}")
            if older.exists():
                atomic_replace(older, path.with_name(f"{path.name}.{n + 1}"))
        atomic_replace(path, path.with_name(f"{path.name}.1"))
    except OSError:
        return False
    return True


def _spawn_child(argv: list[str], log: Any, env: dict[str, str]) -> tuple[subprocess.Popen, bool | None]:
    """Start the managed child outside the caller's job when Windows allows it.

    Returns (process, job_breakaway): True broke away, False the job forbids it (ERROR_ACCESS_DENIED,
    retried inside the job and reported), None on POSIX (its own session instead).
    """
    common: dict[str, Any] = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
    if os.name != "nt":
        return subprocess.Popen(argv, start_new_session=True, **common), None
    flags = NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **common), True
    except OSError as exc:
        if getattr(exc, "winerror", None) != 5:
            raise
    return subprocess.Popen(argv, creationflags=flags, **common), False


def without_consent(home, settings):
    """Names of the pool members that came after the consent. Codex credits of theirs are never spent."""
    if not (settings.dot_pool and settings.allow_codex_credits):
        return []
    try:
        pool = _managed_pool(home, settings.dot_pool, require_sign_in=False)
    except (BridgeError, OSError):
        return []
    return [
        label
        for label, m in zip(pool.labels, pool.members, strict=True)
        if codex_account(m) not in settings.codex_accounts
    ]


def _second_payer_expected(home, settings):
    """Announce the other credits before the last Dot account is full. Nothing decides by this estimate."""
    from . import dot_limits

    try:
        pool = _managed_pool(home, settings.dot_pool, require_sign_in=False)
        at = dot_limits.pool_full_at([m.profile.codex_home for m in pool.members])
    except (BridgeError, OSError, ValueError):
        return None
    if at is None or at <= time.time():
        return None
    return dict(
        expected_at=datetime.fromtimestamp(at, timezone.utc).isoformat(),
        expected=f"Estimate: at the pace of the last hour every Dot account is full at {dot_limits.clock_text(at)}. "
        "Codex credits then pay for new messages.",
    )


def fallback_status(home, settings):
    """Messages are counted, not amounts, so no field may look like an amount."""
    from .gateway_share import Shares

    if not settings.codex_fallback_model:
        return {"enabled": False}
    from .gateway_share import CODEX
    from .http_server import HttpGatewayConfig

    out = dict(
        enabled=settings.codex_daily_limit != 0,
        model=settings.codex_fallback_model,
        limit_per_day=settings.codex_daily_limit,
    )
    with suppress(BridgeError):
        shares = Shares(home)
        places = shares.policies().get(CODEX, (0, None))[0] if shares.exists() else 0
        # A managed gateway has no option for the slots, so one account can take all places.
        out.update(places=places, slots_per_account=places or HttpGatewayConfig().slots)
    try:
        usage = Shares(home).fallback_usage(settings.codex_daily_limit)
    except BridgeError as exc:
        stops = " Until then no request goes on with Codex credits." if out["limit_per_day"] is not None else ""
        return dict(out, error=f"{exc}{stops}")
    expected = _second_payer_expected(home, settings) if out["enabled"] and usage["left"] != 0 else None
    return dict(
        out,
        **expected or {},
        answered_today=usage["used"],
        left_today=usage["left"],
        stepped_in_at=usage["since"],
        reason=usage["reason"],
        answered_by_reason=usage["reasons"],
        resets_at=usage["reset"],
        note=STARTS_NOTE if out["limit_per_day"] is not None else f"{STARTS_NOTE} {NO_LIMIT_NOTE}",
    )


def _advisories(settings: GatewaySettings, extra: dict[str, Any], home: Path) -> list[str]:
    """Every fallback, override or degraded seam in force, in words (status and start)."""
    out = list(version_advisories())
    if settings.codex_models or settings.codex_fallback_model:
        from .gateway_share import CODEX, Shares

        shares = Shares(home)
        if not shares.exists() or not shares.policies().get(CODEX, (0, None))[0]:
            out.append("No Codex places are open. Run gateway share set --codex --max 1.")
        if names := without_consent(home, settings):
            out.append(
                f"Nobody allowed Codex credits for {', '.join(names)}, so they are not spent. To allow them, repeat "
                "gateway configure with --allow-codex-credits."
            )
    if settings.fallback != "none":
        out.append(f"Fallback plane {settings.fallback} is on: refused turns are re-routed (each response says so).")
    overrides = settings.overrides()
    if overrides:
        out.append("Environment overrides in force: " + ", ".join(f"{k}={v}" for k, v in sorted(overrides.items())))
    if extra.get("job_breakaway") is False:
        out.append("The caller's job forbids breakaway: closing the terminal that started the gateway ends it.")
    refresh = extra.get("token_refresh") or {}
    if settings.idle_refresh_days:
        unit = "day" if settings.idle_refresh_days == 1 else "days"
        out.append(
            f"Idle credential refresh is configured for {settings.idle_refresh_days} {unit} of inactivity. "
            "It skips unknown or clock-skewed ages and stops if sign-in is required."
        )
    if refresh.get("available") is False:
        out.append(f"No codex binary for token refresh ({refresh.get('error_code')}); expiry will be an outage.")
    if extra.get("token_private") is False:
        out.append("managed-token.txt could not be restricted to this user (file system without ACLs?).")
    last = load_refresh_report(home)
    if last and last.get("status") == "failed":
        out.append(f"The last token refresh failed at {last.get('at')}: see .dot_bridge/refresh-last.json.")
    elif last and last.get("fallback_used"):
        out.append(f"The last token refresh needed a fallback ({last.get('strategy')}): see refresh-last.json.")
    return out


def _child_log_tail(path: Path) -> str:
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines()]
    except OSError:
        return ""
    lines = [line for line in lines if line]
    return lines[-1][:400] if lines else ""


def _code_version() -> str:
    """Distinguish checkout updates even when the package version hasn't changed."""
    digest = hashlib.sha256()
    package = Path(__file__).parent
    for path in sorted(package.rglob("*")):
        if path.suffix in {".py", ".json", ".toml", ".txt", ".yaml", ".yml"} and path.is_file():
            digest.update(path.relative_to(package).as_posix().encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return f"{__version__}+{digest.hexdigest()}"


def _wait_for_drain(root: Path) -> None:
    if not _wait_inactive(root, STOP_TIMEOUT_SECONDS):
        raise BridgeError("Gateway is finishing shutdown. Retry shortly.", code="gateway_busy")


def _request_update(pending: Path, proof: dict[str, Any] | bool) -> bool:
    """Ask this instance to drain. Only a released lease permits a new child."""
    idle = (
        isinstance(proof, dict) and proof.get("in_flight") == 0 and proof.get("idle_seconds", 0) >= UPDATE_IDLE_SECONDS
    )
    # A token issued just before the idle boundary needs time for its POST to arrive.
    # The monotonic clock is shared by processes on this host.
    atomic_write_text(pending, "0" if idle else str(time.monotonic() + UPDATE_IDLE_SECONDS))
    if not idle:
        return False
    # A request arriving after the probe vetoes the drain. Don't block auth on that turn.
    if not _wait_inactive(pending.parent, 1.0):
        if not pending.with_suffix(".draining").exists():
            return False
        _wait_for_drain(pending.parent)
    return True


def _activity(proof):
    if isinstance(proof, dict):
        count, idle = proof.get("in_flight"), proof.get("idle_seconds")
        if type(count) is int and count >= 0 and type(idle) in (float, int) and math.isfinite(idle) and idle >= 0:
            return {"in_flight": count, "idle_seconds": idle}
    return {"in_flight": None, "idle_seconds": None}


def _stop_if_idle(root, record, seconds):
    """Under gateway.lock, ask only this listener to stop. Never escalate to a forced stop."""
    instance = record["instance"]
    proof = _probe(record["port"], _reusable_token(root / "managed-token.txt"), instance)
    stats = _activity(proof)
    refusal = dict(stopped=False, refused=True, **stats)
    if stats["in_flight"] is None:
        return dict(refusal, warning="Could not verify gateway activity.")
    if stats["in_flight"] or stats["idle_seconds"] < seconds:
        return dict(refusal, warning="Gateway is busy or was recently active.")
    request = root / f"gateway-update-{instance}.idle"
    try:
        atomic_write_text(request, f"{seconds} {time.monotonic() + 2}")
        stopped = _wait_inactive(root, 2)
    finally:
        request.unlink(missing_ok=True)
        request.with_suffix(".checking").unlink(missing_ok=True)
    if not stopped:
        if not request.with_suffix(".draining").exists():
            return dict(refusal, warning="Listener did not confirm an idle stop. Check gateway status.")
        _wait_for_drain(root)
    _clean_stale(root)
    return dict(stopped=True, running=False, forced=False, **stats)


def _recorded_start(root: Path, record: dict[str, Any]) -> float | None:
    """Older records need proof of the exact managed child before escalation."""
    if os.name != "nt" or record.get("process_created") is not None:
        return record.get("process_created")
    import psutil

    try:
        proc = psutil.Process(record["pid"])
        started = proc.create_time()
        args = proc.cmdline()
        if args[1:8] == [
            "-P",
            "-m",
            "dot_bridge.gateway",
            "--codex-home",
            str(root.parent),
            "--instance",
            record["instance"],
        ]:
            return started
    except (OSError, psutil.Error):
        pass
    return None


def _stop_managed(root: Path, record: dict[str, Any]) -> bool:
    """Stop the active lease holder under gateway.lock. Return whether force was needed."""
    (root / f"stop-{record['instance']}").touch(mode=0o600)
    forced = not _wait_inactive(root, STOP_TIMEOUT_SECONDS)
    if forced:
        pid = record.get("pid")
        if isinstance(pid, int) and pid > 0 and _active(root):
            terminate_process_tree(pid, started=_recorded_start(root, record))
        if not _wait_inactive(root, 5.0):
            raise BridgeError("Gateway has not confirmed shutdown.", code="gateway_stop_timeout")
        _listener_ended(root)
    _clean_stale(root)
    return forced


def _stop_if_unused(home: Path) -> dict[str, Any]:
    """Observe and compare privately so setup never needs an instance identifier."""
    from .install_mcp import config_lock

    root = home / ".dot_bridge"
    path = root / "managed.json"
    if not path.is_file() or not _active(root):
        return {"stopped": False}
    expected = _read_record(path)["instance"]
    # Same lock order as provider_port. A provider switch cannot race the final check.
    with config_lock(home), FileLock(root / "gateway.lock", timeout=30):
        if not _active(root):
            return {"stopped": False}
        record = _read_record(path)
        if record["instance"] != expected:
            return {"stopped": False, "warning": "Gateway ownership changed during setup. Kept the new gateway."}
        if _provider_uses_gateway(home, record["port"]):
            return {"stopped": False, "warning": "The active provider uses this gateway. Kept it running."}
        _stop_managed(root, record)
        return {"stopped": True}


def _owner_revision(record: dict[str, Any]) -> str:
    return hashlib.sha256(record["instance"].encode()).hexdigest()


def _managed_pool(home, name, *, require_sign_in=True):
    from .profiles import MANAGED_PRINCIPAL, load_dot_pool, resolve_profile

    pool = load_dot_pool(resolve_profile(codex_home=home), name, require_sign_in=require_sign_in)
    if not pool or MANAGED_PRINCIPAL not in pool.principals:
        raise ValidationError("Pool must authorize managed-gateway. See dot_bridge pool create --help.")
    return pool


def _recent_pool_requests(path, pool):
    # Bound status cost independently of the lifetime of this gateway. Resolve only
    # slots from this revision, even if the same pool name was reused or reordered.
    from .fileio import access_lines

    try:
        lines = list(access_lines(path, limit=256 * 1024))
    except OSError:
        return []
    recent = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("pool_revision") != pool.revision[:16]:
            continue
        index = row.get("pool_index")
        if type(index) is int and 0 <= index < len(pool.labels) and type(row.get("status")) is int:
            request = dict(member=pool.labels[index], status=row["status"])
            if isinstance(row.get("ts"), str) and re.fullmatch(r"[0-9T:.-]{19,26}Z", row["ts"]):
                request["ts"] = row["ts"]
            recent.append(request)
            if len(recent) == 10:
                break
    return recent


def _pool_status(home, name):
    from .dot_limits import health
    from .post_install import sign_in_step
    from .profiles import signed_out

    try:
        pool = _managed_pool(home, name, require_sign_in=False)
        members = []
        for label, member in zip(pool.labels, pool.members, strict=True):
            state = health(member.profile.codex_home)
            fields = (
                "availability",
                "reset_source",
                "reset_precision",
                "reset_basis",
                "retry_after",
                "retry_after_source",
                "probe_due",
            )
            row = dict(
                name=label,
                state=state.get("state", "unknown"),
                reset_at=state.get("reset_at"),
                **{key: state[key] for key in fields if key in state},
            )
            if signed_out(member.profile.codex_home):
                row.update(state="signed_out", next_step=f"Run `{sign_in_step(member.profile.codex_home).command}`.")
            members.append(row)
        return dict(
            name=name,
            members=members,
            recent_requests=_recent_pool_requests(home / ".dot_bridge" / "gateway-access.jsonl", pool),
        )
    except (BridgeError, OSError, ValueError):
        return dict(name=name, error="Check pool consent, profile labels and member logins.")


def manage(
    home: Path,
    action: str,
    mode: str | None = None,
    port: Any = None,
    *,
    environ: Mapping[str, str] | None = None,
    rotate_token: bool = False,
    expected_owner: str | None = None,
    if_idle: int | None = None,
    machine_start: bool = False,
    maintenance: str | None = None,
    expected_instance: str | None = None,
    allow_older_release: bool = False,
    **options: Any,
) -> dict[str, Any]:
    """Serialize lifecycle and token reads under the same per-home lock."""
    if action not in ("start", "status", "stop", "configure", "token"):
        raise ValidationError("Expected gateway start, status, stop, configure or token.")
    if if_idle is not None and (action != "stop" or type(if_idle) is not int or if_idle < 0):
        raise ValidationError("--if-idle requires gateway stop and a nonnegative number of seconds.")
    if rotate_token and action != "start":
        raise ValidationError("--rotate-token applies to gateway start only.")
    if expected_owner is not None and action != "configure":
        raise ValidationError("--expected-owner applies to gateway configure only.")
    from .catalog import read_home_config
    from .desktop import backend_state
    from .gateway_share import pause_report

    root = home / ".dot_bridge"
    _ensure_private_dir(root)
    with FileLock(str(root / "gateway.lock"), timeout=30):
        if maintenance:
            from .distribution import installed_command

            saved = _saved_settings(home)
            if not saved.get("port") or not _wired(home, saved["port"]):
                return {"refused": True, "reason": "gateway is no longer pinned"}
            if _active(root):
                owner = _read_record(root / "managed.json")
                if (
                    owner.get("install_launcher") != str(installed_command())
                    or owner["port"] != saved["port"]
                    or (expected_instance and owner["instance"] != expected_instance)
                ):
                    return {"refused": True, "reason": "gateway ownership changed"}
                if maintenance == "health":
                    proof = _probe(owner["port"], _reusable_token(root / "managed-token.txt"), owner["instance"])
                    if proof is not False:
                        return {"refused": True, "reason": "Gateway recovered or is temporarily busy."}
                if maintenance == "start":
                    return {"refused": True, "reason": "a gateway already owns this profile"}
            elif action == "stop":
                return {"refused": True, "reason": "owner exited"}
        if action == "stop":
            # Validate explicit requests independently of the provider and saved settings.
            if mode is not None or port is not None:
                gateway_settings(
                    mode,
                    port if port is not None else PORT_LIMITS[0],
                    allow_codex_credits=options.get("allow_codex_credits"),
                    environ={},
                )
            if not _active(root):
                return {
                    "running": False,
                    "healthy": False,
                    "stale_cleaned": _clean_stale(root),
                    **({"stopped": False} if if_idle is not None else {}),
                }
            record = _read_record(root / "managed.json")
            if if_idle is not None:
                return _stop_if_idle(root, record, if_idle)
            forced = _stop_managed(root, record)
            match = False
            try:
                saved = _saved_settings(home) if port is None else {}
                requested, _ = gateway_settings(
                    **{
                        **saved,
                        **{k: v for k, v in options.items() if v is not None},
                        "mode": mode or saved.get("mode", DEFAULT_MODE),
                        "port": port if port is not None else saved.get("port"),
                        "environ": environ,
                    }
                )
                match = requested.serve_settings() == record["settings"]
            except (BridgeError, OSError, ValueError, TypeError):
                pass
            return dict(
                running=False,
                healthy=False,
                forced=forced,
                mode=record["mode"],
                port=record["port"],
                settings=record["settings"],
                settings_match=match,
            )
        profile = backend_state(home, read_home_config(home))
        token_only = action == "token"
        options = {key: value for key, value in options.items() if value is not None}
        opted_in = not token_only and options.get("allow_codex_credits") is True
        settings_env = environ
        ignored: list[str] = []
        if machine_start:
            if action != "start":
                raise ValidationError("Machine gateway startup requires the start action.")
            saved = _saved_settings(home)
            require_dot_settings(saved)
            if _active(root):
                record = _read_record(root / "managed.json")
                require_dot_settings(record)
                require_dot_settings(record["settings"])
                if not _probe(record["port"], _reusable_token(root / "managed-token.txt"), record["instance"]):
                    raise BridgeError("The profile gateway did not answer its health check.", code="gateway_unhealthy")
                return dict(running=True, healthy=True, settings=record["settings"], port=record["port"])
            options = dict(saved)
            mode = options.pop("mode", DEFAULT_MODE)
            port = options.pop("port", None)
            if port is None:
                port = next((p for p in range(18426, 18541) if _port_free(p)), None)
                if port is None:
                    raise ValidationError(
                        "No free machine gateway port. Configure one with dot_bridge gateway configure --port PORT."
                    )
            settings_env = {}
        elif token_only:
            match = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/v1", profile.get("base_url") or "")
            if not match or profile["backend"] != "dots":
                raise ValidationError("gateway token requires this home's managed loopback provider.")
            expected = int(match[1])
            if _active(root):
                running = _read_record(root / "managed.json")
                if (
                    credit_order.ordered_worker(running.get("settings", {}))
                    and running["port"] == expected
                    and port in (None, expected)
                ):
                    token = _reusable_token(root / "managed-token.txt")
                    proof = _probe(expected, token, running["instance"])
                    if token and isinstance(proof, dict) and proof.get("credit_order"):
                        return {"token": token}
                    raise ValidationError("The ordered gateway did not confirm its policy. Check gateway status.")
            options = _saved_settings(home)
            # Our gateway runs: what it does counts, not what its next start would do.
            require_dot_settings(_read_record(root / "managed.json")["settings"] if _active(root) else options)
            if options:
                settings_env = {}
            mode = options.pop("mode", DEFAULT_MODE)
            if options.pop("port", expected) != expected or port not in (None, expected):
                raise ValidationError("Gateway port mismatch. Run profile setup for this home.")
            port = expected
            action = "start"
        elif port is None and (
            action != "configure"
            or any(
                k in options
                for k in (
                    "dot_pool",
                    "no_dot_pool",
                    "codex_models",
                    "no_codex_models",
                    "codex_fallback_model",
                    "codex_daily_limit",
                    "no_codex_fallback",
                )
            )
        ):
            saved = _saved_settings(home, ignored=ignored)
            port = saved.pop("port", None)
            if port is None:
                configured = re.fullmatch(r"http://127\.0\.0\.1:(\d{1,5})/v1", profile.get("base_url") or "")
                if not configured:
                    if action == "status" and (pauses := pause_report(home)):
                        return dict(
                            **pauses,
                            running=None,
                            healthy=None,
                            advisories=["No saved gateway port. Pass --port PORT to check a managed gateway."],
                        )
                    raise ValidationError("No saved gateway port. See 'Your first gateway' in the README for --port.")
                port = int(configured[1])
            saved_mode = saved.pop("mode", DEFAULT_MODE)
            if mode is None:
                mode = saved_mode
            if action == "start" and not opted_in and not _pool_credits(dict(saved, mode=mode)):
                saved.pop("allow_codex_credits", None)
                require_dot_settings({**saved, "mode": mode})
            options = {**saved, **options}
            settings_env = {}
        elif port is not None:
            # cg_profile supplies an explicit port even for ordinary restarts. Its
            # serve options replace the defaults, but only --no-dot-pool revokes pooling.
            try:
                saved = _saved_settings(home, ignored=ignored)
            except ValidationError:
                saved = {}  # Preserve explicit-port repair of malformed settings.
            if "dot_pool" in saved:
                options.setdefault("dot_pool", saved["dot_pool"])
            if _pool_credits(saved):
                for key in ("codex_models", "codex_fallback_model", "codex_daily_limit", "codex_accounts"):
                    if key in saved:
                        options.setdefault(key, saved[key])
                options.setdefault("allow_codex_credits", True)
        cleared = False
        if options.pop("no_codex_models", False) or options.get("no_dot_pool"):
            cleared = bool(options.pop("codex_models", None))
        if options.pop("no_codex_fallback", False) or options.get("no_dot_pool"):
            cleared = bool(options.pop("codex_fallback_model", None)) or cleared
            options.pop("codex_daily_limit", None)
        if options.get("codex_daily_limit") == NO_LIMIT:
            options["codex_daily_limit"] = None
        if cleared and not (options.get("codex_models") or options.get("codex_fallback_model")):
            options.pop("allow_codex_credits", None)
        if options.pop("no_dot_pool", False):
            options.pop("dot_pool", None)
        if options.get("usage_passthrough") is None or (action != "configure" and profile["auth_mode"] != "signed_in"):
            options["usage_passthrough"] = False
        settings, notes = gateway_settings(mode, port, environ=settings_env, **options)
        if action == "configure":
            if settings.dot_pool:
                before = None
                with suppress(ValidationError):  # Malformed settings are repaired below, and name no pool.
                    before = _saved_settings(home).get("dot_pool")
                settings = _with_consent(
                    settings, _managed_pool(home, settings.dot_pool), named=opted_in, before=before
                )
            owner = _read_record(root / "managed.json") if _active(root) else None
            if expected_owner is not None and (not owner or expected_owner != _owner_revision(owner)):
                raise ValidationError("Gateway ownership changed. Check status before migrating the port.")
            if owner and owner["port"] != settings.port:
                if expected_owner is None:
                    raise ValidationError("Stop this home's running gateway before changing its port.")
                if not _port_free(settings.port):
                    raise _port_in_use(settings.port, home)
                # The settings must be writable before the observed child is disturbed.
                path = root / "gateway-settings.json"
                previous = read_shared(path) if path.exists() else None
                changed = _save_settings(root, settings)
                try:
                    _stop_managed(root, owner)
                except (BridgeError, OSError):
                    (root / "gateway-settings.good.json").unlink(missing_ok=True)
                    if previous is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write_text(path, previous)
                    raise
                return {"changed": changed, "stopped": True}
            out = {"changed": _save_settings(root, settings)}
            if settings.codex_fallback_model and settings.codex_daily_limit is None:
                out["note"] = NO_LIMIT_NOTE
            return out
        path = root / "managed.json"
        token_path = root / "managed-token.txt"
        wired = _wired(home, settings.port)
        requested = settings.serve_settings()
        out: dict[str, Any] = dict(
            mode=settings.mode,
            fallback=settings.fallback,
            port=settings.port,
            settings=requested,
            wired=wired,
            running=False,
            serving=None,
            healthy=False,
            # dots (the bridge is the default provider) or codex (`dot_bridge use codex`): cg_profile skips
            # the gateway for a codex profile instead of refusing to launch it.
            backend=profile["backend"],
            explicit_openai=profile["explicit_openai"],
            auth_mode=profile["auth_mode"],
            usage_passthrough=settings.usage_passthrough,
            passthrough_healthy=False,
        )
        if action in ("start", "status"):
            from .dot_limits import quota

            out["dot_quota"] = quota(home)
        if action == "status":
            from .model_health import refused_models

            out = {**pause_report(home), **out}

            if refused := refused_models(home):
                out["refused_models"] = refused
            out.update(_activity(None))
        if action == "status" and ignored:
            out["ignored_settings"] = ignored
        if notes:
            out["deprecations"] = notes
        checkout_version = _code_version()
        out.update(running_version=None, checkout_version=checkout_version, update_pending=False)
        active = _active(root)
        if active:
            record = _read_record(path)
            if action == "start" and not opted_in and not _pool_credits(record["settings"]):
                require_dot_settings(record)
                require_dot_settings(record["settings"])
            pending = root / f"gateway-update-{record['instance']}"
            from .distribution import installed_command

            owner = record.get("install_launcher")
            different_install = bool(owner and Path(owner) != installed_command())
            if token_only and not different_install:
                # Cancel a queued update if the checkout reverted. If the accept loop
                # already claimed it, wait for cleanup instead of probing a closing socket.
                pending.unlink(missing_ok=True)
                if pending.with_suffix(".draining").exists():
                    _wait_for_drain(root)
                    active = False
        note = record.get("after_crash") if active else None
        if note and action == "start" and not token_only and (note["pays"] == "nobody" or opted_in):
            # This word of the user repairs it. The gateway that it replaces refuses, or lacks these credits.
            _stop_managed(root, record)
            active = False
        if active:
            same_endpoint = record["port"] == settings.port and record["mode"] == settings.mode
            token = _reusable_token(token_path)
            out.update(
                running=True,
                owner_revision=_owner_revision(record),
                fallback=record["settings"].get("fallback", settings.fallback),
                settings=record["settings"],
                mode=record["mode"],
                port=record["port"],
                settings_match=same_endpoint and record["settings"] == requested,
                token_refresh=dict(record.get("token_refresh", {"available": None}), last=load_refresh_report(home)),
                job_breakaway=record.get("job_breakaway"),
                token_private=record.get("token_private"),
            )
            if action == "start" and rotate_token:
                raise BridgeError(
                    "The gateway is running; --rotate-token needs it stopped. Stop it, start it with "
                    "--rotate-token, then update clients using a static bearer.",
                    code="gateway_running",
                )
            running = _running_settings(record, settings)
            out["overrides"] = running.overrides()
            out["advisories"] = _advisories(running, out, home)
            if note:
                out["after_crash"] = note
                out["advisories"].insert(0, f"{note['why']} Paid by: {note['pays']}. Run {note['command']}")
            proof = _probe(record["port"], token, record["instance"])
            if proof is None and action == "start":
                raise BridgeError("Gateway is busy. Retry shortly.", code="gateway_busy")
            out.update(healthy=bool(proof), serving="gateway" if proof else None)
            if action == "status":
                out.update(_activity(proof))
            if isinstance(proof, dict):
                out["crash_count"] = proof.get("crash_count", 0)
                if waits := proof.get("fork_queue"):
                    out.update(fork_queue=waits, queue_scope="gateway")
                if placement := proof.get("last_placement"):
                    out["last_placement"] = placement
                if "credit_order" in proof:
                    out["credit_order"] = proof["credit_order"]
                if waits := proof.get("limit_wait"):
                    out["limit_wait"] = waits
                if rejected := proof.get("refused_desktop_version"):
                    out["advisories"].append(
                        f"ASB client version {rejected} was refused. "
                        "Set DOT_BRIDGE_CODEX_DESKTOP_VERSION to a supported version and restart the gateway."
                    )
            running_version = record.get("code_version")
            if running_version and isinstance(proof, dict):
                running_version = proof.get("code_version", running_version)
            out.update(
                running_version=running_version,
                install_launcher=owner,
                different_install=different_install,
                update_pending=not different_install and running_version != checkout_version,
            )
            if same_endpoint and settings.usage_passthrough and out["healthy"] and wired and running.usage_passthrough:
                out["passthrough_healthy"] = passthrough_health(settings.port, record["instance"])["healthy"]
            if action != "start":
                if running.dot_pool:
                    out["codex_fallback"] = fallback_status(home, running)
                if (
                    running.codex_fallback_model != settings.codex_fallback_model
                    or running.codex_daily_limit != settings.codex_daily_limit
                ):
                    out["configured_codex_fallback"] = fallback_status(home, settings)
                if tuple(running.codex_models) != settings.codex_models:
                    out["configured_codex_models"] = list(settings.codex_models)
                if running.dot_pool != settings.dot_pool:
                    out["configured_dot_pool"] = settings.dot_pool
                if running.dot_pool:
                    out["dot_pool"] = _pool_status(home, running.dot_pool)
                if proof is None:
                    out.update(
                        error="Gateway is busy. Retry dot_bridge gateway status shortly.", error_code="gateway_busy"
                    )
                    out["advisories"].append(out["error"])
                elif not proof:
                    _warn_occupied(out, record["port"], home)
                if settings.port != record["port"]:
                    _warn_occupied(out, settings.port, home)
                return out
            if not token_only and (settings.port != record["port"] or not proof) and not _port_free(settings.port):
                raise _port_in_use(settings.port, home)
            # Only the profile's leased child can be replaced. A stale record alone
            # falls through to the ordinary free-port check, never to a PID kill.
            can_repair = token_only and not different_install and wired and record["port"] == settings.port
            if can_repair and not out["healthy"]:
                _stop_managed(root, record)
            else:
                if not token_only and not out["settings_match"]:
                    raise BridgeError(
                        "The running gateway uses different settings. Stop it and start again to apply them.",
                        code="gateway_settings_changed",
                    )
                if not (wired and out["healthy"]):
                    raise BridgeError(
                        "Running gateway or provider wiring is unhealthy. Check gateway status.",
                        code="gateway_unhealthy",
                    )
                if not token_only:
                    _save_settings(root, settings)
                    return out
                # An older installation never replaces a newer gateway that runs.
                if not out["update_pending"] or newer_release(home) or not _request_update(pending, proof):
                    return {"token": token}
        if _clean_stale(root):
            out["stale_cleaned"] = True
        out["overrides"] = settings.overrides()
        if action != "start":
            if settings.dot_pool:
                out["dot_pool"] = _pool_status(home, settings.dot_pool)
                out["codex_fallback"] = fallback_status(home, settings)
            out["advisories"] = _advisories(settings, out, home)
            _warn_occupied(out, settings.port, home)
            return out
        if not _port_free(settings.port):
            raise _port_in_use(settings.port, home)
        if not wired and not machine_start:
            raise ValidationError("Run install-provider --set-default for the same home and loopback port first.")
        claim_release(home, allow_older=allow_older_release)
        try:
            refresh_codex, source = locate_refresh_codex(settings.codex_bin)
            token_refresh: dict[str, Any] = {"available": True, "source": source}
        except AuthError as exc:
            if settings.codex_bin is not None:
                raise
            refresh_codex, token_refresh = None, {"available": False, "error_code": exc.code}
        instance = secrets.token_hex(16)
        # Keep the token for existing clients unless rotation was explicitly requested.
        # A new token is minted only when none exists, it is malformed, or rotation is requested.
        token = None if rotate_token else _reusable_token(token_path)
        rotated = token is None
        if token is None:
            token = secrets.token_hex(32)
        # The provider auth command runs as the owner.
        token_private = bool(atomic_write_text(token_path, token, private=True))
        from .distribution import installed_command

        record = dict(
            install_launcher=str(installed_command()),
            version=RECORD_VERSION,
            code_version=checkout_version,
            instance=instance,
            port=settings.port,
            mode=settings.mode,
            settings=requested,
            token_refresh=token_refresh,
            token_private=token_private,
            starting=True,  # Until it has answered once and its settings are saved.
        )
        profiles = bridge_env.get("CG_PROFILES_CONFIG")
        if profiles and not settings.dot_pool:
            # Only a pool that a later graceful restart turns on needs it. The child does not get it before.
            record["profiles_config"] = profiles
        atomic_write_text(path, json.dumps(record))
        log_path = root / "gateway-child.log"
        log_rotated = _rotate_child_log(log_path)
        env = child_env(home, refresh_codex, environ, settings.overrides())
        if settings.dot_pool and (config := profiles):
            # Claude and fleet can request an on-demand launch with a scrubbed environment.
            env["CG_PROFILES_CONFIG"] = config
        with open(log_path, "ab", opener=private_opener) as log:
            proc, breakaway = _spawn_child(child_argv(home, instance, settings), log, env)
        record.update(pid=proc.pid, job_breakaway=breakaway)
        if os.name == "nt":
            record["process_created"] = windows_start(proc.pid)
        atomic_write_text(path, json.dumps(record))
        extra = dict(
            token_refresh=dict(token_refresh, last=load_refresh_report(home)),
            job_breakaway=breakaway,
            token_private=token_private,
        )
        if rotate_token:
            extra["token_rotated"] = rotated
        if not log_rotated:
            extra["log_rotation"] = "skipped: a previous log is held open; appended instead"
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        owner_seen = False
        while proc.poll() is None:
            owns_home = _active(root)
            if owns_home and not owner_seen:
                # The supervisor has claimed the home. Its listener now has to start and answer the health probe.
                owner_seen = True
                deadline = time.monotonic() + START_TIMEOUT_SECONDS
            if owns_home and _probe(settings.port, token, instance):
                done = dict(out, running=True, healthy=True, serving="gateway", settings_match=True, **extra)
                done.update(
                    running_version=checkout_version,
                    install_launcher=record["install_launcher"],
                    different_install=False,
                    crash_count=0,
                    update_pending=False,
                    owner_revision=_owner_revision(record),
                )
                if settings.usage_passthrough:
                    done["passthrough_healthy"] = passthrough_health(settings.port, instance)["healthy"]
                done["advisories"] = _advisories(settings, done, home)
                if not token_only or not (root / "gateway-settings.json").is_file():
                    _save_settings(root, settings)
                del record["starting"]
                atomic_write_text(path, json.dumps(record))
                return {"token": token} if token_only else done
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if proc.poll() is None:
            # Graceful first: the child honours its stop file and closes its dispatcher.
            (root / f"stop-{instance}").touch(mode=0o600)
            if not _wait_inactive(root, STARTUP_STOP_GRACE_SECONDS) or proc.poll() is None:
                # sys.executable may be a venv launcher with the interpreter as its child: end the tree.
                terminate_process_tree(proc)
            proc.wait(timeout=5)
        _wait_inactive(root, 5.0)
        path.unlink(missing_ok=True)
        detail = _child_log_tail(log_path)
        if not _port_free(settings.port):
            raise _port_in_use(settings.port, home)
        raise BridgeError(
            "Gateway startup failed. Check the bridge installation and .dot_bridge/gateway-child.log."
            + (f" Last line: {detail}" if detail else ""),
            code="gateway_start_failed",
        )


def _running_settings(record: dict[str, Any], requested: GatewaySettings) -> GatewaySettings:
    """The settings the running child was started with (a newer bridge's unknown keys fall back
    to the requested settings, so status still answers)."""
    known = {f.name for f in fields(GatewaySettings)}
    values = {k: v for k, v in record["settings"].items() if k in known}
    if isinstance(values.get("worker_strategy"), list):
        values["worker_strategy"] = tuple(values["worker_strategy"])
    try:
        return GatewaySettings(**{**values, "mode": record["mode"], "port": record["port"]})
    except TypeError:
        return requested


def confirm_wait(value: float) -> float:
    if type(value) not in (float, int) or not 0 <= value <= sys.float_info.max:
        raise ValidationError(
            "Invalid confirmation wait. Set --confirm-wait-seconds to a finite number of seconds starting at zero."
        )
    return float(value)


def add_confirm_wait_argument(parser: argparse.ArgumentParser, *, managed: bool) -> None:
    def seconds(value: str) -> float:
        try:
            return confirm_wait(float(value))
        except ValidationError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    parser.add_argument(
        "--confirm-wait-seconds",
        type=seconds,
        default=None if managed else DEFAULT_CONFIRM_WAIT,
        help="Set the streaming confirmation wait in seconds (default 8). Use 0 to skip the wait.",
    )


def limit_wait_seconds(value: float) -> float:
    if type(value) not in (float, int) or not 0 <= value <= MAX_LIMIT_WAIT:
        raise ValidationError(f"Set --limit-wait to 0 or to at most {MAX_LIMIT_WAIT:g} seconds.")
    return float(value)


def add_limit_wait_argument(parser: argparse.ArgumentParser, *, default: float | None = None) -> None:
    def seconds(value: str) -> float:
        try:
            return limit_wait_seconds(float(value))
        except ValidationError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    parser.add_argument(
        "--limit-wait",
        type=seconds,
        metavar="SECONDS",
        default=default,
        help="Hold a streaming request this long while a Dot usage limit lasts, then send it "
        f"(default {DEFAULT_LIMIT_WAIT:g}). Use 0 to refuse it at once.",
    )


def add_older_release_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-older-release",
        action="store_true",
        help="Start although a newer dot_bridge served this home last. Its newer settings and limits then do not apply.",
    )


def _positive_days(value: str) -> int:
    days = int(value)
    if days <= 0:
        raise argparse.ArgumentTypeError("Use a positive whole number of days or --no-idle-refresh.")
    return days


def add_idle_refresh_argument(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--idle-refresh-days",
        metavar="N",
        type=_positive_days,
        help="Refresh only after N whole days of inactivity and credential age (default off).",
    )
    group.add_argument(
        "--no-idle-refresh", dest="idle_refresh_days", action="store_const", const=0, help="Disable idle refresh."
    )


NO_LIMIT_NOTE = "No daily number is set: Codex answers as long as its places and its own limit allow. --codex-daily-limit N sets one."
STARTS_NOTE = "Each message that Codex answers counts as one. This is no amount: one message can cost any amount."


def add_pool_fallback(parser, *, managed=False):
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--codex-fallback-model",
        metavar="MODEL",
        help="When every pool member is limited, paused or switched off at the service, continue new requests on "
        "Codex credits. Uses the same model if Codex has it, otherwise MODEL. Requires --allow-codex-credits.",
    )
    if managed:
        group.add_argument("--no-codex-fallback", action="store_true", help="Turn off pool fallback to Codex credits.")
    parser.add_argument(
        "--codex-daily-limit",
        type=daily_limit,
        metavar="N",
        help="Most messages per UTC day that Codex credits answer for --codex-fallback-model, over all gateways of this "
        "home. Without it there is no such number, and `none` takes one away. 0 switches the step off. Each message "
        "that Codex answers counts as one, also each separate request of a program, like a title. One message can cost "
        "any amount.",
    )


def add_gateway_arguments(parser: argparse.ArgumentParser) -> None:
    """`dot_bridge gateway` options, mirroring the settings cg_profile passes."""
    parser.add_argument(
        "action",
        choices=("start", "status", "stop", "restart", "share", "token", "configure", "autostart"),
        help="Profile gateway operation, including token management and autostart registration.",
    )
    parser.add_argument(
        "registration",
        nargs="?",
        choices=("enable", "disable", "status", "check", "set", "list", "remove", "pause", "resume", "grant"),
        help="Autostart registration or share operation. Pause an account to stop new turns on both credit types. Resume to restore its limit.",
    )
    parser.add_argument(
        "--credits",
        choices=("dot", "codex", "both"),
        help="Credits to pause or resume for this account (default both).",
    )
    parser.add_argument(
        "--allow-last", action="store_true", help="Confirm pausing the last account for the selected credits."
    )
    subject = parser.add_mutually_exclusive_group()
    subject.add_argument(
        "--token-file",
        action="append",
        metavar="FILE",
        help="Show pool principal IDs for this file with gateway share grant. Repeat for more files.",
    )
    subject.add_argument("--client", help="Name of a bearer token for gateway share.")
    subject.add_argument("--account", help="Pool member profile name for gateway share.")
    subject.add_argument(
        "--codex",
        action="store_true",
        help="For gateway share: the models of serve --codex-model, over all accounts. Closed until you set --max.",
    )
    parser.add_argument(
        "--max", dest="maximum", type=int, help="Maximum active conversations. Zero closes new admissions."
    )
    parser.add_argument("--until", help="Expire the share limit at this ISO 8601 time with UTC offset.")
    parser.add_argument(
        "--graceful", action="store_true", help="Restart on the same listening socket and drain active requests."
    )
    parser.add_argument(
        "--drain-seconds",
        type=float,
        metavar="SECONDS",
        help="For restart --graceful: end requests that still run on the old process after this time (default 14400). "
        "The new process serves all new requests at once.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview autostart registration or an account pause or resume."
    )
    guard = parser.add_mutually_exclusive_group()
    guard.add_argument("--if-unused", action="store_true", help="Stop only an unused, unchanged managed gateway.")
    guard.add_argument(
        "--if-idle",
        type=int,
        metavar="SECONDS",
        help="Stop only after this many idle seconds and zero requests in flight. Exit 1 on refusal.",
    )
    parser.add_argument("--owner-only", action="store_true", help="For status, check only the managed child lease.")
    parser.add_argument(
        "--expected-owner",
        help="Configure a port move only for the owner_revision returned by gateway status.",
    )
    parser.add_argument(
        "--mode",
        choices=(*GATEWAY_PLANES, *DEPRECATED_MODES),
        help=f"Turn route before client overrides: saved mode or {DEFAULT_MODE}. worker and room spend Dot credits. "
        "subagent spends Codex credits and needs --allow-codex-credits.",
    )
    parser.add_argument(
        "--port", type=int, help="Configure requires a port unless changing the pool on a configured gateway."
    )
    add_pool_fallback(parser, managed=True)
    pools = parser.add_mutually_exclusive_group()
    models = parser.add_mutually_exclusive_group()
    models.add_argument(
        "--codex-model",
        action="append",
        metavar="MODEL",
        help="Configure a pool model billed to Codex. Repeat for more models. Requires --allow-codex-credits.",
    )
    models.add_argument("--no-codex-models", action="store_true", help="Clear the pool's Codex models.")
    pools.add_argument("--dot-pool", help="Profile pool this profile gateway uses from its next start.")
    pools.add_argument("--no-dot-pool", action="store_true", help="Configure single-profile routing.")
    # subagent stays a choice so its refusal can explain the ruling instead of argparse's "invalid choice".
    parser.add_argument(
        "--fallback",
        choices=(*FALLBACK_PLANES, "subagent"),
        help="Fallback turn route: none (default) or room (Dot credits). Use --credit-order for usage refusals, or "
        "--codex-fallback-model for a pool.",
    )
    parser.add_argument(
        "--allow-codex-credits",
        action="store_true",
        default=None,
        help="Allow Codex credits for --mode subagent, an explicit credit order or configured pool routes.",
    )
    parser.add_argument(
        "--max-body-mib", type=int, help="Bridge limit for request bodies in MiB (default 64, range 1-256)."
    )
    parser.add_argument(
        "--rate-limit-per-minute", type=int, help="Bridge limit on requests per minute per principal (default 600)."
    )
    add_idle_refresh_argument(parser)
    add_confirm_wait_argument(parser, managed=True)
    credit_order.add_arguments(parser, managed=True)
    add_limit_wait_argument(parser)
    parser.add_argument(
        "--worker-turn-timeout",
        type=float,
        help=f"Worker turn limit in seconds, excluding client tool waits (default {DEFAULT_TURN_TIMEOUT_S:g}).",
    )
    parser.add_argument("--default-model", help="Model used when the client omits it.")
    parser.add_argument("--default-effort", help="Reasoning effort used when the client omits it.")
    from .sessions import cli_window

    parser.add_argument(
        "--default-context-window", type=cli_window, help="Context window used when the client omits it."
    )
    parser.add_argument(
        "--codex-bin", help="codex binary tried first for token refresh (then the packaged app, then PATH)."
    )
    parser.add_argument(
        "--rotate-token",
        action="store_true",
        help="start: mint a new managed token (the gateway must be stopped).",
    )
    add_older_release_argument(parser)
    parser.add_argument(
        "--worker-strategy",
        action="append",
        choices=WORKER_STRATEGIES,
        help="Worker strategies to try in order. Repeat as for serve --worker-strategy.",
    )
    parser.add_argument(
        "--worker-max",
        type=int,
        help="Bridge limit on concurrent Dot worker turns per profile (default 16). See serve --worker-max.",
    )
    parser.add_argument(
        "--worker-environment",
        choices=("none", "managed"),
        help="Choose client tools only or tools in the Dot worker container. For pc_readonly use serve.",
    )
    parser.add_argument(
        "--log-model-name",
        dest="log_model_names",
        action="append",
        help="Allow this exact public label in access logs even on refusal. Repeat for multiple names.",
    )
    parser.add_argument(
        "--expose-cloud-models",
        action="store_true",
        default=None,
        help="Also list <slug>-cloud models in /v1/codex/models for container Dot worker turns (Dot credits). "
        "See serve --expose-cloud-models.",
    )
    parser.add_argument(
        "--usage-passthrough",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Relay signed-in ChatGPT Desktop /backend-api/* requests and patch the usage response "
        "(experimental, off by default).",
    )
    parser.add_argument("--no-max-models", action="store_true", help="Hide -max picker entries.")
    parser.add_argument("--worker-spares", type=int, help="Warm spare workers (DOT_BRIDGE_WORKER_SPARES, 0..4).")
    parser.add_argument(
        "--worker-subagents", choices=WORKER_SUBAGENT_POLICIES, help="Sub-agent policy (DOT_BRIDGE_WORKER_SUBAGENTS)."
    )
    parser.add_argument("--codex-cli-version", help="Claimed Codex CLI version (DOT_BRIDGE_CODEX_CLI_VERSION).")
    parser.add_argument(
        "--desktop-version", help="ASB client version in the user agent (DOT_BRIDGE_CODEX_DESKTOP_VERSION)."
    )
    parser.add_argument("--client-version", help="Catalog client_version (DOT_BRIDGE_OAI_CLIENT_VERSION).")


def run_gateway_command(home: Path, args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "allow_last", False) and not (args.action == "share" and args.registration == "pause"):
        raise ValidationError("--allow-last requires gateway share pause.")
    if getattr(args, "credits", None) and not (
        args.action == "share" and args.registration in ("pause", "resume", "grant")
    ):
        raise ValidationError("--credits requires gateway share pause or resume.")
    models = getattr(args, "codex_model", None)
    clear = getattr(args, "no_codex_models", False)
    fallback_options = {
        key: getattr(args, key)
        for key in ("codex_fallback_model", "codex_daily_limit", "no_codex_fallback")
        if getattr(args, key, None) is not None and getattr(args, key) is not False
    }
    if (models or clear or fallback_options) and (args.action != "configure" or getattr(args, "no_dot_pool", False)):
        raise ValidationError("Use gateway configure with a Dot pool to change Codex models.")
    if args.action in ("share", "restart") and any(
        getattr(args, name, None) not in (None, False)
        for name in ("owner_only", "if_unused", "expected_owner", "rotate_token")
    ):
        raise ValidationError("Status, stop and configuration options do not apply to gateway share or restart.")
    if (
        getattr(args, "dry_run", False)
        and args.action != "autostart"
        and not (args.action == "share" and args.registration in ("pause", "resume", "grant"))
    ):
        raise ValidationError("Use --dry-run with autostart or gateway share pause or resume.")
    if args.action in ("share", "restart") and getattr(args, "if_idle", None) is not None:
        raise ValidationError("--if-idle requires gateway stop.")
    if (getattr(args, "token_file", None) or getattr(args, "registration", None) == "grant") and (
        args.action,
        args.registration,
    ) != ("share", "grant"):
        raise ValidationError("Use gateway share grant --token-file FILE.")
    if args.action == "share":
        if args.graceful or args.port is not None or getattr(args, "drain_seconds", None) is not None:
            raise ValidationError("Share limits apply to the profile. Omit --port, --graceful and --drain-seconds.")
        from .gateway_share import command

        return command(home, args)
    if any(getattr(args, key, None) is not None for key in ("client", "account", "maximum", "until")):
        raise ValidationError("Client and account limits require gateway share.")
    if args.action == "autostart" and args.registration in ("set", "list", "remove", "pause", "resume", "grant"):
        raise ValidationError("Choose gateway autostart enable, disable, status or check.")
    if args.action == "restart" or getattr(args, "graceful", False):
        if args.action != "restart" or not args.graceful or args.registration:
            raise ValidationError("Use gateway restart --graceful.")
        from .gateway_restart import request_restart

        return request_restart(home, args.port, getattr(args, "drain_seconds", None))
    if getattr(args, "drain_seconds", None) is not None:
        raise ValidationError("--drain-seconds applies to gateway restart --graceful only.")
    if args.action == "autostart":
        from .autostart import registration

        if not args.registration:
            raise ValidationError("Choose gateway autostart enable, disable or status.")
        return registration(home, args.registration, dry_run=args.dry_run)
    if getattr(args, "registration", None) or getattr(args, "dry_run", False):
        raise ValidationError("Registration options require gateway autostart.")
    older = getattr(args, "allow_older_release", False)
    if older and args.action != "start":
        raise ValidationError("--allow-older-release applies to gateway start only.")
    pool = getattr(args, "dot_pool", None)
    disable = getattr(args, "no_dot_pool", False)
    if (pool is not None or disable) and args.action != "configure":
        raise ValidationError("Use --dot-pool or --no-dot-pool with gateway configure.")
    expected = getattr(args, "expected_owner", None)
    limit = getattr(args, "worker_turn_timeout", None)
    if limit is not None and args.action not in ("start", "configure", "status"):
        raise ValidationError("Use --worker-turn-timeout with gateway start, configure or status.")
    wait = getattr(args, "confirm_wait_seconds", None)
    if wait is not None and args.action not in ("start", "configure", "status"):
        raise ValidationError("Use --confirm-wait-seconds with gateway start, configure or status.")
    hold = getattr(args, "limit_wait", None)
    if hold is not None and args.action not in ("start", "configure", "status"):
        raise ValidationError("Use --limit-wait with gateway start, configure or status.")
    days = getattr(args, "idle_refresh_days", None)
    if days is not None and args.action not in ("start", "configure", "status"):
        raise ValidationError("Idle refresh applies to gateway start, configure or status only.")
    if expected is not None and args.action != "configure":
        raise ValidationError("--expected-owner applies to gateway configure only.")
    idle = getattr(args, "if_idle", None)
    if idle is not None and (args.action != "stop" or args.owner_only):
        raise ValidationError("--if-idle requires gateway stop.")
    if getattr(args, "if_unused", False):
        if args.action != "stop" or args.owner_only:
            raise ValidationError("--if-unused requires gateway stop.")
        return _stop_if_unused(home)
    if getattr(args, "owner_only", False):
        if args.action != "status":
            raise ValidationError("--owner-only requires gateway status.")
        return managed_owner(home)
    result = manage(
        home,
        args.action,
        args.mode,
        args.port,
        fallback=args.fallback,
        max_body_mib=args.max_body_mib,
        rate_limit_per_minute=args.rate_limit_per_minute,
        default_model=args.default_model,
        default_effort=args.default_effort,
        default_context_window=args.default_context_window,
        codex_bin=args.codex_bin,
        rotate_token=args.rotate_token,
        **({"if_idle": idle} if idle is not None else {}),
        **({"confirm_wait_seconds": wait} if wait is not None else {}),
        **({"limit_wait_s": hold} if hold is not None else {}),
        **({"worker_turn_timeout_s": limit} if limit is not None else {}),
        **({"idle_refresh_days": days} if days is not None else {}),
        **({"expected_owner": expected} if expected is not None else {}),
        **({"allow_older_release": True} if older else {}),
        worker_strategy=args.worker_strategy,
        worker_max=args.worker_max,
        worker_environment=args.worker_environment,
        expose_cloud_models=args.expose_cloud_models,
        **({"log_model_names": args.log_model_names} if getattr(args, "log_model_names", None) else {}),
        **fallback_options,
        **({"codex_models": models} if models else {}),
        **({"no_codex_models": True} if clear else {}),
        **({"dot_pool": pool} if pool is not None else {}),
        **({"no_dot_pool": True} if disable else {}),
        usage_passthrough=args.usage_passthrough,
        expose_max_models=False if args.no_max_models else None,
        worker_spares=args.worker_spares,
        worker_subagents=args.worker_subagents,
        **({"codex_cap": args.codex_cap} if getattr(args, "codex_cap", None) is not None else {}),
        **({"credits": args.credit_order} if getattr(args, "credit_order", None) is not None else {}),
        **({"credits_for": args.credits_for} if getattr(args, "credits_for", None) else {}),
        allow_codex_credits=args.allow_codex_credits,
        codex_cli_version=args.codex_cli_version,
        desktop_version=args.desktop_version,
        client_version=args.client_version,
        **{
            key: getattr(args, key)
            for key in ("address_family", "log_level", "diagnostic_log_file")
            if getattr(args, key, None) is not None
        },
        # The global --base-url / --asb-url options, when given, pin the gateway's URLs too.
        base_url=getattr(args, "base_url", None),
        asb_url=getattr(args, "asb_url", None),
    )

    if args.action == "status":
        from .network_health import last_sample

        result.update(last_sample(home))
    flags = {"address_family": "--address-family", "log_level": "--log-level", "diagnostic_log_file": "--log-file"}
    supplied = [flag for key, flag in flags.items() if getattr(args, key, None) is not None]
    if supplied and args.action in ("start", "configure", "status"):
        result.setdefault("advisories", []).append("Gateway settings include global options: " + ", ".join(supplied))
    return result


if __name__ == "__main__":
    from .__main__ import _ensure_streams

    _ensure_streams()
    sys.exit(_child(sys.argv[1:]))
