# SPDX-License-Identifier: 0BSD
"""Process-local outage drill. Only the executable's explicit serve flag installs a switch."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, redirect_stdout, suppress
from functools import wraps
from pathlib import Path

import httpx

from .profile_paths import make_directory, private_opener
from .fileio import atomic_write_text, restrict_to_owner, retry_sharing_violation

MAX_SECONDS = 1800
_current: Switch | None = None


class Switch:
    def __init__(self, root, port):
        self.root = root
        self.port = port
        self.lock = threading.Lock()
        self.until = 0.0
        self.generation = 0
        self.failures = 0
        self.readers = set()
        self.stop = threading.Event()
        self.publish()

    def publish(self):
        now = time.monotonic()
        data = dict(
            pid=os.getpid(),
            port=self.port,
            sampled=now,
            until=self.until,
            cuts=self.generation,
            failures=self.failures,
            active=self.until > now,
        )
        atomic_write_text(self.root / "status.json", json.dumps(data))

    def cut(self, seconds):
        if not 0 <= seconds <= MAX_SECONDS:
            return
        with self.lock:
            if seconds and time.monotonic() < self.until:
                return  # A repeated command cannot prolong a live cut.
            self.until = time.monotonic() + seconds
            if seconds:
                self.generation += 1
                for wake in self.readers:
                    with suppress(OSError):
                        wake()
            self.publish()

    def poll(self):
        path = self.root / "command"
        next_update = 0
        while not self.stop.wait(0.05):
            with suppress(OSError):
                if path.is_file():
                    with path.open("rb") as f:
                        value = f.read(16)
                    path.unlink()
                    if len(value) < 16 and value.strip().isdigit() and len(value.strip()) <= 4:
                        self.cut(int(value))
                if time.monotonic() >= next_update:
                    with self.lock:
                        self.publish()
                    next_update = time.monotonic() + 1

    def check(self, generation=None):
        with self.lock:
            if generation is not None and generation != self.generation:
                self.failures += 1
                raise httpx.ReadError("Test outage during upstream read")
            if time.monotonic() < self.until:
                self.failures += 1
                raise httpx.ConnectError("Test upstream outage")
            return self.generation

    @contextmanager
    def watch(self, wake, generation):
        with self.lock:
            self.readers.add(wake)
        try:
            self.check(generation)
            yield
            self.check(generation)
        finally:
            with self.lock:
                self.readers.discard(wake)


@contextmanager
def enabled(home, port):
    global _current
    parent = home / ".dot_bridge"
    make_directory(parent, parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f"test-faults-{os.getpid()}-", dir=parent))
    if not restrict_to_owner(root):
        raise OSError("Test faults require an owner-only directory")
    switch = Switch(root, port)
    thread = threading.Thread(target=switch.poll, daemon=True)
    thread.start()
    _current = switch
    try:
        yield switch
    finally:
        _current = None
        switch.stop.set()
        thread.join()
        (root / "status.json").unlink(missing_ok=True)


def status(home):
    rows = []
    for path in (home / ".dot_bridge").glob("test-faults-*/status.json"):
        read = []
        try:
            # The server replaces the file each second, and Windows refuses a reader at that moment.
            retry_sharing_violation(lambda path=path, read=read: read.append(path.read_text("utf-8")))
            data = json.loads(read[0])
            now = time.monotonic()
            if 0 <= now - data["sampled"] <= 5:
                left = max(0, data["until"] - now)
                rows.append(
                    dict(
                        active=left > 0,
                        remaining_s=round(left, 2),
                        **{k: int(data[k]) for k in ("pid", "port", "cuts", "failures")},
                    )
                )
        except (ValueError, TypeError, KeyError, OSError, OverflowError):
            continue
    return rows


def executable_parser(parser):
    branches = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    branches.choices["serve"].add_argument(
        "--test-faults",
        action="store_true",
        help="Test-only loopback outage drill. Enable private process-local fault controls. Off by default.",
    )
    return parser


def entry(args, parser, main):
    """Keep test-only controls out of managed launchers, saved settings and MCP arguments."""
    from .errors import BridgeError, ValidationError
    from .profiles import resolve_profile

    try:
        options, extra = executable_parser(parser).parse_known_args(args)
    except ValidationError:
        return main()  # Its parser refuses the same line and answers for every command.
    serve = options.command == "serve" and options.test_faults and args.count("--test-faults") == 1 and not extra
    report = options.command == "gateway" and options.action == "status" and not extra
    if not (serve or report):
        return main()
    try:
        home = resolve_profile(
            codex_home=options.codex_home,
            profile=options.profile,
            allow_cross_profile=options.allow_cross_profile,
            strict_profile_mode=serve,
            config_path=options.cg_config,
        ).codex_home
    except BridgeError:
        return main()
    if serve:
        if options.host not in ("127.0.0.1", "::1", "localhost"):
            from .cli import refuse_line

            try:
                parser.error("--test-faults requires a loopback gateway")
            except ValidationError as exc:
                return refuse_line(parser, args, exc)
        with enabled(home, options.port):
            return main([a for a in args if a != "--test-faults"])
    rows = status(home)
    if not rows:
        return main()
    out = io.StringIO()
    with redirect_stdout(out):
        code = main()
    if code and not options.as_json:
        sys.stdout.write(out.getvalue())
        print(json.dumps({"test_faults": rows}), file=sys.stderr)
    else:
        print(json.dumps(dict(json.loads(out.getvalue()), test_faults=rows), indent=2))
    return code


def _wake(sock):
    if sock is not None:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _poll_read(read, timeout, expired, check):
    """Winsock shutdown alone can leave the other thread parked in select."""
    end = time.monotonic() + timeout if timeout is not None else float("inf")
    while True:
        check()
        try:
            return read(max(0, min(0.2, end - time.monotonic())))
        except expired:
            if time.monotonic() >= end:
                raise


def download_context(context, generation):
    switch = _current
    if not switch:
        return

    class DownloadSocket(ssl.SSLSocket):
        def read(self, *args, **kwargs):
            timeout = self.gettimeout()

            def read(left):
                self.settimeout(left)
                return ssl.SSLSocket.read(self, *args, **kwargs)

            try:
                return _poll_read(read, timeout, TimeoutError, lambda: switch.check(generation))
            except httpx.TransportError:
                raise ConnectionResetError("Test upstream outage") from None
            finally:
                self.settimeout(timeout)

    context.sslsocket_class = DownloadSocket


def _trace(switch):
    from httpcore import ReadTimeout

    def trace(event, info):
        if event not in ("connection.connect_tcp.complete", "connection.start_tls.complete"):
            return
        net = info["return_value"]
        read = net.read

        def interruptible(max_bytes, timeout=None):
            generation = switch.check()
            return _poll_read(
                lambda left: read(max_bytes, timeout=left), timeout, ReadTimeout, lambda: switch.check(generation)
            )

        net.read = interruptible

    return trace


class _Body(httpx.SyncByteStream):
    def __init__(self, stream, switch, generation):
        self.stream, self.switch, self.generation = stream, switch, generation

    def __iter__(self):
        for chunk in self.stream:
            self.switch.check(self.generation)
            yield chunk
        self.switch.check(self.generation)

    def close(self):
        self.stream.close()


class _Client:
    """Wrap only clients built for bridge requests. No change to OAuth or other httpx users."""

    def __init__(self, client, switch, separate, owned):
        self.client = client
        self.switch = switch
        self.separate = separate
        self.owned = owned

    def close(self):
        self.client.close()

    def request(self, *args, **kwargs):
        with self.stream(*args, **kwargs) as response:
            response.read()
            return response

    @contextmanager
    def stream(self, *args, **kwargs):
        payload = kwargs.get("json")
        method = payload.get("method") if isinstance(payload, dict) else None
        if self.separate and method in self.separate:
            # Never multiplex a command or copy RPC on an HTTP/2 socket that can be cut.
            from .runtime_env import make_httpx_client

            if not self.owned:
                with self.client.stream(*args, **kwargs) as response:
                    yield response
                return
            with make_httpx_client() as direct, direct.stream(*args, **kwargs) as response:
                yield response
            return
        generation = self.switch.check()
        if self.separate:
            from .asb import RPC_METHODS

            if method == RPC_METHODS["ADD_USER_MESSAGE"]:
                req = payload["request"]
                record("message", req.get("threadId"), req.get("clientUserMessageId"), outcome="dispatch")
            elif method == RPC_METHODS["RESPOND_SERVER_REQUEST"]:
                req = payload["request"]
                record("tool", req.get("threadId"), req.get("requestId"), outcome="dispatch")
        kwargs.setdefault("extensions", {})["trace"] = _trace(self.switch)
        with self.client.stream(*args, **kwargs) as response:
            net = response.extensions.get("network_stream")
            sock = net.get_extra_info("socket") if net else None
            wake = response.extensions.get("cancel_read") or (lambda: _wake(sock))
            with self.switch.watch(wake, generation):
                response.stream = _Body(response.stream, self.switch, generation)
                yield response


def wrap(client):
    return _Client(client, _current, (), False) if _current else client


def wrap_asb(client, methods, owned):
    if not _current:
        return client
    separate = {methods[k] for k in ("EXECUTE_COMMAND", "READ_FILE", "WRITE_FILE", "READ_DIRECTORY")}
    return _Client(client, _current, separate, owned)


def guard_asb(guarded):
    """A drill must not open the command/copy circuit through failures on the test connection."""

    def decorate(fn):
        normal = guarded("asb")(fn)
        channel = guarded("channel")(fn)

        @wraps(fn)
        def call(self, method, *args, **kwargs):
            if _current and isinstance(self._client, _Client):
                from .asb import normalize_rpc_method

                if normalize_rpc_method(method) in self._client.separate:
                    return channel(self, method, *args, **kwargs)
            return normal(self, method, *args, **kwargs)

        return call

    return decorate


def record_admission(req, reply):
    if _current:
        from .asb import ADMISSION_OUTCOMES, _scope_id

        outcome = ADMISSION_OUTCOMES.get(
            str(reply.get("admissionOutcome", reply.get("admission_outcome"))), "unconfirmed"
        )
        record("message", req["threadId"], req["clientUserMessageId"], _scope_id("turn", reply), outcome)


def check_connection():
    if _current:
        try:
            return _current.check()
        except httpx.ConnectError:
            raise ConnectionRefusedError("Test upstream outage") from None


@contextmanager
def watch_socket(sock, generation):
    if _current is None:
        yield
        return
    try:
        with _current.watch(lambda: _wake(sock), generation):
            yield
    except httpx.TransportError:
        raise ConnectionResetError("Test upstream outage") from None


def record(kind, thread, operation, turn="", outcome="ack"):
    """Store only hashed identifiers and normalized outcomes, never headers or payloads."""
    switch = _current
    if switch is None:
        return

    def digest(value):
        return hashlib.sha256(str(value).encode()).hexdigest()[:20] if value else None

    row = dict(kind=kind, thread=digest(thread), operation=digest(operation), turn=digest(turn), outcome=outcome)
    # A failed audit write must never turn a successful RPC into an apparent lost ACK.
    with (
        suppress(OSError),
        switch.lock,
        open(switch.root / "operations.jsonl", "a", encoding="utf-8", opener=private_opener) as log,
    ):
        print(json.dumps(row), file=log)
