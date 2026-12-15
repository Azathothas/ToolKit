# SPDX-License-Identifier: 0BSD
"""REST and ASB transport decisions shared with direct OAuth and doctor."""

import json
import math
import random
import re
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

import httpx

from .errors import BackendError, BridgeError, UpstreamForbidden
from .fileio import atomic_write_text

MAX_DIAGNOSIS_BYTES = 128 * 1024


MAX_LINE_BYTES = 16 * 1024 * 1024


def require_identity(response):
    """Check the wire representation before invoking any HTTP decoder."""
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        response.close()
        raise BackendError("Unexpected upstream content encoding.")


def diagnostic_bytes(response):
    require_identity(response)
    cap = MAX_DIAGNOSIS_BYTES + 1
    try:
        return response.content[:cap]
    except httpx.ResponseNotRead:
        prefix = bytearray()
        try:
            for chunk in response.iter_raw():
                prefix.extend(chunk[: cap - len(prefix)])
                if len(prefix) == cap:
                    break
        finally:
            response.close()
        return bytes(prefix)


def ndjson_lines(response):
    require_identity(response)
    line = bytearray()
    try:
        for chunk in response.iter_bytes():
            start = 0
            while start < len(chunk):
                end = chunk.find(b"\n", start)
                stop = len(chunk) if end < 0 else end
                if len(line) + stop - start > MAX_LINE_BYTES:
                    raise BackendError("Upstream event exceeds line limit.")
                line.extend(chunk[start:stop])
                if end < 0:
                    break
                yield line.decode("utf-8", "replace").removesuffix("\r")
                line.clear()
                start = end + 1
        if line:
            yield line.decode("utf-8", "replace")
    finally:
        response.close()


def classify_403(response: httpx.Response) -> str:
    headers = response.headers
    data = diagnostic_bytes(response)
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


_operation = ContextVar("retry_operation", default=None)


@contextmanager
def retry_operation():
    """Hold each lazily encountered circuit through all attempts and backoff."""
    if _operation.get() is not None:
        yield
        return
    with ExitStack() as stack:
        marker = _operation.set((stack, set()))
        token = retry_owner.set(True)
        try:
            yield
        finally:
            retry_owner.reset(token)
            _operation.reset(marker)


class Circuit:
    def __init__(self):
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.generation = 0
        self.failures = 0
        self.until = 0.0
        # Faults of overlapping operations count once: concurrent siblings that see one transient error
        # (a batch of helper starts) are one failed observation of upstream, not three.
        self.fault_seq = 0

    def _wait_open(self, left, kind):
        """Queue behind an open circuit or a half-open probe while the caller's deadline allows it."""
        deadline = _deadline.get()
        now = time.monotonic()
        if deadline is None or deadline - now <= left + 0.05:
            error = BridgeError(f"{kind} upstream unavailable. Retry shortly.", code="upstream_unavailable")
            error.retry_after = math.ceil(left)
            raise error
        # Short slices keep a cancelled caller from parking here; its next RPC budget check raises.
        self.changed.wait(min(left, 0.5))

    @contextmanager
    def call(self, home, kind):
        with self.lock:
            while (left := self.until - time.monotonic()) > 0:
                self._wait_open(left, kind)
            if self.until:
                self.generation += 1
                self.until = time.monotonic() + 10  # bounded half-open probe
            generation = self.generation
            probe_until = self.until
            seq = self.fault_seq
        fault = False
        try:
            with request_deadline(probe_until) if probe_until else nullcontext():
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
                if self.generation == generation and not (fault and seq != self.fault_seq):
                    previous = self.until
                    if fault:
                        self.fault_seq += 1
                    self.failures = self.failures + 1 if fault else 0
                    self.until = time.monotonic() + 10 if self.failures >= 3 else 0
                    if self.until or previous:
                        self.generation += 1
                    if isinstance(home, Path) and (previous or self.until):
                        try:
                            atomic_write_text(
                                home / ".dot_bridge" / f"circuit-{kind}.json",
                                json.dumps(time.time() + 10 if self.until else 0),
                            )
                        except OSError:
                            pass
                self.changed.notify_all()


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
            if operation := _operation.get():
                stack, entered = operation
                if circuit not in entered:
                    stack.enter_context(circuit.call(home, group))
                    entered.add(circuit)
                return fn(self, *args, **kwargs)
            with circuit.call(home, group):
                return fn(self, *args, **kwargs)

        @wraps(fn)
        def stream(self, *args, **kwargs):
            circuit = vars(self).setdefault("_circuit_" + kind, Circuit())
            with circuit.call(getattr(self.auth, "codex_home", None), kind):
                yield from fn(self, *args, **kwargs)

        return stream if kind == "attach" else call

    return decorate
