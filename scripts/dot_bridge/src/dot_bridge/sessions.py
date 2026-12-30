# SPDX-License-Identifier: 0BSD
"""Per-profile zero-PII multi-project isolated session registry and parallel fanout.

Persists project session metadata at `<codex_home>/.dot_bridge/sessions.json` behind
a dedicated `sessions.lock` (atomic temp+replace, mode 0600 on POSIX, NEVER holds
`auth.lock`). Strictly stores metadata only (ZERO prompt or reply text).

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import json
import random
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filelock import Timeout

from .profile_locks import FileLock
from .analytics import (
    STATE_DIR_NAME,
    AnalyticsLedger,
    ModelCapabilityResolver,
    QuotaInspector,
    _ensure_private_dir,
)
from .arguments import TASK, check, check_dot_tier, check_model
from .asb import (
    DEFAULT_APPROVAL_POLICY,
    DEFAULT_SANDBOX_MODE,
    AsbClient,
)
from .backend import DotsBackendClient, dot_display_label
from .credits import refuse_codex_fallback, require_codex_credits
from .delegate import CorrectionCost, RoomAccounting, run_room_turn
from .errors import (
    BridgeError,
    ThreadNotFoundError,
    UsageLimitExceededError,
    ValidationError,
    redact_text,
)
from .fileio import REPLACE_ATTEMPTS, _warn_not_private, atomic_write_bytes, read_shared
from .registry import process as bridge_env
from .room_protocol import RoomUploads
from .ws import DotsWsClient, TurnTiming

if TYPE_CHECKING:
    from .responses import Turn

SESSIONS_FILENAME = "sessions.json"
SESSIONS_LOCK_NAME = "sessions.lock"
SESSIONS_SCHEMA_VERSION = 1
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_PROJECT_TIMEOUT = 240.0
MIN_PROJECT_TIMEOUT = 1.0
MAX_PROJECT_TIMEOUT = 600.0
DEFAULT_FANOUT_WORKERS = 6
MAX_FANOUT_TASKS = 32
DEFAULT_FANOUT_JITTER_MS = 200
WORKSPACE_MODES = ("off", "read", "write")


def _validated_workspace_base(
    base: Path | None, mode: str, plane: str, fallback_plane: str, allow_cross_profile: bool
) -> Path | None:
    if mode == "off":
        return None
    if mode not in WORKSPACE_MODES:
        raise ValidationError("workspace must be 'off', 'read' or 'write'.")
    if not isinstance(base, Path) or not base.is_absolute():
        raise ValidationError("Workspace access requires an absolute workspace_base.")
    if plane != "subagent" or fallback_plane != "none" or allow_cross_profile:
        raise ValidationError(
            "Workspace access requires plane subagent (Codex credits, opt-in --allow-codex-credits) without "
            "fallback or cross-profile access."
        )
    return base


MAX_FANOUT_JITTER_MS = 5000


def _resolve_fanout_jitter_ms(override_ms: int | None = None) -> int:
    if override_ms is not None:
        return max(0, min(int(override_ms), MAX_FANOUT_JITTER_MS))
    raw = (bridge_env.get("DOT_BRIDGE_FANOUT_JITTER_MS") or "").strip()
    if raw:
        try:
            return max(0, min(int(raw), MAX_FANOUT_JITTER_MS))
        except ValueError:
            pass
    return DEFAULT_FANOUT_JITTER_MS


ALLOWED_SESSION_FIELDS = frozenset(
    {
        "project_id",
        "thread_id",
        "plane",
        "dot_id",
        "profile",
        "model",
        "effort",
        "service_tier",
        "context_window",
        "ephemeral",
        "environment_id",
        "created_at",
        "last_used",
        "turn_count",
        "total_tokens",
        "last_context_tokens",
        "model_context_window",
        "status",
    }
)


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def validate_project_id(project_id: str) -> str:
    if not isinstance(project_id, str) or not PROJECT_ID_RE.match(project_id.strip()):
        raise ValidationError(
            f"Invalid project_id {project_id!r}; expected 1-64 chars starting with [A-Za-z0-9] matching [A-Za-z0-9._-]."
        )
    return project_id.strip()


def clamp_timeout(value: Any, *, default: float = DEFAULT_PROJECT_TIMEOUT) -> float:
    """Safely parse and clamp a caller timeout to [MIN_PROJECT_TIMEOUT, MAX_PROJECT_TIMEOUT]."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValidationError(f"Invalid timeout {value!r}; expected a number.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Invalid timeout {value!r}; expected a number.") from exc
    if parsed != parsed:  # NaN check
        raise ValidationError("Invalid timeout: NaN.")
    return max(MIN_PROJECT_TIMEOUT, min(MAX_PROJECT_TIMEOUT, parsed))


def parse_optional_int(value: Any, *, field_name: str) -> int | None:
    """Safely parse an optional integer, rejecting booleans and non-numeric values."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValidationError(f"Invalid {field_name}: boolean is not allowed.")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    raise ValidationError(f"Invalid {field_name} {value!r}; expected an integer.")


def cli_window(value: str) -> int | str:
    """Argparse converter shared by numeric windows and the explicit standard policy."""
    return "default" if value.strip().lower() == "default" else int(value)


def parse_context_window_arg(value: Any, *, field_name: str = "context_window") -> int | str | None:
    """Parse an optional context_window accepting None, 'default' (opt-out), or integer."""
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() == "default":
        return "default"
    return parse_optional_int(value, field_name=field_name)


def _atomic_write_json(
    path: Path, payload: dict[str, Any], *, attempts: int = REPLACE_ATTEMPTS, require_private: bool = False
) -> None:
    """Private state files: owner-only (fileio.restrict_to_owner) before they appear under their name."""
    _ensure_private_dir(path.parent)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if require_private:
        try:
            atomic_write_bytes(path, serialized.encode("utf-8"), attempts=attempts, require_private=True)
        except PermissionError as exc:
            raise PermissionError(
                "The private record could not be written. Check owner-only write access to the profile and repeat the command."
            ) from exc
    elif atomic_write_bytes(path, serialized.encode("utf-8"), private=True, attempts=attempts) is False:
        _warn_not_private(path)


class ProjectSessionRegistry:
    """Atomic, lock-guarded, zero-PII store for project -> persistent thread mappings."""

    def __init__(self, codex_home: Path) -> None:
        self.codex_home = codex_home.expanduser().resolve()
        self.state_dir = self.codex_home / STATE_DIR_NAME
        self.store_path = self.state_dir / SESSIONS_FILENAME
        self.lock_path = self.state_dir / SESSIONS_LOCK_NAME

    def _read_locked(self) -> dict[str, Any]:
        def unique(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError("Duplicate registry key")
            return result

        try:
            data = json.loads(read_shared(self.store_path, encoding="utf-8-sig"), object_pairs_hook=unique)
        except FileNotFoundError:
            return {"version": SESSIONS_SCHEMA_VERSION, "projects": {}}
        except (OSError, ValueError) as exc:
            raise BridgeError(
                "Cannot read sessions.json. Preserve it and restore a valid backup.", code="invalid_registry"
            ) from exc
        if (
            not isinstance(data, dict)
            or set(data) != {"version", "projects"}
            or type(data.get("version")) is not int
            or data.get("version") != SESSIONS_SCHEMA_VERSION
            or not isinstance(data.get("projects"), dict)
        ):
            raise BridgeError("Invalid sessions.json schema. Restore a valid backup.", code="invalid_registry")
        return data

    def _write_locked(self, data: dict[str, Any]) -> None:
        # Existing invalid rows remain fenced and byte values are preserved.
        # upsert allowlists new values before they enter this document.
        _atomic_write_json(self.store_path, data)

    @staticmethod
    def valid_row(pid, row):
        if (
            not PROJECT_ID_RE.fullmatch(pid)
            or not isinstance(row, dict)
            or row.get("project_id") != pid
            or row.keys() - ALLOWED_SESSION_FIELDS
        ):
            return False
        numeric = {"turn_count", "total_tokens", "last_context_tokens", "model_context_window"}
        for key, value in row.items():
            if value is None:
                continue
            if key in numeric:
                if type(value) is not int or value < 0:
                    return False
            elif key == "ephemeral":
                if type(value) is not bool:
                    return False
            elif key == "context_window" and type(value) is int:
                continue
            elif not isinstance(value, str):
                return False
        return True

    def _entry(self, data, pid):
        projects = data["projects"]
        if pid in projects and not self.valid_row(pid, projects[pid]):
            raise BridgeError("Invalid project record. Preserve its thread binding.", code="invalid_registry")
        return projects.get(pid)

    def get(self, project_id: str) -> dict[str, Any] | None:
        pid = validate_project_id(project_id)
        _ensure_private_dir(self.state_dir)
        with FileLock(str(self.lock_path), timeout=15):
            entry = self._entry(self._read_locked(), pid)
            return dict(entry) if isinstance(entry, dict) else None

    def list_all(self) -> list[dict[str, Any]]:
        _ensure_private_dir(self.state_dir)
        with FileLock(str(self.lock_path), timeout=15):
            projects = self._read_locked()["projects"]
            items = [dict(v) for k, v in projects.items() if self.valid_row(k, v)]
        items.sort(key=lambda r: str(r.get("last_used") or ""), reverse=True)
        return items

    def upsert(self, project_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        pid = validate_project_id(project_id)
        _ensure_private_dir(self.state_dir)
        with FileLock(str(self.lock_path), timeout=15):
            data = self._read_locked()
            existing = dict(self._entry(data, pid) or {})
            now_iso = _utc_now_iso()
            existing.setdefault("project_id", pid)
            existing.setdefault("created_at", now_iso)
            existing.setdefault("turn_count", 0)
            existing.setdefault("total_tokens", 0)
            existing.setdefault("status", "active")
            for k, v in updates.items():
                if k in ALLOWED_SESSION_FIELDS:
                    existing[k] = v
            existing["last_used"] = updates.get("last_used") or now_iso
            data["projects"][pid] = existing
            self._write_locked(data)
            return dict(existing)

    def delete(self, project_id: str) -> dict[str, Any] | None:
        pid = validate_project_id(project_id)
        _ensure_private_dir(self.state_dir)
        with FileLock(str(self.lock_path), timeout=15):
            data = self._read_locked()
            self._entry(data, pid)
            removed = data["projects"].pop(pid, None)
            if removed is not None:
                self._write_locked(data)
            return dict(removed) if isinstance(removed, dict) else None


class ProjectSessionManager:
    """Orchestrates strictly isolated multi-project persistent sessions and parallel fanout."""

    def __init__(
        self,
        backend: DotsBackendClient,
        asb: AsbClient,
        *,
        profile_name: str = "default",
        ws_client: DotsWsClient | None = None,
        ledger: AnalyticsLedger | None = None,
        quota: QuotaInspector | None = None,
        registry: ProjectSessionRegistry | None = None,
        list_hint: str = "Check dot_project_list.",
        model_resolver: ModelCapabilityResolver | None = None,
        allow_codex_credits: bool = False,
    ) -> None:
        self.backend = backend
        self.asb = asb
        self.profile_name = profile_name
        self.ws_client = ws_client or DotsWsClient(backend)
        self.ledger = ledger or AnalyticsLedger(backend.auth.codex_home)
        self.quota = quota or QuotaInspector(backend, asb, self.ledger)
        self.registry = registry or ProjectSessionRegistry(backend.auth.codex_home)
        self.list_hint = list_hint
        existing_resolver = getattr(self.asb, "model_resolver", None)
        self.model_resolver = model_resolver or existing_resolver or ModelCapabilityResolver(backend, asb)
        if existing_resolver is None:
            self.asb.model_resolver = self.model_resolver
        # plane=subagent spends Codex credits: refused unless the operator opted in (credits.py). There is no
        # failover onto another profile's Codex credits: a fallback never spends Codex credits.
        self.allow_codex_credits = bool(allow_codex_credits)
        self._locks_guard = threading.Lock()
        self._pending: dict[str, str] = {}
        # Room turn quiet-period and grace settings; None means the documented defaults.
        self.room_timing: TurnTiming | None = None

    @contextmanager
    def _get_project_lock(self, project_id: str) -> Iterator[None]:
        # Cover lookup, remote turn and save without blocking unrelated registry operations.
        folder = self.registry.state_dir / "locks"
        _ensure_private_dir(folder)
        key = hashlib.sha256(project_id.encode()).hexdigest()
        lock = FileLock(str(folder / f"{key}.lock"), timeout=0)
        try:
            lock.acquire()
        except Timeout as exc:
            raise BridgeError("Project busy. Retry after the active operation finishes.", code="busy") from exc
        try:
            yield
        finally:
            lock.release()

    def _record_turn(self, **fields: Any) -> bool:
        try:
            self.ledger.record_turn(**fields)
            return True
        except (OSError, BridgeError, Timeout):
            return False

    def _run_room_turn(
        self,
        *,
        project_id: str,
        prompt: str,
        dot: str | None,
        timeout: float,
        cancel_event: threading.Event | None,
        on_delta: Callable[[str], None] | None = None,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        failover_from: str | None = None,
        idempotency_key: str | None = None,
        response_id: str | None = None,
        room_accounting: RoomAccounting | None = None,
        protocol: Turn | None = None,
        room_uploads: RoomUploads | None = None,
        priority: str = "interactive",
    ) -> dict[str, Any]:
        started = time.monotonic()
        dot_obj, room_id = self.backend.resolve_dot(dot)
        if response_id:
            self._record_turn(
                profile=self.profile_name,
                plane="room",
                project_id=project_id,
                response_id=response_id,
                status="started",
            )
        dot_label = dot_display_label(dot_obj)
        labeled_prompt = f"[Project: {project_id}]\n{prompt.strip()}"

        correction_cost = CorrectionCost()
        try:
            turn = run_room_turn(
                self.backend,
                dot_obj=dot_obj,
                room_id=room_id,
                text=labeled_prompt,
                protocol=protocol,
                room_uploads=room_uploads,
                project_id=project_id,
                correction_cost=correction_cost,
                timeout=timeout,
                idempotency_key=idempotency_key,
                priority=priority,
                cancel_event=cancel_event,
                on_progress=on_progress,
                ws_client=self.ws_client,
                timing=self.room_timing,
            )
        except concurrent.futures.CancelledError:
            turn = None
        except BridgeError as exc:
            self._record_turn(
                profile=self.profile_name,
                plane="room",
                project_id=project_id,
                response_id=response_id,
                status="failed",
                usage=correction_cost.usage(labeled_prompt, "") if correction_cost.reply_tokens else None,
                estimated_tokens=True,
                error_code=exc.code,
                wall_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        telemetry_meta: dict[str, Any] = {}
        if turn is not None and turn.server_notice:
            telemetry_meta["server_notice"] = turn.server_notice
        if turn is not None and turn.is_throttled:
            telemetry_meta["is_throttled"] = True
        sent_id = turn.message_id if turn is not None else ""

        wall_ms = int((time.monotonic() - started) * 1000)
        reply_text = turn.text if (turn is not None and turn.complete) else ""
        if on_delta and reply_text and protocol is None:
            on_delta(reply_text)
        if turn is None or (cancel_event is not None and cancel_event.is_set()):
            status = "cancelled"
        else:
            status = turn.status
        usage_est = correction_cost.usage(labeled_prompt, reply_text)

        if turn is not None and turn.settled:
            pass  # An old outcome is no news about the account's limit.
        elif turn is not None and turn.server_notice == "orbit_daily_limit":
            from .dot_limits import remember

            remember(getattr(self.ledger, "codex_home", None), turn.server_notice, turn.text)
        elif status == "completed" and turn.complete and not turn.server_notice:
            from .dot_limits import room_success

            room_success(getattr(self.ledger, "codex_home", None))
        fields = dict(
            response_id=response_id,
            turn_ms=int((time.monotonic() - started) * 1000),
            profile=self.profile_name,
            plane="room",
            project_id=project_id,
            turn_id=sent_id or None,
            model=f"dot:{dot_label}",
            status=status,
            # The turn's own code, so that project history can tell a refusal from another failure.
            error_code=None if status == "completed" else (turn and turn.error_code) or status,
            server_notice=telemetry_meta.get("server_notice"),
            is_throttled=bool(telemetry_meta.get("is_throttled")),
            failover_from=failover_from,
            wall_ms=wall_ms,
            usage=usage_est,
            estimated_tokens=True,
        )

        if room_accounting is not None and status == "completed":
            room_accounting.defer(self._record_turn, **fields)
        else:
            self._record_turn(**fields)
        existing = self.registry.get(project_id) or {}
        # Do not clobber a subagent project's persisted plane on transient room failover.
        persisted_plane = (existing.get("plane") or "subagent") if failover_from else "room"
        session_updates: dict[str, Any] = {
            "plane": persisted_plane,
            "profile": self.profile_name,
            "ephemeral": False,
            "turn_count": int(existing.get("turn_count") or 0) + 1,
            "total_tokens": int(existing.get("total_tokens") or 0) + usage_est["total_tokens"],
            "status": "active",
        }
        if not failover_from or not existing.get("dot_id"):
            session_updates["dot_id"] = str(dot_obj.get("id") or "")
        # A verified replay must not advance or reactivate the project.
        session_rec = existing if turn and turn.replayed else self.registry.upsert(project_id, session_updates)
        out: dict[str, Any] = {
            "project_id": project_id,
            "plane": "room",
            "dot": dot_label,
            "room_id": room_id,
            "message_id": sent_id,
            "status": status,
            "complete": bool(turn is not None and turn.complete),
            "error_code": turn.error_code if turn is not None else "cancelled",
            "text": reply_text,
            "wall_ms": wall_ms,
            "usage": usage_est,
            "estimated_tokens": True,
            "session": session_rec,
        }
        if failover_from:
            out["failover_used"] = {"from": failover_from, "to": "room", "profile": self.profile_name}
        if telemetry_meta.get("server_notice"):
            out["server_notice"] = telemetry_meta["server_notice"]
            if turn and turn.error_code == "orbit_daily_limit":
                out["error"] = turn.error
        if telemetry_meta.get("is_throttled"):
            out["is_throttled"] = True
        return out

    def run(
        self,
        project_id: str,
        prompt: str,
        *,
        plane: str = "room",
        dot: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
        context_window: int | str | None = None,
        ephemeral: bool = False,
        workspace_base: Path | None = None,
        workspace: str = "off",
        fallback_plane: str = "none",
        room_fallback=None,
        allow_cross_profile: bool = False,
        response_id: str | None = None,
        room_accounting: RoomAccounting | None = None,
        protocol: Turn | None = None,
        room_uploads: RoomUploads | None = None,
        idempotency_key: str | None = None,
        resolved_settings: bool = False,
        model_alias: str | None = None,
        timeout: float = DEFAULT_PROJECT_TIMEOUT,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        cancel_event: threading.Event | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_thread_ready: Callable[[str], None] | None = None,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Run one isolated turn inside `project_id`, serialized per-project and parallel across projects."""
        pid = validate_project_id(project_id)
        room_key = None
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key.strip()) <= 256:
                raise ValidationError("idempotency_key must be 1-256 characters.")
            # HTTP supplies the principal/account-scoped key. Also isolate direct session callers.
            room_key = "project:" + hashlib.sha256(json.dumps([pid, idempotency_key]).encode()).hexdigest()
        if room_uploads is not None and (plane != "room" or room_uploads.project_id != pid):
            raise ValidationError("Room uploads require the selected room project without failover.")
        if not prompt or not prompt.strip():
            raise ValidationError("prompt is required.")
        if plane not in ("subagent", "room"):
            raise ValidationError(f"Unsupported plane {plane!r}; expected 'subagent' or 'room'.")
        refuse_codex_fallback(fallback_plane, "fallback_plane")
        if fallback_plane not in ("none", "room"):
            raise ValidationError(f"Unsupported fallback_plane {fallback_plane!r}; expected 'none' or 'room'.")
        if plane == "subagent":
            require_codex_credits(self.allow_codex_credits, "Project plane 'subagent'")
        if ephemeral and (plane == "room" or fallback_plane == "room"):
            raise ValidationError("An ephemeral project cannot use a persistent room.")
        clamped_timeout = clamp_timeout(timeout)
        parsed_cw = parse_context_window_arg(context_window, field_name="context_window")

        workspace_base = _validated_workspace_base(
            workspace_base, workspace, plane, fallback_plane, allow_cross_profile
        )
        run_turn = None
        workspace_kwargs: dict[str, Any] = {}
        if workspace_base is not None:
            if ephemeral is not True:
                raise ValidationError("Workspace access requires ephemeral=True.")
            from functools import partial

            from .workspace import workspace_tools
            from .workspace_turn import run_workspace_turn

            run_turn = partial(run_workspace_turn, self.asb)
            from .workspace_path import checked_path

            try:
                project_dir = checked_path(workspace_base, pid, directory=True)
            except Exception as exc:
                raise ValidationError("Workspace requires an existing, valid project subdirectory.") from exc
            dynamic_tools, tool_handler = workspace_tools(project_dir, workspace == "write")
            workspace_kwargs = {"dynamic_tools": dynamic_tools, "tool_handler": tool_handler}

        proj_lock = self._get_project_lock(pid)
        with proj_lock:
            existing = None if ephemeral else self.registry.get(pid)
            req_model = model or (existing.get("model") if existing else None)
            req_effort = effort or (existing.get("effort") if existing else None)
            if plane == "room":
                check_dot_tier(service_tier)
            effective_tier = (
                None if plane == "room" else service_tier or (existing.get("service_tier") if existing else None)
            )
            req_cw = parsed_cw if parsed_cw is not None else (existing.get("context_window") if existing else None)
            effective_model, effective_effort, effective_cw = check_model(
                self.model_resolver,
                req_model,
                req_effort,
                req_cw,
                effective_tier,
                resolved_settings=resolved_settings,
                mapping=model_alias,
            )
            asb_cw: int | str = "default" if effective_cw is None else effective_cw

            if plane == "room":
                return self._run_room_turn(
                    room_accounting=room_accounting,
                    idempotency_key=room_key,
                    protocol=protocol,
                    room_uploads=room_uploads,
                    response_id=response_id,
                    project_id=pid,
                    prompt=prompt,
                    dot=dot or (existing.get("dot_id") if existing else None),
                    timeout=clamped_timeout,
                    cancel_event=cancel_event,
                    on_delta=on_delta,
                    on_progress=on_progress,
                )

            def run_fallback(**options):
                if room_fallback:
                    return room_fallback(self._run_room_turn, **options)
                return self._run_room_turn(**options)

            # Preflight check when room failover is configured: avoids a round-trip on depleted Codex credits.
            if fallback_plane == "room":
                preflight = self.quota.preflight(use_cache=True)
                if preflight.get("allowed") is False:
                    check_dot_tier(effective_tier)
                    return run_fallback(
                        room_accounting=room_accounting,
                        idempotency_key=room_key,
                        protocol=protocol,
                        response_id=response_id,
                        project_id=pid,
                        prompt=prompt,
                        dot=dot,
                        timeout=clamped_timeout,
                        cancel_event=cancel_event,
                        on_delta=on_delta,
                        on_progress=on_progress,
                        failover_from="subagent:preflight_quota",
                    )

            existing_tid = (
                str(existing["thread_id"])
                if (
                    not ephemeral
                    and existing
                    and existing.get("thread_id")
                    and existing.get("status") != "archived"
                    and not existing.get("ephemeral")
                )
                else None
            )
            recreated = bool(existing and existing.get("status") == "archived")
            started = time.monotonic()
            if response_id:
                self._record_turn(
                    profile=self.profile_name,
                    plane="subagent",
                    project_id=pid,
                    response_id=response_id,
                    status="started",
                )

            try:
                try:
                    turn = (run_turn or self.asb.run_turn)(
                        prompt,
                        thread_id=existing_tid,
                        model=effective_model,
                        effort=effective_effort,
                        model_context_window=asb_cw,
                        ephemeral=ephemeral,
                        archive_after=bool(ephemeral),
                        service_tier=effective_tier,
                        sandbox_mode=sandbox_mode,
                        approval_policy=approval_policy,
                        allow_danger_sandbox=allow_danger_sandbox,
                        timeout=clamped_timeout,
                        cancel_event=cancel_event,
                        on_delta=on_delta,
                        on_thread_ready=on_thread_ready,
                        on_progress=on_progress,
                        **workspace_kwargs,
                    )
                except ThreadNotFoundError as exc:
                    # Only Resume of the original binding precedes AddUserMessage.
                    from .asb import RPC_METHODS

                    if not existing_tid or not (
                        getattr(exc, "before_dispatch", False) or getattr(exc, "method", None) == RPC_METHODS["RESUME"]
                    ):
                        raise
                    # Stale/archived remote thread: recreate cleanly for this project.
                    recreated = True
                    turn = (run_turn or self.asb.run_turn)(
                        prompt,
                        thread_id=None,
                        model=effective_model,
                        effort=effective_effort,
                        model_context_window=asb_cw,
                        ephemeral=ephemeral,
                        archive_after=bool(ephemeral),
                        service_tier=effective_tier,
                        sandbox_mode=sandbox_mode,
                        approval_policy=approval_policy,
                        allow_danger_sandbox=allow_danger_sandbox,
                        timeout=clamped_timeout,
                        cancel_event=cancel_event,
                        on_delta=on_delta,
                        on_thread_ready=on_thread_ready,
                        on_progress=on_progress,
                        **workspace_kwargs,
                    )
            except UsageLimitExceededError as exc:
                to_room = fallback_plane == "room" and getattr(exc, "submission", None) != "started"
                self.quota.invalidate()
                self._record_turn(
                    profile=self.profile_name,
                    plane="subagent",
                    project_id=pid,
                    thread_id=existing_tid,
                    model=effective_model,
                    effort=effective_effort,
                    service_tier=effective_tier,
                    status="refused" if to_room else "failed",
                    response_id=None if to_room else response_id,
                    error_code=(
                        exc.code if exc.code == "out_of_workspace_credits" else exc.codex_error_info or exc.code
                    ),
                    wall_ms=int((time.monotonic() - started) * 1000),
                )
                if to_room:
                    check_dot_tier(effective_tier)
                    return run_fallback(
                        room_accounting=room_accounting,
                        idempotency_key=room_key,
                        protocol=protocol,
                        response_id=response_id,
                        project_id=pid,
                        prompt=prompt,
                        dot=dot,
                        timeout=clamped_timeout,
                        cancel_event=cancel_event,
                        on_delta=on_delta,
                        on_progress=on_progress,
                        failover_from="subagent:usage_limit_exceeded",
                    )
                raise
            except BridgeError as exc:
                self._record_turn(
                    profile=self.profile_name,
                    plane="subagent",
                    project_id=pid,
                    thread_id=existing_tid,
                    model=effective_model,
                    effort=effective_effort,
                    service_tier=effective_tier,
                    status="failed",
                    response_id=response_id,
                    error_code=exc.code,
                    wall_ms=int((time.monotonic() - started) * 1000),
                )
                raise

            turn_tokens = int(turn.usage.get("total_tokens") or 0)
            last_ctx = int(turn.usage.get("input_tokens") or 0)
            mcw = turn.usage.get("model_context_window")
            prev_turns = 0 if recreated else int((existing or {}).get("turn_count") or 0)
            prev_tokens = 0 if recreated else int((existing or {}).get("total_tokens") or 0)

            # Never persist/overwrite an ephemeral thread_id as a reusable persistent session.
            if ephemeral:
                session_rec = {"project_id": pid, "plane": "subagent", "ephemeral": True, "thread_id": turn.thread_id}
            else:
                session_rec = self.registry.upsert(
                    pid,
                    {
                        "thread_id": turn.thread_id,
                        "plane": "subagent",
                        "profile": self.profile_name,
                        "model": turn.model,
                        "effort": turn.effort,
                        "service_tier": turn.service_tier,
                        "context_window": "default" if req_cw == "default" else effective_cw,
                        "ephemeral": False,
                        "turn_count": prev_turns + 1,
                        "total_tokens": prev_tokens + turn_tokens,
                        "last_context_tokens": last_ctx,
                        "model_context_window": mcw,
                        "status": "active",
                    },
                )
            out = {
                "project_id": pid,
                "plane": "subagent",
                "profile": self.profile_name,
                "recreated": recreated,
                **turn.to_dict(),
                "session": session_rec,
            }
            recorded = self._record_turn(
                response_id=response_id,
                turn_ms=int((time.monotonic() - started) * 1000),
                profile=self.profile_name,
                plane="subagent",
                project_id=pid,
                thread_id=turn.thread_id,
                turn_id=turn.turn_id,
                model=turn.model,
                effort=turn.effort,
                service_tier=turn.service_tier,
                status=turn.status,
                wall_ms=turn.wall_ms,
                server_duration_ms=turn.server_duration_ms,
                usage=turn.usage,
                estimated_tokens=False,
            )

            if not recorded:
                out["warnings"] = ["Analytics write failed. The turn completed."]
            return out

    def fanout(
        self,
        tasks: list[dict[str, Any]],
        *,
        max_workers: int = DEFAULT_FANOUT_WORKERS,
        default_plane: str = "room",
        default_model: str | None = None,
        default_effort: str | None = None,
        default_fallback_plane: str = "none",
        room_fallback=None,
        workspace_base: Path | None = None,
        workspace: str = "off",
        allow_cross_profile: bool = False,
        timeout: float = DEFAULT_PROJECT_TIMEOUT,
        allow_danger_sandbox: bool = False,
        cancel_event: threading.Event | None = None,
        stagger_jitter_ms: int | None = None,
        on_phase: Callable[[str, str], None] | None = None,
    ) -> dict[str, Any]:
        """Run a batch of project turns in parallel with bounded concurrency and stagger jitter."""
        if not isinstance(tasks, list) or not tasks:
            raise ValidationError("tasks must be a non-empty list of {project_id, prompt, ...} objects.")
        if len(tasks) > MAX_FANOUT_TASKS:
            raise ValidationError(f"tasks batch size {len(tasks)} exceeds maximum of {MAX_FANOUT_TASKS}.")
        parsed_workers = parse_optional_int(max_workers, field_name="max_workers")
        if parsed_workers is None or parsed_workers < 1:
            raise ValidationError("max_workers must be a positive integer.")
        base_timeout = clamp_timeout(timeout)
        jitter_ms = _resolve_fanout_jitter_ms(stagger_jitter_ms)
        workspace_base = _validated_workspace_base(
            workspace_base, workspace, default_plane, default_fallback_plane, allow_cross_profile
        )

        validated_tasks: list[tuple[dict[str, Any], float, int | str | None]] = []
        for item in tasks:
            if not isinstance(item, dict) or not item.get("project_id") or not item.get("prompt"):
                raise ValidationError("Each fanout task must include project_id and prompt.")
            check(item, TASK, "task")
            validate_project_id(item["project_id"])
            if "context_window" in item and "model_context_window" in item:
                raise ValidationError("Specify only one context_window.")
            if item.get("ephemeral") and (
                item.get("plane", default_plane) == "room"
                or item.get("fallback_plane", default_fallback_plane) == "room"
            ):
                raise ValidationError("An ephemeral project cannot use a persistent room.")
            item_timeout = clamp_timeout(item.get("timeout"), default=base_timeout)
            item_cw = parse_context_window_arg(
                item.get("context_window") if "context_window" in item else item.get("model_context_window"),
                field_name="context_window",
            )
            if workspace != "off":
                _validated_workspace_base(
                    workspace_base,
                    workspace,
                    item.get("plane", default_plane),
                    item.get("fallback_plane", default_fallback_plane),
                    allow_cross_profile,
                )
                if item.get("ephemeral") is not True:
                    raise ValidationError("Workspace access requires ephemeral=true in each task.")
            refuse_codex_fallback(item.get("fallback_plane", default_fallback_plane), "fallback_plane")
            if item.get("plane", default_plane) == "room":
                check_dot_tier(item.get("service_tier"))
            if item.get("plane", default_plane) == "subagent":
                require_codex_credits(self.allow_codex_credits, "Project plane 'subagent'")
                check_model(
                    self.model_resolver,
                    item.get("model") or default_model,
                    item.get("effort") or default_effort,
                    item_cw,
                    item.get("service_tier"),
                )
            validated_tasks.append((item, item_timeout, item_cw))

        workers = max(1, min(parsed_workers, 8, len(validated_tasks)))
        results: list[dict[str, Any] | None] = [None] * len(validated_tasks)
        started = time.monotonic()

        def phase(pid, status):
            with self._locks_guard:
                if status in ("running", "queued"):
                    self._pending[pid] = status
                else:
                    self._pending.pop(pid, None)
            if on_phase:
                on_phase(pid, status)

        def _exec(idx: int, item: dict[str, Any], item_timeout: float, item_cw: int | str | None) -> None:
            pid = str(item["project_id"])
            try:
                if jitter_ms > 0 and idx > 0:
                    delay_s = random.uniform(0.0, (jitter_ms / 1000.0) * min(idx, 4))
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=delay_s):
                            results[idx] = {"project_id": pid, "status": "cancelled"}
                            return
                    else:
                        time.sleep(delay_s)
                if cancel_event and cancel_event.is_set():
                    raise concurrent.futures.CancelledError
                phase(pid, "running")
                res = self.run(
                    pid,
                    str(item["prompt"]),
                    plane=str(item.get("plane") or default_plane),
                    dot=item.get("dot"),
                    model=item.get("model") or default_model,
                    effort=item.get("effort") or default_effort,
                    service_tier=item.get("service_tier"),
                    context_window=item_cw,
                    ephemeral=(
                        bool(item.get("ephemeral", False)) if workspace == "off" else item.get("ephemeral") is True
                    ),
                    workspace_base=workspace_base,
                    workspace=workspace,
                    fallback_plane=str(item.get("fallback_plane") or default_fallback_plane),
                    **({"room_fallback": room_fallback} if room_fallback else {}),
                    allow_cross_profile=allow_cross_profile,
                    timeout=item_timeout,
                    allow_danger_sandbox=allow_danger_sandbox,
                    cancel_event=cancel_event,
                )
                results[idx] = res
            except TimeoutError:
                results[idx] = {"project_id": pid, "status": "timed_out"}
            except concurrent.futures.CancelledError:
                results[idx] = {"project_id": pid, "status": "cancelled"}
            except Exception as exc:
                results[idx] = {
                    "project_id": pid,
                    "status": "failed",
                    "error": redact_text(str(exc)),
                }

            finally:
                phase(pid, (results[idx] or {}).get("status", "failed"))

        for item, _, _ in validated_tasks:
            phase(item["project_id"], "queued")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dot-fanout") as pool:
            futs = [
                pool.submit(_exec, idx, item, item_timeout, item_cw)
                for idx, (item, item_timeout, item_cw) in enumerate(validated_tasks)
            ]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()

        final_results = [r for r in results if r is not None]
        completed = sum(1 for r in final_results if r.get("status") == "completed")
        cancelled = sum(r.get("status") == "cancelled" for r in final_results)
        timed_out = sum(r.get("status") in ("timeout", "timed_out") for r in final_results)
        failed = len(final_results) - completed - cancelled - timed_out
        return {
            "total": len(final_results),
            "completed": completed,
            "failed": failed,
            "cancelled": cancelled,
            "timed_out": timed_out,
            "outcome": "completed" if completed == len(final_results) else "partial" if completed else "unsuccessful",
            "wall_ms": int((time.monotonic() - started) * 1000),
            "results": final_results,
        }

    def list_projects(self) -> list[dict[str, Any]]:
        return self.registry.list_all()

    def status(self, project_id: str) -> dict[str, Any]:
        pid = validate_project_id(project_id)
        rec = self.registry.get(pid)
        with self._locks_guard:
            pending = self._pending.get(pid)
        if pending:
            return {"session": {"project_id": pid, "status": pending}}
        if rec is None:
            raise ValidationError(f"Unknown project_id: {pid!r}. {self.list_hint}", code="unknown_id")
        analytics = self.ledger.summarize(project=pid)
        return {"session": rec, "analytics": analytics["totals"]}

    def reset(self, project_id: str, *, archive_remote: bool = True) -> dict[str, Any]:
        pid = validate_project_id(project_id)
        with self._get_project_lock(pid):
            rec = self.registry.get(pid)
            if rec is None:
                raise ValidationError(f"Unknown project_id. {self.list_hint}", code="unknown_id")
            archived_tid: str | None = None
            if rec.get("thread_id") and archive_remote and rec.get("status") != "archived":
                tid = str(rec["thread_id"])
                self.asb.archive_thread(tid)
                archived_tid = tid
            updated = self.registry.upsert(
                pid,
                {
                    "thread_id": None,
                    "turn_count": 0,
                    "total_tokens": 0,
                    "last_context_tokens": 0,
                    "model_context_window": None,
                    "context_window": None,
                    "status": "reset",
                },
            )
            return {"project_id": pid, "archived_thread_id": archived_tid, "session": updated}

    def archive(self, project_id: str, *, remove_record: bool = False) -> dict[str, Any]:
        pid = validate_project_id(project_id)
        with self._get_project_lock(pid):
            rec = self.registry.get(pid)
            if rec is None:
                raise ValidationError(f"Unknown project_id: {pid!r}. {self.list_hint}", code="unknown_id")
            tid = rec.get("thread_id")
            archived_remote = rec.get("status") == "archived" and bool(tid)
            if isinstance(tid, str) and tid and not archived_remote:
                self.asb.archive_thread(tid)
                archived_remote = True
            if remove_record:
                self.registry.delete(pid)
                return {"project_id": pid, "archived_remote": archived_remote, "removed": True}
            updated = self.registry.upsert(pid, {"status": "archived"})
            return {"project_id": pid, "archived_remote": archived_remote, "removed": False, "session": updated}

    def gc(self, *, max_age_hours: float = 168.0, archive_remote: bool = True) -> dict[str, Any]:
        """Archive and prune stale project sessions older than max_age_hours."""
        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(hours=max(0.0, float(max_age_hours)))
        removed: list[str] = []
        archived_remote: list[str] = []
        failed: list[str] = []
        for rec in self.registry.list_all():
            pid = str(rec.get("project_id") or "")
            last_used_raw = str(rec.get("last_used") or rec.get("created_at") or "")
            if not pid or not last_used_raw:
                continue
            try:
                ts = dt.datetime.fromisoformat(last_used_raw.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=dt.UTC)
            except ValueError:
                continue
            if ts < cutoff:
                with self._get_project_lock(pid):
                    # Re-read under per-project lock to prevent TOCTOU races with concurrent turns.
                    fresh = self.registry.get(pid)
                    if fresh is None:
                        continue
                    fresh_ts_raw = str(fresh.get("last_used") or fresh.get("created_at") or "")
                    try:
                        fresh_ts = dt.datetime.fromisoformat(fresh_ts_raw.replace("Z", "+00:00"))
                        if fresh_ts.tzinfo is None:
                            fresh_ts = fresh_ts.replace(tzinfo=dt.UTC)
                    except ValueError:
                        continue
                    if fresh_ts >= cutoff:
                        continue
                    tid = fresh.get("thread_id")
                    if archive_remote and isinstance(tid, str) and tid and fresh.get("status") != "archived":
                        try:
                            self.asb.archive_thread(tid)
                            archived_remote.append(tid)
                        except (BridgeError, OSError):
                            failed.append(pid)
                            continue
                    self.registry.delete(pid)
                    removed.append(pid)
        return {
            "failed_projects": failed,
            "removed_projects": removed,
            "archived_threads": archived_remote,
            "count": len(removed),
        }
