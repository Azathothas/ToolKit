# SPDX-License-Identifier: 0BSD
"""Live contract canary for the undocumented backends this bridge depends on.

Each check performs one cheap read-only call and validates the response SHAPE by
key path. Only key names are ever recorded: values can hold account, room or
thread identifiers. A shape fingerprint per check is persisted so a later run can
report keys that appeared or disappeared since the last passing run. Drift then
surfaces as a named finding instead of a failure deep inside a turn.

Besides shape checks there are three judged kinds:
- RPC liveness: each ASB method is sent `{}`. INVALID_ARGUMENT (or another refusal that proves the
  method parsed the request) means the method is served; 404/UNIMPLEMENTED means it was renamed or
  removed. Methods that could act on `{}` (Prewarm creates a thread) or stream (Attach) are not probed.
- Catalog gating: `/wham/models` is fetched for each candidate client version and the slugs that only
  some versions see are reported.
- Value sets: low-cardinality enum values (originators, thread sources, statuses, environment kinds) are
  recorded; a value outside the known set and never seen before is a warning, not a failure.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .profile_paths import make_directory
from . import wire
from .asb import RPC_METHODS, TURN_STATUSES, AsbInvalidArgumentError, turn_status_class
from .backend import BACKEND_PATHS, ROOM_PATHS
from .errors import BridgeError, RpcUnavailableError, ThreadNotFoundError
from .registry import process as bridge_env
from .sessions import _atomic_write_json

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
# A recorded enum value: short, no whitespace, and not shaped like an identifier.
_VALUE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")
_ID_LIKE_RE = re.compile(r"\d{4,}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}")
MAX_VALUES_PER_SET = 32
STATE_FILE = "contract.json"
# Shapes deeper than this carry no routing-relevant structure and only bloat the fingerprint.
MAX_DEPTH = 4
# A list is sampled from its first elements only; element shapes are merged.
LIST_SAMPLE = 3
SLOW_LIMIT_MS = 10_000
SLOW_FAILURE_COUNT = 3


@dataclass(frozen=True)
class Requirement:
    """One required key path. `alternatives` are equivalent spellings; any one satisfies it.

    Path syntax: dot-separated keys; `[]` descends into every sampled list element.
    """

    path: str
    alternatives: tuple[str, ...] = ()

    def spellings(self) -> tuple[str, ...]:
        return (self.path, *self.alternatives)


# judge(response, error, state_entry) -> (status, detail, state_entry_to_keep). Exactly one of
# response and error is set. status is ok | warn | drift | error.
Judge = Callable[[Any, "BridgeError | None", "dict[str, Any] | None"], tuple[str, dict[str, Any], Any]]


@dataclass
class Check:
    name: str
    plane: str
    call: Callable[[Any], Any]
    requires: tuple[Requirement, ...] = ()
    # A check whose precondition is absent (e.g. no worker thread exists) is skipped, never failed.
    optional: bool = False
    # A judged check decides its own status (liveness, gating, value sets) instead of a shape check.
    judge: Judge | None = None


@dataclass
class CheckResult:
    name: str
    plane: str
    status: str  # ok | warn | drift | error | skipped
    missing: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    added_keys: list[str] = field(default_factory=list)
    removed_keys: list[str] = field(default_factory=list)
    error_code: str | None = None
    error: str | None = None
    wall_ms: int = 0
    fingerprint: str | None = None
    timings: list = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "plane": self.plane, "status": self.status, "wall_ms": self.wall_ms}
        if self.status == "slow":
            out["functional_status"] = "ok"
        out["slow_limit_ms"] = SLOW_LIMIT_MS
        connects = [r["connect_ms"] for r in self.timings if r.get("connect_ms") is not None]
        out["connect_ms"] = round(sum(connects), 2) if connects else None
        # Response-header wait is observable from the client (includes network transit).
        waits = [r["headers_ms"] for r in self.timings if r.get("headers_ms") is not None]
        out["server_ms"] = round(sum(waits), 2) if waits else None
        for key in ("missing", "added_keys", "removed_keys"):
            value = getattr(self, key)
            if value:
                out[key] = value
        if self.error_code:
            out["error_code"] = self.error_code
        if self.error:
            out["error"] = self.error
        if self.detail:
            out["detail"] = self.detail
        return out


def key_paths(obj: Any, prefix: str = "", depth: int = 0) -> set[str]:
    """Return every key path in `obj` (keys only, never values)."""
    paths: set[str] = set()
    if depth > MAX_DEPTH:
        return paths
    if isinstance(obj, dict):
        for key, value in obj.items():
            if not isinstance(key, str):
                continue
            path = f"{prefix}.{key}" if prefix else key
            paths.add(path)
            paths |= key_paths(value, path, depth + 1)
    elif isinstance(obj, list):
        inner = f"{prefix}[]" if prefix else "[]"
        for element in obj[:LIST_SAMPLE]:
            paths |= key_paths(element, inner, depth + 1)
    return paths


def _has_path(paths: set[str], path: str) -> bool:
    if path in paths:
        return True
    # An element requirement on an EMPTY list holds vacuously: an empty page is valid data.
    if "[]" in path:
        head = path.split("[]", 1)[0]
        if head and head in paths and not any(p.startswith(head + "[]") for p in paths):
            return True
    return False


def evaluate(response: Any, requires: Iterable[Requirement]) -> list[str]:
    """Return the requirement paths that no spelling satisfies."""
    paths = key_paths(response)
    missing: list[str] = []
    for req in requires:
        if not any(_has_path(paths, s) for s in req.spellings()):
            missing.append(req.path)
    return missing


def fingerprint(paths: Iterable[str]) -> str:
    joined = "\n".join(sorted(paths)).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()[:16]


class _Skip(Exception):
    """Raised by a check whose precondition is absent."""


def _read_first_live_child(clients: Any, attempts: int = 6) -> Any:
    """ReadThread on the first Dot child thread that still exists.

    Hidden automation children are purged server-side while still listed, so a
    not-found on one candidate is expected and the next is tried.
    """
    listing = clients.backend.list_threads(limit=50, include_hidden=True)
    tried = 0
    for item in listing.get("items") or []:
        if not (isinstance(item, dict) and item.get("parent_thread_id") and item.get("thread_id")):
            continue
        if tried >= attempts:
            break
        tried += 1
        try:
            return clients.asb.read_thread(str(item["thread_id"]))
        except BridgeError as exc:
            if exc.code != "thread_not_found":
                raise
    raise _Skip("no readable Dot child thread")


def default_checks() -> list[Check]:
    """The contract this bridge relies on. Field names come from the code paths that read them."""
    return [
        Check(
            "dots.list",
            "room",
            lambda c: c.backend.request_json(
                "GET", BACKEND_PATHS["dots"], params={"limit": 5, "include_room_preview": "false"}
            ),
            (
                Requirement("items"),
                Requirement("items[].id"),
                Requirement("items[].display_name", ("items[].name",)),
            ),
        ),
        Check(
            "dots.primary",
            "room",
            lambda c: c.backend.get_primary_dot(),
            # Observed 2026-12-14: {"profile": {...}, "selection": {"aeon_id", "thread_id", ...}}.
            (
                Requirement("profile.id", ("tbo_id", "id", "selection.aeon_id")),
                Requirement("selection.thread_id", ("profile.active_root_thread_id",)),
            ),
        ),
        Check(
            "dots.threads",
            "worker",
            lambda c: c.backend.list_threads(limit=5, include_hidden=True),
            (
                Requirement("items"),
                Requirement("items[].thread_id"),
                Requirement("items[].parent_thread_id"),
                Requirement("items[].is_dot_managed"),
                Requirement("cursor", ("next_cursor",)),
            ),
        ),
        Check(
            "room.messages",
            "room",
            lambda c: c.backend.read_messages_raw(c.backend.resolve_dot(None)[1], limit=1),
            (Requirement("items", ("messages",)),),
        ),
        Check(
            "usage.wham",
            "quota",
            lambda c: c.backend.get_usage(),
            (
                Requirement("rate_limit", ("rate_limits",)),
                Requirement("rate_limit.secondary_window", ("rate_limit.secondary",)),
                Requirement("rate_limit.allowed"),
            ),
        ),
        Check(
            "models.wham",
            "catalog",
            lambda c: c.backend.get_wham_models(),
            (
                Requirement("models"),
                Requirement("models[].slug"),
                Requirement("models[].context_window"),
                Requirement("models[].supported_reasoning_levels"),
            ),
        ),
        Check(
            "ws.url",
            "room",
            lambda c: c.backend.request_json("GET", ROOM_PATHS["ws_url"]),
            (Requirement("websocket_url"),),
        ),
        Check(
            "asb.models",
            "asb",
            lambda c: c.asb.list_models(limit=5),
            (Requirement("data.values", ("data", "models")),),
        ),
        Check(
            "asb.read_thread",
            "worker",
            _read_first_live_child,
            (
                Requirement("thread"),
                Requirement("thread.id"),
                Requirement("thread.originator", ("thread.source",)),
                Requirement("thread.status"),
            ),
            optional=True,
        ),
        Check(
            "asb.list_turns",
            "worker",
            _list_turns_of_first_child,
            (Requirement("data.values", ("turns",)), Requirement("data.values[].id", ("turns[].id",))),
            optional=True,
        ),
        Check(
            "asb.ephemeral_items",
            "asb",
            _ephemeral_items,
            (Requirement("data.values", ("items",)),),
            optional=True,
        ),
        Check(
            "asb.list_threads",
            "asb",
            lambda c: c.asb.list_threads(limit=5),
            (Requirement("data.values", ("threads", "data")),),
        ),
        Check(
            "dots.computers",
            "environment",
            lambda c: c.backend.list_computers(include_cloud=True),
            (
                Requirement("items", ("computers",)),
                Requirement("items[].environment_id", ("computers[].environment_id",)),
                Requirement("items[].kind", ("computers[].kind",)),
                Requirement("items[].status", ("computers[].status",)),
            ),
        ),
        Check(
            "asb.environment_statuses",
            "environment",
            _environment_statuses,
            (Requirement("data.values", ("data",)), Requirement("data.values[].status", ("data[].status",))),
            optional=True,
        ),
        Check("models.gating", "catalog", _models_by_version, judge=_judge_gating),
        Check("values.enums", "asb", _collect_values, judge=_judge_values, optional=True),
        *liveness_checks(),
    ]


# --- judged checks -------------------------------------------------------------------------------

# ASB methods a runtime path calls. A method outside this set that is unavailable is a warning only.
REQUIRED_RPCS: frozenset[str] = frozenset(
    {
        "READ_RATE_LIMITS",
        "RESUME",
        "ADD_USER_MESSAGE",
        "RESPOND_SERVER_REQUEST",
        "INTERRUPT_TURN",
        "READ_THREAD",
        "LIST_TURNS",
        "LIST_ITEMS",
        "ARCHIVE_THREAD",
        "FORK",
        "UPDATE_CONFIG",
        "EXECUTE_COMMAND",
        "READ_FILE",
        "WRITE_FILE",
        "READ_DIRECTORY",
        "READ_ENVIRONMENT_STATUSES",
        "READ_ENVIRONMENT_INFO",
    }
)
# Never probed with `{}`: Prewarm may create a thread from defaults; Attach is a stream; ListModels has
# its own shape check.
UNPROBED_RPCS: frozenset[str] = frozenset({"PREWARM", "ATTACH", "LIST_MODELS"})


def liveness_checks() -> list[Check]:
    out = []
    for key in sorted(RPC_METHODS):
        if key in UNPROBED_RPCS:
            continue
        out.append(
            Check(
                f"rpc.{key.lower()}",
                "asb",
                (lambda method: lambda c: c.asb.unary(method, {}, timeout=30.0))(RPC_METHODS[key]),
                judge=_liveness_judge(key),
            )
        )
    out.append(
        Check(
            "rpc.control_unknown_method",
            "asb",
            lambda c: c.asb.unary(CONTROL_RPC, {}, timeout=30.0),
            judge=_judge_control,
        )
    )
    return out


# A method that cannot exist. If the server's reply to it is not recognised as "method unavailable",
# every liveness verdict above could be a false "alive", so the control is drift.
CONTROL_RPC = "ThreadService/DotBridgeCanaryNoSuchMethod"


def _judge_control(response: Any, error: BridgeError | None, _entry: Any) -> tuple[str, dict[str, Any], Any]:
    if isinstance(error, RpcUnavailableError):
        return "ok", {"verdict": "unavailable_recognised"}, None
    if error is None:
        return "drift", {"verdict": "served", "note": "a nonexistent method answered; liveness unreliable"}, None
    if getattr(error, "status_code", None) in (None, 429) or (getattr(error, "status_code", 0) or 0) >= 500:
        return "error", {"verdict": "inconclusive", "error_code": error.code}, None
    return "drift", {"verdict": error.code, "note": "unknown-method reply not recognised; liveness unreliable"}, None


def _liveness_judge(key: str) -> Judge:
    def judge(response: Any, error: BridgeError | None, _entry: Any) -> tuple[str, dict[str, Any], Any]:
        if error is None:
            return "ok", {"verdict": "served"}, None
        if isinstance(error, RpcUnavailableError):
            status = "drift" if key in REQUIRED_RPCS else "warn"
            return status, {"verdict": "unavailable", "status_code": error.status_code}, None
        if isinstance(error, (AsbInvalidArgumentError, ThreadNotFoundError)):
            return "ok", {"verdict": error.code}, None
        code = getattr(error, "status_code", None)
        if isinstance(code, int) and 400 <= code < 500 and code != 429:
            # Refused after routing (permission, precondition): the method exists.
            return "ok", {"verdict": f"refused_{code}"}, None
        return "error", {"verdict": "inconclusive", "error_code": error.code}, None

    return judge


def _first_live_child_id(clients: Any, attempts: int = 6) -> str:
    listing = clients.backend.list_threads(limit=50, include_hidden=True)
    tried = 0
    for item in listing.get("items") or []:
        if not (isinstance(item, dict) and item.get("parent_thread_id") and item.get("thread_id")):
            continue
        if tried >= attempts:
            break
        tried += 1
        try:
            clients.asb.read_thread(str(item["thread_id"]))
        except BridgeError as exc:
            if exc.code != "thread_not_found":
                raise
            continue
        return str(item["thread_id"])
    raise _Skip("no readable Dot child thread")


def _list_turns_of_first_child(clients: Any) -> Any:
    return clients.asb.list_turns(_first_live_child_id(clients), limit=5)


def _ephemeral_items(clients: Any) -> Any:
    listing = clients.asb.list_threads(limit=20)
    for thread in (listing.get("data") or {}).get("values", []):
        if thread.get("ephemeral") is True and (tid := thread.get("id")):
            turns = clients.asb.list_turns(tid, limit=5)
            for turn in (turns.get("data") or {}).get("values", []):
                if turn_status_class(turn.get("status")) == "completed" and turn.get("id"):
                    return clients.asb.list_items(tid, turn_id=turn["id"], limit=1)
            raise _Skip("no completed turn among up to five turns of the first sampled ephemeral thread")
    raise _Skip("no ephemeral thread with an ID among up to 20 sampled threads")


def _computer_rows(clients: Any) -> list[dict[str, Any]]:
    res = clients.backend.list_computers(include_cloud=True)
    rows = (res.get("items") or res.get("computers") or []) if isinstance(res, dict) else []
    return [r for r in rows if isinstance(r, dict)]


def _environment_statuses(clients: Any) -> Any:
    ids = [str(r["environment_id"]) for r in _computer_rows(clients) if r.get("environment_id")]
    if not ids:
        raise _Skip("no environment listed for the Dot")
    return clients.asb.unary(
        RPC_METHODS["READ_ENVIRONMENT_STATUSES"], {"environment_ids": {"values": ids[:1]}}, timeout=30.0
    )


def candidate_client_versions(home: Path | None = None) -> list[str]:
    """Client versions whose /wham/models catalogs are compared: detected CLI, Codex's cache, env pin."""
    from .runtime_env import detect_codex_cli_version

    found: list[str] = []
    cache_ver = None
    if home is not None:
        try:
            data = json.loads((home / "models_cache.json").read_text(encoding="utf-8-sig"))
            cache_ver = data.get("client_version") if isinstance(data, dict) else None
        except (OSError, ValueError):
            cache_ver = None
    for ver in (detect_codex_cli_version(), cache_ver, bridge_env.get("DOT_BRIDGE_CODEX_CLI_VERSION")):
        if isinstance(ver, str) and re.fullmatch(r"\d+\.\d+\.\d+", ver.strip()) and ver.strip() not in found:
            found.append(ver.strip())
    return found


def _models_by_version(clients: Any) -> dict[str, list[str]]:
    versions = getattr(clients, "client_versions", None) or candidate_client_versions(getattr(clients, "home", None))
    out: dict[str, list[str]] = {}
    for ver in versions:
        res = clients.backend.get_wham_models(client_version=ver)
        rows = res.get("models") if isinstance(res, dict) else None
        out[ver] = sorted(str(m["slug"]) for m in rows or [] if isinstance(m, dict) and isinstance(m.get("slug"), str))
    return out


def _judge_gating(response: Any, error: BridgeError | None, _entry: Any) -> tuple[str, dict[str, Any], Any]:
    if error is not None:
        return "error", {"error_code": error.code}, None
    by_version: dict[str, list[str]] = response
    every = sorted({slug for slugs in by_version.values() for slug in slugs})
    gated = {
        slug: sorted(v for v, slugs in by_version.items() if slug not in slugs)
        for slug in every
        if any(slug not in slugs for slugs in by_version.values())
    }
    detail: dict[str, Any] = {"versions": {v: len(s) for v, s in by_version.items()}, "models": len(every)}
    if gated:
        detail["gated"] = {slug: {"missing_for": versions} for slug, versions in gated.items()}
    if not by_version:
        return "warn", {"note": "no client version detected"}, None
    return ("warn" if gated else "ok"), detail, None


def _known_values() -> dict[str, frozenset[str]]:
    from .wire import TURN_STATUS_CLASSES
    from .worker_plane import ORBIT_ORIGINATORS, ROOT_THREAD_SOURCES

    return {
        "originator": frozenset(ORBIT_ORIGINATORS) | {"codex_work_cca", "Codex Desktop"},
        "thread_source": frozenset(ROOT_THREAD_SOURCES) | {"aeon_child"},
        "thread_status": frozenset({"idle", "active", "notLoaded", "systemError"}),
        "turn_status": frozenset(TURN_STATUSES) | TURN_STATUS_CLASSES,
        "image_generation": frozenset({"completed_inline", "failure", "in_progress", "generating"}),
        "environment_kind": frozenset({"user", "openai_cloud"}),
        "environment_status": frozenset({"connected", "disconnected", "offline"}),
    }


def _value(raw: Any) -> str | None:
    if isinstance(raw, dict) and len(raw) == 1:
        raw = next(iter(raw))  # a proto oneof such as {"idle": {}}
    if isinstance(raw, str) and _VALUE_RE.match(raw) and not _ID_LIKE_RE.search(raw):
        return raw
    return None


def _generation_shape(item):
    if not isinstance(item, dict):
        return None
    name = wire.table("asb.media_fields")["generation"]
    if name not in item:
        return None
    value = item[name]
    if not isinstance(value, dict) or not isinstance(value.get("id"), str):
        return "unknown_shape"
    status = value.get("status")
    if value.get("failure") is not None or status == "failed":
        return "failure"
    if status in ("in_progress", "generating"):
        return status
    if status == "completed":
        return "completed_inline" if isinstance(value.get("result"), str) and value["result"] else "missing_inline"
    return "unknown_status"


def _collect_values(clients: Any, reads: int = 3) -> dict[str, list[str]]:
    sets: dict[str, set[str]] = {k: set() for k in _known_values()}

    def add(name: str, raw: Any) -> None:
        val = _value(raw)
        if val is not None:
            sets[name].add(val)

    listing = clients.backend.list_threads(limit=50, include_hidden=True)
    done = 0
    for item in listing.get("items") or []:
        if done >= reads or not (isinstance(item, dict) and item.get("thread_id")):
            continue
        try:
            res = clients.asb.read_thread(str(item["thread_id"]))
        except BridgeError as exc:
            if exc.code == "thread_not_found":
                continue
            raise
        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
        add("originator", thread.get("originator"))
        add("thread_source", thread.get("threadSource") or thread.get("source"))
        add("thread_status", thread.get("status"))
        done += 1
        if done == 1:
            turns = clients.asb.list_turns(str(item["thread_id"]), limit=5)
            data = turns.get("data") if isinstance(turns.get("data"), dict) else {}
            for turn in data.get("values") or turns.get("turns") or []:
                if isinstance(turn, dict):
                    add("turn_status", turn.get("status"))
                    # Passive shape probe only. Never request generation or record result,
                    # prompt, path, failure contents, or an arbitrary upstream status.
                    items = turn.get("items")
                    if isinstance(items, dict):
                        items = items.get("values")
                    if isinstance(items, list):
                        for entry in items:
                            if isinstance(entry, dict):
                                shape = _generation_shape(entry.get("item", entry))
                                if shape:
                                    add("image_generation", shape)
    for row in _computer_rows(clients):
        add("environment_kind", row.get("kind"))
        add("environment_status", row.get("status"))
    if not done:
        raise _Skip("no readable thread")
    return {k: sorted(v)[:MAX_VALUES_PER_SET] for k, v in sets.items()}


def _judge_values(response: Any, error: BridgeError | None, entry: Any) -> tuple[str, dict[str, Any], Any]:
    if error is not None:
        return "error", {"error_code": error.code}, entry
    known = _known_values()
    seen_before: dict[str, list[str]] = (entry or {}).get("values") or {}
    new: dict[str, list[str]] = {}
    merged: dict[str, list[str]] = {}
    for name, values in response.items():
        before = set(seen_before.get(name) or [])
        fresh = [v for v in values if v not in known.get(name, frozenset()) and v not in before]
        if fresh:
            new[name] = fresh
        merged[name] = sorted(before | set(values))[:MAX_VALUES_PER_SET]
    detail: dict[str, Any] = {"values": response}
    if new:
        detail["unseen"] = new
    return ("warn" if new else "ok"), detail, {"values": merged}


def _private_dir(home: Path) -> Path:
    folder = home / ".dot_bridge"
    make_directory(folder, parents=True, exist_ok=True)
    return folder


def load_state(home: Path) -> dict[str, Any]:
    path = _private_dir(home) / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema_version": SCHEMA_VERSION, "checks": {}}
    except ValueError:
        log.warning("contract state unreadable; starting fresh")
        return {"schema_version": SCHEMA_VERSION, "checks": {}}
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        return {"schema_version": SCHEMA_VERSION, "checks": {}}
    data.setdefault("checks", {})
    return data


def save_state(home: Path, state: dict[str, Any]) -> None:
    # The shared writer retries a Windows sharing violation (an indexer or scanner holding the file).
    _atomic_write_json(_private_dir(home) / STATE_FILE, state)


class _WithHome:
    """The caller's clients plus the profile home (catalog gating reads Codex's cache version)."""

    def __init__(self, clients: Any, home: Path) -> None:
        self._clients = clients
        self.home = getattr(clients, "home", None) or home

    def __getattr__(self, name: str) -> Any:
        return getattr(self._clients, name)


def run_checks(
    clients: Any,
    home: Path,
    *,
    checks: list[Check] | None = None,
    persist: bool = True,
    slow_limit: int = SLOW_FAILURE_COUNT,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run every check; never raise for a backend failure. Returns a JSON-safe report."""
    if slow_limit < 0:
        from .errors import ValidationError

        raise ValidationError("Use a nonnegative --slow-limit.")
    state = load_state(home)
    known: dict[str, Any] = state["checks"]
    clients = _WithHome(clients, home)
    results: list[CheckResult] = []
    from .rpc_log import contract_timings

    for check in checks if checks is not None else default_checks():
        timings = []
        token = contract_timings.set(timings)
        try:
            started = clock()
            if check.judge is not None:
                results.append(_run_judged(check, clients, known, clock, started))
                continue
            try:
                response = check.call(clients)
            except _Skip as exc:
                results.append(CheckResult(check.name, check.plane, "skipped", error=str(exc)))
                continue
            except BridgeError as exc:
                results.append(
                    CheckResult(
                        check.name,
                        check.plane,
                        "error",
                        error_code=exc.code,
                        error=type(exc).__name__,
                        wall_ms=int((clock() - started) * 1000),
                    )
                )
                continue
            except Exception as exc:  # noqa: BLE001 - a canary reports every failure class instead of aborting the run
                results.append(
                    CheckResult(
                        check.name,
                        check.plane,
                        "error",
                        error_code="unexpected",
                        error=type(exc).__name__,
                        wall_ms=int((clock() - started) * 1000),
                    )
                )
                continue
            wall = int((clock() - started) * 1000)
            paths = key_paths(response)
            missing = evaluate(response, check.requires)
            result = CheckResult(
                check.name,
                check.plane,
                "drift" if missing else "ok",
                missing=missing,
                wall_ms=wall,
                fingerprint=fingerprint(paths),
            )
            previous = known.get(check.name)
            if isinstance(previous, dict) and isinstance(previous.get("paths"), list):
                before = set(previous["paths"])
                result.added_keys = sorted(paths - before)[:40]
                result.removed_keys = sorted(before - paths)[:40]
            if not missing:
                known[check.name] = {"fingerprint": result.fingerprint, "paths": sorted(paths)}
            results.append(result)
        finally:
            contract_timings.reset(token)
            if results:
                results[-1].timings = timings
    if persist:
        try:
            save_state(home, state)
        except OSError:
            log.warning("contract state not saved")
    counts: dict[str, int] = {}
    for res in results:
        if res.status == "ok" and res.wall_ms > SLOW_LIMIT_MS:
            res.status = "slow"
        counts[res.status] = counts.get(res.status, 0) + 1
    functional_ok = not any(r.status in ("drift", "error") for r in results)
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": functional_ok and (slow_limit == 0 or counts.get("slow", 0) < slow_limit),
        "functional_ok": functional_ok,
        "counts": counts,
        "checks": [r.to_dict() for r in results],
    }


def _run_judged(
    check: Check, clients: Any, known: dict[str, Any], clock: Callable[[], float], started: float
) -> CheckResult:
    assert check.judge is not None
    response: Any = None
    error: BridgeError | None = None
    try:
        response = check.call(clients)
    except _Skip as exc:
        return CheckResult(check.name, check.plane, "skipped", error=str(exc))
    except BridgeError as exc:
        error = exc
    except Exception as exc:  # noqa: BLE001 - a canary reports every failure class instead of aborting the run
        return CheckResult(
            check.name,
            check.plane,
            "error",
            error_code="unexpected",
            error=type(exc).__name__,
            wall_ms=int((clock() - started) * 1000),
        )
    entry = known.get(check.name)
    status, detail, keep = check.judge(response, error, entry if isinstance(entry, dict) else None)
    if keep is not None:
        known[check.name] = keep
    return CheckResult(
        check.name,
        check.plane,
        status,
        detail=detail,
        error_code=error.code if error is not None else None,
        wall_ms=int((clock() - started) * 1000),
    )
