# SPDX-License-Identifier: 0BSD
"""Plane 2 Codex Cloud ASB gRPC/NDJSON client (https://codex-cloud-backend.chatgpt.com/grpc).

Speaks the verified `/oaiproto.codex_app_server_backend.*` protobuf-JSON wire protocol:
`Prewarm -> Attach (application/x-ndjson) -> AddUserMessage` with:
- Strict `(threadId, turnId)` filtering on Attach notifications (prevents cross-thread
  broadcast bleed and prior-turn replay truncation)
- `ephemeral` + `Resume` lifecycle (`ephemeral=False` for persistent multi-turn threads;
  `ephemeral=True` skips `Resume`; typed `ThreadNotFoundError` & `UsageLimitExceededError`)
- Full telemetry capture (`inputTokens`, `cachedInputTokens`, `cacheWriteInputTokens`,
  `outputTokens`, `reasoningOutputTokens`, `totalTokens`, `modelContextWindow`, `durationMs`)
- Bounded Attach reconnect / `ListTurns` recovery on premature mid-turn EOF
- `local__` aliasing around all 29 CLOUD_BUILTIN_TOOL_NAMES and safe sandbox allowlists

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
from .errors import (
    AsbRpcError,
    AuthError,
    ThreadNotFoundError,
    UsageLimitExceededError,
    ValidationError,
    redact_text,
)
from .result_recovery import _extract_text_from_turn_items, _message_text
from .runtime_env import codex_desktop_user_agent, make_httpx_client

DEFAULT_ASB_URL = "https://codex-cloud-backend.chatgpt.com/grpc"
DEFAULT_ASB_USER_AGENT = "Codex Desktop/26.1209.2770.0 (Windows; x86_64)"
DEFAULT_ASB_ORIGINATOR = "Codex Desktop"
DEFAULT_ASB_MODEL = "gpt-6.2-sol"
DEFAULT_ASB_EFFORT = "medium"
MAX_MODEL_CONTEXT_WINDOW = 872_000
MAX_RETRY_AFTER_SECONDS = 86400.0
RETRYABLE_ASB_STATUS: frozenset[int] = frozenset({408, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530})
DEFAULT_SANDBOX_MODE = "SANDBOX_MODE_READ_ONLY"
DEFAULT_APPROVAL_POLICY = "ASK_FOR_APPROVAL_STRING_ON_REQUEST"
DANGER_SANDBOX_MODE = "SANDBOX_MODE_DANGER_FULL_ACCESS"
NEVER_APPROVAL_POLICY = "ASK_FOR_APPROVAL_STRING_NEVER"

SAFE_SANDBOX_MODES: frozenset[str] = frozenset({DEFAULT_SANDBOX_MODE})
SAFE_APPROVAL_POLICIES: frozenset[str] = frozenset({DEFAULT_APPROVAL_POLICY})
VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh", "max", "ultra", "persistent"})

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
    "LIST_TURNS": f"{ASB_METHOD_PREFIX}ThreadService/ListTurns",
    "LIST_ITEMS": f"{ASB_METHOD_PREFIX}ThreadService/ListItems",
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


def _validate_effort(effort: str | None) -> str:
    if not effort:
        return DEFAULT_ASB_EFFORT
    norm = effort.strip().lower()
    if norm not in VALID_EFFORTS:
        raise ValidationError(f"Unsupported reasoning effort {effort!r}; expected one of {sorted(VALID_EFFORTS)}.")
    return norm


def _validate_context_window(window: int | None) -> int | None:
    if window is None:
        return None
    val = int(window)
    if val < 32_000 or val > MAX_MODEL_CONTEXT_WINDOW:
        raise ValidationError(f"model_context_window must be between 32000 and {MAX_MODEL_CONTEXT_WINDOW}.")
    return val


def _extract_server_request_id(id_obj: Any) -> str:
    if isinstance(id_obj, str):
        return id_obj
    if isinstance(id_obj, dict):
        if isinstance(id_obj.get("string"), str) and id_obj["string"]:
            return id_obj["string"]
        if id_obj.get("integer") is not None:
            return str(id_obj["integer"])
    return ""


def _extract_codex_error_info(err_obj: Any) -> str | None:
    if not isinstance(err_obj, dict):
        return None
    info = err_obj.get("codexErrorInfo") or err_obj.get("codex_error_info") or err_obj.get("errorInfo")
    if isinstance(info, str) and info.strip():
        return info.strip()
    if isinstance(info, dict):
        if isinstance(info.get("string"), str) and info["string"].strip():
            return info["string"].strip()
        for k in info:
            return str(k)
    return None


def _is_thread_not_found(status_code: int | None, rpc_code: Any, message: str) -> bool:
    if status_code == 404 or rpc_code in (5, "NOT_FOUND"):
        return True
    low = message.lower()
    return any(
        needle in low for needle in ("thread not found", "unknown thread", "is archived", "thread access denied")
    )


def _is_usage_limit_error(status_code: int | None, codex_error_info: str | None, message: str) -> bool:
    if status_code == 429:
        return True
    if codex_error_info and "USAGE_LIMIT" in codex_error_info.upper():
        return True
    low = message.lower()
    return any(
        needle in low
        for needle in (
            "usage_limit_exceeded",
            "out of credits",
            "credits_depleted",
            "rate_limit_exceeded",
            "usage limit",
        )
    )


def _parse_asb_retry_after(header_val: str | None) -> float | None:
    if not header_val:
        return None
    raw = header_val.strip()
    try:
        secs = float(raw)
        if secs != secs:
            return None
        return min(max(0.0, secs), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        return None


def _unwrap_asb_error(
    method: str,
    status_code: int | None,
    raw_body: str | dict[str, Any],
    *,
    retry_after: float | None = None,
) -> AsbRpcError:
    """Extract readable RPC error message & code, returning typed subclasses when applicable."""
    parsed: dict[str, Any] | None = raw_body if isinstance(raw_body, dict) else None
    if isinstance(raw_body, str):
        try:
            candidate = json.loads(raw_body)
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None

    rpc_code: str | int | None = None
    codex_error_info: str | None = None
    message: str = ""
    if parsed is not None:
        err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
        codex_error_info = _extract_codex_error_info(err_obj) or _extract_codex_error_info(parsed)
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
                        codex_error_info = codex_error_info or _extract_codex_error_info(inner_err)
                except ValueError:
                    pass
            message = msg
        else:
            message = json.dumps(parsed)[:240]
    else:
        message = str(raw_body)[:240]

    clean_msg = redact_text(message or f"ASB RPC {method} failed (HTTP {status_code})")
    full_msg = f"ASB {method} error: {clean_msg}"

    if _is_usage_limit_error(status_code, codex_error_info, clean_msg):
        return UsageLimitExceededError(
            full_msg,
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
        )
    if _is_thread_not_found(status_code, rpc_code, clean_msg):
        return ThreadNotFoundError(
            full_msg,
            method=method,
            rpc_code=rpc_code,
            status_code=status_code,
            codex_error_info=codex_error_info,
            retry_after=retry_after,
        )
    return AsbRpcError(
        full_msg,
        method=method,
        rpc_code=rpc_code,
        status_code=status_code,
        codex_error_info=codex_error_info,
        retry_after=retry_after,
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
    model: str = DEFAULT_ASB_MODEL
    effort: str = DEFAULT_ASB_EFFORT
    service_tier: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    events_count: int = 0
    dropped_cross_thread_events: int = 0
    wall_ms: int = 0
    server_duration_ms: int | None = None
    reattached: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "text": self.text,
            "status": self.status,
            "model": self.model,
            "effort": self.effort,
            "usage": self.usage,
            "tool_calls": self.tool_calls,
            "events_count": self.events_count,
            "wall_ms": self.wall_ms,
        }
        if self.service_tier:
            out["service_tier"] = self.service_tier
        if self.server_duration_ms is not None:
            out["server_duration_ms"] = self.server_duration_ms
        if self.dropped_cross_thread_events:
            out["dropped_cross_thread_events"] = self.dropped_cross_thread_events
        if self.reattached:
            out["reattached"] = True
        return out


class AsbClient:
    """Plane 2 Codex Cloud ASB gRPC-over-HTTP JSON/NDJSON client."""

    def __init__(
        self,
        auth: AuthManager,
        *,
        asb_url: str | None = None,
        user_agent: str | None = None,
        originator: str = DEFAULT_ASB_ORIGINATOR,
        timeout: float = 60.0,
        http_client: httpx.Client | None = None,
        model_resolver: Any = None,
    ) -> None:
        self.auth = auth
        env_url = os.environ.get("DOT_BRIDGE_ASB_URL")
        self.asb_url = (asb_url or env_url or DEFAULT_ASB_URL).rstrip("/")
        self.user_agent = user_agent or codex_desktop_user_agent()
        self.originator = originator
        self.timeout = timeout
        self.model_resolver = model_resolver
        self._owns_client = http_client is None
        self._client = http_client or make_httpx_client(timeout=timeout, follow_redirects=False)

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
        attempt = 0
        max_retries = 2
        while True:
            headers, used_token = self._headers(accept="application/json")
            try:
                resp = self._client.post(
                    self.asb_url,
                    json=payload,
                    headers=headers,
                    timeout=timeout or self.timeout,
                )
            except httpx.TimeoutException as exc:
                raise AsbRpcError(
                    f"ASB {full_method} timed out: {exc}",
                    method=full_method,
                    status_code=504,
                ) from exc
            except httpx.HTTPError as exc:
                raise AsbRpcError(f"ASB {full_method} transport error: {exc}", method=full_method) from exc

            if resp.status_code == 401 and not refreshed:
                refreshed = True
                self.auth.refresh(previous_access_token=used_token)
                continue
            if resp.status_code == 401:
                raise AuthError("ChatGPT login expired or rejected by ASB (HTTP 401).")
            retry_after = _parse_asb_retry_after(resp.headers.get("Retry-After"))
            if (
                resp.status_code in RETRYABLE_ASB_STATUS
                and attempt < max_retries
                and (retry_after is None or retry_after <= 10.0)
            ):
                time.sleep(min(retry_after if retry_after is not None else (0.5 * (attempt + 1)), 5.0))
                attempt += 1
                continue
            if resp.status_code >= 400:
                raise _unwrap_asb_error(full_method, resp.status_code, resp.text, retry_after=retry_after)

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
        ctx_win = _validate_context_window(model_context_window)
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
        if ctx_win is not None:
            req["config"]["model_context_window"] = ctx_win
        if service_tier:
            req["serviceTier"] = {"string": service_tier}
        if instructions:
            req["baseInstructions"] = instructions
        if dynamic_tools:
            req["dynamicTools"] = {"values": alias_dynamic_tools(dynamic_tools)}
        return self.unary(RPC_METHODS["PREWARM"], req)

    def resume(self, thread_id: str, *, wait: bool = True, shared_access: bool = False) -> dict[str, Any]:
        return self.unary(
            RPC_METHODS["RESUME"],
            {"threadId": thread_id, "wait": wait, "sharedAccess": shared_access},
        )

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
        norm_effort = _validate_effort(effort)
        req: dict[str, Any] = {
            "threadId": thread_id,
            "clientUserMessageId": str(uuid.uuid4()),
            "model": model or DEFAULT_ASB_MODEL,
            "effort": norm_effort,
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

    def list_turns(self, thread_id: str, *, limit: int = 50) -> dict[str, Any]:
        return self.unary(RPC_METHODS["LIST_TURNS"], {"threadId": thread_id, "limit": max(1, min(limit, 100))})

    def list_items(self, thread_id: str, *, turn_id: str | None = None, limit: int = 100) -> dict[str, Any]:
        req: dict[str, Any] = {"threadId": thread_id, "limit": max(1, min(limit, 200))}
        if turn_id:
            req["turnId"] = turn_id
        return self.unary(RPC_METHODS["LIST_ITEMS"], req)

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
                    retry_after = _parse_asb_retry_after(resp.headers.get("Retry-After"))
                    raise _unwrap_asb_error(full_method, resp.status_code, body_text, retry_after=retry_after)
                ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                # Accept missing/empty Content-Type or streaming types; reject explicit HTML error pages.
                if ctype in ("text/html", "application/xhtml+xml"):
                    raise AsbRpcError(
                        f"ASB ThreadService/Attach returned unexpected Content-Type: {ctype!r}",
                        method=full_method,
                        status_code=resp.status_code,
                    )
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

    def _try_recover_completed_turn(
        self, thread_id: str, expected_turn_id: str | None
    ) -> tuple[str, str, int | None, dict[str, Any] | None] | None:
        """Best-effort ListTurns recovery if Attach drops mid-turn or right as the turn ends."""
        if not expected_turn_id:
            return None
        try:
            turns_res = self.list_turns(thread_id, limit=20)
        except Exception:
            return None
        data = turns_res.get("data")
        turns = data.get("values") if isinstance(data, dict) else turns_res.get("turns")
        if not isinstance(turns, list):
            return None
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            if str(turn.get("id") or "") != expected_turn_id:
                continue
            raw_status = str(turn.get("status") or "").upper()
            dur = turn.get("durationMs")
            dur_int = int(dur) if isinstance(dur, (int, float)) else None
            text = _extract_text_from_turn_items(turn)
            if raw_status in ("TURN_STATUS_COMPLETED", "COMPLETED"):
                return ("completed", text, dur_int, None)
            if raw_status in ("TURN_STATUS_INTERRUPTED", "INTERRUPTED", "TURN_STATUS_CANCELLED", "CANCELLED"):
                return ("cancelled", text, dur_int, None)
            if raw_status in ("TURN_STATUS_FAILED", "FAILED"):
                err_obj = turn.get("error") if isinstance(turn.get("error"), dict) else {"message": "Turn failed"}
                return ("failed", text, dur_int, err_obj)
        return None

    def run_turn(
        self,
        prompt: str,
        *,
        thread_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        model_context_window: int | str | None = None,
        ephemeral: bool = True,
        dynamic_tools: list[dict[str, Any]] | None = None,
        tool_handler: Callable[[str, dict[str, Any]], Any] | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        approval_policy: str = DEFAULT_APPROVAL_POLICY,
        allow_danger_sandbox: bool = False,
        service_tier: str | None = None,
        instructions: str | None = None,
        timeout: float = 300.0,
        max_attach_reconnects: int = 1,
        cancel_event: threading.Event | None = None,
        on_thread_ready: Callable[[str], None] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        archive_after: bool = False,
    ) -> AsbTurnResult:
        """Execute a complete isolated aeon_child turn with strict (threadId, turnId) filtering."""
        if not prompt.strip():
            raise ValidationError("prompt is required.")
        _validate_policy(sandbox_mode, approval_policy, allow_danger_sandbox=allow_danger_sandbox)
        resolver = getattr(self, "model_resolver", None)
        if resolver is not None:
            effective_model, resolved_effort, resolved_cw = resolver.resolve(
                model=model,
                effort=effort,
                context_window=model_context_window,
            )
        else:
            effective_model = (
                (model or "").strip() or (os.environ.get("DOT_BRIDGE_MODEL") or "").strip() or DEFAULT_ASB_MODEL
            )
            resolved_effort = effort or DEFAULT_ASB_EFFORT
            if isinstance(model_context_window, str) and model_context_window.strip().lower() == "default":
                resolved_cw = None
            elif isinstance(model_context_window, int) and not isinstance(model_context_window, bool):
                resolved_cw = model_context_window
            else:
                env_cw = (os.environ.get("DOT_BRIDGE_CONTEXT_WINDOW") or "").strip().lower()
                resolved_cw = int(env_cw) if env_cw.isdigit() else None
        effective_effort = _validate_effort(resolved_effort)
        ctx_win = _validate_context_window(resolved_cw)
        started_mono = time.monotonic()

        if thread_id:
            # Persistent (ephemeral=False) threads support Resume; ephemeral=True follow-ups skip Resume.
            if not ephemeral:
                self.resume(thread_id)
            active_thread_id = thread_id
        else:
            pre = self.prewarm(
                model=effective_model,
                dynamic_tools=dynamic_tools,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
                service_tier=service_tier,
                model_context_window=ctx_win,
                instructions=instructions,
                ephemeral=ephemeral,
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
        attach_connected = threading.Event()
        attach_errors: list[BaseException] = []
        stream_cancel = threading.Event()
        reader_threads: list[threading.Thread] = []

        def _spawn_reader(
            ready_ev: threading.Event,
            connected_ev: threading.Event,
            cancel_ev: threading.Event,
            err_box: list[BaseException] | None = None,
        ) -> threading.Thread:
            def _on_conn() -> None:
                connected_ev.set()
                ready_ev.set()

            def _reader() -> None:
                try:
                    for ev in self.attach(
                        active_thread_id,
                        timeout=timeout,
                        cancel_event=cancel_ev,
                        on_connected=_on_conn,
                    ):
                        event_queue.put(("event", ev))
                    event_queue.put(("eof", None))
                except Exception as exc:
                    if err_box is not None:
                        err_box.append(exc)
                    ready_ev.set()
                    event_queue.put(("error", exc))

            t = threading.Thread(target=_reader, name=f"asb-attach-{active_thread_id[:12]}", daemon=True)
            reader_threads.append(t)
            t.start()
            return t

        _spawn_reader(attach_ready, attach_connected, stream_cancel, attach_errors)
        expected_turn_id: str | None = None
        pre_existing_turn_ids: set[str] = set()
        chunks: list[str] = []

        snapshot_end = 0

        def accept_snapshot(text: str | None, *, terminal: bool = False) -> None:
            nonlocal snapshot_end
            if not text or not text.strip():
                if terminal and snapshot_end:
                    # Match recover_result when a later message has only deltas.
                    pending = "".join(chunks[snapshot_end:])
                    if pending.strip():
                        del chunks[:snapshot_end]
                    else:
                        del chunks[snapshot_end:]
                return
            previous = "".join(chunks)
            if snapshot_end and len(chunks) > snapshot_end and not text.startswith(previous):
                previous = "".join(chunks[snapshot_end:])
            chunks[:] = [text]
            snapshot_end = len(chunks)
            if on_delta and text.startswith(previous) and len(text) > len(previous):
                on_delta(text[len(previous) :])

        prior_text_before_reattach: str = ""
        reattach_stream_accum: str = ""
        usage: dict[str, Any] = {}
        tool_calls_log: list[dict[str, Any]] = []
        status = "incomplete"
        events_count = 0
        dropped_cross = 0
        server_duration_ms: int | None = None
        reattached = False
        reconnects_used = 0
        deadline = time.monotonic() + max(1.0, timeout)

        try:
            attach_ready.wait(timeout=min(15.0, max(1.0, timeout)))

            if cancel_event is not None and cancel_event.is_set():
                stream_cancel.set()
                self._safe_interrupt(active_thread_id, None)
                return AsbTurnResult(
                    thread_id=active_thread_id,
                    turn_id=None,
                    text="",
                    status="cancelled",
                    model=effective_model,
                    effort=effective_effort,
                    service_tier=service_tier,
                    wall_ms=int((time.monotonic() - started_mono) * 1000),
                )

            if attach_errors:
                raise attach_errors[0]
            if not attach_connected.is_set():
                stream_cancel.set()
                raise AsbRpcError(
                    "Timed out waiting for ThreadService/Attach connection before sending message.",
                    method=RPC_METHODS["ATTACH"],
                )

            # Drain any pre-turn replay events already received on a resumed thread so a missing
            # AddUserMessage turn.id cannot accidentally latch onto a stale historical turnId.
            if thread_id:
                pre_items: list[tuple[str, Any]] = []
                while True:
                    try:
                        pre_items.append(event_queue.get_nowait())
                    except queue.Empty:
                        break
                for p_kind, p_val in pre_items:
                    if p_kind == "event":
                        _, p_body = _extract_event(p_val)
                        _, p_turn_id = _extract_event_scope(p_val, p_body)
                        if p_turn_id:
                            pre_existing_turn_ids.add(p_turn_id)
                        dropped_cross += 1
                    else:
                        event_queue.put((p_kind, p_val))

            added = self.add_user_message(
                active_thread_id,
                prompt,
                model=effective_model,
                effort=effective_effort,
                service_tier=service_tier,
                sandbox_mode=sandbox_mode,
                approval_policy=approval_policy,
                allow_danger_sandbox=allow_danger_sandbox,
            )
            turn_obj = added.get("turn") if isinstance(added.get("turn"), dict) else {}
            raw_tid = turn_obj.get("id") or added.get("turnId") or added.get("turn_id")
            expected_turn_id = str(raw_tid) if isinstance(raw_tid, str) and raw_tid else None

            # Any early events already buffered in event_queue are now processed with expected_turn_id known!
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    stream_cancel.set()
                    status = "cancelled"
                    self._safe_interrupt(active_thread_id, expected_turn_id)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stream_cancel.set()
                    status = "timeout"
                    self._safe_interrupt(active_thread_id, expected_turn_id)
                    break

                try:
                    kind, payload = event_queue.get(timeout=min(0.15, remaining))
                except queue.Empty:
                    continue

                # Cancellation or expiry can win while get() blocks. Reuse the loop's
                # cancellation-first interrupt path before accepting a late event.
                if ephemeral and ((cancel_event is not None and cancel_event.is_set()) or time.monotonic() >= deadline):
                    continue

                if kind == "error":
                    raise payload
                if kind == "eof":
                    # Bounded recovery on mid-turn EOF: first check ListTurns if persistent, else re-attach.
                    if not ephemeral:
                        recovered = self._try_recover_completed_turn(active_thread_id, expected_turn_id)
                        if recovered is not None:
                            rec_status, rec_text, rec_dur, rec_err = recovered
                            if rec_status == "failed":
                                raise _unwrap_asb_error(RPC_METHODS["LIST_TURNS"], None, rec_err or {})
                            status = rec_status
                            accept_snapshot(rec_text, terminal=status == "completed")
                            if rec_dur is not None:
                                server_duration_ms = rec_dur
                            break
                    if (
                        reconnects_used < max_attach_reconnects
                        and remaining > 1.0
                        and not (cancel_event is not None and cancel_event.is_set())
                    ):
                        reconnects_used += 1
                        reattached = True
                        prior_text_before_reattach = "".join(chunks)
                        reattach_stream_accum = ""
                        next_ready = threading.Event()
                        next_conn = threading.Event()
                        _spawn_reader(next_ready, next_conn, stream_cancel)
                        next_ready.wait(timeout=min(10.0, remaining))
                        continue
                    break

                event = payload
                ev_type, ev_body = _extract_event(event)

                # Strict (threadId, turnId) isolation filter (fixes cross-thread Attach broadcast & prior-turn replay!).
                ev_thread_id, ev_turn_id = _extract_event_scope(event, ev_body)
                if ev_thread_id and ev_thread_id != active_thread_id:
                    dropped_cross += 1
                    continue
                if expected_turn_id and ev_turn_id and ev_turn_id != expected_turn_id:
                    dropped_cross += 1
                    continue
                if not expected_turn_id and ev_turn_id:
                    if ev_turn_id in pre_existing_turn_ids:
                        dropped_cross += 1
                        continue
                    expected_turn_id = ev_turn_id

                events_count += 1

                if ev_type in (
                    "itemAgentMessageDelta",
                    "agentMessageDelta",
                    "item/agentMessage/delta",
                    "textDelta",
                    "output_text_delta",
                ):
                    delta = str(ev_body.get("delta") or ev_body.get("text") or "")
                    if delta:
                        if prior_text_before_reattach:
                            # Deduplicate any already-emitted prefix if server replays deltas on re-attach.
                            prev_len = len(reattach_stream_accum)
                            reattach_stream_accum += delta
                            if prior_text_before_reattach.startswith(reattach_stream_accum):
                                continue
                            if prev_len < len(prior_text_before_reattach) and reattach_stream_accum.startswith(
                                prior_text_before_reattach
                            ):
                                delta = reattach_stream_accum[len(prior_text_before_reattach) :]
                                prior_text_before_reattach = ""
                            else:
                                prior_text_before_reattach = ""
                        if delta:
                            chunks.append(delta)
                            if on_delta:
                                on_delta(delta)
                elif ev_type in ("itemCompleted", "agentMessage", "item/completed", "assistantMessage"):
                    accept_snapshot(
                        _message_text(
                            ev_body.get("item", ev_body),
                            direct=ev_type in ("agentMessage", "assistantMessage"),
                        )
                    )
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
                        raise _unwrap_asb_error(RPC_METHODS["ATTACH"], None, ev_body)
                elif ev_type in ("turnCompleted", "turn/completed", "completed"):
                    turn_meta = ev_body.get("turn") if isinstance(ev_body.get("turn"), dict) else ev_body
                    dur = turn_meta.get("durationMs")
                    if isinstance(dur, (int, float)):
                        server_duration_ms = int(dur)
                    raw_status = str(turn_meta.get("status") or "completed")
                    if raw_status == "TURN_STATUS_FAILED":
                        err_obj = turn_meta.get("error") or turn_meta
                        raise _unwrap_asb_error(RPC_METHODS["ATTACH"], None, err_obj)
                    if raw_status == "TURN_STATUS_INTERRUPTED":
                        status = "cancelled"
                    elif raw_status == "TURN_STATUS_COMPLETED":
                        status = "completed"
                    else:
                        status = raw_status
                    if status == "completed":
                        accept_snapshot(_extract_text_from_turn_items(turn_meta), terminal=True)
                    if isinstance(ev_body.get("usage"), dict):
                        usage = _extract_usage(ev_body["usage"])
                    break
                elif ev_type in ("turnFailed", "turn/failed", "failed"):
                    status = "failed"
                    raise _unwrap_asb_error(RPC_METHODS["ATTACH"], None, ev_body)
                elif ev_type in ("turnInterrupted", "turn/interrupted", "cancelled"):
                    status = "cancelled"
                    break
                elif ev_type in (
                    "turnStarted",
                    "itemStarted",
                    "rawResponseItemCompleted",
                    "threadStatusChanged",
                    "turnModerationMetadata",
                    "itemReasoningSummaryTextDelta",
                    "itemReasoningTextDelta",
                ):
                    if on_progress:
                        on_progress(f"ASB event: {ev_type}", {"event_type": ev_type})
                elif on_progress and ev_type:
                    on_progress(f"ASB event: {ev_type}", {"event_type": ev_type})
        finally:
            stream_cancel.set()
            for rt in reader_threads:
                rt.join(timeout=2.0)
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
            turn_id=expected_turn_id,
            text="".join(chunks),
            status=status,
            model=effective_model,
            effort=effective_effort,
            service_tier=service_tier,
            usage=usage,
            tool_calls=tool_calls_log,
            events_count=events_count,
            dropped_cross_thread_events=dropped_cross,
            wall_ms=int((time.monotonic() - started_mono) * 1000),
            server_duration_ms=server_duration_ms,
            reattached=reattached,
        )

    def _safe_interrupt(self, thread_id: str, turn_id: str | None) -> None:
        try:
            self.interrupt_turn(thread_id, turn_id=turn_id)
        except Exception:
            pass


def _extract_event(event: dict[str, Any]) -> tuple[str, dict[str, Any]]:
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
                "itemStarted",
                "rawResponseItemCompleted",
                "threadStatusChanged",
                "turnModerationMetadata",
                "threadTokenUsageUpdated",
                "turnCompleted",
                "turnStarted",
                "itemReasoningSummaryTextDelta",
                "itemReasoningTextDelta",
            ):
                if isinstance(notif.get(key), dict):
                    params = notif[key].get("params")
                    return key, params if isinstance(params, dict) else notif[key]

    if "event" in event and isinstance(event["event"], dict):
        inner = event["event"]
        ev_type = str(inner.get("type") or event.get("type") or "")
        return ev_type, inner
    if "serverRequest" in event and isinstance(event["serverRequest"], dict):
        return "serverRequest", event["serverRequest"]
    ev_type = str(event.get("type") or event.get("method") or "")
    body = event.get("params") if isinstance(event.get("params"), dict) else event
    return ev_type, body


def _extract_event_scope(event: dict[str, Any], body: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract (threadId, turnId) from an Attach envelope/notification body for strict isolation."""
    params = body.get("params") if isinstance(body.get("params"), dict) else body
    turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
    thread = params.get("thread") if isinstance(params.get("thread"), dict) else {}

    res_obj = event.get("result") if isinstance(event.get("result"), dict) else {}
    tid = (
        params.get("threadId")
        or body.get("threadId")
        or thread.get("id")
        or res_obj.get("threadId")
        or event.get("threadId")
    )
    turn_id = (
        params.get("turnId") or body.get("turnId") or turn.get("id") or res_obj.get("turnId") or event.get("turnId")
    )
    return (
        str(tid) if isinstance(tid, str) and tid else None,
        str(turn_id) if isinstance(turn_id, str) and turn_id else None,
    )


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
        else tu.get("total")
        if isinstance(tu.get("total"), dict)
        else tu.get("usage")
        if isinstance(tu.get("usage"), dict)
        else tu
    )
    if not isinstance(last, dict):
        return {}
    inp = int(last.get("inputTokens") or last.get("input_tokens") or last.get("prompt_tokens") or 0)
    out = int(last.get("outputTokens") or last.get("output_tokens") or last.get("completion_tokens") or 0)
    total = int(last.get("totalTokens") or last.get("total_tokens") or (inp + out))
    cached = int(last.get("cachedInputTokens") or last.get("cached_input_tokens") or 0)
    cache_write = int(
        last.get("cacheWriteInputTokens")
        or last.get("cacheWriteTokens")
        or last.get("cacheCreationInputTokens")
        or last.get("cache_write_tokens")
        or 0
    )
    reasoning = int(last.get("reasoningOutputTokens") or last.get("reasoning_tokens") or 0)
    mcw_raw = tu.get("modelContextWindow") or body.get("modelContextWindow") or last.get("modelContextWindow")
    mcw = int(mcw_raw) if isinstance(mcw_raw, (int, float, str)) and str(mcw_raw).isdigit() else None

    result: dict[str, Any] = {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_tokens": reasoning,
        "total_tokens": total,
    }
    if mcw is not None and mcw > 0:
        result["model_context_window"] = mcw
        result["context_utilization_pct"] = round((inp / mcw) * 100.0, 2)
    return result
