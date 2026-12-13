"""Typed error hierarchy and secret redaction for dot_bridge.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import re
from typing import Any

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer tokens and OAuth/JWT tokens.
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1<redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "<redacted-jwt>"),
    # OpenAI API keys (sk-proj-..., sk-..., length-floored to avoid mangling prose) & internal tokens.
    (re.compile(r"\bsk-proj-[A-Za-z0-9_-]{20,}\b"), "<redacted-token>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{40,}\b"), "<redacted-token>"),
    (re.compile(r"\b(?:sk|rt|d2a|db)_[A-Za-z0-9._-]{8,}\b"), "<redacted-token>"),
    # GitHub personal access tokens & fine-grained PATs.
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "<redacted-token>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "<redacted-token>"),
    # Sensitive auth/account headers and credential key=value / JSON pairs.
    (
        re.compile(
            r'(?i)("?(?:access_token|refresh_token|id_token|authorization|proxy-authorization|'
            r"x-openai-actor-authorization|chatgpt-account-id|secret|token|password|api_key|"
            r'x-api-key|cookie|set-cookie)"?\s*[:=]\s*"?)(?:(?:Basic|Bearer|Digest)\s+)?([^\s,"\r\n&]+)'
        ),
        r"\1<redacted>",
    ),
    # PEM private keys (prevent agent-written private keys from landing in logs/previews).
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "<redacted-private-key>",
    ),
    # Email addresses (prevent PII leakage into logs/errors/analytics).
    (re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}\b"), "<redacted-email>"),
)

_SECRET_KEY_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api_?key|private_?key|access_?key|credential|"
    r"authorization|proxy-authorization|x-openai-actor-authorization|chatgpt-account-id|cookie|bearer|jwt)"
)


def redact_text(value: str) -> str:
    """Scrub bearer tokens, JWTs, refresh tokens, and credential fields from text."""
    text = value
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_mapping(data: Any) -> Any:
    """Recursively redact sensitive keys and token strings from structured data."""
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for k, v in data.items():
            if _SECRET_KEY_RE.search(str(k)):
                out[k] = "<redacted>"
            else:
                out[k] = redact_mapping(v)
        return out
    if isinstance(data, list):
        return [redact_mapping(item) for item in data]
    if isinstance(data, str):
        return redact_text(data)
    return data


class BridgeError(Exception):
    """Base typed error reported back to callers and MCP clients."""

    code: str = "bridge_error"

    def __init__(self, message: str, *, code: str | None = None, details: dict[str, Any] | None = None) -> None:
        safe_message = redact_text(str(message))
        super().__init__(safe_message)
        if code is not None:
            self.code = code
        self.details: dict[str, Any] = redact_mapping(details) if details else {}


class ValidationError(BridgeError):
    code = "validation_error"


class ProfileIsolationError(BridgeError):
    code = "profile_isolation_error"


class AuthError(BridgeError):
    code = "auth_error"


class BackendError(BridgeError):
    code = "backend_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.status_code = status_code
        self.retry_after = retry_after


class AsbRpcError(BridgeError):
    code = "asb_rpc_error"

    def __init__(
        self,
        message: str,
        *,
        method: str | None = None,
        rpc_code: str | int | None = None,
        status_code: int | None = None,
        codex_error_info: str | None = None,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.method = method
        self.rpc_code = rpc_code
        self.status_code = status_code
        self.codex_error_info = codex_error_info
        self.retry_after = retry_after


class ThreadNotFoundError(AsbRpcError):
    code = "thread_not_found"


class UsageLimitExceededError(AsbRpcError):
    code = "usage_limit_exceeded"


class DelegationError(BridgeError):
    code = "delegation_error"
