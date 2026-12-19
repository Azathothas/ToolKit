"""Classify failures at compute authority boundaries without relying on message text."""

import errno
import http.client
import subprocess
from enum import Enum
from urllib.error import HTTPError, URLError

import httpx

from .errors import AsbRpcError, AuthError, BackendError, BridgeError, CloudEnvExpiredError, ObservationConflict


class Outcome(Enum):
    REFUSED = "definitive_refusal"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


class InventoryReadError(BridgeError):
    """Preserve the inventory error behind the public verification diagnostic."""


def classify_failure(exc, *, scope="proof"):
    """Scope distinguishes a lease lookup from a user path, portal, or operator journal."""
    if scope == "local" or getattr(exc, "local_rendezvous_store", False) or isinstance(exc, ObservationConflict):
        return Outcome.UNKNOWN
    if isinstance(exc, InventoryReadError) and exc.__cause__ is not None:
        return classify_failure(exc.__cause__, scope=scope)
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, HTTPError):
        status = exc.code
    rpc = str(getattr(exc, "rpc_code", "") or "").upper()
    if (
        isinstance(exc, (AuthError, CloudEnvExpiredError))
        or rpc in {"7", "16", "PERMISSION_DENIED", "UNAUTHENTICATED"}
        or status in (401, 403)
    ):
        return Outcome.REFUSED
    if rpc in {"5", "NOT_FOUND"} or status in (404, 410):
        return Outcome.UNKNOWN if scope == "file" else Outcome.REFUSED
    if rpc in {
        "3",
        "6",
        "9",
        "11",
        "12",
        "INVALID_ARGUMENT",
        "ALREADY_EXISTS",
        "FAILED_PRECONDITION",
        "OUT_OF_RANGE",
        "UNIMPLEMENTED",
    }:
        return Outcome.REFUSED if scope == "proof" else Outcome.UNKNOWN
    if rpc in {
        "4",
        "8",
        "10",
        "13",
        "14",
        "DEADLINE_EXCEEDED",
        "RESOURCE_EXHAUSTED",
        "ABORTED",
        "INTERNAL",
        "UNAVAILABLE",
    }:
        return Outcome.TRANSIENT
    if type(status) is int:
        if status in (408, 409, 425, 429) or 500 <= status < 600:
            return Outcome.TRANSIENT
        return Outcome.UNKNOWN
    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            httpx.TransportError,
            subprocess.TimeoutExpired,
            URLError,
            http.client.HTTPException,
        ),
    ):
        return Outcome.TRANSIENT
    if isinstance(exc, OSError) and exc.errno in (
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
        errno.ENETDOWN,
        errno.ETIMEDOUT,
    ):
        return Outcome.TRANSIENT
    if isinstance(exc, (AsbRpcError, BackendError)):
        if exc.__cause__ is not None:
            return classify_failure(exc.__cause__, scope=scope)
        return Outcome.UNKNOWN
    if (
        scope == "proof"
        and isinstance(exc, BridgeError)
        and exc.code not in ("env_bad_response", "upstream_unavailable")
    ):
        return Outcome.REFUSED
    return Outcome.UNKNOWN
