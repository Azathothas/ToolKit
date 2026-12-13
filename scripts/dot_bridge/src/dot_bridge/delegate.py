# SPDX-License-Identifier: 0BSD
"""Subagent delegation engine supporting Plane 2 (aeon_child) and Plane 1 (Dot rooms).

Guardrails:
- MAX_DEPTH = 1 (enforced server-side)
- Default MAX_ACTIVE_DELEGATIONS = 8 (configurable via DOT_BRIDGE_MAX_CONCURRENT)
- Bounded FIFO admission wait queue (queues bursts fairly instead of instant rejection)
- Canonical Dot/room cycle and self-delegation prevention
- Per-room serialization lock for mode="room" (prevents shared-thread deadlocks)
- Live thread_id registration + InterruptTurn + ArchiveThread cleanup on cancel/error
- Zero-PII turn analytics recording via AnalyticsLedger

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import collections
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .analytics import AnalyticsLedger, ModelCapabilityResolver, estimate_tokens
from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_ASB_EFFORT, DEFAULT_SANDBOX_MODE, AsbClient
from .backend import DotsBackendClient, dot_display_label
from .errors import DelegationError, ValidationError, redact_text
from .ws import DotsWsClient, wait_for_dot_reply

MAX_DEPTH = 1
MAX_ACTIVE_DELEGATIONS = 8
MAX_QUEUED_DELEGATIONS = 32
DEFAULT_QUEUE_TIMEOUT = 30.0
MAX_RECORD_HISTORY = 128
DEFAULT_DELEGATE_TIMEOUT = 240.0


def default_max_active() -> int:
    raw = os.environ.get("DOT_BRIDGE_MAX_CONCURRENT")
    if raw and raw.strip().isdigit():
        return max(1, min(int(raw.strip()), 32))
    return MAX_ACTIVE_DELEGATIONS


@dataclass
class DelegationRecord:
    id: str
    mode: str
    task: str
    dot: str | None
    model: str | None
    effort: str = DEFAULT_ASB_EFFORT
    status: str = "queued"  # queued | running | completed | failed | cancelled | timeout
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    result_text: str | None = None
    thread_id: str | None = None
    room_id: str | None = None
    message_id: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    request_id: str | None = None
    ephemeral: bool = True
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "mode": self.mode,
            "status": self.status,
            "dot": self.dot,
            "model": self.model,
            "effort": self.effort,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }
        if self.result_text is not None:
            out["text"] = self.result_text
        if self.thread_id:
            out["thread_id"] = self.thread_id
        if self.room_id:
            out["room_id"] = self.room_id
        if self.message_id:
            out["message_id"] = self.message_id
        if self.usage:
            out["usage"] = self.usage
        if self.messages:
            out["messages"] = self.messages
        if self.error:
            out["error"] = self.error
        return out


class DelegationManager:
    """Manages isolated Plane 2 aeon_child subagents and serialized Plane 1 room delegations."""

    def __init__(
        self,
        backend: DotsBackendClient,
        asb: AsbClient,
        *,
        ws_client: DotsWsClient | None = None,
        ledger: AnalyticsLedger | None = None,
        model_resolver: ModelCapabilityResolver | None = None,
        profile_name: str = "default",
        max_depth: int = MAX_DEPTH,
        max_active: int | None = None,
        max_queue: int = MAX_QUEUED_DELEGATIONS,
        queue_timeout: float = DEFAULT_QUEUE_TIMEOUT,
        server_depth: int = 0,
        server_source_dot: str | None = None,
    ) -> None:
        self.backend = backend
        self.asb = asb
        self.ws_client = ws_client
        self.ledger = ledger or AnalyticsLedger(backend.auth.codex_home)
        self.model_resolver = model_resolver or ModelCapabilityResolver(backend, asb)
        if getattr(self.asb, "model_resolver", None) is None:
            self.asb.model_resolver = self.model_resolver
        self.profile_name = profile_name
        self.max_depth = max_depth
        self.max_active = default_max_active() if max_active is None else max(1, int(max_active))
        self.max_queue = max(0, int(max_queue))
        self.queue_timeout = max(0.0, float(queue_timeout))
        self.server_depth = max(0, server_depth)
        self.server_source_dot = server_source_dot
        self._lock = threading.Lock()
        self._slot_cond = threading.Condition(self._lock)
        self._active_slots = 0
        self._wait_queue: collections.deque[str] = collections.deque()
        self._records: dict[str, DelegationRecord] = {}
        self._room_locks: dict[str, threading.Lock] = {}

    def _get_room_lock(self, room_id: str) -> threading.Lock:
        with self._lock:
            lock = self._room_locks.get(room_id)
            if lock is None:
                lock = threading.Lock()
                self._room_locks[room_id] = lock
            return lock

    def _prune_finished_locked(self) -> None:
        if len(self._records) <= MAX_RECORD_HISTORY:
            return
        finished = [rec for rec in self._records.values() if rec.status not in ("running", "queued")]
        finished.sort(key=lambda r: r.finished_at or r.created_at)
        excess = len(self._records) - MAX_RECORD_HISTORY
        for rec in finished[:excess]:
            self._records.pop(rec.id, None)

    def _acquire_slot(
        self,
        delegation_id: str,
        *,
        queue_timeout: float,
        cancel_event: threading.Event | None,
        rec_cancel_event: threading.Event | None = None,
    ) -> None:
        """Bounded FIFO admission wait queue: fair ordering under bursts."""
        deadline = time.monotonic() + max(0.0, queue_timeout)
        with self._slot_cond:
            if (cancel_event is not None and cancel_event.is_set()) or (
                rec_cancel_event is not None and rec_cancel_event.is_set()
            ):
                raise DelegationError("Delegation cancelled before execution.")
            if self._active_slots < self.max_active and not self._wait_queue:
                self._active_slots += 1
                return
            if self.max_queue == 0 or queue_timeout <= 0 or len(self._wait_queue) >= self.max_queue:
                raise DelegationError(
                    f"Active delegation limit reached ({self._active_slots}/{self.max_active}, "
                    f"queued={len(self._wait_queue)}/{self.max_queue}). "
                    "Wait for or cancel an existing delegation."
                )
            self._wait_queue.append(delegation_id)
            try:
                while True:
                    if (cancel_event is not None and cancel_event.is_set()) or (
                        rec_cancel_event is not None and rec_cancel_event.is_set()
                    ):
                        raise DelegationError("Delegation cancelled while waiting in queue.")
                    if (
                        self._active_slots < self.max_active
                        and self._wait_queue
                        and self._wait_queue[0] == delegation_id
                    ):
                        self._wait_queue.popleft()
                        self._active_slots += 1
                        return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise DelegationError(
                            f"Timed out waiting in delegation queue ({self._active_slots}/{self.max_active} active)."
                        )
                    self._slot_cond.wait(timeout=min(0.15, remaining))
            except Exception:
                try:
                    self._wait_queue.remove(delegation_id)
                except ValueError:
                    pass
                self._slot_cond.notify_all()
                raise

    def _release_slot(self) -> None:
        with self._slot_cond:
            self._active_slots = max(0, self._active_slots - 1)
            self._slot_cond.notify_all()

    def _check_room_cycle(self, target_dot: str | None, source_dot: str | None) -> tuple[dict[str, Any], str]:
        target_obj, target_room = self.backend.resolve_dot(target_dot)
        if source_dot:
            try:
                src_obj, src_room = self.backend.resolve_dot(source_dot)
                same_dot = str(src_obj.get("id")) == str(target_obj.get("id")) or src_room == target_room
            except Exception:
                same_dot = (
                    dot_display_label(target_obj).casefold() == source_dot.casefold()
                    or str(target_obj.get("id") or "").casefold() == source_dot.casefold()
                )
            if same_dot:
                raise DelegationError(
                    f"Self-delegation cycle rejected: Dot {dot_display_label(target_obj)!r} "
                    "cannot delegate back to its own room."
                )
        return target_obj, target_room

    def delegate(
        self,
        task: str,
        *,
        dot: str | None = None,
        mode: str = "subagent",
        wait: bool = True,
        model: str | None = None,
        effort: str | None = None,
        model_context_window: int | str | None = None,
        service_tier: str | None = None,
        ephemeral: bool = True,
        tools: list[dict[str, Any]] | None = None,
        tool_handler: Callable[[str, dict[str, Any]], Any] | None = None,
        timeout: float = DEFAULT_DELEGATE_TIMEOUT,
        queue_timeout: float | None = None,
        depth: int = 0,
        source_dot: str | None = None,
        request_id: str | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if not task or not task.strip():
            raise ValidationError("task is required for delegation.")
        if mode not in ("subagent", "room"):
            raise ValidationError(f"Unsupported delegation mode {mode!r}; expected 'subagent' or 'room'.")

        effective_depth = max(self.server_depth, int(depth))
        if effective_depth >= self.max_depth:
            raise DelegationError(
                f"Delegation depth limit reached (depth={effective_depth}, max_depth={self.max_depth})."
            )

        effective_source = self.server_source_dot or source_dot
        resolved_room_target: tuple[dict[str, Any], str] | None = None
        if mode == "room":
            resolved_room_target = self._check_room_cycle(dot, effective_source)

        delegation_id = f"dlg_{secrets.token_hex(8)}"
        effective_q_timeout = self.queue_timeout if queue_timeout is None else max(0.0, float(queue_timeout))
        # When wait=False (async fire-and-return), check immediate slot admission unless caller passed queue_timeout.
        if not wait and queue_timeout is None:
            effective_q_timeout = 0.0

        effective_model, effective_effort, effective_cw = (
            self.model_resolver.resolve(model=model, effort=effort, context_window=model_context_window)
            if mode == "subagent"
            else (model, effort or DEFAULT_ASB_EFFORT, None)
        )
        rec = DelegationRecord(
            id=delegation_id,
            mode=mode,
            task=task.strip(),
            dot=dot_display_label(resolved_room_target[0]) if resolved_room_target else dot,
            model=effective_model,
            effort=effective_effort,
            status="queued",
            room_id=resolved_room_target[1] if resolved_room_target else None,
            request_id=request_id,
            ephemeral=ephemeral,
        )
        if cancel_event is not None and cancel_event.is_set():
            rec.cancel_event.set()

        # Register queued record BEFORE slot acquisition so cancel_by_request/cancel_all/list_active see it!
        with self._lock:
            self._prune_finished_locked()
            self._records[delegation_id] = rec

        try:
            self._acquire_slot(
                delegation_id,
                queue_timeout=effective_q_timeout,
                cancel_event=cancel_event,
                rec_cancel_event=rec.cancel_event,
            )
        except Exception as exc:
            with self._lock:
                rec.status = "cancelled" if rec.cancel_event.is_set() else "failed"
                rec.error = redact_text(str(exc))
                rec.finished_at = time.time()
            rec.done_event.set()
            raise

        with self._lock:
            rec.status = "running"

        def _bridge_cancel() -> None:
            if cancel_event is None:
                return
            while not rec.done_event.is_set():
                if cancel_event.wait(timeout=0.1):
                    self.cancel(delegation_id)
                    return

        def _worker() -> None:
            outcome = "failed"
            try:
                if rec.cancel_event.is_set():
                    return
                if mode == "subagent":
                    asb_cw: int | str = "default" if effective_cw is None else effective_cw
                    outcome = self._run_subagent(
                        rec,
                        model_context_window=asb_cw,
                        service_tier=service_tier,
                        tools=tools,
                        tool_handler=tool_handler,
                        timeout=timeout,
                        sandbox_mode=sandbox_mode,
                        approval_policy=approval_policy,
                        allow_danger_sandbox=allow_danger_sandbox,
                        on_progress=on_progress,
                    )
                else:
                    assert resolved_room_target is not None
                    outcome = self._run_room(
                        rec,
                        dot_obj=resolved_room_target[0],
                        room_id=resolved_room_target[1],
                        timeout=timeout,
                        on_progress=on_progress,
                    )
            except Exception as exc:
                with self._lock:
                    if not rec.cancel_event.is_set():
                        rec.error = redact_text(str(exc))
                    tid_for_cleanup = rec.thread_id
                if mode == "subagent" and tid_for_cleanup and rec.ephemeral:
                    try:
                        self.asb.archive_thread(tid_for_cleanup)
                    except Exception:
                        pass
            finally:
                with self._lock:
                    if rec.finished_at is None:
                        rec.status = "cancelled" if rec.cancel_event.is_set() else outcome
                        rec.finished_at = time.time()
                    rec.done_event.set()
                self._release_slot()

        worker = threading.Thread(target=_worker, name=f"dot-bridge-{delegation_id}", daemon=True)
        try:
            worker.start()
        except Exception as exc:
            with self._lock:
                rec.status = "failed"
                rec.error = redact_text(str(exc))
                rec.finished_at = time.time()
            rec.done_event.set()
            self._release_slot()
            raise

        if cancel_event is not None:
            watcher = threading.Thread(target=_bridge_cancel, name=f"dot-bridge-cancel-{delegation_id}", daemon=True)
            watcher.start()

        if wait:
            return self.status(delegation_id, wait=True, timeout=timeout, cancel_event=cancel_event)
        with self._lock:
            return rec.to_dict()

    def _record_turn(self, **fields: Any) -> None:
        try:
            self.ledger.record_turn(**fields)
        except Exception:
            # Analytics must never change a task's outcome.
            pass

    def _run_subagent(
        self,
        rec: DelegationRecord,
        *,
        model_context_window: int | str | None,
        service_tier: str | None,
        tools: list[dict[str, Any]] | None,
        tool_handler: Callable[[str, dict[str, Any]], Any] | None,
        timeout: float,
        sandbox_mode: str,
        approval_policy: str,
        allow_danger_sandbox: bool,
        on_progress: Callable[[str, dict[str, Any]], None] | None,
    ) -> str:
        def _record_thread(tid: str) -> None:
            with self._lock:
                if not rec.done_event.is_set():
                    rec.thread_id = tid

        started = time.monotonic()
        try:
            result = self.asb.run_turn(
                rec.task,
                model=rec.model,
                effort=rec.effort,
                model_context_window=model_context_window,
                ephemeral=rec.ephemeral,
                service_tier=service_tier,
                dynamic_tools=tools,
                tool_handler=tool_handler,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
                timeout=timeout,
                cancel_event=rec.cancel_event,
                on_thread_ready=_record_thread,
                on_progress=on_progress,
                archive_after=rec.ephemeral,
            )
        except Exception as exc:
            self._record_turn(
                profile=self.profile_name,
                plane="subagent",
                thread_id=rec.thread_id,
                model=rec.model,
                effort=rec.effort,
                service_tier=service_tier,
                status="cancelled" if rec.cancel_event.is_set() else "failed",
                error_code=getattr(exc, "code", "error"),
                wall_ms=int((time.monotonic() - started) * 1000),
            )
            raise

        self._record_turn(
            profile=self.profile_name,
            plane="subagent",
            thread_id=result.thread_id,
            turn_id=result.turn_id,
            model=result.model,
            effort=result.effort,
            service_tier=result.service_tier,
            status=result.status,
            wall_ms=result.wall_ms,
            server_duration_ms=result.server_duration_ms,
            usage=result.usage,
            estimated_tokens=False,
        )
        with self._lock:
            if rec.done_event.is_set():
                return rec.status
            rec.thread_id = result.thread_id
            rec.result_text = result.text
            rec.usage = result.usage
        return result.status

    def _run_room(
        self,
        rec: DelegationRecord,
        *,
        dot_obj: dict[str, Any],
        room_id: str,
        timeout: float,
        on_progress: Callable[[str, dict[str, Any]], None] | None,
    ) -> str:
        dot_display = dot_display_label(dot_obj)
        room_lock = self._get_room_lock(room_id)
        deadline = time.monotonic() + max(1.0, timeout)
        started = time.monotonic()

        acquired = False
        while time.monotonic() < deadline:
            if rec.cancel_event.is_set():
                return "cancelled"
            if room_lock.acquire(timeout=0.2):
                acquired = True
                break
        if not acquired:
            with self._lock:
                rec.error = f"Timed out waiting for exclusive room lock on {dot_display!r}."
            return "timeout"

        telemetry_meta: dict[str, Any] = {}
        try:
            if rec.cancel_event.is_set():
                return "cancelled"
            sent = self.backend.send_message(rec.task, dot_name=dot_display)
            sent_id = str(sent.get("message_id") or "")
            with self._lock:
                rec.message_id = sent_id
            remaining = max(0.5, deadline - time.monotonic())
            replies = wait_for_dot_reply(
                self.backend,
                dot=dot_obj,
                room_id=room_id,
                after=sent_id,
                wait_seconds=remaining,
                cancel_event=rec.cancel_event,
                on_progress=on_progress,
                ws_client=self.ws_client,
                telemetry_out=telemetry_meta,
            )
            dot_replies = [
                m
                for m in replies
                if m.get("is_from_dot") or m.get("role") == "assistant" or m.get("from") == dot_display
            ]
            reply_text = "\n\n".join(str(m.get("text") or "") for m in dot_replies if m.get("text"))
            in_est = estimate_tokens(rec.task)
            out_est = estimate_tokens(reply_text)
            usage_est = {"input_tokens": in_est, "output_tokens": out_est, "total_tokens": in_est + out_est}
            wall_ms = int((time.monotonic() - started) * 1000)

            with self._lock:
                if rec.done_event.is_set():
                    return rec.status
                rec.messages = replies
                rec.usage = usage_est
                if rec.cancel_event.is_set():
                    final_status = "cancelled"
                elif dot_replies:
                    rec.result_text = reply_text
                    final_status = "completed"
                else:
                    final_status = "timeout"
                    rec.error = f"No reply received from Dot {dot_display!r} within timeout."

            self._record_turn(
                profile=self.profile_name,
                plane="room",
                turn_id=sent_id or None,
                model=f"dot:{dot_display}",
                status=final_status,
                error_code=None if final_status == "completed" else final_status,
                server_notice=telemetry_meta.get("server_notice"),
                is_throttled=bool(telemetry_meta.get("is_throttled")),
                wall_ms=wall_ms,
                usage=usage_est,
                estimated_tokens=True,
            )
            return final_status
        finally:
            room_lock.release()

    def status(
        self,
        delegation_id: str,
        *,
        wait: bool = False,
        timeout: float = DEFAULT_DELEGATE_TIMEOUT,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(delegation_id)
        if rec is None:
            raise DelegationError(f"Unknown delegation id: {delegation_id!r}.")
        if wait and not rec.done_event.is_set():
            deadline = time.monotonic() + max(0.0, timeout)
            while not rec.done_event.is_set() and time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    self.cancel(delegation_id)
                    break
                rec.done_event.wait(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
        with self._lock:
            return rec.to_dict()

    def cancel(self, delegation_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(delegation_id)
            if rec is None:
                raise DelegationError(f"Unknown delegation id: {delegation_id!r}.")
            rec.cancel_event.set()
            active_thread_id = rec.thread_id
            is_subagent_running = rec.mode == "subagent" and rec.status == "running"
            is_ephemeral = rec.ephemeral

        # Wake any queued waiter immediately so cancellation does not stall on the condition timeout.
        with self._slot_cond:
            self._slot_cond.notify_all()

        if is_subagent_running and active_thread_id:
            try:
                self.asb.interrupt_turn(active_thread_id)
            except Exception:
                pass
            if is_ephemeral:
                try:
                    self.asb.archive_thread(active_thread_id)
                except Exception:
                    pass

        rec.done_event.wait(timeout=1.0)
        with self._lock:
            if rec.status in ("running", "queued"):
                rec.status = "cancelled"
                rec.finished_at = time.time()
                rec.done_event.set()
            return rec.to_dict()

    def cancel_by_request(self, request_id: str) -> list[str]:
        """Cascade-cancel all active delegations linked to a parent MCP/ACP request id."""
        with self._lock:
            targets = [
                rec.id
                for rec in self._records.values()
                if rec.request_id == request_id and rec.status in ("running", "queued")
            ]
        for dlg_id in targets:
            self.cancel(dlg_id)
        return targets

    def cancel_all(self) -> list[str]:
        with self._lock:
            targets = [rec.id for rec in self._records.values() if rec.status in ("running", "queued")]
        for dlg_id in targets:
            self.cancel(dlg_id)
        return targets

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [rec.to_dict() for rec in self._records.values() if rec.status in ("running", "queued")]
