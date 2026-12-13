"""MCP JSON-RPC dispatcher and production UTF-8 stdio server (`dot_bridge mcp`).

One shared McpDispatcher powers both stdio (`dot_bridge mcp`) and Streamable-HTTP
(`/mcp` in `dot_bridge serve`). Supports MCP protocol versions 2025-06-18 and
2026-07-28, structuredContent + text, tool annotations, progress notifications,
notifications/cancelled cascade abort, and server-side security boundaries for
file access, destructive tools, and sandbox overrides.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .analytics import AnalyticsLedger, QuotaInspector, discover_unified_models
from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_ASB_EFFORT, DEFAULT_SANDBOX_MODE, AsbClient
from .auth import AuthManager
from .backend import DEFAULT_MAX_DOWNLOAD_BYTES, DotsBackendClient, dot_display_label
from .delegate import DEFAULT_DELEGATE_TIMEOUT, DelegationManager
from .errors import BridgeError, ValidationError, redact_text
from .profiles import ProfileContext
from .sessions import DEFAULT_PROJECT_TIMEOUT, MAX_PROJECT_TIMEOUT, ProjectSessionManager
from .ws import DotsWsClient, wait_for_dot_reply

SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

DESTRUCTIVE_GATED_TOOLS = frozenset(
    {
        "dot_elicitation_respond",
        "dot_computer_action",
        "dot_environment_action",
        "dot_automation_action",
        "dot_project_reset",
        "dot_project_archive",
    }
)

SERVER_INSTRUCTIONS = (
    "dot_bridge connects your Codex session to ChatGPT Dots (Plane 1 persistent rooms, files, "
    "elicitations, computers, automations, runtime) and isolated aeon_child subagents (Plane 2). "
    "Use dot_delegate with mode='subagent' for parallel isolated work, or dot_send + dot_read "
    "to converse with a persistent Dot room."
)

DOT_PROP = {"type": "string", "description": "Dot display name or id. Defaults to the primary Dot."}
PROFILE_PROP = {
    "type": "string",
    "description": "Optional cg_profile name (only allowed when server started with --allow-cross-profile).",
}


def _as_int(
    value: Any, name: str, *, default: int | None = None, minimum: int | None = None, maximum: int | None = None
) -> int:
    if value is None:
        if default is not None:
            return default
        raise ValidationError(f"{name} must be an integer.")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer.")
    if minimum is not None and value < minimum:
        raise ValidationError(f"{name} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise ValidationError(f"{name} must be <= {maximum}.")
    return value


def _as_float(
    value: Any,
    name: str,
    *,
    default: float | None = None,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if value is None:
        if default is not None:
            return default
        raise ValidationError(f"{name} must be a number.")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be a number.")
    fval = float(value)
    if fval != fval:
        raise ValidationError(f"{name} must be a finite number.")
    if minimum is not None and fval < minimum:
        raise ValidationError(f"{name} must be >= {minimum}.")
    if maximum is not None and fval > maximum:
        raise ValidationError(f"{name} must be <= {maximum}.")
    return fval


def _as_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be a JSON object.")
    return dict(value)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    properties: dict[str, Any]
    required: tuple[str, ...]
    annotations: dict[str, bool]
    handler: Callable[[dict[str, Any], CallContext], Any]


@dataclass
class CallContext:
    request_id: str | None
    progress_token: str | int | None
    cancel_event: threading.Event
    emit_progress: Callable[[float, float | None, str], None]
    profile_ctx: ProfileContext


@dataclass
class _ProfileClients:
    backend: DotsBackendClient
    asb: AsbClient
    ws: DotsWsClient
    delegates: DelegationManager
    profile_name: str = "default"
    ledger: AnalyticsLedger | None = None
    quota: QuotaInspector | None = None
    sessions: ProjectSessionManager | None = None

    def __post_init__(self) -> None:
        if self.ledger is None:
            self.ledger = AnalyticsLedger(self.backend.auth.codex_home)
        if self.quota is None:
            self.quota = QuotaInspector(self.backend, self.asb, self.ledger)
        if self.sessions is None:
            self.sessions = ProjectSessionManager(
                self.backend,
                self.asb,
                profile_name=self.profile_name,
                ws_client=self.ws,
                ledger=self.ledger,
                quota=self.quota,
            )


class McpDispatcher:
    """Shared MCP JSON-RPC dispatcher for stdio and Streamable-HTTP transports."""

    def __init__(
        self,
        profile_ctx: ProfileContext,
        *,
        allow_direct_refresh: bool = False,
        base_url: str | None = None,
        asb_url: str | None = None,
        allowed_file_root: Path | None = None,
        enable_destructive_tools: bool = True,
        allow_danger_sandbox: bool = False,
        client_factory: Callable[[ProfileContext], _ProfileClients] | None = None,
    ) -> None:
        self.profile_ctx = profile_ctx
        self.allow_direct_refresh = allow_direct_refresh
        self.base_url = base_url
        self.asb_url = asb_url
        self.allowed_file_root = allowed_file_root.expanduser().resolve() if allowed_file_root is not None else None
        self.enable_destructive_tools = enable_destructive_tools
        self.allow_danger_sandbox = allow_danger_sandbox
        self._client_factory = client_factory
        self._clients_lock = threading.Lock()
        self._clients_by_home: dict[str, _ProfileClients] = {}
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}
        self._tools: dict[str, ToolSpec] = self._build_tools()

    def cancel_all_inflight(self) -> None:
        with self._inflight_lock:
            events = list(self._inflight.values())
        for ev in events:
            ev.set()
        with self._clients_lock:
            bundles = list(self._clients_by_home.values())
        for bundle in bundles:
            bundle.delegates.cancel_all()

    def close(self) -> None:
        self.cancel_all_inflight()
        with self._clients_lock:
            for bundle in self._clients_by_home.values():
                bundle.backend.close()
                bundle.asb.close()
            self._clients_by_home.clear()

    def _find_alternate_profiles(
        self,
        ctx: ProfileContext,
    ) -> list[tuple[str, DotsBackendClient, AsbClient, QuotaInspector]]:
        if not ctx.allow_cross_profile:
            return []
        alts: list[tuple[str, DotsBackendClient, AsbClient, QuotaInspector]] = []
        for prof in ctx.discovered:
            if prof.name == ctx.name or not prof.codex_home.is_dir():
                continue
            try:
                bundle = self._get_clients(ctx, prof.name)
                assert bundle.quota is not None
                alts.append((prof.name, bundle.backend, bundle.asb, bundle.quota))
            except BridgeError:
                continue
        return alts

    def _get_clients(self, ctx: ProfileContext, requested_profile: str | None = None) -> _ProfileClients:
        target = ctx.resolve_target(requested_profile)
        # Key by (codex_home, allow_cross_profile) so mixed pinned/unpinned HTTP callers never share or freeze flags.
        key = f"{target.codex_home}|xprof={int(bool(target.allow_cross_profile))}"
        with self._clients_lock:
            bundle = self._clients_by_home.get(key)
            if bundle is None:
                if self._client_factory is not None:
                    bundle = self._client_factory(target)
                else:
                    auth = AuthManager(target.codex_home, allow_direct_refresh=self.allow_direct_refresh)
                    backend = DotsBackendClient(auth, base_url=self.base_url)
                    asb = AsbClient(auth, asb_url=self.asb_url)
                    ws = DotsWsClient(backend)
                    ledger = AnalyticsLedger(target.codex_home)
                    quota = QuotaInspector(backend, asb, ledger)
                    delegates = DelegationManager(
                        backend,
                        asb,
                        ws_client=ws,
                        ledger=ledger,
                        profile_name=target.name,
                    )
                    sessions = ProjectSessionManager(
                        backend,
                        asb,
                        profile_name=target.name,
                        ws_client=ws,
                        ledger=ledger,
                        quota=quota,
                        alternate_profile_finder=lambda t=target: self._find_alternate_profiles(t),
                    )
                    bundle = _ProfileClients(
                        backend=backend,
                        asb=asb,
                        ws=ws,
                        delegates=delegates,
                        profile_name=target.name,
                        ledger=ledger,
                        quota=quota,
                        sessions=sessions,
                    )
                self._clients_by_home[key] = bundle
            return bundle

    def cancel_request(self, request_id: Any) -> None:
        key = str(request_id)
        with self._inflight_lock:
            ev = self._inflight.get(key)
        if ev is not None:
            ev.set()
        with self._clients_lock:
            bundles = list(self._clients_by_home.values())
        for bundle in bundles:
            bundle.delegates.cancel_by_request(key)

    def handle_message(
        self,
        msg: Any,
        *,
        profile_override: ProfileContext | None = None,
        emit_notification: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        """Process one parsed JSON-RPC message. Returns response dict, or None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") not in (None, "2.0"):
            return _rpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object.")

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        if not isinstance(method, str) or not method:
            if has_id:
                return _rpc_error(req_id, -32600, "Invalid Request: missing string method.")
            return None

        params = msg.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if has_id:
                return _rpc_error(req_id, -32602, "Invalid params: expected JSON object.")
            return None

        if not has_id:
            if method == "notifications/cancelled":
                target_id = params.get("requestId")
                if target_id is not None:
                    self.cancel_request(target_id)
            return None

        try:
            if method == "initialize":
                result = self._handle_initialize(params)
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = self._handle_tools_list()
            elif method == "tools/call":
                result = self._handle_tools_call(
                    req_id,
                    params,
                    profile_override=profile_override,
                    emit_notification=emit_notification,
                )
            else:
                return _rpc_error(req_id, -32601, f"Method not found: {method}")
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except ValidationError as exc:
            return _rpc_error(req_id, -32602, str(exc))
        except Exception as exc:
            return _rpc_error(req_id, -32603, redact_text(f"Internal error: {exc}"))

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            negotiated = requested
        else:
            negotiated = DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": negotiated,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "dot-bridge", "version": __version__},
            "instructions": SERVER_INSTRUCTIONS,
        }

    def _handle_tools_list(self) -> dict[str, Any]:
        tools = []
        for spec in self._tools.values():
            tools.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "inputSchema": {
                        "type": "object",
                        "properties": spec.properties,
                        "required": list(spec.required),
                    },
                    "annotations": dict(spec.annotations),
                }
            )
        return {"tools": tools}

    def _handle_tools_call(
        self,
        req_id: Any,
        params: dict[str, Any],
        *,
        profile_override: ProfileContext | None,
        emit_notification: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or name not in self._tools:
            raise ValidationError(f"Unknown tool: {name!r}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValidationError("tools/call arguments must be a JSON object.")

        if name in DESTRUCTIVE_GATED_TOOLS and not self.enable_destructive_tools:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Tool {name!r} is disabled on this server. Start with --enable-destructive-tools.",
                    }
                ],
                "structuredContent": {
                    "error": f"Tool {name!r} is disabled on this server.",
                    "code": "destructive_tool_disabled",
                },
                "isError": True,
            }

        spec = self._tools[name]
        for req_field in spec.required:
            if req_field not in arguments or arguments[req_field] is None:
                raise ValidationError(f"Missing required argument {req_field!r} for tool {name}.")

        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        progress_token = meta.get("progressToken")
        req_key = str(req_id)
        cancel_ev = threading.Event()
        with self._inflight_lock:
            self._inflight[req_key] = cancel_ev

        progress_counter = 0.0

        def _emit_progress(progress: float, total: float | None, message: str) -> None:
            nonlocal progress_counter
            if emit_notification is None or progress_token is None:
                return
            progress_counter = max(progress_counter + 1.0, progress)
            payload: dict[str, Any] = {
                "progressToken": progress_token,
                "progress": progress_counter,
                "message": redact_text(message),
            }
            if total is not None:
                payload["total"] = total
            emit_notification({"jsonrpc": "2.0", "method": "notifications/progress", "params": payload})

        ctx = CallContext(
            request_id=req_key,
            progress_token=progress_token,
            cancel_event=cancel_ev,
            emit_progress=_emit_progress,
            profile_ctx=profile_override or self.profile_ctx,
        )

        try:
            data = spec.handler(arguments, ctx)
            structured = data if isinstance(data, dict) else {"items": data}
            return {
                "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False, indent=2)}],
                "structuredContent": structured,
                "isError": False,
            }
        except BridgeError as exc:
            err_payload = {"error": str(exc), "code": exc.code}
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "structuredContent": err_payload,
                "isError": True,
            }
        finally:
            with self._inflight_lock:
                self._inflight.pop(req_key, None)

    def _require_file_root(self, tool_name: str) -> Path:
        if self.allowed_file_root is None:
            raise ValidationError(
                f"File tool {tool_name!r} is disabled (no --allowed-file-root configured on this server)."
            )
        return self.allowed_file_root

    def _build_tools(self) -> dict[str, ToolSpec]:
        ro = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
        write_safe = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
        write_idem = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
        destructive = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}

        def _bundle(args: dict[str, Any], ctx: CallContext) -> _ProfileClients:
            req_profile = args.get("profile")
            return self._get_clients(ctx.profile_ctx, str(req_profile) if req_profile else None)

        def h_dot_list(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            dots = b.backend.list_dots(use_cache=not bool(args.get("refresh")))
            return {
                "dots": [
                    {
                        "name": dot_display_label(d),
                        "display_name": d.get("display_name"),
                        "id": d.get("id"),
                        "primary": bool(d.get("is_primary")),
                        "scope": d.get("scope"),
                        "room_id": d.get("messaging_room_id"),
                    }
                    for d in dots
                ]
            }

        def h_dot_send(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.send_message(
                str(args.get("text") or ""),
                dot_name=args.get("dot"),
                reply_to=args.get("reply_to"),
                attachments=args.get("attachments"),
                idempotency_token=args.get("idempotency_token"),
            )

        def h_dot_read(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            after = args.get("after")
            wait_seconds = _as_float(args.get("wait_seconds"), "wait_seconds", default=0.0, minimum=0.0)
            if wait_seconds > 0 and not after:
                raise ValidationError("wait_seconds > 0 requires `after` message id.")
            if after and wait_seconds > 0:
                dot_obj, room_id = b.backend.resolve_dot(args.get("dot"))
                step = [0.0]

                def _prog(msg: str, _meta: dict[str, Any]) -> None:
                    step[0] += 1.0
                    ctx.emit_progress(step[0], None, msg)

                msgs = wait_for_dot_reply(
                    b.backend,
                    dot=dot_obj,
                    room_id=room_id,
                    after=str(after),
                    wait_seconds=wait_seconds,
                    cancel_event=ctx.cancel_event,
                    on_progress=_prog,
                    ws_client=b.ws,
                )
                return {"dot": dot_obj.get("display_name"), "room_id": room_id, "messages": msgs}
            limit = _as_int(args.get("limit"), "limit", default=20, minimum=1, maximum=50)
            return b.backend.read_messages_page(
                args.get("dot"),
                limit=limit,
                after=after,
                before=args.get("before"),
                around=args.get("around"),
                reply_root_message_id=args.get("reply_root_message_id"),
            )

        def h_dot_react(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            if bool(args.get("remove")):
                return b.backend.remove_reaction(
                    str(args["message_id"]),
                    str(args["reaction"]),
                    dot_name=args.get("dot"),
                    attachment_id=args.get("attachment_id"),
                    attachment_part_id=args.get("attachment_part_id"),
                )
            return b.backend.add_reaction(
                str(args["message_id"]),
                str(args["reaction"]),
                dot_name=args.get("dot"),
                attachment_id=args.get("attachment_id"),
                attachment_part_id=args.get("attachment_part_id"),
            )

        def h_dot_mark_read(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.mark_read(dot_name=args.get("dot"), last_read_at=args.get("last_read_at"))

        def h_dot_upload_file(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            root = self._require_file_root("dot_upload_file")
            b = _bundle(args, ctx)
            return b.backend.upload_file(
                str(args["path"]),
                dot_name=args.get("dot"),
                allowed_root=root,
                deny_sensitive=True,
            )

        def h_dot_download_file(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            root = self._require_file_root("dot_download_file")
            b = _bundle(args, ctx)
            max_bytes = _as_int(
                args.get("max_bytes"),
                "max_bytes",
                default=DEFAULT_MAX_DOWNLOAD_BYTES,
                minimum=1,
                maximum=DEFAULT_MAX_DOWNLOAD_BYTES,
            )
            return b.backend.download_file(
                str(args["file_id"]),
                str(args["dest_path"]),
                dot_name=args.get("dot"),
                max_bytes=max_bytes,
                allowed_root=root,
                deny_sensitive=True,
            )

        def h_dot_elicitation_get(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.get_elicitation(str(args["message_id"]), dot_name=args.get("dot"))

        def h_dot_elicitation_respond(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            response_obj = _as_dict(args["response"], "response")
            return b.backend.respond_elicitation(
                str(args["message_id"]),
                response_obj,
                dot_name=args.get("dot"),
            )

        def h_dot_threads(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            if args.get("thread_id"):
                return b.backend.get_dot_by_thread(str(args["thread_id"]))
            if bool(args.get("root_only")):
                return b.backend.get_root_thread(dot_name=args.get("dot"))
            limit = _as_int(args.get("limit"), "limit", default=100, minimum=1, maximum=100)
            return b.backend.list_threads(
                dot_name=args.get("dot"),
                limit=limit,
                cursor=args.get("cursor"),
                include_hidden=bool(args.get("include_hidden")),
            )

        def h_dot_start_thread(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            body = _as_dict(args["body"], "body") if args.get("body") is not None else None
            return b.backend.start_dot_thread(dot_name=args.get("dot"), body=body)

        def h_dot_computers(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.list_computers(
                dot_name=args.get("dot"),
                include_cloud=bool(args.get("include_cloud")),
                include_shareable_computers=bool(args.get("include_shareable_computers", True)),
            )

        def h_dot_computer_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.computer_action(
                str(args["environment_id"]),
                str(args["action"]),
                dot_name=args.get("dot"),
            )

        def h_dot_environment_status(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.environment_status(dot_name=args.get("dot"))

        def h_dot_environment_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.environment_action(str(args["action"]), dot_name=args.get("dot"))

        def h_dot_runtime_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.runtime_action(str(args["action"]), dot_name=args.get("dot"))

        def h_dot_automations(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            limit = _as_int(args.get("limit"), "limit", default=100, minimum=1, maximum=100)
            return b.backend.list_automations(
                dot_name=args.get("dot"),
                limit=limit,
                cursor=args.get("cursor"),
            )

        def h_dot_automation_action(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            payload_obj = _as_dict(args["payload"], "payload")
            return b.backend.automation_action(
                str(args["action"]),
                payload_obj,
                dot_name=args.get("dot"),
            )

        def h_dot_activity(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            if args.get("topic_id"):
                return b.backend.list_activity_items(str(args["topic_id"]), dot_name=args.get("dot"))
            return b.backend.list_activity_topics(dot_name=args.get("dot"))

        def h_dot_plugins(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.backend.list_plugins(dot_name=args.get("dot"))

        def h_dot_usage(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            usage = b.backend.get_usage()
            out: dict[str, Any] = dict(usage) if isinstance(usage, dict) else {"usage": usage}
            if bool(args.get("include_credits")):
                try:
                    out["reset_credits"] = b.backend.get_rate_limit_reset_credits()
                except BridgeError as exc:
                    out["reset_credits_error"] = str(exc)
            if bool(args.get("include_history")):
                try:
                    out["plan_limit_history"] = b.backend.get_plan_limit_history()
                except BridgeError as exc:
                    out["plan_limit_history_error"] = str(exc)
            if bool(args.get("include_breakdown")):
                try:
                    out["daily_token_breakdown"] = b.backend.get_daily_workspace_user_token_usage_breakdown()
                except BridgeError as exc:
                    out["daily_token_breakdown_error"] = str(exc)
            return out

        def h_dot_models(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return discover_unified_models(
                b.backend,
                b.asb,
                include_hidden=bool(args.get("include_hidden", False)),
            )

        def h_dot_delegate(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            timeout = _as_float(args.get("timeout"), "timeout", default=DEFAULT_DELEGATE_TIMEOUT, minimum=1.0)
            cw = (
                _as_int(args.get("context_window"), "context_window", minimum=32_000, maximum=872_000)
                if args.get("context_window") is not None
                else None
            )
            step = [0.0]

            def _prog(msg: str, _meta: dict[str, Any]) -> None:
                step[0] += 1.0
                ctx.emit_progress(step[0], None, msg)

            return b.delegates.delegate(
                str(args["task"]),
                dot=args.get("dot"),
                mode=str(args.get("mode") or "subagent"),
                wait=bool(args.get("wait", True)),
                model=args.get("model"),
                effort=str(args.get("effort") or DEFAULT_ASB_EFFORT),
                model_context_window=cw,
                service_tier=args.get("service_tier"),
                timeout=timeout,
                request_id=ctx.request_id,
                sandbox_mode=DEFAULT_SANDBOX_MODE,
                approval_policy=DEFAULT_APPROVAL_POLICY,
                allow_danger_sandbox=self.allow_danger_sandbox,
                on_progress=_prog,
                cancel_event=ctx.cancel_event,
            )

        def h_dot_delegate_status(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            timeout = _as_float(args.get("timeout"), "timeout", default=DEFAULT_DELEGATE_TIMEOUT, minimum=0.0)
            return b.delegates.status(
                str(args["id"]),
                wait=bool(args.get("wait", False)),
                timeout=timeout,
                cancel_event=ctx.cancel_event,
            )

        def h_dot_delegate_cancel(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            return b.delegates.cancel(str(args["id"]))

        def h_dot_project_run(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            timeout = _as_float(
                args.get("timeout"),
                "timeout",
                default=DEFAULT_PROJECT_TIMEOUT,
                minimum=1.0,
                maximum=MAX_PROJECT_TIMEOUT,
            )
            cw = (
                _as_int(args.get("context_window"), "context_window", minimum=32_000, maximum=872_000)
                if args.get("context_window") is not None
                else None
            )
            step = [0.0]

            def _prog(msg: str, _meta: dict[str, Any]) -> None:
                step[0] += 1.0
                ctx.emit_progress(step[0], None, msg)

            return b.sessions.run(
                str(args["project_id"]),
                str(args["prompt"]),
                plane=str(args.get("plane") or "subagent"),
                dot=args.get("dot"),
                model=args.get("model"),
                effort=args.get("effort"),
                service_tier=args.get("service_tier"),
                context_window=cw,
                ephemeral=bool(args.get("ephemeral", False)),
                fallback_plane=str(args.get("fallback_plane") or "none"),
                allow_cross_profile=bool(args.get("allow_cross_profile", False))
                and ctx.profile_ctx.allow_cross_profile,
                timeout=timeout,
                allow_danger_sandbox=self.allow_danger_sandbox,
                cancel_event=ctx.cancel_event,
                on_progress=_prog,
            )

        def h_dot_project_fanout(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            tasks = args.get("tasks")
            if not isinstance(tasks, list):
                raise ValidationError("tasks must be an array of {project_id, prompt} objects.")
            max_workers = _as_int(args.get("max_workers"), "max_workers", default=6, minimum=1, maximum=8)
            timeout = _as_float(
                args.get("timeout"),
                "timeout",
                default=DEFAULT_PROJECT_TIMEOUT,
                minimum=1.0,
                maximum=MAX_PROJECT_TIMEOUT,
            )
            return b.sessions.fanout(
                tasks,
                max_workers=max_workers,
                default_plane=str(args.get("plane") or "subagent"),
                default_model=args.get("model"),
                default_effort=args.get("effort"),
                default_fallback_plane=str(args.get("fallback_plane") or "none"),
                allow_cross_profile=bool(args.get("allow_cross_profile", False))
                and ctx.profile_ctx.allow_cross_profile,
                timeout=timeout,
                allow_danger_sandbox=self.allow_danger_sandbox,
                cancel_event=ctx.cancel_event,
            )

        def h_dot_project_list(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            items = b.sessions.list_projects()
            return {"projects": items, "count": len(items)}

        def h_dot_project_status(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            return b.sessions.status(str(args["project_id"]))

        def h_dot_project_reset(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            return b.sessions.reset(
                str(args["project_id"]),
                archive_remote=bool(args.get("archive_remote", True)),
            )

        def h_dot_project_archive(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.sessions is not None
            return b.sessions.archive(
                str(args["project_id"]),
                remove_record=bool(args.get("remove", False)),
            )

        def h_dot_analytics(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.ledger is not None
            out = b.ledger.summarize(
                since=args.get("since"),
                project=args.get("project"),
                group_by=args.get("group_by"),
            )
            if bool(args.get("include_history")):
                try:
                    out["plan_limit_history"] = b.backend.get_plan_limit_history()
                except BridgeError as exc:
                    out["plan_limit_history_error"] = str(exc)
            if bool(args.get("include_breakdown")):
                try:
                    out["daily_token_breakdown"] = b.backend.get_daily_workspace_user_token_usage_breakdown()
                except BridgeError as exc:
                    out["daily_token_breakdown_error"] = str(exc)
            return out

        def h_dot_quota(args: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
            b = _bundle(args, ctx)
            assert b.quota is not None
            return b.quota.snapshot(
                include_history=bool(args.get("include_history", False)),
                include_breakdown=bool(args.get("include_breakdown", False)),
                include_flags=bool(args.get("include_flags", False)),
            )

        specs = [
            ToolSpec(
                "dot_list",
                "List ChatGPT Dots on the active account.",
                {"refresh": {"type": "boolean"}, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_list,
            ),
            ToolSpec(
                "dot_send",
                "Send a message or attachments to a Dot room.",
                {
                    "text": {"type": "string"},
                    "dot": DOT_PROP,
                    "reply_to": {"type": "string"},
                    "attachments": {"type": "array", "items": {"type": "object"}},
                    "idempotency_token": {"type": "string"},
                    "profile": PROFILE_PROP,
                },
                (),
                write_safe,
                h_dot_send,
            ),
            ToolSpec(
                "dot_read",
                "Read messages from a Dot room, optionally waiting via WebSocket push.",
                {
                    "dot": DOT_PROP,
                    "limit": {"type": "integer"},
                    "after": {"type": "string"},
                    "before": {"type": "string"},
                    "around": {"type": "string"},
                    "reply_root_message_id": {"type": "string"},
                    "wait_seconds": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_read,
            ),
            ToolSpec(
                "dot_react",
                "Add or remove an emoji reaction on a Dot room message.",
                {
                    "message_id": {"type": "string"},
                    "reaction": {"type": "string"},
                    "remove": {"type": "boolean"},
                    "dot": DOT_PROP,
                    "attachment_id": {"type": "string"},
                    "attachment_part_id": {"type": "string"},
                    "profile": PROFILE_PROP,
                },
                ("message_id", "reaction"),
                write_idem,
                h_dot_react,
            ),
            ToolSpec(
                "dot_mark_read",
                "Mark a Dot room read up to an ISO-8601 UTC timestamp.",
                {"dot": DOT_PROP, "last_read_at": {"type": "string"}, "profile": PROFILE_PROP},
                (),
                write_idem,
                h_dot_mark_read,
            ),
            ToolSpec(
                "dot_upload_file",
                "Upload a local file (within server allowed root) to a Dot room.",
                {"path": {"type": "string"}, "dot": DOT_PROP, "profile": PROFILE_PROP},
                ("path",),
                write_safe,
                h_dot_upload_file,
            ),
            ToolSpec(
                "dot_download_file",
                "Download a file attachment from a Dot room into the server allowed root.",
                {
                    "file_id": {"type": "string"},
                    "dest_path": {"type": "string"},
                    "max_bytes": {"type": "integer"},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("file_id", "dest_path"),
                destructive,
                h_dot_download_file,
            ),
            ToolSpec(
                "dot_elicitation_get",
                "Inspect an interactive card or elicitation on a Dot message.",
                {"message_id": {"type": "string"}, "dot": DOT_PROP, "profile": PROFILE_PROP},
                ("message_id",),
                ro,
                h_dot_elicitation_get,
            ),
            ToolSpec(
                "dot_elicitation_respond",
                "Submit an approval or form response to a Dot elicitation.",
                {
                    "message_id": {"type": "string"},
                    "response": {"type": "object"},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("message_id", "response"),
                destructive,
                h_dot_elicitation_respond,
            ),
            ToolSpec(
                "dot_threads",
                "List Codex threads owned by a Dot, look up a Dot by thread_id, or fetch its root thread.",
                {
                    "dot": DOT_PROP,
                    "thread_id": {"type": "string"},
                    "root_only": {"type": "boolean"},
                    "limit": {"type": "integer"},
                    "cursor": {"type": "string"},
                    "include_hidden": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_threads,
            ),
            ToolSpec(
                "dot_start_thread",
                "Start a new Codex thread attached to a Dot.",
                {"dot": DOT_PROP, "body": {"type": "object"}, "profile": PROFILE_PROP},
                (),
                write_safe,
                h_dot_start_thread,
            ),
            ToolSpec(
                "dot_computers",
                "List local and shareable computers linked to a Dot.",
                {
                    "dot": DOT_PROP,
                    "include_cloud": {"type": "boolean"},
                    "include_shareable_computers": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_computers,
            ),
            ToolSpec(
                "dot_computer_action",
                "Connect, replace, or disconnect a computer environment on a Dot.",
                {
                    "environment_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["connect", "connect-and-replace", "disconnect"]},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("environment_id", "action"),
                destructive,
                h_dot_computer_action,
            ),
            ToolSpec(
                "dot_environment_status",
                "Read the cloud/local runtime environment status for a Dot.",
                {"dot": DOT_PROP, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_environment_status,
            ),
            ToolSpec(
                "dot_environment_action",
                "Wake or recreate a Dot environment.",
                {
                    "action": {"type": "string", "enum": ["wake", "recreate"]},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("action",),
                destructive,
                h_dot_environment_action,
            ),
            ToolSpec(
                "dot_runtime_action",
                "Pause or resume a Dot runtime.",
                {
                    "action": {"type": "string", "enum": ["pause", "resume"]},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("action",),
                write_idem,
                h_dot_runtime_action,
            ),
            ToolSpec(
                "dot_automations",
                "List automations configured on a Dot.",
                {
                    "dot": DOT_PROP,
                    "limit": {"type": "integer"},
                    "cursor": {"type": "string"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_automations,
            ),
            ToolSpec(
                "dot_automation_action",
                "Update status or remove a Dot automation.",
                {
                    "action": {"type": "string", "enum": ["set_status", "remove"]},
                    "payload": {"type": "object"},
                    "dot": DOT_PROP,
                    "profile": PROFILE_PROP,
                },
                ("action", "payload"),
                destructive,
                h_dot_automation_action,
            ),
            ToolSpec(
                "dot_activity",
                "List Dot activity topics or items inside a specific topic.",
                {"dot": DOT_PROP, "topic_id": {"type": "string"}, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_activity,
            ),
            ToolSpec(
                "dot_plugins",
                "List plugins installed on a Dot.",
                {"dot": DOT_PROP, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_plugins,
            ),
            ToolSpec(
                "dot_usage",
                "Read ChatGPT/Codex usage quota from /wham/usage with optional history and breakdowns.",
                {
                    "include_credits": {"type": "boolean"},
                    "include_history": {"type": "boolean"},
                    "include_breakdown": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_usage,
            ),
            ToolSpec(
                "dot_models",
                "List Codex Cloud models merged with /wham/models context windows and supported efforts.",
                {"include_hidden": {"type": "boolean"}, "profile": PROFILE_PROP},
                (),
                ro,
                h_dot_models,
            ),
            ToolSpec(
                "dot_delegate",
                (
                    "Delegate a task to an isolated aeon_child subagent (mode='subagent') "
                    "or a persistent Dot room (mode='room')."
                ),
                {
                    "task": {"type": "string"},
                    "dot": DOT_PROP,
                    "mode": {"type": "string", "enum": ["subagent", "room"]},
                    "wait": {"type": "boolean"},
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "context_window": {"type": "integer"},
                    "service_tier": {"type": "string"},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("task",),
                write_safe,
                h_dot_delegate,
            ),
            ToolSpec(
                "dot_delegate_status",
                "Poll or wait for the status of an active or completed delegation.",
                {
                    "id": {"type": "string"},
                    "wait": {"type": "boolean"},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("id",),
                ro,
                h_dot_delegate_status,
            ),
            ToolSpec(
                "dot_delegate_cancel",
                "Cancel an active delegation and interrupt its backend turn.",
                {"id": {"type": "string"}, "profile": PROFILE_PROP},
                ("id",),
                destructive,
                h_dot_delegate_cancel,
            ),
            ToolSpec(
                "dot_project_run",
                "Run a strictly isolated persistent multi-turn project session.",
                {
                    "project_id": {"type": "string"},
                    "prompt": {"type": "string"},
                    "plane": {"type": "string", "enum": ["subagent", "room"]},
                    "dot": DOT_PROP,
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "service_tier": {"type": "string"},
                    "context_window": {"type": "integer"},
                    "ephemeral": {"type": "boolean"},
                    "fallback_plane": {"type": "string", "enum": ["none", "room"]},
                    "allow_cross_profile": {"type": "boolean"},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("project_id", "prompt"),
                write_safe,
                h_dot_project_run,
            ),
            ToolSpec(
                "dot_project_fanout",
                "Execute isolated turns across multiple projects in parallel.",
                {
                    "tasks": {"type": "array", "items": {"type": "object"}},
                    "max_workers": {"type": "integer"},
                    "plane": {"type": "string", "enum": ["subagent", "room"]},
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "fallback_plane": {"type": "string", "enum": ["none", "room"]},
                    "allow_cross_profile": {"type": "boolean"},
                    "timeout": {"type": "number"},
                    "profile": PROFILE_PROP,
                },
                ("tasks",),
                write_safe,
                h_dot_project_fanout,
            ),
            ToolSpec(
                "dot_project_list",
                "List registered persistent project sessions for the active profile.",
                {"profile": PROFILE_PROP},
                (),
                ro,
                h_dot_project_list,
            ),
            ToolSpec(
                "dot_project_status",
                "Inspect one project session and its aggregated local token analytics.",
                {"project_id": {"type": "string"}, "profile": PROFILE_PROP},
                ("project_id",),
                ro,
                h_dot_project_status,
            ),
            ToolSpec(
                "dot_project_reset",
                "Reset a project session, optionally archiving its remote cloud thread.",
                {"project_id": {"type": "string"}, "archive_remote": {"type": "boolean"}, "profile": PROFILE_PROP},
                ("project_id",),
                destructive,
                h_dot_project_reset,
            ),
            ToolSpec(
                "dot_project_archive",
                "Archive a project session and its remote cloud thread.",
                {"project_id": {"type": "string"}, "remove": {"type": "boolean"}, "profile": PROFILE_PROP},
                ("project_id",),
                destructive,
                h_dot_project_archive,
            ),
            ToolSpec(
                "dot_analytics",
                "Summarize zero-PII local token, cache, context, latency, and quota analytics.",
                {
                    "since": {"type": "string"},
                    "project": {"type": "string"},
                    "group_by": {"type": "string", "enum": ["model", "project", "profile", "plane", "effort", "day"]},
                    "include_history": {"type": "boolean"},
                    "include_breakdown": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_analytics,
            ),
            ToolSpec(
                "dot_quota",
                "Inspect unified Plane 2 rate limits, credits, and observed Plane 1 hidden Dot quota signals.",
                {
                    "include_history": {"type": "boolean"},
                    "include_breakdown": {"type": "boolean"},
                    "include_flags": {"type": "boolean"},
                    "profile": PROFILE_PROP,
                },
                (),
                ro,
                h_dot_quota,
            ),
        ]
        return {spec.name: spec for spec in specs}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": redact_text(message)}}


def run_stdio_server(
    dispatcher: McpDispatcher,
    *,
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    """Run the newline-delimited JSON-RPC stdio loop with concurrent tool execution & cancellation."""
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

    def _run_async(parsed: dict[str, Any]) -> None:
        reply = dispatcher.handle_message(parsed, emit_notification=_send)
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
                _send(_rpc_error(None, -32700, f"Parse error: {exc}"))
                continue

            # Process notifications (including notifications/cancelled) inline so active tools unblock.
            if isinstance(parsed, dict) and "id" not in parsed:
                dispatcher.handle_message(parsed, emit_notification=_send)
                continue

            # Run tools/call in a worker thread so stdin stays responsive to notifications/cancelled.
            if isinstance(parsed, dict) and parsed.get("method") == "tools/call":
                t = threading.Thread(target=_run_async, args=(parsed,), daemon=True)
                workers.append(t)
                t.start()
                workers = [w for w in workers if w.is_alive()]
            else:
                reply = dispatcher.handle_message(parsed, emit_notification=_send)
                if reply is not None:
                    _send(reply)
    finally:
        # Allow normal piped requests to finish before cancelling any still-running work on EOF.
        for worker in workers:
            worker.join(timeout=5.0)
        if any(worker.is_alive() for worker in workers):
            dispatcher.cancel_all_inflight()
            for worker in workers:
                worker.join(timeout=2.0)
        dispatcher.close()
    return 0
