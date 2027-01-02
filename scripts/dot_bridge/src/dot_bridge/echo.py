# SPDX-License-Identifier: 0BSD
"""Startup-only, authenticated wire fixtures. No dispatcher, profile, relay or worker."""

from __future__ import annotations

import hmac
import json
import re
import secrets
import socket
import socketserver
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler
from typing import Any

from .anthropic import MessagesEncoder, error_response, parse_messages
from .errors import ValidationError
from .http_server import (
    LOOPBACK_HOSTS,
    MAX_CONFIGURABLE_BODY_BYTES,
    BridgeHTTPServer,
    HttpGatewayConfig,
    SlidingWindowLimiter,
    _decompress_body_bounded,
    drain_rejected_post,
    hash_token,
    load_token_file,
    messages_auth_headers,
    parse_token_specs,
)
from .provider_bridge import Out, chat_to_responses, responses_usage
from .registry import process as bridge_env
from .responses import ChatEncoder, ResponsesEncoder

FIXTURES = ("text", "tool", "media", "summary", "error", "rate-limit", "unavailable")
FIXTURE_TOOL = "dot_bridge_echo_fixture"
# 16x16 solid turquoise, independent of all request bytes.
FIXTURE_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAI0lEQVR4nGN0eHCBgRTARJJqhlENxAEmItXBwagGYgDJoQQAHvoCEJDE0+o"
    "AAAAASUVORK5CYII="
)
_RESPONSES = "/v1/responses"
_CHAT = "/v1/chat/completions"
_MESSAGES = "/v1/messages"
_COUNT = "/v1/messages/count_tokens"
_USAGE = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


def _fixture_call(body: dict, key: bytes) -> dict | None:
    """Only the reserved, explicitly advertised zero-argument function. No tool executor."""
    items = body.get("input")
    if isinstance(items, list):
        outputs = [i for i in items if isinstance(i, dict) and i.get("type") == "function_call_output"]
        if outputs:
            call_id = outputs[-1].get("call_id")
            if not isinstance(call_id, str) or not re.fullmatch(r"call_[0-9a-f]{48}", call_id):
                raise ValidationError("Unexpected fixture result.")
            if not hmac.compare_digest(call_id[-32:], hmac.digest(key, call_id[5:21].encode(), "sha256").hex()[:32]):
                raise ValidationError("Unknown fixture call.")
            return None
    tools = body.get("tools")
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, dict):
        choice = choice.get("function", choice)
        choice = choice.get("name") if isinstance(choice, dict) else None
    if not isinstance(tools, list) or len(tools) != 1 or choice not in ("auto", "required", FIXTURE_TOOL):
        raise ValidationError("Advertise only the fixture function.")
    tool = tools[0]
    if not isinstance(tool, dict) or tool.get("type") != "function" or tool.get("name") != FIXTURE_TOOL:
        raise ValidationError("Expected the fixture function.")
    schema = tool.get("parameters")
    if (
        not isinstance(schema, dict)
        or schema.get("type") != "object"
        or schema.get("properties")
        or schema.get("required")
    ):
        raise ValidationError("The fixture function takes no arguments.")
    nonce = secrets.token_hex(8)
    return {
        "type": "function_call",
        "id": "fc_" + nonce,
        "status": "completed",
        "call_id": "call_" + nonce + hmac.digest(key, nonce.encode(), "sha256").hex()[:32],
        "name": FIXTURE_TOOL,
        "arguments": "{}",
    }


def _media_count(items: list | str) -> int:
    """Parse message and tool parts offline, retaining only a count."""
    from .media import MediaBudget, normalize_parts

    budget = MediaBudget()
    count = 0
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            raise ValidationError("Expected an input item.")
        content = item.get("output") if item.get("type") == "function_call_output" else item.get("content")
        if isinstance(content, list | dict):
            parts = normalize_parts(content, budget=budget, allow_https=False)
            count += sum(p.kind != "text" for p in parts)
    return count


def _script(body: dict, fixture: str, key: bytes, reasoning: bool, count: int) -> list[Out]:
    events = []
    if fixture == "summary" and reasoning:
        events.append(Out("reasoning", key="0", text="Synthetic offline summary."))
    call = _fixture_call(body, key) if fixture == "tool" else None
    if call:
        events.append(Out("tool_call", item=call))
    else:
        text = f"ECHO_MEDIA parts={count}" if fixture == "media" else "ECHO_OK"
        events.append(Out("text", key="echo", text=text))
    events.append(Out("end", status="completed", usage=dict(_USAGE)))
    return events


def _frame(value: dict, event: str = "") -> str:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(value)}\n\n"


def _openai(path: str, body: dict, events: list[Out], fixture: str) -> tuple[dict, str]:
    model = body.get("model") or "echo"
    uid = secrets.token_hex(12)
    if path == _CHAT:
        chat = ChatEncoder("chatcmpl-" + uid, model)
        chunks = []
        for out in events:
            if out.kind == "tool_call":
                chunks.extend(chat.tool_call(out.item))
            elif out.kind == "text":
                chunks.extend(chat.text(out.text))
        options = body.get("stream_options")
        chunks.extend(
            chat.finish(_USAGE, include_usage=isinstance(options, dict) and options.get("include_usage") is True)
        )
        return chat.result(_USAGE), "".join(map(_frame, chunks)) + "data: [DONE]\n\n"

    enc = ResponsesEncoder("resp_" + uid, model)
    frames = [("response.created", {"response": enc.base()}), ("response.in_progress", {"response": enc.base()})]
    if fixture == "media":
        image = {"type": "image_generation_call", "id": "ig_" + uid, "status": "in_progress"}
        frames.append(("response.output_item.added", {"output_index": 0, "item": image}))
        done = {**image, "status": "completed", "result": FIXTURE_PNG}
        enc.output.append(done)
        frames.append(("response.output_item.done", {"output_index": 0, "item": done}))
    for out in events:
        if out.kind == "tool_call":
            frames.extend(enc.tool_call(out.item))
        elif out.kind == "reasoning":
            frames.extend(enc.reasoning(out.key, out.text))
        elif out.kind == "text":
            frames.extend(enc.text(out.key, out.text))
    tail, result = enc.completed(responses_usage(_USAGE))
    return result, "".join(
        _frame({"type": kind, "sequence_number": n, **data}, kind) for n, (kind, data) in enumerate(frames + tail)
    )


class EchoServer(BridgeHTTPServer):
    """No reverse DNS on bind. Doctor observes only successful local writes."""

    delivered: threading.Event

    _bind_address = socketserver.TCPServer.server_bind

    def server_bind(self) -> None:
        super().server_bind()
        self.server_name, self.server_port = self.server_address[:2]
        self.delivered = threading.Event()
        self.first_refusal = None
        self.features = set()
        self.long_output = False

    def handle_error(self, request, client_address):
        # Do not let socket errors print request data.
        pass


def create_echo_server(config: HttpGatewayConfig, *, fixture: str = "text") -> EchoServer:
    if config.force_plane != "echo" or fixture not in FIXTURES:
        raise ValidationError("Echo requires --force-plane echo and a known fixture.")
    if config.host not in LOOPBACK_HOSTS or not config.principals or config.allow_unauthenticated_loopback:
        raise ValidationError("Echo requires loopback and a dedicated token.")
    if any(p.profile or not re.fullmatch("[0-9a-fA-F]{64}", p.token_sha256) for p in config.principals):
        raise ValidationError("Use an unbound token for echo.")
    if (
        config.fallback_plane != "none"
        or config.default_plane != "worker"
        or config.allow_codex_credits
        or config.usage_passthrough
        or config.worker_environment != "none"
        or config.default_dot
        or getattr(config, "dot_pool", None)
        or getattr(config, "hedge_first_output", 0)
    ):
        raise ValidationError("Echo cannot use backend routing, fallback, environments or relays.")
    if not 1024 <= config.max_body_bytes <= MAX_CONFIGURABLE_BODY_BYTES or config.rate_limit_per_min < 1:
        raise ValidationError("Invalid echo body or rate limit.")
    principals = tuple(p.token_sha256.lower() for p in config.principals)
    limiter = SlidingWindowLimiter(config.rate_limit_per_min)
    preauth = SlidingWindowLimiter(max(60, 2 * config.rate_limit_per_min))
    capacity = threading.BoundedSemaphore(config.places())
    lock = threading.Lock()
    tried: set[str] = set()
    signing_key = secrets.token_bytes(32)

    class Handler(BaseHTTPRequestHandler):
        _body_consumed = False

        def setup(self):
            self.request.settimeout(config.socket_timeout)
            super().setup()

        def log_message(self, *args):
            pass

        def end_headers(self):
            self.send_header("x-dot-bridge-route", "echo")
            self.send_header("x-dot-bridge-billing", "none")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            super().end_headers()

        def _send(self, status: int, data: dict | str, retry: int = 0):
            stream = isinstance(data, str)
            payload = (data if stream else json.dumps(data)).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if retry:
                self.send_header("Retry-After", str(retry))
            self.end_headers()
            self.wfile.write(payload)
            if status >= 400 and self.command == "POST" and not self._body_consumed:
                drain_rejected_post(self, None)

        def _error(self, status: int, retry: int = 0, reason: str = ""):
            if self.path.partition("?")[0] in (_RESPONSES, _CHAT, _MESSAGES, _COUNT):
                with lock:
                    if not self.server.first_refusal:
                        self.server.first_refusal = reason or f"HTTP {status} on the echo route."
            kind, code, message = {
                400: (
                    "invalid_request_error",
                    "validation_error",
                    "Invalid echo request. Check the headers and JSON body for this endpoint.",
                ),
                401: (
                    "authentication_error",
                    "invalid_bearer_token",
                    "Echo requires authentication. Send your current gateway token.",
                ),
                403: (
                    "permission_error",
                    "permission_denied",
                    "Echo requires a loopback Host header and no Origin header. Connect directly from a local client.",
                ),
                404: (
                    "not_found_error",
                    "route_not_found",
                    "Unknown echo endpoint. Check the request path and method.",
                ),
                413: (
                    "request_too_large",
                    "request_too_large",
                    "The echo request exceeds the body limit. Send a smaller body.",
                ),
                429: (
                    "rate_limit_error",
                    "rate_limit_exceeded",
                    "Echo is limiting requests. Wait for the Retry-After interval.",
                ),
                500: (
                    "api_error",
                    "echo_error",
                    "The offline echo check failed. Ask the gateway operator to check the selected fixture.",
                ),
                503: (
                    "server_error",
                    "pool_unavailable",
                    "Echo is temporarily unavailable. Wait for the Retry-After interval.",
                ),
            }[status]
            error = {"type": kind, "message": message}
            if self.path.startswith(_MESSAGES):
                self._send(status, error_response(status, error["message"]), retry)
            else:
                self._send(status, {"error": {**error, "code": code}}, retry)

        def send_error(self, code, message=None, explain=None):
            # BaseHTTPRequestHandler otherwise reflects the request line as HTML.
            self.close_connection = True
            self._error(400 if code != 501 else 404)

        def _principal(self) -> str | None:
            auth, api = messages_auth_headers(self.headers, messages=self.path.partition("?")[0] in (_MESSAGES, _COUNT))
            if len(auth) + len(api) != 1:
                return None
            if auth and not auth[0].startswith("Bearer "):
                return None
            value = (auth[0][7:] if auth else api[0]).strip()
            if not value:
                return None
            digest = hash_token(value)
            matched = None
            for expected in principals:
                if hmac.compare_digest(digest, expected):
                    matched = expected
            return matched

        def _handle(self):
            self.close_connection = True
            allowed, retry = preauth.allow("loopback")
            if not allowed:
                return self._error(429, retry)
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or not re.fullmatch(
                r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?", hosts[0].lower()
            ):
                return self._error(403)
            if "Origin" in self.headers:
                return self._error(403)
            principal = self._principal()
            if principal is None:
                return self._error(401)
            allowed, retry = limiter.allow(principal)
            if not allowed:
                return self._error(429, retry)
            if any(
                k in self.headers for k in ("x-dot-bridge-plane", "x-dot-bridge-environment", "x-dot-bridge-fallback")
            ):
                return self._error(400)
            path = self.path.partition("?")[0]
            if self.command == "GET":
                if path in ("/healthz", "/readyz"):
                    return self._send(200, {"ok": True, "route": "echo", "billing": "none"})
                if path == "/v1/models":
                    return self._send(200, {"object": "list", "data": [{"object": "model", "id": "echo"}]})
                if path == "/v1/codex/usage":
                    self.server.features.add("usage")
                    return self._send(
                        200,
                        {
                            "reached": False,
                            "usage_periods": [
                                {"period": "month", "current_usage_amount": {"unit": "usd", "amount": "0.00"}}
                            ],
                        },
                    )
                if path == "/v1/codex/models":
                    return self._send(200, {"models": [{"slug": "echo", "display_name": "Offline echo"}]})
                return self._error(404)
            if path not in (_RESPONSES, _CHAT, _MESSAGES, _COUNT):
                return self._error(404)
            if not capacity.acquire(blocking=False):
                return self._error(429, 1)
            try:
                self._post(path, principal)
            except ValidationError as exc:
                # Do not reflect untrusted input. Only retain static parser diagnostics locally.
                reason = str(exc)
                self._error(400, reason=reason if re.fullmatch(r"[A-Za-z][A-Za-z .,_-]{1,150}", reason) else "")
            except (ValueError, RecursionError, zlib.error):
                self._error(400)
            except OSError:
                self.close_connection = True
            except Exception:
                self._error(500)
            finally:
                capacity.release()

        do_GET = do_POST = _handle

        def _post(self, path: str, principal: str):
            lengths = self.headers.get_all("Content-Length", [])
            if (
                "Transfer-Encoding" in self.headers
                or len(lengths) != 1
                or not lengths[0].isascii()
                or not lengths[0].isdigit()
            ):
                return self._error(400)
            length = int(lengths[0])
            if length > config.max_body_bytes:
                return self._error(413)
            raw = self.rfile.read(length)
            self._body_consumed = True
            if len(raw) != length:
                return self._error(400)
            raw = _decompress_body_bounded(raw, self.headers.get("Content-Encoding", ""), config.max_body_bytes)
            body = json.loads(raw)
            if not isinstance(body, dict) or not isinstance(body.get("stream", False), bool):
                return self._error(400)
            for feature in ("stream", "tools", "tool_choice", "thinking", "reasoning"):
                if body.get(feature):
                    self.server.features.add(feature)
            if "anthropic-beta" in self.headers:
                self.server.features.add("beta")
            if isinstance(body.get("thinking"), dict) and body["thinking"].get("display") in (
                "updates",
                "omitted",
                "summarized",
            ):
                self.server.features.add("display=" + body["thinking"]["display"])
            if path == _COUNT:
                self.server.features.add("count_tokens")
            model = body.get("model", "echo")
            if not isinstance(model, str) or not re.fullmatch(r"[\w.-]{1,128}", model):
                return self._error(400)
            request = None
            key = hmac.digest(signing_key, principal.encode(), "sha256")
            if path in (_MESSAGES, _COUNT):
                request = parse_messages(
                    body, dict(self.headers), principal_id=principal, signing_key=key, count_only=path == _COUNT
                )
                if path == _COUNT:
                    return self._send(200, request.count_tokens())
                normalized = request.body
            elif path == _CHAT:
                normalized = chat_to_responses(body)
            else:
                normalized = body
            if not isinstance(normalized.get("input"), str | list) or not normalized["input"]:
                return self._error(400)
            if fixture == "error":
                return self._error(500)
            if fixture in ("rate-limit", "unavailable"):
                with lock:
                    first = principal not in tried
                    tried.add(principal)
                if first:
                    return self._error(429 if fixture == "rate-limit" else 503, 1)
            count = 0
            if fixture == "media":
                count = _media_count(body["messages"] if path == _CHAT else normalized["input"])
            if count:
                self.server.features.add("media")
            events = _script(normalized, fixture, key, config.reasoning_summaries, count)
            if self.server.long_output and fixture == "text":
                events[0] = Out("text", key="echo", text="offline line\n" * 8192 + "ECHO_LONG_END")
                self.server.features.add("long_output")
            if request is not None:
                enc = MessagesEncoder(request, "resp_" + secrets.token_hex(12), reasoning=config.reasoning_summaries)
                frames = list(enc.events(iter(events)))
                if enc.error:
                    return self._error(400)
                result = enc.message
                stream = "".join(_frame(event, event["type"]) for event in frames)
            else:
                result, stream = _openai(path, body, events, fixture)
            self._send(200, stream if body.get("stream") else result)
            # Doctor requires a completed stream with the expected wire evidence.
            if body.get("stream") and (
                (path == _RESPONSES and (fixture != "media" or count > 0))
                or (
                    path == _MESSAGES
                    and any(part["type"] == "thinking" for part in result["content"])
                    == (fixture == "summary" and request.thinking and config.reasoning_summaries)
                )
            ):
                self.server.delivered.set()

    class Listener(EchoServer):
        address_family = socket.AF_INET6 if ":" in config.host else socket.AF_INET

    host = "::1" if ":" in config.host else "127.0.0.1"
    return Listener((host, config.port), Handler)


def serve_echo(args: Any) -> int:
    """CLI fast path, called before resolving a profile or constructing the dispatcher."""
    if (
        args.force_plane != "echo"
        or args.dots_only
        or getattr(args, "dot_pool", None)
        or getattr(args, "hedge_first_output", 0)
        or getattr(args, "idle_refresh_days", 0)
    ):
        raise ValidationError("Echo must be selected alone at startup.")
    tokens = list(args.token)
    value = bridge_env.get("DOT_BRIDGE_HTTP_TOKEN")
    if value:
        tokens.append(value)
    principals = [*parse_token_specs(tokens), *parse_token_specs(args.token_sha256, already_hashed=True)]
    for path in args.token_file:
        principals.extend(load_token_file(path))
    config = HttpGatewayConfig(
        host=args.host,
        port=args.port,
        force_plane=args.force_plane,
        fallback_plane=args.fallback_plane,
        default_plane=args.default_plane,
        default_dot=args.dot,
        worker_environment=args.worker_environment,
        usage_passthrough=args.usage_passthrough,
        allow_codex_credits=args.allow_codex_credits,
        principals=tuple(principals),
        rate_limit_per_min=args.rate_limit,
        max_body_bytes=args.max_body_mib * 1024 * 1024,
        reasoning_summaries=not args.no_reasoning_summaries,
    )
    with create_echo_server(config, fixture=args.echo_fixture or "text") as server:
        print(
            f"dot_bridge offline echo listening on loopback port {server.server_port} (billing none)", file=sys.stderr
        )
        if args.as_json:
            from .cli import tell_listening

            tell_listening(config.host, server.server_port, route="echo", billing="none")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
