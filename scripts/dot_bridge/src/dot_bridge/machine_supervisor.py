# SPDX-License-Identifier: 0BSD
"""One process on the PC for every registered machine: the reverse tunnels and the guarded way to the gateway.

A machine reaches this PC only through its own SSH reverse forward, which ends at a TLS listener of its own here. The
listener knows the digest of that machine's token, lets model requests through and nothing else, and puts the
gateway's own token on them. So a machine never holds a credential of the gateway, and removing it ends its access at
once. Every machine counts as hostile to the others and to this PC: nothing is shared between two connections, and
everything that a machine sends passes the strict parsers here and in machine_link.

Every connection of a tunnel asks for a new port. A dead SSH session can keep its old port for many minutes, and this
PC does not control the SSH server. Both ends exchange a short beat, so each of them notices a silent break by itself.

Keep the imports small: this process stays in memory for the whole session of the user.
"""

import asyncio
import collections
import contextlib
import functools
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import ssl
import subprocess
import sys
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from filelock import Timeout

from .windows_console import terminal_options
from . import ssh_family
from . import machine_rules
from .profile_log import ProfileRotatingHandler
from .profile_locks import FileLock
from .errors import BridgeError, PolicyRefusal, redact_text
from .fileio import atomic_write_text, read_shared
from .machine_link import (
    BOOT,
    CONNECT_S,
    LINE_LIMIT,
    config_argv,
    conflicts,
    foreground_gateway,
    foreground_token,
    forget_gateway,
    message,
    ours,
    outcome_path,
    refused_turn_marker,
    parse_line,
    pool_home,
    program_id,
    read_json,
    ssh_argv,
    ssh_diagnostic,
    _CODES,
)

# More often than any SSH server asks for a sign of life, so an idle tunnel is never cut.
BEAT_S = 5
SILENCE_S = 30
MAX_DELAY_S = 60
UNREACHABLE_S = 20 * 60
PROBE_S = 30 * 60
MISSING_S = 5  # So long the list of machines has to be missing before the tunnels end.
STEADY_S = 60
START_GAP_S = 0.25
GATEWAY_WAIT_S = 60
HEAD_LIMIT = 64 << 10
# All machines share the 32 slots and the 600 requests a minute of one gateway with the user's own client. These limits
# keep one machine from using them up. More requests of a machine wait here.
MAX_STREAMS = 64
MAX_REQUESTS = 10
MAX_PER_MINUTE = 200
MINUTE_S = 60
# What one standing connection may send in ten seconds before it counts as a flood.
FLOOD_BYTES = 64 << 20
FLOOD_LINES = 20000
REFUSAL_WAIT_S = 1.0
REFUSAL_BYTES = 1 << 18
MAX_BODY = 256 << 20
MAX_NOTES = 64
# The whole language of a machine: two requests and the question whether the way is open. Nothing else is forwarded.
START = re.compile(
    rb"(?:(GET) (/healthz)|(GET) (/v1/codex/models)(?:\?client_version=([A-Za-z0-9._+-]{1,64}))?"
    rb"|(POST) (/v1/responses)) HTTP/1\.1"
)
FIELD = re.compile(rb"([A-Za-z0-9!#$%&'*+.^_`|~-]+):[ \t]*([\t\x20-\x7e\x80-\xff]*)")
PASSED = {
    "accept",
    "content-encoding",
    "content-type",
    "idempotency-key",
    "originator",
    "session-id",
    "session_id",
    "thread-id",
    "turn-id",
    "user-agent",
    "version",
    "x-client-request-id",
    "x-dot-bridge-force-once",
    "x-dot-bridge-preferred-model",
    "x-request-id",
}
PASSED_FAMILY = "x-codex-"
TURN_HEADER = "x-dot-bridge-machine-turn"

log = logging.getLogger("dot_bridge.machines")


class HttpError(Exception):
    def __init__(self, status, code, text):
        super().__init__(text)
        self.status, self.code = status, code


async def read_head(reader):
    """(start line, [(name, value)]) of one HTTP message.

    The gateway reads headers more loosely than this: it also ends a line at a bare LF. So a line with any control
    character is refused, and so is every form that the pattern does not know.
    """
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError:
        raise HttpError(431, "request_header_too_large", "The request headers are too large.") from None
    start, *lines = raw[:-4].split(b"\r\n")
    headers = []
    for line in lines:
        if not (field := FIELD.fullmatch(line)):
            raise HttpError(400, "invalid_request", "Invalid header.")
        headers.append((field[1].decode().lower(), field[2].decode("latin-1").strip()))
    return start, headers


async def read_request(reader):
    """A request of a machine, or a refusal. The caller builds a new request from these fields only."""
    start, pairs = await read_head(reader)
    headers = dict(pairs)
    if len(headers) != len(pairs):
        raise HttpError(400, "invalid_request", "Two headers have the same name.")
    token = re.fullmatch("Bearer ([0-9a-f]{64})", headers.get("authorization", ""))
    if not token:
        raise HttpError(401, "machine_token_refused", "This token belongs to no registered machine.")
    known = START.fullmatch(start)
    if not known:
        raise HttpError(403, "machine_route_refused", "A machine token allows model requests only.")
    method, path, version = (known[1] or known[3] or known[6]), (known[2] or known[4] or known[7]), known[5]
    size = headers.get("content-length", "0" if method == b"GET" else "")
    if "transfer-encoding" in headers or not re.fullmatch("[0-9]{1,12}", size) or (method == b"GET" and int(size)):
        raise HttpError(411, "length_required", "Send a valid Content-Length.")
    if int(size) > MAX_BODY:
        raise HttpError(413, "payload_too_large", "The request body is too large.")
    turn = headers.get(TURN_HEADER, "")
    return dict(
        token=token[1],
        method=method.decode(),
        path=path.decode(),
        target=path.decode() + (f"?client_version={version.decode()}" if version else ""),
        size=int(size),
        wait=headers.get("x-dot-bridge-limit-wait") != "0",
        turn=turn if re.fullmatch("[0-9a-f]{32}", turn) else None,
        headers={k: v for k, v in headers.items() if k in PASSED or k.startswith(PASSED_FAMILY)},
    )


class Gateway:
    """The managed gateway of this profile. A stopped one starts on the first request, as for a local client."""

    def __init__(self, home):
        self.home, self.root = home, home / ".dot_bridge"
        self.lock = asyncio.Lock()

    def record(self):
        if row := foreground_gateway(self.root):
            return row
        if pool_home(self.home):
            return None  # A managed gateway of an earlier day would answer every worker with a sign-in error.
        row = read_json(self.root / "managed.json")
        settings = row.get("settings") if isinstance(row.get("settings"), dict) else {}
        from .credit_order import ordered_worker

        if row and (
            row.get("mode") not in ("worker", "room")
            or settings.get("allow_codex_credits")
            and not ordered_worker(settings)
        ):
            raise HttpError(
                403,
                "machine_payer_refused",
                "This gateway lacks a supported worker credit policy. Use a worker gateway with Dot credits or an explicit credit order.",
            )
        return row if isinstance(row.get("port"), int) else None

    def token(self, row):
        if row and row.get("token_file"):
            return foreground_token(row)
        try:
            text = read_shared(self.root / "managed-token.txt").strip()
        except OSError:
            return None
        return text if re.fullmatch("[0-9a-f]{64}", text) else None

    async def connect(self):
        from .errors import ValidationError
        from .gateway_client import verified_connection
        from http.client import HTTPException

        end = time.monotonic() + GATEWAY_WAIT_S
        while True:
            busy = False
            row = await asyncio.to_thread(self.record)
            token = self.token(row)
            if row and token:
                try:
                    # Keep the verified socket: a new listener could take this port between connections.
                    conn = await asyncio.to_thread(verified_connection, row, token, 5)
                    try:
                        if row.get("token_file") and await asyncio.to_thread(self.record) != row:
                            raise OSError("Foreground gateway changed")
                        reader, writer = await asyncio.open_connection(sock=conn.sock, limit=HEAD_LIMIT)
                        conn.sock = None  # asyncio now owns it
                        return reader, writer, row, token
                    finally:
                        conn.close()
                except ValidationError as exc:
                    busy = exc.code == "gateway_busy"
                    await asyncio.to_thread(forget_gateway, self.root)
                except (OSError, HTTPException, ValueError):
                    await asyncio.to_thread(forget_gateway, self.root)
            if time.monotonic() > end:
                raise HttpError(503, "gateway_unavailable", "The gateway on the PC does not run.")
            if not busy:
                await self.start(row)
            await asyncio.sleep(1)

    async def start(self, seen):
        if pool_home(self.home):
            return  # The request waits for the gateway of the operator.
        async with self.lock:
            if await asyncio.to_thread(self.record) != seen:
                return  # Another request has already started it.
            argv = [sys.executable, "-P", "-m", "dot_bridge.machines", str(self.home)]
            pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
            child = await asyncio.create_subprocess_exec(*argv, **pipes, **terminal_options())
            try:
                code = await asyncio.wait_for(child.wait(), GATEWAY_WAIT_S)
                log.info("gateway_start exit=%s", code)
            except TimeoutError:
                child.kill()
                log.warning("gateway_start reason=timeout")


class Link:
    """The standing connection of one machine with its own open calls. An answer counts only where it was asked."""

    def __init__(self, child):
        self.child, self.waiting, self.count = child, {}, 0

    def send(self, request):
        self.count += 1
        key = str(self.count)
        self.child.stdin.write(json.dumps(dict(request, id=key)).encode() + b"\n")
        return key

    def ask(self, request):
        future = asyncio.get_running_loop().create_future()
        key = self.send(request)
        self.waiting[key] = future
        return key, future

    def answer(self, data):
        key = data.get("id")
        future = self.waiting.pop(key, None) if isinstance(key, str) else None
        if future and not future.done():
            future.set_result({name: data[name] for name in ("result", "error") if name in data})

    def end(self):
        for future in self.waiting.values():
            if not future.done():
                future.set_result(dict(lost=True))


class Supervisor:
    def __init__(self, home, instance, version):
        self.home, self.instance, self.version = home, instance, version
        self.root = home / ".dot_bridge" / "machines"
        self.gateway = Gateway(home)
        self.machines, self.stamp, self.missing = {}, None, None
        self.tasks, self.wakes, self.streams, self.used = {}, {}, {}, {}
        self.servers, self.ports, self.notes = {}, {}, {}
        self.slots, self.recent = {}, {}
        self.states = {}
        self.waiting = {}
        self.saved = None
        self.tls = None
        # The control channel is for this user on this PC. No tunnel leads to its port.
        self.secret, self.control, self.program = secrets.token_hex(32), None, program_id()
        self.links = {}
        self.next_start = 0.0
        self.recheck = asyncio.Event()
        self.checked = asyncio.Event()

    # --- registry and state files

    def reload(self):
        path = self.root / "machines.json"
        try:
            info = path.stat()
        except FileNotFoundError:
            # On Windows the file can be missing for a moment while another process replaces it.
            self.missing = self.missing or time.monotonic()
            if time.monotonic() - self.missing >= MISSING_S:
                self.machines, self.stamp = {}, None
            return
        except OSError:
            return
        self.missing = None
        if self.stamp != (stamp := (info.st_mtime_ns, info.st_size)):
            try:
                rows = ours(json.loads(read_shared(path))["machines"], self.home)
            except (OSError, ValueError, KeyError, AttributeError):
                return  # Keep the last good list. The next look reads it again.
            self.machines, self.stamp = rows, stamp

    def set_state(self, name, state, **fields):
        old = self.states.get(name, {})
        since = old.get("since") if old.get("state") == state else time.time()
        since = fields.pop("since", since)
        if up_at := time.time() if state == "up" else old.get("up_at"):
            fields["up_at"] = up_at
        self.states[name] = dict(state=state, since=since, attempts=old.get("attempts", 0), **fields)
        if old.get("state") != state:
            if state == "unreachable":
                log.info("tunnel state=unreachable %s", fields["notice"])
            else:
                log.info("tunnel machine=%s state=%s reason=%s", name, state, fields.get("reason", "none"))

    async def save(self):
        body = dict(instance=self.instance, pid=os.getpid(), version=self.version, tunnels=self.states)
        for name, turn, notice in self.waiting.values():
            body.setdefault("waiting", {}).setdefault(name, {}).setdefault(turn, notice["waiting_since"])
            if "limit_code" in notice or "waiting_for_credits" in notice:
                body.setdefault("waiting_limits", {}).setdefault(name, {})[turn] = notice
        body.update(control=self.control, secret=self.secret, program=self.program)
        text = json.dumps(body)
        if text != self.saved:
            try:
                await asyncio.to_thread(atomic_write_text, self.root / "supervisor.json", text, private=True)
                self.saved = text
            except OSError as exc:
                log.warning("state reason=write_failed detail=%s", type(exc).__name__)

    # --- tunnels

    async def config_conflicts(self, row):
        # Cancellation on removal must also stop a stalled configuration probe.
        from .compute_keys import own_pipes

        pipes = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            async with ssh_family.connect(config_argv(row), env=own_pipes(), **pipes, **terminal_options()) as child:
                output, _ = await asyncio.wait_for(child.communicate(), 20)
        except (TimeoutError, OSError, subprocess.SubprocessError):
            return []
        return conflicts(output)

    async def tunnel(self, name):
        delay = 1
        failures = 0
        while True:
            now = time.monotonic()
            self.next_start = max(now, self.next_start) + START_GAP_S
            await asyncio.sleep(self.next_start - START_GAP_S - now)
            begun, reason, tried = None, "failed", False
            try:
                old = self.states.get(name, {})
                if old.get("state") != "unreachable":
                    self.set_state(name, "connecting", reason=old.get("reason"))
                self.states[name]["attempts"] += 1
                from .machines import quiet_notice

                if self.machines[name].get("lease") and await asyncio.to_thread(
                    quiet_notice, self.home, self.machines[name]
                ):
                    reason = "lease_quiet"
                elif await self.config_conflicts(self.machines[name]):
                    reason = "ssh_config_conflict"
                else:
                    if not failures:
                        first, since = time.monotonic(), time.time()
                    tried = True
                    begun, reason = await self.connection(name)
            except (OSError, BridgeError) as exc:
                reason = type(exc).__name__
            if begun and time.monotonic() - begun > STEADY_S:
                delay = 1
            wait = delay * random.uniform(0.8, 1.2)
            # Only consecutive connection failures count. A quiet lease and
            # a local configuration conflict say nothing about reachability.
            failures = failures + 1 if tried and begun is None else 0
            if failures >= 3 and time.monotonic() - first >= UNREACHABLE_S:
                wait = PROBE_S
                stamp = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
                notice = (
                    f"{name} not reachable since {stamp}. Retrying every 30 minutes. "
                    f"Retry now with dot_bridge machine check {name} or forget it with dot_bridge machine remove {name}."
                )
                self.set_state(
                    name, "unreachable", since=since, notice=notice, reason=reason, retry_at=time.time() + wait
                )
            else:
                self.set_state(name, "waiting", reason=reason, retry_at=time.time() + wait)
            wake = self.wakes.setdefault(name, asyncio.Event())
            try:
                await asyncio.wait_for(wake.wait(), wait)
                delay = 1
            except TimeoutError:
                delay = min(MAX_DELAY_S, delay * 2)
            wake.clear()

    async def connection(self, name):
        """One SSH process. Returns (time when it was up or None, reason of its end)."""
        row = self.machines[name]
        port = random.randrange(20000, 60000)
        forward = ("-R", f"127.0.0.1:{port}:127.0.0.1:{self.ports[name]}")
        options = ("-o", "ExitOnForwardFailure=yes", "-o", "ClearAllForwardings=no", *forward)
        pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
        argv = ssh_argv(row, BOOT, *options)
        async with ssh_family.connect(argv, limit=LINE_LIMIT, **pipes, **terminal_options()) as child:
            return await self.exchange(name, row, port, child)

    async def exchange(self, name, row, port, child):
        begun, last, detail = None, time.monotonic(), b""
        link = Link(child)

        async def listen():
            nonlocal begun, last
            refused = None
            since, taken, lines = time.monotonic(), 0, 0
            while line := await child.stdout.readline():
                if time.monotonic() - since > 10:
                    since, taken, lines = time.monotonic(), 0, 0
                taken, lines = taken + len(line), lines + 1
                if taken > FLOOD_BYTES or lines > FLOOD_LINES:
                    return "flood"
                if (data := parse_line(line)) is None:
                    continue
                last = time.monotonic()
                if "id" in data:
                    link.answer(data)
                elif "ready" in data and not begun:
                    begun = last
                    self.linked(name, link)
                    self.set_state(name, "up", port=port)
                    self.states[name]["attempts"] = 0
                elif isinstance(data.get("error"), dict):
                    refused = data["error"].get("code")
                    if refused not in _CODES:
                        refused = "invalid_response"
            return refused

        async def complain():
            nonlocal detail
            while data := await child.stderr.read(4096):
                detail = (detail + data)[-2000:]

        listener, errors = asyncio.create_task(listen()), asyncio.create_task(complain())
        try:
            request = dict(op="tunnel", dir=row["dir"], port=port, silence=SILENCE_S, generation=secrets.token_hex(8))
            child.stdin.write(message(request))
            while True:
                done, _ = await asyncio.wait({listener}, timeout=BEAT_S)
                if done and listener.result() == "flood":
                    return begun, "flood"
                if done:
                    code = await asyncio.wait_for(child.wait(), 10)
                    return begun, listener.result() or f"ssh exit {code}"
                if time.monotonic() - last > (SILENCE_S if begun else CONNECT_S):
                    return begun, "silent" if begun else "connect timeout"
                if begun:
                    child.stdin.write(b"\n")
        except (OSError, TimeoutError, ValueError) as exc:
            return begun, type(exc).__name__
        finally:
            if self.links.get(name) is link:
                del self.links[name]
            link.end()
            for task in (listener, errors):
                task.cancel()
            await asyncio.gather(listener, errors, return_exceptions=True)
            if reason := ssh_diagnostic(detail):
                log.info("ssh machine=%s reason=%s", name, reason)

    # --- the control channel

    async def serve_control(self, reader, writer):
        """One request and one answer. `lost` means that the caller should ask over an SSH connection of its own."""
        link = key = None
        try:
            asked = json.loads(await asyncio.wait_for(reader.readline(), 30))
            if not hmac.compare_digest(str(asked.get("secret")), self.secret):
                return
            answer = dict(lost=True)
            if asked.get("removed"):
                # Only the main loop changes the task list. Acknowledge once
                # a fresh registry read and all resulting cancellations finish.
                checked = self.checked
                self.recheck.set()
                async with asyncio.timeout(3):
                    await checked.wait()
                answer = dict(result=asked["machine"] not in self.tasks)
            elif link := self.links.get(asked["machine"]):
                key, future = link.ask(asked["request"])
                answer = await asyncio.wait_for(future, asked["timeout"])
            writer.write(json.dumps(answer).encode() + b"\n")
            await writer.drain()
        except (OSError, TimeoutError, ValueError, KeyError, RecursionError, asyncio.LimitOverrunError) as exc:
            log.info("control reason=%s", type(exc).__name__)
        finally:
            if link:
                link.waiting.pop(key, None)
            writer.close()

    # --- the guarded way to the gateway

    def authorize(self, name, token):
        """A token opens the way of its own machine only."""
        self.reload()
        seen = hashlib.sha256(token.encode()).hexdigest()
        if not hmac.compare_digest(seen, self.machines.get(name, {}).get("token_sha256") or "-"):
            raise HttpError(401, "machine_token_refused", "This token belongs to no registered machine.")

    async def serve(self, name, reader, writer):
        streams = self.streams.setdefault(name, set())
        if len(streams) >= MAX_STREAMS:
            log.info("request machine=%s reason=too_many_connections", name)
            writer.close()
            return
        streams.add(writer)
        asked, answered = None, False
        try:
            asked = await asyncio.wait_for(read_request(reader), 60)
            self.authorize(name, asked["token"])
            if asked["path"] == "/healthz":
                answered = True
                await self.reply(writer, 200, dict(status="ok"))
                return
            async with self.slots.setdefault(name, asyncio.Semaphore(MAX_REQUESTS)):
                if name not in self.machines:
                    self.authorize(name, asked["token"])
                await self.pace(name)
                self.authorize(name, asked["token"])  # The machine can be removed while its request waits.
                if asked["turn"] and asked["method"] == "POST":
                    note = outcome_path(self.root, name, asked["turn"])
                    previous = read_json(note)
                    if previous.get("code") != PolicyRefusal.code:
                        markers, key = refused_turn_marker(note)
                        try:
                            markers.check(key)
                        except PolicyRefusal:
                            previous = {"code": PolicyRefusal.code}
                        except BridgeError as exc:
                            raise HttpError(409, exc.code, str(exc)) from exc
                    if previous.get("code") == PolicyRefusal.code:
                        answered = True
                        await self.reply(
                            writer,
                            400,
                            dict(
                                error=dict(
                                    code=PolicyRefusal.code,
                                    retryable=False,
                                    message=previous.get("message") or PolicyRefusal.message,
                                )
                            ),
                        )
                        return
                way = await self.gateway.connect()
                answered = True
                await self.relay(name, asked, way, reader, writer)
        except HttpError as exc:
            log.info("request machine=%s status=%s reason=%s", name, exc.status, exc.code)
            if not answered:
                with contextlib.suppress(OSError):
                    error = dict(message=str(exc), type=exc.code, code=exc.code)
                    await self.reply(writer, exc.status, dict(error=error))
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            if asked:
                log.info("request machine=%s reason=%s", name, type(exc).__name__)
        finally:
            streams.discard(writer)
            writer.close()

    async def pace(self, name):
        """Spread the requests of one machine over the minute instead of refusing them."""
        recent = self.recent.setdefault(name, collections.deque(maxlen=MAX_PER_MINUTE))
        while len(recent) == MAX_PER_MINUTE and (left := recent[0] + MINUTE_S - time.monotonic()) > 0:
            await asyncio.sleep(left)
        recent.append(time.monotonic())

    async def relay(self, name, asked, way, reader, writer):
        """One request to the gateway, built anew from the checked fields."""
        far, out, row, token = way
        try:
            kept = [f"{key}: {value}" for key, value in asked["headers"].items()]
            kept += [f"host: 127.0.0.1:{row['port']}", f"authorization: Bearer {token}", "connection: close"]
            # Whatever the gateway gives its workers by default: a machine gets model turns, never the container of the
            # account or a folder of this PC.
            kept.append("x-dot-bridge-environment: none")
            if asked["method"] == "POST":
                kept.append(f"x-dot-bridge-limit-wait: {int(asked['wait'])}")
                kept.append(f"content-length: {asked['size']}")
            head = f"{asked['method']} {asked['target']} HTTP/1.1\r\n" + "\r\n".join(kept) + "\r\n\r\n"
            out.write(head.encode("latin-1"))
            reading_refusal = asyncio.Event()
            body = asyncio.create_task(self.upload(reader, out, asked["size"], reading_refusal))
            try:
                await self.download(
                    far, writer, name, asked["turn"] if asked["method"] == "POST" else None, reading_refusal
                )
            finally:
                self.admitted(writer)
                body.cancel()
                await asyncio.gather(body, return_exceptions=True)
        finally:
            out.close()

    @staticmethod
    async def reply(writer, status, body):
        data = json.dumps(body).encode()
        extra = "Retry-After: 5\r\n" if status == 503 else ""
        writer.write(
            f"HTTP/1.1 {status} -\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n{extra}"
            "Connection: close\r\n\r\n".encode()
            + data
        )
        await writer.drain()

    @staticmethod
    async def upload(reader, out, size, reading_refusal=None):
        try:
            while size:
                data = await reader.read(min(size, 1 << 16))
                if not data:
                    break  # An incomplete upload must never be completed for the gateway.
                size -= len(data)
                out.write(data)
                await out.drain()
            else:
                # One request per connection. A departure also ends a quiet gateway request.
                await reader.read(1)
            if reading_refusal and reading_refusal.is_set():
                await asyncio.sleep(REFUSAL_WAIT_S)
        finally:
            out.close()

    def admitted(self, writer):
        if prior := self.waiting.pop(writer, None):
            name, turn, _ = prior
            self.tell(name, turn, read_json(outcome_path(self.root, name, turn)) or None)

    async def download(self, far, writer, name, turn, reading_refusal=None):
        """Copy the answer. One request per connection keeps the two sides in step."""
        start, pairs = await read_head(far)
        headers = dict(pairs)
        status = int(start.split(b" ")[1])
        lines = [f"{key}: {value}" for key, value in pairs if key not in ("connection", "keep-alive")]
        head = start + b"\r\n" + "\r\n".join([*lines, "connection: close"]).encode("latin-1") + b"\r\n\r\n"
        failure, line = None, b""
        if status >= 400:
            # A client can leave at the status, which closes this side too. Read the reason before it sees anything.
            if reading_refusal is not None:
                reading_refusal.set()
            length = headers.get("content-length", "")
            size = int(length) if re.fullmatch("[0-9]{1,12}", length) else None
            limit = min(size, REFUSAL_BYTES) if size is not None else REFUSAL_BYTES
            with contextlib.suppress(TimeoutError, ConnectionError):
                async with asyncio.timeout(REFUSAL_WAIT_S):
                    while len(line) < limit and (data := await far.read(min(1 << 16, limit - len(line)))):
                        line += data
                        if failure := self.failure(line, whole=True, timing=True):
                            break
            self.admitted(writer)
            code, message, times = failure or (f"http_{status}", None, None)
            self.note(name, turn, status, code, headers.get("retry-after"), message, times)
            writer.write(head + line)
            await writer.drain()
            sent = len(line)
            while size is None or sent < size:
                data = await far.read(1 << 16 if size is None else min(1 << 16, size - sent))
                if not data:
                    break
                sent += len(data)
                if not failure and len(line) < limit:
                    line += data[: limit - len(line)]
                    if failure := self.failure(line, whole=True, timing=True):
                        self.note(name, turn, status, failure[0], headers.get("retry-after"), *failure[1:])
                writer.write(data)
                await writer.drain()
            return
        writer.write(head)
        stream = "event-stream" in headers.get("content-type", "")
        while data := await far.read(1 << 16):
            if stream:
                # Only a typed terminal event can refuse a turn.
                *full, line = (line + data).split(b"\n")
                line = line if len(line) < 1 << 18 else b""
                for item in full:
                    # Gateway SSE comments are outside the JSON carrying client and model text.
                    if turn and item == b": dot-bridge waiting":
                        prior = self.waiting.get(writer)
                        notice = (
                            {k: prior[2][k] for k in ("waiting_since", "waiting_for_credits") if k in prior[2]}
                            if prior
                            else dict(waiting_since=time.time())
                        )
                        if not prior or prior[2] != notice:
                            self.waiting[writer] = name, turn, notice
                            self.tell(name, turn, notice)
                    elif writer in self.waiting and item.startswith(b": dot-bridge limit ") and len(item) <= 1024:
                        try:
                            fields = json.loads(item[len(b": dot-bridge limit ") :])
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(fields, dict) and fields.get("code") in machine_rules.LIMITS:
                            notice = dict(
                                waiting_since=self.waiting[writer][2]["waiting_since"],
                                limit_code=fields["code"],
                                **machine_rules.limit_times(fields),
                            )
                            if fields.get("waiting_for_credits") in ("dot", "codex", "dot_or_codex"):
                                notice["waiting_for_credits"] = fields["waiting_for_credits"]
                            self.waiting[writer] = name, turn, notice
                            self.tell(name, turn, notice)
                    elif item == b": dot-bridge admitted":
                        self.admitted(writer)
                    elif not failure and item.startswith(b"data:") and b"error" in item:
                        if failure := self.failure(item[5:], timing=True):
                            self.admitted(writer)
                            # The first terminal event fixes the retry deadline before the client sees it.
                            self.note(name, turn, status, failure[0], headers.get("retry-after"), *failure[1:])
            writer.write(data)
            await writer.drain()
        if not failure:
            self.note(name, turn, status, None, headers.get("retry-after"))

    @staticmethod
    def failure(raw, whole=False, *, timing=False):
        try:
            data = json.loads(raw)
            if not whole and data.get("type") not in ("response.failed", "error"):
                return None
            error = data.get("error") or (data.get("response") or {}).get("error") or {}
            code = error.get("code") or error.get("type")
            if code == "invalid_prompt" and error.get("reason"):
                # This code only ends the coding client. The gateway puts its own code beside it.
                code = error["reason"]
            if code == PolicyRefusal.code:
                reason = error.get("message")
                reason = redact_text(reason)[:1000] if isinstance(reason, str) else ""
                message = reason if reason.startswith(PolicyRefusal.message) else str(PolicyRefusal(reason))
                return PolicyRefusal.code, message, None
            times = machine_rules.limit_times(error)
            retry = times.get("retry_at")
            if not (error.get("retry_at") or error.get("retry_after")):
                times.pop("retry_at", None)
                times.pop("retry_in_s", None)
            return (
                (code if isinstance(code, str) and re.fullmatch("[a-z0-9_]{1,64}", code) else "unknown"),
                None,
                (times or None) if timing else retry,
            )
        except (ValueError, AttributeError, RecursionError):
            return None

    def note(self, name, turn, status, code, retry_after, message=None, times=None):
        """The last typed refusal of a turn. A later success clears it. A machine cannot fill the disk with them."""
        if not turn:
            return
        path = outcome_path(self.root, name, turn)
        notes = (
            self.notes.setdefault(name, collections.OrderedDict())
            if name in self.machines
            else collections.OrderedDict()
        )
        try:
            if read_json(path).get("code") == PolicyRefusal.code:
                return
            if code is None:
                if notes.pop(path, None) or path.exists():
                    self.tell(name, turn, None)
                path.unlink(missing_ok=True)
                return
            notes[path] = True
            notes.move_to_end(path)
            if len(notes) > MAX_NOTES:
                old, _ = notes.popitem(last=False)
                if read_json(old).get("code") == PolicyRefusal.code:
                    markers, key = refused_turn_marker(old)
                    if markers.remember([key]):
                        old.unlink(missing_ok=True)
                else:
                    old.unlink(missing_ok=True)
            row = dict(at=time.time(), status=status, code=code, retry_after=None)
            if times:
                row.update(times)
            if retry_after:
                if re.fullmatch("[0-9]{1,10}", retry_after):
                    retry = datetime.fromtimestamp(row["at"] + int(retry_after), UTC)
                    row["retry_after"] = retry_after
                else:
                    retry = None
                    with contextlib.suppress(TypeError, ValueError, OverflowError):
                        retry = parsedate_to_datetime(retry_after)
                if retry and retry.tzinfo and not row.get("retry_at"):
                    row["retry_at"] = retry.astimezone(UTC).isoformat()
            if code == machine_rules.LIMIT and not (row.get("retry_at") or row.get("reset_at")):
                from . import dot_limits

                with contextlib.suppress(BridgeError, OSError, ValueError):
                    row.update(machine_rules.limit_times(dot_limits.health(self.home), row["at"]))
            row.update(machine_rules.limit_times(row, row["at"]))
            if message:
                row["message"] = message
            atomic_write_text(path, json.dumps(row), private=True)
            self.tell(name, turn, row)
        except OSError as exc:
            log.warning("outcome reason=%s", type(exc).__name__)

    def tell(self, name, turn, refusal):
        """Put the typed refusal beside the turn on its machine, where a lead on another machine reads it.

        Nobody waits for the answer. The record of this PC stays the one that counts here.
        """
        if not (link := self.links.get(name)):
            return
        with contextlib.suppress(OSError, RuntimeError, KeyError):  # The machine was removed, or its link just ended.
            link.send(dict(op="note", dir=self.machines[name]["dir"], turn=turn, refusal=refusal))

    def linked(self, name, link):
        """The way for model requests can be open a moment earlier. Tell again what a machine then missed."""
        self.links[name] = link
        for waiting, turn, notice in list(self.waiting.values()):
            if waiting == name:
                self.tell(name, turn, notice)

    def sweep(self):
        """Notes of an earlier supervisor that nobody read."""
        for path in (self.root / "outcomes").glob("*.json"):
            with contextlib.suppress(OSError):
                if time.time() - path.stat().st_mtime > 7 * 86400:
                    path.unlink()

    # --- life

    def address(self, name):
        row = self.machines.get(name, {})
        return {key: row.get(key) for key in ("host", "ssh", "ssh_config", "dir")} if row else None

    async def begin(self, name):
        """A listener of its own for each machine, so its connections cannot be mistaken for another's."""
        self.used[name] = self.address(name)
        serve = functools.partial(self.serve, name)
        server = await asyncio.start_server(
            serve, "127.0.0.1", 0, ssl=self.tls, ssl_handshake_timeout=30, limit=HEAD_LIMIT
        )
        self.servers[name], self.ports[name] = server, server.sockets[0].getsockname()[1]
        self.tasks[name] = asyncio.create_task(self.tunnel(name))

    async def end(self, name):
        self.servers.pop(name).close()
        self.ports.pop(name)
        self.used.pop(name, None)
        task = self.tasks.pop(name)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.states.pop(name, None)
        self.wakes.pop(name, None)
        if name not in self.machines:
            self.recent.pop(name, None)
            self.slots.pop(name, None)
            self.notes.pop(name, None)
        for writer in self.streams.pop(name, set()).copy():
            writer.close()

    async def run(self):
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(self.root / "tls" / "server.pem", self.root / "tls" / "server.key")
        self.sweep()
        control = await asyncio.start_server(self.serve_control, "127.0.0.1", 0, limit=LINE_LIMIT)
        self.control = control.sockets[0].getsockname()[1]
        stop = self.root / f"supervisor.stop-{self.instance}"
        log.info("supervisor state=start version=%s", self.version)
        try:
            while not stop.exists():
                checked, self.checked = self.checked, asyncio.Event()
                if self.recheck.is_set():
                    self.recheck.clear()
                    self.stamp = None
                self.reload()
                for name, task in list(self.tasks.items()):
                    if task.done():
                        log.error("tunnel machine=%s reason=%r", name, task.exception())
                    if task.done() or self.used[name] != self.address(name):
                        await self.end(name)
                for name in self.machines:
                    if name not in self.tasks:
                        await self.begin(name)
                for wake in self.root.glob("wake-*"):
                    wake.unlink(missing_ok=True)
                    name = wake.name[5:]
                    if name in self.machines:
                        self.wakes.setdefault(name, asyncio.Event()).set()
                await self.save()
                checked.set()
                if not self.machines:
                    # Let waiting control requests write their acknowledgements
                    # before the loop closes, including concurrent removals.
                    self.checked.set()
                    await asyncio.sleep(0)
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.recheck.wait(), 1)
        finally:
            # Side by side. A newer supervisor waits 20 seconds for this one, also with fifty machines.
            await asyncio.gather(*(self.end(name) for name in list(self.tasks)))
            control.close()
            stop.unlink(missing_ok=True)
            log.info("supervisor state=end")


def main(argv):
    home, instance, version = Path(argv[0]), argv[1], argv[2]
    root = home / ".dot_bridge" / "machines"
    handler = ProfileRotatingHandler(root / "supervisor.log", maxBytes=1 << 19, backupCount=1)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    try:
        # The caller tests this lock for a moment to see whether a supervisor runs.
        with FileLock(str(root / "supervisor.lock"), timeout=2):
            asyncio.run(Supervisor(home, instance, version).run())
    except Timeout:
        return 0
    except Exception:
        log.exception("supervisor state=crash")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
