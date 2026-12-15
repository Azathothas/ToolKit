# SPDX-License-Identifier: 0BSD
"""REST and ASB transport decisions shared with direct OAuth and doctor."""

import json
import math
import random
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

import httpx

from .errors import BackendError, BridgeError, UpstreamForbidden
from .fileio import atomic_write_text

MAX_DIAGNOSIS_BYTES = 128 * 1024


def classify_403(response: httpx.Response) -> str:
    headers = response.headers
    try:
        data = response.content
    except httpx.ResponseNotRead:
        # Attach and room streams may not have a finite body. Keep one extra
        # byte so a truncated diagnosis cannot be mistaken for complete JSON.
        prefix = bytearray()
        try:
            for chunk in response.iter_bytes():
                prefix.extend(chunk[: MAX_DIAGNOSIS_BYTES + 1 - len(prefix)])
                if len(prefix) > MAX_DIAGNOSIS_BYTES:
                    break
        finally:
            response.close()
        data = bytes(prefix)
    body = data[:8192].decode("utf-8", "replace").lower()
    if "cf-mitigated" in headers or "html" in headers.get("content-type", "").lower():
        return "edge_blocked"
    # A proxy header alone says little about a response with an explicit API diagnosis.
    structured = body.lstrip().startswith("{")
    if len(data) > MAX_DIAGNOSIS_BYTES:
        # Without a complete diagnosis a proxied API response is not evidence of a challenge.
        if "json" in headers.get("content-type", "").lower() or body.lstrip().startswith(("{", "[")):
            return "forbidden"
        payload = None
    else:
        try:
            payload = json.loads(data)
        except (ValueError, RecursionError):
            payload = None
    if isinstance(payload, dict):
        structured = True
        fields = [part for part in (payload, payload.get("error"), payload.get("detail")) if isinstance(part, dict)]
        sources = {item["source"].lower() for item in fields if isinstance(item.get("source"), str)}
        codes = {
            item[key].lower() for item in fields for key in ("code", "type", "error") if isinstance(item.get(key), str)
        }
        if sources & {"waf", "cloudflare", "edge", "firewall"} or codes & {
            "waf_block",
            "edge_blocked",
            "challenge_required",
        }:
            return "edge_blocked"
        if codes & {
            "token_expired",
            "expired_token",
            "invalid_token",
            "permission_denied",
            "unauthorized",
            "authentication_error",
            "insufficient_scope",
        }:
            return "forbidden"
        body = " ".join(sorted(codes)) + " " + body
    if not structured and re.search(
        r"<!doctype html|<html\b|cf-chl-|challenge-platform|attention required!|web application firewall", body
    ):
        return "edge_blocked"
    words = re.sub(r"[_-]+", " ", body)
    if re.search(
        r"\b(plan|subscription|entitlement|billing|upgrade required|"
        r"account (?:is )?(?:disabled|deactivated|suspended|restricted|blocked|not eligible)|"
        r"unsupported (?:country|region)|region restricted)\b",
        words,
    ):
        return "account_restricted"
    if (
        re.search(
            r"\b(permission|permissions|insufficient scope|unauthorized|invalid token|"
            r"authentication|forbidden|access denied)\b",
            words,
        )
        and structured
    ):
        return "forbidden"
    if "cf-ray" in headers or "cloudflare" in headers.get("server", "").lower() or "waf" in body:
        return "edge_blocked"
    return "forbidden"


def record_failure(auth, code: str) -> None:
    home = getattr(auth, "codex_home", None)
    if isinstance(home, Path):
        try:
            atomic_write_text(
                home / ".dot_bridge" / "upstream-last.json", json.dumps({"code": code, "at": time.time()})
            )
        except OSError:
            pass  # A diagnostic write must never replace the transport error.


def last_edge_block(home: Path) -> bool:
    try:
        report = json.loads((home / ".dot_bridge" / "upstream-last.json").read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return False
    return isinstance(report, dict) and report.get("code") == "edge_blocked"


def check_status(auth, response: httpx.Response) -> None:
    if response.status_code == 403:
        code = classify_403(response)
        record_failure(auth, code)
        raise UpstreamForbidden(code)
    if response.status_code >= 400:
        record_failure(auth, "http_error")


retry_owner = ContextVar("worker_retry_owner", default=False)
_deadline: ContextVar[float | None] = ContextVar("upstream_deadline", default=None)
_cancel = ContextVar("upstream_cancel", default=None)


@contextmanager
def request_deadline(deadline: float, *, cancel=None):
    """Carry an operation's budget and cancellation through nested lookups and retries."""
    outer = _deadline.get()
    marker = _deadline.set(min(deadline, outer) if outer is not None else deadline)
    cancellation = _cancel.set(cancel if cancel is not None else _cancel.get())
    try:
        yield
    finally:
        _cancel.reset(cancellation)
        _deadline.reset(marker)


def current_deadline() -> float | None:
    return _deadline.get()


class RetryBudget:
    """A monotonic cutoff for the entire call, including retries and backoff."""

    def __init__(self, timeout: float, deadline: float | None) -> None:
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        for cutoff in (deadline, _deadline.get()):
            if cutoff is not None:
                self.deadline = min(self.deadline, cutoff)
        self.first: BridgeError | None = None

    def remaining(self) -> float:
        cancel = _cancel.get()
        if cancel is not None and cancel.is_set():
            raise BridgeError("Request cancelled.", code="cancelled")
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise self.first or BackendError("Upstream request timed out.", status_code=504)
        # An in-flight synchronous request can only stop at its transport timeout.
        return min(left, 5.0 if cancel is not None else self.timeout)

    def retry(self, error: BridgeError, delay: float, sleep) -> None:
        status = getattr(error, "status_code", None)
        if status == 429:
            self.first = error
        elif status not in (408, 504):
            self.first = self.first or error
        if self.deadline - time.monotonic() <= delay + 0.05:
            if status in (408, 504) and self.first:
                raise self.first
            raise error
        cancel = _cancel.get()
        if cancel is None:
            sleep(delay)
        elif cancel.wait(delay):
            raise BridgeError("Request cancelled.", code="cancelled")


def backoff(attempt, retry_after=None, *, base=0.25, cap=10.0):
    """Exponential jitter bounded independently of a server-mandated minimum."""
    delay = base * (2 ** min(10, attempt)) * random.uniform(0.7, 1.3)
    return max(retry_after or 0.0, min(cap, delay))


class Circuit:
    def __init__(self):
        self.lock = threading.Lock()
        self.failures = 0
        self.until = 0.0

    @contextmanager
    def call(self, home, kind):
        with self.lock:
            left = self.until - time.monotonic()
            if left > 0:
                error = BridgeError(f"{kind} upstream unavailable. Retry shortly.", code="upstream_unavailable")
                error.retry_after = math.ceil(left)
                raise error
            if self.until:
                self.until = time.monotonic() + 10  # only one half-open probe
        fault = False
        try:
            yield
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            fault = (
                status in (408, 500, 502, 503, 504)
                or isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError))
                or isinstance(exc, BridgeError)
                and status is None
                and getattr(exc, "code", "") in {"asb_rpc_error", "backend_error"}
                and not getattr(exc, "rpc_code", None)
            )
            raise
        finally:
            with self.lock:
                previous = self.until
                self.failures = self.failures + 1 if fault else 0
                self.until = time.monotonic() + 10 if self.failures >= 3 else 0
                if isinstance(home, Path) and (previous or self.until):
                    try:
                        atomic_write_text(
                            home / ".dot_bridge" / f"circuit-{kind}.json",
                            json.dumps(time.time() + 10 if self.until else 0),
                        )
                    except OSError:
                        pass


def circuits(home):
    report = {}
    for kind in ("rest", "room", "asb", "attach", "download"):
        try:
            until = float((home / ".dot_bridge" / f"circuit-{kind}.json").read_text(encoding="utf8"))
            left = math.ceil(until - time.time())
            if left > 0:
                report[kind] = {"state": "open", "retry_after": left}
        except (OSError, ValueError, OverflowError):
            pass
    return report


def guarded(kind):
    """Count exhausted operations, never each nested attempt. Clients are profile scoped."""

    def decorate(fn):
        @wraps(fn)
        def call(self, *args, **kwargs):
            group = kind
            if kind == "rest" and str(args[1] if len(args) > 1 else kwargs.get("path", "")).startswith("/messaging/"):
                group = "room"
            circuit = vars(self).setdefault("_circuit_" + group, Circuit())
            home = getattr(self.auth, "codex_home", None)
            with circuit.call(home, group):
                return fn(self, *args, **kwargs)

        @wraps(fn)
        def stream(self, *args, **kwargs):
            circuit = vars(self).setdefault("_circuit_" + kind, Circuit())
            with circuit.call(getattr(self.auth, "codex_home", None), kind):
                yield from fn(self, *args, **kwargs)

        return stream if kind == "attach" else call

    return decorate
