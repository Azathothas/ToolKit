# SPDX-License-Identifier: 0BSD
"""Allowlisted transport diagnostics and profile-scoped rotating logs."""

import hashlib
import json
import logging
import logging.handlers
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx

from . import network
from .diagnostic_state import log_path as log_path

logger = logging.getLogger("dot_bridge.rpc")
rpc_info = ContextVar("rpc_info", default=None)
contract_timings = ContextVar("contract_timings", default=None)
LEVELS = ("error", "warning", "info", "debug", "trace")


def log_summary(path, cutoff):
    from collections import Counter
    from datetime import datetime

    if str(path) in ("-", "inherit"):
        return {"path": str(path), "files": 0, "levels": {}}
    levels = Counter()
    files = 0
    for source in (path, *(path.with_name(path.name + "." + str(i)) for i in range(1, 5))):
        try:
            with source.open(encoding="utf-8", errors="replace") as stream:
                files += 1
                for line in stream:
                    fields = line.split(maxsplit=3)
                    if len(fields) < 4 or fields[2] not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
                        continue
                    if cutoff is not None:
                        try:
                            if datetime.fromisoformat(" ".join(fields[:2])).timestamp() < cutoff:
                                continue
                        except ValueError:
                            continue
                    levels[fields[2]] += 1
        except OSError:
            continue
    return {"path": str(path), "files": files, "levels": dict(levels)}


class SharedRotatingHandler(logging.handlers.RotatingFileHandler):
    """Serialize rotation and close the file between writes so other Windows processes can rename it."""

    def __init__(self, path):
        import threading

        from filelock import FileLock

        super().__init__(path, maxBytes=5 << 20, backupCount=4, encoding="utf-8", delay=True)
        self.file_lock = FileLock(str(path) + ".lock")
        self.writing = threading.local()

    def emit(self, record):
        # filelock itself emits DEBUG records while acquiring and releasing the lock.
        if getattr(self.writing, "active", False):
            return
        self.writing.active = True
        try:
            Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
            with self.file_lock.acquire(timeout=2):
                try:
                    super().emit(record)
                finally:
                    if self.stream:
                        self.stream.close()
                        self.stream = None
        except (OSError, TimeoutError):
            self.handleError(record)
        finally:
            self.writing.active = False

    def handleError(self, record):
        # The stdlib error handler prints raw LogRecord arguments, including third-party headers.
        import sys

        sys.stderr.write("dot_bridge: diagnostic log write failed.\n")


class SafeFormatter(logging.Formatter):
    def format(self, record):
        from .errors import redact_text

        msg = "diagnostic event"
        own = record.name == "dot_bridge" or record.name.startswith("dot_bridge.")
        # Library warnings and errors keep their text and traceback, as in 0.1.15, redacted like bridge text.
        # Library debug and info records stay hidden: they can carry raw header bytes (rev-h9 R1).
        if own or record.levelno >= logging.WARNING:
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + self.formatException(record.exc_info)
            if record.stack_info:
                msg += "\n" + self.formatStack(record.stack_info)
            msg = redact_text(msg) if not (own and getattr(record, "bridge_safe", False)) else msg
        return f"{self.formatTime(record)} {record.levelname} {record.name} {msg}"


def configure(level, path=None):
    level = network.setting("DOT_BRIDGE_LOG_LEVEL", LEVELS, "warning", level)
    if str(path) == "inherit":
        return None
    parent = logging.getLogger("dot_bridge")
    if path and str(path) != "-":
        path = Path(path).expanduser()
        handler = SharedRotatingHandler(path)
    else:
        handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    handler.setLevel(logging.DEBUG if level == "trace" else getattr(logging, level.upper()))
    previous_level, previous_propagate = parent.level, parent.propagate
    third_party = []
    previous_handlers = list(parent.handlers)
    for old in previous_handlers:
        parent.removeHandler(old)
    console = None
    if isinstance(handler, SharedRotatingHandler):
        console = logging.StreamHandler()
        console.setLevel(logging.WARNING)
        console.setFormatter(handler.formatter)
        parent.addHandler(console)
    parent.addHandler(handler)
    parent.propagate = False
    parent.setLevel(logging.DEBUG if level == "trace" else getattr(logging, level.upper()))
    for name in ("httpx", "httpcore", "filelock", "h2", "hpack", "websockets"):
        third = logging.getLogger(name)
        third_party.append((third, third.level, third.parent))
        third.setLevel(logging.WARNING if level != "trace" else logging.DEBUG)
        # Route library traces through the same formatter so header bytes never reach stderr.
        third.parent = parent

    def restore():
        if console is not None:
            parent.removeHandler(console)
            console.close()
        parent.removeHandler(handler)
        handler.close()
        for old in previous_handlers:
            parent.addHandler(old)
        parent.setLevel(previous_level)
        parent.propagate = previous_propagate
        for third, old_level, old_parent in third_party:
            third.setLevel(old_level)
            third.parent = old_parent

    return restore


@contextmanager
def rpc(method, attempt=1, reason=None, correlation=None):
    token = rpc_info.set((method, attempt, reason, correlation))
    try:
        yield
    finally:
        rpc_info.reset(token)


def first_event():
    active = network.attach_phase.get()
    if active and (row := active.get("rpc_row")) and "started_at" in row:
        row["first_event_ms"] = network.elapsed(row["started_at"])


def safe_path(path):
    from .backend import BACKEND_PATHS, ROOM_PATHS

    # Compare segments against route templates. Never emit an actual path parameter.
    parts = path.split("/")
    for template in (*BACKEND_PATHS.values(), *ROOM_PATHS.values()):
        if not isinstance(template, str):
            continue
        route = template.split("/")
        if len(parts) >= len(route) and all(
            a == b or (a.startswith("{") and a.endswith("}"))
            for a, b in zip(route[1:], parts[-(len(route) - 1) :], strict=False)
        ):
            return template
    return "http"


def request_record(path, headers):
    method, attempt, reason, correlation = rpc_info.get() or (None, 1, None, None)
    row = dict(
        method=method or safe_path(path),
        attempt=attempt,
        retry_reason=reason,
        correlation_id=correlation or uuid.uuid4().hex[:16],
        status=None,
        http_version=None,
        address_family=None,
        dns_ms=None,
        connect_ms=None,
        tls_ms=None,
        headers_ms=None,
        first_byte_ms=None,
        addresses=[],
        end="closed",
    )
    for name, header in (("account", "chatgpt-account-id"), ("user", "chatgpt-user-id")):
        if value := headers.get(header):
            row[name] = hashlib.sha256(value.encode()).hexdigest()[:12]
    return row


class TimedStream(httpx.SyncByteStream):
    def __init__(self, stream, row, start):
        self.stream, self.row, self.start = stream, row, start
        self.finished = False

    def __iter__(self):
        try:
            for chunk in self.stream:
                if chunk and self.row["first_byte_ms"] is None:
                    self.row["first_byte_ms"] = network.elapsed(self.start)
                yield chunk
            self.row["end"] = "eof"
        except Exception as exc:
            self.row["end"] = type(exc).__name__
            raise

    def close(self):
        try:
            self.stream.close()
        finally:
            if not self.finished:
                self.finished = True
                finish(self.row, self.start)


def finish(row, start):
    row["total_ms"] = network.elapsed(start)
    row.pop("tcp_started", None)
    row.pop("started_at", None)
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("rpc %s", json.dumps(row, separators=(",", ":")), extra={"bridge_safe": True})


def service_error(kind, method, status, details):
    """Keep the redacted text of an answer that names no usable status. The formatter redacts it again."""
    row = dict(method=str(method).rsplit("/", 1)[-1], status=status, **details)
    logger.warning("%s %s", kind, json.dumps(row, separators=(",", ":"), ensure_ascii=False))


class Transport(httpx.BaseTransport):
    def __init__(self, inner):
        self.inner = inner
        # HTTPX constructs TLS, HTTP/2 and proxy pools. Swap only their socket backend.
        inner._pool._network_backend = network.Backend()

    def close(self):
        self.inner.close()

    def handle_request(self, request):
        if not (
            logger.isEnabledFor(logging.DEBUG)
            or contract_timings.get() is not None
            or network.attach_phase.get() is not None
        ):
            return self.inner.handle_request(request)
        start = time.monotonic()
        row = request_record(request.url.path, request.headers)
        from .upstream import current_admission, current_deadline

        row["connect_timeout_s"] = request.extensions.get("timeout", {}).get("connect")
        deadlines = [
            (end, name)
            for end, name in ((current_admission(), "stream_admission"), (current_deadline(), "request_deadline"))
            if end is not None
        ]
        if deadlines:
            cutoff, source = min(deadlines)
            row["deadline"] = source
            row["deadline_remaining_ms"] = round(max(0, cutoff - start) * 1000, 2)
        previous = request.extensions.get("trace")
        phases = {}

        def trace(event, info):
            action, _, stage = event.rpartition(".")
            action = action.rsplit(".", 1)[-1]
            key = {"start_tls": "tls", "receive_response_headers": "headers"}.get(action)
            if key and stage == "started":
                phases[key] = time.monotonic()
                network.progress(key)
            elif key in phases and stage in ("complete", "failed"):
                row[key + "_ms"] = network.elapsed(phases.pop(key))
            if previous:
                previous(event, info)

        request.extensions["trace"] = trace
        token = network.observation.set(row)
        try:
            response = self.inner.handle_request(request)
            row.update(status=response.status_code, http_version=response.http_version)
            stream = response.extensions.get("network_stream")
            sock = stream.get_extra_info("socket") if stream else None
            if sock and sock.family in (network.socket.AF_INET, network.socket.AF_INET6):
                try:
                    row["peer_address"] = sock.getpeername()[0]
                except OSError:
                    pass
                row["address_family"] = "6" if sock.family == network.socket.AF_INET6 else "4"
            network.progress("first_event", address_family=row["address_family"])
            attach = network.attach_phase.get()
            if attach is not None:
                row.update(first_event_ms=None, started_at=start)
                attach["rpc_row"] = row
            response.stream = TimedStream(response.stream, row, start)
            return response
        except Exception as exc:
            row["end"] = type(exc).__name__
            finish(row, start)
            raise
        finally:
            network.observation.reset(token)
            totals = contract_timings.get()
            if totals is not None:
                totals.append(row)
            if previous:
                request.extensions["trace"] = previous
            else:
                request.extensions.pop("trace", None)


def configure_client(client):
    client._transport = Transport(client._transport)
    client._mounts = {key: Transport(value) if value else None for key, value in client._mounts.items()}
    return client
