# SPDX-License-Identifier: 0BSD
"""Durable provider receipts. File ownership spans admission through terminal publication."""

import errno
import hashlib
import json
import logging
import math
import re
import sys
import socket
import ssl
import threading
import time
import uuid
import weakref
from pathlib import Path
from functools import cache
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from filelock import Timeout

from .profile_locks import FileLock
from .errors import AsbRpcError, BridgeError, PolicyRefusal, ThreadNotFoundError
from .fileio import atomic_write_text, read_shared, settled

TTL = 3600
PENDING_TTL = 24 * 3600
MAX_CHECKS = 3
IDENTITY_BATCH = 32
MANUAL_ACTION = "Check the original turn and tool results. Start a new conversation only after you verify the outcome."
MAX_UNCERTAIN_S = 20
MAX_OUTAGE_S = 15 * 60
OUTAGE_RETRY_S = 4
OUTAGE_HEARTBEAT_S = 15
# After an outage outlived its window, one new lookup per interval may still settle the receipt.
RECHECK_S = 60
JOIN_IDLE_S = 60
PRIOR_WAIT_S = 8
# `ended`: the service proves that the turn no longer runs, but not how it ended.
TERMINAL_STATUSES = frozenset({"completed", "interrupted", "failed", "ended"})
_CLOCK_FIELDS = ("checks", "first_seen", "outage_started", "outage_seconds", "blocked_until")
READER_GRACE_S = 12
# Tunnels usually return within 13 seconds, a disconnected machine within three minutes.
READER_TIMEOUT_S = 5 * 60
# One write to a client that does not read may take this long. Then the gateway closes that connection.
STREAM_WRITE_S = 20.0
SILENCE_S = 45
POLL_S = 1
HEARTBEAT_S = 10
CIRCUIT_WAIT_S = 20
OWNER_WAIT_S = 5
GUARD_WAIT_S = 5
current_receipt = ContextVar("provider_receipt", default=None)


@cache
def _boot_id():
    if sys.platform == "win32":
        # SystemBootEnvironmentInformation starts with the boot session GUID.
        import ctypes

        data = ctypes.create_string_buffer(32)
        if ctypes.windll.ntdll.NtQuerySystemInformation(90, data, len(data), None) == 0:
            return uuid.UUID(bytes_le=data.raw[:16]).hex
    elif sys.platform.startswith("linux"):
        with suppress(OSError, ValueError):
            return uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()).hex
    # Without boot evidence, trust monotonic values only within this process.
    return uuid.uuid4().hex


def wait_clock(since, stamp, clock):
    """Return elapsed time and the anchor a successor on this boot can reuse."""
    boot, mono = _boot_id(), clock.monotonic()
    if stamp is not None and (
        not isinstance(stamp, dict)
        or not isinstance(stamp.get("boot"), str)
        or not isinstance(stamp.get("renewed"), bool)
        or any(
            not isinstance(stamp.get(k), (int, float)) or not math.isfinite(stamp[k]) for k in ("since", "mono", "wall")
        )
    ):
        raise BridgeError("Damaged wait clock. Check the original result.", code="invalid_binding")
    if stamp and stamp["since"] == since and stamp["boot"] == boot:
        return max(0, mono - stamp["mono"]), stamp
    now = clock.time()
    renewed = False
    elapsed = max(0, now - since)
    if stamp and stamp["since"] == since:
        renewed = stamp["renewed"]
        elapsed = now - stamp["wall"]
        if abs(elapsed) > MAX_OUTAGE_S:
            elapsed = MAX_OUTAGE_S if renewed else 0
            renewed = True
        else:
            elapsed = max(0, elapsed)
    return elapsed, dict(since=since, wall=now - elapsed, boot=boot, mono=mono - elapsed, renewed=renewed)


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


def fingerprint(req, body, headers, principal, plane, *, account=None, messages=None, live=False):
    if req.wire not in ("responses", "messages", "chat") or plane not in ("worker", "subagent"):
        return None
    identity = request_identity(req, headers)
    if not identity and live and req.conv_id and req.conv_source == "header":
        # Only concurrent requests in the same explicit conversation may share an unkeyed hedge.
        identity = ("live", req.conv_id)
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
    """What one lookup learnt about a submission.

    `admitted`, `not_admitted` and `no_successor` are proof. `incomplete` can continue on the next call.
    `unreachable` (no connection) and `unanswered` (the service answered UNKNOWN) say nothing about the
    turn. `unknown` means that a readable history did not settle it."""

    outcome: str = "unknown"
    status: str | None = None
    turn_id: str | None = field(default=None, repr=False)


# For a stop of an earlier turn: one look, and the stop with the look after it. The service can need two seconds to
# list two turns. Shorter limits never see a turn that ended long ago, and its conversation stays closed.
STOP_LOOK_S, STOP_S = 5, 8

# The longest wait between two looks at a list of turns that is not complete.
FRONTIER_RETRY_S = 60


def _frontier_error(delay=2):
    message = "Turn history is incomplete. The gateway sent nothing. "
    exc = BridgeError(
        message + (f"Retry the same request after {delay} seconds." if delay else "Start a new conversation."),
        code="upstream_unavailable" if delay else "conversation_conflict",
        details={"operator_action": "Check upstream ListTurns for incomplete history.", "frontier": True},
    )
    exc.retry_after = delay
    exc.before_dispatch = True
    return exc


def _page(asb, thread, limit, cursor=None):
    from .asb import ADMISSION_OUTCOMES, _scope_id

    page = asb.list_turns(thread, limit=limit, sort_direction="desc", **({"cursor": cursor} if cursor else {}))
    invalid = _frontier_error()
    if not isinstance(page, dict):
        raise invalid
    data = page.get("data")
    rows = data.get("values") if isinstance(data, dict) else page.get("turns")
    # The service leaves an empty list out. Measured: exactly this page for a thread that never got a turn.
    invalid.unlisted = not cursor and page == {"data": {}}
    if not isinstance(rows, list):
        raise invalid
    next_page = None
    for envelope in (page, data):
        if isinstance(envelope, dict):
            if _scope_id("thread", envelope) not in (None, thread):
                raise invalid
            for key in ("nextCursor", "next_cursor"):
                if key in envelope:
                    cursor = envelope[key]
                    if not isinstance(cursor, str) or next_page not in (None, cursor) or (cursor and not rows):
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
    """Capture the pre-dispatch frontier. An incomplete page cannot prove an empty history.

    None: the page of a thread without any turn. The caller knows whether that can be true."""
    from .upstream import request_deadline

    try:
        with request_deadline(time.monotonic() + 5):
            rows, more = _page(session.pool.asb, session.thread_id, 2)
    except BridgeError as exc:
        if getattr(exc, "unlisted", False):
            return None
        raise
    # An explicit refusal has no turn. A follow-up on the same worker must skip it.
    turns = [row for row in rows if row.get("id")]
    if (more and (len(rows) < 2 or not turns)) or len({r["id"] for r in turns}) != len(turns):
        raise _frontier_error()
    return turns


def _message_ids(row, thread, turn):
    """Only inspect message identity metadata, never prompt or output text."""
    from .asb import _scope_id

    items = row.get("items") or []
    if isinstance(items, dict):
        if _scope_id("thread", items) not in (None, thread) or _scope_id("turn", items) not in (None, turn):
            raise ValueError("Foreign item collection scope")
        items = items.get("values") or []
    identities = set()
    for item in [row, *items]:
        if not isinstance(item, dict):
            continue
        body = item.get("item", item)
        aliases = set()
        users = (body.get("userMessage"), body.get("user_message"))
        if body.get("type") in ("userMessage", "user_message"):
            users = (*users, body)
        for source in (item, body, *users):
            if not isinstance(source, dict):
                continue
            if _scope_id("thread", source) not in (None, thread) or _scope_id("turn", source) not in (None, turn):
                raise ValueError("Foreign message scope")
            keys = ("clientUserMessageId", "client_user_message_id")
            if any(source is user for user in users):
                keys += ("clientId", "client_id")
            for key in keys:
                if key in source:
                    if not isinstance(source[key], str) or not source[key]:
                        raise ValueError("Invalid message identity")
                    aliases.add(source[key])
        if len(aliases) > 1:
            raise ValueError("Conflicting message identities")
        identities.update(aliases)
    return identities


def undispatched(saved):
    """Only the durable checkpoint before the dispatch hook proves local non-admission."""
    if saved.get("state") == "frontier":
        return True
    return (
        saved.get("state") == "submitting"
        and saved.get("phase") == "prepared"
        and not any(saved.get(field) for field in ("turn_id", "client_message_id", "submitted"))
    )


def _matched_status(row):
    from .asb import _policy_refusal, turn_status_class

    status = turn_status_class(row.get("status"))
    if refusal := _policy_refusal(row.get("error")):
        raise refusal
    return status


def _find_message(asb, thread, saved):
    """Search all candidates before publishing a match. Resume by page and row, without saving item text."""
    from .asb import ADMISSION_OUTCOMES, scoped_items
    from .result_recovery import partial_view

    message = saved["client_message_id"]
    baseline = saved.get("baseline")
    rows, more = _page(asb, thread, 100)
    head = _digest([thread, message, baseline, rows, more])
    scan = saved.get("identity_scan", {})
    if scan.get("head") != head:
        scan = dict(head=head, cursor=None, offset=0, seen=[], match=None)
    saved["identity_scan"] = scan
    seen = set(scan["seen"])
    remaining = IDENTITY_BATCH
    reached_baseline = False
    for _ in range(20):
        if scan["cursor"]:
            rows, more = _page(asb, thread, 100, scan["cursor"])
        # A changed page invalidates both the saved offset and any provisional match.
        page = _digest([rows, more])
        if scan.get("page", page) != page:
            saved.pop("identity_scan")
            return Lookup("incomplete")
        scan["page"] = page
        for row in rows[scan["offset"] :]:
            turn = row.get("id")
            if baseline and turn == baseline:
                reached_baseline = True
                more = None
                break
            stamp = _digest(turn)[:32]
            if turn and stamp in seen:
                saved.pop("identity_scan")
                return Lookup()
            ids = _message_ids(row, thread, turn)
            if turn and message not in ids and (not ids or partial_view(row)):
                if not remaining:
                    return Lookup("incomplete")
                remaining -= 1
                items = scoped_items(asb, thread, turn)
                ids.update(_message_ids({"items": items}, thread, turn))
            if message in ids:
                if scan["match"]:
                    saved.pop("identity_scan")
                    return Lookup()
                status = _matched_status(row)
                refused = ADMISSION_OUTCOMES.get(row.get("admissionOutcome")) == "refused"
                if refused:
                    if saved.get("phase") != "dispatching" or turn or row.get("status"):
                        saved.pop("identity_scan")
                        return Lookup()
                    scan["match"] = ["not_admitted", None, None]
                else:
                    scan["match"] = ["admitted", status, turn]
            scan["seen"].append(stamp)
            seen.add(stamp)
            scan["offset"] += 1
        if not more:
            saved.pop("identity_scan")
            if not seen and "baseline" in saved and (not baseline or reached_baseline):
                return Lookup("no_successor")
            return Lookup(*scan["match"]) if scan["match"] else Lookup()
        cursor_stamp = _digest(["cursor", more])[:32]
        if cursor_stamp in seen:
            saved.pop("identity_scan")
            return Lookup()
        seen.add(cursor_stamp)
        scan["seen"].append(cursor_stamp)
        scan.update(cursor=more, offset=0)
        scan.pop("page")
    return Lookup("incomplete")


def _lookup(asb, thread, saved, *, owner=False):
    from .asb import ADMISSION_OUTCOMES, scoped_items, turn_status_class
    from .result_recovery import partial_view

    pinned = saved.get("turn_id")
    message = saved.get("client_message_id")
    if message and not pinned:
        return _find_message(asb, thread, saved)
    if not pinned and "baseline" not in saved:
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
                    ids = _message_ids(row, thread, turn)
                    if message and message not in ids and partial_view(row):
                        ids.update(_message_ids({"items": scoped_items(asb, thread, turn)}, thread, turn))
                    if message and ids and message not in ids:
                        return Lookup()
                    return Lookup("admitted", _matched_status(row), turn)
                continue
            if baseline and turn == baseline:
                cursor = None
                break
            candidates.append((row, _message_ids(row, thread, turn)))
        if not cursor:
            break
    else:
        return Lookup("incomplete")
    if pinned:
        # A pooled receipt can outlive the worker and its ListTurns entry.
        # Only items scoped to this turn or idleAfterTurnId can prove its end.
        if owner:
            return _pinned(asb, thread, pinned) or Lookup("unlisted")
        if saved.get("pooled") and not saved.get("safe"):
            found = _pinned(asb, thread, pinned)
            if found and (found.status in TERMINAL_STATUSES or found.outcome == "incomplete"):
                return found
        return Lookup()
    matches = []
    if "baseline" in saved and len(candidates) == 1 and (baseline is None or baseline in seen):
        # Legacy receipts predate the client message checkpoint. Require the same
        # worker generation and a single successor to the recorded frontier.
        row, identity = candidates[0]
        if not identity and row.get("id") and turn_status_class(row.get("status")):
            matches = [row]
    if not candidates and "baseline" in saved and (baseline is None or baseline in seen):
        # Absence at a complete frontier is evidence for isolation, never proof of non-admission.
        return Lookup("no_successor")
    if len(matches) != 1:
        return Lookup()
    row = matches[0]
    status = _matched_status(row)
    if ADMISSION_OUTCOMES.get(row.get("admissionOutcome")) == "refused":
        if saved.get("phase") == "dispatching" and not row.get("id") and not row.get("status"):
            return Lookup("not_admitted")
        return Lookup()
    return Lookup("admitted", status, row["id"])


def lookup_message(asb, thread, message_id):
    """Allow a short delay for a queued message to appear. Never resubmit from here."""
    from .upstream import current_deadline, request_deadline

    receipt = current_receipt.get()
    saved = (
        receipt.data
        if receipt and receipt.data.get("client_message_id") == message_id
        else {"client_message_id": message_id}
    )
    result = Lookup()
    try:
        end = min(time.monotonic() + 5, current_deadline() or float("inf"))
        with request_deadline(end):
            for delay in (0, 0.1, 0.3):
                if time.monotonic() + delay >= end:
                    break
                if delay:
                    time.sleep(delay)
                result = _lookup(asb, thread, saved)
                if result.outcome == "admitted":
                    return result
    except PolicyRefusal:
        raise
    except Exception:
        return Lookup("incomplete")
    return result


def transport_failure(exc):
    """A failed connection is different from a reply with ambiguous evidence."""
    for _ in range(8):
        if isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError)):
            return True
        if isinstance(exc, OSError) and exc.errno in (
            errno.ENETUNREACH,
            errno.EHOSTUNREACH,
            errno.ENETDOWN,
            errno.ETIMEDOUT,
        ):
            return True
        if isinstance(exc, BridgeError):
            if exc.code == PolicyRefusal.code or exc.details.get("turn_failed"):
                return False  # The service answered. Only the turn failed.
            if exc.code == "timeout" or (exc.details.get("circuit") and exc.details.get("local")):
                return True
            # ASB retry budgets can re-raise the first disconnected read without its httpx cause.
            if (
                exc.code == "asb_rpc_error"
                and getattr(exc, "status_code", None) is None
                and getattr(exc, "rpc_code", None) is None
            ):
                return True
            if getattr(exc, "status_code", None) in (408, 504) or str(getattr(exc, "rpc_code", "")) in (
                "4",
                "14",
                "DEADLINE_EXCEEDED",
                "UNAVAILABLE",
            ):
                return True
        if exc.__cause__ is None:
            break
        exc = exc.__cause__
    return False


def _unanswered(exc):
    """The service replied, but with no usable status: UNKNOWN, INTERNAL or a bare HTTP 5xx."""
    from .asb import _uncertain_limit
    from .errors import AsbRpcError

    exc = _uncertain_limit(exc)
    if type(exc) is not AsbRpcError or transport_failure(exc):
        return False
    rpc = exc.rpc_code
    return str(rpc).upper() in ("2", "UNKNOWN", "13", "INTERNAL") or (rpc is None and (exc.status_code or 0) >= 500)


def _pinned(asb, thread, turn):
    """The state of a known turn from the sources beside ListTurns."""
    from .asb import AnswerUnreadableError, recover_without_turns

    try:
        found = recover_without_turns(asb, thread, turn)
    except PolicyRefusal:
        raise
    except AnswerUnreadableError as exc:
        if transport_failure(exc):
            raise
        if exc.__cause__ is not None:
            # An idle state cannot tell whether the items we failed to read contain a final answer.
            return Lookup("incomplete")
        return Lookup("admitted", "ended", turn)
    except Exception:
        return None
    return found and Lookup("admitted", "in_progress" if found[0] == "running" else found[0], turn)


def lookup(asb, thread, saved, *, owner=False):
    """A missing or truncated read is not proof that an upstream mutation failed."""
    from .upstream import request_deadline
    from .worker_plane import short_hash

    try:
        if not thread or short_hash(thread, 32) != saved.get("thread_hash"):
            return Lookup()
        with request_deadline(time.monotonic() + 5):
            try:
                return _lookup(asb, thread, saved, owner=True) if owner else _lookup(asb, thread, saved)
            except ThreadNotFoundError:
                return Lookup("missing") if owner else Lookup()
            except BridgeError as exc:
                if not _unanswered(exc):
                    raise
                turn = saved.get("turn_id")
                return (turn and _pinned(asb, thread, turn)) or Lookup("unanswered")
    except ValueError:
        saved.pop("identity_scan", None)
        return Lookup()
    except Exception as exc:
        if getattr(exc, "code", None) == "cyber_policy":
            raise
        if transport_failure(exc):
            return Lookup("unreachable")
        return Lookup("incomplete") if "identity_scan" in saved else Lookup()


def interrupt_and_lookup(asb, thread, saved):
    """An interrupt can race the end of the turn. Only its scoped status proves the end."""
    try:
        asb.interrupt_turn(thread, turn_id=saved["turn_id"])
    except AsbRpcError as exc:
        if isinstance(exc, PolicyRefusal) or str(exc.rpc_code).upper() not in ("9", "FAILED_PRECONDITION"):
            raise
    return lookup(asb, thread, saved)


@contextmanager
def submitting(receipt):
    """Bind only the synchronous AddUserMessage dispatch to this claimed receipt."""
    token = current_receipt.set(receipt)
    try:
        yield
    finally:
        current_receipt.reset(token)


def _require(condition):
    if not condition:
        raise ValueError("Invalid stream sequence")


def _check_chat(events, identity, items):
    from .provider_bridge import chat_to_responses

    text, calls = [], []
    finished = False
    for i, (name, data) in enumerate(events):
        chunk = json.loads(data)
        _require(name is None and chunk["id"] == identity and chunk["object"] == "chat.completion.chunk")
        if finished:
            _require(i == len(events) - 1 and chunk["choices"] == [] and "usage" in chunk)
            continue
        [choice] = chunk["choices"]
        delta = choice["delta"]
        _require(choice["index"] == 0 and isinstance(delta, dict))
        if choice["finish_reason"] is not None:
            _require(not delta and choice["finish_reason"] == ("tool_calls" if calls else "stop"))
            finished = True
            continue
        _require(delta.get("role") == ("assistant" if not i else None))
        if "content" in delta:
            text.append(delta["content"])
        else:
            [call] = delta["tool_calls"]
            _require(call["index"] == len(calls))
            calls.append(call)
    _require(finished)
    message = dict(role="assistant", content="".join(text), tool_calls=calls)
    _require(chat_to_responses({"messages": [message], "model": chunk["model"]})["input"] == items)


def _check_messages(frames, identity, items):
    from .anthropic import _call_id

    start = frames[0]
    _require(start["type"] == "message_start" and start["message"]["id"] == "msg_" + identity.removeprefix("msg_"))
    _require(frames[-2]["type"] == "message_delta")
    reason = frames[-2]["delta"]["stop_reason"]
    _require(reason in ("max_tokens", "stop_sequence", "end_turn", "tool_use"))
    blocks = iter(f for f in frames[1:-2] if f["type"] != "ping")
    text, calls = [], []
    for index, frame in enumerate(blocks):
        _require(frame["type"] == "content_block_start" and frame["index"] == index)
        block = frame["content_block"]
        kind = block["type"]
        field = {"text": "text", "thinking": "thinking", "tool_use": "partial_json"}[kind]
        parts = []
        frame = next(blocks)
        while frame["type"] == "content_block_delta" and frame["delta"]["type"] != "signature_delta":
            _require(
                frame["index"] == index
                and frame["delta"]["type"] == ("input_json" if kind == "tool_use" else kind) + "_delta"
            )
            parts.append(frame["delta"][field])
            frame = next(blocks)
        _require(parts and frame["index"] == index)
        if kind == "thinking":
            _require(frame["type"] == "content_block_delta" and frame["delta"]["signature"])
            frame = next(blocks)
        elif kind == "text":
            text.append("".join(parts))
        else:
            calls.append((_call_id(block["id"]), block["name"], "".join(parts)))
        _require(frame["type"] == "content_block_stop" and frame["index"] == index)
    _require(text == [p["text"] for item in items if item["type"] == "message" for p in item["content"]])
    _require(calls == [(i["call_id"], i["name"], i["arguments"]) for i in items if i["type"] == "function_call"])
    _require(bool(calls) == (reason == "tool_use"))


def _check_responses(frames, identity):
    _require(frames[0]["type"] == "response.created" and frames[1]["type"] == "response.in_progress")
    _require(frames[-1]["type"] == "response.completed")
    result = frames[-1]["response"]
    _require(result["id"] == identity and result["status"] == "completed")
    for n, frame in enumerate(frames):
        _require(frame["sequence_number"] == n)

    def content():
        for frame in frames[:-1]:
            if frame["type"] in ("response.created", "response.in_progress"):
                _require(frame["type"] != "response.created" or frame is frames[0])
                _require(frame["response"]["id"] == identity and frame["response"]["status"] == "in_progress")
            else:
                yield frame

    events = iter(content())
    for index, item in enumerate(result["output"]):

        def take(kind, *, boundary=False, index=index, item=item):
            frame = next(events)
            _require(frame["type"] == "response." + kind and frame["output_index"] == index)
            _require((frame["item"]["id"] if boundary else frame["item_id"]) == item["id"])
            return frame

        kind = item["type"]
        _require(take("output_item.added", boundary=True)["item"]["type"] == kind)
        if kind in ("message", "reasoning"):
            part, field, delta = (
                ("content_part", "content", "output_text")
                if kind == "message"
                else ("reasoning_summary_part", "summary", "reasoning_summary_text")
            )
            take(part + ".added")
            pieces = []
            while True:
                frame = next(events)
                _require(frame["item_id"] == item["id"] and frame["output_index"] == index)
                if frame["type"] == "response." + delta + ".done":
                    break
                _require(frame["type"] == "response." + delta + ".delta")
                pieces.append(frame["delta"])
            _require(pieces and "".join(pieces) == frame["text"] == item[field][0]["text"])
            _require(take(part + ".done")["part"] == item[field][0])
        else:
            field = {"function_call": "arguments", "custom_tool_call": "input"}[kind]
            _require(
                take(kind + "_" + field + ".delta")["delta"] == take(kind + "_" + field + ".done")[field] == item[field]
            )
        _require(take("output_item.done", boundary=True)["item"] == item)
    _require(next(events, None) is None)


def text_format(req, messages):
    """Only the options needed to render recovered text. The prompt and credentials stay out."""
    fmt = dict(wire=req.wire, model=req.model, stream=req.stream)
    if req.wire == "chat":
        fmt.update(artifacts=req.artifacts, include_usage=req.include_usage)
    if req.wire == "messages":
        fmt.update(
            max_tokens=messages.max_tokens,
            stops=messages.stops,
            input_tokens=messages.count_tokens()["input_tokens"],
            tool_choice=messages.body["tool_choice"],
        )
    return fmt


def _completed_fields(identity, headers, events, result, items):
    return dict(
        state="complete",
        response_id=identity,
        headers=headers,
        result=result,
        events=events,
        event_count=len(events),
        event_digest=_digest(events),
        output_items=items,
    )


def _render_text(identity, text, fmt):
    from . import anthropic
    from .provider_bridge import Out, chat_to_responses
    from .responses import ChatEncoder, ResponsesEncoder

    model = fmt["model"]
    if fmt["wire"] == "messages":
        # Only text is projected. No reasoning block is signed and no tool call is synthesized.
        body = dict(model=model, tool_choice=fmt["tool_choice"], tools=[], parallel_tool_calls=False)
        request = anthropic.MessagesRequest(
            body, {}, fmt["max_tokens"], tuple(fmt["stops"]), False, b"", fmt["input_tokens"]
        )
        enc = anthropic.MessagesEncoder(request, identity, reasoning=False)
        events = [
            (e["type"], json.dumps(e)) for e in enc.events([Out("text", text=text), Out("end", status="completed")])
        ]
        if enc.error:
            raise BridgeError(
                "Recovered text could not satisfy the original message request. Check the original result.",
                code="conversation_conflict",
            )
        items, result = enc.output_items, enc.message
    elif fmt["wire"] == "responses":
        enc = ResponsesEncoder(identity, model, reasoning=False)
        frames = [(kind, {"response": enc.base()}) for kind in ("response.created", "response.in_progress")]
        frames.extend(enc.text("answer", text))
        final, result = enc.completed({})
        result["usage"] = None
        events = [
            (kind, json.dumps({"type": kind, "sequence_number": i, **frame}))
            for i, (kind, frame) in enumerate(frames + final)
        ]
        items = enc.output
    else:
        enc = ChatEncoder(identity, model, artifacts=fmt["artifacts"])
        chunks = enc.text(text) + enc.finish({}, include_usage=fmt["include_usage"])
        result = enc.result({})
        result["usage"] = None
        items = chat_to_responses({"messages": [result["choices"][0]["message"]], "model": model})["input"]
        events = [(None, json.dumps(chunk)) for chunk in chunks] + [(None, "[DONE]")]
    return _completed_fields(identity, {}, events if fmt["stream"] else [], None if fmt["stream"] else result, items)


def verified_locator(row):
    """Return the saved locator if its checksum and worker identity still match."""
    from .worker_plane import short_hash

    record = row.get("uncertain_dispatch")
    if isinstance(record, dict):
        ref, saved = record.get("receipt"), record.get("submission")
        if (
            isinstance(ref, str)
            and re.fullmatch("[0-9a-f]{64}", ref)
            and isinstance(saved, dict)
            and record.get("digest") == _digest([ref, saved])
            and saved.get("generation") == row.get("generation")
            and isinstance(row.get("thread_id"), str)
            and saved.get("thread_hash") == short_hash(row["thread_id"], 32)
        ):
            return record
    return None


def recover_worker_locators(home, workers):
    """Reconnect orphaned workers to the dispatch checkpoint before cleanup can claim them."""
    from .worker_plane import key_hash, short_hash

    for path in (home / ".dot_bridge" / "bindings").glob("*.json"):
        if path.is_symlink():
            continue
        try:
            binding = json.loads(read_shared(path))
        except (FileNotFoundError, ValueError, RecursionError):
            continue
        if not isinstance(binding, dict):
            continue
        ref = binding.get("lost_submission") or binding.get("suspected_submission")
        if not isinstance(ref, str) or not re.fullmatch("[a-f0-9]{64}", ref):
            continue
        key = binding.get("worker_key")
        row = workers.get(key_hash(key)[:40] if isinstance(key, str) else path.stem)
        if not row:
            continue
        try:
            prior = Receipt(home / ".dot_bridge" / "replay" / (ref + ".json"))
        except BridgeError as exc:
            if exc.code != "invalid_binding":
                raise
            row["running_receipt"] = ref
            continue
        saved = prior.data
        if not saved:
            row["running_receipt"] = ref
            continue
        if (
            (saved.get("state") in ("submitting", "active") or saved.get("phase") == "expired")
            and not undispatched(saved)
            and isinstance(saved.get("key"), str)
            and key_hash(saved["key"])[:40] == path.stem
            and saved.get("generation") == row.get("generation")
            and saved.get("thread_hash") == short_hash(row["thread_id"], 32)
        ):
            row["running_receipt"] = ref
            if saved.get("phase") != "expired":
                row["uncertain_dispatch"] = prior.locator()


def _located_submissions(rows, prefix=""):
    submissions = {}
    for row in rows.values():
        record = row.get("uncertain_dispatch")
        ref = record.get("receipt") if isinstance(record, dict) else None
        if isinstance(ref, str) and ref.startswith(prefix) and re.fullmatch("[a-f0-9]{64}", ref):
            submissions[ref] = record["submission"] if ref not in submissions and verified_locator(row) else None
    return submissions


def _locator_receipt(home, ref):
    """Read the worker registry only when a known receipt is missing or damaged."""
    try:
        submissions = _located_submissions(_registry_rows(home), ref)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise BridgeError(
            "Cannot read the worker locator. Restore the original receipt before continuing.", code="invalid_binding"
        ) from exc
    if ref in submissions and submissions[ref] is None:
        raise BridgeError(
            "Damaged or ambiguous submission locator. Restore the original receipt before continuing.",
            code="invalid_binding",
        )
    return submissions.get(ref)


class AnswerRecovered(Exception):
    """Recovery published the verified answer while preparing a pooled replacement."""


class Receipt:
    def __init__(self, path, *, recover_missing=False, recover_damaged=False):
        self.path = path
        self.data = {}
        self.restored = False
        self.events = []
        self.disconnected = False
        self.response_id = None
        self.output_format = None
        self.pooled = False
        self.model_selection = None
        self.attempt_id = None
        self.before_publish = None
        self.after_publish = None
        self.recovery = None
        self.safe = False
        try:
            self.data = json.loads(read_shared(path))
            if not isinstance(self.data, dict) or "state" not in self.data:
                raise ValueError
            if (
                (recover_missing or recover_damaged)
                and self.data["state"] in ("submitting", "active")
                and not all(self.data.get(k) for k in ("key", "thread_hash", "generation"))
            ):
                self.restore_locator()
        except FileNotFoundError:
            if recover_missing:
                self.restore_locator()
        except (ValueError, OSError, RecursionError) as exc:
            if not (recover_damaged and not isinstance(exc, OSError) and self.restore_locator()):
                raise BridgeError(
                    "Damaged turn receipt. Check the prior result before resubmitting.", code="invalid_binding"
                ) from exc

    def restore_locator(self, *, binding_key=None):
        saved = _locator_receipt(self.path.parents[2], self.path.stem)
        if saved and (binding_key is None or saved.get("key") == binding_key):
            # A reconstructed receipt may be verified and settled, never used to deliver input again.
            self.restore_submission(saved)
            return True
        return False

    def restore_submission(self, saved):
        self.data = saved | {"state": "retired", "phase": "expired", "prior_phase": saved["phase"]}
        self.restored = True

    def locator(self):
        # Replay and lookup need identities and history hashes. Keep content and wire options out.
        keys = (
            "key",
            "generation",
            "thread_hash",
            "created_at",
            "client_message_id",
            "turn_id",
            "baseline",
            "prefix",
            "previous_prefix",
            "state",
            "phase",
            "response_id",
            "pooled",
        )
        saved = {k: self.data[k] for k in keys if k in self.data}
        if self.data.get("submitted"):
            saved["submitted"] = True
        ref = self.path.stem
        return {"receipt": ref, "submission": saved, "digest": _digest([ref, saved])}

    def save(self, **data):
        if data.get("state") in ("active", "submitting"):
            if fmt := self.data.get("output_format") or self.output_format:
                data.setdefault("output_format", fmt)
            if self.model_selection:
                data["preferred_model"], data["selected_model"] = self.model_selection
            for key in ("rebuilt", "safe", *_CLOCK_FIELDS):
                if key in self.data:
                    data.setdefault(key, self.data[key])
            if pooled := self.pooled or self.data.get("pooled"):
                data.setdefault("pooled", pooled)
            if self.safe:
                data.setdefault("safe", True)
            if self.attempt_id:
                data.setdefault("attempt_id", self.attempt_id)
        previous = self.data
        atomic_write_text(self.path, json.dumps(data, ensure_ascii=False), private=True)
        self.data = data
        for name in ("first_seen", "outage_started", "created_at"):
            if name in previous and name not in data:
                with suppress(OSError):
                    self.path.with_suffix("." + name + ".clock").unlink(missing_ok=True)
        if previous.get("abandoned") and not self.detached() and previous.get("key"):
            marker = self.path.parent / "detached" / _digest(previous["key"])
            with suppress(OSError, Timeout), _marker_guard(marker):
                if _marker_key(marker) in (None, self.path.stem):
                    marker.unlink()

    def frontier_failure(self):
        # No mutation or operator receipt exists. Persist only the local retry budget.
        if self.data and self.data.get("state") != "frontier":
            return _frontier_error(0)
        if not self.data:
            self.save(state="frontier", created_at=time.time())
        now = time.time()
        # The list can come back at any time, and nothing was sent. Give up only after a long outage.
        if self._wait_age("created_at") >= MAX_OUTAGE_S:
            return _frontier_error(0)
        left = math.ceil(self.data.get("reconcile_at", 0) - now)
        if 0 < left <= FRONTIER_RETRY_S:
            return _frontier_error(left)
        checks = self.data.get("checks", 0) + 1
        delay = min(FRONTIER_RETRY_S, 2**checks)
        self.save(**(self.data | dict(checks=checks, reconcile_at=time.time() + delay)))
        return _frontier_error(delay)

    def refuse(self):
        self.save(state="refused", response_id=self.response_id)

    def _clear_clocks(self):
        for name in ("first_seen", "outage_started", "created_at"):
            self.path.with_suffix("." + name + ".clock").unlink(missing_ok=True)

    def rejected(self):
        self._clear_clocks()
        self.path.unlink(missing_ok=True)
        self.data = {}

    def dispatch(self):
        message, before = str(uuid.uuid4()), self.data
        # After a power cut the record before this one would say that nothing was sent, and the turn would run twice.
        try:
            with settled():
                self.save(**(before | {"phase": "dispatching", "client_message_id": message}))
        except OSError:
            self.save(**before)  # Nothing was sent, so the same request may simply come again.
            raise
        return message

    def admitted(self, turn_id):
        self.save(**(self.data | {"phase": "admitted", "turn_id": turn_id}))

    def reference(self):
        # Backoff changes are not new submissions. All admission evidence remains versioned.
        stable = {k: v for k, v in self.data.items() if k not in (*_CLOCK_FIELDS, "reconcile_at", "identity_scan")}
        if isinstance(watch := stable.get("running_activity"), dict):
            # A new progress sample does not change which turn the operator previewed.
            stable["running_activity"] = {"identity": watch.get("identity")}
        return self.path.stem[:12] + "-" + _digest(stable)[:16]

    def command(self, action="resolve"):
        """The way out for an operator. The receipt of a pooled request is in the home of its member."""
        from .msys_paths import bridge_command, windows_line

        member = self.pooled or self.data.get("pooled")
        args = ["replay", action]
        if action != "status":
            args.append(self.reference())
        if not isinstance(member, str):
            return " ".join(["dot_bridge", *args])
        selector = ["--profile=" + member] if member.startswith("-") else ["--profile", member]
        argv = ["dot_bridge", *selector, *args]
        return windows_line(argv) or bridge_command(argv)

    def _elapsed_seconds(self):
        created = self.data.get("created_at") or self.data.get("first_seen") or self.path.stat().st_mtime
        return time.time() - created

    def age(self):
        return int(abs(self._elapsed_seconds()))

    def outage_seconds(self):
        elapsed = self.data.get("outage_seconds", 0)
        if "outage_started" in self.data:
            elapsed += self._wait_age("outage_started")
        return elapsed

    def uncertain_age(self):
        return max(0, abs(self._elapsed_seconds()) - self.outage_seconds())

    def unavailable(self, started):
        if "outage_started" not in self.data:
            if "created_at" not in self.data and "first_seen" not in self.data:
                self.data["created_at"] = self.path.stat().st_mtime
            self.save(**(self.data | dict(outage_started=started)))
        if self.outage_seconds() >= MAX_OUTAGE_S:
            return self.blocked()
        exc = self.unresolved(schedule=False)
        if exc.code == "upstream_unavailable":
            exc.details["outage"] = True
        return exc

    def evidence(self, asb, thread):
        started = time.time()
        result = lookup(asb, thread, self.data)
        # A known turn still has its replay, and a client-only turn may rebuild. Any other
        # receipt waits for the service as it does for a lost connection.
        rebuild = self.data.get("safe") and not self.data.get("rebuilt")
        if result.outcome == "unreachable" or (
            result.outcome == "unanswered" and not self.data.get("turn_id") and not rebuild
        ):
            raise self.unavailable(started)
        self.answered()
        return result

    def answered(self):
        if "outage_started" in self.data:
            self.data["outage_seconds"] = self.outage_seconds()
            del self.data["outage_started"]
            self.data.pop("blocked_until", None)
            self.save(**self.data)

    def due(self):
        if "outage_started" in self.data:
            return self.outage_seconds() >= MAX_OUTAGE_S and time.time() < self.data.get("blocked_until", math.inf)
        return bool(
            self.data.get("resolve_requested")
            or self.data.get("checks", 0) >= MAX_CHECKS - 1
            or self.uncertain_age() >= MAX_UNCERTAIN_S
        )

    def delay(self):
        if not self.data or self.due():
            return 0
        delta = math.ceil(self.data.get("reconcile_at", 0) - time.time())
        return delta if 0 < delta <= 4 else 0

    def detached(self):
        """A reader timed out on an admitted turn. Older gateways also called this abandoned."""
        return (
            self.data.get("state") == "active"
            and self.data.get("phase") == "admitted"
            and bool(self.data.get("turn_id"))
            and self.data.get("abandoned")
            and not self.data.get("stalled")
        )

    def reader_age(self):
        # Monotonic time is shared across processes on the same boot. Keep the
        # wall timestamp for older receipts and a clock reset after a reboot.
        for name in ("reader_since", "reader_monotonic"):
            if name in self.data:
                stamp = self.data[name]
                if type(stamp) not in (int, float) or not 0 <= stamp < math.inf:
                    raise BridgeError("Invalid reader time. Check the prior result.", code="invalid_binding")
        since = self.data.get("reader_monotonic")
        if since is not None and (elapsed := time.monotonic() - since) >= 0:
            return elapsed
        return time.time() - self.data["reader_since"]

    def left_halfway(self):
        """The index names this admitted turn, but its gateway ended before the receipt said that no reader is left."""
        return (
            self.data.get("state") == "active"
            and self.data.get("phase") == "admitted"
            and bool(self.data.get("turn_id"))
            and "abandoned" not in self.data
        )

    def finish_leaving(self):
        """Complete a receipt that was left halfway. The caller has its lock, so nobody serves it.

        Its time without a reader starts now. Without an index entry it is a turn of an ordinary crash."""
        if self.left_halfway():
            with suppress(FileNotFoundError):
                if _marker_key(self.path.parent / "detached" / _digest(self.data["key"])) == self.path.stem:
                    self.leave_reader(None, 0)
                    return True
        return False

    def leave_reader(self, account, elapsed):
        """Index the admitted receipt by conversation while it has no reader.

        The index comes first. After a crash between the two, whoever finds the entry completes the receipt."""
        saved = self.data
        if saved.get("state") == "active" and saved.get("phase") == "admitted" and saved.get("turn_id"):
            marker = self.path.parent / "detached" / _digest(self.data["key"])
            with _marker_guard(marker):
                atomic_write_text(marker, self.path.stem, private=True)
        self.save(
            **(
                self.data
                | dict(
                    abandoned=bool(self.data.get("turn_id")),
                    safe=False,
                    reader_account=account and _digest(account),
                    reader_since=time.time() - elapsed,
                    reader_monotonic=time.monotonic() - elapsed,
                )
            )
        )

    def stop_detached(self, home, asb, *, expired=False):
        """Under the receipt lock, stop exactly this turn before another can start."""
        from .upstream import request_deadline

        saved = self.data
        worker = saved_worker(home, saved)
        thread = worker and worker["thread_id"]
        if not thread:
            raise self.unresolved(schedule=False)
        with request_deadline(time.monotonic() + STOP_LOOK_S):
            result = lookup(asb, thread, saved.copy())
        interrupted = result.status not in TERMINAL_STATUSES
        if interrupted and (worker.get("environment") or {}).get("mode") in ("managed", "pc_readonly"):
            raise (
                self.running_error(asb, thread, result)
                if result.status == "in_progress"
                else self.prior_error("has an unverified end")
            )
        if interrupted:
            try:
                with request_deadline(time.monotonic() + STOP_S):
                    self.save(
                        **(
                            saved
                            | {
                                "stop_requested": saved["turn_id"],
                                "stop_at_deadline": expired or saved.get("stop_at_deadline", False),
                            }
                        )
                    )
                    result = interrupt_and_lookup(asb, thread, saved.copy())
            except PolicyRefusal:
                raise
            except (BridgeError, OSError) as exc:
                raise self.unresolved(schedule=False) from exc
            if result.turn_id != saved["turn_id"] or result.status not in TERMINAL_STATUSES:
                raise self.stop_unconfirmed(result, saved["turn_id"])
            interrupted = result.status != "completed"
        timed_out = self.data.get("stop_at_deadline") and result.status == "interrupted"
        if expired and not interrupted and not timed_out:
            # It finished before the deadline. Its answer still belongs to a repeat.
            self.save(**(saved | {"abandoned": False}))
        else:
            self.retire(
                result,
                require_proof=True,
                asb=asb,
                thread=thread,
            )
        return interrupted

    def delivery_blocked(self, result):
        if self.data.get("phase") not in ("tool_delivery", "pause_verification"):
            return False
        if not self.data.get("key") or not self.data.get("turn_id"):
            return True
        if result.status == "completed":
            return self.data["phase"] == "pause_verification"
        if "outage_started" in self.data and result.status == "in_progress":
            # resolve may request another verified Attach, never a blind delivery.
            return False
        can_isolate = self.data.get("safe") is True and not self.data.get("rebuilt")
        return not can_isolate and self.due()

    def blocked(self):
        if "outage_started" in self.data and self.outage_seconds() >= MAX_OUTAGE_S:
            if time.time() >= self.data.get("blocked_until", 0):
                self.save(**(self.data | {"blocked_until": time.time() + RECHECK_S}))
            action = self.command()
            return BridgeError(
                f"Outage recovery expired. Check the original result, then run {action}.",
                code="conversation_conflict",
                details={"operator_action": action},
            )
        return BridgeError(
            "The prior turn cannot be safely repeated. Check its result before starting a new conversation.",
            code="conversation_conflict",
            details={"operator_action": MANUAL_ACTION},
        )

    def _wait_age(self, field):
        # Older releases include every unknown receipt field in the operator reference.
        # Keep clock metadata beside the locked receipt, keyed by its original timestamp.
        path = self.path.with_suffix("." + field + ".clock")
        try:
            stamp = json.loads(read_shared(path))
        except FileNotFoundError:
            stamp = None
        except (ValueError, RecursionError) as exc:
            raise BridgeError("Damaged wait clock. Check the original result.", code="invalid_binding") from exc
        elapsed, current = wait_clock(self.data[field], stamp, time)
        if current is not stamp:
            atomic_write_text(path, json.dumps(current), private=True)
        return elapsed

    def wait_limit(self, *, waited=None):
        """The first refusal owns the deadline. A caller without the receipt lock supplies its own clock."""
        if waited is None:
            now = time.time()
            since = self.data.get("first_seen")
            if since is None or "created_at" not in self.data:
                # Older gateways preserve first_seen and exclude it from the replay resolve reference.
                fields = {"first_seen": now}
                if "created_at" not in self.data:
                    fields["created_at"] = self.path.stat().st_mtime if since is None else since
                self.save(**(self.data | fields))
            waited = self._wait_age("first_seen")
        if waited < MAX_OUTAGE_S:
            return None
        action = self.command()
        final = BridgeError(
            f"The gateway could not verify whether the earlier turn ended within {MAX_OUTAGE_S:g} seconds. Run {action} to check it.",
            code="conversation_conflict",
            details={"operator_action": action},
        )
        final.reason = "recovery_wait_expired"
        return final

    def held(self, holder):
        """Another gateway of this home has the worker. Name it, and let the client ask less and less often."""
        if final := self.wait_limit():
            return final
        tries = min(5, self.data.get("held", 0) + 1)
        self.save(**(self.data | {"held": tries}))
        delay = 2**tries
        error = BridgeError(
            f"{holder} Retry the same request after {delay} seconds.",
            code="upstream_unavailable",
            details={"reconcile_after": delay, "operator_action": self.command()},
        )
        error.retry_after = delay
        return error

    def unresolved(self, *, schedule=True):
        if schedule and self.due():
            return self.blocked()
        if final := self.wait_limit():
            return final
        delay = self.delay()
        if not delay and schedule and "outage_started" not in self.data:
            checks = self.data.get("checks", 0) + 1
            delay = min(4, 2**checks)
            self.save(**(self.data | dict(checks=checks, reconcile_at=time.time() + delay)))
        delay = OUTAGE_RETRY_S if "outage_started" in self.data else delay or 1
        stage = {"tool_delivery": "Tool result delivery", "pause_verification": "Tool pause verification"}.get(
            self.data.get("phase"), "Submission"
        )
        message = (
            "The stream ended and the service has not confirmed the original turn's status. "
            f"Retry the same request after {delay} second{'s' if delay != 1 else ''}."
            if self.detached()
            else f"{stage} outcome unknown. Retry the same request after {delay} seconds, several times if necessary. "
            "Do not move it to a new conversation: the open turn can still run beside it."
        )
        exc = BridgeError(
            message,
            code="upstream_unavailable",
            details={"reconcile_after": delay, "operator_action": self.command()},
        )
        exc.retry_after = delay
        return exc

    def running_error(self, asb, thread, result, *, waited=None):
        from .asb import scoped_items
        from .upstream import request_deadline

        identity = _digest([self.data.get("generation"), thread, result.turn_id])
        watch = dict(self.data.get("running_activity") or {})
        if watch.get("identity") != identity:
            watch = {"identity": identity}
        try:
            with request_deadline(time.monotonic() + 3):
                items = scoped_items(asb, thread, result.turn_id)
        except PolicyRefusal:
            raise
        except (BridgeError, OSError, httpx.TransportError):
            items = None
        if items is not None:
            fields = ("id", "type", "status", "startedAt", "updatedAt", "completedAt", "exitCode")

            def metadata(entry):
                item = entry.get("item", entry)
                return [
                    [part.get(k) for k in fields] for part in (entry, item, *item.values()) if isinstance(part, dict)
                ]

            mark = _digest([metadata(entry) for entry in items])
            if mark != watch.get("mark"):
                if "mark" in watch:
                    watch["last"] = time.time()
                watch["mark"] = mark
        if self.data.get("running_activity") != watch:
            self.save(**(self.data | {"running_activity": watch}))

        def stamp(seconds):
            return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

        last = f"was observed at {stamp(watch['last'])}" if "last" in watch else "is unknown"
        start = self.data.get("created_at") or self.path.stat().st_mtime
        error = self.prior_error("still runs in its worker environment", waited=waited)
        if error.reason != "recovery_wait_expired":
            error.reason = "prior_request_open"
        error.details["operator_action"] = self.command("stop")
        error.args = (
            f"The earlier work was submitted at {stamp(start)} and still runs in its worker environment. "
            f"Its last sign of progress {last}. Commands can change files. Check them first. Preview stopping this turn with {self.command('stop')}. "
            "For independent work, start a new conversation without a worker environment.",
        )
        return error

    def stop_unconfirmed(self, result, turn_id, *, waited=None):
        error = self.prior_error("has no confirmed end after the stop request", waited=waited)
        if result and result.turn_id == turn_id and result.status == "in_progress":
            error.args = (f"The earlier turn is still running after the stop request. Run {self.command()}.",)
        return error

    def prior_error(self, cause, *, waited=None):
        if final := self.wait_limit(waited=waited):
            return final
        action = self.command()
        error = BridgeError(
            f"The earlier request ({self.age()} seconds old) {cause}. Run {action}.",
            code="upstream_unavailable",
            details={"operator_action": action, "reconcile_after": OUTAGE_RETRY_S},
        )
        error.retry_after = OUTAGE_RETRY_S
        return error

    def settle(self, home, asb, deadline, *, wait=True):
        """Close this receipt if the service proves that its turn is over. Otherwise return the last lookup."""
        from .upstream import request_deadline

        if self.data.get("state") in ("complete", "retired") and self.data.get("phase") in ("terminal", "not_admitted"):
            return None
        saved = self.data.copy()
        if saved.get("phase") == "expired":
            saved["phase"] = saved.get("prior_phase")
        end = min(deadline, time.monotonic() + PRIOR_WAIT_S)
        with request_deadline(end):
            while True:
                result = _operator_lookup(home, asb, saved)
                if self.retire(result, require_proof=True, asb=asb, thread=saved_thread(home, saved)):
                    return None
                remaining = end - time.monotonic()
                if not wait or result.status != "in_progress" or remaining <= 0:
                    return result
                time.sleep(min(POLL_S, remaining))

    def retire(self, result=None, *, require_proof=False, asb=None, thread=None):
        saved = self.data
        expired = saved.get("state") == "retired" and saved.get("phase") == "expired"
        if saved.get("state") not in ("submitting", "active") and not expired:
            return False
        if stopped := saved.get("stop_requested"):
            if not result or result.turn_id != stopped or result.status not in TERMINAL_STATUSES:
                # A missing listing after a stop request cannot release an already identified turn.
                return False
        if (
            result
            and result.outcome == "admitted"
            and result.status in TERMINAL_STATUSES
            and (saved.get("turn_id") or saved.get("client_message_id"))
        ):
            phase = "terminal"
        elif (
            result
            and result.outcome == "not_admitted"
            and not self.data.get("turn_id")
            and not self.data.get("submitted")
        ):
            phase = "not_admitted"
        elif (
            not expired
            and not require_proof
            and self._elapsed_seconds() >= PENDING_TTL
            and not saved.get("running_activity")
        ):
            if self.detached() and "reader_since" in saved and self.reader_age() < READER_TIMEOUT_S:
                return False
            phase = "expired"
        else:
            return False
        submitted = saved.get("submitted")
        unsent = "pause_verification" in (saved.get("phase"), saved.get("prior_phase")) or (
            isinstance(submitted, list) and bool(set(submitted).difference(saved.get("attempted", submitted)))
        )
        # Direct clients still need this checkpoint to submit their unsent tool result on the original POST.
        if phase == "terminal" and not expired and unsent and not (self.pooled or saved.get("pooled")):
            return False
        undelivered = unsent or bool(submitted and not (result and result.status == "completed"))
        # A pool intent can outlive status cleanup. Keep enough hashes to reconcile
        # just that binding and input boundary, never a reusable submission.
        prefix = saved.get("prefix") or []
        fence = dict(
            state="retired",
            phase=phase,
            created_at=saved.get("created_at", time.time()),
            key=saved.get("key"),
            generation=saved.get("generation"),
            thread_hash=saved.get("thread_hash"),
            turn_digest=_digest(result.turn_id if result else saved.get("turn_id")),
            prefix_length=saved.get("prefix_length", len(prefix)),
            prefix_digest=saved.get("prefix_digest", _digest(prefix)),
            last_hash=saved.get("last_hash", prefix[-1] if prefix else None),
            previous_digest=saved.get("previous_digest", _digest(saved.get("previous_prefix") or [])),
            undelivered=undelivered,
        )
        if result and result.status == "completed" and phase == "terminal" and not undelivered:
            # The next request can replace the worker. Keep the verified answer before allowing that.
            if not asb or not thread:
                return False
            answer = asb._try_recover_completed_turn(thread, result.turn_id, verify_history=True)
            if not answer or answer[0] != "completed":
                raise self.prior_error("ended but its answer could not be verified")
            if saved.get("output_format") and saved.get("response_id"):
                fence.update(_render_text(saved["response_id"], answer[1], saved["output_format"]))
            else:
                # Earlier writers did not save the wire options. Complete rendering on the original POST.
                fence.update(settled_text=answer[1], response_id=saved.get("response_id"))
        # Status cleanup must preserve the same retry that a direct Attach would allow.
        # A stop requested by the gateway still has its own reader timeout policy.
        if phase == "terminal" and not saved.get("pooled") and self.detached() and not saved.get("stop_requested"):
            fence["unread"] = True
        if stopped and saved.get("stop_at_deadline") and result.status == "interrupted":
            fence["reader_timeout"] = READER_TIMEOUT_S
        elif saved.get("reader_timeout"):
            fence["reader_timeout"] = saved["reader_timeout"]
        if phase == "expired":
            # The replay window closed offline. Keep only the lookup identity until
            # a later pool request can positively settle the outstanding intent.
            fence.update(prior_phase=saved.get("phase"), submitted=bool(saved.get("submitted")))
            if unsent and isinstance(submitted, list) and "attempted" in saved:
                fence.update(submitted=submitted, attempted=saved["attempted"])
            for key in ("turn_id", "client_message_id", "baseline"):
                if key in saved:
                    fence[key] = saved[key]
        self.save(**fence)
        return True

    def render_settled(self, req, messages):
        identity = self.data.get("response_id") or ("chatcmpl-" if req.wire == "chat" else "resp_") + uuid.uuid4().hex
        self.save(**_render_text(identity, self.data["settled_text"], text_format(req, messages)))

    def publish(self, headers, result=None, *, output_items=None):
        if self.before_publish:
            self.before_publish()
        self.save(**_completed_fields(self.response_id, headers, self.events, result, output_items))
        if self.after_publish:
            self.after_publish()

    def response_items(self):
        """Read canonical delivered output from the private receipt for affinity recovery."""
        if self.data.get("result") is None:
            self._validate_stream()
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
        live = getattr(getattr(fn, "__self__", None), "_live", None)
        if not self.disconnected or live is not None:
            try:
                fn(*args, **kwargs)
            except OSError:
                self.disconnected = True
                if live is not None:
                    live.owner_gone = True

    def _validate_stream(self):
        events = self.data.get("events")
        invalid = BridgeError(
            "Stored stream is incomplete. Check the prior result before resubmitting.", code="conversation_conflict"
        )
        try:
            if not isinstance(events, list) or not events:
                raise invalid
            if ("event_count" in self.data or "event_digest" in self.data) and (
                self.data["event_count"] != len(events) or self.data["event_digest"] != _digest(events)
            ):
                raise invalid
            identity = self.data["response_id"]
            if not isinstance(identity, str) or not identity:
                raise invalid
            if tuple(events[-1]) == (None, "[DONE]"):
                _check_chat(events[:-1], identity, self.data["output_items"])
                return
            frames = []
            for name, data in events:
                frame = json.loads(data)
                if frame["type"] != name:
                    raise invalid
                frames.append(frame)
            if frames[-1]["type"] == "message_stop":
                _check_messages(frames, identity, self.data["output_items"])
            else:
                _check_responses(frames, identity)
        except (
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            ValueError,
            RecursionError,
            StopIteration,
            BridgeError,
        ):
            raise invalid from None

    def replay(self, handler):
        if not isinstance(self.data.get("headers"), dict) or "result" not in self.data:
            raise BridgeError("Stored response is incomplete. Check the prior result.", code="conversation_conflict")
        if self.data.get("result") is None:
            self._validate_stream()
        hdrs = {**self.data["headers"], "x-dot-bridge-replayed": "true"}
        if self.data["result"] is not None:
            handler._send_json(200, self.data["result"], hdrs)
        else:
            handler._start_sse(hdrs)
            for kind, data in self.data["events"]:
                handler._write_sse(data, event=kind)


_guard_queues = weakref.WeakValueDictionary()
_guard_queues_lock = threading.Lock()


@contextmanager
def _guarded(guard, timeout):
    """Threads queue for the guard. Only processes poll for its file, else many threads starve each other."""
    with _guard_queues_lock:
        queue = _guard_queues.setdefault(guard.lock_file, threading.Lock())
    if not queue.acquire(timeout=timeout):
        raise Timeout(guard.lock_file)
    try:
        with guard.acquire(timeout=timeout, poll_interval=0.01):
            yield
    finally:
        queue.release()


@contextmanager
def owned(root, key, wait=0, *, suffix=".lock"):
    """Own one key until the block ends. Its lock file exists only while somebody owns the key.

    A guard, shared by all keys with the same first digits, covers each opening of a lock file and each removal
    by its owner, so nobody can lock a file that is already removed. It is free while the block runs: other
    keys never wait for the work of this one. Raises Timeout, whose `lock_file` is the busy file."""
    path = root / (key + ".owner" + suffix)
    lock = FileLock(str(path), mode=0o600)
    guard = FileLock(str(root / (key[:3] + suffix)), mode=0o600)
    budget = root / (key + ".wait")
    end = None
    while not lock.is_locked:
        try:
            with _guarded(guard, min(wait, GUARD_WAIT_S)):
                lock.acquire(timeout=0)
                try:
                    budget.unlink(missing_ok=True)
                except BaseException:
                    lock.release()
                    raise
        except Timeout as exc:
            now = time.monotonic()
            end = now + wait if end is None else end
            if exc.lock_file == guard.lock_file or now >= end:
                raise
            time.sleep(min(0.05, end - now))
    try:
        yield
    finally:
        lock.release()
        # Windows deletes the file on release unless a new owner has it open. POSIX keeps it. If this
        # fails, only the file stays, and the next owner of the key or remove_abandoned deletes it.
        with suppress(OSError):
            if path.exists() or budget.exists():
                with _guarded(guard, GUARD_WAIT_S), lock.acquire(timeout=0):
                    budget.unlink(missing_ok=True)
                    path.unlink(missing_ok=True)


def remove_abandoned(root, *, suffix=".lock", age=0):
    """A killed owner frees its lock but leaves the file. Owning the key removes it."""
    end = ".owner" + suffix
    for path in root.glob("*" + end):
        with suppress(OSError):
            if path.stat().st_mtime <= time.time() - age:
                with owned(root, path.name.removesuffix(end), suffix=suffix):
                    pass


@contextmanager
def claim(
    home, key, *, expire=True, recover_missing=False, persist_restored=True, retry_terminal=False, retry_unread=None
):
    if not key:
        yield None
        return
    from .analytics import _ensure_private_dir

    root = home / ".dot_bridge" / "replay"
    _ensure_private_dir(root)
    path = root / (key + ".json")
    with ExitStack() as held:
        try:
            held.enter_context(owned(root, key, OWNER_WAIT_S))
        except Timeout as exc:
            if exc.lock_file.endswith(".owner.lock"):
                # Live HTTP readers join before reaching this lock. A different process or a
                # non-stream writer owns the receipt. Never spend the client retry budget here.
                raise same_request(
                    BridgeError(
                        "Another writer owns the receipt. Check the original result before resubmitting.",
                        code="conversation_conflict",
                    )
                ) from None
            busy = BridgeError(
                "The receipt store is busy. This attempt sent nothing. Retry the same request.", code="server_busy"
            )
            busy.before_dispatch, busy.reason, busy.retry_after = True, "receipt_lock", 1
            raise busy from None
        if expire and int(key[:2], 16) < 4:
            for old in root.glob("*.json"):
                try:
                    if old.stat().st_mtime < time.time() - TTL:
                        with owned(root, old.stem):
                            prior = Receipt(old)
                            if (
                                prior.data.get("state") in ("complete", "frontier", "refused")
                                and old.stat().st_mtime < time.time() - TTL
                            ):
                                prior.rejected()
                            else:
                                prior.retire()
                except (BridgeError, OSError, Timeout):
                    pass
            # Never touch the locks of running work: each one costs a guard.
            remove_abandoned(root, age=TTL)
        receipt = Receipt(path, recover_missing=recover_missing, recover_damaged=True)
        if receipt.restored and persist_restored:
            receipt.save(**receipt.data)
        if expire and receipt.data.get("phase") == "not_admitted":
            # Settled as never submitted, so the request may still run.
            receipt.rejected()
        if expire and (seconds := receipt.data.get("reader_timeout")):
            raise BridgeError(
                f"The gateway stopped this turn after {seconds / 60:g} minutes without a reader. "
                "Send a new message in this conversation to continue.",
                code="reader_timeout",
            )
        can_replace = (
            receipt.data.get("state") == "retired"
            and receipt.data.get("phase") == "terminal"
            and "settled_text" not in receipt.data
            and (retry_terminal or retry_unread and receipt.data.get("unread") and retry_unread())
        )
        if can_replace and not recover_missing:
            # The caller can start a fresh submission under the same key.
            receipt.rejected()
        if (
            expire
            and "settled_text" not in receipt.data
            and (receipt.retire() or receipt.data.get("state") == "retired")
        ):
            terminal = receipt.data.get("phase") == "terminal"
            message = (
                "The earlier turn ended without a saved answer. Send a new message in this conversation."
                if terminal
                else "The recovery window expired. Check the prior result before starting a new conversation."
            )
            closed = BridgeError(message, code="conversation_conflict")
            closed.reason = "receipt_closed"
            if can_replace:
                closed.turn_closed = "dropped"
            raise closed
        if (
            expire
            and receipt.data.get("state") in ("complete", "frontier", "refused")
            and path.stat().st_mtime < time.time() - TTL
        ):
            receipt.rejected()
        yield receipt


def _marker_guard(marker):
    # The next turn of this conversation has a different receipt lock.
    # Serialize replacement with compare-and-unlink, using bounded stripes.
    guard = marker.parent.parent / (marker.name[:3] + ".index.lock")
    return _guarded(FileLock(str(guard), mode=0o600), GUARD_WAIT_S)


def _marker_key(marker):
    try:
        key = read_shared(marker)
    except UnicodeDecodeError:
        return None
    return key if re.fullmatch("[a-f0-9]{64}", key) else None


def _recover_marker(home, marker):
    # Only a damaged index warrants a scan. Never guess between turns.
    matches = []
    for path in _pending_paths(home):
        try:
            candidate = Receipt(path)
        except BridgeError:
            continue
        if candidate.detached() and _digest(candidate.data.get("key")) == marker.name:
            matches.append(path.stem)
    if len(matches) != 1:
        raise BridgeError("Invalid detached receipt. Check the prior result.", code="invalid_binding")
    key = matches[0]
    return key


def expire_readers(home, connect):
    """A repeat owns its receipt throughout recovery. Skip it even across processes."""
    root = home / ".dot_bridge" / "replay"
    for marker in (root / "detached").glob("*"):
        if not re.fullmatch("[a-f0-9]{64}", marker.name):
            continue  # A writer's temporary file is not an index entry.
        try:
            key = _marker_key(marker)
            if not key:
                key = _recover_marker(home, marker)
            with owned(root, key):
                receipt = Receipt(root / (key + ".json"))
                if receipt.finish_leaving():
                    continue
                saved = receipt.data
                # A turn that ended before its deadline has `abandoned` False. Only a repeat still needs its receipt.
                over = saved.get("state") == "active" and saved.get("abandoned") is False
                if not saved or over or saved["state"] in ("complete", "retired", "refused"):
                    # A crash can separate publication from index removal.
                    with _marker_guard(marker):
                        if _marker_key(marker) == key:
                            marker.unlink()
                    continue
                if (
                    receipt.detached()
                    and marker.name == _digest(saved["key"])
                    and receipt.reader_age() >= READER_TIMEOUT_S
                ):
                    asb = connect(saved["reader_account"])
                    receipt.stop_detached(home, asb, expired=True)
        except (FileNotFoundError, Timeout):
            continue
        except (OSError, BridgeError, KeyError, ValueError, TypeError, OverflowError) as exc:
            # Leave the marker for a later pass. An attempted interrupt proves nothing.
            logging.getLogger(__name__).warning("Unread turn cleanup pending: %s", type(exc).__name__)


@contextmanager
def detached_reader(home, binding_key):
    marker = home / ".dot_bridge" / "replay" / "detached" / _digest(binding_key)
    try:
        key = _marker_key(marker)
    except FileNotFoundError:
        yield None
        return
    if not key:
        key = _recover_marker(home, marker)
    with claim(home, key, expire=False) as prior:
        prior.finish_leaving()
        yield prior if prior.detached() and prior.data["key"] == binding_key else None


def owner_wait(root, key, suffix=".lock"):
    """Share the first refusal without writing the producer's receipt."""
    path = root / (key + ".wait")
    guard = FileLock(str(root / (key[:3] + suffix)), mode=0o600)
    with _guarded(guard, GUARD_WAIT_S):
        owner = FileLock(str(root / (key + ".owner" + suffix)), mode=0o600)
        try:
            owner.acquire(timeout=0)
        except Timeout:
            pass
        else:
            # Publication raced this check. Read the answer under the normal claim.
            owner.release()
            return None
        budget = Receipt(path)
        since = budget.data.get("first_seen", time.time())
        stamp = budget.data.get("clock")
        elapsed, anchor = wait_clock(since, stamp, time)
        if anchor is not stamp:
            budget.save(state="waiting", first_seen=since, clock=anchor)
        return since, elapsed


def same_request(error):
    """Mark a refusal: the same request runs now, in this or another process."""
    error.same_request = True
    return error


def after_same_request(serve, waiting):
    """Call `serve` again until the same request has ended. `waiting` runs in between and raises to give up."""
    while True:
        try:
            return serve()
        except BridgeError as exc:
            if not getattr(exc, "same_request", False):
                raise
            waiting(exc)


@contextmanager
def claim_after_same_request(home, key, waiting, *, retry_unread=None):
    """`claim` for a repeat of a request that still runs. It then finds the stored answer."""
    with ExitStack() as held:
        yield after_same_request(lambda: held.enter_context(claim(home, key, retry_unread=retry_unread)), waiting)


_streams = {}
_stream_lock = threading.Lock()


def ends_answer(event, data):
    """True for the last event of an answer, in each of the three protocols."""
    return (
        event in ("response.completed", "response.failed", "message_stop", "error")
        or data == "[DONE]"
        or (event is None and data.startswith('{"error":'))
    )


def failed_response(created, last, error):
    """The last event of a Responses stream whose producer wrote none. It continues what the client has read."""
    base = json.loads(created)["response"] if created else {"object": "response"}
    number = json.loads(last).get("sequence_number", -1) + 1 if last else 0
    failed = {**base, "status": "failed", "error": error}
    return "response.failed", json.dumps({"type": "response.failed", "sequence_number": number, "response": failed})


class LiveStream:
    """One producer per scoped fingerprint. Only the producer owns the durable receipt."""

    def __init__(self):
        self.changed = threading.Condition()
        self.headers = None
        self.refusal = None
        self.frames = []
        self.closed = False
        self.readers = 0
        self.gone_at = None
        self.join_wait_started = None
        self.owner_gone = False
        self.given_up = False
        self.terminal = False

    def abandoned(self, disconnected):
        with self.changed:
            self.owner_gone |= disconnected
            if self.given_up:
                return True
            if self.readers or not self.owner_gone:
                self.gone_at = None
                return False
            now = time.monotonic()
            if self.gone_at is None:
                self.gone_at = now
            # Final: the producer now leaves the stream, so nobody may join it any more.
            self.given_up = now - self.gone_at >= READER_GRACE_S
            return self.given_up

    def refuse(self, error, headers=None):
        with self.changed:
            if self.headers is None and self.refusal is None:
                self.refusal = error, dict(headers or {})
                self.changed.notify_all()

    def start(self, headers):
        with self.changed:
            self.headers = dict(headers or {})
            self.join_wait_started = None
            self.changed.notify_all()

    def append(self, event, data):
        with self.changed:
            if not self.given_up:
                self.join_wait_started = None
            self.frames.append((event, data))
            self.terminal = ends_answer(event, data)
            self.changed.notify_all()

    def _failure(self, code):
        """The last event for a reader whose producer left without one, in the protocol of the stream."""
        error = {"message": "Stream producer stopped sending events. Retry the same request.", "code": code}
        kind, data = self.frames[-1] if self.frames else (None, "")
        if kind and kind.startswith("response."):
            return failed_response(next((d for k, d in self.frames if k == "response.created"), ""), data, error)
        return "error", json.dumps({"type": "error", "error": {**error, "retryable": True}})

    def follow(self, handler):
        index = 0
        started = False
        last_progress = time.monotonic()
        handler._joined_status = 499
        handler._joined_outcome = "client_disconnected"
        try:
            while not handler._disconnected():
                with self.changed:
                    if self.refusal is not None:
                        break
                    now = time.monotonic()
                    stalled = now - last_progress >= JOIN_IDLE_S
                    # A producer that gave up has nothing for a new reader, who takes over when it has left.
                    nothing = self.headers is None or (self.given_up and not started)
                    if (
                        not started
                        and not self.closed
                        and self.join_wait_started is not None
                        and now - self.join_wait_started >= MAX_OUTAGE_S
                    ):
                        raise BridgeError(
                            "The original stream is still unavailable. Check the original turn's result.",
                            code="conversation_conflict",
                        )
                    if nothing and not self.closed:
                        if stalled:
                            if self.join_wait_started is None:
                                self.join_wait_started = now
                            error = BridgeError(
                                "Waiting for stream producer headers. Retry the same request.",
                                code="upstream_unavailable",
                            )
                            error.retry_after = 2
                            raise error
                        self.changed.wait(POLL_S)
                        continue
                    if nothing:
                        return False
                    if not started:
                        frame = None
                    elif index < len(self.frames):
                        frame = self.frames[index]
                        index += 1
                    elif self.closed or stalled:
                        if self.terminal:
                            return True
                        if stalled and not self.closed and self.join_wait_started is None:
                            self.join_wait_started = now
                        frame = self._failure("upstream_unavailable" if stalled else "stream_lost")
                    else:
                        self.changed.wait(POLL_S)
                        continue
                last_progress = time.monotonic()
                if not started:
                    handler._start_sse({**self.headers, "x-dot-bridge-replayed": "true"})
                    handler.request.settimeout(STREAM_WRITE_S)
                    started = True
                else:
                    handler._write_sse(frame[1], event=frame[0])
                    event, data = frame
                    if event in ("error", "response.failed") or (event is None and data.startswith('{"error":')):
                        handler._joined_status = 200
                        handler._joined_outcome = "failed"
                        return True
                    if event in ("response.completed", "message_stop") or data == "[DONE]":
                        handler._joined_status = 200
                        handler._joined_outcome = "completed"
                        return True
            if self.refusal is not None:
                error, headers = self.refusal
                handler._send_classified_error(error, headers | {"x-dot-bridge-replayed": "true"})
                handler._joined_status, handler._joined_outcome = 400, "refused"
        except OSError:
            pass
        finally:
            with self.changed:
                self.readers -= 1
        return True


@contextmanager
def live_stream(home, key, handler, *, req=None, principal=None, account=None, plane=None):
    from .provider_bridge import item_hash

    scope = (home.resolve(), key)
    conversation = None
    if req and req.conv_id and req.conv_source != "cache_key":
        conversation = (scope[0], principal, account, plane, req.conv_id, req.agent_name, req.lane)
    if conversation and req.items and req.items[-1].get("role") == "user":
        # A later user message can arrive inside the reconnect grace period. Let the
        # old producer release its receipt and pool locks before taking another slot.
        with _stream_lock:
            older = [s for k, s in _streams.items() if k != scope and s.conversation == conversation]
        for stream in older:
            with stream.changed:
                if (
                    not stream.readers
                    and (
                        len(req.items) > stream.length
                        # An edited message has the same length. A repeat ends with a message that the stream knows.
                        or item_hash(req.items[-1]) not in stream.items
                    )
                    and (stream.owner_gone or stream.disconnected())
                ):
                    stream.given_up = True
                    stream.changed.wait_for(lambda: stream.closed, timeout=2)
    # A non-streaming successor can stop the old producer but cannot join it.
    if not key:
        yield True
        return
    while True:
        with _stream_lock:
            current = _streams.get(scope)
            if current is None:
                handler._live = current = _streams[scope] = LiveStream()
                current.conversation = conversation
                current.length = len(req.items) if req else 0
                current.items = {item_hash(item) for item in req.items} if conversation else set()
                current.disconnected = handler._disconnected if conversation else None
                break
            with current.changed:
                current.readers += 1
                current.gone_at = None
        if current.follow(handler):
            yield False
            return
    try:
        yield True
    except BridgeError as exc:
        if exc.code == PolicyRefusal.code:
            current.refuse(exc)
        raise
    finally:
        with _stream_lock:
            _streams.pop(scope, None)
            handler._live = None
            with current.changed:
                current.closed = True
                current.changed.notify_all()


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


def _registry_rows(home):
    from .worker_plane import _parse_registry

    return _parse_registry(read_shared(home / ".dot_bridge" / "workers" / "registry.json"))


def _worker_index(rows):
    from .worker_plane import short_hash

    index = {}
    for row in rows.values():
        thread, generation = row.get("thread_id"), row.get("generation")
        if isinstance(thread, str) and thread and (generation is None or type(generation) is int):
            key = generation, short_hash(thread, 32)
            index[key] = None if key in index else row
    return index


def saved_worker(home, saved):
    """The thread of a receipt, from the worker registry. The receipt itself keeps only a hash."""
    from .worker_plane import short_hash

    try:
        matches = [
            row
            for row in _registry_rows(home).values()
            if row.get("generation") == saved.get("generation")
            and row.get("thread_id")
            and short_hash(row["thread_id"], 32) == saved.get("thread_hash")
        ]
        return matches[0] if len(matches) == 1 else None
    except (BridgeError, OSError, ValueError, TypeError, KeyError):
        return None


def saved_thread(home, saved):
    worker = saved_worker(home, saved)
    return worker and worker["thread_id"]


def _operator_lookup(home, asb, saved):
    if undispatched(saved):
        return Lookup("not_admitted")
    thread = saved_thread(home, saved)
    return lookup(asb, thread, saved) if thread else Lookup()


def _pending_paths(home, prefix="", locators=()):
    folder = home / ".dot_bridge" / "replay"
    paths = set(folder.glob(prefix + "*.json"))
    paths.update(folder / (ref + ".json") for ref in locators)
    for path in sorted(paths):
        if re.fullmatch("[a-f0-9]{64}", path.stem) and not path.is_symlink():
            yield path


def status(home, asb):
    """Return only redacted references and bounded, public evidence."""
    entries = []
    retired = 0
    try:
        rows = _registry_rows(home)
    except (BridgeError, OSError, ValueError):
        rows = {}
    workers = _worker_index(rows)
    locators = _located_submissions(rows)
    for path in _pending_paths(home, locators=locators):
        located = locators.get(path.stem)
        receipt = Receipt(path, recover_damaged=bool(located))
        if not receipt.data and located:
            receipt.restore_submission(located)
        saved = receipt.data
        watched = bool(saved.get("running_activity") or located and located.get("key") == saved.get("key"))
        if saved.get("state") not in ("submitting", "active") and not (watched and saved.get("phase") == "expired"):
            continue
        try:
            created = saved.get("created_at") or saved.get("first_seen") or path.stat().st_mtime
        except FileNotFoundError:
            continue
        generation, tag = saved.get("generation"), saved.get("thread_hash")
        worker = workers.get((generation, tag)) if type(generation) is int and isinstance(tag, str) else None
        thread = worker and worker["thread_id"]
        result = Lookup()
        if asb is not None:
            if undispatched(saved):
                result = Lookup("not_admitted")
            elif thread:
                result = lookup(asb, thread, saved)
        # Preserve the short identity-resolution window for a lost dispatch reply.
        terminal = result.outcome == "admitted" and result.status in TERMINAL_STATUSES
        if (
            not receipt.restored
            and (
                time.time() - created >= PENDING_TTL
                or terminal
                and (saved.get("turn_id") or time.time() - created >= TTL)
            )
            and not (watched and result.status == "in_progress")
        ):
            try:
                with owned(path.parent, path.stem):
                    current = Receipt(path)
                    if current.reference() != receipt.reference():
                        continue
                    if current.retire(result, asb=asb, thread=thread):
                        retired += 1
                        continue
            except Timeout:
                pass
        phase = saved.get("phase")
        if phase not in ("prepared", "dispatching", "admitted", "tool_delivery", "pause_verification"):
            phase = saved["state"]
        blocked = receipt.delivery_blocked(result)
        action = (
            receipt.command("stop")
            if watched and result.status == "in_progress" and _can_stop(worker)
            else receipt.command()
        )
        entries.append(
            dict(
                ref=receipt.reference(),
                age_s=max(0, int(time.time() - created)),
                phase=phase,
                lookup=result.outcome,
                remote_status=result.status,
                blocked=blocked,
                reconcile_after=receipt.delay(),
                suggested_action=MANUAL_ACTION if blocked else action,
                recovery_requested=not blocked and bool(saved.get("resolve_requested")),
            )
        )
    blocked_count = sum(entry["blocked"] for entry in entries)
    state = "pending" if entries else "idle"
    if blocked_count:
        state = "blocked" if blocked_count == len(entries) else "partial"
    return {"status": state, "pending": entries, "retired": retired}


def pool_status(base):
    """The conversations of the pools of this gateway home that have an open turn."""
    from .affinity import open_intents
    from .profiles import _pool_entries, _resolve_pool

    folder = base.codex_home / ".dot_bridge"
    entries = _pool_entries(folder / "dot-pools.json") if (folder / "dot-pools.json").is_file() else ()
    rows = []
    for entry in entries:
        name = str(entry.get("id"))
        intents = open_intents(folder / "pools" / hashlib.sha256(name.encode()).hexdigest())
        try:
            homes = {m.account: m.profile for m in _resolve_pool(base, name, [entry]).members} if intents else {}
        except BridgeError:
            homes = {}  # A member without a login still leaves its open turns visible.
        for owner, key, since in intents:
            member = homes.get(owner)
            row = dict(
                pool=name, member=member and member.name, waiting_s=max(0, int(time.time() - since)) if since else 0
            )
            receipt = member and Receipt(
                member.codex_home / ".dot_bridge" / "replay" / (key + ".json"),
                recover_missing=True,
                recover_damaged=True,
            )
            if receipt and receipt.data and not undispatched(receipt.data):
                receipt.pooled = member.name
                # The member's status checks the service before offering a stop.
                action = "status" if receipt.restored or receipt.data.get("running_activity") else "resolve"
                row.update(
                    phase=receipt.data.get("phase"), age_s=receipt.age(), suggested_action=receipt.command(action)
                )
            elif member:
                action = "Send the request again. Nothing runs for it, and the gateway starts it anew."
                row.update(phase="unsent", suggested_action=action)
            else:
                action = (
                    "Sign in to the members of this pool, or send the request again until the gateway starts it anew."
                )
                row.update(phase="unknown", suggested_action=action)
            rows.append(row)
    return rows


@contextmanager
def _verified_receipt(home, ref):
    if not re.fullmatch("[a-f0-9]{12}-[a-f0-9]{16}", ref):
        raise ValueError("Invalid reference. Run dot_bridge replay status.")
    matches = list(_pending_paths(home, ref[:12]))
    if not matches:
        try:
            locators = _located_submissions(_registry_rows(home), ref[:12])
        except FileNotFoundError:
            locators = {}
        except (OSError, ValueError) as exc:
            raise BridgeError(
                "Cannot read the worker locator. Restore the worker registry before continuing.", code="invalid_binding"
            ) from exc
        matches = list(_pending_paths(home, ref[:12], locators))
    if len(matches) == 1:
        with claim(home, matches[0].stem, expire=False, recover_missing=True, persist_restored=False) as receipt:
            if (
                receipt.data.get("state") in ("submitting", "active") or receipt.data.get("phase") == "expired"
            ) and receipt.reference() == ref:
                yield receipt
                return
    raise ValueError("Submission missing, ambiguous or changed. Run dot_bridge replay status.")


def _can_stop(worker):
    return (
        worker
        and worker.get("status") not in ("archiving", "archived", "released")
        and (worker.get("environment") or {}).get("mode") in ("managed", "pc_readonly")
    )


def stop(home, ref, asb, *, yes=False):
    """Interrupt only the exact turn verified under the original receipt lock."""
    from .upstream import request_deadline

    with _verified_receipt(home, ref) as prior:
        worker = saved_worker(home, prior.data)
        if not _can_stop(worker):
            raise ValueError("Cannot verify the original worker environment. Check replay status.")
        thread = worker["thread_id"]
        saved = prior.data.copy()
        if saved.get("phase") == "expired":
            saved["phase"] = saved.get("prior_phase")
        found = lookup(asb, thread, saved)
        if (
            not (saved.get("turn_id") or saved.get("client_message_id"))
            or found.status != "in_progress"
            or not found.turn_id
        ):
            raise ValueError("Cannot verify this turn as running. Check replay status.")
        watched = saved.get("running_activity")
        if watched and watched.get("identity") != _digest([saved.get("generation"), thread, found.turn_id]):
            raise ValueError("The verified turn changed. Check replay status before stopping any work.")
        if not yes:
            return dict(
                status="confirmation_required",
                warning="Stopping the turn can leave commands running and files changed.",
                suggested_action=prior.command("stop") + " --yes",
            )
        try:
            with request_deadline(time.monotonic() + 3):
                asb.interrupt_turn(thread, turn_id=found.turn_id)
        except PolicyRefusal:
            raise
        except (BridgeError, OSError, httpx.TransportError):
            pass  # The interrupt may have reached the service. Read its result independently.
        result = lookup(asb, thread, saved | {"turn_id": found.turn_id})
        if result.turn_id == found.turn_id and result.status in TERMINAL_STATUSES:
            prior.retire(result, require_proof=True, asb=asb, thread=thread)
            return dict(
                status="stop_confirmed", remote_status=result.status, suggested_action="Send a new message to continue."
            )
        return dict(
            status="stop_unconfirmed",
            suggested_action="The service did not confirm the stop. Start a new conversation without a worker environment for independent work.",
        )


def resolve(home, ref, asb=None, *, confirm_not_admitted=False):
    with _verified_receipt(home, ref) as receipt:
        if receipt.data.get("phase") == "expired":
            if confirm_not_admitted:
                raise ValueError("An expired request cannot be resubmitted.")
            if left := receipt.settle(home, asb, time.monotonic() + PRIOR_WAIT_S):
                raise receipt.prior_error("is still running" if left.status == "in_progress" else "cannot be verified")
            return dict(status="retired", cleared=False, lookup=receipt.data["phase"])
        result = _operator_lookup(home, asb, receipt.data)
        saved = receipt.data
        if (
            not confirm_not_admitted
            and result.outcome == "admitted"
            and result.status in TERMINAL_STATUSES
            and (saved.get("pooled") or result.status == "completed")
            and receipt.retire(result, require_proof=True, asb=asb, thread=saved_thread(home, saved))
        ):
            return dict(status="retired", cleared=False, lookup="terminal")
        if receipt.retire():
            raise ValueError("The recovery window expired. Check the prior result before starting a new conversation.")
        if result.outcome == "incomplete":
            receipt.save(**saved)
            return dict(
                status="incomplete",
                cleared=False,
                lookup=result.outcome,
                suggested_action="Repeat the lookup to continue the history search.",
            )
        if result.outcome == "not_admitted" and not saved.get("turn_id") and not saved.get("submitted"):
            # Affinity is owned by the gateway, not the CLI. Leave its proof in
            # place until the next conversation request commits the route.
            if saved.get("pooled"):
                receipt.retire(result, require_proof=True)
            else:
                receipt.rejected()
            return {"status": "cleared", "cleared": True, "lookup": result.outcome}
        if confirm_not_admitted:
            raise ValueError("No verified refusal exists. Run dot_bridge replay status before resolving this request.")
        if saved.get("abandoned") and not receipt.detached() and (not saved.get("safe") or saved.get("rebuilt")):
            raise ValueError(
                "The interrupted request cannot resume. Check its result before starting a new conversation."
            )
        if (
            saved.get("pooled")
            and not saved.get("safe")
            and (saved.get("client_message_id") or saved.get("turn_id"))
            and "first_seen" in saved
            and receipt.wait_limit()
        ):
            # The operator can extend observation, never authorize a duplicate.
            now = time.time()
            renewal = dict(first_seen=now, reconcile_at=0, resolve_requested=True)
            if "outage_started" in saved:
                renewal.update(outage_started=now, outage_seconds=0, blocked_until=0)
            receipt.save(**(saved | renewal))
            return dict(
                status="recovery_requested",
                cleared=False,
                lookup=result.outcome,
                suggested_action="Retry the original request to keep checking the same turn.",
            )
        if receipt.delivery_blocked(result):
            return dict(
                status="blocked",
                cleared=False,
                lookup=result.outcome,
                retryable=False,
                retry_safe=False,
                error="No proof of tool delivery or a matching open pause.",
                suggested_action=MANUAL_ACTION,
            )
        if (
            saved.get("phase") in ("tool_delivery", "pause_verification")
            or saved.get("safe")
            or result.outcome == "admitted"
        ):
            receipt.save(**(saved | {"resolve_requested": True, "reconcile_at": 0}))
            return {
                "status": "recovery_requested",
                "cleared": False,
                "lookup": result.outcome,
                "suggested_action": "Retry the original request to reconcile the saved turn.",
            }
        raise ValueError("Cannot prove non-admission. Check the prior result before starting a new conversation.")


if __name__ == "__main__":
    import sys

    from .cli import main

    raise SystemExit(main(["replay", *sys.argv[1:]]))
