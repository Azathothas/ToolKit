# SPDX-License-Identifier: 0BSD
"""Opt-in Agent Client Protocol (ACP) stdio adapter (`dot_bridge acp`).

Implements ACP JSON-RPC (`initialize`, `session/new`, `session/prompt`, `session/cancel`)
and emits `session/update` streaming chunks (`agent_message_chunk`), backed by Plane 1 (the Dot
room, Dot credits; the default) or, only with `--allow-codex-credits`, Plane 2 (`aeon_child`,
Codex credits). No browser automation.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import secrets
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import __version__
from .analytics import AnalyticsLedger
from .asb import AsbClient
from .backend import DotsBackendClient
from .credits import require_codex_credits
from .delegate import DelegationManager
from .errors import BridgeError, ValidationError, redact_text
from .sessions import ProjectSessionManager, parse_context_window_arg
from .ws import DotsWsClient

ACP_PROTOCOL_VERSION = 1


@dataclass
class AcpSession:
    session_id: str
    mode: str = "room"  # room (Dot credits) | subagent (Codex credits, opt-in only)
    dot: str | None = None
    model: str | None = None
    effort: str | None = None
    context_window: int | str | None = None
    project_id: str | None = None
    thread_id: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    prompt_lock: threading.Lock = field(default_factory=threading.Lock)


class AcpAdapter:
    """ACP JSON-RPC handler backed by Plane 2 ASB or Plane 1 Dots."""

    def __init__(
        self,
        backend: DotsBackendClient,
        asb: AsbClient,
        *,
        ws_client: DotsWsClient | None = None,
        profile_name: str = "default",
        ledger: AnalyticsLedger | None = None,
        sessions: ProjectSessionManager | None = None,
        default_mode: str = "room",
        default_dot: str | None = None,
        default_model: str | None = None,
        default_effort: str | None = None,
        default_context_window: int | str | None = None,
        allow_codex_credits: bool = False,
    ) -> None:
        if default_mode not in ("room", "subagent"):
            raise ValidationError(f"Unsupported ACP mode {default_mode!r}; expected 'room' or 'subagent'.")
        if default_mode == "subagent":
            require_codex_credits(allow_codex_credits, "ACP mode 'subagent'")
        # mode=subagent spends Codex credits: refused unless the operator opted in (credits.py).
        self.allow_codex_credits = bool(allow_codex_credits)
        self.backend = backend
        self.asb = asb
        self.profile_name = profile_name
        self.ledger = ledger or AnalyticsLedger(backend.auth.codex_home)
        self.delegates = DelegationManager(
            backend,
            asb,
            ws_client=ws_client,
            ledger=self.ledger,
            profile_name=profile_name,
            allow_codex_credits=self.allow_codex_credits,
        )
        self.project_sessions = sessions or ProjectSessionManager(
            backend,
            asb,
            profile_name=profile_name,
            ws_client=ws_client,
            ledger=self.ledger,
        )
        self.project_sessions.allow_codex_credits = self.allow_codex_credits
        self.default_mode = default_mode
        self.default_dot = default_dot
        self.default_model = default_model
        self.default_effort = default_effort
        self.default_context_window = default_context_window
        self._lock = threading.Condition()
        self._sessions: dict[str, AcpSession] = {}
        self._active: dict[str, str | None] = {}
        self._interrupts: dict[str, str | None] = {}

    def cancel_all_sessions(self) -> None:
        with self._lock:
            sids = list(self._sessions.keys())
        for sid in sids:
            self._cancel_session(sid)
        self.delegates.cancel_all()

    def close(self) -> None:
        self.cancel_all_sessions()
        self.backend.close()
        self.asb.close()

    def handle_message(
        self,
        msg: Any,
        *,
        emit_notification: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return _acp_error(None, -32600, "Invalid Request: expected JSON object.")
        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if not isinstance(method, str) or not method:
            return _acp_error(req_id, -32600, "Invalid Request: missing method.") if has_id else None

        if method == "session/cancel":
            session_id = str(params.get("sessionId") or "")
            self._cancel_session(session_id)
            return {"jsonrpc": "2.0", "id": req_id, "result": {"cancelled": True}} if has_id else None

        if not has_id:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "agentCapabilities": {"loadSession": False, "promptCapabilities": {"embeddedContext": True}},
                    "agentInfo": {"name": "dot-bridge", "version": __version__},
                },
            }

        if method == "session/new":
            sid = f"sess_{secrets.token_hex(8)}"
            mode = str(params.get("mode") or self.default_mode)
            if mode not in ("subagent", "room"):
                return _acp_error(req_id, -32602, f"Unsupported mode {mode!r}; expected 'room' or 'subagent'.")
            if mode == "subagent" and not self.allow_codex_credits:
                try:
                    require_codex_credits(False, "ACP mode 'subagent'")
                except BridgeError as exc:
                    return _acp_error(req_id, -32602, str(exc))
            raw_eff = params.get("effort")
            eff_val = (str(raw_eff).strip() or None) if raw_eff is not None else self.default_effort
            raw_cw = (
                params.get("contextWindow")
                if "contextWindow" in params
                else params.get("context_window", self.default_context_window)
            )
            try:
                cw_val = parse_context_window_arg(raw_cw, field_name="contextWindow")
            except ValidationError as exc:
                return _acp_error(req_id, -32602, str(exc))
            sess = AcpSession(
                session_id=sid,
                mode=mode,
                dot=params.get("dot") or self.default_dot,
                model=params.get("model") or self.default_model,
                effort=eff_val,
                context_window=cw_val,
                project_id=params.get("projectId") or params.get("project_id"),
            )
            with self._lock:
                self._sessions[sid] = sess
            return {"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}}

        if method == "session/prompt":
            session_id = str(params.get("sessionId") or "")
            with self._lock:
                sess = self._sessions.get(session_id)
            if sess is None:
                return _acp_error(req_id, -32602, f"Unknown sessionId: {session_id!r}")
            prompt_text = _extract_acp_prompt(params.get("prompt"))
            if not prompt_text:
                return _acp_error(req_id, -32602, "prompt must contain at least one text block.")

            # Serialize turns per session so concurrent prompts never race cancel_event or thread_id.
            with sess.prompt_lock:
                with self._lock:
                    self._lock.wait_for(lambda: session_id not in self._interrupts)
                    sess.cancel_event = threading.Event()
                    turn_event = sess.cancel_event
                    self._active[session_id] = None

                def _emit_chunk(text: str) -> None:
                    if emit_notification and text:
                        emit_notification(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": sess.session_id,
                                    "update": {
                                        "sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": text},
                                    },
                                },
                            }
                        )

                def _record_thread(tid: str) -> None:
                    with self._lock:

                        def _current() -> bool:
                            return (
                                sess.cancel_event is turn_event
                                and session_id in self._active
                                and not turn_event.is_set()
                            )

                        # A cancelled or superseded callback cannot claim another turn's thread.
                        self._lock.wait_for(lambda: not _current() or tid not in self._interrupts.values())
                        if not _current():
                            return
                        for sid, owned in self._active.items():
                            if owned == tid:
                                self._active[sid] = None
                        self._active[session_id] = tid
                        sess.thread_id = tid

                try:
                    if sess.project_id:
                        proj_res = self.project_sessions.run(
                            sess.project_id,
                            prompt_text,
                            plane=sess.mode,
                            dot=sess.dot,
                            model=sess.model,
                            effort=sess.effort,
                            context_window=sess.context_window,
                            cancel_event=sess.cancel_event,
                            on_delta=_emit_chunk,
                            on_thread_ready=_record_thread,
                        )
                        if proj_res.get("thread_id"):
                            with self._lock:
                                sess.thread_id = str(proj_res["thread_id"])
                        st = proj_res.get("status")
                        if st not in ("completed", "cancelled", "timeout"):
                            return _acp_error(req_id, -32000, str(proj_res.get("error") or "Project turn failed"))
                        stop_reason = "end_turn" if st == "completed" else st
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "stopReason": stop_reason,
                                "threadId": sess.thread_id,
                                "projectId": sess.project_id,
                            },
                        }

                    if sess.mode == "room":
                        res = self.delegates.delegate(
                            prompt_text,
                            dot=sess.dot,
                            mode="room",
                            wait=True,
                            request_id=sess.session_id,
                            cancel_event=sess.cancel_event,
                        )
                        if res.get("status") == "cancelled":
                            return {"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}}
                        if res.get("status") == "timeout":
                            return {"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "timeout"}}
                        if res.get("status") != "completed":
                            return _acp_error(req_id, -32000, str(res.get("error") or "Dot room turn failed"))
                        _emit_chunk(str(res.get("text") or ""))
                        return {"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}}

                    require_codex_credits(self.allow_codex_credits, "ACP mode 'subagent'")
                    turn = self.asb.run_turn(
                        prompt_text,
                        thread_id=sess.thread_id,
                        model=sess.model,
                        effort=sess.effort,
                        model_context_window=sess.context_window,
                        ephemeral=False,
                        cancel_event=sess.cancel_event,
                        on_thread_ready=_record_thread,
                        on_delta=_emit_chunk,
                    )
                    self.ledger.record_turn(
                        profile=self.profile_name,
                        plane="subagent",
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
                    with self._lock:
                        sess.thread_id = turn.thread_id
                    if turn.status == "cancelled":
                        stop_reason = "cancelled"
                    elif turn.status == "timeout":
                        stop_reason = "timeout"
                    elif turn.status == "completed":
                        stop_reason = "end_turn"
                    else:
                        return _acp_error(req_id, -32000, str(getattr(turn, "error", None) or "Subagent turn failed"))
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"stopReason": stop_reason, "threadId": turn.thread_id},
                    }
                except BridgeError as exc:
                    return _acp_error(req_id, -32000, str(exc))
                finally:
                    with self._lock:
                        self._active.pop(session_id, None)

        return _acp_error(req_id, -32601, f"Method not found: {method}")

    def _cancel_session(self, session_id: str) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or session_id not in self._active or sess.cancel_event.is_set():
                return
            sess.cancel_event.set()
            tid = self._active[session_id]
            self._interrupts[session_id] = tid
        try:
            if sess.mode == "room" and not sess.project_id:
                self.delegates.cancel_by_request(session_id)
            if tid:
                try:
                    self.asb.interrupt_turn(tid)
                except Exception:
                    pass
        finally:
            with self._lock:
                self._interrupts.pop(session_id, None)
                self._lock.notify_all()


def _extract_acp_prompt(prompt: Any) -> str:
    if isinstance(prompt, str):
        return prompt.strip()
    if isinstance(prompt, list):
        parts: list[str] = []
        for block in prompt:
            if isinstance(block, str) and block.strip():
                parts.append(block.strip())
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n\n".join(parts)
    return ""


def _acp_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": redact_text(message)}}


def run_acp_stdio(adapter: AcpAdapter, *, stdin: Any = None, stdout: Any = None) -> int:
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    reconf_in = getattr(in_stream, "reconfigure", None)
    if callable(reconf_in):
        try:
            reconf_in(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    reconf_out = getattr(out_stream, "reconfigure", None)
    if callable(reconf_out):
        try:
            reconf_out(encoding="utf-8", errors="replace", newline="\n")
        except (OSError, ValueError):
            pass

    write_lock = threading.Lock()
    workers: list[threading.Thread] = []

    def _send(obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with write_lock:
            out_stream.write(line)
            out_stream.flush()

    def _run_prompt(parsed: dict[str, Any]) -> None:
        reply = adapter.handle_message(parsed, emit_notification=_send)
        if reply is not None:
            _send(reply)

    try:
        for raw_line in in_stream:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except ValueError as exc:
                _send(_acp_error(None, -32700, f"Parse error: {exc}"))
                continue

            if isinstance(parsed, dict) and parsed.get("method") == "session/prompt":
                t = threading.Thread(target=_run_prompt, args=(parsed,), daemon=True)
                workers.append(t)
                t.start()
                workers = [w for w in workers if w.is_alive()]
            else:
                reply = adapter.handle_message(parsed, emit_notification=_send)
                if reply is not None:
                    _send(reply)
    finally:
        # Allow normal piped prompts to finish before cancelling any still-running turns on EOF.
        for worker in workers:
            worker.join(timeout=5.0)
        if any(worker.is_alive() for worker in workers):
            adapter.cancel_all_sessions()
            for worker in workers:
                worker.join(timeout=2.0)
        adapter.close()
    return 0
