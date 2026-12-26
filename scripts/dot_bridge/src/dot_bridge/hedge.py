# SPDX-License-Identifier: 0BSD
"""One optional, same-member race before an HTTP response has been committed."""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import queue
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from filelock import FileLock

from .analytics import (
    AnalyticsLedger,
    _digest,
    _ensure_private_dir,
    client_family,
    current_client,
    current_conversation,
)
from .asb import TERMINAL_TURN_STATES
from .errors import BridgeError, PolicyRefusal
from .fileio import atomic_write_bytes, atomic_write_text
from .provider_bridge import Out, item_hash, worker_timeout_message
from .responses import _image_reference
from .worker_plane import worker_timings

log = logging.getLogger(__name__)
WINDOW = dt.timedelta(minutes=20)
OVERLOAD = frozenset({"overloaded", "server_overloaded", "server_busy", "worker_overloaded"})
_POLL = 0.1
_KEY = re.compile(r"gw1:(?:[0-9a-f]{40}|(?:one|hedge):[0-9a-f]{32})")
_JOURNAL = "hedge-cleanup"
MARKER_TTL = 7 * 86400
MARKER_LIMIT = 4096
_FILTER_BYTES = 128 * 1024


def _bits(path):
    # Four independent portions of the existing SHA-256 digest index the overflow filter.
    for offset in range(0, 64, 16):
        yield divmod(int(path.name[offset : offset + 16], 16) % (8 * _FILTER_BYTES), 8)


def _recent(path, cutoff):
    try:
        return path.stat().st_mtime > cutoff
    except FileNotFoundError:
        return False


class RefusalHistory:
    """Remember service decisions without storing prompts or service text."""

    def __init__(self, home, principal, req, unsaved, *, project=None, attachments=None):
        self.root = home / ".dot_bridge" / "hedge-refusals"
        self.principal = principal
        self.req = req
        self.unsaved = unsaved
        self.project = project
        self.attachments = attachments

    @cached_property
    def exact(self):
        work = [
            self.principal,
            self.project,
            self.attachments,
            self.req.previous_response_id,
            self.req.instructions,
            self.req.tools,
            self.req.tool_note,
            [item_hash(item) for item in self.req.items],
        ]
        return self.root / _digest("refused-work", json.dumps(work, sort_keys=True))

    @cached_property
    def paths(self):
        keys = [("request", [item_hash(item) for item in self.req.items])]
        if self.req.conv_id:
            keys.append(("conversation", self.req.conv_id))
        return [self.root / _digest("hedge-refusal", json.dumps([self.principal, kind, value])) for kind, value in keys]

    def _possible(self, paths, now):
        if self.unsaved.get(self.root, 0) > now - MARKER_TTL:
            return True
        epoch = int(now // MARKER_TTL)
        for period in (epoch, epoch - 1):
            path = self.root / f"overflow-{period}"
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                continue
            if len(data) != _FILTER_BYTES or any(all(data[i] & (1 << bit) for i, bit in _bits(p)) for p in paths):
                return True
        return False

    def known(self):
        now = time.time()
        try:
            return any(_recent(p, now - MARKER_TTL) for p in self.paths) or self._possible(self.paths, now)
        except OSError:
            return True

    def check_request(self):
        now = time.time()
        try:
            if _recent(self.exact, now - MARKER_TTL):
                raise PolicyRefusal(replayed=True)
            if not self._possible([self.exact], now):
                return
        except OSError:
            pass
        # A compacted or unreadable marker can withhold a repeat but cannot establish a service reason.
        raise BridgeError("Cannot verify the prior decision. Check the original result.", code="conversation_conflict")

    def remember(self):
        try:
            _ensure_private_dir(self.root)
            with FileLock(str(self.root.with_suffix(".lock")), mode=0o600):
                for path in [self.exact, *self.paths]:
                    path.touch(mode=0o600)
                self._prune()
        except OSError:
            self.unsaved[self.root] = time.time()
            log.warning("Cannot persist a refusal marker")

    def _prune(self):
        now = time.time()
        epoch = int(now // MARKER_TTL)
        recent = []
        for path in self.root.iterdir():
            if re.fullmatch(r"[a-f0-9]{64}", path.name):
                stamp = path.stat().st_mtime
                if stamp > now - MARKER_TTL:
                    recent.append((stamp, path))
                else:
                    path.unlink()
            elif re.fullmatch(r"overflow-[0-9]+", path.name) and (
                path.name not in (f"overflow-{epoch}", f"overflow-{epoch - 1}") or not _recent(path, now - MARKER_TTL)
            ):
                path.unlink()
        if len(recent) <= MARKER_LIMIT:
            return
        excess = sorted(recent)[:-MARKER_LIMIT]
        overflow = self.root / f"overflow-{epoch}"
        try:
            bits = bytearray(overflow.read_bytes())
        except FileNotFoundError:
            bits = bytearray(_FILTER_BYTES)
        if len(bits) != _FILTER_BYTES:
            raise OSError("Invalid overflow filter")
        for _, path in excess:
            for index, bit in _bits(path):
                bits[index] |= 1 << bit
        # Publish the fallback first so concurrent lookups and process death cannot reopen evicted keys.
        atomic_write_bytes(overflow, bits, private=True)
        for _, path in excess:
            path.unlink()


def degraded(ledger: AnalyticsLedger, account: str, seconds: float, *, now: dt.datetime | None = None) -> bool:
    """One recent slow first output or typed overload. Never infer health from prose or quota."""
    if not account or seconds <= 0 or not math.isfinite(seconds):
        return False
    now = now or dt.datetime.now(dt.UTC)
    lower = now - WINDOW
    member = _digest("account", account)
    for row in reversed(ledger.read_records(since=lower.isoformat())):
        if row.get("account") != member or row.get("plane") not in ("worker", "dot_worker"):
            continue
        if row.get("probe") or row.get("status") == "started" or row.get("environment") not in (None, "none"):
            continue
        try:
            stamp = dt.datetime.fromisoformat(row["ts"])
            if not lower < stamp <= now:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        delay = row.get("first_output_ms")
        if (type(delay) is int and delay >= seconds * 1000) or str(row.get("error_code")) in OVERLOAD:
            return True
    return False


def _eligible(ex) -> bool:
    req = ex.req
    return (
        getattr(ex, "fresh", False) is True
        and ex.mode == "new_turn"
        and ex.route == "dot_worker"
        and ex.session.isolation == "isolated"
        and ex.environment.mode == "none"
        and not (req.tools or req.previous_response_id or req.helper or req.cloud_alias or req.submission_key)
        and not getattr(ex.binding, "refused_input", None)
        and not ex.binding.calls
        and not ex.session.tool_meta
        and bool(req.items)
        and all(
            item.get("type") == "message" and item.get("role") in ("user", "system", "developer") for item in req.items
        )
        and callable(getattr(ex, "open_spare", None))
        and callable(getattr(ex, "adopt_spare", None))
    )


def _receipt(account, key, binding):
    if not _KEY.fullmatch(key) or type(binding["generation"]) is not int:
        raise ValueError("Invalid worker identity")
    if not re.fullmatch("[a-f0-9]{32}", binding["thread_hash"]):
        raise ValueError("Invalid thread digest")
    return {
        "account": _digest("account", account),
        "key": key,
        "binding": {k: binding[k] for k in ("generation", "thread_hash")},
    }


def _path(ledger, receipt):
    name = _digest("cleanup", json.dumps(receipt, sort_keys=True))
    return ledger.state_dir / _JOURNAL / f"{name}.json"


def _archive(ledger, account, ex):
    # Journal the intent before either RPC. The worker registry also retains
    # unfinished leases for ordinary orphan GC if this process dies earlier.
    key = ex.session.key
    binding = ex.session.binding()
    path = None
    try:
        receipt = _receipt(account, key, binding)
        path = _path(ledger, receipt)
        _ensure_private_dir(path.parent)
        if not atomic_write_text(path, json.dumps(receipt), private=True):
            log.warning("Could not verify hedge cleanup receipt permissions")
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("Could not write hedge cleanup receipt")
    if ex.handle.status not in TERMINAL_TURN_STATES:
        try:
            ex.handle.interrupt()
        except Exception:
            log.warning("Hedge interrupt failed, attempting archive")
    result = ex.state.pool.release(key, binding=binding)
    if result.get("remote_archive") in ("confirmed", "not_needed"):
        if path is not None:
            path.unlink(missing_ok=True)
        return result["remote_archive"]
    return "failed"


def retry_cleanup(ledger: AnalyticsLedger, worker_pool, *, account: str) -> int:
    """Retry only our member's abandoned generations. Never retry an unguarded release."""
    if not account:
        return 0
    done = 0
    for path in (ledger.state_dir / _JOURNAL).glob("*.json"):
        try:
            if path.is_symlink() or path.stat().st_size > 1024:
                continue
            row = json.loads(path.read_text(encoding="utf-8"))
            receipt = _receipt(account, row["key"], row["binding"])
            if receipt != row or _path(ledger, receipt) != path:
                continue
            try:
                result = worker_pool.release(row["key"], binding=row["binding"])
                if result.get("remote_archive") not in ("confirmed", "not_needed"):
                    continue
            except BridgeError as exc:
                if exc.code != "worker_lost":  # Generation replaced. Never release its successor.
                    raise
            path.unlink(missing_ok=True)
            done += 1
        except Exception:
            log.warning("Hedge cleanup remains pending")
    return done


@dataclass
class _Branch:
    ex: Any
    started: float
    name: str
    attempt_id: str
    first_ms: int | None = None
    error: BridgeError | None = None
    # A single-event handoff prevents read-ahead while the writer is stalled.
    output: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=1))
    stop: threading.Event = field(default_factory=threading.Event)
    resume: threading.Event = field(default_factory=threading.Event)
    archived: threading.Event = field(default_factory=threading.Event)


def _meaningful(event: Out) -> bool:
    if event.kind == "image_generation":
        _image_reference(event.item or {})
        return True
    return event.kind in ("text", "reasoning", "summary") and bool(event.text)


def _fields(branch, *, account, pool, winner):
    ex = branch.ex
    first = getattr(ex.handle, "first_output_ms", None)
    timings = getattr(ex, "timings", {})
    first = timings.get("first_output_ms", branch.first_ms if branch.first_ms is not None else first)
    return dict(
        account=account,
        pool=pool,
        surface=ex.req.wire,
        logical_request_id=ex.response_id,
        attempt_id=branch.attempt_id,
        reason=branch.name,
        winner=winner,
        diagnostics=dict(timings),
        first_output_ms=first,
        first_event_ms=getattr(ex.handle, "first_event_ms", None),
    )


def attempt_fields(ex) -> dict:
    """Extra kwargs for the caller's single HTTP terminal write."""
    if isinstance(ex, _Race):
        return _fields(ex.selected, account=ex.account, pool=ex.pool, winner=True) | ex.origin
    return {}


def queue_headers(timings: dict[str, int]) -> dict[str, str]:
    waited = timings.get("fork_queue_ms", 0)
    if waited <= 0:
        return {}
    return {"x-dot-bridge-queue": "fork_slot", "x-dot-bridge-fork-queue-ms": str(waited)}


def race_headers(ex) -> dict[str, str]:
    if isinstance(ex, _Race) and (ex.spare is not None or getattr(ex.primary.ex, "spare_submitted", False) is True):
        return {"x-dot-bridge-hedged": "1"}
    return {}


def prepare(
    ex,
    *,
    ledger: AnalyticsLedger,
    profile: str,
    account: str | None = None,
    pool: str | None = None,
    seconds: float = 0,
    started: float,
    deadline: float,
    disconnected=None,
    retry: bool = False,
    attempt_id: str = "primary",
    reason: str = "primary",
    client: str | None = None,
    client_home=None,
    history=None,
):
    """Wrap an admitted exchange. Disabled and healthy requests retain normal priming."""
    member = account if account and account != profile else ""
    enabled = False
    if not retry and reason == "primary" and 0 < seconds < math.inf and time.monotonic() + seconds < deadline:
        try:
            enabled = _eligible(ex) and not (history and history.known()) and degraded(ledger, member, seconds)
        except Exception:
            log.warning("Could not establish hedge eligibility")
    if retry and reason == "primary":
        reason = "retry"
        if attempt_id == "primary" and getattr(ex, "mode", None) not in ("resume", "continue"):
            attempt_id = "retry"
    primary = _Branch(ex, started, reason, attempt_id)
    race = _Race(primary, ledger, profile, member, pool, seconds if enabled else 0, deadline, disconnected)
    race.history = history
    race.origin = dict(
        client=client_family(client) if client is not None else current_client(),
        client_home=client_home,
        conv=current_conversation(),
    )
    return race


class _Race:
    """The HTTP thread alone selects and publishes. Readers offer one event each."""

    def __init__(self, primary, ledger, profile, account, pool, seconds, deadline, disconnected):
        self.ledger, self.profile, self.account, self.pool = ledger, profile, account, pool
        self.seconds, self.deadline, self.disconnected = seconds, deadline, disconnected
        self.primary = self.selected = primary
        self.start_spare = time.monotonic() + seconds
        self.spare: _Branch | None = None
        self.spare_timings: dict[str, int] | None = None
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.ready = queue.Queue()
        self.cleanup: list[threading.Thread] = []
        self.history = None
        self.refusal = None
        self.readers = {}
        self.error = None
        self.closed = False
        self.committed = False
        self.gone = False
        self.selection = None
        self.header_deadline = math.inf

    def __getattr__(self, name):
        return getattr(self.selected.ex, name)

    def _spawn(self, target, *args):
        thread = threading.Thread(target=target, args=args, name="dot-hedge", daemon=True)
        thread.start()
        return thread

    def _refuse(self, error, source):
        """Latch the first service decision even when it arrives on a retired reader."""
        with self.lock:
            if self.refusal is not None:
                return
            self.refusal = error
            self.cancel.set()
            for branch in (self.primary, self.spare):
                if branch is not None:
                    branch.stop.set()
            peer = self.spare if source is self.primary else self.primary
        self.ready.put(None)
        if peer is not None and peer.ex.handle.status not in TERMINAL_TURN_STATES:
            # Interrupt independently of the HTTP writer, which may be waiting on a slow client.
            try:
                peer.ex.handle.interrupt()
            except Exception:
                log.warning("Hedge interrupt failed, attempting archive")
        if self.history:
            self.history.remember()

    def _handle_refusal(self, branch, event=None):
        handle = getattr(branch.ex, "handle", None)
        if getattr(handle, "error_code", None) != PolicyRefusal.code and event is None:
            return
        cause = getattr(handle, "upstream_error", None)
        if not isinstance(cause, PolicyRefusal):
            message = (event and event.message) or getattr(handle, "error_message", "") or ""
            cause = PolicyRefusal(message.removeprefix(PolicyRefusal.message).removeprefix(" Service reason: "))
        self._refuse(cause, branch)

    def _read(self, branch):
        """Report validated output, a terminal, or a typed failure before commitment."""
        first = True
        try:
            for event in branch.ex.stream(_POLL):
                if event.kind == "end" and event.code == PolicyRefusal.code:
                    self._handle_refusal(branch, event)
                    return
                if branch.stop.is_set():
                    return
                if first:
                    if event.kind in ("keepalive", "progress"):
                        continue
                    if event.kind in ("text", "reasoning", "summary") and not event.text:
                        continue
                    if _meaningful(event):
                        branch.first_ms = max(0, int((time.monotonic() - branch.started) * 1000))
                    elif event.kind == "end":
                        if event.status != "completed":
                            branch.error = branch.ex.early_failure() or BridgeError(
                                event.message or "Worker failed before output.", code=event.code or "worker_failed"
                            )
                    else:
                        raise BridgeError("Unexpected output on a tool-free worker.", code="worker_failed")
                    branch.output.put_nowait(event)
                    self.ready.put(branch)
                    first = False
                    # Don't consume more events (including usage) until the HTTP writer takes ownership.
                    while not branch.stop.is_set() and not branch.resume.wait(_POLL):
                        pass
                else:
                    self._put(branch, event)
                if event.kind == "end" or branch.stop.is_set():
                    return
            raise BridgeError("Worker stream ended without a terminal.", code="stream_lost")
        except Exception as exc:
            error = exc if isinstance(exc, BridgeError) else BridgeError("Worker stream lost.", code="stream_lost")
            if error.code == PolicyRefusal.code:
                self._refuse(error, branch)
                return
            if first:
                branch.error = error
                self.ready.put(branch)
            else:
                self._put(branch, Out("end", status="failed", code=error.code, message=str(error)))
        finally:
            # Interrupt is asynchronous. The retired worker can still receive a refusal while
            # its archive is pending, including while the HTTP writer is blocked on a client.
            while branch.stop.is_set() and not (self.closed or self.refusal):
                if branch.ex.handle.status in TERMINAL_TURN_STATES or branch.archived.wait(_POLL):
                    self._handle_refusal(branch)
                    break

    def _put(self, branch, event):
        while not branch.stop.is_set():
            try:
                branch.output.put(event, timeout=_POLL)
                return
            except queue.Full:
                pass

    def _open(self):
        primary = self.primary.ex
        key = "gw1:hedge:" + secrets.token_hex(16)
        started = time.monotonic()
        try:
            self._handle_refusal(self.primary)
            if (
                self.cancel.is_set()
                or started >= self.deadline
                or self.primary.first_ms is not None
                or self.history
                and self.history.known()
            ):
                self.ready.put(None)
                return
            with worker_timings() as timings:
                self.spare_timings = timings
                # Admission may acquire a lease before the service refuses the submission.
                # Notify the other worker before releasing that lease, even if release stalls.
                primary.on_spare_refusal = lambda error: self._refuse(error, None)
                primary.prior_hedge_refusal = self.history.known if self.history else None
                try:
                    ex = primary.open_spare(key, deadline=self.deadline, cancel=self.cancel)
                finally:
                    primary.on_spare_refusal = primary.prior_hedge_refusal = None
        except Exception as exc:
            if isinstance(exc, BridgeError) and exc.code == PolicyRefusal.code:
                self._refuse(exc, None)
                return
            self.ready.put(None)
            if isinstance(exc, BridgeError):
                self._record_refusal(exc, started)
            return
        # Never operate on a lease from another member, a reused primary
        # or a key other than the unique one we reserved.
        if (
            ex is None
            or ex.state.pool is not primary.state.pool
            or ex.session.key != key
            or ex.session is primary.session
        ):
            self.ready.put(None)
            return
        ex.timings = timings
        ex.response_id = primary.response_id
        spare = _Branch(ex, started, "hedge", "hedge")
        # A late lease and commitment must agree who owns disposal.
        with self.lock:
            late = self.committed
            self.spare = spare
        self._handle_refusal(spare)
        if late:
            self._discard(spare)
            return
        if ex.route != "dot_worker" or ex.session.isolation != "isolated" or ex.environment.mode != "none":
            self.ready.put(None)
            return
        self._read(spare)

    def _record_refusal(self, error, started):
        try:
            ex = self.primary.ex
            self.ledger.record_turn(
                profile=self.profile,
                account=self.account,
                pool=self.pool,
                **self.origin,
                surface=ex.req.wire,
                plane=ex.route,
                model=ex.req.model,
                response_id=ex.response_id,
                attempt_id="hedge",
                reason="hedge",
                diagnostics=dict(self.spare_timings or {}),
                winner=False,
                status="refused",
                error_code=error.code,
                wall_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception:
            log.warning("Could not record spare refusal")

    def _discard(self, branch, loser=True):
        ex = branch.ex
        elapsed = int((time.monotonic() - branch.started) * 1000)
        try:
            archive = _archive(self.ledger, self.account, ex)
        except Exception:
            archive = "failed"
        finally:
            branch.archived.set()
            self._handle_refusal(branch)
        if archive == "failed":
            log.warning("Hedge archive pending")
        if not loser:
            return
        try:
            # The losing stream may have stopped before the final usage signal.
            incomplete = False
            try:
                context = getattr(getattr(ex.handle, "_driver", None), "context_report", None)
                report = context() if context else {}
            except Exception:
                report = {}
                incomplete = True
            usage = report.get("cumulative") or getattr(ex, "response_usage", None) or getattr(ex.handle, "usage", {})
            if usage and report.get("usage_partial"):
                usage = dict(usage, usage_partial=True)
            try:
                fields = ex.log_fields()
            except Exception:
                # A transferred primary can lack final diagnostics. Its measured
                # counters still belong to this physical attempt.
                fields = {}
                incomplete = True
            status = ex.final_status or ex.handle.status
            fields_for_attempt = _fields(branch, account=self.account, pool=self.pool, winner=False)
            fields_for_attempt["diagnostics"]["remote_archive"] = archive
            self.ledger.record_turn(
                profile=self.profile,
                plane=ex.route,
                model=fields.get("effective_model") or ex.req.model,
                effort=fields.get("confirmed_effort")
                if fields.get("confirmed_effort") not in (None, "unconfirmed")
                else ex.req.effort,
                response_id=ex.response_id,
                environment="none",
                status="failed" if branch.error else status if status in TERMINAL_TURN_STATES else "interrupted",
                error_code=branch.error.code
                if branch.error
                else ex.error_code or getattr(ex.handle, "error_code", None),
                wall_ms=elapsed,
                turn_ms=elapsed,
                model_calls=report.get("requests") or ex.model_calls or None,
                model_ms=ex.model_ms,
                usage=usage,
                metadata_incomplete=incomplete,
                **self.origin,
                **fields_for_attempt,
            )
        except Exception:
            log.warning("Could not record discarded hedge attempt")

    def _commit(self, branch):
        with self.lock:
            if self.committed:
                return
            self.committed = True
            self.selected = branch
            if branch is self.primary:
                self.cancel.set()
                loser = self.spare
            else:
                loser = self.primary
        if loser is not None:
            loser.stop.set()
            self.cleanup.append(self._spawn(self._discard, loser))

    def _check(self):
        for branch in (self.primary, self.spare):
            if branch is not None:
                self._handle_refusal(branch)
        if self.refusal is not None:
            raise self.refusal
        receipt = getattr(self.primary.ex.req, "receipt", None)
        if getattr(receipt, "disconnected", False) or (self.disconnected and self.disconnected()):
            self.gone = True
            raise ConnectionAbortedError
        if time.monotonic() >= self.deadline:
            raise BridgeError(worker_timeout_message(self.deadline - self.primary.started), code="turn_timeout")

    def _choose(self):
        start_spare = self.start_spare
        self.readers["primary"] = self._spawn(self._read, self.primary)
        self.cleanup.append(self.readers["primary"])
        launched = False
        waiting = 1
        ended = []
        while waiting:
            self._check()
            now = time.monotonic()
            timeout = min(_POLL, self.deadline - now, self.header_deadline - now)
            if not launched:
                timeout = min(timeout, start_spare - now)
            try:
                branch = self.ready.get(timeout=max(0, timeout))
            except queue.Empty:
                if not launched and time.monotonic() >= start_spare:
                    self._check()
                    launched = True
                    waiting += 1
                    self.readers["hedge"] = self._spawn(self._open)
                    self.cleanup.append(self.readers["hedge"])
                yield Out("keepalive")
                continue
            self._check()
            waiting -= 1
            if branch is not None:
                if branch.first_ms is not None:
                    return branch
                ended.append(branch)

        # No meaningful output. Preserve a real empty success, then a specific
        # error over a generic stream failure. Prefer primary on ties.
        def rank(b):
            return (
                b.error is None,
                b.error and b.error.code not in ("stream_lost", "worker_failed", "interrupted"),
                b is self.primary,
            )

        return max(ended, key=rank)

    def prime(self, wait_s):
        if not self.seconds:
            return self.primary.ex.prime(wait_s)
        # The same selector continues after headers. Only the HTTP writer adopts the winner.
        self.selection = self._select()
        if getattr(self.primary.ex.req, "stream", False):
            self.header_deadline = time.monotonic() + wait_s
        while time.monotonic() < self.header_deadline:
            if next(self.selection, None) is None:
                break
        self.header_deadline = math.inf

    def _select(self):
        try:
            branch = yield from self._choose()
            self._check()
            if branch is not self.primary and branch.error is None:
                self.primary.ex.adopt_spare(branch.ex)
            self._commit(self.primary if branch.error else branch)
            self.error = branch.error
        except BridgeError as exc:
            # An admission error can carry a precise retry delay. A silent
            # second branch reaching the shared deadline must not erase it.
            self.error = self.primary.error or exc if exc.code == "turn_timeout" else exc
        finally:
            self._commit(self.primary)
        if self.error:
            self.selected.ex.error_code = self.error.code
            self.selected.ex.final_status = "timeout" if self.error.code == "turn_timeout" else "failed"

    def early_failure(self):
        if self.seconds:
            for branch in (self.primary, self.spare):
                if branch is not None:
                    self._handle_refusal(branch)
        if self.refusal:
            self.selected.ex.error_code = self.refusal.code
            self.selected.ex.final_status = "failed"
            return self.refusal
        return self.error if self.seconds else self.selected.ex.early_failure()

    def headers(self):
        if self.seconds and not self.committed:
            # Either isolated worker can win. No generation or confirmed settings are known yet.
            common = {"x-dot-bridge-route", "x-dot-bridge-billing", "x-dot-bridge-environment"}
            return {k: v for k, v in self.primary.ex.headers().items() if k in common} | {
                "x-dot-bridge-hedged": "1",
                "x-dot-bridge-confirmed-effort": "unconfirmed",
            }
        return {
            **self.selected.ex.headers(),
            **race_headers(self),
            **queue_headers(getattr(self.selected.ex, "timings", {})),
        }

    def stream(self, keepalive_s):
        branch = self.selected
        if not self.seconds:
            for event in branch.ex.stream(keepalive_s):
                if branch.first_ms is None and _meaningful(event):
                    branch.first_ms = max(0, int((time.monotonic() - branch.started) * 1000))
                yield event
            return
        yield from self.selection
        if self.error:
            yield Out("end", status="failed", code=self.error.code, message=str(self.error))
            return
        branch = self.selected
        last = time.monotonic()
        while True:
            try:
                self._check()
                event = branch.output.get(timeout=max(0, min(_POLL, self.deadline - time.monotonic())))
                if event.kind == "end":
                    # A cancelled admission or reader can still have a service decision in flight.
                    peer = self.readers.get("hedge" if branch is self.primary else "primary")
                    while peer and peer.is_alive():
                        self._check()
                        peer.join(_POLL)
                self._check()
            except queue.Empty:
                if time.monotonic() - last >= keepalive_s:
                    last = time.monotonic()
                    yield Out("keepalive")
                continue
            except BridgeError as exc:
                self.error = exc
                event = Out("end", status="failed", code=exc.code, message=str(exc))
            branch.resume.set()
            if event.kind == "keepalive" and time.monotonic() - last < keepalive_s:
                continue
            last = time.monotonic()
            if event.kind == "end" and event.status == "failed":
                branch.ex.error_code = event.code
                branch.ex.final_status = "timeout" if event.code == "turn_timeout" else "failed"
            yield event
            if event.kind == "end":
                return

    def close(self, *, client_gone=False):
        if self.closed:
            return
        self.closed = True
        client_gone = client_gone or self.gone
        branch = self.selected
        branch.stop.set()
        if self.seconds:
            self._commit(branch)
            if client_gone or self.refusal or self.error or self.selected.ex.final_status is None:
                self.cleanup.append(self._spawn(self._discard, branch, False))
        try:
            if self.refusal:
                branch.ex.error_code, branch.ex.final_status = self.refusal.code, "failed"
            branch.ex.close(client_gone=client_gone and not self.refusal)
        finally:
            # Cleanup can outlive a short HTTP deadline. Its guarded receipt
            # remains retryable if the process exits while the RPC is pending.
            until = min(self.deadline, time.monotonic() + 1)
            for thread in self.cleanup:
                thread.join(timeout=max(0, until - time.monotonic()))
