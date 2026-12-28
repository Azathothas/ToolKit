# SPDX-License-Identifier: 0BSD
"""Local WebSocket watcher and relay (`dot_bridge dot watch`).

Zero open ports: subscribes to `calpico-chatgpt-messaging` (and optional room live
topic), reconnects with backoff using `last_offset` on WebSocket drops, emits
thread-safe NDJSON/human lines plus periodic liveness heartbeats, normalizes all
three message shapes via `messages.normalize_message` (filtering `message_error`),
and safely routes Dot replies into a local Codex thread via `codex app-server`
`turn/steer` (JSON over stdin - zero batch/argv injection!) with safe `.exe`-only
`codex queue` fallback.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from websockets.exceptions import WebSocketException

from .backend import DotsBackendClient
from .errors import AuthError, BridgeError, redact_text
from .messages import is_message_error, normalize_message
from .runtime_env import codex_child_env, run_subprocess_tree_safe
from .ws import DotsWsClient, PushEvent

_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BATCH_EXTS = frozenset({".cmd", ".bat"})


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def _is_batch_shim(exe_path: str) -> bool:
    return Path(exe_path).suffix.lower() in _BATCH_EXTS


def _parse_app_server_turn_steer(stdout_text: str) -> tuple[bool, str | None]:
    """Verify JSON-RPC response id=2 returned a result without an error."""
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("id") == 2:
            if "error" in obj and obj["error"] is not None:
                return False, redact_text(str(obj["error"])[:200])
            if "result" in obj:
                return True, None
    return False, "codex app-server did not return a JSON-RPC result for turn/steer"


def route_message_to_codex_thread(
    thread_id: str,
    message: str,
    *,
    codex_home: Path,
    codex_bin: str | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Deliver a Dot reply into a local Codex thread safely.

    Primary path: `codex app-server` JSON-RPC `turn/steer` over stdin (zero argv or
    Windows cmd.exe metacharacter exposure).
    Fallback path: `codex queue --thread=<id> --message=<text> --resume` ONLY when
    the executable is not a `.cmd`/`.bat` batch shim (preventing BatBadBut on Windows).
    """
    if not _THREAD_ID_RE.match(thread_id or ""):
        return {"routed": False, "method": "none", "error": "Invalid thread_id format"}
    if "\x00" in message:
        return {"routed": False, "method": "none", "error": "Message contains NUL byte"}

    exe = codex_bin or shutil.which("codex")
    if not exe:
        return {"routed": False, "method": "none", "error": "codex executable not found on PATH"}

    env = codex_child_env()
    env["CODEX_HOME"] = str(codex_home)

    def _default_runner(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float = 20.0,
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        return run_subprocess_tree_safe(cmd, input_text=input, env=env, timeout=timeout)

    run_fn = runner or _default_runner

    # Primary path: `codex app-server` JSON-RPC `turn/steer` over stdin (safe even on Windows).
    payload = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "dot_bridge_watch", "version": "0.1.0"}},
            }
        )
        + "\n"
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "turn/steer",
                "params": {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": message}],
                },
            }
        )
        + "\n"
    )
    app_err: str | None = None
    try:
        res_app = run_fn(
            [exe, "app-server"],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=20,
            check=False,
        )
        ok, rpc_err = _parse_app_server_turn_steer(res_app.stdout or "")
        if res_app.returncode == 0 and ok:
            return {"routed": True, "method": "app_server_turn_steer", "thread_id": thread_id}
        app_err = rpc_err or redact_text((res_app.stderr or res_app.stdout or "")[:200])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        app_err = redact_text(str(exc))

    # Fallback path: `codex queue`, strictly refusing `.cmd`/`.bat` batch shims on Windows.
    if os.name == "nt" and _is_batch_shim(exe):
        return {
            "routed": False,
            "method": "app_server_turn_steer",
            "error": (
                f"app-server turn/steer failed ({app_err}); refusing codex queue fallback "
                "through a Windows .cmd/.bat batch shim."
            ),
        }

    try:
        res_q = run_fn(
            [exe, "queue", f"--thread={thread_id}", f"--message={message}", "--resume"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=20,
            check=False,
        )
        if res_q.returncode == 0:
            return {"routed": True, "method": "codex_queue", "thread_id": thread_id}
        return {
            "routed": False,
            "method": "codex_queue",
            "error": redact_text((res_q.stderr or res_q.stdout or app_err or "")[:200]),
        }
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"routed": False, "method": "codex_queue", "error": redact_text(str(exc))}


def extract_routable_text(ev: PushEvent) -> str | None:
    """Extract normalized assistant/Dot text from a push event, skipping user echoes and message_error."""
    if ev.event_type not in ("calpico-message-add", "calpico-message-update"):
        return None
    msg = ev.payload.get("message") if isinstance(ev.payload.get("message"), dict) else ev.payload
    if not isinstance(msg, dict):
        return None
    if msg.get("deleted_at") or is_message_error(msg):
        return None
    role = msg.get("role")
    if role in ("user", "system"):
        return None
    normalized = normalize_message(msg)
    text = normalized.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    return None


def watch_events(
    backend: DotsBackendClient,
    *,
    dot_name: str | None = None,
    route_to_thread: str | None = None,
    as_json: bool = False,
    timeout_seconds: float | None = None,
    heartbeat_seconds: float = 30.0,
    max_events: int | None = None,
    max_reconnects: int = 10,
    cancel_event: threading.Event | None = None,
    ws_client: DotsWsClient | None = None,
    out_stream: Any = None,
    codex_bin: str | None = None,
    route_runner: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    """Stream real-time Dot WebSocket events with reconnect and optional Codex thread routing."""
    stream = out_stream or sys.stdout
    sleeper = sleep_fn or time.sleep
    room_id: str | None = None
    if dot_name:
        _, room_id = backend.resolve_dot(dot_name)

    client = ws_client or DotsWsClient(backend)
    seen_message_ids: set[str] = set()
    emitted = 0
    last_emit = time.monotonic()
    last_offset: str | int | None = None
    write_lock = threading.Lock()
    deadline = (time.monotonic() + timeout_seconds) if timeout_seconds is not None else None

    def _write_record(record: dict[str, Any], human: str) -> None:
        nonlocal last_emit
        with write_lock:
            last_emit = time.monotonic()
            if as_json:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            else:
                stream.write(human + "\n")
            stream.flush()

    _write_record(
        {"type": "watch_started", "at": _utc_now(), "room_id": room_id, "route_to_thread": route_to_thread},
        f"[{_utc_now()}] watching calpico-chatgpt-messaging (room={room_id or 'all'})",
    )

    stop_hb = threading.Event()

    def _heartbeat_loop() -> None:
        if heartbeat_seconds <= 0:
            return
        while not stop_hb.wait(timeout=min(1.0, heartbeat_seconds)):
            if cancel_event is not None and cancel_event.is_set():
                return
            if time.monotonic() - last_emit >= heartbeat_seconds:
                _write_record(
                    {"type": "heartbeat", "at": _utc_now(), "room_id": room_id, "alive": True},
                    f"[{_utc_now()}] heartbeat: watch alive (room={room_id or 'all'})",
                )

    hb_thread = threading.Thread(target=_heartbeat_loop, name="dot-bridge-watch-hb", daemon=True)
    hb_thread.start()

    reconnects = 0
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                break
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break

            received_in_conn = 0
            try:
                for ev in client.stream_events(
                    room_id=room_id,
                    last_offset=last_offset,
                    timeout_seconds=remaining,
                    cancel_event=cancel_event,
                ):
                    received_in_conn += 1
                    reconnects = 0
                    if ev.offset is not None:
                        last_offset = ev.offset
                    if room_id and ev.room_id and ev.room_id != room_id:
                        continue
                    record: dict[str, Any] = {
                        "type": ev.event_type,
                        "at": _utc_now(),
                        "topic": ev.topic,
                        "room_id": ev.room_id,
                        "offset": ev.offset,
                        "payload": ev.payload,
                    }
                    routable = extract_routable_text(ev)
                    if route_to_thread and routable:
                        msg_obj = (
                            ev.payload.get("message") if isinstance(ev.payload.get("message"), dict) else ev.payload
                        )
                        msg_id = str(msg_obj.get("id") or "")
                        if not msg_id or msg_id not in seen_message_ids:
                            if msg_id:
                                seen_message_ids.add(msg_id)
                            record["route_result"] = route_message_to_codex_thread(
                                route_to_thread,
                                routable,
                                codex_home=backend.auth.codex_home,
                                codex_bin=codex_bin,
                                runner=route_runner,
                            )

                    human = f"[{record['at']}] {ev.event_type} room={ev.room_id or '-'}"
                    if routable:
                        human += f": {routable[:160]}"
                    _write_record(record, human)
                    emitted += 1
                    if max_events is not None and emitted >= max_events:
                        return 0
                # Normal clean EOF (e.g., timeout reached or finite stream ended).
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                if received_in_conn == 0:
                    break
                # Stream closed after delivering events; reconnect if budget allows.
                if reconnects >= max_reconnects:
                    break
                reconnects += 1
                delay = min(float(2 ** (reconnects - 1)), 15.0)
                _write_record(
                    {"type": "watch_reconnect", "at": _utc_now(), "attempt": reconnects, "last_offset": last_offset},
                    f"[{_utc_now()}] websocket closed; reconnecting (attempt {reconnects})",
                )
                sleeper(delay)
            except (WebSocketException, BridgeError, OSError, TimeoutError) as exc:
                if isinstance(exc, AuthError) or reconnects >= max_reconnects:
                    _write_record(
                        {"type": "watch_error", "at": _utc_now(), "error": redact_text(str(exc))},
                        f"[{_utc_now()}] watch error (giving up): {redact_text(str(exc))}",
                    )
                    return 1
                reconnects += 1
                delay = min(float(2 ** (reconnects - 1)), 15.0)
                _write_record(
                    {
                        "type": "watch_reconnect",
                        "at": _utc_now(),
                        "attempt": reconnects,
                        "last_offset": last_offset,
                        "error": redact_text(str(exc)),
                    },
                    f"[{_utc_now()}] websocket error; reconnecting in {delay:.1f}s (attempt {reconnects})",
                )
                sleeper(delay)
    except KeyboardInterrupt:
        pass
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)

    return 0
