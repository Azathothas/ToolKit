# SPDX-License-Identifier: 0BSD
"""Durable provider receipts. File ownership spans admission through terminal publication."""

import hashlib
import json
import math
import re
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from filelock import FileLock, Timeout

from .errors import BridgeError
from .fileio import atomic_write_text

TTL = 3600
current_receipt = ContextVar("provider_receipt", default=None)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def request_identity(req, headers):
    hdr = {k.lower(): v.strip() for k, v in headers.items() if isinstance(v, str)}
    if key := req.submission_key or hdr.get("idempotency-key"):
        return "idempotency", key
    if turn := req.turn_id or hdr.get("x-codex-turn-id") or hdr.get("turn-id"):
        return "turn", turn
    for name in ("x-client-request-id", "x-request-id"):
        client = hdr.get(name)
        if client and client not in (
            hdr.get("thread-id"),
            hdr.get("session-id"),
            hdr.get("x-claude-code-session-id"),
            req.conv_id,
        ):
            return "request", client
    return None


def payload_digest(req, body, *, messages=None):
    from .provider_bridge import item_hash

    return _digest(
        [
            req.wire,
            req.model,
            req.effort,
            req.context_window,
            req.environment,
            req.cloud_alias,
            req.stream,
            req.artifacts,
            req.instructions,
            req.tools,
            req.tool_note,
            req.store,
            req.service_tier,
            req.previous_response_id,
            [item_hash(item) for item in req.items],
            {k: v for k, v in body.items() if k not in ("metadata", "request_id", "turn_id", "trace_id")},
            (messages.max_tokens, messages.stops, messages.thinking) if messages else None,
        ]
    )


def fingerprint(req, body, headers, principal, plane, *, account=None, messages=None):
    if req.wire not in ("responses", "messages", "chat") or plane != "worker":
        return None
    identity = request_identity(req, headers)
    if not identity:
        return None
    hdr = {k.lower(): v for k, v in headers.items()}
    return _digest(
        [
            principal,
            account or req.account_scope,
            plane,
            hdr.get("thread-id"),
            hdr.get("session-id"),
            hdr.get("x-claude-code-session-id"),
            req.conv_id,
            req.agent_name,
            req.lane,
            identity,
            payload_digest(req, body, messages=messages),
        ]
    )


@dataclass(frozen=True)
class Lookup:
    outcome: str = "unknown"
    status: str | None = None
    turn_id: str | None = field(default=None, repr=False)


def _page(asb, thread, limit, cursor=None):
    from .asb import ADMISSION_OUTCOMES, _scope_id

    page = asb.list_turns(thread, limit=limit, sort_direction="desc", **({"cursor": cursor} if cursor else {}))
    invalid = BridgeError("Turn history is incomplete. Run dot_bridge replay status.", code="upstream_unavailable")
    if not isinstance(page, dict):
        raise invalid
    data = page.get("data")
    rows = data.get("values") if isinstance(data, dict) else page.get("turns")
    if not isinstance(rows, list):
        raise invalid
    next_page = None
    for envelope in (page, data):
        if isinstance(envelope, dict):
            if _scope_id("thread", envelope) not in (None, thread):
                raise invalid
            cursor = envelope.get("nextCursor") or envelope.get("next_cursor")
            if cursor:
                if not isinstance(cursor, str) or next_page not in (None, cursor) or not rows:
                    raise invalid
                next_page = cursor
    page_turn = _scope_id("turn", page, data if isinstance(data, dict) else {})
    for row in rows:
        if not isinstance(row, dict) or _scope_id("thread", row) not in (None, thread):
            raise invalid
        turn = row.get("id")
        if page_turn not in (None, turn) or _scope_id("turn", row) not in (None, turn):
            raise invalid
        if (not isinstance(turn, str) or not turn) and (
            turn is not None or ADMISSION_OUTCOMES.get(row.get("admissionOutcome")) != "refused"
        ):
            raise invalid
    return rows, next_page


def recent_turns(session):
    """Capture the pre-dispatch frontier. An incomplete page cannot prove an empty history."""
    from .upstream import request_deadline

    with request_deadline(time.monotonic() + 5):
        rows, more = _page(session.pool.asb, session.thread_id, 2)
    # An explicit refusal has no turn. A follow-up on the same worker must skip it.
    turns = [row for row in rows if row.get("id")]
    if (more and (len(rows) < 2 or not turns)) or len({r["id"] for r in turns}) != len(turns):
        raise BridgeError("Turn history is incomplete. Run dot_bridge replay status.", code="upstream_unavailable")
    return turns


def _message_id(row, thread, turn):
    """Only inspect message identity metadata, never prompt or output text."""
    from .asb import _scope_id

    items = row.get("items") or []
    if isinstance(items, dict):
        items = items.get("values") or []
    identities = set()
    for item in [row, *items]:
        if not isinstance(item, dict):
            continue
        body = item.get("item", item)
        for source in (item, body, body.get("userMessage")):
            if not isinstance(source, dict):
                continue
            if _scope_id("thread", source) not in (None, thread) or _scope_id("turn", source) not in (None, turn):
                raise ValueError("Foreign message scope")
            for key in ("clientUserMessageId", "client_user_message_id"):
                if key in source:
                    if not isinstance(source[key], str) or not source[key]:
                        raise ValueError("Invalid message identity")
                    identities.add(source[key])
    if len(identities) > 1:
        raise ValueError("Conflicting message identities")
    return next(iter(identities), None)


def undispatched(saved):
    """Only the durable checkpoint before the dispatch hook proves local non-admission."""
    return (
        saved.get("state") == "submitting"
        and saved.get("phase") == "prepared"
        and not any(saved.get(field) for field in ("turn_id", "client_message_id", "submitted"))
    )


def _lookup(asb, thread, saved):
    from .asb import ADMISSION_OUTCOMES, scoped_items, turn_status_class

    pinned = saved.get("turn_id")
    message = saved.get("client_message_id")
    if not pinned and not message and "baseline" not in saved:
        return Lookup()
    baseline = saved.get("baseline")
    cursor = None
    seen = set()
    candidates = []
    for _ in range(20):
        rows, cursor = _page(asb, thread, 100, cursor)
        for row in rows:
            turn = row.get("id")
            if turn and turn in seen:
                return Lookup()
            seen.add(turn)
            if pinned:
                if turn == pinned:
                    if message and _message_id(row, thread, turn) not in (None, message):
                        return Lookup()
                    return Lookup("admitted", turn_status_class(row.get("status")), turn)
                continue
            if baseline and turn == baseline:
                cursor = None
                break
            candidates.append((row, _message_id(row, thread, turn)))
        if not cursor:
            break
    else:
        return Lookup()
    if pinned:
        return Lookup()
    matches = [r for r, identity in candidates if message and identity == message]
    if message and not any(r.get("id") for r in matches):
        # Look for contradictory admission evidence before accepting a refusal.
        # Never infer absence from a truncated search.
        stubs = [row for row, identity in candidates if not identity and row.get("id")]
        if len(stubs) > 8:
            return Lookup()
        for row in stubs:
            items = scoped_items(asb, thread, row["id"])
            if _message_id({"items": items}, thread, row["id"]) == message:
                matches.append(row)
    elif not message and "baseline" in saved and len(candidates) == 1 and (baseline is None or baseline in seen):
        # Legacy receipts predate the client message checkpoint. Require the same
        # worker generation and a single successor to the recorded frontier.
        row, identity = candidates[0]
        if not identity and row.get("id") and turn_status_class(row.get("status")):
            matches = [row]
    if len(matches) != 1:
        return Lookup()
    row = matches[0]
    status = turn_status_class(row.get("status"))
    if ADMISSION_OUTCOMES.get(row.get("admissionOutcome")) == "refused":
        if saved.get("phase") == "dispatching" and not row.get("id") and not row.get("status"):
            return Lookup("not_admitted")
        return Lookup()
    return Lookup("admitted", status, row["id"])


def lookup(asb, thread, saved):
    """A missing or truncated read is not proof that an upstream mutation failed."""
    from .upstream import request_deadline
    from .worker_plane import short_hash

    try:
        if not thread or short_hash(thread, 32) != saved.get("thread_hash"):
            return Lookup()
        with request_deadline(time.monotonic() + 5):
            return _lookup(asb, thread, saved)
    except Exception:
        return Lookup()


@contextmanager
def submitting(receipt):
    """Bind only the synchronous AddUserMessage dispatch to this claimed receipt."""
    token = current_receipt.set(receipt)
    try:
        yield
    finally:
        current_receipt.reset(token)


class Receipt:
    def __init__(self, path):
        self.path = path
        self.data = {}
        self.events = []
        self.disconnected = False
        self.response_id = None
        self.before_publish = None
        try:
            self.data = json.loads(path.read_text(encoding="utf8"))
            if not isinstance(self.data, dict) or "state" not in self.data:
                raise ValueError
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as exc:
            raise BridgeError(
                "Damaged turn receipt. Check the prior result before resubmitting.", code="invalid_binding"
            ) from exc

    def save(self, **data):
        self.data = data
        atomic_write_text(self.path, json.dumps(data, ensure_ascii=False), private=True)

    def rejected(self):
        self.path.unlink(missing_ok=True)
        self.data = {}

    def dispatch(self):
        message = str(uuid.uuid4())
        self.save(**(self.data | {"phase": "dispatching", "client_message_id": message}))
        return message

    def admitted(self, turn_id):
        self.save(**(self.data | {"phase": "admitted", "turn_id": turn_id}))

    def reference(self):
        # Backoff changes are not new submissions. All admission evidence remains versioned.
        stable = {k: v for k, v in self.data.items() if k not in ("checks", "reconcile_at", "first_seen")}
        return self.path.stem[:12] + "-" + _digest(stable)[:16]

    def delay(self):
        return max(0, min(60, math.ceil(self.data.get("reconcile_at", 0) - time.time())))

    def unresolved(self, *, schedule=True):
        delay = self.delay()
        if not delay and schedule:
            checks = min(6, self.data.get("checks", 0) + 1)
            delay = min(60, 2**checks)
            if "created_at" not in self.data and "first_seen" not in self.data:
                self.data["first_seen"] = self.path.stat().st_mtime
            self.save(**(self.data | dict(checks=checks, reconcile_at=time.time() + delay)))
        delay = delay or 1
        exc = BridgeError(
            f"Submission outcome unknown. Retry the same request after {delay} seconds to check again. "
            "Run dot_bridge replay status --codex-home HOME to inspect pending work. "
            f"Run dot_bridge replay resolve {self.reference()} --codex-home HOME to check for non-admission.",
            code="upstream_unavailable",
            details={"reconcile_after": delay},
        )
        exc.retry_after = delay
        return exc

    def publish(self, headers, result=None, *, output_items=None):
        if self.before_publish:
            self.before_publish()
        self.save(
            state="complete",
            headers=headers,
            result=result,
            events=self.events,
            response_id=self.response_id,
            output_items=output_items,
        )

    def response_items(self):
        """Read canonical delivered output from the private receipt for affinity recovery."""
        if self.data.get("output_items") is not None:
            return self.data["output_items"]
        result = self.data.get("result")
        if result is None:
            for kind, data in reversed(self.data.get("events", [])):
                if kind == "response.completed":
                    result = json.loads(data)["response"]
                    break
        return (result or {}).get("output")

    def send(self, fn, *args, **kwargs):
        if not self.disconnected:
            try:
                fn(*args, **kwargs)
            except OSError:
                self.disconnected = True

    def replay(self, handler):
        hdrs = {**self.data["headers"], "x-dot-bridge-replayed": "true"}
        if self.data["result"] is not None:
            handler._send_json(200, self.data["result"], hdrs)
        else:
            handler._start_sse(hdrs)
            for kind, data in self.data["events"]:
                handler._write_sse(data, event=kind)


@contextmanager
def claim(home, key, *, expire=True):
    if not key:
        yield None
        return
    from .analytics import _ensure_private_dir

    root = home / ".dot_bridge" / "replay"
    _ensure_private_dir(root)
    # Fixed lock stripes bound the number of persistent lock files.
    lock = FileLock(str(root / (key[:3] + ".lock")))
    try:
        lock.acquire(timeout=5)
    except Timeout as exc:
        raise BridgeError("Original request is still running. Retry shortly.", code="upstream_unavailable") from exc
    try:
        path = root / (key + ".json")
        if expire and int(key[:2], 16) < 4:
            for old in root.glob("*.json"):
                try:
                    if old.stat().st_mtime < time.time() - TTL:
                        with FileLock(str(root / (old.stem[:3] + ".lock")), timeout=0):
                            if old.stat().st_mtime < time.time() - TTL and Receipt(old).data.get("state") == "complete":
                                old.unlink()
                except (BridgeError, OSError, Timeout):
                    pass
        receipt = Receipt(path)
        if expire and receipt.data.get("state") == "complete" and path.stat().st_mtime < time.time() - TTL:
            receipt.rejected()
        yield receipt
    finally:
        lock.release()


class WorkerQueue:
    """FIFO for one bounded retry per refused admission, signalled on slot release."""

    def __init__(self):
        self.changed = threading.Condition()
        self.waiting = deque()
        self.epoch = 0

    def released(self):
        with self.changed:
            self.epoch += 1
            self.changed.notify_all()

    @contextmanager
    def slot(self, deadline, retry_after):
        ticket = object()
        with self.changed:
            self.waiting.append(ticket)
            epoch = self.epoch
            now = time.monotonic()
            earliest = now + max(0, retry_after or 0)
            probe = max(earliest, now + 0.5)
        try:
            with self.changed:
                while (now := time.monotonic()) < deadline:
                    due = earliest if self.epoch != epoch else probe
                    head = self.waiting[0] is ticket
                    if head and now >= due:
                        break
                    self.changed.wait(min(deadline, due if head else deadline) - now)
            yield now < deadline
        finally:
            with self.changed:
                self.waiting.remove(ticket)
                self.changed.notify_all()


def _operator_lookup(home, asb, saved):
    from .worker_plane import _parse_registry, short_hash

    if undispatched(saved):
        return Lookup("not_admitted")
    try:
        registry = home / ".dot_bridge" / "workers" / "registry.json"
        rows = _parse_registry(registry.read_text(encoding="utf8"))
        threads = {
            row["thread_id"]
            for row in rows.values()
            if row.get("generation") == saved.get("generation")
            and row.get("thread_id")
            and short_hash(row["thread_id"], 32) == saved.get("thread_hash")
        }
        if len(threads) == 1:
            return lookup(asb, threads.pop(), saved)
    except (BridgeError, OSError, ValueError, TypeError, KeyError):
        pass
    return Lookup()


def _pending_paths(home, prefix=""):
    for path in sorted((home / ".dot_bridge" / "replay").glob(prefix + "*.json")):
        if re.fullmatch("[a-f0-9]{64}", path.stem) and not path.is_symlink():
            yield path


def status(home, asb):
    """Return only redacted references and bounded, public evidence."""
    entries = []
    for path in _pending_paths(home):
        receipt = Receipt(path)
        saved = receipt.data
        if saved.get("state") not in ("submitting", "active"):
            continue
        try:
            created = saved.get("created_at") or saved.get("first_seen") or path.stat().st_mtime
        except FileNotFoundError:
            continue
        phase = saved.get("phase")
        if phase not in ("prepared", "dispatching", "admitted", "tool_delivery"):
            phase = saved["state"]
        result = _operator_lookup(home, asb, saved)
        entries.append(
            dict(
                ref=receipt.reference(),
                age_s=max(0, int(time.time() - created)),
                phase=phase,
                lookup=result.outcome,
                remote_status=result.status,
                reconcile_after=receipt.delay(),
            )
        )
    return {"pending": entries}


@contextmanager
def _verified_receipt(home, ref):
    if not re.fullmatch("[a-f0-9]{12}-[a-f0-9]{16}", ref):
        raise ValueError("Invalid reference. Run dot_bridge replay status.")
    matches = list(_pending_paths(home, ref[:12]))
    if len(matches) == 1:
        with claim(home, matches[0].stem, expire=False) as receipt:
            if receipt.data.get("state") == "submitting" and receipt.reference() == ref:
                yield receipt
                return
    raise ValueError("Submission missing, ambiguous, active or changed. Run dot_bridge replay status.")


def resolve(home, ref, asb=None, *, confirm_not_admitted=False):
    with _verified_receipt(home, ref) as receipt:
        result = _operator_lookup(home, asb, receipt.data)
        if result.outcome == "admitted" or receipt.data.get("phase") == "admitted":
            raise ValueError("The server admitted this turn. Retry the original request to recover it.")
        if result.outcome != "not_admitted" and not confirm_not_admitted:
            raise ValueError(
                "Admission remains unknown. Run dot_bridge replay status. "
                "Use --confirm-not-admitted only after independently verifying non-admission."
            )
        receipt.rejected()
        return {"cleared": True, "lookup": result.outcome}


if __name__ == "__main__":
    import sys

    from .cli import main

    raise SystemExit(main(["replay", *sys.argv[1:]]))
