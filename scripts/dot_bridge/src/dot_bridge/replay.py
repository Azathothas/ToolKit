# SPDX-License-Identifier: 0BSD
"""Durable provider receipts. File ownership spans admission through terminal publication."""

import hashlib
import json
import threading
import time
from collections import deque
from contextlib import contextmanager

from filelock import FileLock, Timeout

from .errors import BridgeError
from .fileio import atomic_write_text

TTL = 3600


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


def recent_turns(session):
    """Newest first. Never mistake an incomplete or foreign page for an empty history."""
    from .asb import _scope_id
    from .upstream import request_deadline

    with request_deadline(time.monotonic() + 5):
        page = session.pool.asb.list_turns(session.thread_id, limit=2, sort_direction="desc")
    if not isinstance(page, dict):
        raise BridgeError("Turn history unavailable.", code="upstream_unavailable")
    data = page.get("data")
    rows = data.get("values") if isinstance(data, dict) else page.get("turns")
    if (
        not isinstance(rows, list)
        or any(
            _scope_id("thread", source) not in (None, session.thread_id)
            or (len(rows) < 2 and (source.get("nextCursor") or source.get("next_cursor")))
            for source in (page, data)
            if isinstance(source, dict)
        )
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not row["id"]
            or _scope_id("thread", row) not in (None, session.thread_id)
            or _scope_id("turn", row) not in (None, row["id"])
            for row in rows
        )
        or len({row["id"] for row in rows}) != len(rows)
    ):
        raise BridgeError("Turn history unavailable.", code="upstream_unavailable")
    return rows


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

    def unresolved(self):
        ref = self.path.stem[:12] + "-" + _digest(self.data)[:16]
        exc = BridgeError(
            "Submission outcome unknown. Retry shortly. Only after verifying non-admission, run "
            f"python -m dot_bridge.replay resolve {ref} --codex-home HOME --confirm-not-admitted",
            code="upstream_unavailable",
        )
        exc.retry_after = 2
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
def claim(home, key):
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
        if int(key[:2], 16) < 4:
            for old in root.glob("*.json"):
                try:
                    if old.stat().st_mtime < time.time() - TTL:
                        with FileLock(str(root / (old.stem[:3] + ".lock")), timeout=0):
                            if old.stat().st_mtime < time.time() - TTL and Receipt(old).data.get("state") == "complete":
                                old.unlink()
                except (BridgeError, OSError, Timeout):
                    pass
        receipt = Receipt(path)
        if receipt.data.get("state") == "complete" and path.stat().st_mtime < time.time() - TTL:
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


def resolve(home, ref):
    """Operator has verified the absence of a mutation. Compare again under the claim lock."""
    import re

    if not re.fullmatch("[a-f0-9]{12}-[a-f0-9]{16}", ref):
        raise ValueError("Invalid receipt reference.")
    prefix, version = ref.split("-")
    matches = list((home / ".dot_bridge" / "replay").glob(prefix + "*.json"))
    if len(matches) == 1:
        with claim(home, matches[0].stem) as receipt:
            if receipt.data.get("state") == "submitting" and _digest(receipt.data)[:16] == version:
                receipt.rejected()
                return
    raise ValueError("Missing, ambiguous or changed submission. Nothing cleared.")


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Clear one independently verified unadmitted submission.")
    parser.add_argument("action", choices=["resolve"])
    parser.add_argument("ref")
    parser.add_argument("--codex-home", type=Path, required=True)
    parser.add_argument("--confirm-not-admitted", action="store_true", required=True)
    args = parser.parse_args()
    try:
        resolve(args.codex_home, args.ref)
    except ValueError as error:
        parser.error(str(error))
