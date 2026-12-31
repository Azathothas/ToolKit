# SPDX-License-Identifier: 0BSD
"""backend=dots work: forked Dot workers first; the room coordinator only as a labelled fallback."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import secrets
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .profile_locks import FileLock
from . import agent_spec as spec
from . import dot_limits
from .activity import preview
from .analytics import _ensure_private_dir, action_for, diagnosis, estimate_tokens, model_hidden, worker_label
from .arguments import assignment_setting, check_assignment_names
from .asb import (
    WorkerStartup,
    _policy_refusal,
    _validate_context_window,
    known_efforts,
    max_context_window,
    register_catalog_limits,
    rejected_before_commit,
    retry_rpc,
)
from .errors import BridgeError, ModelUnavailableError, PolicyRefusal, ValidationError
from .model_health import refused_empty_turn
from .room_outcome import TurnEvidence
from .sessions import _utc_now_iso
from .upstream import request_deadline
from .ws import wait_for_dot_reply

_log = logging.getLogger(__name__)


def storage_failed(exc):
    """A busy or unreadable local file, not a decision about the work."""
    return isinstance(exc, OSError) or (isinstance(exc, BridgeError) and isinstance(exc.__cause__, OSError))


@contextmanager
def beside_answer(what):
    """A write beside a running or finished turn. Failing local storage never costs the turn its answer."""
    try:
        yield
    except (OSError, BridgeError) as exc:
        if not storage_failed(exc):
            raise
        _log.warning("%s not saved (%s). The turn continues.", what, type(exc).__name__)


def room_lock(home: Path, timeout: float):
    folder = home / ".dot_bridge"
    _ensure_private_dir(folder)
    return FileLock(str(folder / "room-turn.lock"), timeout=timeout)


DOTS_CODEX_ONLY = (
    "Dot workers cannot use active workspace access or workspace_root. "
    "Call worker_spawn with workspace=off and omit workspace_root."
)
DOTS_ONLY_FIELDS = ("environment", "allow_writes", "network", "tailnet")


def refuse_backend_fields(args: dict, backend: str) -> None:
    """worker_spawn's backend rules, checked before any generic field rule (workspace_root, environment,
    outputs, files), so the first refusal names the real blocker."""
    if backend == "dots":
        if args.get("workspace", "off") != "off" or args.get("workspace_root") is not None:
            raise ValidationError(DOTS_CODEX_ONLY)
        from .arguments import check_dot_tier

        # "default" (or "auto") asks for no tier, which is what a Dot route runs; other Dot routes agree.
        check_dot_tier(args.get("service_tier"))
        # Managed-only fields next, all named in one refusal, before files are read or inputs prepared.
        mode = validate_environment({**args, "backend": "dots"})["mode"]
        if mode != "managed" and args.get("tailnet") is True:
            raise ValidationError("Set environment=managed to use tailnet in worker_spawn.")
        return
    used = [
        key
        for key in DOTS_ONLY_FIELDS
        if (key == "environment" and args.get(key, "none") != "none")
        or (key == "network" and key in args)
        or (key in ("allow_writes", "tailnet") and args.get(key) is True)
    ]
    if used:
        raise ValidationError(f"Set backend=dots to use {', '.join(used)} in worker_spawn.")


def validate_environment(args: dict) -> dict:
    """worker_spawn environment fields as a registry-safe dict (mode, allow_writes, network)."""
    from .cloud_env import EnvironmentSpec, parse_environment

    env = args.get("environment", "none")
    writes, network = args.get("allow_writes") is True, args.get("network") is True
    if args.get("backend", "codex") != "dots" and (env != "none" or writes or "network" in args):
        raise ValidationError("environment, allow_writes and network require backend=dots.")
    if args.get("network") is False and env != "managed":
        raise ValidationError("network applies only to environment=managed.")
    spec: EnvironmentSpec = parse_environment(env, allow_writes=writes, network=network)
    if (writes or network) and spec.mode != "managed":
        raise ValidationError("allow_writes and network apply only to environment=managed.")
    if spec.mode == "pc_readonly":
        raise ValidationError(
            "worker_spawn does not offer pc_readonly; use environment=managed, or the gateway "
            "(serve --worker-environment pc_readonly) for read-only PC inspection."
        )
    if spec.mode == "managed":
        # Egress (through the platform proxy) unless network=false asks for none; network=false forks onto
        # the network-disabled config after the queue prepares it.
        offline = args.get("network") is False
        spec = EnvironmentSpec(mode="managed", allow_writes=writes, network=not offline, offline=offline)
    if spec.mode == "managed" and any(not a.get("name") or not a.get("prompt") for a in args.get("assignments") or []):
        raise ValidationError("Each managed assignment requires a name and prompt.")
    return spec.to_dict()


DEFAULT_MODEL = spec.DEFAULT_MODEL
# Used when the model's catalog row has no default_reasoning_level (or no catalog can be read).
FALLBACK_EFFORT = spec.FALLBACK_EFFORT
EPHEMERAL_REFUSAL = (
    "ephemeral=false is not supported: Dot workers are ephemeral (its thread is archived by worker_close). "
    "Omit ephemeral or pass true."
)


def _rows(home: Path | None, catalog=None) -> list[dict]:
    """Catalog rows: `catalog()` when given (the cached catalog, else a fetched one), else the cache."""
    if catalog is not None:
        return list(catalog() or [])
    if home is None:
        return []
    from .catalog import cached_models

    return cached_models(home)


def catalog_default_effort(home: Path | None, model: str, catalog=None) -> str | None:
    """Select an effective worker default from the same choices as explicit requests."""
    for row in _rows(home, catalog):
        if row.get("slug") == model:
            return worker_default(row)
    return None


def worker_default(row):
    from .catalog import supported_efforts

    valid = [e.strip().lower() for e in supported_efforts(row)]
    choices = worker_efforts(valid or sorted(known_efforts()))
    level = row.get("default_reasoning_level")
    if isinstance(level, str) and level.strip().lower() in choices:
        return level.strip().lower()
    if valid and choices and FALLBACK_EFFORT not in choices:
        return choices[0]
    if level and FALLBACK_EFFORT in choices:
        return FALLBACK_EFFORT
    return None


def default_effort(home: Path | None, model: str, catalog=None) -> str:
    """The model's catalog default effort, else medium."""
    return catalog_default_effort(home, model, catalog) or FALLBACK_EFFORT


def catalog_window(row: dict | None) -> int:
    """Prefer a model's advertised maximum, then its only known window."""
    for key in ("max_context_window", "context_window"):
        value = (row or {}).get(key)
        if type(value) is int and value >= spec.CONTEXT_WINDOW_MIN:
            return value
    return spec.CONTEXT_WINDOW_FALLBACK


# Conservative Dot request ceiling after the 2026-12-17 profile probe:
# 872000 requested, 258400 effective. This is a bridge policy, not a catalog limit.
DOT_WINDOW_CEILINGS = {"gpt-6.2-sol": 272000}


def dot_window(model, row):
    maximum = catalog_window(row)
    return min(maximum, DOT_WINDOW_CEILINGS.get(model, maximum))


def worker_efforts(efforts) -> list[str]:
    """The efforts a Dot worker can run, in the given order: spec.WORKER_UNSUPPORTED_EFFORTS removed."""
    return [e for e in efforts if e not in spec.WORKER_UNSUPPORTED_EFFORTS]


def _one_setting(model, effort, window, home, catalog=None):
    """Checked (model, effort, window). With a catalog (cached, or fetched when none is cached) the model
    must be in it and the effort one the model offers; the refusal lists the valid values."""
    from .catalog import supported_efforts, worker_window

    if not isinstance(model, str) or not model.strip():
        raise ValidationError("A model name is required.")
    model = model.strip()
    rows = _rows(home, catalog)
    row = next((r for r in rows if r.get("slug") == model), None)
    if rows and row is None:
        from .model_aliases import choices

        raise ValidationError(
            f"Unknown model {model!r}. {choices((str(r['slug']) for r in rows), (), home)} "
            "bridge_capabilities lists them with their efforts."
        )
    valid = [e.strip().lower() for e in supported_efforts(row)] if row else []
    if effort is None:
        effort = default_effort(home, model, catalog)
    choices = worker_efforts(valid or sorted(known_efforts()))
    if isinstance(effort, str) and effort.strip().lower() in spec.WORKER_UNSUPPORTED_EFFORTS:
        level = effort.strip().lower()
        reason = spec.WORKER_UNSUPPORTED_EFFORTS[level].rstrip(".")
        raise ValidationError(
            f"Effort {level!r} is not available to Dot workers: {reason}. Valid for {model}: {', '.join(choices)}.",
            code="unsupported_effort",
        )
    if not isinstance(effort, str) or effort.strip().lower() not in choices:
        raise ValidationError(f"Invalid effort {effort!r} for {model}. Valid: {', '.join(choices)}.")
    maximum = catalog_window(row)
    # The pool validates again on the worker thread. A smaller catalog loaded by
    # another profile must not invalidate this profile's selected fallback.
    register_catalog_limits((), maximum)
    minimum = spec.DOTS_CONTEXT_WINDOW_MIN
    if maximum < minimum and window != "default":
        raise ValidationError(
            f"The {model} context_window limit is {maximum} tokens. Dot workers require at least {minimum} tokens. "
            "Call bridge_capabilities to select another model.",
            code="context_window_too_small",
            details={"minimum": minimum, "maximum": maximum},
        )
    if window is None:
        window = maximum
    elif window == "default":
        window = None
    else:
        if row is None and home is None:
            # Only standalone callers can rely on process-wide limits. An empty
            # profile catalog must use the same fallback as bridge_capabilities.
            maximum = max_context_window()
        if type(window) is int and not minimum <= window <= maximum:
            # Also name the limit bridge_capabilities advertises (the bridge's Dot ceiling, when one applies).
            advertised = dot_window(model, row) if row is not None or home is not None else maximum
            capped = f" Requests above {advertised} run at {advertised}." if advertised < maximum else ""
            raise ValidationError(
                f"Dot workers require a context window of {minimum} to {maximum} tokens for {model}.{capped} "
                "Call worker_spawn with context_window in range.",
                code="context_window_too_small" if window < minimum else "context_window_too_large",
                details={"minimum": minimum, "maximum": maximum, "effective_maximum": advertised},
            )
        window = _validate_context_window(window)
    if model in DOT_WINDOW_CEILINGS:
        ceiling = dot_window(model, row)
        standard = (row or {}).get("context_window")
        if window is not None:
            window = min(window, ceiling)
        elif (clamped := worker_window(row, standard=True)) != standard:
            window = clamped
    return model, effort.strip().lower(), window


def validate_dots(
    args: dict,
    home: Path | None = None,
    catalog=None,
    *,
    alternatives=None,
    refused_model=DEFAULT_MODEL,
    rejection_reasons=None,
) -> tuple[str, str, int | None, dict[str, dict]]:
    """(model, effort, window, per-assignment settings). Without `effort` the model's catalog default
    is used (else medium). An assignment may carry its own model, effort and context_window; the
    spawn-level values are the defaults. The per-assignment dict is empty when no assignment overrides.
    `catalog` returns the catalog rows (agents passes the cache, or a fetch when nothing is cached)."""
    refuse_backend_fields(args, "dots")
    if args.get("ephemeral") is False:
        raise ValidationError(EPHEMERAL_REFUSAL)
    assignments = args.get("assignments", [])
    check_assignment_names(args.get("name"), (a["name"] for a in assignments))
    from .catalog import base_rows
    from .model_aliases import alias_eligible, choices, family_aliases, managed_families, profile_aliases, resolve_model

    aliases = profile_aliases(home)
    rows = base_rows(_rows(home, catalog))
    hidden = {r["slug"] for r in rows if model_hidden(r)}
    rows = [r for r in rows if r["slug"] not in hidden]
    aliases = family_aliases(aliases, managed_families(home))
    if hidden and not rows:
        raise ValidationError("No visible model is available.")
    slugs = {r["slug"] for r in rows}

    def resolve(item, requested):
        resolved, level, size, mapping = resolve_model(
            aliases,
            requested,
            item.get("effort", args.get("effort")),
            item.get("context_window", args.get("context_window")),
        )
        if aliases and isinstance(resolved, str) and resolved not in slugs:
            raise ValidationError(f"Unknown model {resolved!r}. {choices(slugs, aliases, home)}")
        checked = _one_setting(resolved, level, size, home, lambda: rows)
        if mapping and not alias_eligible(next((r for r in rows if r["slug"] == resolved), None)):
            raise ValidationError("The alias target is unavailable.")
        return (*checked, mapping)

    def setting(item):
        requested = item.get("model", args.get("model"))
        if requested is not None or alternatives is None:
            return resolve(item, DEFAULT_MODEL if requested is None else requested)
        failures = []
        for candidate in alternatives:
            try:
                selected = resolve(item, candidate)
                requested_window = item.get("context_window", args.get("context_window"))
                if type(requested_window) is int and selected[2] != requested_window:
                    raise ValidationError(
                        f"The requested context_window of {requested_window} exceeds the {selected[2]} tokens "
                        f"available on {candidate}.",
                        code="context_window_too_large",
                        details={"minimum": spec.DOTS_CONTEXT_WINDOW_MIN, "maximum": selected[2]},
                    )
                return selected
            except ValidationError as exc:
                failures.append(exc)
        reasons = [f"{model}: {error}" for model, error in zip(alternatives, failures, strict=True)]
        reasons.extend(f"{model}: {reason}" for model, reason in (rejection_reasons or {}).items())
        first = failures[0] if failures else None
        raise ValidationError(
            f"Alternatives considered: {' '.join(reasons) or 'none in this profile.'} "
            f"The selected model {refused_model} was refused.",
            code=first.code if first else "model_unavailable",
            details=first.details if first else None,
        ) from first

    # Every assignment with settings of its own can override an otherwise invalid
    # inherited effort or window. Use a real member as the baseline in that case.
    if (
        alternatives
        and assignments
        and all(any(k in a for k in ("model", "effort", "context_window")) for a in assignments)
    ):
        model, effort, window, alias = assignment_setting(0, assignments[0], setting)
    else:
        model, effort, window, alias = setting({})
    per: dict[str, dict] = {}
    for index, a in enumerate(assignments or [{"name": args.get("name")}]):
        if a.get("ephemeral") is False:
            raise ValidationError(f"Assignment {a['name']}: {EPHEMERAL_REFUSAL}")
        if any(k in a for k in ("model", "effort", "context_window")):
            a_model, a_effort, a_window, mapping = assignment_setting(index, a, setting)
        else:
            a_model, a_effort, a_window, mapping = model, effort, window, alias
        if mapping or (a_model, a_effort, a_window) != (model, effort, window):
            per[a["name"]] = {"model": a_model, "effort": a_effort, "context_window": a_window}
            if mapping:
                per[a["name"]]["model_alias"] = mapping
    return model, effort, window, per


def fresh_fork(row: dict, name: str) -> bool:
    """Whether a refused turn may move to a new fork: the thread holds no history and no container."""
    mode = (row.get("environment") or {}).get("mode")
    return mode != "managed" and not (row.get("workers") or {}).get(name)


def _refused_without_output(handle) -> bool:
    """Whether the service closed this turn for its model before the model did anything.

    Typed facts only. A turn read back from history can lack events, so it never qualifies,
    whether the event stream had ended ("recovery") or was still open ("recovered").
    """
    signals = getattr(handle, "signals", None) or {}
    return (
        handle.status == "failed"
        and handle.error_code == "model_unavailable"
        and isinstance(getattr(handle, "upstream_error", None), ModelUnavailableError)
        and not handle.upstream_error.foreign
        and handle.upstream_error.proven
        and getattr(handle, "first_output_ms", 0) is None
        and not handle.partial_text
        and not getattr(handle, "usage", None)
        and not signals.get("environmentActivity")
        and not signals.get("recovery")
        and not signals.get("recovered")
    )


# How long the service gets to end a refused turn before the next submission on the same thread.
SETTLE_S = 10.0


def settled(session, handle, stop) -> bool:
    """Whether the service has ended the refused turn. A message that arrives earlier can join that turn."""
    if getattr(handle, "closed_by_service", False):
        return True
    turn_id = getattr(handle, "turn_id", None)
    end = time.monotonic() + SETTLE_S
    while turn_id and not stop.is_set():
        try:
            with request_deadline(end):
                found = session.pool.asb._try_recover_completed_turn(session.thread_id, turn_id, propagate_error=True)
        except PolicyRefusal:
            raise
        except (BridgeError, OSError, httpx.TransportError):
            found = None
        if found and found[0] == "failed":
            if refusal := _policy_refusal(found[3]):
                raise refusal
            return True
        if (found and found[0] != "running") or time.monotonic() >= end or stop.wait(0.5):
            return False
    return False


def helper_settings(row: dict, name: str) -> dict:
    """The model, effort and context window one helper of a row runs with."""
    own = (row.get("helper_settings") or {}).get(name) or {}
    window = row.get("context_window") if isinstance(row.get("context_window"), int) else None
    return {
        "model": own.get("model", row["model"]),
        "effort": own.get("effort", row["effort"]),
        "context_window": own.get("context_window", window),
        **({"model_alias": own["model_alias"]} if own.get("model_alias") else {}),
    }


def requested_settings(row: dict, helpers) -> dict:
    """A turn's `settings.requested`: each target's own settings when assignments differ, else the row's."""
    if row.get("helper_settings"):
        return {name: helper_settings(row, name) for name in helpers}
    return {"model": row["model"], "effort": row["effort"], "context_window": row.get("context_window")}


def parse_report(text: str, run: str, names: list[str]) -> list[dict] | None:
    """Ignore stale messages. Never count coordinator prose as worker output."""
    raw = text.strip()
    if raw.startswith("```") and raw.endswith("```"):
        raw = raw[3:-3].removeprefix("json").strip()
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("run") != run:
        return None
    rows = data.get("workers")
    if not isinstance(rows, list) or not rows:
        raise BridgeError("Dot could not launch the requested helpers. Call worker_list.", code="dots_declined")
    found = {}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if name not in names:
            continue
        if name in seen:
            found.pop(name, None)
            continue
        seen.add(name)
        answer = row.get("answer")
        if row.get("status") == "completed" and isinstance(answer, str) and answer.strip():
            found[name] = {k: row.get(k) for k in ("name", "model", "effort", "answer")}
    if data.get("error") or len(rows) != len(names) or len(found) != len(names):
        exc = BridgeError(spec.error_text("dots_incomplete"), code="dots_incomplete")
        if found:
            exc.parts = {h: found[h]["answer"] if h in found else "" for h in names}
            exc.partial = batch_text(exc.parts, {h: exc.code for h in names if h not in found})
            exc.settings = {
                "route": ROUTE_COORDINATOR,
                "confirmed": {
                    h: {"status": "completed"} if h in found else {"status": "failed", "error_code": exc.code}
                    for h in names
                },
            }
        raise exc
    return [found[name] for name in names]


# Bound discovery and fork together, even when managed setup has a longer window.
ACQUIRE_TIMEOUT_S = 90.0


def _startup_deadline(row):
    """Share one spawn budget across preparation, acquisition, retries and fallback."""
    if "_startup_deadline" not in row:
        start = row.get("_admitted_at", time.monotonic())
        managed = (row.get("environment") or {}).get("mode") == "managed"
        budget = spec.MANAGED_TIMEOUT_DEFAULT_S if managed else spec.SPAWN_TIMEOUT_DEFAULT_S
        row["_startup_deadline"] = min(start + budget, row.get("_deadline", float("inf")))
    return row["_startup_deadline"]


def _acquire_deadline(row):
    """A capacity refusal must not reset the acquisition window on a fresh fork."""
    if "_acquire_deadline" not in row:
        row["_acquire_deadline"] = min(_startup_deadline(row), time.monotonic() + ACQUIRE_TIMEOUT_S)
    return row["_acquire_deadline"]


def _turn_seconds(row):
    return float(row.get("turn_timeout_s") or row["timeout"])


def _check_submission(deadline, stop):
    if stop.is_set():
        raise CancelledError
    if time.monotonic() >= deadline:
        raise BridgeError(
            "Startup reached its deadline before submission. Check worker_result with verbose=true.",
            code="turn_timeout",
        )


def run_dots(bundle, home, row, prompt, assignments, stop, progress):
    receipt = row.get("dot_receipt")
    run = receipt["run"] if receipt else secrets.token_hex(10)
    names = row.get("turn_helpers") or row["helpers"]
    if assignments:
        assignments = [a for a in assignments if a["name"] in names]
    if not assignments:
        # A follow-up asks each helper for its own spawn model and effort, never the spawn-level values.
        assignments = [
            {
                "name": n,
                "prompt": prompt,
                "ephemeral": True,
                **({k: helper_settings(row, n)[k] for k in ("model", "effort")} if row.get("helper_settings") else {}),
            }
            for n in names
        ]
    request = {
        "model": row["model"],
        "effort": row["effort"],
        "instructions": prompt,
        "assignments": assignments,
        "team": row["id"],
        "run": run,
    }
    operation = (
        "Use your own Dot background worker feature to launch a fresh worker for each assignment in parallel. "
        "Do not fork previous history. "
        if row["turn"] == 1 or row.get("_kind") == "spawn"
        else "Send the new assignment to each named background worker of this team as a follow-up. "
        "Report an error if any previous worker is unavailable. "
    )
    task = (
        "You are the Dot coordinator. "
        + operation
        + "Request the specified model and reasoning effort where offered. Use ephemeral helpers if available. "
        + "Tell each helper the following rule:"
        + spec.QUESTION_RULE
        + " "
        "Give each helper only its own assignment and the common instructions. No external actions, file access, "
        "computers, web, apps or further delegation by helpers. Never solve the tasks yourself. "
        "Wait for every helper and send only one JSON object. Use the exact run and assignment names. "
        'Format: {"run":"...","workers":[{"name":"...","model":null,"effort":null,"status":"completed",'
        '"answer":"..."}]}. Report only actual launches. Leave unknown settings null. '
        'On refusal return {"run":"...","error":"declined"}.\n'
        + json.dumps(request, ensure_ascii=False, separators=(",", ":"))
    )
    deadline = _startup_deadline(row)
    _check_submission(deadline, stop)
    from .delegate import room_turn_lock

    with request_deadline(deadline):
        dot, room = bundle.backend.resolve_dot(None)
    with room_turn_lock(home, timeout=max(0, deadline - time.monotonic()), cancel_event=stop, room_id=room):
        _check_submission(deadline, stop)
        if receipt:
            if room != receipt["room"]:
                raise BridgeError(spec.error_text("dots_room_changed"), code="dots_room_changed")
            cursor = receipt["after"]
        else:
            with request_deadline(deadline):
                _check_submission(deadline, stop)
                sent = bundle.backend.send_message(
                    task, dot_name=dot["id"], idempotency_token=run, expected_room_id=room
                )
            cursor = sent.get("message_id")
            if not cursor:
                raise BridgeError(spec.error_text("dots_unconfirmed"), code="dots_unconfirmed")
            receipt = {"room": room, "after": cursor, "run": run, "input_tokens": estimate_tokens(task)}
        deadline = time.monotonic() + _turn_seconds(row)
        progress("waiting for Dot helpers", receipt)
        # The turn stays the turn of our post while the read position moves past Dot's progress messages.
        evidence = TurnEvidence(receipt["after"])
        while not stop.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                raise BridgeError(
                    "No matching Dot report before deadline. Inspect the room.", code="execution_deadline"
                )
            replies = wait_for_dot_reply(
                bundle.backend,
                dot=dot,
                room_id=room,
                after=cursor,
                wait_seconds=min(20, left),
                cancel_event=stop,
                ws_client=bundle.ws,
                evidence=evidence,
            )
            if evidence.refused:
                raise BridgeError(dot_limits.DAILY_MESSAGE, code=dot_limits.DAILY)
            for msg in replies:
                if msg.get("id"):
                    cursor = msg["id"]
                if not msg.get("is_from_dot"):
                    continue
                text = msg.get("text") or ""
                workers = parse_report(text, run, names)
                if workers:
                    answer = "\n\n".join(w["name"] + "\n" + w["answer"] for w in workers)
                    settings = [{k: w[k] for k in ("name", "model", "effort")} for w in workers]
                    usage = {"input_tokens": receipt["input_tokens"], "output_tokens": estimate_tokens(text)}
                    return answer, settings, usage, {w["name"]: w["answer"] for w in workers}
            if replies:
                stop.wait(0.2)
        raise CancelledError


# --- direct Dot workers (WorkerPool) ---

ROUTE_COORDINATOR = "dot_coordinator"
WORKER_INSTRUCTIONS = (
    "You are an isolated worker for a local client. Any conversation inherited before the client's first "
    "message in this thread is unrelated; ignore it. Answer only the client's messages. Do not call tools, "
    "spawn agents, use computers or take external actions. No client tools are available for this assignment. "
    "Answer from your own reasoning."
)
# An environment worker uses its own tools in its environment (see cloud_env.MANAGED_PREAMBLE).
WORKER_ENV_INSTRUCTIONS = (
    "You are an isolated worker for a local client. Any conversation inherited before the client's first "
    "message in this thread is unrelated; ignore it. Answer only the client's messages. Do the work in your "
    "environment and report the results; never spawn agents or take actions outside it."
)
TOKEN_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
)


def worker_key(row: dict, helper: str) -> str:
    return f"agent:{row['id']}:{helper}"


def _helper_prompts(row: dict, prompt: str, assignments: list | None) -> dict[str, str]:
    names = row.get("turn_helpers") or row["helpers"]
    if not assignments:
        return {name: prompt for name in names}
    by_name = {a["name"]: a["prompt"] for a in assignments}
    if not (prompt or "").strip():
        # No shared preamble: each assignment's own prompt is the whole task.
        return {name: by_name[name] for name in names}
    return {name: f"{prompt}\n\nYour assignment ({name}):\n{by_name[name]}" for name in names}


# Fallback for a pre-admission refusal without server guidance.
CONTAINER_RETRY_S = 60


def batch_text(parts: dict[str, str], failed: dict[str, str | None]) -> str:
    """One text for a multi-worker turn: a `=== name ===` line before each worker's answer."""
    return "\n\n".join(
        f"=== {name} ===\n" + (f"[failed: {failed[name] or 'unknown'}]\n" if name in failed else "") + text
        for name, text in parts.items()
    )


class TurnTimeoutError(BridgeError):
    """A turn stopped at its timeout. `partial` is the text it had written; `settings` what was confirmed."""

    code = "turn_timeout"

    def __init__(self, message: str, *, partial: str = "", settings: dict | None = None) -> None:
        super().__init__(message)
        self.partial = partial
        self.settings = settings


class WorkersCancelled(CancelledError):
    """The turn was cancelled; `archive` says what happened to forks created before the cancel."""

    def __init__(self, archive: str | None = None, *, partial="", settings=None, parts=None) -> None:
        super().__init__()
        self.archive = archive
        self.partial = partial
        self.settings = settings
        self.parts = parts


def retry_seconds(exc, default=None):
    """The delay the producer of a refusal named, in whole seconds. `default` only when it named none."""
    value = getattr(exc, "retry_after", None)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return math.ceil(value)
    return default


def _refusal(exc):
    """What a failed step keeps of its cause, beside its own error code."""
    delay = retry_seconds(exc)
    cause = (getattr(exc, "details", None) or {}).get("cause") or getattr(exc, "code", None)
    return {
        **({"cause": cause} if isinstance(cause, str) else {}),
        **({"retry_after_s": delay} if delay else {}),
    }


def _elapsed_ms(start):
    return max(0, int((time.monotonic() - start) * 1000))


# Codes of a start refused before submission that the same call may simply repeat.
RETRYABLE_START_CODES = frozenset(
    {
        "not_submitted",
        "worker_unavailable",
        "asb_rpc_error",
        "backend_error",
        "cloud_env_busy",
        "busy",
        "queue_timeout",
        "turn_timeout",
        "cloud_env_connecting",
        # A circuit that stayed open past the start's budget (Circuit._wait_open); retry_after_ms says when.
        "upstream_unreachable",
        "upstream_unavailable",
    }
)


def read_call(row, member, turn, **options):
    args = {"name": member, "turn": turn, **options}
    if row.get("id"):
        args["expected_generation_id"] = row["id"]
    return {"tool": "worker_result", "arguments": args}


def _fork_connection_error(exc):
    """Distinguish connection failures from timeouts and malformed creation receipts."""
    import httpx

    for _ in range(8):
        if isinstance(exc, (ConnectionError, httpx.NetworkError)):
            return True
        if getattr(exc, "status_code", None) in (502, 503) or str(getattr(exc, "rpc_code", "")) in (
            "14",
            "UNAVAILABLE",
        ):
            return True
        if not (exc := getattr(exc, "__cause__", None)):
            break
    return False


def _unsent_fork(data):
    return (
        data.get("error_stage") == "fork"
        and data.get("submission") == "rejected"
        and data.get("remote_turn_created") is False
        and data.get("fork_cleanup_pending") is True
    )


def admission_action(data):
    """Evidence outranks cached advice, including flags persisted by older bridges."""
    submission = data.get("submission")
    if submission == "unknown" or ("remote_turn_created" in data and data["remote_turn_created"] is None):
        return "reconcile"
    if submission in ("admitted", "started") or data.get("remote_turn_created"):
        return "wait"
    if (
        submission in ("rejected", None)
        and data.get("retry_safe")
        and data.get("retryable")
        and (data.get("remote_archive") not in ("failed", "unknown") or _unsent_fork(data))
    ):
        return "retry"
    return "inspect"


def _receipt(row, name, startup, code=None, exc=None):
    data = dict(
        worker=worker_label(name),
        correlation_id=secrets.token_hex(12),
        request_kind=row.get("_kind", "spawn" if row["turn"] == 1 else "send"),
        attempts=startup.peak_attempts + startup.refused_submissions,
        submission=startup.submission,
        **startup.timings,
    )
    if startup.turn_deadline:
        data["turn_deadline"] = startup.turn_deadline
    if getattr(startup, "uncertain_forks", None):
        # Fork attempts whose reply was lost; worker_close (and the janitor) settle them by lookup.
        data["uncertain_forks"] = list(startup.uncertain_forks)
    if code == "cancelled":
        return dict(
            data,
            error_code=code,
            remote_thread_created=startup.thread_created,
            remote_turn_created=startup.turn_created,
            remote_archive=getattr(exc, "details", {}).get("remote_archive", startup.archive),
            retry_safe=False,
            retryable=False,
        )
    if code:
        attempts = startup.attempts + startup.refused_submissions
        data.update(diagnosis(startup.cause or exc, startup.stage, code, attempts=attempts))
        if delivery := getattr(startup.cause or exc, "details", {}).get("instructions"):
            data["instructions"] = delivery
        archive = getattr(exc, "details", {}).get("remote_archive", startup.archive)
        # A lost Fork reply can leave an empty thread. AddUserMessage has
        # not run. Keep the archive uncertainty separate from turn admission.
        if (
            startup.stage == "fork"
            and startup.turn_created is False
            and archive == "unknown"
            and data.get("uncertain_forks")
            and _fork_connection_error(startup.cause or exc)
            and code in RETRYABLE_START_CODES
            and (row.get("environment") or {}).get("mode") != "managed"
        ):
            data.update(
                submission="rejected",
                fork_cleanup_pending=True,
                retry_after_ms=max(1000, data.get("retry_after_ms") or 0),
            )
        safe = (
            code != "cyber_policy"
            and data["submission"] == "rejected"
            and (archive not in ("failed", "unknown") or data.get("fork_cleanup_pending") is True)
        )
        retryable = safe and code in RETRYABLE_START_CODES
        data.update(
            error_code=code,
            remote_thread_created=startup.thread_created,
            remote_turn_created=startup.turn_created,
            remote_archive=archive,
            retry_safe=safe,
            retryable=retryable,
        )
        if (left := (getattr(exc, "details", None) or {}).get("cleanup")) and left.get("worker"):
            # `submission` describes the task. The setup before it can still have left a container.
            data.update(
                container=left.get("outcome", "cleanup_pending"),
                container_lease=dict(
                    id=left["worker"],
                    state="cleanup_pending",
                    command=left.get("next_call") or f"dot_bridge env gc --recheck {left['worker']}",
                    suggested_action=left.get("recovery") or "Run the command to settle this lease.",
                ),
            )
    previous = row.get("_diagnostics", {}).get(name)
    if previous and previous.get("error_code") == "cloud_env_busy":
        prior = [*previous.get("prior_attempts", []), {k: v for k, v in previous.items() if k != "prior_attempts"}]
        data["prior_attempts"] = prior[-2:]
        data["attempts"] += previous["attempts"]
    return data


def record_preparation_failure(row, helper, exc, stop, code=None):
    # A limit check or the managed scheduler can refuse a turn before run_dot_workers dispatches a fork.
    startup = WorkerStartup(_startup_deadline(row), stop, lambda *_: None)
    row["_diagnostics"][helper] = _receipt(row, helper, startup, code or exc.code, exc)


def managed_retry_allowed(row, helper, delay):
    """Only a proven rejection before the prompt ran permits a fresh managed fork."""
    receipt = row.get("_diagnostics", {}).get(helper)
    if not receipt or receipt.get("error_code") != "cloud_env_busy" or not receipt.get("retry_safe"):
        return False
    return (
        receipt.get("submission") == "rejected"
        and not (row.get("workers") or {}).get(helper)
        and time.monotonic() + delay < _acquire_deadline(row)
    )


def turn_diagnostics(row, status, code, exc, retry_after, coordinator):
    """Keep one usage record per turn, including individual outcomes of a partial batch."""
    diagnostics = list(row.get("_diagnostics", {}).values())
    if diagnostics and not coordinator:
        primary = next((d for d in diagnostics if d.get("remote_archive") in ("unknown", "failed")), None)
        primary = primary or next((d for d in diagnostics if d.get("error_code") == code and code), None)
        primary = primary or next((d for d in diagnostics if d.get("error_code")), diagnostics[0])
        data = dict(primary)
        if len(diagnostics) > 1:
            data["helper_diagnostics"] = diagnostics
            if "retry_safe" in data and any(d.get("retry_safe") is False or "run_ms" in d for d in diagnostics):
                data.update(
                    retry_safe=False,
                    retryable=False,
                    suggested_action="Inspect each assignment before repeating any work.",
                )
        if retry_after:
            data["retry_after_ms"] = math.ceil(retry_after * 1000)
        return data
    data = dict(worker=worker_label(row["name"]), request_kind=row["_kind"], correlation_id=secrets.token_hex(12))
    if coordinator and diagnostics:
        data["helper_diagnostics"] = diagnostics
    if status == "failed":
        stage = "run" if coordinator or row.get("backend") != "dots" else "acquire"
        data.update(diagnosis(exc, stage, code, retry_after=retry_after), error_code=code, retryable=False)
        if stage == "acquire":
            data.update(
                remote_thread_created=None,
                remote_turn_created=None,
                remote_archive="unknown",
                retry_safe=False,
            )
        data["suggested_action"] = action_for(data)
    return data


def receipt_evidence(receipt):
    """Embedded receipts describe past events. Only the current selector can supply the next call."""
    guidance = ("next_call", "suggested_action", "retryable", "retry_safe", "request_key_reusable")
    data = {k: v for k, v in receipt.items() if k not in guidance}
    if data.get("error_detail") == "<redacted>" or data.get("error_code") == dot_limits.WORKER:
        data.pop("error_detail", None)
    for field in ("prior_attempts", "helper_diagnostics"):
        if data.get(field):
            data[field] = [receipt_evidence(item) for item in data[field]]
    return data


def result_diagnostics(turn, *, verbose=False, compact=False):
    data = turn.get("diagnostics") or {}
    if turn.get("route") == ROUTE_COORDINATOR:
        data = {key: value for key, value in data.items() if key != "helper_diagnostics"}
    elif turn.get("assignment"):
        own = (turn.get("settings") or {}).get("confirmed", {}).get(turn["assignment"], {})
        # Only inherit the primary receipt if this worker was the sole target.
        data = own.get("diagnostics") or (data if turn.get("helpers") == [turn["assignment"]] else {})
    hidden = {"error_code", "next_call", "suggested_action"}
    if not verbose:
        hidden.update(("helper_diagnostics", "latency", "timing_scope"))
        if compact:
            hidden.add("prior_attempts")
            if turn.get("status") == "completed":
                hidden.update(k for k in data if k.endswith("_ms") and k != "staging_ms")
        elif data.get("prior_attempts"):
            data = dict(
                data,
                prior_attempts=[
                    {k: v for k, v in attempt.items() if k not in hidden} for attempt in data["prior_attempts"]
                ],
            )
    if not turn.get("assignment") and (
        len(turn.get("parts") or {}) > 1 or len(turn.get("helpers") or ()) > 1 or data.get("helper_diagnostics")
    ):
        # The primary diagnostic describes one member, not the author of the whole answer.
        hidden.update(("worker", "inputs_used", "input_note", "input_commit", "turn_deadline", "staging_ms"))
    if data.get("error_detail") == "<redacted>" or data.get("error_code") == dot_limits.WORKER:
        hidden.add("error_detail")
    result = {k: v for k, v in data.items() if k not in hidden}
    for field in ("helper_diagnostics", "prior_attempts"):
        if result.get(field):
            result[field] = [receipt_evidence(item) for item in result[field]]
    return dot_limits.refresh_age(result)


def _helper_history(row, name):
    turns = list(row.get("turns", []))
    if row.get("partial_batch"):
        turns.append(row["partial_batch"])
    for turn in sorted(turns, key=lambda t: t.get("turn", 0), reverse=True):
        if turn.get("parts") and name not in turn["parts"]:
            continue
        if turn.get("follow_up") == "dropped" or (turn.get("helpers") and name not in turn["helpers"]):
            continue
        own = ((turn.get("settings") or {}).get("confirmed") or {}).get(name, {})
        yield turn, own.get("diagnostics") or turn.get("diagnostics") or {}


def _can_replace(row, name):
    turn, data = next(_helper_history(row, name), ({}, {}))
    own = ((turn.get("settings") or {}).get("confirmed") or {}).get(name, {})
    if _unsent_fork(data):
        return True
    # A member whose start failed before any worker existed has no history to lose either.
    failed_start = own.get("status") == "failed" and data.get("error_stage") in ("queue", "acquire", "fork", "verify")
    if turn.get("error_code") == "queue_timeout" and not own:
        failed_start = data.get("submission") == "rejected" and data.get("remote_turn_created") is False
    if own.get("error_code") == "not_submitted":
        return data.get("submission") == "rejected" and data.get("remote_turn_created") is False
    if turn.get("status") != "cancelled" and own.get("status") != "cancelled" and not failed_start:
        return False
    archive = data.get("remote_archive", row.get("cancel_archive"))
    return (
        archive in ("confirmed", "not_needed")
        and data.get("remote_turn_created", False) is False
        and data.get("submission") != "unknown"
    )


def refuse_missing_history(row, helper):
    if row.get("backend") != "dots" or row.get("route") == ROUTE_COORDINATOR or row.get("dot_receipt"):
        return
    targets = [helper] if helper else row["helpers"]
    if row.get("status") not in ("failed", "cancelled", "interrupted", "partial_failure"):
        targets = [
            h
            for h in targets
            if next(_helper_history(row, h), ({}, {}))[1].get("error_stage") in ("queue", "acquire", "fork", "verify")
        ]
    missing = [h for h in targets if not (row.get("workers") or {}).get(h) and not _can_replace(row, h)]
    if not missing:
        return
    receipts = [next(_helper_history(row, h), ({}, {}))[1] for h in missing]
    previous = next((d for d in receipts if d.get("remote_archive") in ("unknown", "failed")), receipts[0])
    raise BridgeError(
        f"No usable worker history for {missing[0]!r}.",
        code="worker_lost",
        details={"generation_id": row.get("id"), "acquisition": receipt_evidence(previous)},
    )


def _publish_activity(activity, name, ev):
    if activity is None:
        return
    if ev.type == "reasoning_delta":
        activity(name, "summary", ev.text)
    elif ev.type == "text_delta":
        activity(name, "output", ev.text)
    elif ev.type == "tool_call" and ev.tool_call:
        activity(name, "tool", ev.tool_call.name)
    elif ev.kind == "usage":
        count = ev.data.get("total_tokens") or sum(ev.data.get(k) or 0 for k in ("input_tokens", "output_tokens"))
        if type(count) is int and count > 0:
            activity(name, "usage", str(count))
    elif ev.kind == "environmentActivity":
        tool = ev.data["kind"]
        if tool == "command":
            command = (ev.data.get("command") or "").strip()
            executable = command.partition(" ")[0]
            action = "started" if ev.data.get("started") else "finished"
            tool = f"{executable or 'command'} {action}"
        if tool == "file_change":
            paths = ev.data.get("paths") or []
            tool += " " + ", ".join(preview(Path(p).name, 40) for p in paths[:2])
        activity(name, "tool", tool)
        if ev.data.get("output_preview"):
            activity(name, "result", ev.data["output_preview"])


# Member stages that end its part of the turn (the outcome status).
MEMBER_DONE = frozenset({"completed", "failed", "cancelled", "interrupted", "needs_input"})
_STAGE_WORDS = (
    ("queued", ("queue", "queued")),
    ("acquiring", ("acquire", "fork", "verify")),
    ("acquired", ("ready",)),
    ("starting", ("start",)),
    ("running", ("run", "running")),
    *((status, (status,)) for status in sorted(MEMBER_DONE)),
)


def batch_phase(stages: dict[str, str], helpers) -> str:
    """One phase for a batch that never contradicts a member: the slowest stage leads, with every count."""
    counts = {}
    for name in helpers:
        stage = stages.get(name, "queue")
        word = next((w for w, group in _STAGE_WORDS if stage in group), "acquiring")
        counts[word] = counts.get(word, 0) + 1
    if "acquiring" in counts or "queued" in counts:
        lead = "acquiring Dot workers"
    else:
        lead = "waiting for Dot workers" if "starting" in counts else "working"
    order = [word for word, _ in _STAGE_WORDS]
    return lead + " (" + ", ".join(f"{counts[w]} {w}" for w in order if w in counts) + ")"


def settings_warning(requested: dict, ev) -> dict | None:
    """A settings discrepancy the server just revealed mid-turn (window, effort or reroute), before the turn
    ends. `settings_mismatch` comes from the same comparison as the final receipt (worker_plane)."""
    from .worker_plane import settings_mismatch

    data = ev.data or {}
    if ev.kind == "modelContextWindow":
        mismatch = settings_mismatch(requested, {"context_window": data.get("model_context_window")})
        if mismatch:
            found = mismatch["context_window"]
            return {
                "context_window_mismatch": True,
                "requested_window": found["requested"],
                "effective_window": found["confirmed"],
                "settings_mismatch": mismatch,
            }
    if ev.kind == "configurationUpdate":
        mismatch = settings_mismatch(requested, data)
        if mismatch:
            return {"settings_mismatch": mismatch}
    if ev.kind == "modelRerouted" and data.get("to_model") and data["to_model"] != requested.get("model"):
        out = {"rerouted_to": data["to_model"], "requested_model": requested.get("model")}
        mismatch = settings_mismatch(requested, {"model": data["to_model"]})
        return {**out, "settings_mismatch": mismatch} if mismatch else out
    return None


def latency(mark: dict[str, float], start: float, finished: float) -> dict[str, int]:
    """Measure wall time once, even when the first managed upload overlaps execution."""

    def ms(a, b):
        return max(0, int((b - a) * 1000)) if a is not None and b is not None else 0

    admitted = mark.get("admitted")
    upload = mark.get("upload")
    run_ms = mark.get("run_ms", ms(admitted, mark.get("end")))
    before_start = mark.get("upload", mark.get("drive"))
    overlap = 0
    if admitted is not None and upload is not None and upload >= admitted:
        before_start = mark.get("drive")
        overlap = min(mark.get("upload_ms", 0), max(0, run_ms - ms(admitted, upload)))
    parts = {
        "admission_queue_ms": ms(start, mark.get("slot_admitted", mark.get("acquire"))),
        "setup_ms": ms(mark.get("slot_admitted"), mark.get("acquire")),
        "acquire_cleanup_ms": mark.get("close_ms", 0),
        "fork_queue_ms": mark.get("fork_queue_ms", 0),
        "upload_ms": mark.get("upload_ms", 0),
        "acquire_ms": max(
            0, ms(mark.get("acquire"), mark.get("acquired")) - mark.get("fork_queue_ms", 0) - mark.get("close_ms", 0)
        ),
        "start_ms": ms(mark.get("drive"), admitted if admitted is not None else mark.get("end")),
        "run_ms": run_ms,
        "capture_ms": mark.get("capture_ms", 0),
        "sibling_wait_ms": 0
        if mark.get("single")
        else (ms(mark.get("acquired"), before_start) + ms(mark.get("end"), finished)),
    }
    total = ms(start, finished)
    other = max(0, total - sum(parts.values()) + overlap)
    return {"e2e_ms": total, **parts, "other_ms": other, **({"upload_overlap_ms": overlap} if overlap else {})}


def run_dot_workers(
    pool, row: dict, prompt: str, assignments, stop, progress, files=None, *, activity=None, on_part=None
) -> tuple[str, dict, dict, dict, dict]:
    """Run one turn on the turn's helpers (every helper, or `row["turn_helpers"]` for a follow-up sent
    to one assignment) in parallel.

    Returns (text, settings, usage, worker_refs, parts); `parts` maps each helper to its own answer.
    Raises WorkerUnavailable before any turn starts when no worker can be created on the first turn,
    so the caller may fall back to the coordinator.
    """
    from .cloud_env import EnvironmentSpec, connection_status
    from .errors import CloudEnvBusyError
    from .input_files import managed_note, member_files, with_inputs
    from .worker_plane import WorkerUnavailable

    helpers = list(row.get("turn_helpers") or row["helpers"])
    prompts = _helper_prompts(row, prompt, assignments)
    for name, recap in row.get("recaps", {}).items():
        if name in helpers:
            prompts[name] = recap + "\n\n" + prompts[name]
    artifacts = row.get("_artifacts")
    env_mode = (row.get("environment") or {}).get("mode", "none")
    known = row.get("workers") or {}
    if files:
        for name, text in prompts.items():
            if env_mode == "managed":
                prompts[name] = text + "\n\n" + managed_note(files, first_turn=not known.get(name))
            else:
                prompts[name] = with_inputs(text, member_files(files, name))
    env = EnvironmentSpec.from_dict(row.get("environment"))
    extra = {"environment": env} if env.own_tools else {}
    per = {name: helper_settings(row, name) for name in helpers}

    started_acquire = time.monotonic()
    spawn_deadline = _startup_deadline(row)
    acquire_deadline = _acquire_deadline(row)
    diagnostics = row.setdefault("_diagnostics", {})

    # Each member's own stage, so the batch phase summarises every member instead of naming the last to report.
    stages: dict[str, str] = {}
    stage_lock = threading.Lock()

    def observe(*args, **kwargs):
        with beside_answer("Live progress"):
            progress(*args, **kwargs)

    def report(name, phase, attempt):
        if not row.get("_kind"):
            return
        with stage_lock:
            stages[name] = phase
            if len(helpers) == 1:
                if attempt == 1 and phase == "ready":
                    return
                if phase in MEMBER_DONE:
                    return
                label = (
                    "working"
                    if phase == "run"
                    else f"{'waiting for' if phase == 'start' else 'acquiring'} Dot workers ({name} {phase}, attempt "
                    f"{attempt})"
                )
            else:
                label = batch_phase(stages, helpers)
            observe(label, None, helper_phase=(name, phase, attempt))

    import secrets

    tokens = {name: secrets.token_hex(16) for name in helpers}
    startups = {
        name: WorkerStartup(
            acquire_deadline,
            row.get("_member_stops", {}).get(name, stop),
            lambda phase, attempt, h=name: report(h, phase, attempt),
            queue_timeout_s=row.get("_fork_queue_budget"),
        )
        for name in helpers
    }

    sessions = {}
    if checkpoint := row.get("_checkpoint"):
        for member, startup in startups.items():
            startup.checkpoint = lambda state, thread, turn, h=member: checkpoint(h, state, thread, turn)
            if env_mode == "managed" and getattr(files, "outputs", ()):
                startup.capture_owner = row["name"]

    # The end of the acquisition window of a member that needed a second fork.
    renewed: dict[str, float] = {}
    # Monotonic marks per member: acquire, acquired, drive, admitted, end (the latency breakdown).
    marks: dict[str, dict[str, float]] = {name: {} for name in helpers}
    turn_start = row.get("_queued_at", started_acquire)

    def acquire(name):
        startup = startups[name]
        startup.fork_ticket = row.get("_fork_tickets", {}).get(name)
        begin = marks[name]["acquire"] = time.monotonic()
        # A second fork is no second wait for admission.
        marks[name].setdefault("slot_admitted", row.get("_admitted_at", begin))
        split = latency(marks[name], turn_start, begin)
        startup.timings.update(
            queue_ms=split["admission_queue_ms"],
            admission_queue_ms=split["admission_queue_ms"],
            setup_ms=split["setup_ms"],
            fork_queue_ms=0,
        )
        marks[name]["single"] = len(helpers) == 1
        try:
            with startup.activate(), dot_limits.request(force=row.get("_force_limit", False), token=tokens[name]):
                startup.phase("acquire")
                startup.remaining(ACQUIRE_TIMEOUT_S)
                session = acquire_session(name)
                startup.thread_created = not bool(known.get(name))
                startup.archive = "pending" if startup.thread_created else "not_needed"
                startup.phase("ready")
                return session
        finally:
            marks[name]["acquired"] = time.monotonic()
            if startup.fork_ticket:
                startup.fork_ticket.finish()
            startup.finish_queue()
            for key in ("fork_queue_ms", "close_ms"):
                marks[name][key] = startup.timings.get(key, 0)
            startup.timings["acquire_ms"] = latency(marks[name], turn_start, marks[name]["acquired"])["acquire_ms"]

    def acquire_session(name: str):
        if activity:
            activity(name, "status", "starting")
        if row["turn"] > 1 and not known.get(name) and not _can_replace(row, name):
            raise BridgeError("Missing worker history. Close and respawn.", code="worker_lost")
        if (
            not known.get(name)
            and (substitute := row.get("_substitute"))
            and (settings := substitute(name, per[name]["model"], refusal=None))
        ):
            per[name] = settings
        return pool.acquire(
            worker_key(row, name),
            binding=known.get(name),
            fresh=not known.get(name),
            model=per[name]["model"],
            effort=per[name]["effort"],
            context_window=per[name]["context_window"],
            tools=[],
            developer_instructions=(WORKER_ENV_INSTRUCTIONS if env.own_tools else WORKER_INSTRUCTIONS)
            + spec.QUESTION_RULE,
            **extra,
        )

    if dispatching := row.get("_acquisition"):
        # From here a missing receipt means an unknown fork. Before this point nothing remote exists.
        dispatching.set()
    # Creation is the slow step (a fork takes seconds), so helpers are acquired concurrently.
    with ThreadPoolExecutor(max_workers=len(helpers)) as executor:
        futures = {name: executor.submit(acquire, name) for name in helpers}
    failures = {}
    for name, future in futures.items():
        try:
            sessions[name] = future.result()
        except BaseException as exc:
            failures[name] = exc
    isolated: dict[str, BaseException] = {}
    if failures and sessions and not stop.is_set() and env_mode != "managed":
        # One member's failed start fails that member only; the members that started run and report on
        # their own. A managed batch shares one container slot, so it still stops as a whole.
        isolated, failures = failures, {}
        cleanup = {name: startups[name].cleanup_binding for name in isolated if startups[name].cleanup_binding}
        if cleanup:
            row["workers"] = {**known, **cleanup}
            progress("worker cleanup pending", None, bindings=cleanup)
        for name, cause in isolated.items():
            startups[name].cause = cause
            code = "cancelled" if startups[name].stop.is_set() else getattr(cause, "code", None) or "worker_unavailable"
            diagnostics[name] = _receipt(row, name, startups[name], code, cause)
            if activity:
                activity(name, "status", "cancelled" if code == "cancelled" else "failed")
    if failures or stop.is_set():
        # Any generation may be the first to acquire a helper. Release only unpublished
        # sessions, preserving the bindings of helpers that already had history.
        for name in sessions:
            if known.get(name):
                continue
            startup = startups[name]
            before = time.monotonic()
            try:
                released = pool.release(worker_key(row, name), binding=sessions[name].binding())
                startup.archive = released.get("remote_archive", "unknown")
            except Exception:
                startup.archive = "failed"
            startup.timings["close_ms"] = _elapsed_ms(before)
            if startup.archive == "failed":
                startup.cleanup_binding = sessions[name].binding()
        cleanup = {name: s.cleanup_binding for name, s in startups.items() if s.cleanup_binding}
        if cleanup:
            row["workers"] = {**known, **cleanup}
            progress("worker cleanup pending", None, bindings=cleanup)
        # The member whose failure stopped the batch (the one raised below); the others keep batch_aborted.
        blocker = next((n for n, exc in failures.items() if not isinstance(exc, WorkerUnavailable)), None)
        blocker = blocker or next(iter(failures), None)
        for name in helpers:
            cause = failures.get(name)
            if not cause:
                startups[name].stage = "acquire"
            code = getattr(cause, "code", "worker_unavailable") if cause else "batch_aborted"
            diagnostics[name] = _receipt(row, name, startups[name], "cancelled" if stop.is_set() else code, cause)
            if code == "batch_aborted" and blocker and not stop.is_set():
                diagnostics[name]["blocked_by"] = blocker
        archives = {diagnostics[n]["remote_archive"] for n in helpers if not known.get(n)}
        if stop.is_set():
            if not archives:
                raise CancelledError
            raise WorkersCancelled(next((s for s in ("unknown", "failed", "confirmed") if s in archives), "not_needed"))
        # A non-fallback failure must survive an earlier assignment having no source.
        first = next(
            (exc for exc in failures.values() if not isinstance(exc, WorkerUnavailable)), next(iter(failures.values()))
        )
        if "failed" in archives or "unknown" in archives and isinstance(first, WorkerUnavailable):
            raise BridgeError("Worker cleanup unconfirmed.", code="cleanup_pending") from first
        if isinstance(first, WorkerUnavailable) and row["turn"] > 1 and row.get("_kind") != "spawn":
            raise BridgeError("The Dot workers of this team are unavailable.", code="worker_unavailable") from first
        raise first
    for name, session in sessions.items():
        previous = known.get(name)
        if previous and not session.matches_binding(previous):
            raise BridgeError(
                f"The Dot worker for {name} was lost; its history cannot continue. Close and respawn.",
                code="worker_lost",
            )
    if checkpoint:
        for member, session in sessions.items():
            checkpoint(member, "prepared", session.thread_id, None)
    progress(
        "waiting for Dot workers",
        None,
        route=next(iter(sessions.values())).route,
        bindings={name: session.binding() for name, session in sessions.items()},
    )
    outcomes: dict[str, dict] = {}

    uploads: dict[str, dict] = {}
    confirmations: dict[str, dict] = {}
    turn_usage: dict[str, dict] = {}
    active_handles = {}
    fresh: dict[str, dict] = {}

    def model_clock(name, ready_at):
        startup = startups[name]
        mark = marks[name]
        if startup.inputs_ready:
            startup.inputs_ready(ready_at)
        mark["deadline"] = ready_at + startup.turn_timeout_s
        end = time.time() + (mark["deadline"] - time.monotonic())
        startup.turn_deadline = datetime.fromtimestamp(end, UTC).isoformat()
        elapsed = max(0, int((ready_at - mark["admitted"]) * 1000)) if startup.staging_s else 0
        startup.timings["staging_ms"] = elapsed or mark.get("upload_ms", 0)
        if row.get("_checkpoint"):
            observe(None, None, model_clock=(name, end, startup.timings["staging_ms"]))

    def upload(name: str, cancel: threading.Event, deadline: float) -> None:
        mark = marks[name]
        failed: dict = {}
        mark["upload"] = time.monotonic()
        try:
            result = sessions[name].upload_files(
                files, timeout_s=deadline - time.monotonic(), marker=True, cancel_event=cancel
            )
            if (
                result.get("delivery") == "managed_upload"
                and not cancel.is_set()
                and not result.get("error_code")
                and result.get("count") == len(files)
                and time.monotonic() <= deadline
            ):
                if startups[name].staging_s:
                    model_clock(name, time.monotonic())
                uploads[name] = result
                observe("inputs ready", None, inputs_ready=True)
                return
        except CloudEnvBusyError as exc:
            startups[name].cause = exc
            uploads[name] = {"delivery": "managed_upload", **_refusal(exc), "error_code": "cloud_env_busy"}
            return
        except Exception as exc:
            failed.update(_refusal(exc))
            if env.allow_writes and (getattr(exc, "details", None) or {}).get("write_access_lost") is True:
                uploads[name] = {
                    "delivery": "managed_upload",
                    "error_code": "input_upload_failed",
                    "write_access_lost": True,
                }
                return
        finally:
            elapsed = _elapsed_ms(mark["upload"])
            startups[name].timings["upload_ms"] = mark["upload_ms"] = elapsed
            startups[name].timings.setdefault("staging_ms", elapsed)
        uploads[name] = {"delivery": "managed_upload", **failed, "error_code": "input_upload_failed"}

    def upload_refusal(name):
        kept = {k: v for k, v in uploads.get(name, {}).items() if k in ("error_code", "cause", "retry_after_s")}
        return {"error_code": "input_upload_failed", **kept}

    def drive(name: str, cancel_upload: threading.Event, uploaders: list[threading.Thread]) -> None:
        session = sessions[name]
        startup = startups[name]
        stop = startup.stop
        # A late acquisition still publishes the binding above so cleanup can find it.
        if marks[name]["acquired"] >= renewed.get(name, acquire_deadline):
            raise BridgeError("Acquisition timed out before admission. Check worker_result.", code="turn_timeout")
        startup.deadline = spawn_deadline
        startup.turn_timeout_s = _turn_seconds(row)
        # A second submission after a model refusal keeps the thread, its container and the upload of the first.
        startup.staging_s = 0
        if files and env_mode == "managed" and not known.get(name) and name not in uploads:
            from .input_staging import TOTAL_S

            startup.staging_s = TOTAL_S
        _check_submission(spawn_deadline, stop)
        startup.phase("start")
        if files and env_mode == "managed" and known.get(name) and name not in uploads:
            # The container exists after the first turn: the files land before the turn starts.
            upload(name, stop, spawn_deadline)
            if uploads[name].get("error_code"):
                outcomes[name] = {"status": "failed", "text": "", **upload_refusal(name)}
                return
        if known.get(name):
            previous, _ = next(_helper_history(row, name), ({}, {}))
            evidence = (previous.get("submission_evidence") or {}).get(name, {})
            if (
                previous.get("recovered")
                and evidence.get("thread_id")
                and evidence["thread_id"] == getattr(session, "thread_id", None)
                and (effort := (evidence.get("confirmed") or {}).get("effort"))
            ):
                session.effective_effort = effort
        prior = session.confirmed
        marks[name]["drive"] = time.monotonic()
        try:
            with startup.activate(), dot_limits.request(force=row.get("_force_limit", False), token=tokens[name]):
                handle = retry_rpc(
                    lambda: session.start_turn(
                        prompts[name],
                        model=per[name]["model"],
                        effort=per[name]["effort"],
                        cancel_event=stop,
                        **({"files": artifacts.scope(row["id"], row["turn"], name)} if artifacts else {}),
                    ),
                    admission=True,
                )
        except BridgeError as exc:
            startup.cause = exc
            outcomes[name] = {"status": "failed", "error_code": exc.code, "text": ""}
            if (
                exc.code == "model_unavailable"
                and not isinstance(exc, ValidationError)
                and startup.turn_created is False
                and (getattr(exc, "before_dispatch", False) or rejected_before_commit(exc))
            ):
                outcomes[name]["refused_before_execution"] = True
            return
        active_handles[name] = handle
        started = marks[name]["admitted"] = startup.admitted_at if startup.admitted_at is not None else time.monotonic()
        marks[name]["deadline"] = started + startup.staging_s + startup.turn_timeout_s
        startup.timings["start_ms"] = max(0, int((started - marks[name]["drive"]) * 1000))
        startup.turn_created = True
        control = row.get("_controls", {}).get(name)
        if control:
            control.bind(handle)
        startup.phase("run")
        if activity:
            activity(name, "status", "running")
        if startup.staging_s and name not in uploads:
            if not uploaders:
                # The first turn creates the container; the worker waits for the ready marker.
                uploader = threading.Thread(
                    target=upload,
                    args=(name, cancel_upload, started + startup.staging_s),
                    name="dot-upload-" + name,
                    daemon=True,
                )
                uploader.start()
                uploaders.append(uploader)
        elif env_mode == "managed":
            model_clock(name, started)
        steered_at_boundary = False
        seen = False
        last_phase = None
        while (
            handle.status not in ("completed", "failed", "interrupted") and time.monotonic() < marks[name]["deadline"]
        ):
            if stop.is_set() or uploads.get(name, {}).get("error_code"):
                break
            poll_s = 5.0 if env_mode == "managed" and not seen else 20.0
            if uploaders and name not in uploads:
                poll_s = 1.0
            for ev in handle.events(timeout=max(0, min(poll_s, marks[name]["deadline"] - time.monotonic()))):
                seen = seen or ev.type != "signal" or ev.kind == "environmentActivity"
                if activity:
                    # Any upstream event, a usage signal included, resets the member's idle clock.
                    activity(name, "event", ev.kind or ev.type or "event")
                if row.get("_checkpoint") and ev.kind in (
                    "configurationUpdate",
                    "modelRerouted",
                    "modelContextWindow",
                    "usage",
                ):
                    observe(None, None, confirmed_update=(name, ev.kind, ev.data or {}))
                warning = settings_warning(session.requested, ev)
                if ev.kind == "configurationUpdate" and (ev.data or {}).get("model"):
                    observe(None, None, settings_warning=(name, "model", warning))
                field, key = {
                    "modelContextWindow": ("context_window", "model_context_window"),
                    "configurationUpdate": ("effort", "effort"),
                    "modelRerouted": ("model", "to_model"),
                }.get(ev.kind, (None, None))
                if field and (ev.data or {}).get(key) is not None:
                    observe(None, None, settings_warning=(name, field, warning))
                if (
                    control
                    and control.boundary.is_set()
                    and ev.kind == "environmentActivity"
                    and not ev.data.get("started")
                ):
                    handle.interrupt()
                    steered_at_boundary = True
                    row["_soft_boundary"] = True
                    control.boundary.clear()
                _publish_activity(activity, name, ev)
            if env.mode == "managed" and handle.status not in ("completed", "failed", "interrupted"):
                retry_after_s = None
                if seen:
                    phase = "worker active"
                else:
                    status = connection_status(session.container_status() or {})
                    if status.get("error") == "cloud_env_busy":
                        handle.interrupt()
                        handle.wait(15)
                        startup.cause = CloudEnvBusyError(
                            "Managed capacity refused.", retry_after=status.get("retry_after_s")
                        )
                        outcomes[name] = {"status": "failed", "error_code": "cloud_env_busy", "text": ""}
                        return
                    phase = f"container {status.get('phase') or 'unknown'} ({status.get('status') or 'unknown'})"
                    retry_after_s = status.get("retry_after_s")
                    if retry_after_s:
                        phase += f", retry in {retry_after_s}s"
                if files and name not in uploads:
                    phase += ", staging inputs"
                if phase != last_phase:
                    observe(phase, None, retry_after_s=retry_after_s)
                    last_phase = phase
        timed_out = False
        if handle.status not in ("completed", "failed", "interrupted"):
            timed_out = not stop.is_set()
            handle.interrupt()
            handle.wait(15)
        # The finish hook replaces the evidence object. A rejected admission
        # or an unfinished interrupt must never reuse the previous turn.
        if handle.status in ("completed", "failed", "interrupted"):
            for ev in handle.events(timeout=5):
                if row.get("_checkpoint") and ev.kind in (
                    "configurationUpdate",
                    "modelRerouted",
                    "modelContextWindow",
                    "usage",
                ):
                    observe(None, None, confirmed_update=(name, ev.kind, ev.data or {}))
                _publish_activity(activity, name, ev)
        elapsed = getattr(handle, "run_ms", None)
        startup.timings["run_ms"] = elapsed if isinstance(elapsed, int) else _elapsed_ms(started)
        if startup.staging_s:
            startup.timings["run_ms"] = max(0, startup.timings["run_ms"] - startup.timings.get("staging_ms", 0))
        marks[name]["run_ms"] = startup.timings["run_ms"]
        startup.cause = getattr(handle, "upstream_error", None) or startup.cause
        if recovery := (getattr(handle, "signals", None) or {}).get("recovery"):
            marks[name]["recovery"] = recovery
        if isinstance(getattr(handle, "first_event_ms", None), int):
            startup.timings["first_event_ms"] = handle.first_event_ms
        if session.confirmed is not prior:
            fresh[name] = session.confirmed
        if row.get("_checkpoint") and handle.status == "completed":
            details = dict(fresh.get(name, {}), run_ms=marks[name]["run_ms"])
            observe(None, None, confirmed_update=(name, "model_finished", details))
            if activity:
                activity(name, "status", "model completed, collecting result")
        if handle.error_code == "cyber_policy":
            outcomes[name] = dict(status="failed", error_code=handle.error_code, text=handle.partial_text or "")
            return
        if (steered_at_boundary or stop.is_set()) and handle.status != "completed":
            outcomes[name] = {
                "status": "cancelled",
                "error_code": "cancelled",
                "remote_status": handle.status,
                "text_complete": False,
                "text": handle.text or getattr(handle, "partial_text", "") or "",
            }
            return
        if timed_out or handle.error_code == "turn_timeout":
            # The turn ran out of time: say so (never the generic interrupted) and keep what it wrote.
            outcomes[name] = {
                "status": "failed",
                "error_code": "turn_timeout",
                "remote_status": handle.status,
                "text_complete": False,
                "text": handle.text or getattr(handle, "partial_text", "") or "",
            }
            return
        outcomes[name] = {
            "status": handle.status,
            "error_code": handle.error_code
            or (None if handle.status == "completed" else "execution_deadline" if not stop.is_set() else "cancelled"),
            "remote_status": (getattr(handle, "signals", None) or {}).get("remote_status", handle.status),
            "text_complete": getattr(handle, "text_complete", handle.status == "completed"),
            "text": handle.partial_text if handle.error_code in ("stream_lost", "model_unavailable") else handle.text,
        }
        if _refused_without_output(handle):
            outcomes[name]["refused_without_output"] = True

        if (
            env_mode == "managed"
            and row["turn"] == 1
            and handle.error_code == "model_unavailable"
            and (history_client := getattr(getattr(session, "pool", None), "asb", None)) is not None
            and refused_empty_turn(history_client, session, handle)
        ):
            startup.cause.refused_turn_id = handle.turn_id
            outcomes[name]["refused_before_execution"] = True

        if artifacts and handle.status == "completed" and not stop.is_set():
            outputs = getattr(files, "outputs", ())
            images = getattr(handle, "images", None) or ()
            if outputs or images:
                capture_start = time.monotonic()
                try:
                    # Publish the complete image manifest with the answer, before any workspace checkpoint.
                    if images:
                        outcomes[name]["artifacts"] = artifacts.collect(row, name, images)
                    if outputs:
                        row["_capture"](row, name, session, outcomes[name])
                finally:
                    marks[name]["capture_ms"] = _elapsed_ms(capture_start)

    def confirmation(name):
        outcome = outcomes[name]

        info = {k: v for k, v in fresh.get(name, {}).items() if k != "usage"}
        if "run_ms" in marks[name]:
            info["duration_ms"] = marks[name]["run_ms"]
        if outcome.get("missing_outputs"):
            info["missing_outputs"] = outcome["missing_outputs"]
        if outcome.get("artifacts"):
            info["artifacts"] = outcome["artifacts"]
        info.setdefault("route", sessions[name].route)
        if per[name].get("model_alias"):
            info["model_alias"] = per[name]["model_alias"]
        info.update(
            {
                k: outcome[k]
                for k in ("status", "error_code", "completed_at", "remote_status", "text_complete")
                if outcome.get(k) is not None
            }
        )
        if outcome.get("text_complete") is False:
            info["partial"] = bool(outcome["text"])
        if info.get("error_code") == "cyber_policy" and startups[name].cause:
            info["policy_error"] = str(startups[name].cause)
        if info.get("error_code") == "model_unavailable" and startups[name].cause:
            info["model_error"] = str(startups[name].cause)
        info.update({k: outcome[k] for k in ("cause", "retry_after_s") if outcome.get(k)})
        if name in uploads:
            info["inputs"] = uploads[name]
        elif env_mode != "managed" and name in fresh and (own := member_files(files, name)):
            info["inputs"] = {"delivery": "inline", "count": len(own), "bytes": sum(len(f.data) for f in own)}
        if env.allow_writes and uploads.get(name, {}).get("write_access_lost") is True:
            info["write_access_lost"] = True
        return info

    def renew(name: str) -> None:
        """A fork of its own for the second model. On the first thread the service can still be ending the
        refused turn, and then it reports the second one as refused too."""
        first = startups[name]
        renewed[name] = min(spawn_deadline, time.monotonic() + ACQUIRE_TIMEOUT_S)
        startups[name] = dataclasses.replace(
            first,
            deadline=renewed[name],
            stage="acquire",
            attempts=1,
            turn_created=False,
            cause=None,
            admitted_at=None,
            turn_deadline=None,
            queue_timeout_s=None,
            thread_created=False,
            archive="not_needed",
        )
        pool.replace_refused(worker_key(row, name), sessions[name].binding())
        row.get("_fork_tickets", {}).pop(name, None)
        sessions[name] = acquire(name)
        if checkpoint:
            checkpoint(name, "prepared", sessions[name].thread_id, None)
        progress(
            "waiting for Dot workers",
            None,
            route=sessions[name].route,
            bindings={name: sessions[name].binding()},
        )

    def drive_timed(name: str) -> None:
        cancel_upload = threading.Event()
        started_at = _utc_now_iso()
        uploaders = []
        try:
            substitute = row.get("_substitute")
            refusal = None
            control = row.get("_controls", {}).get(name)
            while True:
                # The service closed the turn for its model: typed facts, or the history of the thread, prove it.
                ended = outcomes.get(name, {}).get("refused_without_output", False) or bool(
                    getattr(refusal, "refused_turn_id", None)
                )
                if ended:
                    if control:
                        control.bind(None)  # Waits for a steer in flight. A later one queues as a message.
                    if (control and control.delivered) or uploads.get(name, {}).get("error_code"):
                        break
                    if not fresh_fork(row, name) and not settled(
                        sessions[name], active_handles.get(name), startups[name].stop
                    ):
                        break
                alternative = substitute(name, per[name]["model"], refusal=refusal, ended=ended) if substitute else None
                if refusal is not None and not alternative:
                    break
                if alternative:
                    per[name] = alternative
                    fresh.pop(name, None)
                    startups[name].cause = None
                    if ended or refusal is not None:
                        startups[name].refused_submissions += 1
                    if ended and fresh_fork(row, name):
                        renew(name)
                    sessions[name].requested.update(alternative)
                    if refusal is not None:
                        startups[name].admitted_at = None
                        startups[name].turn_created = False
                drive(name, cancel_upload, uploaders)
                refused = outcomes[name].get("refused_before_execution") or outcomes[name].get("refused_without_output")
                if not refused or startups[name].stop.is_set():
                    break
                refusal = startups[name].cause
        except Exception as exc:
            startups[name].cause = exc
            outcomes[name] = {"status": "failed", "error_code": getattr(exc, "code", "worker_failed"), "text": ""}
        finally:
            # A transport failure can end the drive before a terminal event arrives.
            mark = marks[name]
            if "admitted" in mark and "run_ms" not in mark:
                mark["run_ms"] = startups[name].timings["run_ms"] = _elapsed_ms(mark["admitted"])
            if control := row.get("_controls", {}).get(name):
                control.bind(None)
            for uploader in uploaders:
                cancel_upload.set()
                uploader.join()
                if outcomes.get(name, {}).get("error_code") not in ("cyber_policy", "model_unavailable") and (
                    not uploads.get(name) or uploads[name].get("error_code")
                ):
                    outcomes[name] = {"status": "failed", "text": "", **upload_refusal(name)}
            if name in outcomes:
                if startups[name].stop.is_set() and outcomes[name]["status"] != "completed":
                    # Interrupts can race admission or upload. Publish the caller's
                    # cancellation before early member results and activity escape.
                    outcomes[name].update(status="cancelled", error_code="cancelled", text_complete=False)
                marks[name]["end"] = time.monotonic()
                if outcomes[name].get("error_code") == "cloud_env_offline":
                    outcomes[name].update(
                        error_code="cloud_env_connecting", retry_after_s=retry_seconds(startups[name].cause, 5)
                    )
                outcomes[name]["completed_at"] = _utc_now_iso()
                session = sessions[name]
                # A follow-up can change the session before the other helpers finish.
                cause = outcomes[name].get("error_code")
                diagnostics[name] = _receipt(row, name, startups[name], cause)
                if cause == "model_unavailable" and outcomes[name].get("refused_before_execution"):
                    diagnostics[name]["refused_before_execution"] = True
                if known.get(name) and diagnostics[name].get("remote_thread_created") is False:
                    diagnostics[name]["thread_reused"] = True
                if mark.get("recovery"):
                    diagnostics[name]["recovery"] = mark["recovery"]
                if route_used := uploads.get(name, {}).pop("input_route", None):
                    diagnostics[name]["input_route"] = route_used
                confirmations[name] = {
                    **confirmation(name),
                    "worker_started_at": started_at,
                    "diagnostics": diagnostics[name],
                }
                evidence = fresh.get(name, {})
                context = evidence.get("context") or {}
                sample = (
                    getattr(active_handles.get(name), "usage", None)
                    or context.get("cumulative")
                    or evidence.get("usage")
                    or {}
                )
                turn_usage[name] = dict(sample)
                if sample and outcomes[name]["status"] != "completed":
                    turn_usage[name]["usage_partial"] = True
                if sample and context.get("peak_input_tokens") is not None:
                    turn_usage[name]["peak_input_tokens"] = context["peak_input_tokens"]
                if activity and outcomes[name]["status"] != "completed":
                    activity(name, "status", outcomes[name]["status"])
                report(name, outcomes[name]["status"], startups[name].attempts)
                if on_part and len(helpers) > 1:
                    on_part(
                        name,
                        outcomes[name]["text"] or "",
                        confirmations[name],
                        session.route,
                        session.binding(),
                    )

    route = next(iter(sessions.values())).route
    for name in isolated:
        with stage_lock:
            stages[name] = "cancelled" if startups[name].stop.is_set() else "failed"
        outcomes[name] = {"status": stages[name], "error_code": diagnostics[name]["error_code"], "text": ""}
        outcomes[name]["completed_at"] = _utc_now_iso()
        confirmations[name] = {
            "route": route,
            "status": stages[name],
            "error_code": diagnostics[name]["error_code"],
            "completed_at": outcomes[name]["completed_at"],
            **({"policy_error": str(isolated[name])} if diagnostics[name]["error_code"] == "cyber_policy" else {}),
            **({"model_error": str(isolated[name])} if diagnostics[name]["error_code"] == "model_unavailable" else {}),
            "diagnostics": diagnostics[name],
        }
        if on_part and len(helpers) > 1:
            on_part(name, "", confirmations[name], route, None)
    with ThreadPoolExecutor(max_workers=len(sessions), thread_name_prefix="dot-worker") as executor:
        drives = {name: executor.submit(drive_timed, name) for name in sessions}
    for name, future in drives.items():
        try:
            future.result()
        except Exception as exc:
            # Progress and early publication are optional. Preserve the terminal answer and admission.
            if name in confirmations:
                confirmations[name]["progress_warning"] = (
                    "Live progress failed. Read the final result with worker_result."
                )
                continue
            startup = startups[name]
            if startup.turn_created is False:
                startup.turn_created = None
            diagnostics[name] = _receipt(row, name, startup, "worker_failed", exc)
            outcomes[name] = {"status": "failed", "error_code": "worker_failed", "text": ""}
            confirmations[name] = {**outcomes[name], "diagnostics": diagnostics[name]}
    finished = time.monotonic()
    for name in sessions:
        if name in diagnostics and marks[name].get("end"):
            split = latency(marks[name], turn_start, finished)
            confirmations[name]["queued_ms"] = split["admission_queue_ms"] + split["fork_queue_ms"]
            diagnostics[name].update(
                latency=split,
                fork_queue_ms=split["fork_queue_ms"],
                admission_queue_ms=split["admission_queue_ms"],
                timing_scope="queue_ms aliases admission_queue_ms. setup_ms covers preparation after slot admission. "
                "run_ms and member duration_ms measure admission through the terminal event. "
                "upload_ms covers staging and transfer. First uploads can overlap execution by upload_overlap_ms. "
                "Follow-up uploads precede admission. capture_ms covers output collection. "
                "sibling_wait_ms includes waits before and after execution. "
                "e2e_ms spans queue entry through worker collection, counting overlap once. "
                "Turn duration_ms excludes the initial queue and includes synchronous cleanup after collection. "
                "Both exclude later result export.",
            )
    # Every request of the turn (a tool loop sends one per call), not only the last one.
    usage = {k: sum(int(usage.get(k) or 0) for usage in turn_usage.values()) for k in TOKEN_KEYS}
    if any(u.get("cached_input_tokens") is None for u in turn_usage.values()):
        usage["cached_input_tokens"] = None
    from .pricing import merge_buckets

    merge_buckets(usage, turn_usage.values())
    if peaks := [u["peak_input_tokens"] for u in turn_usage.values() if "peak_input_tokens" in u]:
        usage["peak_input_tokens"] = max(peaks)
    row["_member_usage"] = turn_usage
    if any(turn_usage.get(name, {}).get("reasoning_tokens") is None for name in helpers):
        usage.pop("reasoning_tokens", None)
    if not any(turn_usage.values()):
        # Preserve the named-worker sum of observed counters for existing clients.
        # The ledger stores null for every unobserved counter.
        usage["usage_unknown"] = True
    elif (
        any(u.get("usage_partial") for u in turn_usage.values())
        or not all(turn_usage.values())
        or any((c.get("context") or {}).get("usage_partial") for c in confirmations.values())
    ):
        usage["usage_partial"] = True
    # Only terminal evidence from this invocation. Preserve it if cancellation or failure raises below.
    row["_observed_usage"] = usage
    settings = {
        "route": next(iter(sessions.values())).route,
        "environment": env.to_dict(),
        "requested": requested_settings(row, helpers),
        "confirmed": {name: confirmations[name] for name in helpers},
    }
    refs = {name: s.binding() for name, s in sessions.items()}
    if stop.is_set() or (len(helpers) == 1 and outcomes[helpers[0]].get("error_code") == "cancelled"):
        drafts = {n: outcomes[n].get("text") or "" for n in helpers}
        available = {n: body for n, body in drafts.items() if body}
        partial = drafts[helpers[0]] if len(helpers) == 1 else batch_text(available, {}) if available else ""
        raise WorkersCancelled(partial=partial, settings=settings, parts=drafts)
    done = [n for n in helpers if outcomes[n]["status"] == "completed"]
    if not done and len(helpers) == 1:
        first = outcomes[helpers[0]]
        if first["error_code"] == "turn_timeout":
            if not startups[helpers[0]].turn_created:
                failure = BridgeError(
                    "Worker startup timed out before confirmed admission. Check worker_result with verbose=true.",
                    code="turn_timeout",
                )
                failure.settings = settings
                raise failure
            raise TurnTimeoutError(
                spec.turn_timeout_text(_turn_seconds(row)),
                partial=first["text"] or "",
                settings=settings,
            )
        if first["error_code"] == "stream_lost":
            failure = BridgeError("Worker answer is incomplete.", code="stream_lost")
            failure.settings = settings
            failure.partial = first["text"] or ""
            raise failure
        if first["error_code"] == "cloud_env_busy":
            delay = getattr(startups[helpers[0]].cause, "retry_after", None)
            if diagnostics[helpers[0]]["submission"] != "rejected":
                failure = BridgeError("Managed admission uncertain or already accepted.", code="cloud_env_busy")
                failure.retry_after = delay
                failure.settings = settings
                raise failure
            refused = CloudEnvBusyError(
                "The platform refused to start the cloud container (session limit): a container closed "
                "moments ago still holds the account's fork slot.",
                retry_after=delay or CONTAINER_RETRY_S,
            )
            # Marks a refusal by the platform itself (it teaches the learned cool-down), not a local gate.
            refused.platform_refusal = not getattr(startups[helpers[0]].cause, "capacity_recorded", False)
            raise refused
        cause = startups[helpers[0]].cause
        if (
            first["error_code"] in ("cyber_policy", "model_unavailable")
            and getattr(cause, "code", None) == first["error_code"]
        ):
            cause.settings = settings
            cause.partial = first["text"] or ""
            raise cause
        failure = BridgeError("Every Dot worker turn failed.", code=first["error_code"] or "worker_failed")
        failure.retry_after = first.get("retry_after_s") or getattr(cause, "retry_after", None)
        failure.settings = settings
        raise failure
    parts = {name: outcomes[name]["text"] or "" for name in helpers}
    single = len(helpers) == 1 and row.get("helpers") == [row["name"]]
    if single:
        text = parts[helpers[0]]
    else:
        failed = {n: outcomes[n]["error_code"] for n in helpers if n not in done}
        text = batch_text(parts, failed)
    return text, settings, usage, refs, parts


def _legacy_fork_ref(row, turn, name):
    return f"legacy-{row.get('id')}-{turn.get('turn')}-{name}"


def _receipts(row, name):
    for turn, data in _helper_history(row, name):
        for receipt in data.get("helper_diagnostics", [data]):
            for attempt in [*receipt.get("prior_attempts", []), receipt]:
                yield turn, attempt


def _fork_refs(row, name):
    """The receipt's uncertain Fork refs; an older lost reply without one gets a ref the ledger never holds,
    so it settles as unknown (final): nothing recorded its source, so nothing can be archived for it."""
    refs = []
    for turn, receipt in _receipts(row, name):
        refs.extend(receipt.get("uncertain_forks") or ())
        if receipt.get("remote_archive") == "unknown" and not receipt.get("uncertain_forks"):
            refs.append(_legacy_fork_ref(row, turn, name))
    return refs


def _archive_history(row, name, outcome, settled=None):
    """A successful close settles a known fork; a lost creation reply is settled only by its fork lookup
    (`settled`: ref -> state, from WorkerPool.reconcile_forks)."""
    states, lookups = [], []
    for turn, receipt in _receipts(row, name):
        refs = list(receipt.get("uncertain_forks") or ())
        state = receipt.get("remote_archive")
        if state == "unknown" and not refs and settled is not None:
            refs = [_legacy_fork_ref(row, turn, name)]
        if refs and settled is not None:
            looked = [settled.get(ref, "unknown") for ref in refs]
            lookups.extend(looked)
            if state == "unknown":
                # The lookup's own verdict replaces the lost reply's unknown.
                state = None
        states.append(state)
    from .fork_ledger import combine

    evidence = ["pending" if s == "clear" else s for s in lookups]
    if "unknown" in states:
        evidence.append("unknown")
    if outcome == "not_needed":
        evidence.extend(s for s in states if s in ("confirmed", "failed"))
    return combine([outcome, *evidence]) or outcome


def open_worker_keys(directory) -> set[str] | None:
    """Registry keys of the direct workers whose agent record is still open for worker_send. None when a
    record cannot be read, so that a caller keeps every worker."""
    from .fileio import read_shared
    from .worker_plane import key_hash

    keys = set()
    for path in directory.glob("*.json"):
        try:
            row = json.loads(read_shared(path))
            if (
                row.get("backend") != "dots"
                or (row.get("environment") or {}).get("mode") == "managed"
                or row.get("closing")
                or row["status"] in ("cleanup_pending", "archiving")
            ):
                continue
            gone = {*row.get("released_names", ()), *row.get("closing_members", ())}
            keys.update(key_hash(worker_key(row, name)) for name in row["helpers"] if name not in gone)
        except FileNotFoundError:
            continue  # Closed since the listing.
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
    return keys


def fork_doubts(root, row) -> dict:
    """worker_list's view of a row's uncertain Forks that settled without an archive (ambiguous or unknown),
    read from the profile's fork ledger in `root`. Empty for rows without uncertain Forks."""
    refs = {
        ref
        for name in row.get("helpers") or []
        for _, r in _receipts(row, name)
        for ref in r.get("uncertain_forks") or ()
    }
    refs.update((row.get("released") or {}).get("uncertain_forks") or ())
    if not refs:
        return {}
    from .fork_ledger import ForkLedger
    from .worker_plane import FORK_AMBIGUOUS_ADVICE, FORK_UNKNOWN_ADVICE

    try:
        entries = ForkLedger(root, time.time)._load()["uncertain"]
    except OSError:
        entries = {}
    states = [entries.get(ref, {}).get("state", "unknown") for ref in refs]
    doubts = {state: states.count(state) for state in ("ambiguous", "unknown") if state in states}
    if not doubts:
        return {}
    advice = FORK_AMBIGUOUS_ADVICE if "ambiguous" in doubts else FORK_UNKNOWN_ADVICE
    began = [entries[ref]["began"] for ref in refs if ref in entries]
    age = {"unarchived_fork_age_s": max(0, int(time.time() - min(began)))} if began else {}
    return {"unarchived_forks": doubts, **age, "fork_warning": advice}


def settle_forks(pool, refs):
    """ref -> state for uncertain Fork attempts; {} when the pool cannot settle them."""
    reconcile = getattr(pool, "reconcile_forks", None)
    if not refs or reconcile is None:
        return {}
    return reconcile(list(dict.fromkeys(refs)))


def release_dot_workers(pool, row: dict, *, verify_container_s: float = 0.0, slot_passed_on: bool = False) -> dict:
    """Combine release and lookup evidence as confirmed, not_needed, failed, pending, unknown or ambiguous.
    fork_final ends cleanup with an unknown or ambiguous warning. Keep all lookup references while any
    work remains. Managed workers also report the container state.
    """
    outcomes, containers = [], []
    reservation = None
    settleable = getattr(pool, "reconcile_forks", None) is not None
    previous = row.get("released") or {}
    earlier = list(previous.get("uncertain_forks") or ())
    # An older close kept only the row and no record of its lost reply's source: nothing can be matched to
    # it, so it settles as unknown (final) and nothing is archived.
    trimmed = settleable and previous.get("remote_archive") == "unknown" and not earlier and not row.get("turns")
    managed = (row.get("environment") or {}).get("mode") == "managed"
    # The state that an earlier close saw, with the archive confirmed. Without a container there is no stop to report.
    had_container = previous.get("remote_archive") == "confirmed" and bool(
        {"still_running", "stopping", "unverified", "stopped"} & set((previous.get("container") or "").split(","))
    )
    # An owner that left can start this and never write what it saw. That its slot went on is the same proof.
    had_container = had_container or (slot_passed_on and bool(row.get("container_started_s")))
    helpers = [n for n in row.get("helpers") or [] if n not in row.get("released_names", ())]
    refs = [*earlier, *(ref for name in helpers for ref in _fork_refs(row, name))]
    settled = settle_forks(pool, refs) if settleable else None
    for name in helpers:
        before = time.monotonic()
        res = pool.release(
            worker_key(row, name), verify_container_s=verify_container_s, binding=(row.get("workers") or {}).get(name)
        )
        if managed and had_container and res == {"remote_archive": "not_needed"}:
            # An earlier close archived it. The janitor forgets a worker only after it verified the stop and returned the
            # slot, and a slot that is still taken would be in this answer. Without this the proof of the row got lost.
            res = {"remote_archive": "confirmed", "container": "stopped"}
        data = row.get("_diagnostics", {}).get(name)
        if data is not None:
            data["close_ms"] = data.get("close_ms", 0) + _elapsed_ms(before)
            if data.get("remote_archive") == "pending":
                data["remote_archive"] = res["remote_archive"]
            if res["remote_archive"] not in ("confirmed", "not_needed") or res.get("container") not in (
                None,
                "stopped",
                "not_provisioned",
            ):
                data.update(
                    retryable=False, retry_safe=False, suggested_action="Verify remote cleanup before retrying."
                )
        if res.get("reservation"):
            reservation = res["reservation"]
        refs.extend(res.get("uncertain_forks", ()))
        outcomes.append(_archive_history(row, name, res["remote_archive"], settled))
        if res.get("container"):
            containers.append(res["container"])
    if earlier and settled is not None:
        # Attempts recorded by an earlier close whose history is no longer kept.
        looked = [settled.get(ref, "unknown") for ref in earlier]
        outcomes.extend("pending" if s == "clear" else s for s in looked)
    if trimmed:
        outcomes.append("unknown")
    from .fork_ledger import FINAL_STATES, combine

    archive = combine([o if o in FINAL_STATES or o == "pending" else "failed" for o in outcomes]) or "not_needed"
    out = {"remote_archive": archive}
    if reservation:
        out["reservation"] = reservation
    if settleable and archive in ("unknown", "ambiguous"):
        # Managed and legacy lookups end here. Direct lookups can be deferred by close.
        out["fork_final"] = True
    if (
        refs
        and archive in ("ambiguous", "pending")
        and not containers
        and not reservation
        and (row.get("environment") or {}).get("mode") != "managed"
    ):
        out["cleanup_refs"] = sorted(set(refs))
    if settled or trimmed or refs:
        if archive in ("pending", "failed"):
            out["uncertain_forks"] = sorted(set(refs))
        out["settled_forks"] = True
    if containers:
        out["container"] = containers[0] if len(set(containers)) == 1 else ",".join(containers)
    return out
