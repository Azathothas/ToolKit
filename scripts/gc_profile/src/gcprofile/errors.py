"""One exception type carries every refusal to the CLI's single exit point."""

from __future__ import annotations

import re

# Exit codes follow the ToolKit helper rule: 0 it did it, 1 it refused or the
# operation failed, 2 it could not run (bad usage, missing dependency, host).
# The machine-readable cause is the `reason` slug, never the exit code.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CANNOT_RUN = 2

# Anything that grants access must never reach output, logs or the ledger,
# however an error message happens to quote a URL or a header.
_SECRETS = (
    (re.compile(r"(colab-runtime-proxy-token=)[^&\s\"'<>]+", re.I), r"\1<redacted>"),
    # Any other credential in a URL's query string (a Jupyter ?token=, an API key, a signature).
    (re.compile(r"([?&](?:token|access_token|refresh_token|id_token|client_secret|key|api_key|apikey|authkey|"
                r"auth_key|sig|signature)=)[^&\s\"'<>]+", re.I), r"\1<redacted>"),
    (re.compile(r"(X-Colab-Runtime-Proxy-Token['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+", re.I), r"\1<redacted>"),
    (re.compile(r"(X-Goog-Colab-Token['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+", re.I), r"\1<redacted>"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1<redacted>"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]+"), "<redacted-access-token>"),
    (re.compile(r"\b1//[A-Za-z0-9._-]{20,}"), "<redacted-refresh-token>"),
    (re.compile(r"\btskey-[a-z]+-[A-Za-z0-9-]+"), "<redacted-tailscale-key>"),
    (re.compile(r"(\"(?:token|refresh_token|access_token|client_secret)\"\s*:\s*\")[^\"]+", re.I), r"\1<redacted>"),
)


# A value stored under one of these keys is a secret whatever it looks like.
_SECRET_KEYS = frozenset({"token", "access_token", "refresh_token", "id_token", "client_secret", "authkey",
                          "auth_key", "api_key", "apikey", "password", "secret"})


def redact(value):
    """Scrub secrets from a string, or from every string inside a dict/list (and every value under a
    secret-named key, such as `token`)."""
    if isinstance(value, str):
        for pattern, replacement in _SECRETS:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        return {key: ("<redacted>" if isinstance(key, str) and key.casefold() in _SECRET_KEYS
                      and isinstance(item, str) and item else redact(item))
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


class GcError(Exception):
    """A failure with a stable machine-readable reason and a human hint."""

    def __init__(self, reason: str, message: str, *, hint: str | None = None,
                 exit_code: int = EXIT_FAILED, details: dict | None = None):
        message = redact(message)
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.hint = redact(hint) if hint else hint
        self.exit_code = exit_code
        self.details = redact(details or {})

    def as_dict(self) -> dict:
        data = {"reason": self.reason, "message": self.message}
        if self.hint:
            data["hint"] = self.hint
        if self.details:
            data["details"] = self.details
        return data


class UsageError(GcError):
    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__("usage", message, hint=hint, exit_code=EXIT_CANNOT_RUN)


class AuthRequired(GcError):
    def __init__(self, profile: str, message: str | None = None, *, reason: str = "auth_required"):
        super().__init__(
            reason,
            message or f"Profile '{profile}' is not signed in.",
            hint=f"Run: gc_profile -p {profile} login",
        )
