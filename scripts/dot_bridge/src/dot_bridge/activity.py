# SPDX-License-Identifier: 0BSD
"""Session-local event sequencing, previews and delivery cursors."""

import json
import re
import threading
import time
import uuid
from collections import deque

from .errors import redact_text


def preview(value, limit=100):
    text = redact_text(" ".join(redact_text(value).split()))
    text = re.sub(r"[\w-]{24,}", "[redacted]", text)
    return "".join(c for c in text if c.isprintable())[:limit]


def _checkpoint(text):
    """Expose only typed checkpoint fields from a complete command result."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    counts = {
        k: data[k] for k in ("step", "count", "bytes", "total") if type(data.get(k)) is int and 0 <= data[k] < 2**63
    }
    if not counts:
        return None
    for key in ("sha256", "digest", "hash", "chain"):
        value = data.get(key)
        if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{64}", value):
            counts[key] = value
    return counts


class Changes:
    """One clock per MCP session. Never take team.lock from a publisher."""

    def __init__(self):
        self.condition = threading.Condition()
        self.sequence = 0

    def wake(self):
        with self.condition:
            self.sequence += 1
            self.condition.notify_all()

    def wait(self, observed, timeout):
        with self.condition:
            self.condition.wait_for(lambda: self.sequence != observed, timeout)


class LiveActivity:
    def __init__(self, changes):
        self.changes = changes
        self.events = deque(maxlen=64)
        self.evicted = {}
        self.evicted_count = {}
        self.prefix = {}
        self.seen = {}
        self.starts = {}
        self.tokens = {}
        self.first = {}
        # Monotonic time of each running member's last upstream event (its turn's admission at first).
        self.last = {}
        self.awaiting_first = set()
        # One service check per silence: helper -> (its last event, the check's report).
        self.checks = {}

    def add(self, helper, kind, text):
        if not text:
            return
        key = helper, kind
        with self.changes.condition:
            now = time.monotonic()
            if kind == "event":
                # Any upstream event: only the idle clock moves; nothing is queued or woken.
                if helper in self.last:
                    self.last[helper] = now
                    self.awaiting_first.discard(helper)
                return
            if kind == "status":
                if text == "running":
                    self.last[helper] = now
                    self.awaiting_first.add(helper)
                elif text != "starting":
                    self.last.pop(helper, None)
                    self.awaiting_first.discard(helper)
            if kind == "status" and text == "starting":
                self.starts[helper] = now
                self.first[helper] = self.changes.sequence + 1
                self.tokens.pop(helper, None)
                for field in ("summary", "output"):
                    self.prefix.pop((helper, field), None)
            if kind in ("summary", "output"):
                previous = self.prefix.get(key, "")
                # Never retain a suffix without the context identifying credentials.
                text = previous + text if previous is not None and len(previous) + len(text) <= 512 else None
                self.prefix[key] = text
                if self.events and self.events[-1]["name"] == helper and self.events[-1]["kind"] == kind:
                    self.events.pop()
            if kind == "usage":
                self.tokens[helper] = text
            self.changes.wake()
            event = dict(
                cursor=self.changes.sequence,
                name=helper,
                kind=kind,
                elapsed_s=int(now - self.starts.get(helper, now)),
                message=preview(text) if text and len(text) <= 512 else "active",
            )
            if helper in self.tokens:
                event["tokens"] = int(self.tokens[helper])
            if kind == "result" and len(text) <= 512 and (checkpoint := _checkpoint(text)):
                event["checkpoint"] = checkpoint
            if kind in ("output", "summary", "result"):
                event["chars"] = len(text) if text is not None else None
                if text and 100 < len(text) <= 512:
                    event["message"] = "\u2026" + preview(text, 512)[-99:]
            if kind == "tool":
                event["operation"] = preview(text.split()[0], 40) if text.strip() else "tool"
            if len(self.events) == self.events.maxlen:
                old = self.events[0]
                name = old["name"]
                self.evicted.setdefault(name, deque(maxlen=1024)).append(old["cursor"])
                self.evicted_count[name] = self.evicted_count.get(name, 0) + 1
            self.events.append(event)

    def liveness(self):
        """Report complete stream silence without declaring a slow turn dead."""
        with self.changes.condition:
            idle = self.idle()
            return idle, {h for h in self.awaiting_first if idle[h] >= 60}

    def idle(self, helpers=None):
        """Whole seconds since each running member's last upstream event."""
        now = time.monotonic()
        with self.changes.condition:
            return {h: int(now - t) for h, t in self.last.items() if helpers is None or h in helpers}

    def read(self, cursor, helpers, *, include_gaps=False):
        with self.changes.condition:
            gaps = []
            if include_gaps:
                for name, history in self.evicted.items():
                    if helpers and name not in helpers:
                        continue
                    start = cursor if cursor is not None else self.seen.get(name, 0)
                    if start >= history[-1]:
                        continue
                    # Session sequence numbers also include other workers and registry changes.
                    count = self.evicted_count[name] if start == 0 else sum(n > start for n in history)
                    gap = dict(
                        name=name,
                        kind="gap",
                        cursor=history[-1],
                        dropped=count,
                        from_cursor=start,
                        message="Activity buffer filled. Call worker_result for the final answer.",
                        elapsed_s=0,
                    )
                    if 0 < start < history[0] and self.evicted_count[name] > len(history):
                        gap["lower_bound"] = True
                    gaps.append(gap)
            return gaps + [
                e
                for e in self.events
                if (not helpers or e["name"] in helpers)
                and e["cursor"] > (cursor if cursor is not None else self.seen.get(e["name"], 0))
            ]

    def commit(self, event):
        name = event["name"]
        with self.changes.condition:
            self.seen[name] = max(self.seen.get(name, 0), event["cursor"])

    def since(self, cursor, helpers):
        events = self.read(cursor, helpers)
        lines = {}
        for e in events:
            if e["cursor"] < self.first.get(e["name"], 0):
                continue
            lines.setdefault(e["name"], {})[e["kind"]] = e["message"][:64]
        messages = []
        for name, parts in lines.items():
            last = next(e for e in reversed(events) if e["name"] == name)
            detail = " | ".join(f"{k} {v}" for k, v in parts.items() if k != "usage")
            tokens = f", {last['tokens']} tok" if "tokens" in last else ""
            messages.append(f"{name} {detail or 'usage'} ({last['elapsed_s']}s{tokens})")
        return events[-1]["cursor"] if events else cursor, messages


class Steering:
    """Per helper and turn. Retirement fences dispatch before a successor can start."""

    def __init__(self):
        self.lock = threading.Lock()
        self.handle = None
        self.boundary = threading.Event()
        # A steer reached the service, or may have. A second submission of the prompt would lose it.
        self.delivered = False

    def bind(self, handle):
        with self.lock:
            self.handle = handle

    def send(self, text):
        from .asb import ADMISSION_OUTCOMES, _check_receipt, _scope_id

        with self.lock:
            handle = self.handle
            if handle is None or handle.status in ("completed", "failed", "interrupted"):
                return "ended"
            session = handle.session
            fields = {}
            delivered, self.delivered = self.delivered, True
            try:
                epoch = handle._driver.instruction_epoch
                fields = session._turn_fields()
                message_id = str(uuid.uuid4())
                reply = session.pool.asb.add_user_message(
                    session.thread_id,
                    text,
                    client_user_message_id=message_id,
                    mode="steer",
                    model=session.requested["model"],
                    effort=session.requested.get("effort"),
                    deadline=time.monotonic() + 10,
                    **fields,
                )
                _check_receipt(reply, message_id, session.thread_id)
                admission = ADMISSION_OUTCOMES.get(str(reply.get("admissionOutcome")))
                if admission == "refused":
                    self.delivered = delivered
                    return "refused"
                if admission == "steered" and _scope_id("turn", reply) == handle.turn_id and handle.turn_id:
                    if "developer_instructions" in fields:
                        handle.note_instruction_steer(fields["developer_instructions"], accepted=True, epoch=epoch)
                    return "steered"
            except Exception as exc:
                if getattr(exc, "code", None) in ("rpc_unavailable", "admission_refused", "admission_rejected"):
                    self.delivered = delivered
                    return "refused"
                # A lost response may follow admission. Never replay on uncertainty.
            if "developer_instructions" in fields:
                handle.note_instruction_steer(fields["developer_instructions"], accepted=False, epoch=epoch)
            return "unconfirmed"
