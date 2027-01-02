# SPDX-License-Identifier: 0BSD
"""REST and ASB transport decisions shared with direct OAuth and doctor."""

import hashlib
import json
import math
import random
import re
import threading
import time
from concurrent.futures import CancelledError, Future, wait
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from functools import wraps
from pathlib import Path

from .errors import BackendError, BridgeError, UpstreamForbidden
from .fileio import atomic_write_text, read_shared

MAX_DIAGNOSIS_BYTES = 128 * 1024


MAX_LINE_BYTES = 16 * 1024 * 1024


def require_identity(response):
    """Check the wire representation before invoking any HTTP decoder."""
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        response.close()
        raise BackendError("Unexpected upstream content encoding.", status_code=response.status_code)


def diagnostic_bytes(response):
    import httpx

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
        except (httpx.HTTPError, OSError) as exc:
            # The headers still identify the response even if its diagnostic body is truncated.
            raise BackendError("Could not read upstream diagnostic.", status_code=response.status_code) from exc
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


def classify_403(response, data=None) -> str:
    headers = response.headers
    data = diagnostic_bytes(response) if data is None else data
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
        from .asb import _policy_refusal

        for field in fields:
            if refusal := _policy_refusal(field):
                raise refusal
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
        report = json.loads(read_shared(home / ".dot_bridge" / "upstream-last.json"))
    except (ValueError, OSError):
        return False
    return isinstance(report, dict) and report.get("code") == "edge_blocked"


def _account_off(data):
    """The text names the account itself as switched off. A plan, a region or a model is no such reason."""
    words = re.sub(r"[_-]+", " ", data[:4096].decode("utf-8", "replace").lower())
    # At the start of a sentence or value. "Model x for this account is disabled" speaks of a model.
    return bool(
        re.search(
            r"(?:^|[\"'.:] ?)(?:your |this |the )?account (?:is |has been |was )?(?:disabled|deactivated|suspended)\b",
            words,
        )
    )


def check_status(auth, response) -> None:
    if response.status_code == 403:
        data = diagnostic_bytes(response)  # Once: an open stream cannot be read again.
        code = classify_403(response, data)
        record_failure(auth, code)
        error = UpstreamForbidden(code)
        error.account_off = code != "edge_blocked" and _account_off(data)
        raise error
    if response.status_code >= 400:
        record_failure(auth, "http_error")


retry_owner = ContextVar("worker_retry_owner", default=False)


@contextmanager
def ask_once(when=True):
    """No repetitions inside, because the caller repeats, or already did."""
    marker = retry_owner.set(bool(when) or retry_owner.get())
    try:
        yield
    finally:
        retry_owner.reset(marker)


_deadline: ContextVar[float | None] = ContextVar("upstream_deadline", default=None)
_cancel = ContextVar("upstream_cancel", default=None)


# Set while a cancelled operation still has to learn what its last change did at the service.
_await_changes: ContextVar[bool] = ContextVar("await_changes", default=False)
# Set by a server that closes. From then on it waits for a change no longer than for a read.
_closing = ContextVar("server_closing", default=None)
SHORT_REQUEST_S = 5.0


def give_up_on_close(send, closing, unanswered):
    """Run one change in its own thread. If the server closes, raise `unanswered` and leave the change to itself."""
    reply = Future()

    def work():
        _closing.set(None)
        try:
            reply.set_result(send())
        except BaseException as exc:
            reply.set_exception(exc)

    began = time.monotonic()
    threading.Thread(target=copy_context().run, args=(work,), name="service-change", daemon=True).start()
    while not reply.done():
        if closing.is_set() and time.monotonic() - began >= SHORT_REQUEST_S:
            raise unanswered
        wait([reply], timeout=0.1)
    return reply.result()


@contextmanager
def request_deadline(deadline: float, *, cancel=None, await_changes=False, closing=None):
    """Carry an operation's budget and cancellation through nested lookups and retries."""
    outer = _deadline.get()
    marker = _deadline.set(min(deadline, outer) if outer is not None else deadline)
    cancellation = _cancel.set(cancel if cancel is not None else _cancel.get())
    changes = _await_changes.set(await_changes or _await_changes.get())
    server = _closing.set(closing if closing is not None else _closing.get())
    try:
        yield
    finally:
        _closing.reset(server)
        _await_changes.reset(changes)
        _cancel.reset(cancellation)
        _deadline.reset(marker)


@contextmanager
def own_deadline(deadline: float):
    """A budget of its own for work that a shorter check started, such as a repair that takes minutes."""
    marker = _deadline.set(deadline)
    try:
        yield
    finally:
        _deadline.reset(marker)


def extend_deadline(seconds: float) -> None:
    """Give the present budget the time back that work with a budget of its own has taken."""
    if (deadline := _deadline.get()) is not None:
        _deadline.set(deadline + seconds)


def closing_server():
    return _closing.get()


def current_deadline() -> float | None:
    return _deadline.get()


# How long a call may queue behind an open circuit (Circuit._wait_open), apart from its request deadline:
# a turn start bounds its admission to its connect window, and a stream runs in its own reader thread,
# which carries no caller deadline and whose transport budget (minutes) must not shrink to this.
_admission_cancel = ContextVar("admission_cancel", default=None)
_admit: ContextVar[float | None] = ContextVar("circuit_admission", default=None)


def current_admission() -> float | None:
    return _admit.get()


@contextmanager
def stream_admission(deadline: float | None, *, cancel=None):
    """Bound how long calls in this context may queue behind an open circuit."""
    outer = current_admission()
    marker = _admit.set(min(outer, deadline) if outer is not None and deadline is not None else deadline or outer)
    cancellation = _admission_cancel.set(cancel or _admission_cancel.get())
    try:
        yield
    finally:
        _admit.reset(marker)
        _admission_cancel.reset(cancellation)


class RetryBudget:
    """A monotonic cutoff for the entire call, including retries and backoff."""

    def __init__(self, timeout: float, deadline: float | None) -> None:
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        for cutoff in (deadline, _deadline.get()):
            if cutoff is not None:
                self.deadline = min(self.deadline, cutoff)
        self.first: BridgeError | None = None

    def remaining(self, *, change=False) -> float:
        """The time for one request. `change`: a request that nobody may simply repeat."""
        cancel = _cancel.get()
        if cancel is not None and cancel.is_set():
            raise BridgeError("Request cancelled.", code="cancelled")
        left = self.deadline - time.monotonic()
        if left <= 0:
            if self.first:
                raise self.first
            error = BackendError("Upstream request timed out.", status_code=504)
            # Our own budget ran out before another attempt: no upstream answer was observed.
            error.local_deadline = True
            raise error
        # An in-flight synchronous request can only stop at its transport timeout.
        # Giving up a change early does not cancel it. It only hides what the service did.
        short = cancel is not None and not (change and _await_changes.get())
        return min(left, SHORT_REQUEST_S if short else self.timeout)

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


# Waits between two readings of a turn that no source could describe. The last value repeats
# until the budget of the caller ends.
RECOVERY_WAITS_S = (1, 2, 4, 8, 15, 30)


def recovery_wait(attempt, waits=RECOVERY_WAITS_S):
    return waits[min(attempt, len(waits) - 1)] * random.uniform(0.8, 1.2)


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


class LocalCancel(BridgeError):
    """Our own cancellation (an interrupt, a close or a finished turn closing its stream) ended the call.

    It says nothing about upstream: a circuit counts it neither as a fault nor as a success."""

    def __init__(self, message: str = "Closed locally.") -> None:
        super().__init__(message, code="cancelled")


# Local outcomes: our cancel (LocalCancel, a RetryBudget cancel), our own deadline (a startup or turn budget),
# and another circuit's refusal. None of them observed upstream.
_LOCAL_CODES = frozenset({"cancelled", "turn_timeout", "upstream_unavailable"})


def _ours(exc: BaseException) -> bool:
    """True when the call ended for a reason we caused (a worker stop raises CancelledError)."""
    return (
        isinstance(exc, CancelledError)
        or getattr(exc, "local_deadline", False) is True
        or isinstance(exc, BridgeError)
        and exc.code in _LOCAL_CODES
    )


# Seconds a circuit stays open after three consecutive faults, and the length of its half-open probe window.
OPEN_S = 10.0

_established: ContextVar = ContextVar("circuit_established", default=None)


def stream_established(*, healthy=False) -> None:
    """Release probe admission on headers. Credit the first valid event once."""
    if (settle := _established.get()) is not None:
        settle(healthy)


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
        self.fault_scope = None
        self.reserve_until = 0.0

    def _wait_open(self, left, kind):
        """Queue behind an open circuit or a half-open probe while the caller's budget allows it.

        The budget is the tighter of the request deadline and the admission bound (stream_admission)."""
        ends = [d for d in (_deadline.get(), _admit.get()) if d is not None]
        deadline = min(ends) if ends else None
        now = time.monotonic()
        if deadline is None or deadline - now <= left + 0.05:
            # A local refusal: nothing was sent. retry_after says when the circuit admits calls again.
            error = BridgeError(
                f"The {kind} circuit is open after repeated upstream errors. The bridge confirms nothing was sent. "
                f"Retry in {math.ceil(left)} s.",
                code="upstream_unavailable",
                details={"circuit": kind, "local": True},
            )
            error.retry_after = math.ceil(left)
            raise error
        # Short slices keep a cancelled caller from parking here; its next RPC budget check raises.
        self.changed.wait(min(left, 0.05))

    @contextmanager
    def call(self, home, kind, scope=None):
        with self.lock:
            while True:
                if any(signal is not None and signal.is_set() for signal in (_cancel.get(), _admission_cancel.get())):
                    raise BridgeError("Request cancelled. Start a new request to continue.", code="cancelled")
                left = self.until - time.monotonic()
                if left <= 0:
                    break
                # One independent operation may probe during an outage.
                # No retry is issued here and no two probes overlap.
                if scope and self.fault_scope and scope != self.fault_scope and time.monotonic() >= self.reserve_until:
                    break
                self._wait_open(left, kind)
            if self.until:
                self.reserve_until = time.monotonic() + OPEN_S
                self.generation += 1
                self.until = time.monotonic() + OPEN_S  # bounded half-open probe
            probe_until = self.until
            seq = self.fault_seq
            state = {"generation": self.generation}

        def settle(healthy):
            with self.lock:
                if self.generation != state["generation"]:
                    return
                if self.until:
                    self.until = 0
                    self.generation += 1
                    state["generation"] = self.generation
                    self._persist(home, kind)
                    self.changed.notify_all()
                state["headers"] = True
                if healthy and not state.get("healthy"):
                    if seq == self.fault_seq:
                        self.failures = 0
                    state["healthy"] = True

        local = fault = False
        marker = _established.set(settle)
        try:
            with request_deadline(probe_until) if probe_until else nullcontext():
                yield
        except Exception as exc:
            import httpx

            status = getattr(exc, "status_code", None)
            local = _ours(exc)
            fault = not local and (
                status in (408, 500, 502, 503, 504)
                or isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError))
                or isinstance(exc, BridgeError)
                and status is None
                and getattr(exc, "code", "") in {"asb_rpc_error", "backend_error"}
                and not getattr(exc, "rpc_code", None)
            )
            raise
        finally:
            try:
                _established.reset(marker)
            except ValueError:
                pass  # A stream generator finalized from another context; the variable dies with it.
            with self.lock:
                generation = state["generation"]
                if local:
                    # A call that ended for a reason of ours observed nothing: neither a fault nor a
                    # success. Its unsettled half-open probe is released so the next call probes.
                    if self.generation == generation and self.until:
                        self.generation += 1
                        self.until = 0
                        self._persist(home, kind)
                elif state.get("headers") and not fault:
                    pass  # EOF is not a second observation of health.
                elif self.generation == generation and not (fault and seq != self.fault_seq):
                    previous = self.until
                    if fault:
                        self.fault_seq += 1
                        self.fault_scope = scope if not self.failures or self.fault_scope == scope else None
                    self.failures = self.failures + 1 if fault else 0
                    self.until = time.monotonic() + OPEN_S if self.failures >= 3 else 0
                    if self.until or previous:
                        self.generation += 1
                    if previous or self.until:
                        self._persist(home, kind)
                self.changed.notify_all()

    def _persist(self, home, kind):
        if isinstance(home, Path):
            try:
                atomic_write_text(
                    home / ".dot_bridge" / f"circuit-{kind}.json",
                    json.dumps(time.time() + OPEN_S if self.until else 0),
                )
            except OSError:
                pass


def circuits(home):
    report = {}
    for kind in ("rest", "room", "asb", "attach", "download"):
        try:
            until = float(read_shared(home / ".dot_bridge" / f"circuit-{kind}.json"))
            left = math.ceil(until - time.time())
            if left > 0:
                report[kind] = {"state": "open", "retry_after": left}
        except (OSError, ValueError, OverflowError):
            pass
    return report


def _request_scope(group, args, kwargs):
    def arg(i, name):
        return args[i] if len(args) > i else kwargs.get(name)

    if group in ("asb", "attach"):
        payload = arg(1, "request") if group == "asb" else arg(2, "payload")
        if group == "attach" and isinstance(payload, dict):
            payload = payload.get("request", payload)
        identity = payload.get("threadId") if isinstance(payload, dict) else None
    elif group in ("room", "rest"):
        identity = arg(1, "path")
    else:
        identity = arg(0, "url")
    if isinstance(identity, str) and identity:
        return hashlib.sha256(identity.partition("?")[0].encode()).digest()
    return None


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
                    stack.enter_context(circuit.call(home, group, _request_scope(group, args, kwargs)))
                    entered.add(circuit)
                return fn(self, *args, **kwargs)
            with circuit.call(home, group, _request_scope(group, args, kwargs)):
                return fn(self, *args, **kwargs)

        @wraps(fn)
        def stream(self, *args, **kwargs):
            circuit = vars(self).setdefault("_circuit_" + kind, Circuit())
            try:
                with circuit.call(getattr(self.auth, "codex_home", None), kind, _request_scope(kind, args, kwargs)):
                    yield from fn(self, *args, **kwargs)
            except LocalCancel:
                return  # A stream we closed ends quietly, as a cancel seen between lines always did.

        return stream if kind == "attach" else call

    return decorate
