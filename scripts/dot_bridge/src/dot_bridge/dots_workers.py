# SPDX-License-Identifier: 0BSD
"""backend=dots work: forked Dot workers first; the room coordinator only as a labelled fallback."""

from __future__ import annotations

import json
import secrets
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path

from filelock import FileLock, Timeout

from . import agent_spec as spec
from .activity import preview
from .analytics import _ensure_private_dir, action_for, diagnosis, estimate_tokens, model_hidden, worker_label
from .asb import WorkerStartup, _validate_context_window, known_efforts, register_catalog_limits, retry_rpc
from .errors import BridgeError, ValidationError
from .sessions import _utc_now_iso
from .upstream import request_deadline
from .ws import wait_for_dot_reply


def room_lock(home: Path, timeout: float):
    folder = home / ".dot_bridge"
    _ensure_private_dir(folder)
    return FileLock(str(folder / "room-turn.lock"), timeout=timeout)


def validate_environment(args: dict) -> dict:
    """agent_spawn environment fields as a registry-safe dict (mode, allow_writes, network)."""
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
            "agent_spawn does not offer pc_readonly; use environment=managed, or the gateway "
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
    "ephemeral=false is not supported: every worker is ephemeral (its thread is archived by agent_close). "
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
    """The model's catalog `default_reasoning_level`, or None."""
    for row in _rows(home, catalog):
        if row.get("slug") == model:
            level = row.get("default_reasoning_level")
            if isinstance(level, str) and level.strip().lower() in known_efforts():
                return level.strip().lower()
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


def _one_setting(model, effort, window, home, catalog=None):
    """Checked (model, effort, window). With a catalog (cached, or fetched when none is cached) the model
    must be in it and the effort one the model offers; the refusal lists the valid values."""
    from .catalog import supported_efforts

    if not isinstance(model, str) or not model.strip():
        raise ValidationError("A model name is required.")
    model = model.strip()
    rows = _rows(home, catalog)
    row = next((r for r in rows if r.get("slug") == model), None)
    if rows and row is None:
        slugs = sorted(str(r["slug"]) for r in rows)
        raise ValidationError(
            f"Unknown model {model!r}. Models in this profile's catalog: {', '.join(slugs)}. agent_capabilities "
            "lists them with their efforts."
        )
    valid = [e.strip().lower() for e in supported_efforts(row)] if row else []
    if effort is None:
        effort = default_effort(home, model, catalog)
    choices = valid or sorted(known_efforts())
    if not isinstance(effort, str) or effort.strip().lower() not in choices:
        raise ValidationError(f"Invalid effort {effort!r} for {model}. Valid: {', '.join(choices)}.")
    maximum = catalog_window(row)
    # The pool validates again on the worker thread. A smaller catalog loaded by
    # another profile must not invalidate this profile's selected fallback.
    register_catalog_limits((), maximum)
    if window is None:
        window = maximum
    elif window == "default":
        window = None
    else:
        window = _validate_context_window(window)
        if row and row.get("max_context_window") and window > maximum:
            raise ValidationError(f"context_window exceeds {model}'s maximum of {maximum}.")
    if window is not None and window < spec.DOTS_CONTEXT_WINDOW_MIN:
        raise BridgeError(
            f"context_window {window} leaves no room: a Dot worker's preamble alone is about "
            f"{spec.OVERHEAD['fork_input_tokens']} tokens and the server uses 95% of the window. Use at least "
            f"{spec.DOTS_CONTEXT_WINDOW_MIN}.",
            code="context_window_too_small",
            details={"minimum": spec.DOTS_CONTEXT_WINDOW_MIN},
        )
    return model, effort.strip().lower(), window


def validate_dots(args: dict, home: Path | None = None, catalog=None) -> tuple[str, str, int | None, dict[str, dict]]:
    """(model, effort, window, per-assignment settings). Without `effort` the model's catalog default
    is used (else medium). An assignment may carry its own model, effort and context_window; the
    spawn-level values are the defaults. The per-assignment dict is empty when no assignment overrides.
    `catalog` returns the catalog rows (agents passes the cache, or a fetch when nothing is cached)."""
    if args.get("workspace", "off") != "off" or any(k in args for k in ("workspace_root", "service_tier")):
        raise ValidationError("Dots workers cannot set workspace or service_tier.")
    if args.get("ephemeral") is False:
        raise ValidationError(EPHEMERAL_REFUSAL)
    assignments = args.get("assignments", [])
    if len({a["name"] for a in assignments}) != len(assignments):
        raise ValidationError("Use a distinct name for each assignment.")
    from .catalog import base_rows
    from .model_aliases import alias_eligible, choices, profile_aliases, resolve_model

    aliases = profile_aliases(home)
    rows = base_rows(_rows(home, catalog))
    hidden = {r["slug"] for r in rows if model_hidden(r)}
    rows = [r for r in rows if r["slug"] not in hidden]
    if hidden and not rows:
        raise ValidationError("No visible model is available.")
    slugs = {r["slug"] for r in rows}

    def setting(item):
        requested = item.get("model", args.get("model", DEFAULT_MODEL))
        resolved, level, size, mapping = resolve_model(
            aliases,
            requested,
            item.get("effort", args.get("effort")),
            item.get("context_window", args.get("context_window")),
        )
        if aliases and isinstance(resolved, str) and resolved not in slugs:
            raise ValidationError(f"Unknown model {resolved!r}. {choices(slugs, aliases)}")
        checked = _one_setting(resolved, level, size, home, lambda: rows)
        if mapping and not alias_eligible(next((r for r in rows if r["slug"] == resolved), None)):
            raise ValidationError("The alias target is unavailable.")
        return (*checked, mapping)

    model, effort, window, alias = setting({})
    per: dict[str, dict] = {}
    for a in assignments or [{"name": args.get("name")}]:
        if a.get("ephemeral") is False:
            raise ValidationError(f"Assignment {a['name']}: {EPHEMERAL_REFUSAL}")
        if any(k in a for k in ("model", "effort", "context_window")):
            a_model, a_effort, a_window, mapping = setting(a)
        else:
            a_model, a_effort, a_window, mapping = model, effort, window, alias
        if mapping or (a_model, a_effort, a_window) != (model, effort, window):
            per[a["name"]] = {"model": a_model, "effort": a_effort, "context_window": a_window}
            if mapping:
                per[a["name"]]["model_alias"] = mapping
    return model, effort, window, per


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
    if data.get("error") or not isinstance(rows, list) or not rows:
        raise BridgeError("Dot could not launch the requested helpers. Check the Dot room.", code="dots_declined")
    found = {}
    for row in rows:
        if not isinstance(row, dict):
            break
        name = row.get("name")
        answer = row.get("answer")
        if (
            name not in names
            or name in found
            or row.get("status") != "completed"
            or not isinstance(answer, str)
            or not answer.strip()
        ):
            break
        found[name] = {k: row.get(k) for k in ("name", "model", "effort", "answer")}
    if len(rows) != len(names) or len(found) != len(names):
        raise BridgeError("The Dot report was incomplete or contained unexpected names.", code="dots_incomplete")
    return [found[name] for name in names]


def _turn_deadline(row):
    if "_deadline" not in row:
        start = row.get("_admitted_at", time.monotonic())
        row["_deadline"] = start + float(row.get("turn_timeout_s") or row["timeout"])
    return row["_deadline"]


def _check_submission(deadline, stop):
    if stop.is_set():
        raise CancelledError
    if time.monotonic() >= deadline:
        raise BridgeError("Turn deadline expired before submission.", code="turn_timeout")


def run_dots(bundle, home, row, prompt, assignments, stop, progress):
    receipt = row.get("dot_receipt")
    run = receipt["run"] if receipt else secrets.token_hex(10)
    names = row.get("turn_helpers") or row["helpers"]
    if assignments:
        assignments = [a for a in assignments if a["name"] in names]
    if not assignments:
        assignments = [{"name": n, "prompt": prompt, "ephemeral": True} for n in names]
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
        if row["turn"] == 1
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
        "Give each helper only its own assignment and the common instructions. No external actions, files, "
        "computers, web, apps or further delegation by helpers. Never solve the tasks yourself. "
        "Wait for every helper and send only one JSON object. Use the exact run and assignment names. "
        'Format: {"run":"...","workers":[{"name":"...","model":null,"effort":null,"status":"completed",'
        '"answer":"..."}]}. Report only actual launches. Leave unknown settings null. '
        'On refusal return {"run":"...","error":"declined"}.\n'
        + json.dumps(request, ensure_ascii=False, separators=(",", ":"))
    )
    deadline = _turn_deadline(row)
    _check_submission(deadline, stop)
    lock = room_lock(home, 0)
    while True:
        if stop.is_set():
            raise CancelledError
        if time.monotonic() >= deadline:
            raise BridgeError("Dot coordinator is busy.", code="busy")
        try:
            lock.acquire(timeout=max(0, min(0.2, deadline - time.monotonic())))
            break
        except Timeout:
            continue
    try:
        with request_deadline(deadline):
            _check_submission(deadline, stop)
            dot, room = bundle.backend.resolve_dot(None)
        _check_submission(deadline, stop)
        if receipt:
            if room != receipt["room"]:
                raise BridgeError("Cannot recover the report in a different room.", code="dots_room_changed")
            cursor = receipt["after"]
        else:
            with request_deadline(deadline):
                _check_submission(deadline, stop)
                sent = bundle.backend.send_message(task, dot_name=dot["id"], idempotency_token=run)
            cursor = sent.get("message_id")
            if not cursor:
                raise BridgeError(
                    "Dot submission not confirmed. Inspect the room before retrying.", code="dots_unconfirmed"
                )
            receipt = {"room": room, "after": cursor, "run": run, "input_tokens": estimate_tokens(task)}
        progress("waiting for Dot helpers", receipt)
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
            )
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
    finally:
        lock.release()


# --- direct Dot workers (WorkerPool) ---

ROUTE_COORDINATOR = "dot_coordinator"
WORKER_INSTRUCTIONS = (
    "You are an isolated worker for a local client. Any conversation inherited before the client's first "
    "message in this thread is unrelated; ignore it. Answer only the client's messages. Do not call tools, "
    "spawn agents, use computers or take external actions; answer from your own reasoning."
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
    names = row["helpers"]
    if row["turn"] > 1 or not assignments:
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

    def __init__(self, archive: str | None = None) -> None:
        super().__init__()
        self.archive = archive


def _elapsed_ms(start):
    return max(0, int((time.monotonic() - start) * 1000))


def _receipt(row, name, startup, code=None, exc=None):
    data = dict(
        worker=worker_label(name),
        correlation_id=secrets.token_hex(12),
        request_kind=row.get("_kind", "spawn" if row["turn"] == 1 else "send"),
        attempts=startup.peak_attempts,
        submission=startup.submission,
        **startup.timings,
    )
    if code:
        data.update(diagnosis(startup.cause or exc, startup.stage, code, attempts=startup.attempts))
        archive = getattr(exc, "details", {}).get("remote_archive", startup.archive)
        safe = startup.submission == "rejected" and archive not in ("failed", "unknown")
        data.update(
            error_code=code,
            remote_thread_created=startup.thread_created,
            remote_turn_created=startup.turn_created,
            remote_archive=archive,
            retry_safe=safe,
            retryable=safe
            and code
            in (
                "worker_unavailable",
                "asb_rpc_error",
                "backend_error",
                "cloud_env_busy",
                "busy",
                "turn_timeout",
                "cloud_env_connecting",
            ),
        )
        if startup.stage == "run":
            data["next_call"] = {
                "tool": "agent_result",
                "arguments": {"name": name, "turn": row["turn"], "verbose": True},
            }
        else:
            data["next_call"] = {"tool": "agent_close", "arguments": {"name": row["name"]}}
        data["suggested_action"] = action_for(data)
    previous = row.get("_diagnostics", {}).get(name)
    if previous and previous.get("error_code") == "cloud_env_busy":
        prior = [*previous.get("prior_attempts", []), {k: v for k, v in previous.items() if k != "prior_attempts"}]
        data["prior_attempts"] = prior[-2:]
        data["attempts"] += previous["attempts"]
    return data


def record_preparation_failure(row, helper, exc, stop):
    # The managed scheduler can fail before calling run_dot_workers.
    startup = WorkerStartup(_turn_deadline(row), stop, lambda *_: None)
    row["_diagnostics"][helper] = _receipt(row, helper, startup, exc.code, exc)


def managed_retry_allowed(row, helper, delay):
    """Only a proven rejection before the prompt ran permits a fresh managed fork."""
    receipt = row.get("_diagnostics", {}).get(helper)
    if not receipt or receipt.get("error_code") != "cloud_env_busy" or not receipt.get("retry_safe"):
        return False
    return (
        receipt.get("submission") == "rejected"
        and not (row.get("workers") or {}).get(helper)
        and time.monotonic() + delay < _turn_deadline(row)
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
            data["retry_after_ms"] = int(retry_after * 1000)
        return data
    data = dict(worker=worker_label(row["name"]), request_kind=row["_kind"], correlation_id=secrets.token_hex(12))
    if coordinator and diagnostics:
        data["helper_diagnostics"] = diagnostics
    if status == "failed":
        stage = "run" if coordinator or row.get("backend") != "dots" else "acquire"
        data.update(diagnosis(exc, stage, code, retry_after=retry_after), error_code=code, retryable=False)
        if stage == "acquire":
            data.update(
                remote_thread_created=False,
                remote_turn_created=False,
                remote_archive="not_needed",
                retry_safe=True,
                next_call={"tool": "agent_close", "arguments": {"name": row["name"]}},
            )
        data["suggested_action"] = action_for(data)
    return data


def result_diagnostics(turn):
    data = turn.get("diagnostics") or {}
    if turn.get("route") == ROUTE_COORDINATOR:
        data = {key: value for key, value in data.items() if key != "helper_diagnostics"}
    elif turn.get("assignment"):
        own = (turn.get("settings") or {}).get("confirmed", {}).get(turn["assignment"], {})
        # Labels in the ledger may collide. Old rows without a binding retain the conservative batch result.
        data = own.get("diagnostics") or data
    return {k: v for k, v in data.items() if k != "error_code"}


def _helper_history(row, name):
    for turn in reversed(row.get("turns", [])):
        if turn.get("follow_up") == "dropped" or (turn.get("helpers") and name not in turn["helpers"]):
            continue
        own = ((turn.get("settings") or {}).get("confirmed") or {}).get(name, {})
        yield turn, own.get("diagnostics") or turn.get("diagnostics") or {}


def _can_replace(row, name):
    turn, data = next(_helper_history(row, name), ({}, {}))
    if turn.get("status") != "cancelled":
        return False
    archive = data.get("remote_archive", row.get("cancel_archive"))
    return archive in ("confirmed", "not_needed") and data.get("remote_turn_created", False) is False


def refuse_missing_history(row, helper):
    if row.get("backend") != "dots" or row.get("route") == ROUTE_COORDINATOR or row.get("dot_receipt"):
        return
    if row.get("status") not in ("failed", "cancelled", "interrupted"):
        return
    targets = [helper] if helper else row["helpers"]
    missing = [h for h in targets if not (row.get("workers") or {}).get(h) and not _can_replace(row, h)]
    if not missing:
        return
    receipts = [next(_helper_history(row, h), ({}, {}))[1] for h in missing]
    previous = next((d for d in receipts if d.get("remote_archive") in ("unknown", "failed")), receipts[0])
    call = {"tool": "agent_close", "arguments": {"name": row["name"]}}
    raise BridgeError(
        f"No worker history was acquired ({previous.get('error_stage', 'acquire')}). "
        f"Call agent_close({json.dumps(call['arguments'])}) before respawning. "
        + previous.get("suggested_action", "Verify cleanup first."),
        code="worker_lost",
        details={"next_call": call, "acquisition": previous},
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
            tool += " " + ev.data.get("command", "").partition(" ")[0]
        if tool == "file_change":
            paths = ev.data.get("paths") or []
            tool += " " + ", ".join(preview(Path(p).name, 40) for p in paths[:2])
        activity(name, "tool", tool)
        if ev.data.get("output_preview"):
            activity(name, "result", ev.data["output_preview"])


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
    from .input_files import managed_note, with_inputs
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
                prompts[name] = with_inputs(text, files)
    env = EnvironmentSpec.from_dict(row.get("environment"))
    extra = {"environment": env} if env.own_tools else {}
    per = {name: helper_settings(row, name) for name in helpers}

    started_acquire = time.monotonic()
    deadline = _turn_deadline(row)
    diagnostics = row.setdefault("_diagnostics", {})

    def report(name, phase, attempt):
        if row.get("_kind"):
            if len(helpers) == 1 and attempt == 1 and phase in ("ready", "run"):
                return
            label = "waiting for Dot workers" if phase in ("start", "run") else "acquiring Dot workers"
            progress(f"{label} ({name} {phase}, attempt {attempt})", None, helper_phase=(name, phase, attempt))

    startups = {
        name: WorkerStartup(deadline, stop, lambda phase, attempt, h=name: report(h, phase, attempt))
        for name in helpers
    }

    def acquire(name):
        startup = startups[name]
        startup.timings["queue_ms"] = _elapsed_ms(row.get("_queued_at", started_acquire))
        begin = time.monotonic()
        try:
            with startup.activate():
                startup.phase("acquire")
                session = acquire_session(name)
                startup.thread_created = not bool(known.get(name))
                startup.archive = "pending"
                startup.phase("ready")
                return session
        finally:
            startup.finish_queue()
            startup.timings["acquire_ms"] = max(0, _elapsed_ms(begin) - startup.timings.get("close_ms", 0))

    def acquire_session(name: str):
        if activity:
            activity(name, "status", "starting")
        if row["turn"] > 1 and not known.get(name) and not _can_replace(row, name):
            raise BridgeError("Missing worker history. Close and respawn.", code="worker_lost")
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

    # Creation is the slow step (a fork takes seconds), so helpers are acquired concurrently.
    with ThreadPoolExecutor(max_workers=len(helpers)) as executor:
        futures = {name: executor.submit(acquire, name) for name in helpers}
    sessions, failures = {}, {}
    for name, future in futures.items():
        try:
            sessions[name] = future.result()
        except BaseException as exc:
            failures[name] = exc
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
        for name in helpers:
            cause = failures.get(name)
            if not cause:
                startups[name].stage = "acquire"
            code = getattr(cause, "code", "worker_unavailable") if cause else "batch_aborted"
            diagnostics[name] = _receipt(row, name, startups[name], "cancelled" if stop.is_set() else code, cause)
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
        if isinstance(first, WorkerUnavailable) and row["turn"] > 1:
            raise BridgeError("The Dot workers of this team are unavailable.", code="worker_unavailable") from first
        raise first
    for name, session in sessions.items():
        previous = known.get(name)
        if previous and not session.matches_binding(previous):
            raise BridgeError(
                f"The Dot worker for {name} was lost; its history cannot continue. Close and respawn.",
                code="worker_lost",
            )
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
    fresh: dict[str, dict] = {}

    def upload(name: str, cancel: threading.Event) -> None:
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
                uploads[name] = result
                progress("inputs ready", None, inputs_ready=True)
                return
        except CloudEnvBusyError as exc:
            startups[name].cause = exc
            uploads[name] = {"delivery": "managed_upload", "error_code": "cloud_env_busy"}
            return
        except Exception as exc:
            if env.allow_writes and (getattr(exc, "details", None) or {}).get("write_access_lost") is True:
                uploads[name] = {
                    "delivery": "managed_upload",
                    "error_code": "input_upload_failed",
                    "write_access_lost": True,
                }
                return
        uploads[name] = {"delivery": "managed_upload", "error_code": "input_upload_failed"}

    def drive(name: str, cancel_upload: threading.Event, uploaders: list[threading.Thread]) -> None:
        session = sessions[name]
        startup = startups[name]
        startup.phase("start")
        if files and env_mode == "managed" and known.get(name):
            # The container exists after the first turn: the files land before the turn starts.
            upload(name, stop)
            if uploads[name].get("error_code"):
                outcomes[name] = {"status": "failed", "error_code": uploads[name]["error_code"], "text": ""}
                return
        prior = session.confirmed
        try:
            with startup.activate():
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
            return
        started = time.monotonic()
        startup.turn_created = True
        control = row.get("_controls", {}).get(name)
        if control:
            control.bind(handle)
        startup.phase("run")
        if activity:
            activity(name, "status", "running")
        if files and env_mode == "managed" and not known.get(name):
            # The first turn creates the container; the worker waits for the ready marker.
            uploader = threading.Thread(
                target=upload, args=(name, cancel_upload), name="dot-upload-" + name, daemon=True
            )
            uploader.start()
            uploaders.append(uploader)
        steered_at_boundary = False
        seen = False
        last_phase = None
        while handle.status not in ("completed", "failed", "interrupted") and time.monotonic() < deadline:
            if stop.is_set() or uploads.get(name, {}).get("error_code"):
                break
            poll_s = 5.0 if env_mode == "managed" and not seen else 20.0
            if uploaders and name not in uploads:
                poll_s = 1.0
            for ev in handle.events(timeout=max(0, min(poll_s, deadline - time.monotonic()))):
                seen = seen or ev.type != "signal" or ev.kind == "environmentActivity"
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
                    progress(phase, None, retry_after_s=retry_after_s)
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
                _publish_activity(activity, name, ev)
        elapsed = getattr(handle, "run_ms", None)
        startup.timings["run_ms"] = elapsed if isinstance(elapsed, int) else _elapsed_ms(started)
        startup.cause = getattr(handle, "upstream_error", None) or startup.cause
        if isinstance(getattr(handle, "first_event_ms", None), int):
            startup.timings["first_event_ms"] = handle.first_event_ms
        if session.confirmed is not prior:
            fresh[name] = session.confirmed
        if steered_at_boundary and handle.status == "interrupted":
            outcomes[name] = {
                "duration_ms": startup.timings["run_ms"],
                "status": "cancelled",
                "error_code": "cancelled",
                "text": "",
            }
            return
        if timed_out or handle.error_code == "turn_timeout":
            # The turn ran out of time: say so (never the generic interrupted) and keep what it wrote.
            outcomes[name] = {
                "duration_ms": startup.timings["run_ms"],
                "status": "failed",
                "error_code": "turn_timeout",
                "remote_status": handle.status,
                "text_complete": False,
                "text": handle.text or getattr(handle, "partial_text", "") or "",
            }
            return
        outcomes[name] = {
            "duration_ms": startup.timings["run_ms"],
            "status": handle.status,
            "error_code": handle.error_code
            or (None if handle.status == "completed" else "execution_deadline" if not stop.is_set() else "cancelled"),
            "remote_status": (getattr(handle, "signals", None) or {}).get("remote_status", handle.status),
            "text_complete": getattr(handle, "text_complete", handle.status == "completed"),
            "text": handle.partial_text if handle.error_code == "stream_lost" else handle.text,
        }

        if artifacts and handle.status == "completed" and not stop.is_set():
            from .result_files import capture_outputs

            outputs = getattr(files, "outputs", ())
            images = getattr(handle, "images", None) or ()
            if outputs or images:
                captured = capture_outputs(session, outputs) if outputs else ()
                outcomes[name]["artifacts"] = artifacts.collect(row, name, images, captured)

    def confirmation(name):
        outcome = outcomes[name]

        info = {k: v for k, v in fresh.get(name, {}).items() if k != "usage"}
        if outcome.get("artifacts"):
            info["artifacts"] = outcome["artifacts"]
        info.setdefault("route", sessions[name].route)
        if per[name].get("model_alias"):
            info["model_alias"] = per[name]["model_alias"]
        info.update(
            {
                k: outcome[k]
                for k in ("status", "error_code", "duration_ms", "completed_at", "remote_status", "text_complete")
                if outcome.get(k) is not None
            }
        )
        if outcome.get("text_complete") is False:
            info["partial"] = bool(outcome["text"])
        if info.get("error_code") == "cloud_env_connecting":
            info["retry_after_s"] = 5
        if name in uploads:
            info["inputs"] = uploads[name]
        elif files and env_mode != "managed" and name in fresh:
            info["inputs"] = {"delivery": "inline", "count": len(files), "bytes": sum(len(f.data) for f in files)}
        if env.allow_writes and uploads.get(name, {}).get("write_access_lost") is True:
            info["write_access_lost"] = True
        return info

    def drive_timed(name: str) -> None:
        cancel_upload = threading.Event()
        started_at = _utc_now_iso()
        uploaders = []
        try:
            drive(name, cancel_upload, uploaders)
        except Exception as exc:
            startups[name].cause = exc
            outcomes[name] = {"status": "failed", "error_code": getattr(exc, "code", "worker_failed"), "text": ""}
        finally:
            if control := row.get("_controls", {}).get(name):
                control.bind(None)
            for uploader in uploaders:
                cancel_upload.set()
                uploader.join()
                if not uploads.get(name) or uploads[name].get("error_code"):
                    outcomes[name] = {
                        "status": "failed",
                        "error_code": uploads.get(name, {}).get("error_code") or "input_upload_failed",
                        "text": "",
                    }
            if name in outcomes:
                if outcomes[name].get("error_code") == "cloud_env_offline":
                    outcomes[name]["error_code"] = "cloud_env_connecting"
                outcomes[name]["completed_at"] = _utc_now_iso()
                if activity:
                    activity(name, "status", outcomes[name]["status"])
                session = sessions[name]
                # A follow-up can change the session before the other helpers finish.
                diagnostics[name] = _receipt(row, name, startups[name], outcomes[name].get("error_code"))
                confirmations[name] = {
                    **confirmation(name),
                    "worker_started_at": started_at,
                    "diagnostics": diagnostics[name],
                }
                evidence = fresh.get(name, {})
                turn_usage[name] = (evidence.get("context") or {}).get("cumulative") or evidence.get("usage") or {}
                if on_part and len(helpers) > 1:
                    on_part(
                        name,
                        outcomes[name]["text"] or "",
                        confirmations[name],
                        session.route,
                        session.binding(),
                    )

    threads = [threading.Thread(target=drive_timed, args=(n,), name="dot-worker-" + n, daemon=True) for n in sessions]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Every request of the turn (a tool loop sends one per call), not only the last one.
    usage = {k: sum(int(usage.get(k) or 0) for usage in turn_usage.values()) for k in TOKEN_KEYS}
    if any(u.get("cached_input_tokens") is None for u in turn_usage.values()):
        usage["cached_input_tokens"] = None
    if not any(turn_usage.values()):
        # Preserve the named-worker sum of observed counters for existing clients.
        # The ledger stores null for every unobserved counter.
        usage["usage_unknown"] = True
    elif not all(turn_usage.values()) or any(
        (c.get("context") or {}).get("usage_partial") for c in confirmations.values()
    ):
        usage["usage_partial"] = True
    # Only terminal evidence from this invocation. Preserve it if cancellation or failure raises below.
    row["_observed_usage"] = usage
    if stop.is_set():
        raise CancelledError
    settings = {
        "route": next(iter(sessions.values())).route,
        "environment": env.to_dict(),
        "requested": (
            {name: per[name] for name in helpers}
            if row.get("helper_settings")
            else {"model": row["model"], "effort": row["effort"], "context_window": row.get("context_window")}
        ),
        "confirmed": {name: confirmations[name] for name in helpers},
    }
    refs = {name: s.binding() for name, s in sessions.items()}
    done = [n for n in helpers if outcomes[n]["status"] == "completed"]
    if not done and len(helpers) == 1:
        first = outcomes[helpers[0]]
        if first["error_code"] == "cancelled":
            raise CancelledError
        if first["error_code"] == "turn_timeout":
            raise TurnTimeoutError(
                f"The turn ran past its {int(float(row.get('turn_timeout_s') or row['timeout']))} s timeout and "
                "was stopped; its partial answer is in text.",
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
                raise failure
            refused = CloudEnvBusyError(
                "The platform refused to start the cloud container (session limit): a container closed "
                "moments ago still holds the account's one slot.",
                retry_after=delay or CONTAINER_RETRY_S,
            )
            # Marks a refusal by the platform itself (it teaches the learned cool-down), not a local gate.
            refused.platform_refusal = not getattr(startups[helpers[0]].cause, "capacity_recorded", False)
            raise refused
        failure = BridgeError("Every Dot worker turn failed.", code=first["error_code"] or "worker_failed")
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


def _archive_history(row, name, outcome):
    """A successful close settles a known fork, never a lost creation reply."""
    states = []
    for _, data in _helper_history(row, name):
        for receipt in data.get("helper_diagnostics", [data]):
            states.extend(a.get("remote_archive") for a in receipt.get("prior_attempts", []))
            states.append(receipt.get("remote_archive"))
    if "unknown" in states:
        return "unknown"
    if outcome == "not_needed":
        return next((s for s in ("failed", "confirmed") if s in states), outcome)
    return outcome


def release_dot_workers(pool, row: dict, *, verify_container_s: float = 0.0) -> dict:
    """Archive every helper's fork. `remote_archive` is confirmed, not_needed or failed; a managed
    worker adds `container` (stopped once ReadEnvironmentStatuses confirms it)."""
    outcomes, containers = [], []
    for name in row.get("helpers") or []:
        before = time.monotonic()
        res = pool.release(
            worker_key(row, name), verify_container_s=verify_container_s, binding=(row.get("workers") or {}).get(name)
        )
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
        outcomes.append(_archive_history(row, name, res["remote_archive"]))
        if res.get("container"):
            containers.append(res["container"])
    if any(o not in ("confirmed", "not_needed", "unknown") for o in outcomes):
        archive = "failed"
    else:
        archive = next((s for s in ("unknown", "confirmed") if s in outcomes), "not_needed")
    out = {"remote_archive": archive}
    if containers:
        out["container"] = containers[0] if len(set(containers)) == 1 else ",".join(containers)
    return out
