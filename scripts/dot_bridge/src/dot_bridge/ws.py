# SPDX-License-Identifier: 0BSD
"""Real-time WebSocket push client for ChatGPT Dots (/celsius/ws/user).

Speaks the verified Celsius pubsub batch command wire protocol:
- Client sends JSON arrays of command envelopes:
  `[{"id": 1, "command": {"type": "connect", "presence": {"type": "presence", "state": "foreground"}}},
    {"id": 2, "command": {"type": "subscribe", "topic_id": "calpico-chatgpt-messaging", ...}}]`
- Server sends JSON arrays of message frames, command replies (with optional catchups),
  or explicit error frames (`{"id": ..., "type": "error", "error": ...}`).
- Unwraps double-nested Celsius `payload.payload` frames (`calpico-room-live` ->
  `calpico-room-live-state`, `calpico-message-add`, `heartbeat`), extracting `room_id`,
  `threads[]`, `is_throttled`, and `message_metadata.server_notice` (`orbit_daily_limit`,
  `orbit_subagent_throughput_limit`).

Validates the websocket_url scheme and host before sending credentials, supports
reconnect with `last_offset` catchup replay, and falls back to jittered polling on drop.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import ipaddress
import json
import random
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import connect as ws_connect

from .backend import CHATGPT_ORIGIN, DotsBackendClient, dot_display_label
from .errors import BackendError, BridgeError, ValidationError, redact_text
from .messages import is_from_dot, normalize_message

TOPIC_MESSAGING = "calpico-chatgpt-messaging"
DEFAULT_MIN_POLL_INTERVAL = 1.5
ALLOWED_WS_HOST_SUFFIXES = (".chatgpt.com", ".openai.com")
ALLOWED_WS_EXACT_HOSTS = frozenset({"chatgpt.com", "openai.com"})


def room_live_topic(room_id: str) -> str:
    return f"calpico-room-live:{room_id}"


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


def build_celsius_subscribe_batch(
    *,
    room_id: str | None = None,
    last_offset: str | int | None = None,
) -> list[dict[str, Any]]:
    """Build the verified Celsius pubsub JSON-array connect + subscribe command batch."""
    batch: list[dict[str, Any]] = [
        {
            "id": 1,
            "command": {
                "type": "connect",
                "presence": {"type": "presence", "state": "foreground"},
            },
        }
    ]
    sub_cmd: dict[str, Any] = {"type": "subscribe", "topic_id": TOPIC_MESSAGING}
    if last_offset is not None:
        sub_cmd["offset"] = str(last_offset)
    batch.append({"id": 2, "command": sub_cmd})
    if room_id:
        batch.append({"id": 3, "command": {"type": "subscribe", "topic_id": room_live_topic(room_id)}})
    return batch


def _extract_server_notice(body: dict[str, Any]) -> str | None:
    msg = body.get("message") if isinstance(body.get("message"), dict) else body
    meta = msg.get("message_metadata") if isinstance(msg.get("message_metadata"), dict) else {}
    notice = meta.get("server_notice") or msg.get("server_notice") or body.get("server_notice")
    return str(notice).strip() if isinstance(notice, str) and notice.strip() else None


def _parse_single_frame_obj(frame: dict[str, Any], *, _depth: int = 0) -> list[PushEvent]:
    """Parse one Celsius message/reply/error dictionary into PushEvent(s)."""
    if frame.get("type") == "error" and "error" in frame:
        err_msg = redact_text(str(frame.get("error") or "Celsius WebSocket error"))
        raise BackendError(f"Celsius WebSocket command error (id={frame.get('id')}): {err_msg}")

    if "reply" in frame and isinstance(frame.get("reply"), dict):
        reply = frame["reply"]
        if reply.get("type") == "error" or reply.get("error"):
            err_msg = redact_text(str(reply.get("error") or "Celsius command reply error"))
            raise BackendError(f"Celsius WebSocket reply error (id={frame.get('id')}): {err_msg}")
        events: list[PushEvent] = []
        if reply.get("type") == "subscribe":
            topic_id = str(reply.get("topic_id") or "")
            catchups = reply.get("catchups")
            if isinstance(catchups, list) and _depth < 2:
                for item in catchups:
                    if isinstance(item, dict):
                        events.extend(_parse_single_frame_obj(item, _depth=_depth + 1))
            if reply.get("last_offset") is not None:
                events.append(
                    PushEvent(
                        topic=topic_id,
                        event_type="celsius-subscribed",
                        room_id=topic_id.split(":", 1)[1] if topic_id.startswith("calpico-room-live:") else None,
                        payload=reply,
                        offset=reply.get("last_offset"),
                    )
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

    # Unwrap verified double-nested Celsius payload.payload while preserving flat-frame compatibility.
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
    room_id = (
        body.get("room_id")
        or body.get("messaging_room_id")
        or (body.get("message", {}).get("room_id") if isinstance(body.get("message"), dict) else None)
        or outer_body.get("room_id")
        or outer_body.get("messaging_room_id")
    )
    if room_id is None and topic.startswith("calpico-room-live:"):
        room_id = topic.split(":", 1)[1]
    offset = frame.get("offset") if "offset" in frame else (outer_body.get("offset") or body.get("offset"))
    is_throttled = bool(body.get("is_throttled") or outer_body.get("is_throttled"))
    server_notice = _extract_server_notice(body) or _extract_server_notice(outer_body)
    raw_threads = body.get("threads")
    threads = tuple(t for t in raw_threads if isinstance(t, dict)) if isinstance(raw_threads, list) else ()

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
            threads=threads,
        )
    ]


def parse_ws_frames(raw: str | bytes) -> list[PushEvent]:
    """Parse a Celsius WebSocket frame (JSON array batch or single object) into PushEvent list."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if isinstance(parsed, list):
        events: list[PushEvent] = []
        for item in parsed:
            if isinstance(item, dict):
                events.extend(_parse_single_frame_obj(item))
        return events
    if isinstance(parsed, dict):
        return _parse_single_frame_obj(parsed)
    return []


def parse_ws_frame(raw: str | bytes) -> PushEvent | None:
    """Convenience wrapper returning the first PushEvent from a single-event frame."""
    events = parse_ws_frames(raw)
    return events[0] if events else None


class DotsWsClient:
    """Synchronous WebSocket event stream over /celsius/ws/user."""

    def __init__(
        self,
        backend: DotsBackendClient,
        *,
        ws_connector: Callable[..., Any] | None = None,
        activate_room_live: bool = True,
    ) -> None:
        self.backend = backend
        self._ws_connect = ws_connector or ws_connect
        self.activate_room_live = activate_room_live

    def _activate_live_background(self, room_id: str, stop_ev: threading.Event) -> threading.Thread:
        def _runner() -> None:
            try:
                for _ev in self.backend.iter_room_live_sse(room_id, timeout=30.0):
                    if stop_ev.is_set():
                        return
            except Exception:
                pass

        t = threading.Thread(target=_runner, name=f"dot-bridge-live-{room_id}", daemon=True)
        t.start()
        return t

    def stream_events(
        self,
        *,
        room_id: str | None = None,
        last_offset: str | int | None = None,
        timeout_seconds: float | None = None,
        cancel_event: threading.Event | None = None,
        recv_timeout: float = 1.0,
    ) -> Iterator[PushEvent]:
        """Connect to /celsius/ws/user, send Celsius command batch, and yield PushEvents."""
        ws_url = validate_ws_url(self.backend.get_ws_url())
        creds = self.backend.auth.read(refresh_if_expired=True)
        headers = {
            "Authorization": f"Bearer {creds.access_token}",
            "ChatGPT-Account-Id": creds.account_id,
            "User-Agent": self.backend.user_agent,
            "Origin": CHATGPT_ORIGIN,
        }
        deadline = (time.monotonic() + timeout_seconds) if timeout_seconds is not None else None
        stop_live = threading.Event()

        try:
            with self._ws_connect(ws_url, additional_headers=headers, open_timeout=15) as sock:
                batch = build_celsius_subscribe_batch(room_id=room_id, last_offset=last_offset)
                sock.send(json.dumps(batch))
                if room_id and self.activate_room_live:
                    self._activate_live_background(room_id, stop_live)

                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if deadline is not None and time.monotonic() >= deadline:
                        return
                    wait_slice = recv_timeout
                    if deadline is not None:
                        wait_slice = max(0.05, min(wait_slice, deadline - time.monotonic()))
                    try:
                        raw = sock.recv(timeout=wait_slice)
                    except TimeoutError:
                        continue
                    except ConnectionClosed:
                        return
                    if raw is None:
                        return
                    yield from parse_ws_frames(raw)
        finally:
            stop_live.set()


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
) -> list[dict[str, Any]]:
    """Wait for a Dot reply newer than `after`, preferring WS push with reconnect + polling fallback."""
    author_map = names if names is not None else backend.get_room_authors(room_id, dot)
    dot_name = dot_display_label(dot)
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    sleeper = sleep_fn or time.sleep

    def _record_meta(is_throttled: bool = False, server_notice: str | None = None) -> None:
        if telemetry_out is None:
            return
        if is_throttled:
            telemetry_out["is_throttled"] = True
        if server_notice:
            telemetry_out["server_notice"] = server_notice

    def _matches_reply(m: dict[str, Any]) -> bool:
        target = m.get("reply_to")
        root = m.get("reply_root_message_id")
        if isinstance(target, dict):
            root = root or target.get("reply_root_message_id") or target.get("root_message_id")
            target = target.get("message_id") or target.get("id")
        parent = m.get("reply_to_message_id") or target
        if reply_root_message_id is not None:
            return (root or parent) == reply_root_message_id
        # Legacy callers may have sent a message inside an existing thread.
        return not (root or parent) or root == after or parent == after

    def _check_messages() -> tuple[bool, list[dict[str, Any]]]:
        if reply_root_message_id is None:
            raw_items = backend.read_all_after(room_id, after)
        else:
            raw_items = backend.read_all_after(room_id, after, reply_root_message_id=reply_root_message_id)
        raw_items = [m for m in raw_items if _matches_reply(m)]
        replied = any(is_from_dot(m, author_map, dot_name) for m in raw_items)
        normalized = [normalize_message(m, author_map, dot_name=dot_name) for m in raw_items]
        for nm in normalized:
            if nm.get("server_notice"):
                _record_meta(server_notice=str(nm["server_notice"]))
        return replied, normalized

    replied, current = _check_messages()
    if replied or time.monotonic() >= deadline:
        return current

    if use_websocket:
        client = ws_client or DotsWsClient(backend)
        last_offset: str | int | None = None
        for attempt in range(max(0, max_ws_reconnects) + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.05 or (cancel_event is not None and cancel_event.is_set()):
                break
            try:
                for ev in client.stream_events(
                    room_id=room_id,
                    last_offset=last_offset,
                    timeout_seconds=remaining,
                    cancel_event=cancel_event,
                ):
                    if ev.offset is not None:
                        last_offset = ev.offset
                    if ev.is_throttled or ev.server_notice:
                        _record_meta(is_throttled=ev.is_throttled, server_notice=ev.server_notice)
                    if cancel_event is not None and cancel_event.is_set():
                        return current
                    if ev.room_id and ev.room_id != room_id:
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
                        replied, current = _check_messages()
                        if replied:
                            return current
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
        step += 1
        if on_progress:
            on_progress(f"Polling Dot room (attempt {step})", {"poll_attempt": step})
        replied, current = _check_messages()
        if replied:
            return current
        poll_interval = min(poll_interval * 1.35, max_poll_interval)

    return current
