"""Plane 2 Codex Cloud ASB gRPC/NDJSON client (https://codex-cloud-backend.chatgpt.com/grpc).

Speaks the verified `/oaiproto.codex_app_server_backend.*` protobuf-JSON wire protocol:
`Prewarm -> Attach (application/x-ndjson) -> AddUserMessage` with dynamicTools callbacks
(`local__` aliasing around all 29 CLOUD_BUILTIN_TOOL_NAMES), strict allowlisted sandbox/approval
defaults, 401 refresh retry on Attach, premature EOF detection, and active-turn `InterruptTurn`.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from .auth import AuthManager
from .errors import AsbRpcError, AuthError, ValidationError, redact_text

DEFAULT_ASB_URL = "https://codex-cloud-backend.chatgpt.com/grpc"
DEFAULT_ASB_USER_AGENT = "Codex Desktop/26.1201.41126 (Windows; x86_64)"
DEFAULT_ASB_ORIGINATOR = "Codex Desktop"
DEFAULT_ASB_MODEL = "gpt-6.2-sol"
DEFAULT_ASB_EFFORT = "medium"
DEFAULT_SANDBOX_MODE = "SANDBOX_MODE_READ_ONLY"
DEFAULT_APPROVAL_POLICY = "ASK_FOR_APPROVAL_STRING_ON_REQUEST"
DANGER_SANDBOX_MODE = "SANDBOX_MODE_DANGER_FULL_ACCESS"
NEVER_APPROVAL_POLICY = "ASK_FOR_APPROVAL_STRING_NEVER"

SAFE_SANDBOX_MODES: frozenset[str] = frozenset({DEFAULT_SANDBOX_MODE})
SAFE_APPROVAL_POLICIES: frozenset[str] = frozenset({DEFAULT_APPROVAL_POLICY})

ASB_METHOD_PREFIX = "/oaiproto.codex_app_server_backend."

RPC_METHODS: dict[str, str] = {
    "LIST_MODELS": f"{ASB_METHOD_PREFIX}DiscoveryService/ListModels",
    "READ_RATE_LIMITS": f"{ASB_METHOD_PREFIX}DiscoveryService/ReadAccountRateLimits",
    "PREWARM": f"{ASB_METHOD_PREFIX}ThreadService/Prewarm",
    "RESUME": f"{ASB_METHOD_PREFIX}ThreadService/Resume",
    "ATTACH": f"{ASB_METHOD_PREFIX}ThreadService/Attach",
    "ADD_USER_MESSAGE": f"{ASB_METHOD_PREFIX}ThreadService/AddUserMessage",
    "RESPOND_SERVER_REQUEST": f"{ASB_METHOD_PREFIX}ThreadService/RespondServerRequest",
    "INTERRUPT_TURN": f"{ASB_METHOD_PREFIX}ThreadService/InterruptTurn",
    "READ_THREAD": f"{ASB_METHOD_PREFIX}ThreadService/ReadThread",
    "READ_ADMISSION_POLICY": f"{ASB_METHOD_PREFIX}ThreadService/ReadThreadAdmissionPolicy",
    "LIST_THREADS": f"{ASB_METHOD_PREFIX}ThreadService/ListThreads",
    "ARCHIVE_THREAD": f"{ASB_METHOD_PREFIX}ThreadService/ArchiveThread",
}

# All 29 built-in Codex Cloud aeon_child tool names shadowed by Prewarm unless aliased with `local__`.
CLOUD_BUILTIN_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "exec_command",
        "write_stdin",
        "apply_patch",
        "view_image",
        "list_mcp_resources",
        "list_mcp_resource_templates",
        "read_mcp_resource",
        "wait_for_environment",
        "clock__curr_time",
        "image_gen__imagegen",
        "message_user__request_user_input",
        "exec",
        "wait",
        "request_user_input_async",
        "send_message_to_user_async",
        "spawn_agent",
        "send_message",
        "wait_agent",
        "list_agents",
        "interrupt_agent",
        "followup_task",
        "shell",
        "shell_command",
        "local_shell",
        "update_plan",
        "request_user_input",
        "send_input",
        "close_agent",
        "resume_agent",
    }
)

LOCAL_TOOL_PREFIX = "local__"


def normalize_rpc_method(method: str) -> str:
    """Ensure ASB RPC methods carry the required `/oaiproto.codex_app_server_backend.` prefix."""
    if method.startswith("/"):
        return method
    return f"{ASB_METHOD_PREFIX}{method}"


def alias_tool_name(name: str) -> str:
    """Prefix cloud built-in tool names with `local__` so Prewarm does not shadow them."""
    if name in CLOUD_BUILTIN_TOOL_NAMES:
        return f"{LOCAL_TOOL_PREFIX}{name}"
    return name


def unalias_tool_name(name: str) -> str:
    """Strip `local__` prefix when dispatching back to a local dynamic tool handler."""
    if name.startswith(LOCAL_TOOL_PREFIX):
        stripped = name[len(LOCAL_TOOL_PREFIX) :]
        if stripped in CLOUD_BUILTIN_TOOL_NAMES:
            return stripped
    return name


def alias_dynamic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of dynamic tool specifications with built-in names safely aliased."""
    aliased: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        copy = dict(tool)
        raw_name = copy.get("name")
        if isinstance(raw_name, str) and raw_name:
            copy["name"] = alias_tool_name(raw_name)
        aliased.append(copy)
    return aliased


def _validate_policy(sandbox_mode: str, approval_policy: str, *, allow_danger_sandbox: bool) -> None:
    if not allow_danger_sandbox:
        if sandbox_mode not in SAFE_SANDBOX_MODES:
            raise ValidationError(
                f"Refusing non-readonly sandbox mode {sandbox_mode!r} without explicit allow_danger_sandbox=True."
            )
        if approval_policy not in SAFE_APPROVAL_POLICIES:
            raise ValidationError(
                f"Refusing non-default approval policy {approval_policy!r} without explicit allow_danger_sandbox=True."
            )


def _extract_server_request_id(id_obj: Any) -> str:
    if isinstance(id_obj, str):
        return id_obj
    if isinstance(id_obj, dict):
        if isinstance(id_obj.get("string"), str) and id_obj["string"]:
            return id_obj["string"]
        if id_obj.get("integer") is not None:
            return str(id_obj["integer"])
    return ""


def _unwrap_asb_error(
    method: str,
    status_code: int | None,
    raw_body: str | dict[str, Any],
) -> AsbRpcError:
    """Extract readable RPC error message & code, unwrapping nested JSON error strings."""
    parsed: dict[str, Any] | None = raw_body if isinstance(raw_body, dict) else None
    if isinstance(raw_body, str):
        try:
            candidate = json.loads(raw_body)
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None

    rpc_code: str | int | None = None
    message: str = ""
    if parsed is not None:
        err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
        rpc_code = err_obj.get("code") or parsed.get("code")
        msg = err_obj.get("message") or parsed.get("message") or err_obj.get("detail")
        if isinstance(msg, str) and msg.strip():
            stripped = msg.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    inner = json.loads(stripped)
                    if isinstance(inner, dict):
                        inner_err = inner.get("error") if isinstance(inner.get("error"), dict) else inner
                        msg = str(inner_err.get("message") or inner.get("detail") or msg)
                        rpc_code = rpc_code or inner_err.get("code")
                except ValueError:
                    pass
            message = msg
        else:
            message = json.dumps(parsed)[:240]
    else:
        message = str(raw_body)[:240]

    clean_msg = redact_text(message or f"ASB RPC {method} failed (HTTP {status_code})")
    return AsbRpcError(
        f"ASB {method} error: {clean_msg}",
        method=method,
        rpc_code=rpc_code,
        status_code=status_code,
    )


def extract_models_from_response(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract model entries from live `data.values[]` or fallback `models[]`/`data[]` shapes."""
    data_obj = res.get("data")
    if isinstance(data_obj, dict) and isinstance(data_obj.get("values"), list):
        raw = data_obj["values"]
    elif isinstance(data_obj, list):
        raw = data_obj
    elif isinstance(res.get("models"), list):
        raw = res["models"]
    else:
        raw = []
    return [m for m in raw if isinstance(m, dict) and not m.get("hidden")]


@dataclass
class AsbTurnResult:
    thread_id: str
    turn_id: str | None
    text: str
    status: str
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    events_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "text": self.text,
            "status": self.status,
            "usage": self.usage,
            "tool_calls": self.tool_calls,
            "events_count": self.events_count,
        }


class AsbClient:
    """Plane 2 Codex Cloud ASB gRPC-over-HTTP JSON/NDJSON client."""

    def __init__(
        self,
        auth: AuthManager,
        *,
        asb_url: str | None = None,
        user_agent: str = DEFAULT_ASB_USER_AGENT,
        originator: str = DEFAULT_ASB_ORIGINATOR,
        timeout: float = 60.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.auth = auth
        env_url = os.environ.get("DOT_BRIDGE_ASB_URL")
        self.asb_url = (asb_url or env_url or DEFAULT_ASB_URL).rstrip("/")
        self.user_agent = user_agent
        self.originator = originator
        self.timeout = timeout
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout, follow_redirects=False)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> AsbClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _headers(self, *, accept: str = "application/json") -> tuple[dict[str, str], str]:
        creds = self.auth.read(refresh_if_expired=True)
        headers: dict[str, str] = {
            "Authorization": f"Bearer {creds.access_token}",
            "ChatGPT-Account-Id": creds.account_id,
            "X-OpenAI-Product-Sku": "codex",
            "originator": self.originator,
            "User-Agent": self.user_agent,
            "Content-Type": "application/json",
            "Accept": accept,
        }
        if creds.claims.chatgpt_account_is_fedramp:
            headers["X-OpenAI-Fedramp"] = "true"
        return headers, creds.access_token

    def unary(
        self,
        method: str,
        request: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        full_method = normalize_rpc_method(method)
        payload = {"method": full_method, "request": request or {}}
        refreshed = False
        while True:
            headers, used_token = self._headers(accept="application/json")
            try:
                resp = self._client.post(
                    self.asb_url,
                    json=payload,
                    headers=headers,
                    timeout=timeout or self.timeout,
                )
            except httpx.HTTPError as exc:
                raise AsbRpcError(f"ASB {full_method} transport error: {exc}", method=full_method) from exc

            if resp.status_code == 401 and not refreshed:
                refreshed = True
                self.auth.refresh(previous_access_token=used_token)
                continue
            if resp.status_code == 401:
                raise AuthError("ChatGPT login expired or rejected by ASB (HTTP 401).")
            if resp.status_code >= 400:
                raise _unwrap_asb_error(full_method, resp.status_code, resp.text)

            try:
                data = resp.json()
            except ValueError as exc:
                raise AsbRpcError(
                    f"ASB {full_method} returned non-JSON payload (HTTP {resp.status_code}).",
                    method=full_method,
                    status_code=resp.status_code,
                ) from exc

            if isinstance(data, dict):
                if data.get("error"):
                    raise _unwrap_asb_error(full_method, resp.status_code, data)
                # gRPC-JSON error envelope with non-zero code & message (and no data/thread payload).
                code_val = data.get("code")
                if (
                    code_val not in (None, 0, "OK")
                    and "message" in data
                    and "thread" not in data
                    and "data" not in data
                ):
                    raise _unwrap_asb_error(full_method, resp.status_code, data)
                if isinstance(data.get("response"), dict):
                    return data["response"]
                return data
            return {"result": data}

    # --- DiscoveryService ---

    def list_models(self, *, limit: int = 100) -> dict[str, Any]:
        res = self.unary(RPC_METHODS["LIST_MODELS"], {"limit": max(1, min(int(limit), 200))})
        models = extract_models_from_response(res)
        return {"models": models, "data": res.get("data"), "raw": res}

    def read_account_rate_limits(self) -> dict[str, Any]:
        return self.unary(RPC_METHODS["READ_RATE_LIMITS"], {})

    # --- ThreadService ---

    def prewarm(
        self,
        *,
        model: str | None = None,
        dynamic_tools: list[dict[str, Any]] | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        service_tier: str | None = None,
        model_context_window: int | None = None,
        instructions: str | None = None,
        ephemeral: bool = True,
        thread_source: str = "aeon_child",
    ) -> dict[str, Any]:
        _validate_policy(sandbox_mode, approval_policy, allow_danger_sandbox=allow_danger_sandbox)
        req: dict[str, Any] = {
            "ephemeral": bool(ephemeral),
            "threadSource": thread_source,
            "model": model or DEFAULT_ASB_MODEL,
            "deferredEnvironment": True,
            "enableTokenUsageProjection": True,
            "sandbox": sandbox_mode,
            "approvalPolicy": {"string": approval_policy},
            "config": {
                "features": {"flags": {"apps": False}},
            },
        }
        if model_context_window is not None:
            req["config"]["model_context_window"] = int(model_context_window)
        if service_tier:
            req["serviceTier"] = {"string": service_tier}
        if instructions:
            req["baseInstructions"] = instructions
        if dynamic_tools:
            req["dynamicTools"] = {"values": alias_dynamic_tools(dynamic_tools)}
        return self.unary(RPC_METHODS["PREWARM"], req)

    def resume(self, thread_id: str, *, wait: bool = True, shared_access: bool = False) -> dict[str, Any]:
        return self.unary(RPC_METHODS["RESUME"], {"threadId": thread_id, "wait": wait, "sharedAccess": shared_access})

    def add_user_message(
        self,
        thread_id: str,
        text: str,
        *,
        model: str | None = None,
        effort: str = DEFAULT_ASB_EFFORT,
        service_tier: str | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
    ) -> dict[str, Any]:
        _validate_policy(sandbox_mode, approval_policy, allow_danger_sandbox=allow_danger_sandbox)
        req: dict[str, Any] = {
            "threadId": thread_id,
            "clientUserMessageId": str(uuid.uuid4()),
            "model": model or DEFAULT_ASB_MODEL,
            "effort": effort,
            "input": {"values": [{"text": {"text": text}}]},
        }
        if service_tier:
            req["serviceTier"] = {"string": service_tier}
        return self.unary(RPC_METHODS["ADD_USER_MESSAGE"], req)

    def respond_server_request(
        self,
        thread_id: str,
        request_id: str,
        *,
        content_items: list[dict[str, Any]] | None = None,
        success: bool = True,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "threadId": thread_id,
            "requestId": str(request_id),
        }
        if payload is not None:
            req.update(payload)
        else:
            normalized_items: list[dict[str, Any]] = []
            for item in content_items or []:
                if "inputText" in item or "inputImage" in item:
                    normalized_items.append(item)
                elif isinstance(item.get("text"), str):
                    normalized_items.append({"inputText": {"text": item["text"]}})
                else:
                    normalized_items.append({"inputText": {"text": json.dumps(item, ensure_ascii=False)}})
            req["result"] = {
                "dynamicToolCallResponse": {
                    "contentItems": {"values": normalized_items or [{"inputText": {"text": ""}}]},
                    "success": bool(success),
                }
            }
        return self.unary(RPC_METHODS["RESPOND_SERVER_REQUEST"], req)

    def interrupt_turn(self, thread_id: str, turn_id: str | None = None) -> dict[str, Any]:
        req: dict[str, Any] = {"threadId": thread_id}
        if turn_id:
            req["turnId"] = turn_id
        return self.unary(RPC_METHODS["INTERRUPT_TURN"], req)

    def read_thread(self, thread_id: str) -> dict[str, Any]:
        return self.unary(RPC_METHODS["READ_THREAD"], {"threadId": thread_id})

    def list_threads(self, *, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        req: dict[str, Any] = {"limit": max(1, min(limit, 100))}
        if cursor:
            req["cursor"] = cursor
        return self.unary(RPC_METHODS["LIST_THREADS"], req)

    def archive_thread(self, thread_id: str) -> dict[str, Any]:
        return self.unary(RPC_METHODS["ARCHIVE_THREAD"], {"threadId": thread_id})

    def attach(
        self,
        thread_id: str,
        *,
        timeout: float = 300.0,
        cancel_event: threading.Event | None = None,
        on_connected: Callable[[], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream NDJSON events from ThreadService/Attach with 401 refresh retry."""
        full_method = RPC_METHODS["ATTACH"]
        payload = {"method": full_method, "request": {"threadId": thread_id}}
        refreshed = False

        while True:
            headers, used_token = self._headers(accept="application/x-ndjson")
            with self._client.stream("POST", self.asb_url, json=payload, headers=headers, timeout=timeout) as resp:
                if resp.status_code == 401 and not refreshed:
                    refreshed = True
                    self.auth.refresh(previous_access_token=used_token)
                    continue
                if resp.status_code == 401:
                    raise AuthError("ChatGPT login expired or rejected on ThreadService/Attach (HTTP 401).")
                if resp.status_code >= 400:
                    body_text = resp.read().decode("utf-8", errors="replace")
                    raise _unwrap_asb_error(full_method, resp.status_code, body_text)
                if on_connected is not None:
                    on_connected()
                for line in resp.iter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        event = json.loads(stripped)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        if event.get("error"):
                            raise _unwrap_asb_error(full_method, resp.status_code, event)
                        yield event
                return

    def run_turn(
        self,
        prompt: str,
        *,
        thread_id: str | None = None,
        model: str | None = None,
        dynamic_tools: list[dict[str, Any]] | None = None,
        tool_handler: Callable[[str, dict[str, Any]], Any] | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        service_tier: str | None = None,
        instructions: str | None = None,
        timeout: float = 300.0,
        cancel_event: threading.Event | None = None,
        on_thread_ready: Callable[[str], None] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        archive_after: bool = False,
    ) -> AsbTurnResult:
        """Execute a complete isolated aeon_child turn: Prewarm -> Attach -> AddUserMessage."""
        if not prompt.strip():
            raise ValidationError("prompt is required.")
        _validate_policy(sandbox_mode, approval_policy, allow_danger_sandbox=allow_danger_sandbox)

        if thread_id:
            self.resume(thread_id)
            active_thread_id = thread_id
        else:
            pre = self.prewarm(
                model=model,
                dynamic_tools=dynamic_tools,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
                service_tier=service_tier,
                instructions=instructions,
            )
            active_thread_id = str(
                (pre.get("thread", {}).get("id") if isinstance(pre.get("thread"), dict) else "")
                or pre.get("threadId")
                or pre.get("thread_id")
                or ""
            )
            if not active_thread_id:
                raise AsbRpcError("ThreadService/Prewarm did not return thread.id.", method=RPC_METHODS["PREWARM"])

        if on_thread_ready is not None:
            on_thread_ready(active_thread_id)

        event_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        attach_ready = threading.Event()
        stream_cancel = threading.Event()

        def _reader() -> None:
            try:
                for ev in self.attach(
                    active_thread_id,
                    timeout=timeout,
                    cancel_event=stream_cancel,
                    on_connected=attach_ready.set,
                ):
                    event_queue.put(("event", ev))
                event_queue.put(("eof", None))
            except Exception as exc:
                attach_ready.set()
                event_queue.put(("error", exc))

        reader_thread = threading.Thread(target=_reader, name=f"asb-attach-{active_thread_id}", daemon=True)
        reader_thread.start()
        turn_id: str | None = None
        chunks: list[str] = []
        usage: dict[str, Any] = {}
        tool_calls_log: list[dict[str, Any]] = []
        status = "incomplete"
        events_count = 0
        deadline = time.monotonic() + max(1.0, timeout)

        try:
            attach_ready.wait(timeout=min(15.0, max(1.0, timeout)))

            if cancel_event is not None and cancel_event.is_set():
                stream_cancel.set()
                self._safe_interrupt(active_thread_id, None)
                return AsbTurnResult(thread_id=active_thread_id, turn_id=None, text="", status="cancelled")

            added = self.add_user_message(
                active_thread_id,
                prompt,
                model=model,
                service_tier=service_tier,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
            )
            turn_obj = added.get("turn") if isinstance(added.get("turn"), dict) else {}
            turn_id = turn_obj.get("id") or added.get("turnId") or added.get("turn_id")

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    stream_cancel.set()
                    status = "cancelled"
                    self._safe_interrupt(active_thread_id, turn_id)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stream_cancel.set()
                    status = "timeout"
                    self._safe_interrupt(active_thread_id, turn_id)
                    break

                try:
                    kind, payload = event_queue.get(timeout=min(0.15, remaining))
                except queue.Empty:
                    continue

                if kind == "error":
                    raise payload
                if kind == "eof":
                    break

                event = payload
                events_count += 1
                ev_type, ev_body = _extract_event(event)
                if not turn_id:
                    cand_tid = ev_body.get("turnId") or (
                        ev_body.get("turn", {}).get("id") if isinstance(ev_body.get("turn"), dict) else None
                    )
                    if isinstance(cand_tid, str) and cand_tid:
                        turn_id = cand_tid

                if ev_type in (
                    "itemAgentMessageDelta",
                    "agentMessageDelta",
                    "item/agentMessage/delta",
                    "textDelta",
                    "output_text_delta",
                ):
                    delta = str(ev_body.get("delta") or ev_body.get("text") or "")
                    if delta:
                        chunks.append(delta)
                        if on_delta:
                            on_delta(delta)
                elif ev_type in ("itemCompleted", "agentMessage", "item/completed", "assistantMessage"):
                    msg_text = _extract_completed_message_text(ev_body)
                    if msg_text and not chunks:
                        chunks.append(msg_text)
                        if on_delta:
                            on_delta(msg_text)
                elif ev_type in ("threadTokenUsageUpdated", "tokenUsage", "thread/tokenUsage/updated"):
                    usage = _extract_usage(ev_body)
                elif ev_type in ("itemToolCall", "serverRequest", "dynamicToolCall") or "dynamicToolCall" in ev_body:
                    req_id, raw_tool, parsed_args = _extract_tool_call(ev_type, ev_body)
                    unaliased = unalias_tool_name(raw_tool)
                    tool_calls_log.append({"request_id": req_id, "tool": unaliased, "raw_tool": raw_tool})
                    if on_progress:
                        on_progress(f"Executing dynamic tool {unaliased}", {"tool": unaliased})
                    if tool_handler is not None:
                        try:
                            tool_out = tool_handler(unaliased, parsed_args)
                            text_out = (
                                tool_out if isinstance(tool_out, str) else json.dumps(tool_out, ensure_ascii=False)
                            )
                            self.respond_server_request(
                                active_thread_id,
                                req_id,
                                success=True,
                                content_items=[{"inputText": {"text": text_out}}],
                            )
                        except Exception as exc:
                            self.respond_server_request(
                                active_thread_id,
                                req_id,
                                success=False,
                                content_items=[{"inputText": {"text": f"Tool error: {redact_text(str(exc))}"}}],
                            )
                    else:
                        self.respond_server_request(
                            active_thread_id,
                            req_id,
                            success=False,
                            content_items=[
                                {"inputText": {"text": f"No local handler registered for tool {unaliased}"}}
                            ],
                        )
                elif ev_type == "notificationError":
                    if not ev_body.get("willRetry"):
                        err_text = ev_body.get("error") or ev_body.get("message") or "Cloud turn error"
                        raise _unwrap_asb_error(RPC_METHODS["ATTACH"], None, err_text)
                elif ev_type in ("turnCompleted", "turn/completed", "completed"):
                    turn_meta = ev_body.get("turn") if isinstance(ev_body.get("turn"), dict) else ev_body
                    raw_status = str(turn_meta.get("status") or "completed")
                    if raw_status == "TURN_STATUS_FAILED":
                        err_obj = turn_meta.get("error") or "Cloud turn failed"
                        raise _unwrap_asb_error(RPC_METHODS["ATTACH"], None, err_obj)
                    if raw_status == "TURN_STATUS_INTERRUPTED":
                        status = "cancelled"
                    elif raw_status == "TURN_STATUS_COMPLETED":
                        status = "completed"
                    else:
                        status = raw_status
                    if isinstance(ev_body.get("usage"), dict):
                        usage = _extract_usage(ev_body["usage"])
                    break
                elif ev_type in ("turnFailed", "turn/failed", "failed"):
                    status = "failed"
                    err_text = ev_body.get("error") or ev_body.get("message") or "ASB turn failed"
                    raise _unwrap_asb_error(RPC_METHODS["ATTACH"], None, err_text)
                elif ev_type in ("turnInterrupted", "turn/interrupted", "cancelled"):
                    status = "cancelled"
                    break
                elif on_progress and ev_type:
                    on_progress(f"ASB event: {ev_type}", {"event_type": ev_type})
        finally:
            stream_cancel.set()
            reader_thread.join(timeout=2.0)
            if archive_after:
                try:
                    self.archive_thread(active_thread_id)
                except Exception:
                    pass

        if status == "incomplete":
            raise AsbRpcError(
                "ASB ThreadService/Attach stream ended prematurely before turnCompleted.",
                method=RPC_METHODS["ATTACH"],
            )

        return AsbTurnResult(
            thread_id=active_thread_id,
            turn_id=turn_id,
            text="".join(chunks),
            status=status,
            usage=usage,
            tool_calls=tool_calls_log,
            events_count=events_count,
        )

    def _safe_interrupt(self, thread_id: str, turn_id: str | None) -> None:
        try:
            self.interrupt_turn(thread_id, turn_id=turn_id)
        except Exception:
            pass


def _extract_event(event: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    # Verified live protobuf-JSON Attach envelope: {"result": {"notification": {...} | "serverRequest": {...}}}
    result = event.get("result")
    if isinstance(result, dict):
        sr = result.get("serverRequest")
        if isinstance(sr, dict):
            if isinstance(sr.get("itemToolCall"), dict):
                return "itemToolCall", sr["itemToolCall"]
            return "serverRequest", sr
        notif = result.get("notification")
        if isinstance(notif, dict):
            if isinstance(notif.get("error"), dict):
                ep = notif["error"].get("params")
                return "notificationError", ep if isinstance(ep, dict) else notif["error"]
            for key in (
                "itemAgentMessageDelta",
                "itemCompleted",
                "threadTokenUsageUpdated",
                "turnCompleted",
                "turnStarted",
                "itemReasoningSummaryTextDelta",
                "itemReasoningTextDelta",
            ):
                if isinstance(notif.get(key), dict):
                    params = notif[key].get("params")
                    return key, params if isinstance(params, dict) else notif[key]

    # Fallback flat / legacy test shapes.
    if "event" in event and isinstance(event["event"], dict):
        inner = event["event"]
        ev_type = str(inner.get("type") or event.get("type") or "")
        return ev_type, inner
    if "serverRequest" in event and isinstance(event["serverRequest"], dict):
        return "serverRequest", event["serverRequest"]
    ev_type = str(event.get("type") or event.get("method") or "")
    body = event.get("params") if isinstance(event.get("params"), dict) else event
    return ev_type, body


def _extract_tool_call(ev_type: str, ev_body: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    if ev_type == "itemToolCall":
        req_id = _extract_server_request_id(ev_body.get("id"))
        params = ev_body.get("params") if isinstance(ev_body.get("params"), dict) else {}
        raw_tool = str(params.get("tool") or params.get("name") or "")
        raw_args = params.get("arguments") or {}
    else:
        req_obj = ev_body.get("dynamicToolCall") if isinstance(ev_body.get("dynamicToolCall"), dict) else ev_body
        req_id = str(
            ev_body.get("requestId")
            or _extract_server_request_id(ev_body.get("id"))
            or req_obj.get("requestId")
            or req_obj.get("callId")
            or ""
        )
        raw_tool = str(req_obj.get("name") or req_obj.get("tool") or "")
        raw_args = req_obj.get("arguments") or {}

    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            parsed_args = parsed if isinstance(parsed, dict) else {"raw": raw_args}
        except ValueError:
            parsed_args = {"raw": raw_args}
    else:
        parsed_args = raw_args if isinstance(raw_args, dict) else {}
    return req_id, raw_tool, parsed_args


def _extract_usage(body: dict[str, Any]) -> dict[str, Any]:
    tu = body.get("tokenUsage") if isinstance(body.get("tokenUsage"), dict) else body
    last = (
        tu.get("last")
        if isinstance(tu.get("last"), dict)
        else tu.get("usage")
        if isinstance(tu.get("usage"), dict)
        else tu
    )
    if not isinstance(last, dict):
        return {}
    inp = int(last.get("inputTokens") or last.get("input_tokens") or last.get("prompt_tokens") or 0)
    out = int(last.get("outputTokens") or last.get("output_tokens") or last.get("completion_tokens") or 0)
    total = int(last.get("totalTokens") or last.get("total_tokens") or (inp + out))
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
        "cached_input_tokens": int(last.get("cachedInputTokens") or last.get("cached_input_tokens") or 0),
        "reasoning_output_tokens": int(last.get("reasoningOutputTokens") or last.get("reasoning_output_tokens") or 0),
    }


def _extract_completed_message_text(body: dict[str, Any]) -> str:
    if isinstance(body.get("text"), str):
        return body["text"]
    item = body.get("item") if isinstance(body.get("item"), dict) else body
    if isinstance(item.get("agentMessage"), dict) and isinstance(item["agentMessage"].get("text"), str):
        return item["agentMessage"]["text"]
    if isinstance(item.get("text"), str):
        return item["text"]
    content = item.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for entry in content:
            if isinstance(entry, dict) and isinstance(entry.get("text"), str):
                parts.append(entry["text"])
        return "".join(parts)
    return ""
