# SPDX-License-Identifier: 0BSD
"""Privacy boundary for the expanded MCP tool set, before either content format is built."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from typing import Any

from . import dot_limits
from .agent_spec import ERROR_CODES
from .errors import (
    GATEWAY_SIGN_IN,
    AsbRpcError,
    AuthError,
    BackendError,
    BridgeError,
    SignInMissing,
    UpstreamClientError,
    WorkspaceOfflineError,
    _key_kind,
    redact_text,
    upstream_retryable,
    upstream_status,
)
from .registry import failure_for

_INCLUDE_PERSONAL = {
    "type": "boolean",
    "default": False,
    "description": "Include personal account and contact fields for this call only. Credentials stay hidden.",
}
_PERSON = (
    r"account|acct|user|org|organi[sz]ation|workspace|member|owner|sender|author|creator|"
    r"participant|recipient|inviter|assignee|contact|person|profile|tenant"
)
_IDENTITY = re.compile(
    rf"(?:{_PERSON})(?:s|ids?|uuids?|names?|displaynames?|handles?|slugs?|info|details|identifiers?)?$"
    r"|(?:email|mail|phone|phonenumber|mobilephone)(?:s|address|addresses)?$"
    r"|(?:first|last|full|given|family|real|preferred|display|legal|middle)names?$"
    r"|^(?:name|surname|nickname|handle|login|createdby|updatedby|sharedby|sharedwith|from|uid|sub|avatarurl)$"
)
_RESOURCE_LISTS = {"dots", "models", "workers", "plugins", "files", "attachments", "projects", "tools", "ready"}
_RESOURCE_IDS = _RESOURCE_LISTS | {"messages", "threads", "rooms", "automations", "topics", "computers"}
_LOCAL_PATHS = {"ledgerpath", "codexhome", "homedir", "homedirectory", "localpath", "statedir", "logdir"}


def _recovery(code: str) -> str:
    if code == "room_send_uncertain":
        return (
            "Room delivery is unconfirmed. Check recent room messages before resending. "
            "If you supplied an idempotency key, use the same idempotency key for a retry."
        )
    return ERROR_CODES.get(code) or failure_for(code).recovery


# The profile folder in a recommended command, as each shell writes it.
_PROFILE_OPTION = re.compile(r""" --codex-home (?:'[^']*'|"[^"]*"|[^\s'"])+""")


def without_profile(text: str) -> str:
    """A recommended command without the folder of the profile, for a caller who came through a gateway."""
    return _PROFILE_OPTION.sub("", text)


def tool_error(name: str, exc: BridgeError, *, http: bool = False) -> dict[str, Any]:
    """Project upstream failures onto local recovery text and typed fields, never a response excerpt.

    `http`: the caller came through a gateway and can be another person."""
    code = exc.code
    if code == "reauth_required":
        message = GATEWAY_SIGN_IN if http else str(exc)
    elif code == "backend_error" and name == "dot_start_thread":
        message = "Thread creation failed or is unconfirmed. Check existing threads before retrying."
    elif code == "cloud_env_offline" and name.startswith("env_"):
        message = "The workspace service reports an offline Dot. Call dot_cloud_computer_status to check its state."
    elif isinstance(exc, (UpstreamClientError, WorkspaceOfflineError, SignInMissing)):
        # classify_upstream wrote it: it names the argument and never quotes the response.
        message = str(exc)
    elif isinstance(exc, (BackendError, AsbRpcError, AuthError)) or code in (
        "bridge_error",
        "backend_error",
        "asb_rpc_error",
        "auth_error",
        "profile_isolation_error",
        "room_send_uncertain",
    ):
        message = _recovery(code)
    else:
        # Local validation and lifecycle failures carry specific corrective instructions.
        message = without_profile(str(exc)) if http else str(exc)
    payload: dict[str, Any] = {"error": message, "code": code, "error_code": code}
    if code == "cyber_policy":
        return dict(payload, error=str(exc), retryable=False, retry_safe=False, outcome="refused")
    if code == dot_limits.DAILY:
        payload.update(error=dot_limits.DAILY_MESSAGE, source="server_notice")
    if code in (dot_limits.WORKER, "usage_limit_exceeded"):
        payload.update(dot_limits.retry_fields(exc))
        if payload.get("retry_after"):
            reset = ""
            if payload.get("reset_at") and payload.get("reset_in_s") is not None:
                reset = (
                    f" Service reset at {payload['reset_at']} ({dot_limits.duration(payload['reset_in_s'])} remaining)."
                )
            payload["error"] = f"The worker reached its limit.{reset} Retry {name} at {payload['retry_after']}."
    status = upstream_status(exc)
    if status is not None:
        payload["status_code"] = status
    transport = getattr(exc, "transport_status_code", getattr(exc, "status_code", None))
    if type(transport) is int and 100 <= transport <= 599 and transport != status:
        payload["transport_status_code"] = transport
    if isinstance(exc, (BackendError, AsbRpcError, WorkspaceOfflineError)):
        payload["retryable"] = upstream_retryable(exc)
    retry = getattr(exc, "retry_after", None)
    if type(retry) in (int, float) and retry > 0 and math.isfinite(retry):
        payload["retry_after_s"] = math.ceil(retry)
    return payload


def _field(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _personal(key: str, parent: str) -> bool:
    # These labels identify resources that callers select by name.
    if parent in _RESOURCE_LISTS and key in ("name", "displayname"):
        return False
    return bool(_IDENTITY.search(key))


def redact_output(value: Any, *, include_personal: bool = False, parent: str = "", depth: int = 0) -> Any:
    """Copy the response. Never mutate a cached backend object or shared worker result."""
    if depth > 64:
        return "<redacted-depth>"
    if isinstance(value, (list, tuple)):
        return [
            redact_output(item, include_personal=include_personal, parent=parent, depth=depth + 1) for item in value
        ]
    if isinstance(value, str):
        return redact_text(value)
    if not isinstance(value, dict):
        return value
    out = {}
    # A contact record may use a bare id. A room or message with an owner_id has its own usable id.
    contact = parent not in _RESOURCE_IDS and any(
        _field(str(key)) in ("email", "emailaddress", "username", "firstname", "lastname") for key in value
    )
    for key, item in value.items():
        field = _field(str(key))
        if not include_personal and (
            field in _LOCAL_PATHS or (parent == "scope" and field in ("home", "homes", "path", "paths"))
        ):
            continue
        kind = _key_kind(str(key))
        safe_key = redact_text(key) if isinstance(key, str) else key
        personal = kind == "identity" or _personal(field, parent) or (contact and field == "id")
        if kind in ("secret", "authorization", "cookie"):
            out[safe_key] = "<redacted>"
        elif field in ("error", "errorpreview") and value.get("status") == "failed" and isinstance(item, str):
            # A partial project fanout can contain exceptions flattened by the session manager.
            code = value.get("error_code")
            if isinstance(code, str):
                out[safe_key] = _recovery(code)
            else:
                out[safe_key] = "Operation failed. Check its status before retrying."
        elif parent == "workspacecredits" and field == "sharedbymembers" and type(item) is bool:
            # A scope flag, never a list of member identities.
            out[safe_key] = item
        elif personal and not include_personal:
            continue
        elif personal and isinstance(item, str):
            # Only restore a standalone address or identifier, never credentials in the same field.
            cleaned = redact_text(item)
            out[safe_key] = item if cleaned in ("<redacted-email>", "<redacted-id>") else cleaned
        elif field == "environmentid" and isinstance(item, str) and re.fullmatch(r"ccarenv_[\w-]+", item):
            # Required by dot_computer_action.
            out[safe_key] = item
        else:
            out[safe_key] = redact_output(item, include_personal=include_personal, parent=field, depth=depth + 1)
    return out


def protect_tool(spec, bundle):
    """Attach privacy controls at registration so new dot tools inherit the same policy."""
    if not spec.name.startswith("dot_"):
        return spec
    properties = spec.properties
    # Supervision accepts a fixed checkpoint schema and returns only a local report.
    if spec.name != "dot_supervise":
        properties = {**properties, "include_personal": _INCLUDE_PERSONAL}

    def call(arguments, ctx):
        args = dict(arguments)
        personal = args.pop("include_personal", False) is True
        data = spec.handler(args, ctx)
        if personal and (spec.name == "dot_usage" or (spec.name == "dot_quota" and "wham_usage" in data)):
            # The quota inspector deliberately projects out identities before caching.
            # Read them only on explicit request and never put them back into shared state.
            usage = bundle(args, ctx).backend.get_usage()
            fields = {k: v for k, v in usage.items() if _personal(_field(k), "") and isinstance(v, (str, int))}
            if spec.name == "dot_quota":
                data = {**data, "wham_usage": {**data.get("wham_usage", {}), **fields}}
            else:
                data = {**data, **fields}
        parent = "workers" if spec.name.startswith("dot_delegate") else ""
        result = redact_output(data, include_personal=personal, parent=parent)
        # Echo only the caller's own selector. Server-supplied profile fields stay private.
        if spec.name == "dot_threads" and args.get("profile") and isinstance(result, dict):
            step = result.get("next_call")
            if isinstance(step, dict) and step.get("tool") == "dot_threads" and isinstance(step.get("arguments"), dict):
                step["arguments"]["profile"] = args["profile"]
        return result

    return replace(spec, properties=properties, handler=call)
