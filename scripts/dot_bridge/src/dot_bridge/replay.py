# SPDX-License-Identifier: 0BSD
"""Durable Responses receipts. File ownership spans admission through terminal publication."""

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


def fingerprint(req, body, headers, principal, plane):
    if req.wire != "responses" or plane != "worker":
        return None
    thread = headers.get("thread-id")
    session = headers.get("session-id")
    client = headers.get("x-client-request-id") or headers.get("x-request-id")
    turn = req.turn_id or headers.get("x-codex-turn-id") or headers.get("turn-id")
    # Codex 0.177.4 sends the thread id as x-client-request-id even on new turns.
    if not (turn or req.submission_key or (client and client not in (thread, session, req.conv_id))):
        return None
    identity = [
        principal,
        plane,
        thread,
        session,
        client,
        req.conv_id,
        turn,
        req.submission_key,
        req.agent_name,
        req.lane,
        req.model,
        req.effort,
        req.context_window,
        req.environment,
        req.cloud_alias,
        body.get("prompt_cache_key"),
        body,
    ]
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Receipt:
    def __init__(self, path):
        self.path = path
        self.data = {}
        self.events = []
        self.disconnected = False
        self.response_id = None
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

    def publish(self, headers, result=None, *, output_items=None):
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
