# SPDX-License-Identifier: 0BSD
"""Transparent loopback WebSocket proxy for Plane 3 `codex exec-server` recording and policy guardrails.

Sits between `codex exec-server forward --connect ws://127.0.0.1:<listen>` and
`codex exec-server --listen ws://127.0.0.1:<upstream>`:
- Loopback-only bind & upstream enforcement
- 64 MiB frame/message limit + TCP_NODELAY (matches exec-server relay for large fs/writeFile)
- Graceful half-close flushing (does not abort opposite direction immediately)
- Logs upstream connection errors as `connect_error` events
- Optional policy guardrails (`ExecPolicyGuard`) returning JSON-RPC error on blocked requests

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import json
import socket
import threading
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any

from websockets.asyncio.client import connect as ws_async_connect
from websockets.asyncio.server import Server, ServerConnection
from websockets.asyncio.server import serve as ws_async_serve
from websockets.exceptions import ConnectionClosed

from .errors import ValidationError, redact_text
from .exec_recorder import DailyJsonlWriter, ExecPolicyGuard, ExecProtocolDecoder, utc_now_ms_iso

MAX_WS_MESSAGE_BYTES = 64 * 1024 * 1024  # 64 MiB
HALF_CLOSE_DRAIN_SECONDS = 0.25


def _reject_browser_origin(connection: ServerConnection, request: Any) -> Any:
    """Reject cross-origin browser WebSocket handshakes (CSWSH prevention)."""
    headers = getattr(request, "headers", None)
    if headers is not None and headers.get("Origin") is not None:
        return connection.respond(HTTPStatus.FORBIDDEN, "Browser Origin requests are rejected.\n")
    return None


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
    ) -> None:
        self.upstream_url = validate_loopback_ws_url(upstream_url)
        self.listen_host = _validate_loopback_host(listen_host)
        self.listen_port = int(listen_port)
        self.writer = DailyJsonlWriter(log_dir)
        self.decoder = ExecProtocolDecoder()
        self.policy = policy or ExecPolicyGuard()
        self._conn_seq = itertools.count(1)
        self._bound_port: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_future: asyncio.Future[None] | None = None
        self._thread: threading.Thread | None = None
        self._ready_ev = threading.Event()
        self._start_err: BaseException | None = None

    @property
    def listen_url(self) -> str:
        port = self._bound_port if self._bound_port is not None else self.listen_port
        return f"ws://{self.listen_host}:{port}"

    async def _handle_client(self, client_ws: ServerConnection) -> None:
        conn_id = next(self._conn_seq)
        _set_tcp_nodelay(client_ws)
        self.writer.write({"ts": utc_now_ms_iso(), "kind": "connect", "conn": conn_id, "upstream": self.upstream_url})

        try:
            upstream_ws = await ws_async_connect(
                self.upstream_url,
                max_size=MAX_WS_MESSAGE_BYTES,
                open_timeout=15.0,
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

        def _decode_and_filter_c2u(raw_text: str) -> tuple[str | None, list[dict[str, Any]]]:
            """Enforce policy on single JSON-RPC objects AND batch arrays, returning (forward_text, err_replies)."""
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                return raw_text, []

            if isinstance(parsed, dict):
                deny_reason = self.policy.check_request(parsed)
                if deny_reason is not None:
                    for ev in self.decoder.decode_frame(
                        raw_text,
                        conn_id=conn_id,
                        direction="c2u",
                        denied=True,
                        deny_reason=deny_reason,
                    ):
                        self.writer.write(ev)
                    rpc_id = parsed.get("id")
                    errs: list[dict[str, Any]] = []
                    if rpc_id is not None:
                        errs.append(
                            {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "error": {
                                    "code": -32000,
                                    "message": f"Blocked by dot_bridge policy: {deny_reason}",
                                },
                            }
                        )
                    return None, errs
                for ev in self.decoder.decode_frame(raw_text, conn_id=conn_id, direction="c2u"):
                    self.writer.write(ev)
                return raw_text, []

            if isinstance(parsed, list):
                allowed_items: list[Any] = []
                err_replies: list[dict[str, Any]] = []
                for item in parsed:
                    if isinstance(item, dict):
                        item_json = json.dumps(item, ensure_ascii=False)
                        deny_reason = self.policy.check_request(item)
                        if deny_reason is not None:
                            for ev in self.decoder.decode_frame(
                                item_json,
                                conn_id=conn_id,
                                direction="c2u",
                                denied=True,
                                deny_reason=deny_reason,
                            ):
                                self.writer.write(ev)
                            rpc_id = item.get("id")
                            if rpc_id is not None:
                                err_replies.append(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": rpc_id,
                                        "error": {
                                            "code": -32000,
                                            "message": f"Blocked by dot_bridge policy: {deny_reason}",
                                        },
                                    }
                                )
                            continue
                        for ev in self.decoder.decode_frame(item_json, conn_id=conn_id, direction="c2u"):
                            self.writer.write(ev)
                    allowed_items.append(item)
                if not allowed_items:
                    return None, err_replies
                forward_text = raw_text if not err_replies else json.dumps(allowed_items, ensure_ascii=False)
                return forward_text, err_replies

            return raw_text, []

        async def _c2u() -> None:
            try:
                async for msg in client_ws:
                    if isinstance(msg, bytes):
                        try:
                            decoded_text = msg.decode("utf-8")
                            json.loads(decoded_text)
                        except (UnicodeDecodeError, ValueError):
                            if self.policy.is_active:
                                self.writer.write(
                                    {
                                        "ts": utc_now_ms_iso(),
                                        "kind": "denied",
                                        "direction": "c2u",
                                        "conn": conn_id,
                                        "denied": True,
                                        "deny_reason": "binary_frame_blocked_under_policy",
                                        "bytes": len(msg),
                                    }
                                )
                                await client_ws.close(code=1008, reason="Binary frames blocked under active policy")
                                return
                            self.writer.write(
                                {
                                    "ts": utc_now_ms_iso(),
                                    "kind": "binary",
                                    "direction": "c2u",
                                    "conn": conn_id,
                                    "bytes": len(msg),
                                }
                            )
                            await upstream_ws.send(msg)
                            continue
                        forward_text, err_replies = _decode_and_filter_c2u(decoded_text)
                        if err_replies:
                            payload = err_replies[0] if len(err_replies) == 1 else err_replies
                            await client_ws.send(json.dumps(payload, ensure_ascii=False))
                        if forward_text is None:
                            continue
                        await upstream_ws.send(forward_text.encode("utf-8") if forward_text != decoded_text else msg)
                        continue

                    forward_text, err_replies = _decode_and_filter_c2u(msg)
                    if err_replies:
                        payload = err_replies[0] if len(err_replies) == 1 else err_replies
                        await client_ws.send(json.dumps(payload, ensure_ascii=False))
                    if forward_text is None:
                        continue
                    await upstream_ws.send(forward_text)
            except ConnectionClosed:
                pass

        async def _u2c() -> None:
            try:
                async for msg in upstream_ws:
                    if isinstance(msg, str):
                        for ev in self.decoder.decode_frame(msg, conn_id=conn_id, direction="u2c"):
                            self.writer.write(ev)
                    elif isinstance(msg, bytes):
                        try:
                            decoded_text = msg.decode("utf-8")
                            for ev in self.decoder.decode_frame(decoded_text, conn_id=conn_id, direction="u2c"):
                                self.writer.write(ev)
                        except UnicodeDecodeError:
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
            # instead of blocking 2s on an idle reader.
            done, pending = await asyncio.wait({t_c2u, t_u2c}, return_when=asyncio.FIRST_COMPLETED)
            if pending:
                if t_c2u in done:
                    try:
                        await upstream_ws.close()
                    except Exception:
                        pass
                if t_u2c in done:
                    try:
                        await client_ws.close()
                    except Exception:
                        pass
                for p_task in pending:
                    try:
                        await asyncio.wait_for(asyncio.shield(p_task), timeout=HALF_CLOSE_DRAIN_SECONDS)
                    except (TimeoutError, asyncio.CancelledError):
                        p_task.cancel()
            for task in (*done, *pending):
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        finally:
            try:
                await upstream_ws.close()
            except Exception:
                pass
            try:
                await client_ws.close()
            except Exception:
                pass
            self.decoder.on_disconnect(conn_id)
            self.writer.write({"ts": utc_now_ms_iso(), "kind": "disconnect", "conn": conn_id})

    async def _serve_async(self) -> None:
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._stop_future = loop.create_future()
        server: Server = await ws_async_serve(
            self._handle_client,
            self.listen_host,
            self.listen_port,
            max_size=MAX_WS_MESSAGE_BYTES,
            process_request=_reject_browser_origin,
        )
        try:
            for sock in server.sockets or ():
                addr = sock.getsockname()
                if isinstance(addr, tuple) and len(addr) >= 2:
                    self._bound_port = int(addr[1])
                    break
            self.writer.write(
                {
                    "ts": utc_now_ms_iso(),
                    "kind": "start",
                    "listen": self.listen_url,
                    "upstream": self.upstream_url,
                }
            )
            self._ready_ev.set()
            await self._stop_future
        finally:
            server.close()
            await server.wait_closed()
            self.writer.write({"ts": utc_now_ms_iso(), "kind": "stop", "listen": self.listen_url})

    def start_background(self, *, timeout: float = 10.0) -> str:
        """Start the proxy on a background thread and return its bound `ws://127.0.0.1:<port>` URL."""
        self._ready_ev.clear()
        self._start_err = None

        def _runner() -> None:
            try:
                asyncio.run(self._serve_async())
            except BaseException as exc:
                self._start_err = exc
                self._ready_ev.set()

        self._thread = threading.Thread(target=_runner, name="dot-bridge-exec-proxy", daemon=True)
        self._thread.start()
        if not self._ready_ev.wait(timeout=timeout):
            raise TimeoutError("Timed out starting exec WS proxy.")
        if self._start_err is not None:
            raise self._start_err
        return self.listen_url

    def stop(self, *, timeout: float = 5.0) -> None:
        loop = self._loop
        fut = self._stop_future
        if loop is not None and fut is not None and not fut.done():
            loop.call_soon_threadsafe(fut.set_result, None)
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def serve_forever(self) -> None:
        """Run the proxy in the foreground until KeyboardInterrupt."""
        try:
            asyncio.run(self._serve_async())
        except KeyboardInterrupt:
            pass
