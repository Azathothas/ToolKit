# SPDX-License-Identifier: 0BSD
"""Transparent loopback WebSocket proxy for Plane 3 `codex exec-server` recording and policy guardrails.

Sits between `codex exec-server forward --connect ws://127.0.0.1:<listen>` and
`codex exec-server --listen ws://127.0.0.1:<upstream>`:
- Loopback-only bind & upstream enforcement; the upstream leg ignores HTTP proxy env vars
- 64 MiB message limit + TCP_NODELAY (matches exec-server relay for large fs/writeFile)
- No proxy-originated keepalive pings and no permessage-deflate on either leg: ping/pong stays
  hop-by-hop between the real endpoints and frames pass byte-for-byte
- Forward first, decode best-effort. Frames that do not parse (binary or text) are forwarded
  unchanged even under an active policy. Only the policy guard may block, and only parsed
  requests it understands.
- Graceful half-close flushing (does not abort opposite direction immediately)
- Logs upstream connection errors as `connect_error` events
- Optional advisory policy guardrails (`ExecPolicyGuard`) returning a JSON-RPC error on blocked requests
- Optional local control endpoint (`/dot-bridge/control`, bearer token in a 0600 file in the log
  dir) that injects `process/terminate` into the live upstream connection owning a process

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import itertools
import json
import os
import secrets
import socket
import threading
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any

from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as ws_async_connect
from websockets.asyncio.server import Server, ServerConnection
from websockets.asyncio.server import serve as ws_async_serve
from websockets.exceptions import ConnectionClosed

from .analytics import _ensure_private_dir
from .errors import BridgeError, ValidationError, redact_text
from .exec_recorder import DailyJsonlWriter, ExecPolicyGuard, ExecProtocolDecoder, utc_now_ms_iso
from .fileio import atomic_write_bytes
from .listener import checked_bind

MAX_WS_MESSAGE_BYTES = 64 * 1024 * 1024  # 64 MiB
HALF_CLOSE_DRAIN_SECONDS = 0.25
CONTROL_PATH = "/dot-bridge/control"
CONTROL_FILE_NAME = "exec-control.json"
CONTROL_FILE_VERSION = 1
CONTROL_RPC_ID_PREFIX = "dotbridge-ctl-"
CONTROL_TERMINATE_TIMEOUT_SECONDS = 5.0

# Both legs: no library keepalive, no compression, 64 MiB frames.
_WS_TRANSPORT_OPTS: dict[str, Any] = {
    "max_size": MAX_WS_MESSAGE_BYTES,
    "ping_interval": None,
    "ping_timeout": None,
    "compression": None,
}


class ExecControlError(BridgeError):
    code = "exec_control_error"


def short_hash(value: str) -> str:
    """Stable, non-reversible 16-hex-char fingerprint for identifiers that must not appear in clear."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _validate_loopback_host(host: str) -> str:
    h = (host or "").strip().lower()
    if h in ("localhost", "localhost.localdomain"):
        return "127.0.0.1"
    try:
        if ipaddress.ip_address(h.strip("[]")).is_loopback:
            return h.strip("[]")
    except ValueError:
        pass
    raise ValidationError(f"exec proxy strictly requires a loopback host (got {host!r}).")


def validate_loopback_ws_url(url: str) -> str:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("ws", "wss"):
        raise ValidationError(f"Upstream exec-server URL must use ws:// or wss:// (got {url!r}).")
    _validate_loopback_host(parsed.hostname or "")
    return parsed.geturl()


def _set_tcp_nodelay(ws_obj: Any) -> None:
    transport = getattr(ws_obj, "transport", None)
    if transport is None:
        return
    sock = transport.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


def _request_path(request: Any) -> str:
    raw = str(getattr(request, "path", "") or "/")
    return urllib.parse.urlsplit(raw).path or "/"


def _bearer_token(request: Any) -> str:
    headers = getattr(request, "headers", None)
    raw = str(headers.get("Authorization") or "") if headers is not None else ""
    return raw[7:].strip() if raw[:7].lower() == "bearer " else ""


def _jsonrpc_error(rpc_id: Any, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": message}}


class ExecWsProxy:
    """Loopback WebSocket proxy with transparent forwarding, JSONL recording, and optional guardrails."""

    def __init__(
        self,
        *,
        upstream_url: str,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        log_dir: Path,
        policy: ExecPolicyGuard | None = None,
        start_info: dict[str, Any] | None = None,
        enable_control: bool = True,
    ) -> None:
        self.upstream_url = validate_loopback_ws_url(upstream_url)
        self.listen_host = _validate_loopback_host(listen_host)
        self.listen_port = int(listen_port)
        self.log_dir = log_dir.expanduser().resolve()
        self.writer = DailyJsonlWriter(self.log_dir)
        self.decoder = ExecProtocolDecoder()
        self.policy = policy or ExecPolicyGuard()
        self.start_info = dict(start_info or {})
        self.enable_control = bool(enable_control)
        self._control_token = secrets.token_urlsafe(32) if self.enable_control else ""
        self._conn_seq = itertools.count(1)
        self._bound_port: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_future: asyncio.Future[None] | None = None
        self._thread: threading.Thread | None = None
        self._ready_ev = threading.Event()
        self._start_err: BaseException | None = None
        self._stop_requested = threading.Event()
        self.stopped = threading.Event()
        self.failure_category: str | None = None
        # Loop-thread-only state: live upstream legs and injected control requests awaiting replies.
        self._upstreams: dict[int, ClientConnection] = {}
        self._injected: dict[str, asyncio.Future[dict[str, Any]]] = {}

    @property
    def listen_url(self) -> str:
        port = self._bound_port if self._bound_port is not None else self.listen_port
        return f"ws://{self.listen_host}:{port}"

    @property
    def control_url(self) -> str:
        return self.listen_url + CONTROL_PATH

    @property
    def control_file(self) -> Path:
        return self.log_dir / CONTROL_FILE_NAME

    def _process_request(self, connection: ServerConnection, request: Any) -> Any:
        """Reject cross-origin browser handshakes (CSWSH) and unauthenticated control handshakes."""
        headers = getattr(request, "headers", None)
        if headers is not None and headers.get("Origin") is not None:
            return connection.respond(HTTPStatus.FORBIDDEN, "Browser Origin requests are rejected.\n")
        if _request_path(request) == CONTROL_PATH:
            token = _bearer_token(request)
            if not self.enable_control or not token or not hmac.compare_digest(token, self._control_token):
                return connection.respond(HTTPStatus.UNAUTHORIZED, "Control endpoint requires a valid token.\n")
        return None

    def _write_events(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            self.writer.write(ev)

    def _record(self, conn_id: int, direction: str, decode: Any) -> None:
        """Run a decoder call; a decoder defect is logged and never stops forwarding."""
        try:
            events = decode()
        except Exception as exc:
            self.writer.write(
                {
                    "ts": utc_now_ms_iso(),
                    "kind": "decode_error",
                    "direction": direction,
                    "conn": conn_id,
                    "error": type(exc).__name__,
                }
            )
            return
        self._write_events(events)

    def _policy_filter_c2u(self, raw_text: str, conn_id: int) -> tuple[str | None, list[dict[str, Any]], bool]:
        """Apply the policy to one c2u text payload.

        Returns (forward_text, error_replies, parsed). `forward_text` is None when nothing is left
        to forward. Unparsable payloads come back unchanged with parsed=False.
        """
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            return raw_text, [], False

        items = parsed if isinstance(parsed, list) else [parsed]
        allowed: list[Any] = []
        err_replies: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                allowed.append(item)
                continue
            decision = self.policy.evaluate(item)
            if decision.deny_reason is not None:
                self._write_events(
                    self.decoder.decode_parsed(
                        item, conn_id=conn_id, direction="c2u", denied=True, deny_reason=decision.deny_reason
                    )
                )
                if item.get("id") is not None:
                    err_replies.append(
                        _jsonrpc_error(item["id"], f"Blocked by dot_bridge policy: {decision.deny_reason}")
                    )
                continue
            if decision.advisory is not None:
                self.writer.write(
                    {
                        "ts": utc_now_ms_iso(),
                        "kind": "policy_advisory",
                        "direction": "c2u",
                        "conn": conn_id,
                        "session": self.decoder.session_for_conn(conn_id),
                        "method": redact_text(str(item.get("method") or "")[:128]),
                        "advisory": redact_text(decision.advisory),
                    }
                )
            self._record(
                conn_id, "c2u", lambda item=item: self.decoder.decode_parsed(item, conn_id=conn_id, direction="c2u")
            )
            allowed.append(item)

        if not allowed:
            return None, err_replies, True
        if not err_replies:
            return raw_text, [], True
        if isinstance(parsed, list):
            return json.dumps(allowed, ensure_ascii=False), err_replies, True
        return raw_text, err_replies, True

    def _intercept_injected_reply(self, text: str) -> bool:
        """Resolve and swallow upstream replies to control-injected requests. Returns True if swallowed."""
        if not self._injected or CONTROL_RPC_ID_PREFIX not in text:
            return False
        try:
            obj = json.loads(text)
        except ValueError:
            return False
        if not isinstance(obj, dict) or "method" in obj:
            return False
        rpc_id = obj.get("id")
        if not isinstance(rpc_id, str):
            return False
        fut = self._injected.pop(rpc_id, None)
        if fut is None:
            return False
        if not fut.done():
            fut.set_result(obj)
        return True

    async def _handle_client(self, client_ws: ServerConnection) -> None:
        if _request_path(getattr(client_ws, "request", None)) == CONTROL_PATH:
            await self._handle_control(client_ws)
            return

        conn_id = next(self._conn_seq)
        _set_tcp_nodelay(client_ws)
        self.writer.write({"ts": utc_now_ms_iso(), "kind": "connect", "conn": conn_id, "upstream": self.upstream_url})

        try:
            from .network import async_websocket

            upstream_ws = await async_websocket(
                ws_async_connect,
                self.upstream_url,
                open_timeout=15.0,
                proxy=None,
                **_WS_TRANSPORT_OPTS,
            )
        except Exception as exc:
            self.writer.write(
                {
                    "ts": utc_now_ms_iso(),
                    "kind": "connect_error",
                    "conn": conn_id,
                    "upstream": self.upstream_url,
                    "error": redact_text(str(exc))[:240],
                }
            )
            await client_ws.close(code=1011, reason="upstream connect failed")
            return

        _set_tcp_nodelay(upstream_ws)
        self._upstreams[conn_id] = upstream_ws

        async def _send_replies(err_replies: list[dict[str, Any]]) -> None:
            if err_replies:
                payload = err_replies[0] if len(err_replies) == 1 else err_replies
                await client_ws.send(json.dumps(payload, ensure_ascii=False))

        async def _c2u() -> None:
            try:
                async for msg in client_ws:
                    if isinstance(msg, bytes):
                        try:
                            decoded_text = msg.decode("utf-8")
                        except UnicodeDecodeError:
                            decoded_text = None
                        parsed_ok = False
                        forward_text: str | None = decoded_text
                        err_replies: list[dict[str, Any]] = []
                        if decoded_text is not None:
                            forward_text, err_replies, parsed_ok = self._policy_filter_c2u(decoded_text, conn_id)
                        if not parsed_ok:
                            self.writer.write(
                                {
                                    "ts": utc_now_ms_iso(),
                                    "kind": "binary",
                                    "direction": "c2u",
                                    "conn": conn_id,
                                    "bytes": len(msg),
                                    "policy_active": True if self.policy.is_active else None,
                                }
                            )
                            await upstream_ws.send(msg)
                            continue
                        await _send_replies(err_replies)
                        if forward_text is None:
                            continue
                        await upstream_ws.send(msg if forward_text == decoded_text else forward_text.encode("utf-8"))
                        continue

                    forward_text, err_replies, _parsed = self._policy_filter_c2u(msg, conn_id)
                    await _send_replies(err_replies)
                    if forward_text is None:
                        continue
                    await upstream_ws.send(forward_text)
            except ConnectionClosed:
                pass

        async def _u2c() -> None:
            try:
                async for msg in upstream_ws:
                    text: str | None
                    if isinstance(msg, str):
                        text = msg
                    else:
                        try:
                            text = msg.decode("utf-8")
                        except UnicodeDecodeError:
                            text = None
                    if text is not None and self._intercept_injected_reply(text):
                        continue
                    if text is not None:
                        self._record(
                            conn_id,
                            "u2c",
                            lambda text=text: self.decoder.decode_frame(text, conn_id=conn_id, direction="u2c"),
                        )
                    else:
                        self.writer.write(
                            {
                                "ts": utc_now_ms_iso(),
                                "kind": "binary",
                                "direction": "u2c",
                                "conn": conn_id,
                                "bytes": len(msg),
                            }
                        )
                    await client_ws.send(msg)
            except ConnectionClosed:
                pass

        t_c2u = asyncio.create_task(_c2u())
        t_u2c = asyncio.create_task(_u2c())
        try:
            # When one side closes, allow a brief yield for in-flight writes, then close peer cleanly
            # instead of blocking on an idle reader.
            done, pending = await asyncio.wait({t_c2u, t_u2c}, return_when=asyncio.FIRST_COMPLETED)
            if pending:
                if t_c2u in done:
                    with contextlib.suppress(Exception):
                        await upstream_ws.close()
                if t_u2c in done:
                    with contextlib.suppress(Exception):
                        await client_ws.close()
                for p_task in pending:
                    try:
                        await asyncio.wait_for(asyncio.shield(p_task), timeout=HALF_CLOSE_DRAIN_SECONDS)
                    except (TimeoutError, asyncio.CancelledError):
                        p_task.cancel()
            for task in (*done, *pending):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        finally:
            self._upstreams.pop(conn_id, None)
            with contextlib.suppress(Exception):
                await upstream_ws.close()
            with contextlib.suppress(Exception):
                await client_ws.close()
            session = self.decoder.session_for_conn(conn_id)
            self.decoder.on_disconnect(conn_id)
            self.writer.write({"ts": utc_now_ms_iso(), "kind": "disconnect", "conn": conn_id, "session": session})

    async def _inject_terminate(self, target: dict[str, Any]) -> dict[str, Any]:
        """Send `process/terminate` on the upstream leg that owns the process and await its reply."""
        conn_id = int(target["conn"])
        out: dict[str, Any] = {"process": target["process"], "session_hash": short_hash(str(target["session"]))}
        upstream_ws = self._upstreams.get(conn_id)
        if upstream_ws is None:
            out.update(ok=False, error="connection_gone")
            return out
        rpc_id = CONTROL_RPC_ID_PREFIX + secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._injected[rpc_id] = fut
        request = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "process/terminate",
            "params": {"processId": target["process"]},
        }
        try:
            await upstream_ws.send(json.dumps(request, ensure_ascii=False))
            reply = await asyncio.wait_for(fut, timeout=CONTROL_TERMINATE_TIMEOUT_SECONDS)
        except (TimeoutError, ConnectionClosed) as exc:
            out.update(ok=False, error=type(exc).__name__)
            return out
        finally:
            self._injected.pop(rpc_id, None)
        if reply.get("error") is not None:
            err = reply["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            out.update(ok=False, error=redact_text(str(msg or "rpc error"))[:240])
        else:
            out.update(ok=True)
        self.writer.write(
            {
                "ts": utc_now_ms_iso(),
                "kind": "signal",
                "origin": "dot_bridge_control",
                "direction": "c2u",
                "conn": conn_id,
                "session": target["session"],
                "process": target["process"],
                "thread": target.get("thread"),
                "tool_call": target.get("tool_call"),
                "method": "process/terminate",
                "signal": "terminate",
                "ok": out["ok"],
                "error": out.get("error"),
            }
        )
        return out

    async def _control_dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        method = req.get("method")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        thread_id = params.get("thread_id") if isinstance(params.get("thread_id"), str) else None
        tool_call_id = params.get("tool_call_id") if isinstance(params.get("tool_call_id"), str) else None
        process_id = params.get("process_id") if isinstance(params.get("process_id"), str) else None
        if method not in ("list", "terminate"):
            raise ExecControlError(f"Unknown control method {method!r}.", code="exec_control_unknown_method")
        if not thread_id and not tool_call_id:
            raise ExecControlError("thread_id or tool_call_id is required.", code="exec_control_missing_target")
        targets = self.decoder.live_processes(
            thread_id=thread_id or None, tool_call_id=tool_call_id or None, process_id=process_id or None
        )
        if method == "list":
            return {
                "matched": [
                    {
                        "process": t["process"],
                        "session_hash": short_hash(str(t["session"])),
                        "tool_call": t["tool_call"],
                    }
                    for t in targets
                ]
            }
        results = await asyncio.gather(*(self._inject_terminate(t) for t in targets))
        return {"matched": len(targets), "terminated": [r for r in results if r.get("ok")], "results": list(results)}

    async def _handle_control(self, ws: ServerConnection) -> None:
        try:
            async for msg in ws:
                text = msg.decode("utf-8", errors="replace") if isinstance(msg, bytes) else msg
                try:
                    req = json.loads(text)
                except ValueError:
                    await ws.send(json.dumps(_jsonrpc_error(None, "invalid JSON")))
                    continue
                if not isinstance(req, dict):
                    await ws.send(json.dumps(_jsonrpc_error(None, "expected a JSON object")))
                    continue
                try:
                    result = await self._control_dispatch(req)
                    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req.get("id"), "result": result}
                except BridgeError as exc:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": req.get("id"),
                        "error": {"code": -32602, "message": str(exc), "data": {"code": exc.code}},
                    }
                await ws.send(json.dumps(reply, ensure_ascii=False))
        except ConnectionClosed:
            pass

    def _write_control_file(self) -> None:
        if not self.enable_control:
            return
        _ensure_private_dir(self.log_dir)
        payload = {
            "version": CONTROL_FILE_VERSION,
            "url": self.control_url,
            "token": self._control_token,
            "pid": os.getpid(),
        }
        # It carries the control token: owner-only on Windows too (a protected DACL), and
        # never visible half-written.
        atomic_write_bytes(self.control_file, json.dumps(payload).encode("utf-8"), private=True)

    def _remove_control_file(self) -> None:
        if not self.enable_control:
            return
        # Another proxy may have replaced the file since; only remove our own.
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(self.control_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and hmac.compare_digest(str(data.get("token") or ""), self._control_token):
                self.control_file.unlink()

    async def _serve_async(self, on_ready=None) -> None:
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._stop_future = loop.create_future()
        address = (self.listen_host, self.listen_port)
        family = socket.AF_INET6 if ":" in self.listen_host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with checked_bind(sock, address):
                sock.bind(address)
            server: Server = await ws_async_serve(
                self._handle_client,
                sock=sock,
                process_request=self._process_request,
                **_WS_TRANSPORT_OPTS,
            )
        except BaseException:
            sock.close()
            raise
        try:
            for sock in server.sockets or ():
                addr = sock.getsockname()
                if isinstance(addr, tuple) and len(addr) >= 2:
                    self._bound_port = int(addr[1])
                    break
            self._write_control_file()
            start_ev: dict[str, Any] = {
                "ts": utc_now_ms_iso(),
                "kind": "start",
                "listen": self.listen_url,
                "upstream": self.upstream_url,
                "control": self.enable_control,
            }
            for key, val in self.start_info.items():
                start_ev.setdefault(key, val)
            self.writer.write(start_ev)
            self._ready_ev.set()
            if on_ready is not None:
                on_ready()
            if not self._stop_requested.is_set():
                await self._stop_future
        finally:
            for fut in list(self._injected.values()):
                if not fut.done():
                    fut.cancel()
            self._injected.clear()
            server.close()
            await server.wait_closed()
            self._remove_control_file()
            self.writer.write({"ts": utc_now_ms_iso(), "kind": "stop", "listen": self.listen_url})

    def start_background(self, *, timeout: float = 10.0) -> str:
        """Return the bound URL. Read failure_category after stopped signals thread completion."""
        self._ready_ev.clear()
        self._stop_requested.clear()
        self.stopped.clear()
        self.failure_category = None
        self._start_err = None

        def _runner() -> None:
            try:
                asyncio.run(self._serve_async())
            except BaseException as exc:
                if not self._ready_ev.is_set():
                    self._start_err = exc
                elif not self._stop_requested.is_set():
                    self.failure_category = "runtime_error"
            finally:
                if not self._ready_ev.is_set():
                    self.failure_category = "startup_error"
                    if self._start_err is None:
                        self._start_err = RuntimeError(
                            "The exec proxy stopped before startup. Run dot_bridge exec wrap again."
                        )
                elif not self._stop_requested.is_set() and self.failure_category is None:
                    self.failure_category = "unexpected_exit"
                self.stopped.set()
                self._ready_ev.set()

        self._thread = threading.Thread(target=_runner, name="dot-bridge-exec-proxy", daemon=True)
        self._thread.start()
        if not self._ready_ev.wait(timeout=timeout):
            raise TimeoutError("Timed out starting exec WS proxy.")
        if self._start_err is not None:
            raise self._start_err
        return self.listen_url

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop_requested.set()
        loop = self._loop
        fut = self._stop_future
        if loop is not None and fut is not None and not self.stopped.is_set():

            def request_stop() -> None:
                if not fut.done():
                    fut.set_result(None)

            # The runner may close its event loop between the check and the callback.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(request_stop)
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def serve_forever(self, on_ready=None) -> None:
        """Run the proxy in the foreground until KeyboardInterrupt."""
        try:
            asyncio.run(self._serve_async(on_ready))
        except KeyboardInterrupt:
            pass


def read_control_file(log_dir: Path) -> dict[str, Any] | None:
    """Load the proxy control descriptor from `<log_dir>/exec-control.json`, or None when absent/invalid."""
    path = log_dir.expanduser().resolve() / CONTROL_FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != CONTROL_FILE_VERSION:
        return None
    url = data.get("url")
    token = data.get("token")
    if not isinstance(url, str) or not isinstance(token, str) or not token:
        return None
    try:
        validate_loopback_ws_url(url)
    except ValidationError:
        return None
    return {"url": url, "token": token}


def control_request(
    log_dir: Path,
    method: str,
    params: dict[str, Any],
    *,
    timeout: float = CONTROL_TERMINATE_TIMEOUT_SECONDS + 5.0,
) -> dict[str, Any] | None:
    """Send one request to a running proxy's control endpoint.

    Returns the JSON-RPC result, or None when no proxy is reachable (callers fall back).
    Raises ExecControlError when the proxy answers with an error.
    """
    desc = read_control_file(log_dir)
    if desc is None:
        return None
    from websockets.sync.client import connect as ws_sync_connect

    try:
        with ws_sync_connect(
            desc["url"],
            additional_headers={"Authorization": f"Bearer {desc['token']}"},
            open_timeout=min(timeout, 5.0),
            proxy=None,
            compression=None,
            ping_interval=None,
        ) as ws:
            ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
            raw = ws.recv(timeout=timeout)
    except (OSError, TimeoutError, ConnectionClosed, ValueError):
        return None
    except Exception as exc:  # websockets raises InvalidStatus/InvalidHandshake for stale or foreign ports
        if type(exc).__module__.startswith("websockets"):
            return None
        raise
    reply = json.loads(raw)
    if isinstance(reply, dict) and reply.get("error") is not None:
        err = reply["error"]
        data = err.get("data") if isinstance(err, dict) else None
        code = data.get("code") if isinstance(data, dict) else None
        raise ExecControlError(str(err.get("message") if isinstance(err, dict) else err), code=code)
    result = reply.get("result") if isinstance(reply, dict) else None
    return result if isinstance(result, dict) else None
