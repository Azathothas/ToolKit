# SPDX-License-Identifier: 0BSD
"""Real-time Celsius pubsub client for ChatGPT Dots (/celsius/ws/user) and room turn tracking.

Wire protocol (recon-official-client.md sections 3-4; every name sits in a table below):
- Client frames are JSON arrays of `{id, command}`: connect, subscribe{topic_id, offset?}, unsubscribe, and
  presence{state, metadata?} renewed every 10 s. After 60 s without any frame a presence probe is sent; with no
  frame in the next 15 s the socket is replaced.
- A subscribe reply carries `last_offset`, `recovered` and `catchups`. Catchups are replayed only when
  `recovered` is true; otherwise the caller refetches over REST.
- Room-live state arrives on `calpico-room-live:{room}` after `POST /messaging/rooms/{room}/live` reports
  ready with a `subscription_id`. States of other subscriptions and revisions at or below the last one are
  dropped. Without a state 30 s after ready the activation restarts.

Validates the websocket_url scheme and host before sending credentials. Polling is the fallback.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import random
import re
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any

from websockets.exceptions import ConnectionClosed, WebSocketException

from . import faults, room_outcome, wire
from .auth import AccountPin
from .backend import (
    CHATGPT_ORIGIN,
    ROOM_HEADERS,
    ROOM_MESSAGE_FIELDS,
    DotsBackendClient,
    RoomSendUncertainError,
    dot_display_label,
)
from .errors import BackendError, BridgeError, ValidationError, redact_text
from .messages import is_from_dot, normalize_message
from .network import websocket as ws_connect

log = logging.getLogger("dot_bridge.room")

# Measured defaults; the live values are read through wire.json `ws.topics` (_topic()).
TOPIC_MESSAGING: str = wire.default_value("ws.topics")["messaging"]
TOPIC_ROOM_LIVE_PREFIX: str = wire.default_value("ws.topics")["room_live_prefix"]


def _topic(name: str) -> str:
    return str(wire.table("ws.topics")[name])


def canonical_event(name: str) -> str:
    """The event name this module handles for a server event name (wire.json `ws.event_aliases`)."""
    return str(wire.table("ws.event_aliases").get(name, name))


DEFAULT_MIN_POLL_INTERVAL = 1.5
ALLOWED_WS_HOST_SUFFIXES = (".chatgpt.com", ".openai.com")
ALLOWED_WS_EXACT_HOSTS = frozenset({"chatgpt.com", "openai.com"})

# Celsius command and reply names.
CMD_CONNECT = "connect"
CMD_SUBSCRIBE = "subscribe"
CMD_UNSUBSCRIBE = "unsubscribe"
CMD_PRESENCE = "presence"
PRESENCE_STATE = "foreground"
KNOWN_REPLY_TYPES = frozenset({CMD_CONNECT, CMD_SUBSCRIBE, CMD_UNSUBSCRIBE, CMD_PRESENCE, "error"})

# Event names. The two `celsius-*` and `*-ready` / `*-silence` names are synthetic, raised by this module.
EV_MESSAGE_ADD = "calpico-message-add"
EV_MESSAGE_UPDATE = "calpico-message-update"
EV_HEARTBEAT = "calpico-is-responding-heartbeat"
EV_ROOM_LIVE = "calpico-room-live"
EV_LIVE_STATE = "calpico-room-live-state"
EV_LIVE_ERROR = "calpico-room-live-error"
EV_LIVE_READY = "calpico-room-live-ready"
EV_SUBSCRIBED = "celsius-subscribed"
EV_MISSED = "celsius-missed"
EV_SILENCE = "celsius-silence-timeout"
KNOWN_EVENTS = frozenset(
    {
        EV_MESSAGE_ADD,
        EV_MESSAGE_UPDATE,
        "calpico-message-delete",
        EV_HEARTBEAT,
        EV_ROOM_LIVE,
        EV_LIVE_STATE,
        EV_LIVE_ERROR,
        EV_LIVE_READY,
        "calpico-room-read",
        "calpico-room-read-receipt",
        "heartbeat",
        "ping",
        "message",
    }
)
MESSAGE_EVENTS = frozenset({EV_MESSAGE_ADD, EV_MESSAGE_UPDATE, "calpico-message-delete", EV_MISSED})

# Room-live state fields (wire.json `ws.live_fields`) and values.
LIVE_FIELDS: wire.WireMap = wire.WireMap("ws.live_fields")
TURN_ACTIVE_STATUSES = frozenset({"in_progress"})
TURN_TERMINAL_STATUSES = frozenset({"completed", "failed", "interrupted"})
TURN_COMPLETED = "completed"
# The first state after subscribing reports the thread still attaching, with no turn id yet.
STREAM_ATTACHING = "attaching"
# Observed on Dot replies to a room message (2026-12-14). Other values are kept and logged once: the turn
# boundary, not the trigger, decides which messages belong to our turn.
REPLY_TURN_TRIGGERS = frozenset({"chatgpt_messaging"})

PRESENCE_INTERVAL = 10.0
SILENCE_PROBE_AFTER = 60.0
PROBE_REPLY_TIMEOUT = 15.0
LIVE_STATE_RESTART_AFTER = 30.0
RECONNECT_BASE = 1.0
RECONNECT_CAP = 30.0
LIVE_READY_TIMEOUT = 8.0
DEFAULT_QUIET_SECONDS = 6.0
DEFAULT_FINAL_GRACE = 5.0

_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_unknown_seen: set[str] = set()
_unknown_lock = threading.Lock()


_room_counts: dict = {}
_room_pending: dict = {}
_room_timers: dict = {}


def room_drift_counters(home) -> dict[str, int]:
    with _unknown_lock:
        return dict(_room_counts.get(home, {}))


def _record_room_drift(backend, kind: str):
    from pathlib import Path

    home = getattr(getattr(backend, "auth", None), "codex_home", None)
    if not isinstance(home, Path):
        return
    key = "ws:" + kind
    with _unknown_lock:
        for by_home in (_room_counts, _room_pending):
            counts = by_home.setdefault(home, {})
            counts[key] = counts.get(key, 0) + 1
        if home not in _room_timers:
            timer = threading.Timer(0.5, flush_room_drift, args=(home,))
            timer.daemon = True
            _room_timers[home] = timer
            timer.start()


def flush_room_drift(home) -> None:
    """Flush one detached batch outside the receive loop. Retry contention on the next flush."""
    from filelock import Timeout

    from .worker_plane import add_drift

    with _unknown_lock:
        timer = _room_timers.pop(home, None)
        if timer is not None:
            timer.cancel()
        delta = _room_pending.pop(home, {})
    if not delta:
        return
    try:
        add_drift(home / ".dot_bridge" / "workers", delta)
    except (OSError, Timeout):
        with _unknown_lock:
            pending = _room_pending.setdefault(home, {})
            for label, count in delta.items():
                pending[label] = pending.get(label, 0) + count


def note_unknown(kind: str, name: Any, backend=None) -> None:
    """Log an unrecognised wire name once per process. Names only, never payloads or ids."""
    if backend is not None:
        _record_room_drift(backend, kind)
    text = str(name).split(":", 1)[0] if name is not None else "<none>"
    if not _NAME_RE.match(text):
        text = "<unprintable>"
    key = f"{kind}:{text}"
    with _unknown_lock:
        if key in _unknown_seen:
            return
        _unknown_seen.add(key)
    log.info("dot_bridge: unrecognised celsius %s %r", kind, text)


def id_hash(value: str) -> str:
    """A short stable digest for persisting or comparing ids without storing them."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def jittered_backoff(attempt: int, *, base: float = RECONNECT_BASE, cap: float = RECONNECT_CAP) -> float:
    ceiling = min(cap, base * (2 ** max(0, attempt)))
    return ceiling * (0.5 + random.random() * 0.5)


def room_live_topic(room_id: str) -> str:
    return f"{_topic('room_live_prefix')}{room_id}"


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def validate_ws_url(ws_url: str) -> str:
    """Validate WebSocket URL before sending Bearer credentials to it."""
    parsed = urllib.parse.urlparse(ws_url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValidationError("WebSocket URL is missing a host.")
    if _is_loopback_host(host):
        if scheme not in ("ws", "wss"):
            raise ValidationError(f"Invalid loopback WebSocket scheme: {scheme!r}")
        return ws_url
    if scheme != "wss":
        raise ValidationError(f"Refusing non-TLS WebSocket URL scheme: {scheme!r}")
    if host in ALLOWED_WS_EXACT_HOSTS or any(host.endswith(suf) for suf in ALLOWED_WS_HOST_SUFFIXES):
        return ws_url
    raise ValidationError(f"Refusing to send ChatGPT credentials to untrusted WebSocket host: {host!r}")


@dataclass(frozen=True)
class PushEvent:
    topic: str
    event_type: str
    room_id: str | None
    payload: dict[str, Any]
    offset: str | int | None = None
    outer_type: str | None = None
    is_throttled: bool = False
    server_notice: str | None = None
    threads: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    subscription_id: str | None = None
    revision: int | None = None
    recovered: bool | None = None
    # False on every event of a decoded frame but its last: consumers classify a frame as a whole.
    batch_end: bool = field(default=True, compare=False)
    # Every typed notice in the event's envelopes, each with its own message ID and references.
    notices: tuple[room_outcome.PushNotice, ...] = field(default=(), compare=False)


def event_notices(ev: PushEvent) -> tuple[room_outcome.PushNotice, ...]:
    """The typed notices an event carries. An event built without envelopes falls back to its single code."""
    if ev.notices:
        return ev.notices
    return (room_outcome.push_notice(ev.server_notice, ev.payload, ev.room_id),) if ev.server_notice else ()


def notice_in_room(notice: room_outcome.PushNotice, ev: PushEvent, room_id: str) -> bool:
    """A notice counts for this room when its own envelope's room (else the event's) is this room or none."""
    owner = notice.room if notice.room is not None else ev.room_id
    return owner in (None, room_id)


def build_celsius_subscribe_batch(
    *,
    room_id: str | None = None,
    last_offset: str | int | None = None,
    offsets: dict[str, str | int] | None = None,
) -> list[dict[str, Any]]:
    """Build the Celsius connect + subscribe command batch. `offsets` maps topic -> resume offset."""
    resume = dict(offsets or {})
    if last_offset is not None:
        resume.setdefault(_topic("messaging"), last_offset)
    topics = [_topic("messaging")] + ([room_live_topic(room_id)] if room_id else [])
    batch: list[dict[str, Any]] = [
        {
            "id": 1,
            "command": {"type": CMD_CONNECT, "presence": {"type": CMD_PRESENCE, "state": PRESENCE_STATE}},
        }
    ]
    for n, topic in enumerate(topics, start=2):
        cmd: dict[str, Any] = {"type": CMD_SUBSCRIBE, "topic_id": topic}
        if resume.get(topic) is not None:
            cmd["offset"] = str(resume[topic])
        batch.append({"id": n, "command": cmd})
    return batch


def _extract_server_notice(body: dict[str, Any]) -> str | None:
    """The typed notice of one envelope (room_outcome.envelope_notices, the REST rule per message)."""
    return room_outcome.primary_code(n.code for n in room_outcome.envelope_notices(body))


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _parse_single_frame_obj(frame: dict[str, Any], *, backend=None, _depth: int = 0) -> list[PushEvent]:
    """Parse one Celsius message/reply/error dictionary into PushEvent(s)."""
    if frame.get("type") == "error" and "error" in frame:
        err_msg = redact_text(str(frame.get("error") or "Celsius WebSocket error"))
        raise BackendError(f"Celsius WebSocket command error (id={frame.get('id')}): {err_msg}")

    if "reply" in frame and isinstance(frame.get("reply"), dict):
        reply = frame["reply"]
        if reply.get("type") == "error" or reply.get("error"):
            err_msg = redact_text(str(reply.get("error") or "Celsius command reply error"))
            raise BackendError(f"Celsius WebSocket reply error (id={frame.get('id')}): {err_msg}")
        reply_type = reply.get("type")
        if reply_type not in KNOWN_REPLY_TYPES:
            note_unknown("reply", reply_type, backend)
        events: list[PushEvent] = []
        if reply_type == CMD_SUBSCRIBE:
            topic_id = str(reply.get("topic_id") or "")
            room = topic_id.split(":", 1)[1] if topic_id.startswith(_topic("room_live_prefix")) else None
            recovered = reply.get("recovered") if isinstance(reply.get("recovered"), bool) else None
            catchups = reply.get("catchups")
            if recovered is True and isinstance(catchups, list) and _depth < 2:
                for item in catchups:
                    if isinstance(item, dict):
                        events.extend(_parse_single_frame_obj(item, backend=backend, _depth=_depth + 1))
            elif recovered is False:
                # The server could not replay from our offset; the caller must refetch over REST.
                events.append(PushEvent(topic_id, EV_MISSED, room, reply, recovered=False))
            events.append(
                PushEvent(topic_id, EV_SUBSCRIBED, room, reply, offset=reply.get("last_offset"), recovered=recovered)
            )
        return events

    topic = str(frame.get("topic_id") or frame.get("topic") or frame.get("channel") or "")
    outer_body = frame.get("payload") if "payload" in frame else frame.get("data")
    if isinstance(outer_body, str):
        try:
            outer_body = json.loads(outer_body)
        except ValueError:
            outer_body = {"raw": outer_body}
    if not isinstance(outer_body, dict):
        outer_body = frame

    # Unwrap double-nested Celsius payload.payload while preserving flat-frame compatibility.
    outer_type: str | None = None
    body = outer_body
    nested = outer_body.get("payload")
    if isinstance(nested, str):
        try:
            parsed_nested = json.loads(nested)
            if isinstance(parsed_nested, dict):
                nested = parsed_nested
        except ValueError:
            pass
    if isinstance(nested, dict):
        outer_type = str(outer_body.get("type") or "") or None
        body = nested

    event_type = str(
        body.get("type")
        or body.get("event_type")
        or outer_type
        or frame.get("event_type")
        or frame.get("type")
        or "unknown"
    )
    event_type = canonical_event(event_type)
    if event_type not in KNOWN_EVENTS:
        note_unknown("event", event_type, backend)
    room_id = (
        body.get("room_id")
        or body.get("messaging_room_id")
        or (body.get("message", {}).get("room_id") if isinstance(body.get("message"), dict) else None)
        or outer_body.get("room_id")
        or outer_body.get("messaging_room_id")
    )
    if room_id is None and topic.startswith(_topic("room_live_prefix")):
        room_id = topic.split(":", 1)[1]
    offset = frame.get("offset") if "offset" in frame else (outer_body.get("offset") or body.get("offset"))
    is_throttled = bool(body.get(LIVE_FIELDS["is_throttled"]) or outer_body.get(LIVE_FIELDS["is_throttled"]))
    # Each envelope owns its own message and room; an inner notice never hides an outer one (room_outcome).
    event_room = str(room_id) if room_id is not None else None
    inner = room_outcome.envelope_notices(body, room=event_room)
    outer = room_outcome.envelope_notices(outer_body, room=event_room) if outer_body is not body else ()
    notices = tuple(dict.fromkeys((*outer, *inner)))
    codes = [n.code for n in (*inner, *outer)]
    server_notice = room_outcome.DAILY if room_outcome.DAILY in codes else next(iter(codes), None)
    raw_threads = body.get(LIVE_FIELDS["threads"])
    threads = tuple(t for t in raw_threads if isinstance(t, dict)) if isinstance(raw_threads, list) else ()
    sub_id = body.get(LIVE_FIELDS["subscription_id"])

    return [
        PushEvent(
            topic=topic,
            event_type=event_type,
            room_id=str(room_id) if room_id is not None else None,
            payload=body,
            offset=offset,
            outer_type=outer_type,
            is_throttled=is_throttled,
            server_notice=server_notice,
            notices=notices,
            threads=threads,
            subscription_id=str(sub_id) if isinstance(sub_id, str) and sub_id else None,
            revision=_int_or_none(body.get(LIVE_FIELDS["revision"])),
        )
    ]


def parse_ws_frames(raw: str | bytes, *, backend=None) -> list[PushEvent]:
    """Parse a Celsius WebSocket frame (JSON array batch or single object) into PushEvent list."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    events: list[PushEvent] = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                events.extend(_parse_single_frame_obj(item, backend=backend))
    elif isinstance(parsed, dict):
        events = _parse_single_frame_obj(parsed, backend=backend)
    return [replace(ev, batch_end=False) for ev in events[:-1]] + events[-1:]


def parse_ws_frame(raw: str | bytes) -> PushEvent | None:
    """Convenience wrapper returning the first PushEvent from a single-event frame."""
    events = parse_ws_frames(raw)
    return events[0] if events else None


class CelsiusLiveness:
    """Presence renewal and silence detection for one socket. Pure: the caller supplies the clock."""

    def __init__(
        self,
        now: float,
        *,
        presence_interval: float = PRESENCE_INTERVAL,
        silence_probe_after: float = SILENCE_PROBE_AFTER,
        probe_reply_timeout: float = PROBE_REPLY_TIMEOUT,
    ) -> None:
        self.presence_interval = presence_interval
        self.silence_probe_after = silence_probe_after
        self.probe_reply_timeout = probe_reply_timeout
        self.last_frame = now
        self.last_presence = now
        self.probe_at: float | None = None

    def on_frame(self, now: float) -> None:
        self.last_frame = now
        self.probe_at = None

    def action(self, now: float) -> str | None:
        """Return "replace", "probe", "presence" or None."""
        if self.probe_at is not None:
            if now - self.probe_at >= self.probe_reply_timeout:
                return "replace"
        elif now - self.last_frame >= self.silence_probe_after:
            return "probe"
        if now - self.last_presence >= self.presence_interval:
            return "presence"
        return None

    def sent_presence(self, now: float, *, probe: bool = False) -> None:
        self.last_presence = now
        if probe:
            self.probe_at = now

    def seconds_to_next(self, now: float) -> float:
        due = [self.last_presence + self.presence_interval]
        if self.probe_at is not None:
            due.append(self.probe_at + self.probe_reply_timeout)
        else:
            due.append(self.last_frame + self.silence_probe_after)
        return max(0.0, min(due) - now)


class _LiveActivation:
    """Keeps POST /messaging/rooms/{room}/live open for one socket and reports its subscription id."""

    def __init__(self, backend: DotsBackendClient, room_id: str, clock: Callable[[], float]) -> None:
        self.backend = backend
        self.room_id = room_id
        self.clock = clock
        self.stop = threading.Event()
        self.ready: deque[dict[str, Any]] = deque()
        self.last_state_at: float | None = None
        self._ready_at: float | None = None
        self._restart = threading.Event()

    def note_state(self) -> None:
        self.last_state_at = self.clock()

    def check_stale(self) -> None:
        ready_at = self._ready_at
        if ready_at is None:
            return
        last = self.last_state_at
        if (last is None or last < ready_at) and self.clock() - ready_at >= LIVE_STATE_RESTART_AFTER:
            self._ready_at = None
            self._restart.set()

    def run(self) -> None:
        attempt = 0
        while not self.stop.is_set():
            self._restart.clear()
            local_stop = threading.Event()

            def _relay(local_stop: threading.Event = local_stop) -> None:
                while not (self.stop.is_set() or self._restart.is_set()):
                    if self.stop.wait(0.5):
                        break
                local_stop.set()

            relay = threading.Thread(target=_relay, daemon=True)
            relay.start()
            try:
                for ev in self.backend.iter_room_live_sse(self.room_id, timeout=30.0, stop_event=local_stop):
                    if ev.get("type") == EV_LIVE_READY:
                        self._ready_at = self.clock()
                        self.ready.append(ev)
                        attempt = 0
                    elif ev.get("event") not in (None, "ping", "heartbeat") and ev.get("type") not in KNOWN_EVENTS:
                        note_unknown("live-sse", ev.get("type") or ev.get("event"), self.backend)
            except Exception as exc:
                log.debug("dot_bridge: room live activation ended (%s)", type(exc).__name__)
            local_stop.set()
            relay.join(timeout=1.0)
            if self.stop.is_set():
                return
            self.stop.wait(jittered_backoff(attempt))
            attempt += 1


class DotsWsClient:
    """Synchronous WebSocket event stream over /celsius/ws/user."""

    def __init__(
        self,
        backend: DotsBackendClient,
        *,
        ws_connector: Callable[..., Any] | None = None,
        activate_room_live: bool = True,
        clock: Callable[[], float] | None = None,
        presence_interval: float = PRESENCE_INTERVAL,
        silence_probe_after: float = SILENCE_PROBE_AFTER,
        probe_reply_timeout: float = PROBE_REPLY_TIMEOUT,
    ) -> None:
        self.backend = backend
        self._pin = backend._pin if isinstance(backend, DotsBackendClient) else AccountPin()
        self._ws_connect = ws_connector or ws_connect
        self.activate_room_live = activate_room_live
        self.clock = clock or time.monotonic
        self.presence_interval = presence_interval
        self.silence_probe_after = silence_probe_after
        self.probe_reply_timeout = probe_reply_timeout

    def _activate_live_background(self, room_id: str) -> _LiveActivation:
        act = _LiveActivation(self.backend, room_id, self.clock)
        threading.Thread(target=act.run, name="dot-bridge-room-live", daemon=True).start()
        return act

    def stream_events(
        self,
        *,
        room_id: str | None = None,
        last_offset: str | int | None = None,
        timeout_seconds: float | None = None,
        cancel_event: threading.Event | None = None,
        recv_timeout: float = 1.0,
        offsets: dict[str, str | int] | None = None,
    ) -> Iterator[PushEvent]:
        """Connect, subscribe, keep presence alive and yield PushEvents until close, deadline or cancel."""
        ws_url = validate_ws_url(self.backend.get_ws_url())
        self._pin.check(self.backend.auth.read(refresh_if_expired=False))
        creds = self._pin.check(self.backend.auth.read(refresh_if_expired=True))
        headers = {
            "Authorization": f"Bearer {creds.access_token}",
            wire.table("backend.headers")["account_id"]: creds.account_id,
            ROOM_HEADERS["expected_account"]: creds.account_id,
            "User-Agent": self.backend.user_agent,
            "Origin": CHATGPT_ORIGIN,
        }
        clock = self.clock
        deadline = (clock() + timeout_seconds) if timeout_seconds is not None else None
        activation: _LiveActivation | None = None
        batch = build_celsius_subscribe_batch(room_id=room_id, last_offset=last_offset, offsets=offsets)
        topics = [b["command"]["topic_id"] for b in batch if b["command"]["type"] == CMD_SUBSCRIBE]
        next_id = len(batch) + 1

        try:
            generation = faults.check_connection()
            with (
                self._ws_connect(ws_url, additional_headers=headers, open_timeout=15) as sock,
                faults.watch_socket(getattr(sock, "socket", None), generation),
            ):
                peer_closed = False
                try:
                    sock.send(json.dumps(batch))
                    if room_id and self.activate_room_live:
                        activation = self._activate_live_background(room_id)
                    liveness = CelsiusLiveness(
                        clock(),
                        presence_interval=self.presence_interval,
                        silence_probe_after=self.silence_probe_after,
                        probe_reply_timeout=self.probe_reply_timeout,
                    )
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            return
                        now = clock()
                        if deadline is not None and now >= deadline:
                            return
                        while activation is not None and activation.ready:
                            ready = activation.ready.popleft()
                            sub = ready.get(LIVE_FIELDS["subscription_id"])
                            yield PushEvent(
                                room_live_topic(room_id or ""),
                                EV_LIVE_READY,
                                room_id,
                                {"type": EV_LIVE_READY},
                                subscription_id=str(sub) if isinstance(sub, str) and sub else None,
                            )
                        if activation is not None:
                            activation.check_stale()
                        action = liveness.action(now)
                        if action == "replace":
                            log.info("dot_bridge: celsius silence timeout; replacing socket")
                            peer_closed = True
                            yield PushEvent("", EV_SILENCE, room_id, {"type": EV_SILENCE})
                            return
                        if action in ("presence", "probe"):
                            cmd = {"type": CMD_PRESENCE, "state": PRESENCE_STATE}
                            sock.send(json.dumps([{"id": next_id, "command": cmd}]))
                            next_id += 1
                            liveness.sent_presence(now, probe=action == "probe")
                        wait_slice = max(0.05, min(recv_timeout, liveness.seconds_to_next(now)))
                        if deadline is not None:
                            wait_slice = max(0.05, min(wait_slice, deadline - now))
                        try:
                            raw = sock.recv(timeout=wait_slice)
                        except TimeoutError:
                            continue
                        except ConnectionClosed:
                            peer_closed = True
                            return
                        if raw is None:
                            peer_closed = True
                            return
                        liveness.on_frame(clock())
                        for ev in parse_ws_frames(raw, backend=self.backend):
                            if activation is not None and ev.event_type == EV_LIVE_STATE:
                                activation.note_state()
                            yield ev
                finally:
                    if not peer_closed:
                        unsub = [
                            {"id": next_id + i, "command": {"type": CMD_UNSUBSCRIBE, "topic_id": t}}
                            for i, t in enumerate(topics)
                        ]
                        try:
                            sock.send(json.dumps(unsub))
                        except Exception:  # noqa: BLE001 - the socket may already be gone; closing follows.
                            pass
        finally:
            if activation is not None:
                activation.stop.set()
            flush_room_drift(getattr(self.backend.auth, "codex_home", None))


def wait_for_dot_reply(
    backend: DotsBackendClient,
    *,
    dot: dict[str, Any],
    room_id: str,
    after: str,
    wait_seconds: float,
    reply_root_message_id: str | None = None,
    names: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str, dict[str, Any]], None] | None = None,
    ws_client: DotsWsClient | None = None,
    use_websocket: bool = True,
    max_ws_reconnects: int = 1,
    initial_poll_interval: float = 2.0,
    max_poll_interval: float = 8.0,
    min_poll_interval: float = DEFAULT_MIN_POLL_INTERVAL,
    sleep_fn: Callable[[float], None] | None = None,
    telemetry_out: dict[str, Any] | None = None,
    turn_post_id: str | None = None,
    evidence: room_outcome.TurnEvidence | None = None,
) -> list[dict[str, Any]]:
    """Wait for a Dot reply newer than `after`, preferring WS push with reconnect + polling fallback.

    `after` is the pagination cursor. `turn_post_id` is the post whose turn this is (default: the reply
    root, else `after`). A caller reading one turn across several waits passes the same `evidence`.
    `telemetry_out` receives the shared verdict: `server_notice`, `server_notices` and `outcome`.
    """
    if evidence is None:
        evidence = room_outcome.TurnEvidence(turn_post_id or reply_root_message_id or after)
    try:
        return _wait_for_dot_reply(
            backend,
            dot=dot,
            room_id=room_id,
            after=after,
            wait_seconds=wait_seconds,
            reply_root_message_id=reply_root_message_id,
            names=names,
            cancel_event=cancel_event,
            on_progress=on_progress,
            ws_client=ws_client,
            use_websocket=use_websocket,
            max_ws_reconnects=max_ws_reconnects,
            initial_poll_interval=initial_poll_interval,
            max_poll_interval=max_poll_interval,
            min_poll_interval=min_poll_interval,
            sleep_fn=sleep_fn,
            telemetry_out=telemetry_out,
            evidence=evidence,
        )
    finally:
        if telemetry_out is not None:
            verdict = evidence.outcome()
            telemetry_out["outcome"] = verdict.kind
            if verdict.notices:
                telemetry_out["server_notices"] = list(verdict.notices)
                telemetry_out["server_notice"] = verdict.primary


def _wait_for_dot_reply(
    backend: DotsBackendClient,
    *,
    dot: dict[str, Any],
    room_id: str,
    after: str,
    wait_seconds: float,
    reply_root_message_id: str | None,
    names: dict[str, str] | None,
    cancel_event: threading.Event | None,
    on_progress: Callable[[str, dict[str, Any]], None] | None,
    ws_client: DotsWsClient | None,
    use_websocket: bool,
    max_ws_reconnects: int,
    initial_poll_interval: float,
    max_poll_interval: float,
    min_poll_interval: float,
    sleep_fn: Callable[[float], None] | None,
    telemetry_out: dict[str, Any] | None,
    evidence: room_outcome.TurnEvidence,
) -> list[dict[str, Any]]:
    author_map = names if names is not None else backend.get_room_authors(room_id, dot)
    dot_name = dot_display_label(dot)
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    sleeper = sleep_fn or time.sleep

    current: list[dict[str, Any]] = []

    def _check_messages(*, initial=False) -> tuple[bool, list[dict[str, Any]]]:
        # Only a deliberate zero-wait probe may read without a deadline.
        probe = initial and wait_seconds <= 0
        if not probe and (time.monotonic() >= deadline or (cancel_event and cancel_event.is_set())):
            return False, current
        options = {} if probe else {"deadline": deadline}
        if reply_root_message_id is not None:
            options["reply_root_message_id"] = reply_root_message_id

        def select(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return evidence.select(
                rows,
                author_map,
                dot_name,
                waiting=True,
                scoped=reply_root_message_id is not None,
                cursor=after,
                from_dot=is_from_dot,
            )

        raw_items = select(read_with_partial(backend, select, room_id, after, **options))
        replied = any(is_from_dot(m, author_map, dot_name) for m in raw_items)
        normalized = [normalize_message(m, author_map, dot_name=dot_name) for m in raw_items]
        return replied, normalized

    replied, current = _check_messages(initial=True)
    if replied or time.monotonic() >= deadline:
        return current

    if use_websocket:
        client = ws_client or DotsWsClient(backend)
        last_offset: str | int | None = None
        changed = False
        for attempt in range(max(0, max_ws_reconnects) + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.05 or (cancel_event is not None and cancel_event.is_set()):
                break
            try:
                for ev in client.stream_events(
                    room_id=room_id,
                    last_offset=last_offset,
                    # A reply can land between the first read and subscription. Bound the
                    # push-only interval so a missed frame never consumes the entire deadline.
                    timeout_seconds=min(remaining, 5.0),
                    cancel_event=cancel_event,
                ):
                    if ev.offset is not None:
                        last_offset = ev.offset
                    if cancel_event is not None and cancel_event.is_set():
                        return current
                    if telemetry_out is not None and ev.is_throttled:
                        telemetry_out["is_throttled"] = True
                    # Each notice is judged by its own envelope's room, before the event's room check.
                    for notice in event_notices(ev):
                        if notice_in_room(notice, ev, room_id):
                            evidence.add_push(notice)
                    if ev.room_id and ev.room_id != room_id:
                        if ev.batch_end and changed:
                            changed = False
                            replied, current = _check_messages()
                            if replied:
                                return current
                        continue
                    if ev.event_type in ("calpico-is-responding-heartbeat", "calpico-room-live-state"):
                        if on_progress:
                            progress_msg = (
                                ev.payload.get("text")
                                or ev.payload.get("status")
                                or ev.payload.get("turn_status")
                                or "Dot is responding"
                            )
                            on_progress(str(progress_msg), ev.payload)
                    elif ev.event_type in ("calpico-message-add", "calpico-message-update"):
                        changed = True
                    # Classify every notice in a decoded frame before acting on any message in it.
                    if ev.batch_end and changed:
                        changed = False
                        replied, current = _check_messages()
                        if replied:
                            return current
                changed = False
                replied, current = _check_messages()
                if replied or time.monotonic() >= deadline or (cancel_event and cancel_event.is_set()):
                    return current
                # Clean socket close before deadline: reconnect with last_offset if retries remain.
                if attempt < max_ws_reconnects:
                    continue
                break
            except (BridgeError, WebSocketException, OSError, TimeoutError, RuntimeError):
                if attempt < max_ws_reconnects and last_offset is not None:
                    continue
                if on_progress:
                    on_progress("WebSocket unavailable; falling back to polling", {"fallback": "polling"})
                break

    floor = max(0.05, float(min_poll_interval))
    poll_interval = max(floor, initial_poll_interval)
    step = 0
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            break
        remaining = deadline - time.monotonic()
        jitter = poll_interval * (0.8 + random.random() * 0.4)
        wait_chunk = min(remaining, jitter)
        if wait_chunk > 0:
            if cancel_event is not None:
                if cancel_event.wait(timeout=wait_chunk):
                    break
            else:
                sleeper(wait_chunk)
        if time.monotonic() >= deadline:
            break
        step += 1
        if on_progress:
            on_progress(f"Polling Dot room (attempt {step})", {"poll_attempt": step})
        replied, current = _check_messages()
        if replied:
            return current
        poll_interval = min(poll_interval * 1.35, max_poll_interval)

    return current


# --- Room turn tracking -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveSnapshot:
    known: bool = False
    active: bool = False
    threads: tuple[dict[str, Any], ...] = ()
    message_seq: int = 0
    ws_failed: bool = False
    live_error: str | None = None
    is_throttled: bool = False
    server_notice: str | None = None

    push_notices: tuple[room_outcome.PushNotice, ...] = ()

    @property
    def attached(self) -> bool:
        """A view that can serve as the pre-send baseline: every thread attached, not still attaching."""
        return (
            self.known
            and bool(self.threads)
            and all(t.get(LIVE_FIELDS["stream_state"]) != STREAM_ATTACHING for t in self.threads)
        )

    def turn_ids(self) -> frozenset[str]:
        return frozenset(
            str(t[LIVE_FIELDS["turn_id"]]) for t in self.threads if isinstance(t.get(LIVE_FIELDS["turn_id"]), str)
        )

    def thread_for(self, turn_id: str) -> dict[str, Any] | None:
        return next((t for t in self.threads if t.get(LIVE_FIELDS["turn_id"]) == turn_id), None)


def thread_is_active(thread: dict[str, Any]) -> bool:
    """Unknown statuses count as active unless is_active is false: waiting longer beats a partial answer."""
    is_active = thread.get(LIVE_FIELDS["is_active"])
    status = thread.get(LIVE_FIELDS["turn_status"])
    if is_active is True or status in TURN_ACTIVE_STATUSES:
        return True
    return not (is_active is False or status is None or status in TURN_TERMINAL_STATUSES)


def thread_is_terminal(thread: dict[str, Any], *, backend=None) -> bool:
    status = thread.get(LIVE_FIELDS["turn_status"])
    if status in TURN_TERMINAL_STATUSES:
        return True
    if status is not None and status not in TURN_ACTIVE_STATUSES:
        note_unknown("turn_status", status, backend)
        return thread.get(LIVE_FIELDS["is_active"]) is False
    return False


class RoomLiveWatcher:
    """One background Celsius subscription for a room: live turn state plus a message activity counter."""

    MAX_FAILURES_BEFORE_DEGRADED = 2

    def __init__(
        self,
        backend: DotsBackendClient,
        room_id: str,
        *,
        ws_client: DotsWsClient | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.backend = backend
        self.room_id = room_id
        self.client = ws_client or DotsWsClient(backend)
        self.clock = clock or time.monotonic
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._snap = LiveSnapshot()
        self._our_sub: str | None = None
        self._last_rev: dict[str, int] = {}
        self._offsets: dict[str, str | int] = {}

    def start(self) -> RoomLiveWatcher:
        self._thread = threading.Thread(target=self._run, name="dot-bridge-room-watch", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        flush_room_drift(getattr(getattr(self.backend, "auth", None), "codex_home", None))

    def __enter__(self) -> RoomLiveWatcher:
        return self.start()

    def __exit__(self, *args: object) -> None:
        self.close()

    def snapshot(self) -> LiveSnapshot:
        with self._cond:
            return self._snap

    def wait_change(self, seq: int, timeout: float) -> None:
        """Wait until the message counter or live state changes, or `timeout` elapses."""
        with self._cond:
            if self._snap.message_seq == seq and not self._stop.is_set():
                self._cond.wait(timeout=max(0.0, timeout))

    def _update(self, **changes: Any) -> None:
        with self._cond:
            values = {f: getattr(self._snap, f) for f in self._snap.__dataclass_fields__}
            values.update(changes)
            self._snap = LiveSnapshot(**values)
            self._cond.notify_all()

    def begin_post(self) -> None:
        with self._cond:
            self._update(server_notice=None, push_notices=())

    def _record_notice(self, ev: PushEvent) -> None:
        # Each notice is judged by its own envelope's room (room_outcome.envelope_notices).
        notices = [n for n in event_notices(ev) if notice_in_room(n, ev, self.room_id)]
        with self._cond:
            fresh = tuple(room_outcome.stamped(n) for n in notices if n not in self._snap.push_notices)
            if fresh:
                code = room_outcome.primary_code(n.code for n in notices)
                self._update(server_notice=code, push_notices=(*self._snap.push_notices, *fresh))

    def _bump(self) -> None:
        self._update(message_seq=self._snap.message_seq + 1)

    def _apply(self, frame: list[PushEvent]) -> None:
        """Apply a decoded frame at once: a reader never sees a message without the notices beside it."""
        with self._cond:
            for ev in frame:
                self.handle(ev)
            frame.clear()

    def handle(self, ev: PushEvent) -> None:
        """Apply one event. Public so tests can drive the tracker without a socket."""
        if ev.offset is not None and ev.topic == _topic("messaging"):
            self._offsets[_topic("messaging")] = ev.offset
        # Any event type may carry a typed notice. It counts once the event passes the same checks as its
        # state: this room, and for live state also our subscription and a newer revision (room_outcome).
        if ev.event_type == EV_LIVE_READY:
            if ev.room_id in (None, self.room_id):
                self._our_sub = ev.subscription_id
                self._record_notice(ev)
            return
        if ev.event_type == EV_LIVE_STATE and ev.room_id not in (None, self.room_id):
            # Another room's live state: its subscription and revision are not ours.
            return
        if ev.event_type == EV_LIVE_ERROR and ev.room_id not in (None, self.room_id):
            self._record_notice(ev)
            return
        if ev.event_type == EV_LIVE_STATE:
            sub = ev.subscription_id or ""
            if self._our_sub and sub and sub != self._our_sub:
                return
            if ev.revision is not None:
                if ev.revision <= self._last_rev.get(sub, -1):
                    return
                self._last_rev[sub] = ev.revision
            self._record_notice(ev)
            self._update(
                known=True,
                threads=ev.threads,
                active=any(thread_is_active(t) for t in ev.threads),
                live_error=None,
                is_throttled=self._snap.is_throttled or ev.is_throttled,
            )
            return
        if ev.event_type == EV_LIVE_ERROR:
            self._record_notice(ev)
            code = ev.payload.get(LIVE_FIELDS["code"])
            self._update(known=False, active=False, live_error=str(code) if isinstance(code, str) else "error")
            return
        if ev.event_type in MESSAGE_EVENTS or (ev.event_type == EV_SUBSCRIBED and ev.topic == _topic("messaging")):
            self._record_notice(ev)
            if ev.event_type in MESSAGE_EVENTS and ev.room_id not in (None, self.room_id):
                return
            self._bump()
            return
        # Heartbeats and other event types: their notices count, their state is not tracked here.
        self._record_notice(ev)

    def _run(self) -> None:
        attempt = 0
        failures = 0
        while not self._stop.is_set():
            fatal = False
            frame: list[PushEvent] = []
            try:
                for ev in self.client.stream_events(
                    room_id=self.room_id,
                    timeout_seconds=None,
                    cancel_event=self._stop,
                    recv_timeout=0.5,
                    offsets=dict(self._offsets),
                ):
                    if attempt or failures:
                        attempt = failures = 0
                        self._update(ws_failed=False)
                    frame.append(ev)
                    if ev.batch_end:
                        self._apply(frame)
            except ValidationError:
                fatal = True
            except BackendError as exc:
                status = getattr(exc, "status_code", None)
                fatal = status is not None and 400 <= status < 500 and status != 429
                log.debug("dot_bridge: celsius stream failed (%s)", type(exc).__name__)
            except (BridgeError, WebSocketException, OSError, TimeoutError, RuntimeError) as exc:
                log.debug("dot_bridge: celsius stream failed (%s)", type(exc).__name__)
            self._apply(frame)
            if self._stop.is_set():
                return
            failures += 1
            # A dropped socket makes the live view stale until a fresh state arrives.
            self._our_sub = None
            self._update(known=False, active=False, ws_failed=fatal or failures >= self.MAX_FAILURES_BEFORE_DEGRADED)
            self._bump()
            if fatal:
                return
            self._stop.wait(jittered_backoff(attempt))
            attempt += 1


@dataclass
class RoomTurnResult:
    status: str  # completed | failed | timeout | cancelled
    complete: bool
    message_id: str
    request_id: str | None = None
    completion: str | None = None  # turn_state | quiet_period
    turn_status: str | None = None
    turn_hash: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    error_code: str | None = None
    error: str | None = None
    reconciled: bool = False
    is_throttled: bool = False
    server_notice: str | None = None
    replayed: bool = False
    server_notices: list[str] = field(default_factory=list)
    reply_range_verified: bool = False
    # The verdict's evidence for a keyed receipt (room_outcome.TurnEvidence.receipt).
    notice_receipt: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n\n".join(str(m.get("text") or "") for m in self.messages if m.get("text"))


@dataclass(frozen=True)
class TurnTiming:
    quiet_seconds: float = DEFAULT_QUIET_SECONDS
    final_grace: float = DEFAULT_FINAL_GRACE
    initial_poll_interval: float = 2.0
    max_poll_interval: float = 8.0
    live_ready_timeout: float = LIVE_READY_TIMEOUT


def read_with_partial(
    backend: DotsBackendClient, select: Callable[[list[dict[str, Any]]], Any], room_id: str, after: str, **options: Any
) -> list[dict[str, Any]]:
    """One history read. When it fails part way, the pages it delivered are recorded as evidence first."""
    try:
        return backend.read_all_after(room_id, after, **options)
    except Exception as exc:
        partial = getattr(exc, "room_partial_rows", None)
        if isinstance(partial, list) and partial:
            select(partial)
        raise


def collect_dot_replies(
    backend: DotsBackendClient,
    *,
    room_id: str,
    after: str,
    author_map: dict[str, str],
    dot_name: str,
    deadline: float | None = None,
    evidence: room_outcome.TurnEvidence | None = None,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Dot messages after our message, in creation order, plus how many carried an unrecognised trigger.

    `evidence` (default: fresh for `after`) also records the read's notice evidence for the shared verdict.
    `limit` is a saved reply range: unreferenced rows after it are not evidence (room_outcome.select).
    """
    turn = evidence or room_outcome.TurnEvidence(after)

    def select(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return turn.select(rows, author_map, dot_name, limit=limit, from_dot=is_from_dot)

    meta_key, trigger_key = ROOM_MESSAGE_FIELDS["metadata"], ROOM_MESSAGE_FIELDS["turn_trigger"]
    kept = select(read_with_partial(backend, select, room_id, after, deadline=deadline))
    unknown = 0
    for m in kept:
        meta = m.get(meta_key) if isinstance(m.get(meta_key), dict) else {}
        trigger = meta.get(trigger_key)
        if trigger is not None and trigger not in REPLY_TURN_TRIGGERS:
            note_unknown("turn_trigger", trigger, backend)
            unknown += 1
    return kept, unknown


def wait_for_room_turn(
    backend: DotsBackendClient,
    *,
    dot: dict[str, Any],
    room_id: str,
    message_id: str,
    watcher: RoomLiveWatcher | None,
    pre_turns: frozenset[str],
    pre_known: bool,
    ignore_turn_hashes: frozenset[str] = frozenset(),
    replay_count: int | None = None,
    prior: dict[str, Any] | None = None,
    range_proof: Callable[[list[dict[str, Any]]], bool] | None = None,
    deadline: float,
    cancel_event: threading.Event | None = None,
    timing: TurnTiming | None = None,
    names: dict[str, str] | None = None,
    on_progress: Callable[[str, dict[str, Any]], None] | None = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> RoomTurnResult:
    """Wait for the Dot turn started by `message_id` and return only that turn's messages.

    Completion: the room-live turn first seen after our send reaches a terminal status. Fallback when the
    live view is unknown or never shows our turn: `quiet_seconds` without a new or edited Dot message while
    no turn is active. On replay, `range_proof(normalized)` says whether the saved range is unchanged; only
    then do its unreferenced rows count as notice evidence (room_outcome.TurnEvidence.confirm_range).
    """
    t = timing or TurnTiming()
    now_fn = clock or time.monotonic
    sleeper = sleep_fn or time.sleep
    result = RoomTurnResult(status="timeout", complete=False, message_id=message_id)
    if now_fn() >= deadline:
        result.error_code = "timeout"
        return result
    author_map = names if names is not None else backend.get_room_authors(room_id, dot)
    dot_name = dot_display_label(dot)
    replies: list[dict[str, Any]] = []
    signature: tuple[Any, ...] = ()
    last_change: float | None = None
    seq_seen = -1
    poll_interval = max(0.05, t.initial_poll_interval)
    next_poll = now_fn()
    our_turn: str | None = None
    last_status: str | None = None
    # One verdict for this post: REST reads, pushes and the saved receipt (`prior`).
    evidence = room_outcome.TurnEvidence(message_id, prior)
    short_refusal = False

    def fetch() -> None:
        nonlocal replies, signature, last_change, short_refusal
        remaining = deadline - now_fn()
        if remaining <= 0:
            return
        replies, _unknown = collect_dot_replies(
            backend,
            room_id=room_id,
            after=message_id,
            author_map=author_map,
            dot_name=dot_name,
            deadline=time.monotonic() + remaining,
            evidence=evidence,
            limit=replay_count,
        )
        if replay_count is not None:
            replies = replies[:replay_count]
            normalized = [normalize_message(m, author_map, dot_name=dot_name) for m in replies]
            if len(replies) == replay_count and range_proof is not None and range_proof(normalized):
                evidence.confirm_range()
            if len(replies) != replay_count:
                if evidence.outcome().kind != room_outcome.REFUSED:
                    raise RoomSendUncertainError("Missing room reply range.")
                # A verified refusal on the surviving post still decides; the changed range is never published.
                replies, short_refusal = [], True
        sig = tuple((m.get("id"), m.get(ROOM_MESSAGE_FIELDS["updated_at"])) for m in replies)
        if sig != signature:
            signature = sig
            last_change = now_fn()
            if on_progress and replies:
                on_progress(f"Dot replied ({len(replies)} message(s))", {"messages": len(replies)})

    def live() -> LiveSnapshot:
        # A replay belongs to the historical message range. Current live
        # status may belong to a different request, including a later refusal.
        snap = watcher.snapshot() if watcher and replay_count is None else LiveSnapshot()
        for notice in snap.push_notices:
            evidence.add_push(notice)
        if snap.server_notice and not snap.push_notices:
            # A view without push records still carries the room's latest notice.
            evidence.add_push(room_outcome.PushNotice(snap.server_notice))
        return snap

    def finish(
        status: str, *, complete: bool, completion: str | None = None, code: str | None = None
    ) -> RoomTurnResult:
        snap = live()
        outcome = evidence.outcome()
        if complete and outcome.kind == room_outcome.ANSWER:
            # Only published text needs unambiguous identifiers; a refusal or contradiction withholds it.
            ids = [m.get("id") for m in replies]
            if not all(isinstance(mid, str) and mid.strip() for mid in ids) or len(set(ids)) != len(ids):
                raise RoomSendUncertainError("Missing or ambiguous room reply identifiers.")
        result.status = status
        result.complete = complete
        result.completion = completion
        result.turn_status = last_status
        result.turn_hash = id_hash(our_turn) if our_turn else None
        result.messages = [normalize_message(m, author_map, dot_name=dot_name) for m in replies]
        result.is_throttled = snap.is_throttled
        result.reply_range_verified = complete and outcome.kind != room_outcome.UNSURE
        result.error_code = code
        result.notice_receipt = evidence.receipt()
        return room_outcome.apply(result, outcome)

    def pause(seconds: float, seq: int) -> None:
        seconds = max(0.0, seconds)
        if watcher is not None:
            watcher.wait_change(seq, min(seconds, 0.25))
        elif cancel_event is not None:
            cancel_event.wait(min(seconds, 0.25))
        else:
            sleeper(min(seconds, 0.25))

    def run() -> RoomTurnResult:
        nonlocal our_turn, last_status, seq_seen, next_poll, poll_interval
        while True:
            now = now_fn()
            if cancel_event is not None and cancel_event.is_set():
                return finish("cancelled", complete=False, code="cancelled")
            if now >= deadline:
                return finish("timeout", complete=False, code="timeout")
            if replay_count is not None:
                fetch()
                if now_fn() >= deadline or (cancel_event is not None and cancel_event.is_set()):
                    # No part of an unverified replay can be returned as partial output.
                    replies.clear()
                    continue
                if short_refusal:
                    return finish("failed", complete=False, completion="quiet_period")
                return finish("completed", complete=True, completion="quiet_period")
            snap = watcher.snapshot() if watcher else LiveSnapshot()
            if snap.known:
                for th in snap.threads:
                    tid = th.get(LIVE_FIELDS["turn_id"])
                    if our_turn is None and isinstance(tid, str) and tid not in pre_turns:
                        if id_hash(tid) in ignore_turn_hashes:
                            continue
                        # Without a pre-send view an already finished turn cannot be attributed to us.
                        if pre_known or thread_is_active(th):
                            our_turn = tid
                mine = snap.thread_for(our_turn) if our_turn else None
                status = mine.get(LIVE_FIELDS["turn_status"]) if mine else None
                if mine is not None and status != last_status:
                    last_status = status if isinstance(status, str) else None
                    if on_progress:
                        on_progress("Dot is working", {"turn_status": last_status})
                if mine is not None and thread_is_terminal(mine, backend=backend):
                    grace_end = now_fn() + t.final_grace
                    while True:
                        fetch()
                        if now_fn() >= deadline:
                            return finish("timeout", complete=False, code="timeout")
                        if replies or now_fn() >= grace_end:
                            break
                        if cancel_event is not None and cancel_event.is_set():
                            return finish("cancelled", complete=False, code="cancelled")
                        pause(min(grace_end, deadline) - now_fn(), watcher.snapshot().message_seq if watcher else 0)
                    if status != TURN_COMPLETED:
                        code = "room_turn_" + (status if status in TURN_TERMINAL_STATUSES else "ended")
                        return finish("failed", complete=False, completion="turn_state", code=code)
                    if not replies:
                        return finish("failed", complete=False, completion="turn_state", code="room_empty_reply")
                    return finish("completed", complete=True, completion="turn_state")
            if snap.message_seq != seq_seen or now >= next_poll:
                seq_seen = snap.message_seq
                fetch()
                interval = poll_interval if not (snap.known and not snap.ws_failed) else t.max_poll_interval
                next_poll = now_fn() + interval * (0.8 + random.random() * 0.4)
                poll_interval = min(poll_interval * 1.35, max(t.max_poll_interval, 0.05))
            live_active = snap.known and snap.active
            if replies and not live_active and last_change is not None and now_fn() - last_change >= t.quiet_seconds:
                return finish("completed", complete=True, completion="quiet_period")
            waits = [next_poll - now_fn(), deadline - now_fn()]
            if replies and last_change is not None and not live_active:
                waits.append(last_change + t.quiet_seconds - now_fn())
            pause(min(waits), seq_seen)

    try:
        return run()
    except RoomSendUncertainError:
        raise
    except Exception as exc:
        # A failed history read never discards the evidence already seen (room_outcome): a timeout ends the
        # wait like the deadline does, and any other failure after a verified refusal reports that refusal,
        # so it is saved. Without a refusal another failure stays the error it was.
        timed_out = read_timed_out(exc)
        live()
        if not timed_out and evidence.outcome().kind != room_outcome.REFUSED:
            raise
        if replay_count is not None:
            # No part of an unverified replay can be returned as partial output.
            replies.clear()
        if cancel_event is not None and cancel_event.is_set():
            return finish("cancelled", complete=False, code="cancelled")
        if timed_out:
            return finish("timeout", complete=False, code="timeout")
        return finish("failed", complete=False, code=getattr(exc, "code", None) or "backend_error")


def read_timed_out(exc: BaseException) -> bool:
    """A history read that ran out of time: a gateway timeout or a local timeout."""
    return getattr(exc, "status_code", None) == 504 or isinstance(exc, TimeoutError)


def settle_room(
    watcher: RoomLiveWatcher | None,
    *,
    deadline: float,
    background: bool,
    pending_turn_hashes: frozenset[str] = frozenset(),
    abandoned_pending: bool = False,
    cancel_event: threading.Event | None = None,
    timing: TurnTiming | None = None,
    clock: Callable[[], float] | None = None,
) -> tuple[frozenset[str], bool, bool]:
    """Wait until no Dot turn is running before we send.

    Returns (turn ids seen, live view known, busy). `busy` is true when the room did not settle in time.
    With an abandoned turn pending, the room is settled only once a turn other than `pending_turn_hashes`
    (the turns current before the abandoned send) has run, so its late reply cannot land after our send.
    """
    t = timing or TurnTiming()
    now_fn = clock or time.monotonic
    ready_by = min(deadline, now_fn() + t.live_ready_timeout)
    while watcher is not None:
        snap = watcher.snapshot()
        if snap.attached or snap.ws_failed or now_fn() >= ready_by:
            break
        if cancel_event is not None and cancel_event.is_set():
            return frozenset(), False, False
        watcher.wait_change(snap.message_seq, min(0.1, max(0.0, ready_by - now_fn())))
    while True:
        snap = watcher.snapshot() if watcher else LiveSnapshot()
        if not snap.attached:
            return frozenset(), False, abandoned_pending and background
        unsettled = abandoned_pending and bool(
            {id_hash(tid) for tid in snap.turn_ids()} & pending_turn_hashes or not snap.turn_ids()
        )
        if not snap.active and not unsettled:
            return snap.turn_ids(), True, False
        if background or now_fn() >= deadline or (cancel_event is not None and cancel_event.is_set()):
            return snap.turn_ids(), True, True
        assert watcher is not None
        watcher.wait_change(snap.message_seq, min(0.25, max(0.0, deadline - now_fn())))
