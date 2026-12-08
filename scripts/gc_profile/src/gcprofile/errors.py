"""One exception type carries every refusal to the CLI's single exit point."""

from __future__ import annotations

# Exit codes follow the ToolKit helper rule: 0 it did it, 1 it refused or the
# operation failed, 2 it could not run (bad usage, missing dependency, host).
# The machine-readable cause is the `reason` slug, never the exit code.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CANNOT_RUN = 2


class GcError(Exception):
    """A failure with a stable machine-readable reason and a human hint."""

    def __init__(self, reason: str, message: str, *, hint: str | None = None,
                 exit_code: int = EXIT_FAILED, details: dict | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.hint = hint
        self.exit_code = exit_code
        self.details = details or {}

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
